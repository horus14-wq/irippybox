# irippybox for Rust

Run cells, inspect local shell jobs and share verification receipts from
a synchronous Rust program on Linux, macOS or Windows. The client invokes the irippybox executable
directly. It uses `serde` and `serde_json` to decode its replies and `getrandom` for session names.

Use Rust 1.88 or newer. Install the matching
[RC7 executable](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7) and Python
3.11+, then put `irippybox` on `PATH` or set `IRIPPYBOX_BIN` to its absolute path.
To use the released source from an existing Cargo project, run
`cargo add irippybox-sdk --git https://github.com/horus14-wq/irippybox --tag v0.9.0-rc7`.
With a local irippybox checkout beside your project, add the following dependency instead.

```toml
[dependencies]
irippybox-sdk = { path = "../irippybox/sdk/rust" }
```

## Run a cell and inspect a job

```rust
use irippybox_sdk::{Result, Session, Status};
use std::time::Duration;

fn main() -> Result<()> {
    let session = Session::new()?;
    session.execute("value = 21")?;
    println!("{}", session.execute("value * 2")?);

    let job = session.start("printf 'first\\nlast\\n'")?;
    let result = job.wait(Duration::from_secs(10))?;
    if result.status == Some(Status::Completed) {
        println!("job {} finished with {:?}", job.id(), result.returncode);
        println!("{}", job.tail(1)?.text);
    } else {
        println!("{}", job.stderr().tail(10)?.text);
    }
    session.stop()
}
```

`Session::new()` generates a private name and attempts to stop the session
on drop. `stop()` consumes the handle and reports shutdown errors. Stopping a
session ends its active jobs and clears every kernel for all clients.
`Session::named("work")?` shares a name and leaves that session running on drop.
Use `Session::builder()` to set `name`, `cwd`, `binary`, `timeout`, `stop_on_drop`
or `keep_running` before calling `build()?`.

Only run trusted code. Developer mode uses your permissions. A session name
provides no access control. Sessions can share state when the OS user,
working directory, name, storage, profile and limits match.

## Select a language

Use a borrowed kernel handle to select a language without affecting other calls.
The default is Python. JavaScript and TypeScript share Node and reset together. Julia, Rust and
experimental Mojo run in separate kernels. With Go 1.26+ installed, run
`irippybox setup --lang go --apply` and select `session.kernel(Language::Go)`.

```rust
use irippybox_sdk::{Language, Result, Session};

fn main() -> Result<()> {
    let session = Session::new()?;
    let js = session.kernel(Language::JavaScript);
    js.doctor()?;
    js.execute("const n = 21")?;
    assert_eq!(js.execute("n * 2")?, "42");
    js.reset()?;
    session.stop()
}
```

The same handle supports `inspect`, `interrupt` and `execute_result`.
`session.languages()` checks all seven languages. If any are missing, match
`Error::Rejected(reply)` to inspect `reply.languages`. Rejected cells can
carry `interrupted` and `state_lost`.

## Reconnect and handle timeouts

A `Job` borrows its `Session` and cannot outlive it. For a named session,
save just the job number and execution ID. A complete reply can contain
private output. After launch or the first successful query, take an owned copy.

```rust
let id = job.id();
let run_id = job.run_id().ok_or(irippybox_sdk::Error::InvalidReply)?.to_owned();
```

Reopen the same session in the same directory and use
`session.job_for_run(id, &run_id)?`. The client checks the first snapshot
before returning output, cancelling or sharing.

If you already have a launch, result or verification reply in memory,
`session.job_from(&reply)?` creates a handle for that execution without
submitting another command. The handle can outlive the reply.

If you only save the number from `job.id()`, you can reconnect with
`session.job(id)?`. A bare ID selects the current job with that number.
Use `jobs()?` to list retained jobs.

A handle and its clones remember the execution from launch or the first
successful result or receipt query. With a current CLI and supervisor, the
server checks the identity on every subsequent request, including cancellation
and sharing. A changed execution returns `Error::RunChanged`. With older
versions, the SDK compares snapshots and checks again immediately before
cancelling or sharing. A restart between that check and the action can still
change the job. Upgrade both components if sessions may restart concurrently.

Each CLI request has a 30-second default timeout. `job.wait(duration)`
also applies a single deadline across all status queries. It uses server
waits of up to five seconds when advertised and backs off from 100 milliseconds
to one second between queries on older CLIs. `Error::Timeout`
leaves the job available to inspect or cancel. Use `job.cancel()?` to stop
the process group and `job.wait(duration)?` to observe its final status.
Keep the session running if you intend to reconnect after a wait timeout.

A timeout disconnects the affected CLI call and can interrupt its running
cell. Code may already have had side effects. Inspect the selected kernel,
`jobs()?` and `resume()?` before retrying. `session.interrupt()?` targets Python.
Use `session.kernel(Language::Go).interrupt()?` for Go.

* `job.result()?` gives the current status. A query can succeed for a failed
  command. Inspect `status` and `returncode` separately.
* `tail(n)`, `grep(pattern)` and `lines(start, end)` include numbered lines.
  Matching is literal and line ranges are one-based and inclusive. Check
  `selection_truncated` for the excerpt and `stdout_truncated` or
  `stderr_truncated` for the whole stream. Prefix a query with `job.stderr()`
  to select diagnostics.
* `read(offset, limit)` reads up to 65,536 bytes, even during execution.
  Use `data_base64` for exact bytes and check `gap` before advancing to
  `next_offset`.
* `Error::Rejected(reply)` preserves application failures and retry hints.
  Inspect `reply.error_code` when present. The error's `Display` and `Debug`
  omit the raw reply. Keep `reply.text` and the reply's own debug output
  private. Extra JSON fields are available in `reply.fields`.

## Verify and share

Inspect a trusted workspace check with `session.describe("smoke")?`. A
reusable verification may join a matching running job or reuse a passing
receipt. To wait in one CLI call, use
`session.verify_with("smoke", VerifyOptions { wait: true, fresh: false })?`.
Alternatively, pass the reply from `session.verify("smoke")?` to
`session.job_from(&reply)?` and apply your own wait deadline.
Avoid cancelling another client's shared check.

Inspect `job.receipt()?.receipt` for the verdict, declared checks and gaps in
the captured evidence. A zero exit alone cannot establish coverage.
`job.share(reader.name(), Duration::from_secs(600))?` grants another live
session temporary access to a compact receipt through
`reader.open_result(&reference)?`. Revoke the grant with
`session.revoke(&reference)?`.

Use `progress`, `handoff` and `resume` to record evidence and revisit warnings.
For recovery across session stops, set `IRIPPYBOX_STATE_DIR` to the same private
absolute directory for every caller. Retained job output can contain secrets.
Stopping a session clears all kernels and ends running jobs.

## Test the client

From this directory, with `IRIPPYBOX_BIN` set to the matching executable,
run `env -u IRIPPYBOX_STATE_DIR cargo test --locked` to test session restarts
without retained jobs. For checks that use only local stand-ins, run
`cargo test --locked --lib`.
