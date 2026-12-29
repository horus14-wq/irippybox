#!/usr/bin/env python3
"""Measure irippybox cold/warm cells and bounded retrieval from a large job log.

Example: python3 scripts/benchmark.py --compare --runs 3 --baseline /opt/prior/irippybox
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import queue
import secrets
import shutil
from statistics import median, pstdev
import subprocess
import sys
import tempfile
import threading
import time

WINDOWS = sys.platform == "win32"


def binary_path() -> Path:
    # Always measure this checkout's release, never an ambient installation.
    name = "irippybox.exe" if WINDOWS else "irippybox"
    path = Path(__file__).resolve().parents[1] / "target" / "release" / name
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError(f"irippybox executable not found or not executable: {path}")
    return path


def call(binary: Path, cwd: Path, session: str, command: str, *args: str, code: str | None = None) -> dict:
    completed = subprocess.run(
        [str(binary), "--session", session, "--json", command, *args],
        cwd=cwd,
        input=code,
        stdin=None if code is not None else subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        text=True,
        check=False,
    )
    try:
        response = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(f"irippybox returned no JSON response: {detail}") from error
    if not isinstance(response, dict) or not response.get("ok"):
        detail = response.get("text", "invalid JSON response") if isinstance(response, dict) else response
        raise RuntimeError(f"irippybox {command} failed: {detail}")
    return response


def execute(binary: Path, cwd: Path, session: str, code: str) -> dict:
    return call(binary, cwd, session, "exec", "-", code=code)


def run(runs: int) -> dict:
    binary = binary_path()
    session = f"bench_{os.getpid()}_{secrets.token_hex(5)}"
    warm_ms = []
    with tempfile.TemporaryDirectory(prefix="irippybox-bench-") as temp:
        cwd = Path(temp).resolve()
        try:
            started = time.perf_counter()
            cold = execute(binary, cwd, session, "print(6 * 7)")
            cold_ms = (time.perf_counter() - started) * 1000
            if cold["text"].strip() != "42":
                raise RuntimeError(f"cold execution returned unexpected text: {cold['text']!r}")

            for index in range(runs):
                expected = f"warm-{index}"
                started = time.perf_counter()
                response = execute(binary, cwd, session, f"print({expected!r})")
                warm_ms.append((time.perf_counter() - started) * 1000)
                if response["text"].strip() != expected:
                    raise RuntimeError(f"warm execution returned unexpected text: {response['text']!r}")

            generate = 'for i in range(40000): print(f"line-{i:05d}")'
            execute(binary, cwd, session, f"import sys\nlog_job = sh([sys.executable, '-c', {generate!r}])")
            job_check = execute(
                binary,
                cwd,
                session,
                'log_metadata = jobs()[0]\nprint(log_job.status, log_job.returncode, log_metadata["stdout_lines"], log_metadata["stdout_truncated"])',
            )
            if job_check["text"].strip() != "completed 0 40000 False":
                raise RuntimeError(f"large log job failed validation: {job_check['text']!r}")

            selected = execute(
                binary,
                cwd,
                session,
                'first_line = log_job.lines(1, 1)\nlast_line = log_job.lines(40000, 40000)\nprint(f"{first_line}\\n{last_line}")',
            )
            known_lines = selected["text"].splitlines()
            expected_lines = ["line-00000", "line-39999"]
            if known_lines != expected_lines:
                raise RuntimeError(f"selected log lines differ: {known_lines!r}")
            full_log_bytes = 40000 * len(b"line-00000\n")
            returned_bytes = len(selected["text"].encode("utf-8"))
        finally:
            try:
                call(binary, cwd, session, "stop")
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass

    return {
        "binary": str(binary),
        "runs": runs,
        "cold_exec_ms": cold_ms,
        "warm_exec_ms": warm_ms,
        "median_warm_ms": median(warm_ms),
        "log_lines": 40000,
        "full_log_bytes": full_log_bytes,
        "returned_bytes": returned_bytes,
        "known_lines": known_lines,
    }


# This is a kernel comparison, not an agent or model benchmark. Each runtime
# executes identical cells. Keep the direct CPython driver small and account
# for its stdio framing just as we do for the MCP and RLM transports.
PYTHON_DRIVER = """
import contextlib, io, json, sys
scope = {}
for line in sys.stdin:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exec(json.loads(line)["code"], scope)
    print(json.dumps({"text":output.getvalue()}), flush=True)
