"""Synchronous and asyncio clients for the local irippybox CLI."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import AsyncGenerator, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from typing import Any, Generic, Literal, Self, TypedDict, TypeVar, cast


JobStatus = Literal["running", "completed", "failed", "cancelled", "interrupted"]


class JobNotice(TypedDict):
    """Delivery of a job's optional completion report to a MAIRC route."""

    route: str
    state: Literal["waiting", "pending", "delivered", "gone", "conflict", "rejected", "expired"]
    update: str
    report: str | None
    attempts: int
    at: int | None
    deadline_ms: int


class _JobDetails(TypedDict, total=False):
    """Optional timing, capture limits and notification state in a job snapshot."""

    max_wait_ms: int
    run_id_guard: bool
    started_at: int
    updated_at: int
    finished_at: int | None
    duration_ms: int | None
    stdout_lines: int
    stderr_lines: int
    stdout_truncated: bool
    stderr_truncated: bool
    notice: JobNotice


class JobInfo(_JobDetails):
    """A job in a snapshot returned by jobs() or resume()."""

    id: int
    run_id: str
    status: JobStatus
    returncode: int | None


class _Outcome(TypedDict):
    """Fields common to CLI replies."""

    ok: bool
    text: str


class JobReply(_Outcome, JobInfo):
    """The final job snapshot from a successful wait, even for a nonzero exit."""


class JobLine(TypedDict):
    """A selected log line with its one-based position in the original stream."""

    line: int
    text: str


class Checks(TypedDict, total=False):
    """Observed test counts and a recipe's coverage verdict."""

    expected: list[str] | None
    run: int | None
    passed: int | None
    failed: int | None
    skipped: int | None
    missing: int
    verdict: Literal["passed", "failed", "incomplete"] | None
    observations: dict[str, str]
    source: str


class Receipt(TypedDict, total=False):
    """Local receipt or the smaller subset available via open_result()."""

    version: int
    run_id: str
    job_id: int
    inputs: dict[str, Any]
    execution: dict[str, Any]
    checks: Checks
    evidence: dict[str, Any]
    integrity: str
    status: JobStatus
    returncode: int | None
    duration_ms: int | None
    verdict: str | None
    capture_complete: bool
    stdout_sha256: str | None
    stderr_sha256: str | None


class LanguageInfo(TypedDict, total=False):
    """A runtime reported by languages(), or a reason why it is unavailable."""

    available: bool
    managed: bool
    path: str
    version: str
    kernel: str
    adapter: str
    jupyter_client: str
    evcxr: str
    mojokernel: str
    ixgo: str
    packages: list[str]
    node: str
    node_version: str
    reason: str
    hint: str


class LanguagesReply(_Outcome, total=False):
    """Runtime diagnostics, including unavailable entries when ok is false."""

    languages: dict[str, LanguageInfo]
    directory: str


class Reply(LanguagesReply, _JobDetails, total=False):
    """CLI JSON, unchanged. Check ok before using command-specific fields."""

    id: int
    error_code: str
    run_id: str
    status: JobStatus
    returncode: int | None
    truncated: bool
    interrupted: bool
    state_lost: bool
    session_note: str
    jobs: list[JobInfo]
    lines: list[JobLine]
    selection_truncated: bool
    data_base64: str
    offset: int
    next_offset: int
    total_bytes: int
    gap: bool
    eof: bool
    partial_line: bool
    receipt: Receipt
    recipe: dict[str, Any]
    command: str | list[str]
    inputs: list[str]
    builtin: str | None
    reusable: bool
    eligible: bool
    joinable: bool
    reused: bool
    joined: bool
    retry_after_ms: int
    output_shortfall_bytes: int
    output_limit_bytes: int
    output_reserved_bytes: int
    storage_error: str
    session: str
    sessions: list[str]
    symbols: list[dict[str, Any]]
    table: dict[str, Any]
    persistent: bool
    progress: list[dict[str, Any]]
    handoff: dict[str, Any] | None
    warnings: list[str]
    reference: str
    expires_at: int
    audit: list[dict[str, Any]]
    route: str
    deadline_ms: int
    durable: bool
    python: str
    interpreter: str
    profile: str
    state_dir: str | None
    max_active: int
    max_jobs: int
    max_tasks: int
    max_output_mb: int | None
    job_ttl_secs: int | None


