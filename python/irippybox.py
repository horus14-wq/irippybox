"""Small synchronous Python client for the local irippybox CLI."""

from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
from typing import Any


def _find_binary() -> str:
    configured = os.environ.get("IRIPPYBOX_BIN")
    if configured:
        return Session._resolve_binary(configured)
    return shutil.which("irippybox") or "irippybox"


def _check_route_label(label: str) -> None:
    if not isinstance(label, str):
        raise TypeError("route label must be a string")
    # The CLI refuses grant-shaped labels, but its arguments are already visible by then.
    candidate = label.strip()
    if len(candidate) == 64 and all(char in "0123456789abcdefABCDEF" for char in candidate):
        raise ValueError("route label looks like a producer grant")
    if not 1 <= len(label) <= 64 or not all(
        char.isascii() and (char.isalnum() or char in "-_.:") for char in label
    ):
        raise ValueError("route label must be 1-64 ASCII letters, digits, '-', '_', '.' or ':'")


def _handoff_items(value: str | Sequence[str], field: str) -> Sequence[str]:
    if isinstance(value, str):
        return (value,)
    if (
        not isinstance(value, Sequence)
        or isinstance(value, (bytes, bytearray, memoryview))
        or any(not isinstance(item, str) for item in value)
    ):
        raise TypeError(f"{field} must be a string or a sequence of strings")
    return value