"""

LOG = """builds += 1
log = [f"line-{i:05d}" for i in range(40000)]
for i in (101, 17823, 39201):
    log[i] += " FAILED"
print(len(log), sum(len(s.encode()) + 1 for s in log), builds)"""
QUERY = """print(*(f"{i}:{s}" for i, s in enumerate(log, 1) if 'FAILED' in s), sep='\\n')
print(log[0], log[-1], builds)"""
EXPECTED = "102:line-00101 FAILED\n17824:line-17823 FAILED\n39202:line-39201 FAILED\nline-00000 line-39999 1"
CELLS = [
    ("cold", "builds = 0\nx = 40\nprint(x + 2)", "42"),
    ("warm", "x += 1\nprint(x + 2)", "43"),
    ("generate", LOG, "40000 440021 1"),
    ("select", QUERY, EXPECTED),
    ("repeat", QUERY, EXPECTED),
]


class Wire:
    """Serial, deadline-bounded JSON lines for the local runtime adapters."""

    def __init__(self, child: subprocess.Popen, sample: dict):
        self.child = child
        self.sample = sample
        self.pending = bytearray()
        # A thread reads, since Windows cannot wait for a pipe with a deadline.
        self.chunks = queue.SimpleQueue()
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()

    def _receive(self) -> None:
        while chunk := os.read(self.child.stdout.fileno(), 65536):
            self.chunks.put(chunk)
        self.chunks.put(b"")

    def close(self) -> None:
        """End the runtime by closing its input, or by force after ten seconds."""
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait(timeout=5)
        # Another process can still hold the output, and closing it would wait for the thread.
        self.reader.join(timeout=5)
        if not self.reader.is_alive():
            self.child.stdout.close()

    def write(self, value: dict) -> None:
        data = json.dumps(value, separators=(",", ":")).encode() + b"\n"
        self.child.stdin.write(data)
        self.child.stdin.flush()
        self.sample["sent_bytes"] += len(data)

    def read(self, deadline: float) -> dict:
        while b"\n" not in self.pending:
            try:
                chunk = self.chunks.get(timeout=max(0, deadline - time.perf_counter()))
            except queue.Empty:
                raise TimeoutError("runtime response timed out") from None
            if not chunk:
                raise RuntimeError("runtime exited before returning a frame")
            self.sample["received_bytes"] += len(chunk)
            self.pending.extend(chunk)
            if len(self.pending) > 1024 * 1024:
                raise RuntimeError("oversized runtime response")
        line, _, self.pending = self.pending.partition(b"\n")
        return json.loads(line)

    def rpc(self, index: int, method: str, params: dict) -> dict:
        self.write({"jsonrpc": "2.0", "id": index, "method": method, "params": params})
        deadline = time.perf_counter() + 30
        while True:
            reply = self.read(deadline)
            if "id" not in reply:
                continue
            if reply["id"] != index or "result" not in reply:
                raise RuntimeError(f"invalid {method} reply: {str(reply)[:240]}")
            return reply["result"]

    def initialize(self, kind: str) -> None:
        if kind == "rlm":
            ready = self.read(time.perf_counter() + 30)
            if ready.get("event") != "ready" or ready.get("protocol") != 3:
                raise RuntimeError("expected Prime Agent RLM protocol 3")
            self.sample["runtime"] = ready
        elif kind != "python":
            result = self.rpc(0, "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "irippybox-benchmark", "version": "1"},
            })
            self.sample["runtime"] = result.get("serverInfo")
            self.write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def cell(self, kind: str, index: int, code: str) -> str:
        if kind == "python":
            self.write({"code": code})
            return self.read(time.perf_counter() + 30)["text"]
        if kind == "rlm":
            self.write({"type": "execute", "id": str(index), "code": code})
            output = []
            deadline = time.perf_counter() + 30
            while True:
                frame = self.read(deadline)
                if frame.get("id") != str(index) or frame.get("event") not in ("stdout", "done"):
                    raise RuntimeError(f"unexpected kernel event: {str(frame)[:240]}")
                if frame["event"] == "done":
                    if frame.get("status") != "ok":
                        raise RuntimeError("kernel reported a failed execution")
                    return "".join(output)
                output.append(frame["text"])
        name = "execute_ipython_cell" if kind == "ipybox" else "execute"
        result = self.rpc(index, "tools/call", {"name": name, "arguments": {"code": code}})
        if result.get("isError"):
            raise RuntimeError(f"{name} failed: {str(result)[:240]}")
        texts = [item["text"] for item in result["content"] if item["type"] == "text"]
        if kind == "irippybox":
            # The items after the output name the session. The model reads them too.
            self.sample["returned_text_bytes"] += sum(len(text.encode()) for text in texts[1:])
            texts = texts[:1]
        return "".join(texts)


def trial(kind: str, executable: Path, source: Path | None = None) -> dict:
    sample = {"accepted": False, "sent_bytes": 0, "received_bytes": 0, "calls": 0,
              "returned_text_bytes": 0, "cells": [], "duplicate_build_avoided": False}
    # The name is short because the path of a socket has a limit. On Windows a
    # stopped session can hold its folder for a moment longer.
    with tempfile.TemporaryDirectory(prefix="bench-", ignore_cleanup_errors=WINDOWS) as temp:
        cwd = Path(temp)
        session = f"comparison_{secrets.token_hex(8)}"
        # No API keys, host workspace, private settings, or ambient model configuration.
        env = {"HOME": temp, "TMPDIR": temp, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
               "PATH": f"{executable.parent}{os.pathsep}{os.defpath}"}
        if WINDOWS:
            env.update(SYSTEMROOT=os.environ["SYSTEMROOT"], USERPROFILE=temp, TEMP=temp, TMP=temp)
        if kind == "python":
            command = [executable, "-I", "-u", "-c", PYTHON_DRIVER]
        elif kind == "rlm":
            env["PYTHONPATH"] = str(source)
            command = [executable, "-m", "rlm.repl"]
        elif kind == "ipybox":
            # ipybox builds a separate Jupyter environment from KERNEL_ENV_*.
            env["KERNEL_ENV_HOME"] = temp
            env["KERNEL_ENV_TMPDIR"] = temp
            command = [executable, "--workspace", temp, "--log-level", "ERROR"]
        else:
            env["IRIPPYBOX_PYTHON"] = sys.executable
            command = [executable, "--session", session, "mcp"]
        child = None
        start = time.perf_counter()
        try:
            child = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            wire = Wire(child, sample)
            wire.initialize(kind)
            sample["startup_ms"] = (time.perf_counter() - start) * 1000
            for index, (name, code, expected) in enumerate(CELLS, 1):
                sample["calls"] += 1
                before = time.perf_counter()
                # Jupyter and MCP may flush output on separate channels. Ask
                # every interpreter to flush before reporting completion.
                cell = {"phase": name, "correct": False}
                sample["cells"].append(cell)
                try:
                    result = wire.cell(kind, index, code + "\nimport sys\nsys.stdout.flush()")
                finally:
                    cell["ms"] = (time.perf_counter() - before) * 1000
                sample["returned_text_bytes"] += len(result.encode())
                cell.update(output=result, correct=result.strip() == expected)
                if index == 1:
                    sample["cold_ms"] = (time.perf_counter() - start) * 1000
                if result.strip() != expected:
                    raise RuntimeError(f"incorrect {name} result")
            sample["duplicate_build_avoided"] = True
            sample["accepted"] = True
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            sample["error"] = str(error)
        finally:
            sample["elapsed_ms"] = (time.perf_counter() - start) * 1000
            if child is not None:
                wire.close()
                if child.returncode:
                    sample["accepted"] = False
                    sample.setdefault("error", f"runtime exited with {child.returncode}")
            if kind == "irippybox" and sample["calls"]:
                try:
                    subprocess.run([executable, "--session", session, "stop"], cwd=cwd,
                                   env=env, capture_output=True, timeout=10, check=True)
                except (OSError, subprocess.SubprocessError) as error:
                    sample["accepted"] = False
                    sample["cleanup_error"] = str(error)
            sample["total_ms"] = (time.perf_counter() - start) * 1000
    return sample


def summarize(samples: list[dict]) -> dict:
    passed = sum(s["accepted"] for s in samples)
    costs = {key: sum(sample[key] for sample in samples)
             for key in ("total_ms", "elapsed_ms", "calls", "sent_bytes", "received_bytes",
                         "returned_text_bytes")}
    times = [s["elapsed_ms"] for s in samples]
    return {"samples": samples, "accepted": passed, "attempts": len(samples),
            "verified_reuses": sum(s["duplicate_build_avoided"] for s in samples),
            "total_cost": costs,
            "cost_per_accepted": {k: v / passed for k, v in costs.items()} if passed else None,
            "median_elapsed_ms": median(times), "stddev_elapsed_ms": pstdev(times)}


def fingerprint(path: Path) -> str:
    with path.open("rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest()


def compare(runs: int, candidate: Path, baseline: Path | None = None) -> dict:
    runtimes = {"candidate": ("irippybox", candidate, None),
                "direct_python": ("python", Path(sys.executable), None)}
    skipped = {}
    if baseline is not None:
        baseline = baseline.expanduser().resolve(strict=True)
        if fingerprint(candidate) == fingerprint(baseline):
            raise ValueError("baseline and candidate are identical binaries")
        runtimes["baseline"] = ("irippybox", baseline, None)

    # Probe only installed runtimes. Use their kernels directly, never the
    # user's shared workspace launcher, model session or account.
    share = Path.home() / ".local/share"
    ipybox = Path(shutil.which("ipybox") or share / "ipybox-venv/bin/ipybox")
    if ipybox.is_file() and os.access(ipybox, os.X_OK):
        runtimes["ipybox"] = ("ipybox", ipybox, None)
    else:
        skipped["ipybox"] = "no local ipybox stdio executable"
    prime = share / "prime-agent/prime-agent-runtime/src"
    interpreter = Path.home() / ".prime/agent/kernel-venv/bin/python"
    if (prime / "rlm/repl.py").is_file() and interpreter.is_file():
        runtimes["prime_agent_kernel"] = ("rlm", interpreter, prime)
    else:
        skipped["prime_agent_kernel"] = "no local Prime Agent RLM kernel and interpreter"

    samples = {name: [] for name in runtimes}
    names = list(runtimes)
    order = []
    for iteration in range(runs):
        offset = iteration % len(names)
        sequence = names[offset:] + names[:offset]
        order.append(sequence)
        for name in sequence:
            samples[name].append(trial(*runtimes[name]))
    results = {}
    for name, (kind, executable, source) in runtimes.items():
        results[name] = {"adapter": kind, "executable": str(executable),
                         "sha256": fingerprint(executable), **summarize(samples[name])}
        if kind == "ipybox":
            # FastMCP's serverInfo.version identifies the transport library.
            sites = list((executable.parent.parent / "lib").glob("python*/site-packages"))
            packages = importlib.metadata.distributions(path=sites, name="ipybox")
            package = next(iter(packages), None)
            if package:
                results[name]["package_version"] = package.version
                results[name]["server_sha256"] = fingerprint(package.locate_file("ipybox/mcp_server.py"))
        if source is not None:
            results[name]["kernel_sha256"] = fingerprint(source / "rlm/repl.py")
    return {
        "workload": "Stateful query over 40,000 lines, three known failures, two reads, one generation",
        "logical_log_bytes": 440021, "order": order, "runtimes": results, "skipped": skipped,
        "host": {"platform": platform.platform(), "cpu_count": os.cpu_count(),
                 "load_average": os.getloadavg(), "python": platform.python_version()},
        "scope": "One fresh process per trial. Calls count cells. Wire bytes include startup and cells. "
                 "Elapsed time includes startup. Total time also includes cleanup. No model or tokens.",
        "correct": all(result["accepted"] == runs for result in results.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5, help="number of warm-cell samples (default: 5)")
    parser.add_argument("--compare", action="store_true",
                        help="also compare fresh local Python, ipybox and Prime Agent kernels")
    parser.add_argument("--baseline", type=Path,
                        help="include a distinct prior irippybox binary (implies --compare)")
    args = parser.parse_args()
    if args.runs <= 0:
        parser.error("--runs must be positive")
    try:
        report = run(args.runs)
        if args.compare or args.baseline:
            report["comparison"] = compare(args.runs, binary_path(), args.baseline)
    except Exception as error:
        print(f"benchmark failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("comparison", {}).get("correct", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
