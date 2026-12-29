"""Experiments for the Windows version. Each prints what the system really does."""
import ctypes
from ctypes import wintypes
import msvcrt
import os
import shutil
import subprocess
import sys
import time
import uuid

k = ctypes.WinDLL("kernel32", use_last_error=True)
nt = ctypes.WinDLL("ntdll")
HANDLE, DWORD = wintypes.HANDLE, wintypes.DWORD
k.CreateEventW.restype = k.CreateNamedPipeW.restype = HANDLE
k.CreateJobObjectW.restype = k.OpenProcess.restype = HANDLE
k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
k.SetEvent.argtypes = k.CloseHandle.argtypes = [HANDLE]
k.WaitForSingleObject.argtypes = [HANDLE, DWORD]
k.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR] + [DWORD] * 6 + [ctypes.c_void_p]
k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
k.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD]
k.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
k.OpenProcess.argtypes = [DWORD, wintypes.BOOL, DWORD]
k.TerminateProcess.argtypes = [HANDLE, wintypes.UINT]
k.GetNamedPipeServerProcessId.argtypes = k.GetNamedPipeClientProcessId.argtypes = [
    HANDLE, ctypes.POINTER(DWORD)]
k.ReadProcessMemory.argtypes = [HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
nt.NtQueryInformationProcess.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, ctypes.c_void_p]
BAD = HANDLE(-1).value


def show(name, value):
    print(f"{name}: {value}", flush=True)


def attempt(name, probe):
    try:
        show(name, probe())
    except Exception as error:
        show(name, f"FAILED {type(error).__name__}: {error}")


def check(result):
    if not result or result == BAD:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


WORKER = r"""
import _thread, ctypes, os, signal, socket, subprocess, sys, threading, time
from ctypes import wintypes
how, event, case = sys.argv[1:]
k = ctypes.WinDLL("kernel32")
k.CreateEventW.restype = wintypes.HANDLE
k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
handle = k.CreateEventW(None, True, False, event)
def watch():
    k.WaitForSingleObject(handle, 0xFFFFFFFF)
    signal.raise_signal(signal.SIGINT) if how == "raise_signal" else _thread.interrupt_main()
def limit():
    time.sleep(7)
    print("stuck", flush=True)
    os._exit(3)
for target in (watch, limit):
    threading.Thread(target=target, daemon=True).start()
print("ready", flush=True)
start = time.monotonic()
try:
    exec(case)
    print("not interrupted", flush=True)
except KeyboardInterrupt:
    print("interrupted", flush=True)
os._exit(0)
"""


