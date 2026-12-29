"""Does Windows have what the core needs? Prints one line per question."""
import ctypes
from ctypes import wintypes
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

ws = ctypes.WinDLL("ws2_32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
SOCKET = ctypes.c_size_t
ws.socket.restype = SOCKET
ws.accept.restype = SOCKET
ws.accept.argtypes = [SOCKET, ctypes.c_void_p, ctypes.c_void_p]
for name in ("bind", "connect"):
    getattr(ws, name).argtypes = [SOCKET, ctypes.c_char_p, ctypes.c_int]
ws.listen.argtypes = ws.shutdown.argtypes = [SOCKET, ctypes.c_int]
ws.closesocket.argtypes = [SOCKET]
ws.send.argtypes = ws.recv.argtypes = [SOCKET, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
ws.WSAIoctl.argtypes = [SOCKET, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
for name in ("CreateJobObjectW", "CreateEventW", "OpenProcess"):
    getattr(k32, name).restype = wintypes.HANDLE
k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                          wintypes.DWORD, ctypes.c_void_p]
k32.SetEvent.argtypes = [wintypes.HANDLE]
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
socket.socket().close()  # starts Winsock


class Poll(ctypes.Structure):
    _fields_ = [("fd", SOCKET), ("events", ctypes.c_short), ("revents", ctypes.c_short)]


def show(question, answer):
    print(f"{question}: {answer}", flush=True)


def attempt(question, function):
    try:
        show(question, function())
    except Exception as error:
        show(question, f"FAILED {type(error).__name__}: {error}")


def address(path):
    data = path.encode("utf-8")
    return struct.pack("<H", 1) + data + b"\0" * (108 - len(data))


def checked(result):
    if result not in (0,):
        raise OSError(ctypes.get_last_error(), "winsock")
    return result


def listen(path):
    server = ws.socket(1, 1, 0)
    checked(ws.bind(server, address(path), 110))
    checked(ws.listen(server, 16))
    return server


def connect(path):
    client = ws.socket(1, 1, 0)
    checked(ws.connect(client, address(path), 110))
    return client


def poll(sock, events, timeout):
    item = Poll(sock, events, 0)
    start = time.perf_counter()
    count = ws.WSAPoll(ctypes.byref(item), 1, timeout)
    return f"n={count} revents={item.revents:#x} {1000 * (time.perf_counter() - start):.0f}ms"


def peer(sock):
    pid, size = wintypes.DWORD(), wintypes.DWORD()
    checked(ws.WSAIoctl(sock, 0x58000100, None, 0, ctypes.byref(pid), 4, ctypes.byref(size), None, None))
    return pid.value


def pair(path):
    server = listen(path)
    client = connect(path)
    other = ws.accept(server, None, None)
    ws.closesocket(server)
    os.unlink(path)
    return client, other


def main():
    folder = tempfile.mkdtemp(prefix="irippybox-ü-")
    path = os.path.join(folder, "a.sock")
    show("path", ascii(path))
    server = listen(path)
    attempt("connect to a path with an umlaut", lambda: bool(connect(path)))
    attempt("second bind", lambda: listen(path))
    attempt("connect without a file", lambda: connect(os.path.join(folder, "none.sock")))
    attempt("delete the file while listening", lambda: os.unlink(path))
    attempt("connect after that", lambda: connect(path))
    ws.closesocket(server)
    stale = os.path.join(folder, "stale.sock")
    ws.closesocket(listen(stale))
    show("file stays after close", os.path.exists(stale))
    attempt("connect to a stale file", lambda: connect(stale))

    a, b = pair(os.path.join(folder, "p.sock"))
    attempt("own pid", os.getpid)
    attempt("peer of both ends", lambda: (peer(a), peer(b)))
    for events in (0, 0x100):
        show(f"idle, events={events:#x}", poll(b, events, 100))
    ws.send(a, b"unread", 6, 0)
    for events in (0, 0x100):
        show(f"unread data, events={events:#x}", poll(b, events, 100))
    ws.shutdown(a, 1)
    for events in (0, 0x100):
        show(f"half closed with unread data, events={events:#x}", poll(b, events, 100))
    buffer = ctypes.create_string_buffer(16)
    show("read", (ws.recv(b, buffer, 16, 0), buffer.value, ws.recv(b, buffer, 16, 0)))
    for events in (0, 0x100):
        show(f"half closed and read, events={events:#x}", poll(b, events, 100))
    ws.send(b, b"answer", 6, 0)
    show("answer after half close", (ws.recv(a, buffer, 16, 0), buffer.value))
    for how in ("close", "shutdown"):
        c, d = pair(os.path.join(folder, "q.sock"))
        action = (lambda c=c: ws.closesocket(c)) if how == "close" else (lambda c=c: ws.shutdown(c, 1))
        threading.Timer(0.2, action).start()
        show(f"wake by {how} after 200ms, events=0", poll(d, 0, 2000))

    child = """
import os, signal, socket, sys, threading, time, _winapi
channel = socket.socket(fileno=int(sys.argv[1]))
event = int(sys.argv[2])
def wait():
    while _winapi.WaitForSingleObject(event, _winapi.INFINITE) == 0:
        signal.raise_signal(signal.SIGINT)
threading.Thread(target=wait, daemon=True).start()
reader, writer = channel.makefile('rb'), channel.makefile('wb')
writer.write(b'%r %r\\n' % (int(channel.family), reader.readline())); writer.flush()
for _ in range(2):
    start = time.perf_counter()
    try:
        time.sleep(5)
    except KeyboardInterrupt:
        writer.write(b'interrupted after %d ms\\n' % (1000 * (time.perf_counter() - start))); writer.flush()
subprocess = __import__('subprocess')
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
writer.write(b'child started\\n'); writer.flush()
time.sleep(60)
"""
    a, b = pair(os.path.join(folder, "r.sock"))
    event = k32.CreateEventW(None, False, False, None)
    os.set_handle_inheritable(b, True)
    os.set_handle_inheritable(event, True)
    job = k32.CreateJobObjectW(None, None)
    start = time.perf_counter()
    process = subprocess.Popen([sys.executable, "-c", child, str(b), str(event)],
                               close_fds=False, creationflags=0x4 | 0x08000000)
    assigned = k32.AssignProcessToJobObject(job, int(process._handle))
    resumed = ntdll.NtResumeProcess(int(process._handle))
    ws.closesocket(b)
    show("job assigned, resumed", (assigned, resumed, f"{1000 * (time.perf_counter() - start):.0f}ms"))
    ws.send(a, b"hello\n", 6, 0)
    large = ctypes.create_string_buffer(200)

    def line():
        size = ws.recv(a, large, 199, 0)
        return large.raw[:max(size, 0)]
    show("inherited socket: family and line", line())
    for _ in range(2):
        time.sleep(0.3)
        k32.SetEvent(event)
        show("interrupt by event", line())
    show("grandchild", line())
    ids = (ctypes.c_size_t * 34)()
    k32.QueryInformationJobObject(job, 3, ids, ctypes.sizeof(ids), None)
    show("processes in the job", ids[0] >> 32)
    start = time.perf_counter()
    show("terminate the job", k32.TerminateJobObject(job, 9))
    show("exit code", (process.wait(5), f"{1000 * (time.perf_counter() - start):.0f}ms"))
    show("connection after that", poll(a, 0, 2000))


main()
