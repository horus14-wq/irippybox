# irippybox for Node.js

Run cells across calls, start background jobs, search their logs and inspect
verification receipts from TypeScript or JavaScript. This ESM client has no
runtime npm dependencies. It calls the local `irippybox --json` executable.

## Install

Use Node.js 22.18 or newer and Python 3.11 or newer on Linux, macOS or Windows. Download the CLI,
the npm tarball and the checksums from the
[v0.9.0-rc7 release](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7).
The npm version is `0.9.0-rc.7`. You can also [build from source](#develop-from-source).

Run the following commands in a fresh directory on x86-64 Linux.
For ARM64, set `archive=irippybox_linux_arm64.tar.gz`. On macOS, choose
`irippybox_darwin_arm64.tar.gz` for Apple silicon or `irippybox_darwin_amd64.tar.gz` for Intel, and
replace `sha256sum` with `shasum -a 256`. On Windows, install the CLI as the
[guide](https://github.com/horus14-wq/irippybox/blob/main/GUIDE.md#on-windows) shows, then
download the npm tarball and install it with `npm install`.

```sh
release=https://github.com/horus14-wq/irippybox/releases/download/v0.9.0-rc7
archive=irippybox_linux_amd64.tar.gz
sdk=irippybox-0.9.0-rc.7.tgz
curl -fLO "$release/$archive" &&
curl -fLO "$release/$sdk" &&
curl -fLO "$release/$archive.sha256" &&
curl -fLO "$release/$sdk.sha256" &&
sha256sum --check "$archive.sha256" "$sdk.sha256" &&
tar -xzf "$archive" --keep-old-files &&
export IRIPPYBOX_BIN="$PWD/irippybox/bin/irippybox" &&
npm install "./$sdk"
```

If you already have the CLI, install just the verified npm tarball. The client
uses the `binary` option, then `IRIPPYBOX_BIN`, then `irippybox` on `PATH`.
For an `ENOENT` error, check that the executable exists at the configured path
or on `PATH` and that the working directory (`cwd`) exists.

## Run a session

Save this as `example.mjs` and run `node example.mjs` in the same shell.

```js
import { withSession } from "irippybox";

await withSession(async (session) => {
  await session.execute("values = [6, 7]");
  console.log(await session.execute("values[0] * values[1]"));

  const job = await session.start("printf 'started\\nfinished\\n'");
  const final = await job.wait(10_000);
  console.log(final.status, final.returncode);

  const tail = await job.tail(1);
  if (tail.ok) console.log(tail.lines); // [{ line: 2, text: "finished" }]
});
```

The first cell or job starts the session. A generated name isolates its state
from other generated sessions. `withSession` closes the client on success or
failure and stops a generated session by default. Explicit names attach to
shared sessions and leave them running on close. Pass `{ autoStop: true }` to
stop a named session on close, or `{ autoStop: false }` to retain a generated
one. For a scoped named session pass the options after the callback.

```js
import { Session } from "irippybox";

const session = new Session({ name: "checks", cwd: ".", timeoutMs: 30_000 });
try {
  const job = await session.start("python3 -m unittest");
  console.log(session.name, job.id, job.runId); // Save all three for reconnection.
} finally {
  await session.close();
}
```

Reconnect using the same working directory, name and execution and storage
settings. Use `session.job(id, runId)` to reattach to the saved run. A bare
`session.job(id)` binds to the run on its first successful result or receipt.
Use `await session.stop()` before closing to explicitly stop the session for
everyone. A detached handle rejects `stop()`. Stopping the session clears all
kernels and ends running jobs. Job results and notes can
survive a restart with [opt-in storage](https://github.com/horus14-wq/irippybox/blob/main/GUIDE.md#keep-job-results-across-restarts).

**Run only trusted code.** Developer mode gives cells, recipes and shell jobs
your user permissions. A session name provides no access control. The client
launches the CLI without a shell and sends cell source on stdin. The
supervisor interprets `start(command)` as a shell command. Keep untrusted text
and secrets out of command strings. The optional `env` setting replaces the
entire child environment. By default the client snapshots `process.env` when
you create it.

## Select a language

Pass the same `language` option to `execute`, `executeResult`, `inspect`,
`interrupt` and `reset`. Python is the default. JS and TS share Node and reset
together. Julia, Rust and experimental Mojo use separate Jupyter kernels.
For Go, run `irippybox setup --lang go --apply` with Go 1.26+ and use
`await session.execute("n := 42", { language: "go" })`.

```js
import { withSession } from "irippybox";

await withSession(async (session) => {
  const report = await session.languages({ language: "ts" });
  if (!report.ok) throw new Error(report.text);
  await session.execute("const n: number = 21", { language: "ts" });
  console.log(await session.execute("n * 2", { language: "js" })); // 42
  await session.reset({ language: "ts" });
});
```

`await session.languages()` checks every runtime and keeps missing entries
in the report. Use `executeResult` to examine `interrupted`, `state_lost` and
`error_code` after cancellation.

## Jobs, deadlines and output

TypeScript timeouts use **milliseconds**. Python SDK timeouts use seconds.
Each CLI call defaults to 30,000 ms. Override it per call with `{ timeoutMs }`.
Pass `{ signal }` to cancel a request using an `AbortSignal`.

* `await job.wait(10_000, { signal })` waits for up to ten seconds. Omit the
  timeout to wait indefinitely. Zero expires immediately without a poll.
  The SDK uses server-side waits of up to five seconds when advertised.
  With an older CLI it polls at intervals that grow from 100 ms to one second.
  Each request also respects the CLI timeout.
  A terminal result can be `completed`, `failed`, `cancelled` or `interrupted`.
  Check `status` and `returncode`. A failed command still has a result.
* A wait that raises `TimeoutError` or `AbortError` leaves the job running.
  Call `await job.cancel()` to request cancellation of its process group, then
  `await job.wait()` for the final status. Closing an auto-stopped session
  ends its active jobs.
* A timeout or abort disconnects the CLI and can interrupt the running
  cell. A submitted operation may already have had effects. Check `jobs()`
  or `inspect()` before retrying. `session.interrupt({ language })` targets
  the selected kernel's active cell, which could belong to someone else.
* `job.result()` gets a snapshot. `job.tail(20)`, `job.grep("FAIL")` and
  `job.lines(2, 8)` return numbered excerpts. Line ranges are one-based and
  inclusive. Use `{ stderr: true }` as the last argument for the error stream.
  Check `selection_truncated` for omitted matches and `stdout_truncated` or
  `stderr_truncated` for omitted stream data. A complete tail can follow a gap.
* `await job.read(0, { limit: 4096 })` reads live bytes. Decode
  `Buffer.from(reply.data_base64, "base64")` for exact bytes. Inspect `gap`,
  `partial_line` and `eof` before advancing to `next_offset`.

### Job numbers after a restart

A restarted session can reuse a job number. A handle from `start()` saves
the original run ID. When the CLI advertises `run_id_guard: true`, it checks
that ID on every subsequent read, wait, cancel and share through the handle.
A mismatch returns `error_code: "run_changed"`. The checked methods `wait()`
and `share()` throw an `IrippyboxError` with that code.
The SDK rejects a receipt whose job number or run ID conflicts with its
surrounding reply before returning any evidence.

With older CLIs the SDK checks each reply and reads the current run ID before
cancelling or sharing a bound job. A restart between that check and the next
request can still redirect the operation. Use a CLI with server-side checking
if a restart is possible. Direct session calls with a bare job number such as
`session.cancel(id)` target whichever job currently has that number.
An explicit `{id, runId}` target requires a matching CLI and supervisor. A new CLI
returns `guard_unsupported` for an older supervisor. Save any needed state before
restarting that session. Keep the guard when retrying.

## Verification and continuity

CLI replies preserve their JSON field names. Check `reply.ok` before using
success fields. `execute()`, `start()`, `share()` and `job.wait()` throw
`IrippyboxError` on a refused request. Use `error.errorCode` to branch on a
recognized code. Inspect `error.reply` explicitly for the failure details.
The error message omits CLI output because it can contain
private source, paths or logs. The other structured methods preserve `ok: false`
and `text`, including verification failures. Missing executables, timeouts and
malformed replies reject the promise.

Use `reply.error_code` when available to handle failures programmatically.
Known codes are `job_not_found`, `job_not_running`, `run_changed`, `busy`, `no_session`,
`reference_unavailable`, `cell_error`, `interrupted` and `worker_lost`.
Older CLIs can omit the code. Closing an already absent session succeeds.

For a trusted `.irippybox/recipes/smoke.json` recipe, review
`await session.describe("smoke")` before running it. A successful process
exit can still leave expected checks skipped or missing.

```ts
const check = await session.verify("smoke", { wait: true, fresh: true });
if (!check.ok || check.receipt.checks.verdict !== "passed") {
  console.log(check.receipt?.checks, check.text);
} else {
  await session.progress("Smoke check passed");
  await session.handoff("Ready for review", {
    evidence: [`job:${check.id}`],
    nextAction: "Review the changes",
  });
}
```

Use `await job.receipt()` to examine checks, execution status and evidence
gaps. A `null` verdict means coverage was unmeasured. `session.resume()` returns
the latest handoff, progress, retained jobs and warnings.

| Task | Session methods |
| --- | --- |
| Check configuration and list state | `doctor()`, `sessions()`, `jobs()`, `inspect()`, `inspect(name)` |
| Run a cell | `execute(code, { language })` returns text. `executeResult(code, { language })` includes truncation and errors. Omit the options for Python. |
| Run a Python recipe | `run(recipe, args)` |
| Reset a kernel while retaining jobs | `reset({ language })` or `reset()` for Python |
| Use job IDs directly | `bg(command)`, `result(id, { grep: "error" })`, `receipt(id)`, `cancel(id)` |
| Preview or run a check | `describe(recipe)`, `verify(recipe, { wait, fresh })` |
| Record decisions | `progress(message)`, `handoff(summary, { evidence, decisions, openQuestions, nextAction })`, `resume()` |
| Read raw CLI JSON | `request("inspect", ["--", "values"])` |

## Share one result

With two live sessions in the same workspace, use
`const ref = await job.share(reader.name, { ttlSeconds: 600 })`
after the job finishes. `await reader.openResult(ref)` returns a compact
receipt without the command or logs. The owner can inspect `audit()` and
call `revoke(ref)`. The expiry is in seconds.

For optional [private completion routes](https://github.com/horus14-wq/irippybox/blob/main/GUIDE.md#private-completion-routes),
a trusted host registers a route and calls `await session.route("build", grant)`.
After a successful registration, use
`await session.start("make check", { route: "build" })` once. Only the label
goes into the command arguments. Keep the grant in private memory and out of
environment variables, shared cells and logs.

## Develop from source

From `sdk/typescript`, with the CLI available locally, run

```sh
npm ci
npm run typecheck
npm run build
IRIPPYBOX_BIN="$(command -v irippybox)" npm test
npm pack
```

The tests run in temporary workspaces without a live chat service. They use
`IRIPPYBOX_BIN`, then the repository's debug build if present, then `PATH`.

Licensed under [Apache 2.0](LICENSE).
