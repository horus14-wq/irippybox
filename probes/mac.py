"""Experiments for the macOS version. Each prints what the system really does."""
import ctypes
import os
import resource
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

libc = ctypes.CDLL(None, use_errno=True)


def show(name, value):
    print(f"{name}: {value}", flush=True)


def attempt(name, probe):
    try:
        show(name, probe())
    except Exception as error:
        show(name, f"FAILED {type(error).__name__}: {error}")


def environment(pid):
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(1 << 20)
    data = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, data, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "sysctl")
    return data.raw[:size.value]


def reads_environment(argv):
    child = subprocess.Popen(argv, env={**os.environ, "PROBE_ID": "conversation-7"})
    try:
        time.sleep(0.5)
        return b"PROBE_ID=conversation-7" in environment(child.pid)
    finally:
        child.kill()
        child.wait()


def peer():
    path = f"/tmp/probe-{os.getpid()}.sock"
    with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as client:
        server.bind(path)
        server.listen()
        client.connect(path)
        pid = client.getsockopt(0, 2, 4)  # SOL_LOCAL, LOCAL_PEERPID
        os.unlink(path)
        return struct.unpack("i", pid)[0] == os.getpid()


def half_close(unread):
    ours, theirs = socket.socketpair()
    with ours, theirs:
        if unread:
            theirs.send(b"x")
        queue = select.kqueue()
        queue.control([select.kevent(ours, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)
        before = [bool(e.flags & select.KQ_EV_EOF) for e in queue.control(None, 1, 0.1)]
        theirs.shutdown(socket.SHUT_WR)
        after = [bool(e.flags & select.KQ_EV_EOF) for e in queue.control(None, 1, 0.5)]
        poller = select.poll()
        poller.register(ours, 0)
        return f"kqueue end-of-file before {before} after {after}, poll without events {poller.poll(200)}"


def processes():
    child = subprocess.Popen(["/bin/sh", "-c", "sleep 20 & sleep 20"], start_new_session=True)
    try:
        time.sleep(0.5)
        pids = (ctypes.c_int * 64)()
        size = libc.proc_listpids(2, child.pid, pids, ctypes.sizeof(pids))  # PROC_PGRP_ONLY
        found = [pid for pid in pids[: size // 4] if pid]
        starts = []
        for pid in found:
            info = ctypes.create_string_buffer(136)
            libc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, 136)  # PROC_PIDTBSDINFO
            starts.append("%d.%06d" % struct.unpack_from("QQ", info, 120))
        return f"{len(found)} in the group, sessions {[os.getsid(p) == child.pid for p in found]}, started {starts}"
    finally:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def guard():
    """A guard must end the group of a job after its supervisor was killed."""
    supervisor = """
import os, subprocess, sys, time
reader, writer = os.pipe()
job = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & sleep 60"], start_new_session=True)
code = "import os,signal,sys; os.read(int(sys.argv[1]), 1); os.killpg(int(sys.argv[2]), signal.SIGKILL)"
subprocess.Popen([sys.executable, "-c", code, str(reader), str(job.pid)],
                 pass_fds=[reader], start_new_session=True)
print(job.pid, flush=True)
time.sleep(60)
"""
    process = subprocess.Popen([sys.executable, "-c", supervisor], stdout=subprocess.PIPE, text=True)
    group = int(process.stdout.readline())
    time.sleep(1)
    process.kill()
    process.wait()
    start = time.monotonic()
    while time.monotonic() - start < 5:
        pids = (ctypes.c_int * 64)()
        if not libc.proc_listpids(2, group, pids, ctypes.sizeof(pids)):
            return f"group gone after {time.monotonic() - start:.2f} s"
        time.sleep(0.02)
    os.killpg(group, signal.SIGKILL)
    return "group still there after 5 s"


def memory_limit():
    code = ("import resource; resource.setrlimit(resource.RLIMIT_AS, (1 << 29, 1 << 29)); "
            "b = bytearray(1 << 30); print('allocated 1 GiB in spite of a 512 MiB limit')")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    return (result.stdout or result.stderr).strip().splitlines()[-1]


def wakes(code):
    """SIGINT and then SIGURG must end a blocked call, as on Linux."""
    source = f"""
import os, signal, socket, sys, time
signal.signal(signal.SIGURG, lambda *_: None)
print("ready", flush=True)
start = time.monotonic()
try:
    {code}
    print("not interrupted")
except KeyboardInterrupt:
    print("interrupted")
"""
    child = subprocess.Popen([sys.executable, "-c", source], stdout=subprocess.PIPE, text=True)
    child.stdout.readline()
    time.sleep(0.5)
    start = time.monotonic()
    child.send_signal(signal.SIGINT)
    time.sleep(0.25)
    if child.poll() is None:
        child.send_signal(signal.SIGURG)
    try:
        text, _ = child.communicate(timeout=6)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        return "stuck"
    return f"{text.strip()} after {time.monotonic() - start:.2f} s"


show("python", sys.version.split()[0])
show("os.waitid", hasattr(os, "waitid"))
show("descriptor limit", resource.getrlimit(resource.RLIMIT_NOFILE))
attempt("environment of python", lambda: reads_environment([sys.executable, "-c", "import time; time.sleep(9)"]))
attempt("environment of /bin/sleep", lambda: reads_environment(["/bin/sleep", "9"]))
if node := shutil.which("node"):
    attempt("environment of node", lambda: reads_environment([node, "-e", "setTimeout(() => {}, 9000)"]))
attempt("peer process", peer)
attempt("half close, nothing unread", lambda: half_close(False))
attempt("half close, data unread", lambda: half_close(True))
attempt("processes", processes)
attempt("guard", guard)
attempt("memory limit", memory_limit)
attempt("interrupt sleep", lambda: wakes("time.sleep(5)"))
attempt("interrupt loop", lambda: wakes("while time.monotonic() - start < 5: pass"))
attempt("interrupt recv", lambda: wakes("a, b = socket.socketpair(); a.recv(1)"))
