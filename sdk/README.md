# irippybox clients

Use a client when a script, editor or agent needs to keep interpreter state, run a build once and
inspect the result later. A coding agent that already uses the MCP server can work directly
with its tools. It doesn't need a client library.

All four clients start the local `irippybox` CLI with structured arguments and read JSON.
They need the [RC7 executable for Linux, macOS or Windows](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7)
and Python 3.11 or newer. Put the executable on `PATH` or set `IRIPPYBOX_BIN` to its absolute
path. Run `irippybox doctor` to check the interpreter. Set `IRIPPYBOX_PYTHON` to choose another.

## Choose a client

Choose the SDK for the program you are writing. Every client can run cells in all seven
languages. For example, a Python script can run Go cells in a session shared with an agent.
Run `irippybox sdk` for downloads and guides that match your executable.

| Client | Good for | Install from the matching release |
|---|---|---|
| [Python 3.11+](python/README.md) | Scripts and asyncio agents | Use the bundled package or `python3 -m pip install ./irippybox-0.9.0rc7-py3-none-any.whl` |
| [TypeScript and JavaScript](typescript/README.md) | Node.js 22.18+ tools and editor extensions | `npm install ./irippybox-0.9.0-rc.7.tgz` |
| [Rust 1.88+](rust/README.md) | Synchronous applications that need typed status and errors | `cargo add irippybox-sdk --git https://github.com/horus14-wq/irippybox --tag v0.9.0-rc7` |
| [Go 1.22+](go/README.md) | Command-line tools with context cancellation | `go get github.com/horus14-wq/irippybox/sdk/go@v0.9.0-rc7` |

Download the wheel or npm tarball and its `.sha256` file from the release before running the local
install command. Check it with `sha256sum --check *.sha256` in that directory. The Rust and Go clients use the source tags. Python, Node and Go have no external
runtime library dependencies. Rust uses Serde, serde_json and getrandom.

## Select a language

Python is the default. All four clients can execute, inspect, interrupt and reset a
specific kernel. JavaScript and TypeScript share one Node process and reset together.
The Go SDK needs Go 1.22+. Setting up the Go kernel requires Go 1.26+. Go uses
[iXGo with optional compiled packages](../GUIDE.md#go-cells-and-compiled-packages). Julia, Rust and
experimental Mojo each have a separate Jupyter kernel. Run `irippybox doctor --languages`
and preview any missing dependencies with `irippybox setup --lang NAME`. See the
[runtime guide](../GUIDE.md#optional-languages) for installation and interrupt behavior.

| Client | Query installed runtimes | Evaluate a JavaScript cell |
|---|---|---|
| Python | `session.languages()` | `session.execute("6 * 7", language="js")` |
| TypeScript | `await session.languages()` | `await session.execute("6 * 7", {language: "js"})` |
| Rust | `session.languages()` | `session.kernel(Language::JavaScript).execute("6 * 7")` |
| Go | `s.Languages(ctx)` | `s.Kernel(irippybox.JavaScript).Execute(ctx, "6 * 7")` |

## How a session works

1. Open a session. A generated name keeps the work separate and the client's cleanup stops it.
   To reconnect or collaborate, use a chosen name and the same working directory and settings.
   Closing a named client leaves the session running by default.
2. Execute a cell and reuse its variables in later calls. Keep large data in the interpreter.
   For a long command, start a background job and save its job ID and run ID.
3. Wait for completion or do other work. A wait deadline ends your wait and leaves the job
   running. Keep the session alive if you need to return to the job. A timed-out code execution
   can have side effects. Inspect state before retrying.
4. Check the status and exit code. Search by literal text or fetch a small numbered range.
   Check both selection and stream truncation flags. For a verification recipe, inspect the
   receipt's coverage verdict as well.
5. Share only what the recipient needs. The [handoff guide](../GUIDE.md#individual-and-shared-sessions)
   explains how to grant a short-lived receipt to one live local session. MAIRC is optional.

Job numbers can repeat after a session restarts. With matching binaries, handles returned
at launch send the original run ID on each request. A stale handle gets `run_changed` before
it can read, cancel or share a replacement job. Older binaries can only check separately
before a change. Keep the CLI and session supervisor up to date for atomic checks.

To return to a specific run, reconnect to the original named session and use the saved identity.

| Client | Reconnect to the job |
|---|---|
| Python or asyncio | `session.job(job_id, run_id=run_id)` |
| TypeScript | `session.job(jobId, runId)` |
| Rust | `session.job_for_run(job_id, &run_id)?` |
| Go | `session.JobFrom(irippybox.JobInfo{ID: id, RunID: runID})` |

Developer mode runs with the current user's permissions. Only execute trusted code. Keep tokens
and grants out of logs, source code, messages and shared interpreters.

## Check a source checkout

Set `IRIPPYBOX_BIN` to the absolute path of a matching build. These checks run against real
local sessions. Use a fresh checkout for the npm install.

```sh
test "$("$IRIPPYBOX_BIN" --version | cut -d' ' -f2)" = "0.9.0-rc7" || exit 1
PYTHONPATH=tests python3 -B -m unittest test_sdk
(cd sdk/typescript && npm ci --ignore-scripts && npm run typecheck && npm test && npm run build)
(cd sdk/rust && cargo test --locked)
(cd sdk/go && go vet ./... && go test -race -count=1 ./...)
```

For skill replay and an optional fresh-agent trial, see the [evaluation instructions](../GUIDE.md#test-the-agent-skills).

For releases, tag the same commit with both `v0.9.0-rc7` and `sdk/go/v0.9.0-rc7`,
substituting the new version on both tags. Push them together. The release workflow
checks the nested Go module tag and publishes once x86-64 Linux and the packages pass. Every other
system adds its archive when its own tests pass. If one fails, run its failed job again to add it later.
