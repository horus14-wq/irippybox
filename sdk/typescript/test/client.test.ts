import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, watch, writeFileSync } from "node:fs";
import { rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import { test, type TestContext } from "node:test";
import { inspect } from "node:util";
import { IrippyboxError, Job, Session, TimeoutError, withSession } from "../src/index.ts";

/** Windows starts no scripts. Python's pip has a launcher that makes programs of them. */
const launcher = process.platform === "win32" ? readFileSync(execFileSync(
  process.env.IRIPPYBOX_PYTHON || "python",
  ["-c", `import pip._vendor.distlib as d, os; print(os.path.join(os.path.dirname(d.__file__), "${
    process.arch === "arm64" ? "t64-arm.exe" : "t64.exe"}"), end="")`],
  { encoding: "utf8" },
)) : undefined;

/** Exercise process boundaries without connecting to any daemon or chat service. */
function cli(t: TestContext, source: string, timeoutMs?: number): Session {
  const cwd = mkdtempSync(join(tmpdir(), "irippybox-transport-"));
  // A killed launcher can still own the directory on Windows. Async removal
  // retries even an initial EBUSY while allowing the child to finish closing.
  t.after(() => rm(cwd, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
  const script = join(cwd, "local cli.mjs");
  const binary = launcher ? join(cwd, "local cli.exe") : script;
  if (launcher) {
    // The launcher runs this line and adds its own path before the arguments.
    // It looks for the line in front of a ZIP archive, which can be empty.
    const archive = Buffer.concat([Buffer.from("PK\x05\x06"), Buffer.alloc(18)]);
    writeFileSync(binary, Buffer.concat([launcher, Buffer.from(`#!"${process.execPath}" "${script}"\n`), archive]));
  }
  writeFileSync(script, `#!${process.execPath}
import { readFileSync } from "node:fs";
const args = process.argv.slice(${launcher ? 3 : 2});
const input = readFileSync(0, "utf8");
const reply = (fields) => console.log(JSON.stringify({ ok: true, text: "", ...fields }));
${source}
`, { mode: 0o700 });
  const session = new Session({
    name: "-test",
    cwd,
    timeoutMs,
    env: { HOME: cwd, IRIPPYBOX_BIN: relative(process.cwd(), binary) },
  });
  assert.equal(session.binary, binary);
  t.after(() => session.close());
  return session;
}

const grant = "0123456789abcdef".repeat(4);

test("the CLI gets literal argv, with cell source and producer grants only on stdin", async (t) => {
  const session = cli(t, `
    const [name, json, command, ...rest] = args;
    if (name !== "--session=-test" || json !== "--json") process.exit(2);
    if (command === "exec" && rest.join() === "-" && input === "print('hello')\\n") {
      reply({text:"hello"});
    } else if (command === "route" && rest.join() === "--,-build"
        && input === "0123456789abcdef".repeat(4)
        && !JSON.stringify(process.env).includes(input)) {
      reply({route:rest[1], deadline_ms:1234, durable:false});
    } else if (command === "bg" && !input) {
      reply({text: JSON.stringify(rest)});
    }
  `);
  assert.equal(await session.execute("print('hello')\n"), "hello");
  const route = await session.route("-build", grant);
  assert.ok(route.ok);
  assert.equal(route.route, "-build");
  const command = "-literal $(printf unexpanded) ; echo 'two words'";
  const started = await session.bg(command, { route: "-build" });
  assert.deepEqual(JSON.parse(started.text), ["--route=-build", "--", command]);
});

test("a language selects a kernel without exposing code in argv", async (t) => {
  const session = cli(t, `
    reply({text: JSON.stringify([args.slice(2),input])});
  `);
  assert.deepEqual(JSON.parse(await session.execute("let x = 42;", { language: "rust" })),
    [["exec", "--lang", "rust", "-"], "let x = 42;"]);
  assert.deepEqual(JSON.parse(await session.execute("x := 42", { language: "go" })),
    [["exec", "--lang", "go", "-"], "x := 42"]);
  const opts = { language: "ts" } as const;
  assert.deepEqual(JSON.parse((await session.inspect("-x", opts)).text)[0], ["inspect", "--lang", "ts", "--", "-x"]);
  assert.deepEqual(JSON.parse((await session.interrupt(opts)).text)[0], ["interrupt", "--lang", "ts"]);
  assert.deepEqual(JSON.parse((await session.reset(opts)).text)[0], ["reset", "--lang", "ts"]);
  assert.deepEqual(JSON.parse((await session.languages()).text)[0], ["doctor", "--languages"]);
  assert.deepEqual(JSON.parse((await session.languages({ language: "python" })).text)[0], ["doctor", "--lang", "python"]);
});

test("reject grant-shaped labels, malformed parameters and source argv before launch", async () => {
  const session = new Session({ name: "named", binary: "/nonexistent-irippybox-cli" });
  for (const label of [grant, ` ${grant.toUpperCase()}\n`, "a/b", "a\n"]) {
    await assert.rejects(session.route(label, grant), TypeError);
    await assert.rejects(session.bg("true", { route: label }), TypeError);
    await assert.rejects(session.request("bg", [`--route=${label}`, "--", "true"]), TypeError);
  }
  await assert.rejects(session.request("exec", ["print('source')"]), TypeError);
  await assert.rejects(session.request("exec", ["--lang", "ts", "private"], {stdin: ""}), TypeError);
  await assert.rejects(session.request("exec", ["--lang", "private", "-"], {stdin: ""}), TypeError);
  await assert.rejects(session.request("route", [grant]), TypeError);
  await assert.rejects(session.verify("x", { show: true, fresh: true }), TypeError);
  await assert.rejects(session.result(1, { grep: "x", tail: 2 }), TypeError);
  await assert.rejects(session.result(1, { limit: 1 }), TypeError);
  await assert.rejects(session.result(1, { offset: 0, limit: 65_537 }), RangeError);
  await assert.rejects(session.result(1, { waitMs: 10, tail: 1 }), TypeError);
  await assert.rejects(session.result(1, { waitMs: 5_001 }), RangeError);
  await assert.rejects(session.job(1).wait(0), TimeoutError);
  assert.throws(() => session.job(Number.MAX_SAFE_INTEGER + 1), RangeError);
  assert.throws(() => new Session({ name: "two words" }), TypeError);
  assert.throws(() => new Session({ timeoutMs: 0 }), RangeError);
  await assert.rejects(session.jobs(), /ENOENT/);
  await session.close();
});

test("route errors omit echoed secrets, even inside valid JSON or nested errors", async (t) => {
  const session = cli(t, `
    console.error(input);
    if (args.at(-1) === "invalid") console.log(input);
    if (args.at(-1) === "json") reply({ok:false, text:"denied", nested:{grant:input}});
    process.exitCode = 1;
  `);
  for (const label of ["invalid", "json", "empty"]) {
    await assert.rejects(session.route(label, grant), (error) => {
      assert.ok(error instanceof IrippyboxError);
      assert.doesNotMatch(inspect(error, { depth: null, showHidden: true }), new RegExp(grant));
      return true;
    });
  }
});

test("missing CLI or working directory gives actionable advice without disclosing input", async () => {
  for (const options of [
    { binary: "/missing-private-executable" },
    { binary: process.execPath, cwd: "/missing-private-directory" },
  ]) {
    await assert.rejects(withSession((s) => s.execute("private-source"), options), (error) => {
      assert.ok(error instanceof IrippyboxError);
      assert.match(error.message, /ENOENT.*IRIPPYBOX_BIN.*cwd/);
      assert.doesNotMatch(inspect(error, { showHidden: true }), /private-/);
      return true;
    });
  }
});

test("close trusts no_session and consults the old English prefix only without a code", async (t) => {
  const stub = cli(t, `
    if (args[2] === "stop") {
      const name = args[0].split("=")[1];
      if (name === "gone") reply({ok:false, error_code:"no_session", text:"already gone"});
      else if (name === "legacy") reply({ok:false, text:"no active session here"});
      else reply({ok:false, error_code:"busy", text:"no active session here"});
      process.exitCode = 1;
    } else reply({jobs:[]});
  `);
  for (const name of ["gone", "legacy", "busy"]) {
    const session = new Session({ binary: stub.binary, cwd: stub.cwd, name, autoStop: true, env: {} });
    await session.jobs();
    if (name === "busy") {
      await assert.rejects(session.close(), (error) =>
        error instanceof IrippyboxError && error.reply?.error_code === "busy");
      assert.ok((await session.jobs()).ok);
    } else {
      await session.close();
      await assert.rejects(session.jobs(), /closed/);
    }
  }
});

test("deadline bounds a single poll, and aborts do not echo a private reason", async (t) => {
  const session = cli(t, `setInterval(() => {}, 1000);`);
  await assert.rejects(session.job(1).wait(75), { name: "TimeoutError", message: "job 1 wait timed out" });
  await assert.rejects(session.route("timeout", grant, { timeoutMs: 75 }), (error) => {
    assert.ok(error instanceof TimeoutError);
    assert.doesNotMatch(inspect(error), new RegExp(grant));
    return true;
  });
  const controller = new AbortController();
  const pending = session.route("aborting", grant, { signal: controller.signal });
  controller.abort(grant);
  for (const result of [pending, session.route("aborted", grant, { signal: controller.signal })]) {
    await assert.rejects(result, (error) => {
      assert.ok(error instanceof Error && error.name === "AbortError");
      assert.doesNotMatch(inspect(error), new RegExp(grant));
      return true;
    });
  }
  assert.equal(session.timeoutMs, 30_000);
});

test("a timeout after CLI exit but before stdout closes remains a TimeoutError", async (t) => {
  // The CLI exits successfully while a short-lived descendant still owns stdout.
  // A deadline must not pass that empty, unfinished reply to the JSON parser.
  const session = cli(t, `
    import { spawn } from "node:child_process";
    const holder = spawn(process.execPath, ["-e", "setTimeout(() => {}, 800)"], {
      stdio: ["ignore", "inherit", "ignore"],
      // On Windows, any other child ends together with its Node, and the folder
      // of a running program cannot be removed.
      detached: true,
      cwd: "/",
    });
    holder.unref();
  `);
  await assert.rejects(session.job(1).wait(250), TimeoutError);
});

test("application errors retain JSON, while malformed replies reject", async (t) => {
  const session = cli(t, `
    if (args[2] === "exec") {
      reply({ok:false, error_code:"cell_error", text:"private cell failed", truncated:true});
      process.exitCode = 1;
    } else if (args[2] === "result") {
      reply({id:1, status:"unknown"});
    } else if (["share", "bg"].includes(args[2])) {
      reply({});
    } else {
      console.log("[]");
    }
  `);
  const reply = await session.executeResult("pass");
  assert.deepEqual(reply, { ok: false, error_code: "cell_error", text: "private cell failed", truncated: true });
  await assert.rejects(session.execute("pass"), (error) => {
    assert.ok(error instanceof IrippyboxError);
    assert.deepEqual(error.reply, reply);
    assert.equal(error.errorCode, "cell_error");
    assert.match(error.message, /\(cell_error\)$/);
    assert.doesNotMatch(String(error) + inspect(error) + JSON.stringify(error), /private cell/);
    return true;
  });
  await assert.rejects(session.inspect(), IrippyboxError);
  await assert.rejects(session.start("true"), /invalid job ID/);
  await assert.rejects(session.share(1, "reader"), /no reference/);
  await assert.rejects(session.job(1).wait(1_000), /invalid job result/);
});

test("only a structured application failure may accompany a nonzero exit", async (t) => {
  const session = cli(t, `
    const [status, outcome] = args.at(-1).split("-");
    process.exitCode = Number(status);
    reply({ ok: outcome === "ok", text: "private output" });
  `);
  for (const value of ["1-ok", "2-ok", "2-failure", "127-failure"]) {
    await assert.rejects(session.inspect(value), (error) => {
      assert.ok(error instanceof IrippyboxError);
      assert.equal(error.reply, undefined);
      assert.doesNotMatch(inspect(error), /private output/);
      return true;
    });
  }
  assert.equal((await session.inspect("1-failure")).ok, false);
});

test("a CLI cannot inject text into an error message through an unknown error code", async (t) => {
  const session = cli(t, `
    reply({ok:false, error_code:input, text:input});
    process.exitCode = 1;
  `);
  await assert.rejects(session.execute("private-code"), (error) => {
    assert.ok(error instanceof IrippyboxError);
    assert.equal(error.errorCode, undefined);
    assert.doesNotMatch(String(error) + inspect(error), /private-code/);
    return true;
  });
});

/** Record real CLI invocations and return the next scripted job summary. */
function waitCli(t: TestContext, summaries: object[], timeoutMs?: number) {
  const session = cli(t, `
    import { appendFileSync } from "node:fs";
    appendFileSync("calls", JSON.stringify(args.slice(2)) + "\\n");
    const count = readFileSync("calls", "utf8").trim().split("\\n").length;
    const next = ${JSON.stringify(summaries)}[count - 1];
    if (!next) process.exit(2);
    if (next.ok === false) process.exitCode = 1;
    reply({ id: 7, run_id: "original", status: "running", returncode: null, ...next });
  `, timeoutMs);
  const calls = (): string[][] => readFileSync(join(session.cwd, "calls"), "utf8")
    .trim().split("\n").map((line) => JSON.parse(line));
  return { session, calls };
}

const done = { status: "completed", returncode: 0 };

test("wait negotiates using a summary, caps each server wait and never resubmits", async (t) => {
  const { session, calls } = waitCli(t, [{}, { max_wait_ms: 10_000 }, { max_wait_ms: 250 }, done]);
  const job = await session.start("build");
  assert.equal((await job.wait()).status, "completed");
  assert.deepEqual(calls(), [
    ["bg", "--", "build"],
    ["result", "7"],
    ["result", "7", "--wait-ms", "5000"],
    ["result", "7", "--wait-ms", "250"],
  ]);
});

test("bounded server waits leave room under both timeout budgets", async (t) => {
  for (const [timeoutMs, wait] of [[2_000, 10_000], [10_000, 2_000]] as const) {
    const { session, calls } = waitCli(t, [{ max_wait_ms: 5_000 }, done], timeoutMs);
    await session.job(7).wait(wait);
    const requests = calls();
    assert.equal(requests.length, 2);
    assert.deepEqual(requests[1]?.slice(0, 3), ["result", "7", "--wait-ms"]);
    const requested = Number(requests[1]?.[3]);
    assert.ok(requested > 0 && requested <= Math.min(timeoutMs, wait) / 2);
  }
});

test("older or malformed summaries fall back to plain result requests", async (t) => {
  const { session, calls } = waitCli(t, [{}, { max_wait_ms: "5000" }, { max_wait_ms: -1 }, done]);
  assert.equal((await session.job(7).wait(5_000)).status, "completed");
  assert.deepEqual(calls(), Array(4).fill(["result", "7"]));
});

test("wait rejects a reused numeric ID after start or after the first snapshot", async (t) => {
  for (const started of [false, true]) {
    const { session, calls } = waitCli(t, [{ max_wait_ms: 5_000 }, { ...done, run_id: "replacement" }]);
    const job = started ? await session.start("build") : session.job(7);
    await assert.rejects(job.wait(), { name: "IrippyboxError", errorCode: "run_changed" });
    assert.equal(calls().length, 2);
  }
});

test("a guarded handle supplies the run ID for every operation", async (t) => {
  const { session, calls } = waitCli(t, [
    { run_id_guard: true }, {}, {}, {}, {}, {},
    { receipt: { version: 1, job_id: 7, run_id: "original" } }, {}, { reference: "owner/ref" },
    { max_wait_ms: 5_000 }, done,
  ]);
  const job = await session.start("build");
  assert.equal(job.runId, "original");
  await job.result();
  await job.tail(2);
  await job.grep("failure");
  await job.lines(3, 4, { stderr: true });
  await job.read(10, { limit: 2 });
  const receipt = await job.receipt();
  assert.ok(receipt.ok && receipt.receipt.run_id === job.runId && receipt.receipt.job_id === job.id);
  await job.cancel();
  assert.equal(await job.share("reader"), "owner/ref");
  await job.wait();
  const id = ["7", "--run-id=original"];
  assert.deepEqual(calls(), [
    ["bg", "--", "build"],
    ["result", ...id],
    ["result", ...id, "--tail", "2"],
    ["result", ...id, "--grep=failure"],
    ["result", ...id, "--start", "3", "--end", "4", "--stderr"],
    ["result", ...id, "--offset", "10", "--limit", "2"],
    ["receipt", ...id],
    ["cancel", ...id],
    ["share", ...id, "--to=reader", "--ttl", "600"],
    ["result", ...id],
    ["result", ...id, "--wait-ms", "5000"],
  ]);
});

test("invalid or missing run IDs never degrade to an unguarded handle", async (t) => {
  const session = cli(t, `
    if (args[2] !== "bg") process.exit(2);
    const id = args.at(-1);
    reply({id:7, run_id_guard:true, run_id:id === "missing" ? undefined : id});
  `);
  assert.throws(() => new Job(session, 7, undefined, true), TypeError);
  await assert.rejects(session.bg("missing"), /invalid job run ID/);
  for (const id of ["", " ", "invalid/id", grant]) {
    assert.throws(() => session.job(7, id), TypeError);
    assert.throws(() => new Job(session, 7, id), TypeError);
  }
  for (const command of ["missing", "", "invalid/id"]) {
    await assert.rejects(session.start(command), /invalid job run ID/);
  }
});

test("inconsistent receipts reject without exposing evidence or binding the handle", async (t) => {
  const receipt = { version: 1, job_id: 7, run_id: "original", evidence: "private evidence" };
  const invalid = [
    {}, { receipt: null }, { receipt: { ...receipt, job_id: 8 } },
    { receipt: { ...receipt, run_id: "other" } }, { id: 8, receipt: { ...receipt, job_id: 8 } },
    { ok: false, receipt },
  ];
  const { session } = waitCli(t, [...invalid, { receipt }, {
    run_id: "other", receipt: { ...receipt, run_id: "other" },
  }]);
  const job = session.job(7);
  for (const _ of invalid) {
    await assert.rejects(job.receipt(), (error) => {
      assert.ok(error instanceof IrippyboxError);
      assert.equal(error.reply, undefined);
      assert.doesNotMatch(inspect(error, { showHidden: true }), /private evidence/);
      return true;
    });
    assert.equal(job.runId, undefined);
  }
  assert.ok((await job.receipt()).ok);
  assert.equal(job.runId, "original");
  const changed = await job.receipt();
  assert.ok(!changed.ok && changed.error_code === "run_changed");
  assert.equal("receipt" in changed, false);
});

test("a numeric handle learns the guard from a result and preserves run_changed", async (t) => {
  const changed = { ok: false, error_code: "run_changed", text: "number reused" };
  const { session, calls } = waitCli(t, [{ run_id_guard: true }, changed, changed, changed, changed, {}]);
  const job = session.job(7);
  assert.equal(job.runId, undefined);
  await job.tail();
  assert.equal(job.runId, "original");
  for (const reply of [await job.result(), await job.receipt(), await job.cancel()]) {
    assert.ok(!reply.ok && reply.error_code === "run_changed");
  }
  await assert.rejects(job.wait(), { name: "IrippyboxError", errorCode: "run_changed" });
  await session.cancel(7);
  assert.deepEqual(calls(), [
    ["result", "7", "--tail", "20"],
    ["result", "7", "--run-id=original"],
    ["receipt", "7", "--run-id=original"],
    ["cancel", "7", "--run-id=original"],
    ["result", "7", "--run-id=original"],
    ["cancel", "7"],
  ]);
});

test("legacy preflight refuses to cancel or share a replacement run", async (t) => {
  const replacement = { run_id: "replacement" };
  const { session, calls } = waitCli(t, [
    { run_id_guard: "true" }, replacement,
    { ...replacement, receipt: { version: 1, job_id: 7, run_id: "replacement" } },
    replacement, replacement,
  ]);
  const job = await session.start("build");
  for (const reply of [await job.tail(), await job.receipt(), await job.cancel()]) {
    assert.deepEqual(reply, { ok: false, error_code: "run_changed", text: "job run_id changed" });
  }
  await assert.rejects(job.share("reader"), { errorCode: "run_changed" });
  assert.deepEqual(calls(), [
    ["bg", "--", "build"], ["result", "7", "--tail", "20"], ["receipt", "7"],
    ["result", "7"], ["result", "7"],
  ]);
});

test("aborting the fallback delay keeps the caller's reason out of the error", async (t) => {
  const { session, calls } = waitCli(t, [{}]);
  const controller = new AbortController();
  const job = session.job(7);
  const result = job.result.bind(job);
  job.result = async (options) => {
    const first = await result(options);
    setImmediate(() => controller.abort(grant));
    return first;
  };
  await assert.rejects(job.wait(5_000, { signal: controller.signal }), (error) => {
    assert.ok(error instanceof Error && error.name === "AbortError");
    assert.equal(error.cause, undefined);
    assert.doesNotMatch(inspect(error, { showHidden: true }), new RegExp(grant));
    return true;
  });
  assert.deepEqual(calls(), [["result", "7"]]);
});

test("aborting a negotiated wait disconnects only its CLI request", async (t) => {
  const session = cli(t, `
    import { writeFileSync } from "node:fs";
    if (args[2] !== "result") writeFileSync("unexpected", args[2]);
    if (args.includes("--wait-ms")) {
      writeFileSync("waiting", "");
      setInterval(() => {}, 1_000);
    } else {
      reply({id:7, run_id:"live", returncode:null, status:"running", max_wait_ms:5000});
    }
  `);
  const controller = new AbortController();
  const watcher = watch(session.cwd, (_, file) => {
    if (file === "waiting") controller.abort();
  });
  try {
    const job = session.job(7);
    await assert.rejects(job.wait(5_000, { signal: controller.signal }), { name: "AbortError" });
    const result = await job.result();
    assert.ok(result.ok && result.status === "running");
    assert.throws(() => readFileSync(join(session.cwd, "unexpected")), { code: "ENOENT" });
  } finally {
    watcher.close();
  }
});
