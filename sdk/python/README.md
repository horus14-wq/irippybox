# irippybox for Python

Run cells in persistent local interpreters, start shell jobs and inspect
their logs from synchronous scripts or asyncio applications. The SDK uses the
Python 3.11+ standard library and calls the local executable on Linux, macOS or Windows.

Download the matching executable and wheel from the
[RC7 release](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7). Install the wheel
and put the executable on `PATH`, or set `IRIPPYBOX_BIN` to its absolute path.

```sh
python3 -m pip install ./irippybox-0.9.0rc7-py3-none-any.whl
irippybox doctor
```

The wheel and the release archives include type information for both synchronous
and async clients. To use the bundled package directly, add the bundle's
`python/` directory to `PYTHONPATH`. Pass `binary=` to select an executable
for one client.

## Start a private session

```python
from irippybox import Session

with Session() as session:
    session.execute("numbers = [3, 5, 8]")
    print(session.execute("sum(numbers)"))  # 16
    job = session.start("printf 'first\\nlast\\n'")
    final = job.wait(timeout=10)
    print(job.id, final["status"], final["returncode"])
    print(job.tail(1)["text"])  # last
```

`Session()` generates a name and stops the session on context exit, including
its running jobs. `Session(name="work", cwd=".")` attaches to shared state and
leaves it running on exit. Use `auto_stop=True` only if you own that session.
Outside a context manager call `session.close()` or `await session.close()`
in a `finally` block. Closing a named client leaves the session available to
others by default. Call `stop()` on an open client to end the session for everyone.
Closing twice is safe. If shutdown fails, `close()` reports the failure and
you can retry. An already absent session counts as closed. If cleanup fails
while another exception is active, the SDK adds a note to that exception.

Clients share state when the OS user, working directory, name, storage, profile
and limits match. A name provides no access control. Developer mode runs cells
and shell commands with your user permissions. Keep secrets out of commands
and shared sessions.

## Select a language

Pass `language=` to `execute`, `execute_result`, `inspect`, `interrupt` and
`reset`. The default is Python. JavaScript and TypeScript share variables and reset together.
After `irippybox setup --lang go --apply` with Go 1.26+, use `session.execute("n := 40", language="go")`
and `session.execute("n+2", language="go")` to use a persistent iXGo worker.
Julia, Rust and experimental Mojo run in separate kernels. Use `session.languages()`
for all runtimes, or select one. Async clients await the same methods.

```python
from irippybox import Session

with Session() as session:
    report = session.languages("ts")
    if report["ok"]:
        session.execute("const value: number = 21", language="ts")
        print(session.execute("value * 2", language="js"))  # 42
    else:
        print(report["text"])
```

Check `interrupted`, `state_lost` and `error_code` on an unsuccessful
`execute_result` before retrying code that may already have run.

## Use asyncio

```python
import asyncio
from irippybox import AsyncSession

async def run():
    async with AsyncSession() as session:
        await session.execute("value = 42")
        job = await session.start("echo ready")
        print(await session.execute("value"))
        final = await job.wait(timeout=10)
        again = session.job(job.id, run_id=job.run_id)  # Local handle, no I/O
        lines = await again.grep("ready")
        print(final["returncode"], lines["text"])

asyncio.run(run())
```

Await every operation that talks to the CLI. `job(id)` creates a local handle
and checks the ID on the first query. Each kernel runs one cell at a time.
Job queries can proceed while a cell runs.
`await session.close()` lets submitted CLI requests finish before stopping
an owned session. Finish or cancel any longer-running tasks before closing.

## Wait, query and cancel

* `start(command)` returns a `Job` or `AsyncJob`. `bg(command)` keeps returning the
  original dictionary with the numeric `id`. Save the session name, directory and
  ID along with `job.run_id` to reconnect with
  `session.job(id, run_id=saved_run_id)` after a restart.
* `result()` returns the current status, including `running`. `wait(timeout=10)`
  waits for the job or raises `TimeoutError` after ten seconds. Omitting
  the timeout waits for completion. A wait timeout or cancelled wait leaves
  the job running. Use `cancel()` to request cancellation, then `wait()` for
  its final status. A failed command can return `ok=True` on a successful
  query. Inspect `status` and `returncode`.