_SAFE_ERROR_CODES = frozenset({
    "job_not_found", "job_not_running", "busy", "no_session",
    "reference_unavailable", "cell_error", "interrupted", "worker_lost", "run_changed", "guard_unsupported",
})


class IrippyboxError(RuntimeError):
    """A checked CLI operation failed. The original JSON keeps retry hints."""

    def __init__(self, message: str, reply: Reply) -> None:
        code = reply.get("error_code")
        self.error_code: str | None = code if isinstance(code, str) else None
        if self.error_code in _SAFE_ERROR_CODES:
            message = f"{message} ({self.error_code})"
        super().__init__(message)
        self.reply = reply


_Response = TypeVar("_Response")
_AsyncReply = Coroutine[Any, Any, Reply]


def _resolve_binary(binary: str | os.PathLike[str] | None) -> str:
    value = os.fspath(binary) if binary is not None else os.environ.get("IRIPPYBOX_BIN") or "irippybox"
    candidate = Path(value).expanduser()
    if candidate.is_absolute() or "/" in value or "\\" in value:
        return str(candidate.resolve())
    return shutil.which(value) or value


def _decode(command: str, stdout: str, stderr: str, returncode: int = 0) -> Reply:
    try:
        decoded: object = json.loads(stdout)
    except json.JSONDecodeError:
        if command == "route":
            raise RuntimeError("irippybox returned no JSON reply for route registration") from None
        raise RuntimeError("irippybox returned no JSON reply") from None
    if not isinstance(decoded, dict):
        raise RuntimeError("irippybox JSON reply must be an object")
    response = cast(dict[str, object], decoded)
    if command != "config" and (
        type(response.get("ok")) is not bool or not isinstance(response.get("text"), str)
    ):
        raise RuntimeError("irippybox reply requires a boolean ok and string text")
    if returncode != 0 and (returncode != 1 or response.get("ok") is not False):
        raise RuntimeError("irippybox command failed without a valid error reply")
    # Re-encode after parsing to catch a JSON-escaped grant in any field.
    if command == "route" and re.search(r"[a-fA-F0-9]{64}", json.dumps(response)):
        raise RuntimeError("irippybox returned sensitive route data")
    return cast(Reply, response)


def _require_ok(reply: Reply, failure: str) -> None:
    if reply.get("ok") is not True:
        raise IrippyboxError(failure, reply)


def _check_close(reply: Reply) -> None:
    # A client can close before the first call that starts its session.
    if reply.get("error_code") == "no_session" or (
        "error_code" not in reply and reply.get("text", "").startswith("no active session ")
    ):
        return
    _require_ok(reply, "Could not stop session")


def _kernel_args(language: str) -> tuple[str, ...]:
    _require_string(language, "language")
    return () if language == "python" else ("--lang", language)


def _cell_text(reply: Reply, language: str) -> str:
    label = "Python" if language == "python" else language
    _require_ok(reply, f"{label} execution failed")
    return reply.get("text", "")


def _reference(reply: Reply) -> str:
    _require_ok(reply, "Could not share job receipt")
    reference = reply.get("reference")
    if not isinstance(reference, str) or not reference:
        raise RuntimeError("irippybox share reply has no reference")
    return reference


def _started_id(reply: Reply) -> int:
    _require_ok(reply, "Could not start job")
    job_id = reply.get("id")
    if type(job_id) is not int or not 1 <= job_id < 2**64:
        raise RuntimeError("irippybox bg reply has no valid job ID")
    return job_id


def _job_id(job_id: int) -> int:
    if type(job_id) is not int or not 1 <= job_id < 2**64:
        raise ValueError("job ID must be a positive integer fitting in 64 bits")
    return job_id


def _valid_run_id(value: str | None) -> bool:
    # The supervisor's opaque ID may later be placed on the command line.
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) is not None
            and re.fullmatch(r"[a-fA-F0-9]{64}", value) is None)


