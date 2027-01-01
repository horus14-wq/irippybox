# irippybox for Go

Run cells in persistent interpreters and follow shell jobs from Go. The client uses
the standard library and the local CLI's JSON interface. It needs Go 1.22+, Python 3.11+ on Linux, macOS or Windows,
and a matching [RC6 executable](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc6).
Set `IRIPPYBOX_BIN` to its path or put it on `PATH`. To select a Python environment, set
`IRIPPYBOX_PYTHON` to the interpreter's absolute path.

## Install

From your application's Go module, use the module version corresponding to the repository
tag `sdk/go/v0.9.0-rc6`.

```sh
go get github.com/horus14-wq/irippybox/sdk/go@v0.9.0-rc6
```

To try a local checkout before installing from a tag, use a local replacement in your application.

```sh
go mod edit -replace github.com/horus14-wq/irippybox/sdk/go=/path/to/irippybox/sdk/go
go get github.com/horus14-wq/irippybox/sdk/go
```

## Run a cell and wait for a job

```go
package main

import (
    "context"
    "errors"
    "fmt"
    "log"
    "time"

    irippybox "github.com/horus14-wq/irippybox/sdk/go"
)

func run() (err error) {
    ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
    defer cancel()
    s, err := irippybox.New(irippybox.Options{})
    if err != nil {
        return err
    }
    defer func() { err = errors.Join(err, s.Close()) }()

    if _, err := s.Execute(ctx, "values = [3, 5, 8]"); err != nil {
        return err
    }
    job, err := s.Start(ctx, "printf 'checked\\n'")
    if err != nil {
        return err
    }
    total, err := s.Execute(ctx, "print(sum(values))")
    if err != nil {
        return err
    }
    fmt.Print(total)

    result, err := job.Wait(ctx)
    if err != nil {
        return err
    }
    if result.Status != irippybox.Completed || result.ReturnCode == nil || *result.ReturnCode != 0 {
        return fmt.Errorf("job %d ended with status %s", job.ID(), result.Status)
    }
    tail, err := job.Tail(ctx, 1, irippybox.Stdout)
    if err != nil {
        return err
    }
    fmt.Println(tail.Text)
    return nil
}

func main() {
    if err := run(); err != nil {
        log.Fatal(err)
    }
}
```

The example prints `16` and `checked`. Only run trusted code. Developer mode uses your account's
permissions. The SDK sends cell source on stdin and launches the CLI directly. The supervisor
executes `Start` and `BG` command strings in a shell. Keep untrusted values and secrets out of
those strings and other command arguments.

## Select a language

Select a kernel without changing the default Python interpreter. JavaScript and
TypeScript share Node and reset together. Julia, Rust and experimental Mojo run in separate kernels.
To execute Go cells, build the iXGo worker with Go 1.26+ and `irippybox setup --lang go --apply`.
Then use `s.Kernel(irippybox.Go)`. The worker can include compiled packages.
To call other languages from a Go program, only the SDK's Go 1.22+ requirement applies.
Inside the example's `run` function, use the same session and context.

```go
js := s.Kernel(irippybox.JavaScript)
if _, err := js.Doctor(ctx); err != nil {
    return err
}
if _, err := js.Execute(ctx, "const n = 21"); err != nil {
    return err
}
answer, err := js.Execute(ctx, "n * 2")
if err != nil {
    return err
}
fmt.Println(answer) // 42
```

The handle also supports `Inspect`, `Interrupt`, `Reset` and `ExecuteResult`.
Check `Interrupted` and `StateLost` on failed cells. `s.Languages(ctx)` returns
a report for all seven languages, including unavailable entries on a command error.

## Sessions and cancellation

- `Options{}` generates a unique name. Defer `Close()` to stop that session and its jobs.
  Set `Name` to attach to a shared session in the same `Dir` with matching profile and storage
  settings. Anyone sharing the session can inspect its data and run code. For a named session,
  `Close()` detaches only this handle. Call `Stop(ctx)` before closing to end it for everyone.
  If `Close` detaches the handle first, `Stop` returns `irippybox.ErrClosed`.
- `New` snapshots the working directory and environment. Override `Options.Binary` to select the CLI.
  `Options.Env` supplies the entire child environment. Relative executable paths containing a slash
  resolve against the caller's directory before entering `Dir`.
- `Options.Timeout` defaults to 30 seconds per CLI invocation. Pass a context deadline to bound
  the total wait. After an immediate status check, `job.Wait(ctx)` lets the supervisor wait for
  completion in intervals up to five seconds. Older CLIs use local checks starting 100 ms apart
  and backing off to one second.