class Session:
    """A named session backed by the ``irippybox --json`` command line.

    Automatically generated names are private to this object and are stopped
    when it exits a ``with`` block. Explicitly named sessions attach to shared
    state and are left running unless ``auto_stop=True`` is requested.

    ``timeout`` defaults to 30 seconds per CLI invocation. A timeout closes the
    CLI connection and can interrupt an in-flight Python cell. Check a
    background job's status with :meth:`result` after a timeout.
    """

    def __init__(
        self,
        name: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        *,
        auto_stop: bool | None = None,
        binary: str | os.PathLike[str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        generated = name is None
        self.name = name if name is not None else f"sdk_{secrets.token_hex(8)}"
        if not 1 <= len(self.name) <= 48 or not all(
            char.isascii() and (char.isalnum() or char in "-_.")
            for char in self.name
        ):
            raise ValueError("session name must be 1-48 ASCII letters, digits, '.', '_' or '-'")
        self.cwd = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd()
        self.binary = self._resolve_binary(binary)
        self.auto_stop = generated if auto_stop is None else auto_stop
        self.timeout = timeout
        self._stopped = False

    @staticmethod
    def _resolve_binary(binary: str | os.PathLike[str] | None) -> str:
        if binary is None:
            return _find_binary()
        value = os.fspath(binary)
        candidate = Path(value).expanduser()
        if candidate.is_absolute() or "/" in value or "\\" in value:
            return str(candidate.resolve())
        return shutil.which(value) or value

    def __enter__(self) -> Session:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.auto_stop and not self._stopped:
            self.stop()

    def request(self, command: str, *arguments: str, stdin: str | None = None) -> dict[str, Any]:
        """Return the raw JSON reply for a CLI command.

        Application failures are dictionaries with ``ok=False`` and ``text``.
        A missing or invalid JSON reply raises ``RuntimeError``. A CLI timeout
        raises ``TimeoutError``, and launch failures propagate as ``OSError``.

        ``stdin`` is passed through a pipe; with no input, child stdin is
        disconnected. Python source and producer grants use the pipe.
        """
        if self._stopped:
            raise RuntimeError("session has been stopped")
        argv = [self.binary, "--session", self.name, "--json", command, *arguments]
        try:
            completed = subprocess.run(
                argv,
                cwd=self.cwd,
                input=stdin,
                stdin=None if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(f"irippybox command timed out: {command}") from (
                None if command == "route" else error
            )
        try:
            response = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            if command == "route":
                raise RuntimeError("irippybox returned no JSON reply for route registration") from None
            detail = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(f"irippybox returned no JSON reply: {detail}") from error
        if not isinstance(response, dict):
            raise RuntimeError("irippybox JSON reply must be an object")
        return response

    def execute(self, code: str) -> str:
        """Return the cell's text output or raise ``RuntimeError`` on a cell failure."""
        response = self.execute_result(code)
        if not response.get("ok"):
            raise RuntimeError(response.get("text", "Python execution failed"))
        return str(response.get("text", ""))

    def execute_result(self, code: str) -> dict[str, Any]:
        """Return the full reply for a cell, including status and truncation metadata."""
        if not isinstance(code, str):
            raise TypeError("code must be a string")
        return self.request("exec", "-", stdin=code)

    def inspect(self, name: str | None = None) -> dict[str, Any]:
        return self.request("inspect", *((name,) if name is not None else ()))

    def doctor(self) -> dict[str, Any]:
        return self.request("doctor")

    def sessions(self) -> dict[str, Any]:
        return self.request("sessions")

    def run(self, recipe: str, *args: str) -> dict[str, Any]:
        """Run a trusted Python recipe in the current workspace."""
        return self.request("run", "--", recipe, *args)

    def jobs(self) -> dict[str, Any]:
        return self.request("jobs")

    def route(self, label: str, grant: str) -> dict[str, Any]:
        """Register a producer grant using standard input."""
        if not isinstance(grant, str):
            raise TypeError("grant must be a string")
        _check_route_label(label)
        return self.request("route", "--", label, stdin=grant)

    def bg(self, command: str, *, route: str | None = None) -> dict[str, Any]:
        """Start a shell job and return its metadata, including the job ID.

        Use :meth:`result` to check completion. In a Python cell,
        ``await jobs[id].finished(timeout=seconds)`` waits with a deadline.
        """
        # The separator keeps a command that starts with a hyphen from being read as an option.
        args = []
        if route is not None:
            _check_route_label(route)
            args.append(f"--route={route}")
        return self.request("bg", *args, "--", command)

    def verify(self, recipe: str, *, wait: bool = False, fresh: bool = False,
               show: bool = False) -> dict[str, Any]:
        """Run or preview a verification recipe. ``wait`` uses the CLI's built-in wait."""
        if show and (wait or fresh):
            raise ValueError("show=True is incompatible with wait=True or fresh=True")
        flags = (["--wait"] if wait else []) + (["--fresh"] if fresh else [])
        if show:
            flags.append("--show")
        return self.request("verify", *flags, "--", recipe)

    def describe(self, recipe: str) -> dict[str, Any]:
        """Preview a verification recipe's command and inputs."""
        return self.verify(recipe, show=True)

    def receipt(self, job_id: int) -> dict[str, Any]:
        return self.request("receipt", str(job_id))

    def resume(self) -> dict[str, Any]:
        return self.request("resume")

    def progress(self, message: str) -> dict[str, Any]:
        return self.request("progress", "--", message)

    def handoff(self, summary: str, *, next_action: str | None = None,
                evidence: str | Sequence[str] = (), decisions: str | Sequence[str] = (),
                open_questions: str | Sequence[str] = ()) -> dict[str, Any]:
        """Record a handoff. Each list field accepts one string or several strings."""
        if not isinstance(summary, str):
            raise TypeError("summary must be a string")
        if next_action is not None and not isinstance(next_action, str):
            raise TypeError("next_action must be a string")
        args = [] if next_action is None else [f"--next={next_action}"]
        args.extend(f"--evidence={ref}" for ref in _handoff_items(evidence, "evidence"))
        args.extend(f"--decision={text}" for text in _handoff_items(decisions, "decisions"))
        args.extend(f"--question={text}" for text in _handoff_items(open_questions, "open_questions"))
        return self.request("handoff", *args, "--", summary)

    def share(self, job_id: int, to: str, *, ttl: int = 600) -> str:
        result = self.request("share", str(job_id), f"--to={to}", "--ttl", str(ttl))
        if not result["ok"]:
            raise RuntimeError(result["text"])
        return result["reference"]

    def open_result(self, reference: str) -> dict[str, Any]:
        return self.request("open", "--", reference)

    def revoke(self, reference: str) -> dict[str, Any]:
        return self.request("revoke", "--", reference)

    def audit(self) -> dict[str, Any]:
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
    ) -> dict[str, Any]:
        arguments = [str(job_id)]
        if offset is not None:
            arguments.extend(("--offset", str(offset)))
        if limit is not None:
            arguments.extend(("--limit", str(limit)))
        if tail is not None:
            arguments.extend(("--tail", str(tail)))
        if grep is not None:
            # One token, so a pattern such as "--- FAIL" is never read as an option.
            arguments.append(f"--grep={grep}")
        if start is not None:
            arguments.extend(("--start", str(start)))
        if end is not None:
            arguments.extend(("--end", str(end)))
        if stderr:
            arguments.append("--stderr")
        return self.request("result", *arguments)

    def cancel(self, job_id: int) -> dict[str, Any]:
        return self.request("cancel", str(job_id))

    def interrupt(self) -> dict[str, Any]:
        return self.request("interrupt")

    def reset(self) -> dict[str, Any]:
        return self.request("reset")

    def stop(self) -> dict[str, Any]:
        if self._stopped:
            return {"ok": True, "text": "Session already stopped"}
        response = self.request("stop")
        if response.get("ok"):
            self._stopped = True
        return response