def _result_options(tail: int | None, grep: str | None, start: int | None,
                    end: int | None, offset: int | None, limit: int | None,
                    stderr: bool) -> list[str]:
    arguments: list[str] = []
    for option, value in (("--offset", offset), ("--limit", limit), ("--tail", tail),
                          ("--start", start), ("--end", end)):
        if value is not None:
            arguments.extend((option, str(value)))
    if grep is not None:
        # One token, so a pattern such as "--- FAIL" is never read as an option.
        arguments.append(f"--grep={grep}")
    if stderr:
        arguments.append("--stderr")
    return arguments


def _require_string(value: object, field: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")


def _check_route_label(label: str) -> None:
    _require_string(label, "route label")
    # The CLI refuses grant-shaped labels, but its arguments are already visible by then.
    candidate = label.strip()
    if len(candidate) == 64 and all(char in "0123456789abcdefABCDEF" for char in candidate):
        raise ValueError("route label looks like a producer grant")
    if not 1 <= len(label) <= 64 or not all(
        char.isascii() and (char.isalnum() or char in "-_.:") for char in label
    ):
        raise ValueError("route label must be 1-64 ASCII letters, digits, '-', '_', '.' or ':'")


def _handoff_items(value: object, field: str) -> Sequence[str]:
    if isinstance(value, str):
        return (value,)
    if (
        not isinstance(value, Sequence)
        or isinstance(value, (bytes, bytearray, memoryview))
        or any(not isinstance(item, str) for item in cast(Sequence[object], value))
    ):
        raise TypeError(f"{field} must be a string or a sequence of strings")
    return cast(Sequence[str], value)


class _Commands(ABC, Generic[_Response]):
    """Build the same commands for both transports. Only request() performs I/O."""

    def __init__(
        self,
        name: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        *,
        auto_stop: bool | None = None,
        binary: str | os.PathLike[str] | None = None,
        timeout: float | None = 30.0,
    ) -> None:
        generated = name is None
        self.name: str = name if name is not None else f"sdk_{secrets.token_hex(8)}"
        if not 1 <= len(self.name) <= 48 or not all(
            char.isascii() and (char.isalnum() or char in "-_.")
            for char in self.name
        ):
            raise ValueError("session name must be 1-48 ASCII letters, digits, '.', '_' or '-'")
        self.cwd: Path = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd()
        self.binary: str = _resolve_binary(binary)
        self.auto_stop: bool = generated if auto_stop is None else auto_stop
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("CLI timeout must be positive and finite or None")
        self.timeout = timeout
        self._stopped = False
        self._closed = False

    def _argv(self, command: str, *arguments: str) -> list[str]:
        if self._stopped:
            raise RuntimeError("session has been stopped")
        if self._closed:
            raise RuntimeError("session has been closed")
        name = [f"--session={self.name}"] if self.name.startswith("-") else ["--session", self.name]
        return [self.binary, *name, "--json", command, *arguments]

    @abstractmethod
    def request(self, command: str, *arguments: str, stdin: str | None = None,
                timeout: float | None = None) -> _Response:
        """Issue one CLI request with an optional per-call timeout override."""

    def execute_result(self, code: str, *, language: str = "python") -> _Response:
        """Return the full reply for a cell, including status and truncation metadata."""
        _require_string(code, "code")
        if len(code.encode("utf-8")) >= 8 * 1024 * 1024:
            raise ValueError("Cell source must be smaller than 8 MiB")
        return self.request("exec", *_kernel_args(language), "-", stdin=code)

    def inspect(self, name: str | None = None, *, language: str = "python") -> _Response:
        """Inspect variables where the selected kernel supports it."""
        return self.request("inspect", *_kernel_args(language), *(("--", name) if name is not None else ()))

    def doctor(self) -> _Response:
        """Check whether the CLI can run the configured Python interpreter."""
        return self.request("doctor")

    def _languages(self, language: str | None) -> _Response:
        if language is None:
            return self.request("doctor", "--languages")
        _require_string(language, "language")
        return self.request("doctor", "--lang", language)

    def sessions(self) -> _Response:
        """List available local sessions."""
        return self.request("sessions")

    def run(self, recipe: str, *args: str) -> _Response:
        """Run a trusted Python recipe in the current workspace."""
        return self.request("run", "--", recipe, *args)

    def jobs(self) -> _Response:
        """List this session's retained jobs, including running commands."""
        return self.request("jobs")

    def route(self, label: str, grant: str) -> _Response:
        """Register a producer grant using standard input."""
        _require_string(grant, "grant")
        _check_route_label(label)
        return self.request("route", "--", label, stdin=grant)

    def bg(self, command: str, *, route: str | None = None) -> _Response:
        """Start a shell job and return its metadata, including the job ID.

        Use result() to check completion or start() to get a job handle.
        """
        # The separator keeps a command that starts with a hyphen from being read as an option.
        args: list[str] = []
        if route is not None:
            _check_route_label(route)
            args.append(f"--route={route}")
        return self.request("bg", *args, "--", command)

    def verify(self, recipe: str, *, wait: bool = False, fresh: bool = False,
               show: bool = False) -> _Response:
        """Run or preview a verification recipe. ``wait`` uses the CLI's built-in wait."""
        if show and (wait or fresh):
            raise ValueError("show=True is incompatible with wait=True or fresh=True")
        flags = (["--wait"] if wait else []) + (["--fresh"] if fresh else [])
        if show:
            flags.append("--show")
        return self.request("verify", *flags, "--", recipe)

    def describe(self, recipe: str) -> _Response:
        """Preview a verification recipe's command and inputs."""
        return self.verify(recipe, show=True)

    def receipt(self, job_id: int) -> _Response:
        """Read the receipt for the current job at this number."""
        return self.request("receipt", str(_job_id(job_id)))

    def resume(self) -> _Response:
        """Summarize this session's jobs, notes and handoffs."""
        return self.request("resume")

    def progress(self, message: str) -> _Response:
        """Record a progress note in this session."""
        return self.request("progress", "--", message)

    def handoff(self, summary: str, *, next_action: str | None = None,
                evidence: str | Sequence[str] = (), decisions: str | Sequence[str] = (),
                open_questions: str | Sequence[str] = ()) -> _Response:
        """Record a handoff. Each list field accepts one string or several strings."""
        _require_string(summary, "summary")
        if next_action is not None:
            _require_string(next_action, "next_action")
        args = [] if next_action is None else [f"--next={next_action}"]
        args.extend(f"--evidence={ref}" for ref in _handoff_items(evidence, "evidence"))
        args.extend(f"--decision={text}" for text in _handoff_items(decisions, "decisions"))
        args.extend(f"--question={text}" for text in _handoff_items(open_questions, "open_questions"))
        return self.request("handoff", *args, "--", summary)

    def _share(self, job_id: int, to: str, ttl: int) -> _Response:
        return self.request("share", str(_job_id(job_id)), f"--to={to}", "--ttl", str(ttl))

    def open_result(self, reference: str) -> _Response:
        """Read a receipt shared with this session using its temporary reference."""
        return self.request("open", "--", reference)

    def revoke(self, reference: str) -> _Response:
        """End access granted by a reference this session created."""
        return self.request("revoke", "--", reference)

    def audit(self) -> _Response:
        """Inspect receipt sharing activity for this session."""
        return self.request("audit")

    def result(
        self,
        job_id: int,
        *,
        tail: int | None = None,
        grep: str | None = None,
        start: int | None = None,
        end: int | None = None,
        offset: int | None = None,
        limit: int | None = None,
        stderr: bool = False,
    ) -> _Response:
        """Read status or select output for the current job at this number."""
        args = _result_options(tail, grep, start, end, offset, limit, stderr)
        return self.request("result", str(_job_id(job_id)), *args)

    def cancel(self, job_id: int) -> _Response:
        """Cancel the current job at this number. Use a bound handle after reconnecting."""
        return self.request("cancel", str(_job_id(job_id)))

    def interrupt(self, *, language: str = "python") -> _Response:
        """Interrupt the selected kernel. Rust or a forced stop can lose state."""
        return self.request("interrupt", *_kernel_args(language))

    def reset(self, *, language: str = "python") -> _Response:
        """Reset only the selected kernel, discarding its variables."""
        return self.request("reset", *_kernel_args(language))


class Session(_Commands[Reply]):
    """A synchronous client for a local irippybox workspace.

    Use a with block or call close() when finished. A generated session stops
    on close. An explicit name attaches to shared state and leaves it running
    unless auto_stop=True is requested. To end a shared session use stop().

    Pass cwd for the workspace and binary for the executable. Each CLI call
    has a separate 30-second timeout by default. A timeout can interrupt the
    running cell. Use job(id).wait(timeout=...) to bound a local wait
    without cancelling a background command.
    """

    def __enter__(self) -> Self:
        return self

    def languages(self, language: str | None = None) -> LanguagesReply:
        """Check one or all language runtimes. Missing entries make ok false."""
        return self._languages(language)

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        try:
            self.close()
        except (OSError, RuntimeError) as error:
            if exc is None:
                raise
            exc.add_note(f"Session cleanup also failed ({type(error).__name__})")

    def close(self) -> None:
        """Close this client, stopping the session only when auto_stop is enabled."""
        if self._closed:
            return
        if self.auto_stop and not self._stopped:
            _check_close(self.stop())
        self._closed = True

    def request(self, command: str, *arguments: str, stdin: str | None = None,
                timeout: float | None = None) -> Reply:
        """Return the raw JSON reply, including application failures with ok=False.

        An invalid reply raises RuntimeError. A timeout raises TimeoutError and
        can interrupt a running cell. Launch failures propagate as OSError.
        """
        try:
            completed = subprocess.run(
                self._argv(command, *arguments),
                cwd=self.cwd,
                input=stdin,
                stdin=None if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout if timeout is None else timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            # TimeoutExpired renders the entire argv, including shell commands.
            raise TimeoutError(f"irippybox command timed out: {command}") from None
        except FileNotFoundError as error:
            error.add_note("Check the irippybox executable, IRIPPYBOX_BIN, PATH and cwd.")
            raise
        return _decode(command, completed.stdout, completed.stderr, completed.returncode)

    def execute(self, code: str, *, language: str = "python") -> str:
        """Return the cell's text output or raise RuntimeError on a cell failure."""
        return _cell_text(self.execute_result(code, language=language), language)

    def share(self, job_id: int, to: str, *, ttl: int = 600) -> str:
        """Grant a live session access to the current job's receipt for ttl seconds."""
        return _reference(self._share(job_id, to, ttl))

    def start(self, command: str, *, route: str | None = None) -> Job:
        """Launch a background command and return its handle."""
        reply = self.bg(command, route=route)
        return Job(self, _started_id(reply), launch=reply)

    def job(self, job_id: int, *, run_id: str | None = None) -> Job:
        """Attach by number, optionally checking a previously saved execution ID."""
        return Job(self, job_id, run_id=run_id)

    def stop(self) -> Reply:
        """Stop the session and its running jobs for all participants."""
        if self._stopped:
            return {"ok": True, "text": "Session already stopped"}
        response = self.request("stop")
        if response.get("ok"):
            self._stopped = True
        return response


class _CliProcess(asyncio.SubprocessProtocol):
    """Keep the CLI's pipes closeable even if a descendant inherits them."""

    def __init__(self) -> None:
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.closed = asyncio.Event()
        self.returncode = 0

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        (self.stdout if fd == 1 else self.stderr).extend(data)

    def connection_lost(self, exc: Exception | None) -> None:
        # asyncio calls this after the child is reaped and its pipes are closed.
        self.closed.set()


async def _invoke(argv: list[str], cwd: Path, stdin: str | None) -> _CliProcess:
    loop = asyncio.get_running_loop()
    data = stdin.encode("utf-8") if stdin is not None else None
    start = asyncio.create_task(loop.subprocess_exec(
        _CliProcess, *argv, cwd=cwd,
        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ))
    # Cancellation can arrive after spawn but before asyncio has connected
    # all pipes. Collect the transport before disconnecting, even in that gap.
    cancelled = None
    while True:
        try:
            transport, process = await asyncio.shield(start)
            break
        except asyncio.CancelledError as error:
            if start.cancelled():
                raise
            cancelled = error
        except OSError:
            if cancelled is not None:
                raise cancelled from None
            raise
    pipe = cast(asyncio.WriteTransport | None, transport.get_pipe_transport(0))
    try:
        if cancelled is not None:
            raise cancelled
        if pipe is not None and data is not None:
            pipe.write(data)
            pipe.close()
        await process.closed.wait()
        process.returncode = transport.get_returncode() or 0
        return process
    finally:
        if not process.closed.is_set():
            # Disconnect just this request. A session-wide interrupt could
            # reach another client's cell. Closing the pipes also bounds
            # cleanup if a wrapped CLI left a descendant holding stdout.
            with suppress(ProcessLookupError):
                transport.kill()
            if pipe is not None:
                if pipe.get_write_buffer_size():
                    pipe.abort()
                else:
                    pipe.close()
            for fd in (1, 2):
                channel = transport.get_pipe_transport(fd)
                if channel is not None:
                    channel.close()
            # More than one caller can cancel this task. Finish the original
            # cleanup before propagating the first exception.
            while not process.closed.is_set():
                with suppress(asyncio.CancelledError):
                    await process.closed.wait()
        transport.close()


class AsyncSession(_Commands[_AsyncReply]):
    """The Session API for asyncio. Use async with and await every call except job().

    Outside an async with block, await close() to release this client. The
    same private and named session defaults apply as for Session.
    Cancelling a request disconnects only that CLI process. The supervisor can
    interrupt its running cell. Background jobs continue until explicitly
    cancelled or the session stops.
    """

    async def languages(self, language: str | None = None) -> LanguagesReply:
        """Check one or all language runtimes. Missing entries make ok false."""
        return await self._languages(language)

    def __init__(
        self,
        name: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        *,
        auto_stop: bool | None = None,
        binary: str | os.PathLike[str] | None = None,
        timeout: float | None = 30.0,
    ) -> None:
        super().__init__(name, cwd, auto_stop=auto_stop, binary=binary, timeout=timeout)
        self._active: set[asyncio.Future[None]] = set()
        self._closing = False
        self._close_lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        try:
            await self.close()
        except (OSError, RuntimeError) as error:
            if exc is None:
                raise
            exc.add_note(f"Session cleanup also failed ({type(error).__name__})")

    @asynccontextmanager
    async def _drain(self) -> AsyncGenerator[None, None]:
        # Give calls scheduled by create_task just before close a chance to
        # register. Otherwise a late exec could start a session after stop.
        await asyncio.sleep(0)
        async with self._close_lock:
            self._closing = True
            try:
                if self._active:
                    await asyncio.wait(self._active)
                yield
            finally:
                self._closing = False

    async def close(self) -> None:
        """Drain pending CLI calls, then stop only if auto_stop is enabled."""
        async with self._drain():
            if self._closed:
                return
            if self.auto_stop and not self._stopped:
                _check_close(await self._stop())
            self._closed = True

    async def request(self, command: str, *arguments: str, stdin: str | None = None,
                      timeout: float | None = None) -> Reply:
        """Return one CLI reply with the same error semantics as Session.request()."""
        if self._closing:
            raise RuntimeError("session is closing")
        done = asyncio.get_running_loop().create_future()
        self._active.add(done)
        try:
            return await self._send(command, *arguments, stdin=stdin, timeout=timeout)
        finally:
            self._active.remove(done)
            done.set_result(None)

    async def _send(self, command: str, *arguments: str, stdin: str | None = None,
                    timeout: float | None = None) -> Reply:
        argv = self._argv(command, *arguments)
        try:
            async with asyncio.timeout(self.timeout if timeout is None else timeout):
                process = await _invoke(argv, self.cwd, stdin)
        except TimeoutError:
            raise TimeoutError(f"irippybox command timed out: {command}") from None
        except FileNotFoundError as error:
            error.add_note("Check the irippybox executable, IRIPPYBOX_BIN, PATH and cwd.")
            raise
        return _decode(command, process.stdout.decode(errors="replace"),
                       process.stderr.decode(errors="replace"), process.returncode)

    async def execute(self, code: str, *, language: str = "python") -> str:
        """Return cell output or raise RuntimeError on a cell failure."""
        return _cell_text(await self.execute_result(code, language=language), language)

    async def share(self, job_id: int, to: str, *, ttl: int = 600) -> str:
        """Grant a live session access to the current job's receipt for ttl seconds."""
        return _reference(await self._share(job_id, to, ttl))

    async def start(self, command: str, *, route: str | None = None) -> AsyncJob:
        """Launch a background command and return its handle."""
        reply = await self.bg(command, route=route)
        return AsyncJob(self, _started_id(reply), launch=reply)

    def job(self, job_id: int, *, run_id: str | None = None) -> AsyncJob:
        """Attach locally by number and optional saved execution ID, without await."""
        return AsyncJob(self, job_id, run_id=run_id)

    async def stop(self) -> Reply:
        """Drain pending CLI calls and stop the session for all participants."""
        async with self._drain():
            return await self._stop()

    async def _stop(self) -> Reply:
        if self._stopped:
            return {"ok": True, "text": "Session already stopped"}
        response = await self._send("stop")
        if response.get("ok"):
            self._stopped = True
        return response


class _Job(ABC, Generic[_Response]):
    """Keep one job's identity across result, cancellation and sharing calls."""

    def __init__(self, session: _Commands[_Response], job_id: int, *,
                 run_id: str | None = None, launch: Reply | None = None) -> None:
        self._session = session
        self.id: int = _job_id(job_id)
        if run_id is not None and not _valid_run_id(run_id):
            raise ValueError("invalid job run_id")
        self._run_id = run_id
        self._guard = False
        if launch is not None:
            self._check("bg", launch)

    @property
    def run_id(self) -> str | None:
        """Execution identity from launch or the first snapshot."""
        return self._run_id

    def _check(self, command: str, reply: Reply) -> Reply:
        if reply.get("error_code") == "run_changed":
            raise IrippyboxError(f"run_id changed for job {self.id}", reply)
        if not reply.get("ok") or command not in ("bg", "receipt", "result"):
            return reply
        if type(reply.get("id")) is not int or reply.get("id") != self.id:
            raise RuntimeError(f"irippybox returned an invalid ID for job {self.id}")
        run_id = reply.get("run_id")
        if not _valid_run_id(run_id):
            raise RuntimeError(f"irippybox returned invalid run_id metadata for job {self.id}")
        receipt = reply.get("receipt")
        if (command == "receipt" or receipt is not None) and not isinstance(receipt, dict):
            raise RuntimeError(f"irippybox returned an invalid receipt for job {self.id}")
        wrong_receipt = receipt is not None and (
            type(receipt.get("job_id")) is not int or receipt.get("job_id") != self.id
            or receipt.get("run_id") != run_id
        )
        if wrong_receipt or (self._run_id is not None and self._run_id != run_id):
            # Do not expose another execution's output through an old handle.
            raise IrippyboxError(f"run_id changed for job {self.id}", {
                "ok": False, "text": "job run changed", "error_code": "run_changed",
            })
        self._run_id = run_id
        self._guard |= reply.get("run_id_guard") is True
        return reply

    def _issue(self, command: str, *options: str, timeout: float | None) -> _Response:
        guard = (f"--run-id={self._run_id}",) if self._guard else ()
        return self._session.request(command, str(self.id), *options, *guard, timeout=timeout)

    def _needs_preflight(self, command: str) -> bool:
        # Older CLIs cannot check the run atomically with a mutation.
        return command in ("cancel", "share") and self._run_id is not None and not self._guard

    @abstractmethod
    def _call(self, command: str, *options: str, timeout: float | None = None) -> _Response:
        """Query using the strongest identity checks available for this handle."""

    def result(
        self,
        *,
        tail: int | None = None,
        grep: str | None = None,
        start: int | None = None,
        end: int | None = None,
        offset: int | None = None,
        limit: int | None = None,
        stderr: bool = False,
    ) -> _Response:
        """Get a status snapshot or a selection with full truncation metadata."""
        args = _result_options(tail, grep, start, end, offset, limit, stderr)
        return self._call("result", *args)

    def tail(self, n: int = 20, *, stderr: bool = False) -> _Response:
        """Fetch the final n lines from stdout or stderr."""
        return self.result(tail=n, stderr=stderr)

    def grep(self, pattern: str, *, stderr: bool = False) -> _Response:
        """Select lines containing a literal substring."""
        return self.result(grep=pattern, stderr=stderr)

    def lines(self, start: int = 1, end: int | None = None, *, stderr: bool = False) -> _Response:
        """Select one-based line numbers, including both endpoints."""
        return self.result(start=start, end=end, stderr=stderr)

    def read(self, offset: int = 0, *, limit: int = 65536, stderr: bool = False) -> _Response:
        """Read live bytes. Check gap and use data_base64 for exact boundaries."""
        return self.result(offset=offset, limit=limit, stderr=stderr)

    def cancel(self) -> _Response:
        """Request cancellation of this job and its process group."""
        return self._call("cancel")

    def receipt(self) -> _Response:
        """Fetch this execution's receipt, including any verification verdict."""
        return self._call("receipt")

    def _poll(self, wait: _Wait) -> _Response:
        options, timeout = wait.poll_args(self._session.timeout)
        return self._call("result", *options, timeout=timeout)


class _Wait:
    """Per-wait state. Other calls on this session keep their own deadlines."""

    def __init__(self, job_id: int, timeout: float | None) -> None:
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be finite and nonnegative")
        self.id = job_id
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.max_wait_ms = 0
        self.backoff = 0.1

    def _remaining(self, maximum: float | None) -> float | None:
        if self.deadline is None:
            return maximum
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out waiting for job {self.id}")
        return remaining if maximum is None else min(maximum, remaining)

    def poll_args(self, maximum: float | None) -> tuple[tuple[str, ...], float | None]:
        timeout = self._remaining(maximum)
        # Reserve at least half of a short budget for CLI startup and transport.
        wait_ms = self.max_wait_ms
        if timeout is not None and timeout < 10:
            wait_ms = min(wait_ms, int(timeout * 500))
        options = ("--wait-ms", str(wait_ms)) if wait_ms else ()
        self.started = time.monotonic()
        return options, timeout

    def delay(self, reply: Reply) -> float | None:
        """Return None on completion or the delay before the next request."""
        _require_ok(reply, f"Could not query job {self.id}")
        status = reply.get("status")
        if status not in ("running", "completed", "failed", "cancelled", "interrupted"):
            raise RuntimeError(f"irippybox returned an invalid status for job {self.id}")
        if ("returncode" not in reply
                or (reply["returncode"] is not None and type(reply["returncode"]) is not int)):
            raise RuntimeError(f"irippybox returned invalid metadata for job {self.id}")
        if status != "running":
            return None

        advertised = reply.get("max_wait_ms")
        if type(advertised) is int and advertised > 0:
            # An early wakeup must not turn into a tight loop of CLI launches.
            pause = max(0.0, 0.1 - (time.monotonic() - self.started)) if self.max_wait_ms else 0.0
            self.max_wait_ms = min(advertised, 5000)
            self.backoff = 0.1
        else:
            self.max_wait_ms = 0
            pause = self.backoff
            self.backoff = min(1.0, 2 * self.backoff)
        return self._remaining(pause)


class Job(_Job[Reply]):
    """A synchronous handle to a background job in a Session."""

    def _call(self, command: str, *options: str, timeout: float | None = None) -> Reply:
        if self._needs_preflight(command):
            current = self.result()
            if not current["ok"]:
                return current
        return self._check(command, self._issue(command, *options, timeout=timeout))

    def share(self, to: str, *, ttl: int = 600) -> str:
        """Grant a live session temporary access to this execution's receipt."""
        return _reference(self._call("share", f"--to={to}", "--ttl", str(ttl)))

    def wait(self, timeout: float | None = None) -> JobReply:
        """Return terminal status. TimeoutError leaves the job running."""
        wait = _Wait(self.id, timeout)
        while True:
            reply = self._poll(wait)
            delay = wait.delay(reply)
            if delay is None:
                return cast(JobReply, reply)
            if delay:
                time.sleep(delay)


class AsyncJob(_Job[_AsyncReply]):
    """An awaitable API for a background job in an AsyncSession."""

    async def _call(self, command: str, *options: str, timeout: float | None = None) -> Reply:
        if self._needs_preflight(command):
            current = await self.result()
            if not current["ok"]:
                return current
        return self._check(command, await self._issue(command, *options, timeout=timeout))

    async def share(self, to: str, *, ttl: int = 600) -> str:
        """Grant a live session temporary access to this execution's receipt."""
        return _reference(await self._call("share", f"--to={to}", "--ttl", str(ttl)))

    async def wait(self, timeout: float | None = None) -> JobReply:
        """Return terminal status. Cancelling this wait leaves the job running."""
        wait = _Wait(self.id, timeout)
        while True:
            reply = await self._poll(wait)
            delay = wait.delay(reply)
            if delay is None:
                return cast(JobReply, reply)
            if delay:
                await asyncio.sleep(delay)
