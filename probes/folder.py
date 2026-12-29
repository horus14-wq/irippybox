"""Show which process keeps the folder of a stopped session in use on Windows."""

import os
import subprocess
import sys
import tempfile
import time
from collections import Counter

import psutil

sys.path.insert(0, "tests")
from support import home_env

BINARY = os.environ["IRIPPYBOX_BIN"]
CASES = {
    "only listed": [["bg", "true"]],
    "failed job": [["bg", "printf one; exit 7"], ["wait", "1"]],
    "cancelled job": [["bg", "exec sleep 30"], ["cancel", "1"]],
    "running job": [["bg", "exec sleep 30"]],
    "cell": [["exec", "1"]],
}


def holders(folder, since):
    """The processes that work in the folder, and those that are new."""
    found = []
    for process in psutil.process_iter():
        try:
            new = process.create_time() >= since
            name = process.name()
        except psutil.Error:
            continue
        try:
            here = os.path.normcase(process.cwd()).startswith(os.path.normcase(folder))
            where = "IN FOLDER" if here else "elsewhere"
        except (psutil.Error, OSError) as error:
            here, where = new, type(error).__name__
        if here or new:
            found.append(f"{name} {where}")
    return found


def run(case, commands):
    folder = os.path.realpath(tempfile.mkdtemp(prefix="hold-"))
    work = os.path.join(folder, "work")
    os.mkdir(work)
    env = os.environ | home_env(folder)
    since = time.time()
    for command in [*commands, ["stop"]]:
        subprocess.run([BINARY, "--session", "hold", *command], cwd=work, env=env, capture_output=True, check=False)
    began = time.perf_counter()
    seen = Counter()
    while True:
        try:
            os.rmdir(work)
            return (time.perf_counter() - began) * 1000, seen
        except OSError as error:
            seen[str(error.winerror)] += 1
        if time.perf_counter() - began > 10:
            return float("inf"), seen
        seen.update(holders(work, since))


for case, commands in CASES.items():
    everything, times = Counter(), []
    for _ in range(12):
        took, seen = run(case, commands)
        times.append(took)
        everything += seen
    print(f"{case}: ms until the folder was free:", *(f"{took:.0f}" for took in times), flush=True)
    for name, count in everything.most_common(12):
        print(f"    {count:4} {name}", flush=True)
