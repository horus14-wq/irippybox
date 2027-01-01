import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { test, type TestContext } from "node:test";
import { IrippyboxError, Session, TimeoutError, withSession } from "../src/index.ts";

const debug = resolve(import.meta.dirname, "../../../target/debug/irippybox");
const binary = process.env.IRIPPYBOX_BIN || (existsSync(debug) ? debug : "irippybox");

function workspace(t: TestContext) {
  // The name is short because the path of a socket has a limit.
  const cwd = mkdtempSync(join(tmpdir(), "node-"));
  t.after(() => rm(cwd, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
  // Do not inherit any routes, storage, client configuration or MCP settings.
  const env = { HOME: cwd, PATH: process.env.PATH, IRIPPYBOX_PYTHON: process.env.IRIPPYBOX_PYTHON };
  const data = join(cwd, "AppData");
  return { binary, cwd, env: process.platform !== "win32" ? env : {
    ...env, USERPROFILE: cwd, APPDATA: join(data, "Roaming"), LOCALAPPDATA: join(data, "Local"),
  } };
}

test("typed cells share Node state, reject mistakes and reset separately from Python", async (t) => {
  const options = workspace(t);
  const env = { ...options.env, IRIPPYBOX_NODE: process.execPath,
    IRIPPYBOX_TYPESCRIPT: resolve(import.meta.dirname, "../node_modules/typescript") };
  await withSession(async (session) => {
    const ts = { language: "ts" } as const;
    const js = { language: "js" } as const;
    assert.ok((await session.languages(ts)).languages?.typescript?.available);
    await session.execute("n = 17");
    await session.execute("const n: number = 40", ts);
    assert.equal(await session.execute("n + 2", js), "42");
    assert.equal((await session.inspect("n", js)).text, "40");
    assert.match((await session.executeResult("n.toUpperCase()", ts)).text, /TS2339/);
    assert.ok((await session.reset(js)).ok);
    assert.equal(await session.execute("typeof n", js), "'undefined'");
    assert.equal(await session.execute("n"), "17");
  }, { ...options, env });
});

test("generated sessions isolate Python state and stop even on callback failure", async (t) => {
  const options = workspace(t);
  const observer = new Session({ ...options, name: "observer" });
  const error = new Error("callback failed");
  await assert.rejects(withSession(async (session) => {
    assert.equal((await session.doctor()).ok, true);
    await session.execute("rows = [{'n': 7}]");
    assert.equal((await session.execute("rows[0]['n'] * 6")).trim(), "42");
    const names = await session.inspect();
    assert.ok(names.ok && names.symbols?.some(({ name }) => name === "rows"));
    const value = await session.inspect("rows");
    assert.ok(value.ok);
    assert.deepEqual(value.table?.rows, [[7]]);
    const clipped = await session.executeResult("print('x' * 100000)");
    assert.equal(clipped.truncated, true);
    assert.equal((await session.executeResult("1 / 0")).ok, false);
    await assert.rejects(session.execute("1 / 0"), (error) => {
      assert.ok(error instanceof IrippyboxError && error.reply);
      assert.match(error.reply.text, /ZeroDivisionError/);
      return true;
    });
    await withSession(async (other) => {
      assert.notEqual(session.name, other.name);
      assert.equal((await other.execute("print('rows' in globals())")).trim(), "False");
    }, options);
    assert.ok((await session.reset()).ok);
    assert.equal((await session.inspect("rows")).ok, false);
    throw error;
  }, options), error);
  const live = await observer.sessions();
  assert.ok(live.ok);
  assert.deepEqual(live.sessions, []);
  await observer.close();
});

test("closing a named client detaches, a second client can stop the session", async (t) => {
  const options = { ...workspace(t), name: "shared" };
  await withSession(async (owner) => {
    const first = new Session(options);
    await first.execute("answer = 42");
    await Promise.all([first.close(), first.close(), assert.rejects(first.stop(), /closed/)]);
    await assert.rejects(first.jobs(), /closed/);
    await assert.rejects(first.stop(), /closed/);
    assert.equal((await owner.execute("answer")).trim(), "42");
    assert.ok((await owner.stop()).ok);
    assert.ok((await owner.stop()).ok);
  }, { ...options, autoStop: true });
});

test("restarting a named session cannot redirect an existing handle to another run", async (t) => {
  const options = { ...workspace(t), name: "restarted" };
  await withSession(async (session) => {
    const old = await session.start("printf first");
    await old.wait(5_000);
    assert.ok((await new Session(options).stop()).ok);
    const replacement = await session.start("sleep 30");
    assert.equal(old.id, replacement.id);
    assert.notEqual(old.runId, replacement.runId);
    for (const reply of [await old.result(), await old.tail(), await old.receipt(), await old.cancel()]) {
      assert.ok(!reply.ok && reply.error_code === "run_changed");
    }
    await assert.rejects(old.wait(), { errorCode: "run_changed" });
    await assert.rejects(session.job(old.id, old.runId).wait(), { errorCode: "run_changed" });
    await withSession(async (reader) => {
      await reader.execute("pass");
      await assert.rejects(old.share(reader.name), { errorCode: "run_changed" });
    }, { ...options, name: "reader", autoStop: true });
    const current = await replacement.result();
    assert.ok(current.ok && current.status === "running");
    assert.ok((await replacement.cancel()).ok);
    assert.equal((await replacement.wait(5_000)).status, "cancelled");
  }, { ...options, autoStop: true });
});

test("job handles preserve failed exits, numbered selections, exact bytes and receipts", async (t) => {
  await withSession(async (session) => {
    const job = await session.start("printf 'one\\n--- FAIL\\nlast\\n'; printf 'detail\\n' >&2; exit 7");
    const finished = await session.job(job.id).wait(5_000);
    assert.equal(finished.status, "failed");
    assert.equal(finished.returncode, 7);
    const listing = await session.jobs();
    assert.ok(listing.ok && listing.jobs.some(({ id }) => id === job.id));
    const found = await job.grep("--- FAIL");
    assert.ok(found.ok);
    assert.deepEqual(found.lines, [{ line: 2, text: "--- FAIL" }]);
    const tail = await job.tail(1, { stderr: true });
    assert.ok(tail.ok);
    assert.deepEqual(tail.lines, [{ line: 1, text: "detail" }]);
    const range = await job.lines(2, 3);
    assert.ok(range.ok);
    assert.deepEqual(range.lines.map(({ line }) => line), [2, 3]);
    const bytes = await job.read(1, { limit: 2 });
    assert.ok(bytes.ok);
    assert.equal(Buffer.from(bytes.data_base64, "base64").toString(), "ne");
    assert.equal(bytes.next_offset, 3);
    assert.equal(bytes.partial_line, true);
    const result = await job.receipt();
    assert.ok(result.ok);
    assert.equal(result.receipt.job_id, job.id);
    assert.equal(result.receipt.run_id, finished.run_id);
    assert.equal(result.receipt.execution.returncode, 7);
    assert.equal(result.receipt.checks.verdict, null);
    assert.equal(result.receipt.evidence.stdout.digest_state, "complete");
    const unknown = session.job(99);
    assert.equal((await unknown.result()).ok, false);
    await assert.rejects(unknown.wait(5_000), IrippyboxError);
  }, workspace(t));
});

test("a complete tail can follow a missing middle in the byte stream", async (t) => {
  await withSession(async (session) => {
    const job = await session.start("head -c 1200000 /dev/zero | tr '\\0' x; echo; echo done");
    await job.wait(10_000);
    const tail = await job.result({ tail: 1 });
    assert.ok(tail.ok);
    assert.equal(tail.stdout_truncated, true);
    assert.equal(tail.selection_truncated, false);
    assert.equal(tail.lines[0]?.text, "done");
    const receipt = await session.receipt(job.id);
    assert.ok(receipt.ok);
    const gap = receipt.receipt.evidence.stdout.gaps[0];
    assert.ok(gap);
    const chunk = await job.read(gap.start);
    assert.ok(chunk.ok);
    assert.equal(chunk.gap, true);
    assert.equal(chunk.offset, gap.end);
    const grep = await session.result(job.id, { grep: "done" });
    assert.ok(grep.ok && grep.selection_truncated);
  }, workspace(t));
});

test("timeouts and aborted waits leave the job available for explicit cancellation", async (t) => {
  await withSession(async (session) => {
    const job = await session.start("sleep 30");
    await assert.rejects(job.wait(25), TimeoutError);
    const controller = new AbortController();
    const waiting = job.wait(5_000, { signal: controller.signal });
    controller.abort();
    await assert.rejects(waiting, { name: "AbortError" });
    const stillRunning = await job.result();
    assert.ok(stillRunning.ok && stillRunning.status === "running");
    assert.ok((await job.cancel()).ok);
    assert.equal((await job.wait(5_000)).status, "cancelled");
  }, workspace(t));
});

test("recipe preview, incomplete receipt and handoff survive a nonzero CLI exit", async (t) => {
  const options = workspace(t);
  const recipes = join(options.cwd, ".irippybox", "recipes");
  mkdirSync(recipes, { recursive: true });
  writeFileSync(join(recipes, "-args.py"), "import json\nprint(json.dumps(args))\n");
  writeFileSync(join(recipes, "-check.json"), JSON.stringify({
    command: ["printf", "ok first\\nskip second\\n"],
    expected_checks: ["first", "second", "third"],
  }));
  await withSession(async (session) => {
    const args = ["--session", "literal", "--", "", "two words"];
    assert.deepEqual(JSON.parse((await session.run("-args", args)).text), args);
    const preview = await session.describe("-check");
    assert.ok(preview.ok);
    assert.deepEqual(preview.recipe.expected_checks, ["first", "second", "third"]);
    const jobs = await session.jobs();
    assert.ok(jobs.ok && jobs.jobs.length === 0);
    const check = await session.verify("-check", { wait: true, fresh: true });
    assert.equal(check.ok, false);
    assert.equal(check.returncode, 0);
    assert.equal(check.receipt?.checks.verdict, "incomplete");
    assert.equal(check.receipt?.checks.skipped, 1);
    assert.equal(check.receipt?.checks.missing, 1);
    assert.ok((await session.progress("-reviewed")).ok);
    const note = await session.handoff("-summary", {
      evidence: `job:${check.id}`, decisions: ["-one", "-two"], openQuestions: "-why", nextAction: "-retry",
    });
    assert.ok(note.ok && !note.persistent);
    const state = await session.resume();
    assert.ok(state.ok);
    assert.equal(state.handoff?.last_progress?.message, "-reviewed");
    assert.deepEqual(state.handoff?.decisions, ["-one", "-two"]);
    assert.deepEqual(state.handoff?.open_questions, ["-why"]);
    assert.equal(state.handoff?.next_action, "-retry");
    assert.equal(state.handoff?.references[0]?.run_id, check.run_id);
  }, options);
});

test("share and revoke one receipt across live sessions without exposing logs", async (t) => {
  const options = workspace(t);
  await withSession(async (owner) => {
    const job = await owner.start("printf private-log");
    const finished = await job.wait(5_000);
    await withSession(async (reader) => {
      await reader.execute("pass");
      const reference = await job.share(reader.name, { ttlSeconds: 60 });
      const opened = await reader.openResult(reference);
      assert.ok(opened.ok);
      assert.equal(opened.receipt.run_id, finished.run_id);
      assert.doesNotMatch(JSON.stringify(opened), /private-log/);
      assert.ok((await owner.revoke(reference)).ok);
      assert.equal((await reader.openResult(reference)).ok, false);
      const audit = await owner.audit();
      assert.ok(audit.ok);
      assert.deepEqual(audit.audit.map(({ action }) => action), ["granted", "read", "revoked"]);
    }, options);
    const route = await owner.route("build", "a".repeat(64));
    assert.equal(route.ok, false);
    assert.doesNotMatch(JSON.stringify(route), /a{64}/);
    await assert.rejects(owner.start("true", { route: "build" }), IrippyboxError);
  }, options);
});