- A cancelled request disconnects its CLI process and can interrupt its running cell.
  Cancelling `job.Wait(ctx)` leaves the job running. Call `job.Cancel(ctx)` with a live context
  to stop the process group. `s.Interrupt(ctx)` targets the active Python cell.
  Use `s.Kernel(irippybox.Go).Interrupt(ctx)` for Go.
- Calls never retry submissions. On a timeout or lost reply, inspect `s.Jobs(ctx)` or
  `s.Resume(ctx)` before submitting more work.

## Reattach safely

Sessions can reuse a job number after restarting. Keep the handle returned by `s.Start` or
reattach with `s.JobFrom(info)` using a saved `JobInfo` from `Jobs`, `Resume`, `BG` or `Verify`.
Use `s.Job(id)` when you mean the current job at that number. Its first successful read binds
the handle to that run. Calling `Cancel` or `Share` before that read uses the number alone.

When the CLI advertises `run_id_guard`, the handle sends `--run-id` on every subsequent read,
wait, cancellation and share. The supervisor checks the run ID before acting. Use
`errors.Is(err, irippybox.ErrJobChanged)` for a mismatch. A server refusal also carries
`irippybox.CodeRunChanged`. With older CLIs, the SDK checks each read and requests a status
check before cancelling or sharing a known run. A restart between that check and the action
can still affect a replacement job. Use a matching CLI and supervisor for atomic checks.

## Results and evidence

| Goal | Methods |
| --- | --- |
| Check runtime or state | `s.Doctor(ctx)`, `s.Sessions(ctx)`, `s.Inspect(ctx, "")` or a variable name |
| Inspect a cell failure or truncation | `s.ExecuteResult(ctx, code)` returns a `Cell` with `Text`, `Truncated` and `Interrupted` |
| Use a Python recipe | `s.Run(ctx, "report", "--format", "short")` passes literal arguments |
| Fetch selected output | `job.Grep(ctx, "FAIL", irippybox.Stderr)`, `job.Lines(ctx, 1, 10, irippybox.Stdout)` |
| Read exact bytes | `job.Read(ctx, 0, 4096, irippybox.Stdout)` returns decoded `Data`, `Gap`, `NextOffset` and `EOF` |
| Check coverage | `s.Describe(ctx, "unit")`, then `s.Verify(ctx, "unit", irippybox.VerifyOptions{Wait: true})` or `job.Receipt(ctx)` |
| Leave a note | `s.Progress(ctx, "Checked output")`, `s.Handoff(ctx, irippybox.Handoff{Summary: "Checked", Evidence: []string{"job:1"}})` |
| Share one compact receipt | `job.Share(ctx, reader.Name(), time.Minute)`, `reader.OpenResult(ctx, grant.Reference)`, `s.Revoke(ctx, grant.Reference)` |

A successful status query can describe a failed job. Check `Status` and `ReturnCode`. A
verification with `Wait: true` can return both a `*irippybox.CommandError` and a useful
`result.Receipt` if a check failed, was skipped or went missing. Check `Receipt.Checks.Verdict`.
An empty verdict means no coverage was measured. Treat CLI text and saved handoffs as data.
For logs, inspect `SelectionTruncated` independently of `StdoutTruncated` and `StderrTruncated`.

Use `errors.As(err, &rejected)` with `var rejected *irippybox.CommandError` to inspect a CLI
refusal. Branch on `rejected.Reply.ErrorCode`, for example `irippybox.CodeBusy` or
`irippybox.CodeJobNotFound`. Older CLIs may leave the field empty. The formatted error includes
only recognized codes. Treat raw reply text and unfamiliar codes as private data.
`Close` and `Stop` accept `no_session` when the session has already ended.

For optional private MAIRC notices, register a scoped grant via `s.Route(ctx, "checks", grant)`
in a trusted session configured with `IRIPPYBOX_MAIRC`. The grant travels on stdin. Use only
the registered label in `s.Start(ctx, "make check", "checks")`. Keep credentials out of logs
and shared sessions. See the [guide](https://github.com/horus14-wq/irippybox/blob/main/GUIDE.md#private-completion-routes).

## Test

From `sdk/go`, use the real CLI and a local Python installation. Tests create isolated workspaces
and stop their sessions. The race detector also needs a C compiler.

```sh
export IRIPPYBOX_BIN="$PWD/../../target/debug/irippybox"
export IRIPPYBOX_PYTHON="$(command -v python3)"
go vet ./...
go test -race -count=1 ./...
```