* A wait uses server-side status requests of up to five seconds when the
  CLI advertises them. With older versions it backs off from 100 milliseconds
  to one second between queries.
* `tail(n=20)`, `grep(pattern)` and `lines(start=1, end=None)` return numbered
  `lines` and `text`. Searches are literal and line ranges are one-based and
  inclusive. Pass `stderr=True` to read the error stream. Check
  `selection_truncated` for an incomplete excerpt and `stdout_truncated` or
  `stderr_truncated` for an incomplete stream. A complete tail can survive
  a gap earlier in the log.
* `read(offset=0, limit=65536)` works during execution. Decode `data_base64`
  for exact bytes. Check `gap` before advancing to `next_offset`. The same
  options are available on `session.result(id, ...)` and `job.result(...)`.

A handle remembers the execution from `start()`, a supplied `run_id`, or its
first successful result or receipt query. With a current CLI and supervisor,
subsequent requests check that identity on the server, including `cancel()`
and `share()`.
A changed execution raises `IrippyboxError` with `error_code == "run_changed"`.
After reconnecting with a saved `run_id`, the client checks the first
snapshot before returning data or changing the job. A bare ID alone selects
the current job with that number. On older versions the SDK compares snapshots
and checks again immediately before cancelling or sharing. A restart between that check and
the action can still change the job. Upgrade both components when sessions
may restart concurrently.

Each CLI call has its own timeout, 30 seconds by default. Set
`Session(timeout=120)` or `AsyncSession(timeout=120)` for longer cells.
Cancelling an asyncio call or hitting a CLI timeout disconnects that request.
The supervisor can interrupt its cell or replace an unresponsive interpreter.
Check `inspect()`, `jobs()` and `resume()` before retrying work that may already
have had side effects. `interrupt()` targets the active Python cell.
Use `interrupt(language="go")` for Go. In a shared session, the active cell
in that kernel can belong to another client.

Replies are ordinary dictionaries with type hints. Check `ok` and `text`.
`execute_result(code)` also exposes `truncated` on cell output. The checked
methods `execute()`, `start()`, `share()` and `wait()` raise `IrippyboxError`
(a `RuntimeError`) on application failures. Check its optional `error_code`
or the original `reply` for details such as `retry_after_ms`. Older executables
may omit the code. The exception message omits CLI output. Its `reply`
can contain private cell output and should be kept out of logs.
Invalid JSON raises `RuntimeError`, a missing executable
raises `OSError` and a deadline raises `TimeoutError`.

## Verify a change and reconnect

In a trusted directory containing a valid `data.json`, save this recipe as
`.irippybox/recipes/smoke.json`.

```json
{"builtin": "json", "inputs": ["data.json"], "reusable": true}
```

```python
from irippybox import Session

with Session(name="checks") as checks:
    print(checks.describe("smoke")["text"])
    run = checks.verify("smoke")
    if not run["ok"]:
        raise RuntimeError("Verification could not start")
    job = checks.job(run["id"], run_id=run["run_id"])
    job.wait(timeout=30)
    report = job.receipt()
    if not report["ok"]:
        raise RuntimeError("Receipt unavailable")
    print(report["receipt"]["checks"]["verdict"])
    checks.handoff("Reviewed JSON", evidence=f"job:{job.id}")

with Session(name="checks") as peer:
    state = peer.resume()
    print(state["handoff"], state["warnings"])
```

Matching reusable checks can join a running job or reuse a passing receipt.
Use `fresh=True` for a new run. Avoid cancelling a shared check owned by
someone else. `verify("smoke", wait=True)` returns the receipt in a single CLI
call. Check coverage, skipped or missing checks, and output gaps before
accepting a result. A zero exit alone cannot prove coverage.

For a separate live reader, `job.share(to=reader.name, ttl=600)`
returns a temporary reference for `reader.open_result(reference)`. It exposes
a compact receipt without log text. The owner can call `revoke(reference)`.

To retain receipts, bounded output, progress and handoffs across stops, set
`IRIPPYBOX_STATE_DIR` to an absolute private directory before starting the
session and use the same setting on reconnect. The archive may contain
sensitive output. Stopping a session clears all kernels and ends running jobs.
See the [guide](https://github.com/horus14-wq/irippybox/blob/main/GUIDE.md)
for storage limits, execution profiles and sharing.