def interrupt(how, case):
    name = f"probe-{uuid.uuid4().hex}"
    event = check(k.CreateEventW(None, True, False, name))
    child = subprocess.Popen([sys.executable, "-c", WORKER, how, name, case], stdout=subprocess.PIPE,
                             text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    child.stdout.readline()
    time.sleep(0.5)
    start = time.monotonic()
    check(k.SetEvent(event))
    text = child.stdout.readline().strip()
    took = time.monotonic() - start
    child.kill()
    child.wait()
    k.CloseHandle(event)
    return f"{text} after {took:.2f} s"


def make_pipe(path, first):
    # duplex, FILE_FLAG_FIRST_PIPE_INSTANCE, byte mode, PIPE_REJECT_REMOTE_CLIENTS
    return k.CreateNamedPipeW(path, 3 | (0x80000 if first else 0), 8, 255, 65536, 65536, 0, None)


def pipes():
    name = f"irippybox.probe.{uuid.uuid4().hex}"
    path = rf"\\.\pipe\{name}"
    servers = [check(make_pipe(path, True)), check(make_pipe(path, False))]
    taken = make_pipe(path, True)
    taken = f"refused with error {ctypes.get_last_error()}" if taken == BAD else "allowed twice"
    clients = [open(path, "r+b", buffering=0) for _ in servers]
    peers = []
    for client in clients:
        pid = DWORD()
        check(k.GetNamedPipeServerProcessId(HANDLE(msvcrt.get_osfhandle(client.fileno())), ctypes.byref(pid)))
        peers.append(pid.value == os.getpid())
    listed = name in os.listdir("\\\\.\\pipe\\")
    for client in clients:
        client.close()
    for server in servers:
        k.CloseHandle(server)
    gone = name not in os.listdir("\\\\.\\pipe\\")
    return f"two clients, peers known {peers}, second owner {taken}, listed {listed}, gone after close {gone}"


class Limits(ctypes.Structure):
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", DWORD), ("sets", ctypes.c_size_t * 2),
                ("active", DWORD), ("affinity", ctypes.c_size_t), ("priority", DWORD),
                ("scheduling", DWORD), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


AGENT = r"""
import subprocess, sys
sys.stdin.readline()
sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
try:
    child = subprocess.Popen(sleeper, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **quiet)
    print("breakaway", child.pid, flush=True)
except OSError as error:
    child = subprocess.Popen(sleeper, creationflags=flags, **quiet)
    print(f"breakaway-refused-{error.winerror}", child.pid, flush=True)
sys.stdin.readline()
"""


def survives(extra):
    job = check(k.CreateJobObjectW(None, None))
    limits = Limits(flags=0x2000 | extra)  # KILL_ON_JOB_CLOSE
    check(k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
    agent = subprocess.Popen([sys.executable, "-c", AGENT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    check(k.AssignProcessToJobObject(job, HANDLE(int(agent._handle))))
    agent.stdin.write("go\n")
    agent.stdin.flush()
    how, pid = agent.stdout.readline().split()
    daemon = check(k.OpenProcess(0x100001, False, int(pid)))  # SYNCHRONIZE, TERMINATE
    k.CloseHandle(job)
    agent.wait(5)
    time.sleep(0.5)
    alive = k.WaitForSingleObject(daemon, 0) == 0x102
    k.TerminateProcess(daemon, 1)
    return f"{how}, session {'survives' if alive else 'ends with the agent'}"


def environment():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(9)"],
                             env={**os.environ, "PROBE_ID": "conversation-7"})
    try:
        time.sleep(0.5)
        process = check(k.OpenProcess(0x410, False, child.pid))  # QUERY_INFORMATION, VM_READ

        def read(address, size):
            data = ctypes.create_string_buffer(size)
            check(k.ReadProcessMemory(process, address, data, size, None))
            return data.raw

        basic = (ctypes.c_size_t * 6)()
        nt.NtQueryInformationProcess(process, 0, basic, ctypes.sizeof(basic), None)
        parameters = int.from_bytes(read(basic[1] + 0x20, 8), "little")
        address = int.from_bytes(read(parameters + 0x80, 8), "little")
        size = int.from_bytes(read(parameters + 0x3F0, 8), "little")
        return "PROBE_ID=conversation-7" in read(address, size).decode("utf-16-le", "replace")
    finally:
        child.kill()
        child.wait()


def shells():
    git = shutil.which("git")
    bash = os.path.join(os.path.dirname(os.path.dirname(git)), "bin", "bash.exe") if git else ""
    text = f"bash on PATH {shutil.which('bash')}, next to git {bash if os.path.exists(bash) else None}"
    if os.path.exists(bash):
        command = "printf '%s|' \"a b\" 'c\"d' \"$HOME\"; echo done | tr a-z A-Z; exit 3"
        result = subprocess.run([bash, "-c", command], capture_output=True, text=True)
        text += f", ran {result.stdout.strip()!r} code {result.returncode}"
    return text + f", powershell {shutil.which('powershell')}, pwsh {shutil.which('pwsh')}"


def locked_folder():
    folder = os.path.join(os.environ["TEMP"], f"probe-{uuid.uuid4().hex}")
    os.mkdir(folder)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(9)"], cwd=folder)
    try:
        time.sleep(0.5)
        os.rename(folder, folder + "-moved")
        return "can be renamed"
    except OSError as error:
        return f"cannot be renamed, error {error.winerror}"
    finally:
        child.kill()
        child.wait()


show("python", f"{sys.version.split()[0]} at {sys.executable}, py {shutil.which('py')}, python3 {shutil.which('python3')}")
attempt("pipes", pipes)
attempt("agent's job forbids breakaway", lambda: survives(0))
attempt("agent's job allows breakaway", lambda: survives(0x800))
attempt("environment of a child", environment)
attempt("shells", shells)
attempt("folder in use", locked_folder)
CASES = {
    "sleep": "time.sleep(5)",
    "loop": "while time.monotonic() - start < 5: pass",
    "lock": "threading.Event().wait(5)",
    "recv": "a, b = socket.socketpair(); a.recv(1)",
    "child": "subprocess.run([sys.executable, '-c', 'import time; time.sleep(5)'])",
    "os.system": "os.system('ping -n 6 127.0.0.1 > NUL')",
}
for method in ("raise_signal", "interrupt_main"):
    for title, source in CASES.items():
        attempt(f"{method} {title}", lambda: interrupt(method, source))
