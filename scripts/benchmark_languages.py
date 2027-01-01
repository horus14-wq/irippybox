#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["psutil>=6,<8"]
# ///
"""Time cold and warm cells, resident memory and interrupts in fresh sessions.

Run with uv run scripts/benchmark_languages.py --runs 3 --warm 7.
Use --language multiple times to measure a subset. All selected runtimes must
be available in an empty working directory. This script never installs them.
"""

import argparse
import json
import os
from pathlib import Path
import platform
import secrets
from statistics import median
import subprocess
import sys
import tempfile
import time

import psutil


NODE_LOOP = "require('node:fs').writeFileSync('ready', ''); while (true) {}"
# Define once, read from subsequent cells, then interrupt a long-running cell.
CELLS = {
    "python": ("n = 40", "n + 2", "import time\nopen('ready', 'w').close()\ntime.sleep(120)"),
    "javascript": ("const n = 40", "n + 2", NODE_LOOP),
    "typescript": ("const n: number = 40", "n + 2", NODE_LOOP),
    "julia": ("n = 40", "n + 2", 'write("ready", "ok"); sleep(120)'),
    "go": ("n := 40", "n + 2", 'import "os"\nos.WriteFile("ready", []byte("ok"), 0600)\nfor {}'),
    "rust": ("let n = 40;", "n + 2",
             'std::fs::write("ready", "ok").unwrap(); '
             'while !std::path::Path::new(env!("IRIPPYBOX_INTERRUPT")).exists() {'
             'std::thread::sleep(std::time::Duration::from_millis(10)); }'),
    "mojo": ("var n = 40", "print(n + 2)",
             'with open("ready", "w") as f:\n    f.write("ok")\n    while not flag.exists():\n        pass'),
}


def tree_memory(session):
    # Only inspect the daemon we started. Include the adapter, helpers and
    # interpreter even when a language runs its REPL in a separate terminal.
    matches = []
    for process in psutil.process_iter(["cmdline"]):
        argv = process.info["cmdline"] or []
        if argv[1:] == ["--session", session, "daemon"]:
            matches.append(process)
    if len(matches) != 1:
        raise RuntimeError(f"Expected one benchmark daemon, found {len(matches)}")
    daemon, = matches
    processes = [daemon, *daemon.children(recursive=True)]
    rss = sum(p.memory_info().rss for p in processes)
    return {"rss_mib": round(rss / 2**20, 2), "processes": len(processes)}


def elapsed(start):
    return round((time.perf_counter() - start) * 1000, 3)


def trial(binary, work, language, warm):
    session = "bench_" + secrets.token_hex(9)
    args = [binary, "--session", session, "--json"]
    execute = ["exec", "--lang", language]

    def call(*command):
        start = time.perf_counter()
        result = subprocess.run([*args, *command], cwd=work, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=240, text=True)
        ms = elapsed(start)
        if not result.stdout:
            raise RuntimeError(result.stderr)
        reply = json.loads(result.stdout)
        if not reply["ok"]:
            raise RuntimeError(reply["text"])
        return reply, ms

    assign, read, block = CELLS[language]

    def verify():
        reply, ms = call(*execute, read)
        if reply["text"].strip() != "42":
            raise RuntimeError(f"{language} lost its binding: {reply['text']!r}")
        return ms

    try:
        _, cold = call(*execute, assign)
        warm_times = [verify() for _ in range(warm)]
        memory = tree_memory(session)
        if language == "mojo":
            for stmt in ["from std.os import getenv", "from std.pathlib import Path",
                         'var flag = Path(getenv("IRIPPYBOX_INTERRUPT"))']:
                call(*execute, stmt)
        with subprocess.Popen([*args, *execute, block], cwd=work, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, text=True) as pending:
            try:
                limit = time.monotonic() + 180
                while not (work / "ready").exists():
                    if pending.poll() is not None:
                        raise RuntimeError(pending.communicate()[0])
                    if time.monotonic() >= limit:
                        raise TimeoutError(f"{language} failed to start its interrupt test")
                    time.sleep(.01)
                start = time.perf_counter()
                call("interrupt", "--lang", language)
                raw = pending.communicate(timeout=20)[0]
                interrupt = elapsed(start)
            finally:
                if pending.poll() is None:
                    pending.kill()
        reply = json.loads(raw)
        if reply.get("error_code") != "interrupted" or reply.get("state_lost"):
            raise RuntimeError(f"Unexpected interrupt response from {language}: {reply}")
        verify()
        return {"cold_ms": cold, "warm_ms": warm_times, **memory,
                "interrupt_ms": interrupt, "state_retained": True}
    finally:
        subprocess.run([*args, "stop"], cwd=work, stdin=subprocess.DEVNULL, capture_output=True,
                       check=True, timeout=30)


def summary(samples):
    result = {key: median(run[key] for run in samples) for key in ("cold_ms", "rss_mib", "interrupt_ms")}
    result["warm_ms"] = median(value for run in samples for value in run["warm_ms"])
    return {key: round(value, 3) for key, value in result.items()}


def measure(binary, languages, runs, warm):
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    result = {"binary": version, "os": platform.system(), "arch": platform.machine(),
              "runs": runs, "warm_per_run": warm, "languages": {}}
    # Keep paths and user names out of the exported measurements.
    with tempfile.TemporaryDirectory(prefix="irippybox-probes-") as directory:
        for language in languages:
            probe = subprocess.run([binary, "--json", "doctor", "--lang", language],
                                   cwd=directory, capture_output=True, text=True, timeout=60)
            if not probe.stdout:
                raise RuntimeError(probe.stderr)
            reply = json.loads(probe.stdout)
            if not reply["ok"]:
                raise RuntimeError(reply["text"])
            info = reply["languages"][language]
            versions = {key: info[key] for key in ("version", "node_version", "evcxr", "ixgo", "mojokernel",
                                                    "jupyter_client") if key in info}
            result["languages"][language] = {"versions": versions, "samples": []}
    for index in range(runs):
        for language in languages:
            print(f"{index + 1}/{runs} {language}", file=sys.stderr, flush=True)
            with tempfile.TemporaryDirectory(prefix="irippybox-bench-") as directory:
                sample = trial(binary, Path(directory).resolve(), language, warm)
                record = result["languages"][language]
                record["samples"].append(sample)
                record["median"] = summary(record["samples"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    name = "irippybox.exe" if os.name == "nt" else "irippybox"
    default = Path(__file__).resolve().parents[1] / "target/release" / name
    parser.add_argument("--binary", type=Path, default=os.environ.get("IRIPPYBOX_BIN", default))
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warm", type=int, default=7)
    parser.add_argument("--language", action="append", choices=CELLS)
    args = parser.parse_args()
    if args.runs < 1 or args.warm < 1:
        parser.error("--runs and --warm must be positive")
    languages = list(dict.fromkeys(args.language or CELLS))
    try:
        report = measure(args.binary.resolve(), languages, args.runs, args.warm)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, psutil.Error) as error:
        parser.exit(1, f"Benchmark failed. {error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
