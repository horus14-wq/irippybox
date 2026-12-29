"""Opt-in, local stdio MCP client exposed as ``mcp`` in the worker."""

import asyncio
import atexit
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, wait as wait_for
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar, copy_context
from copy import deepcopy
import json
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from uuid import uuid4

_WINDOWS = sys.platform == "win32"
_MAX_MESSAGE = 1024 * 1024
_MAX_CONFIG = 256 * 1024
_STDERR_LIMIT = 2048
_TIMEOUT = 30.0
_MAX_TIMEOUT = 86400
_STRAY_LINES = 200
_STRAY_LIMIT = 512
_DISCOVER_TIMEOUT = 2.0
_MODERN_VERSIONS = ("2026-07-28",)
_LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_META_PREFIX = "io.modelcontextprotocol/"
_TASKS = _META_PREFIX + "tasks"
_EVENTS = _META_PREFIX + "events"
_TERMINAL_TASK_STATES = {"completed", "failed", "cancelled"}
_TASK_STATES = _TERMINAL_TASK_STATES | {"working", "input_required"}
_EVENT_BATCH = 16
_EVENT_QUEUE = 64
_POLL_FLOOR = 1.0
_STREAM_NOTICE = "notifications/events/"
_SUBSCRIPTION_ID = _META_PREFIX + "subscriptionId"
_WAIT_DELIVERY = ContextVar("irippybox_wait_delivery", default=None)
_CALL_LIMIT = ContextVar("irippybox_mcp_timeout", default=None)
_CHAT_NAME =re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,23}")
_HANDOFF_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_CLIENT_INFO = {"name": "irippybox", "version": globals().get("IRIPPYBOX_VERSION", "0.0.0")}


def _modern_params(params, version, extension=None):
    return {
        **params,
        "_meta": {
            _META_PREFIX + "protocolVersion": version,
            _META_PREFIX + "clientInfo": _CLIENT_INFO,
            _META_PREFIX + "clientCapabilities": (
                {"extensions": {extension: {}}} if extension else {}
            ),
        },
    }


class _RemoteError(RuntimeError):
    def __init__(self, name, error):
        super().__init__(f"MCP server {name!r}: {error['message']} ({error['code']})")
        self.code = error["code"]
        self.data = error.get("data")


def _tool_result(result):
    if not isinstance(result.get("content"), list) or (
        "isError" in result and type(result["isError"]) is not bool
    ):
        raise RuntimeError("MCP server returned invalid tool output")
    return result


def _task_state(result, *, detailed, task_id=None):
    status = result.get("status")
    identifier = result.get("taskId")
    interval = result.get("pollIntervalMs")
    ttl = result.get("ttlMs")
    if (
        not isinstance(identifier, str) or not identifier
        or (task_id is not None and identifier != task_id)
        or not isinstance(status, str) or status not in _TASK_STATES
        or (interval is not None and (type(interval) is not int or interval < 0))
        or "ttlMs" not in result
        or (ttl is not None and (type(ttl) is not int or ttl < 0))
        or not all(isinstance(result.get(key), str) and result[key]
                   for key in ("createdAt", "lastUpdatedAt"))
    ):
        raise RuntimeError("MCP server returned invalid task state")
    if detailed:
        field = {"input_required": "inputRequests", "completed": "result", "failed": "error"}.get(status)
        if field and not isinstance(result.get(field), dict):
            raise RuntimeError(f"MCP task state {status!r} is missing {field}")
        if status == "failed":
            error = result["error"]
            if type(error.get("code")) is not int or not isinstance(error.get("message"), str):
                raise RuntimeError("MCP server returned an invalid task error")
    return result


class _Unanswered(TimeoutError):
    """The time for a request ran out, with the connection still in order."""


def _encode(message):
    try:
        return json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    except UnicodeEncodeError:
        raise ValueError("MCP arguments cannot contain lone surrogates") from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f"MCP arguments must be valid JSON ({error})") from None
    except TypeError as error:
        raise TypeError(f"MCP arguments must be JSON values ({error})") from None


def _limit(seconds):
    if type(seconds) not in (int, float) or not 0 < seconds <= _MAX_TIMEOUT:
        raise ValueError(f"MCP time limit must be a number of seconds above 0 and up to {_MAX_TIMEOUT}")
    return seconds


def _exited(process):
    """Check without reaping, which keeps the ID of its process group taken."""
    if process.returncode is not None:
        return True
    if _WINDOWS:
        return process.poll() is not None
    if sys.platform == "darwin":
        # Python has waitid() there only from 3.13 on.
        with closing(select.kqueue()) as queue:
            exited = select.kevent(process.pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)
            try:
                return bool(queue.control([exited], 1, 0))
            except ProcessLookupError:
                return True
    try:
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _wait_for_hangup(pipe, seconds):
    """Wait until no process has the other end of a pipe open."""
    if sys.platform != "darwin":
        poller = select.poll()
        poller.register(pipe, 0)
        poller.poll(seconds * 1000)
        return
    # poll() on macOS reports a hangup only together with unread data.
    end = time.monotonic() + seconds
    changes = [select.kevent(pipe, select.KQ_FILTER_READ, select.KQ_EV_ADD | select.KQ_EV_CLEAR)]
    with closing(select.kqueue()) as queue:
        while (left := end - time.monotonic()) > 0:
            if any(event.flags & select.KQ_EV_EOF for event in queue.control(changes, 1, left)):
                return
            changes = None


class _WindowsJobs:
    """Job objects hold a server with everything it starts, as process groups do on Unix."""

    def __init__(self):
        import ctypes
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.error = lambda: ctypes.WinError(ctypes.get_last_error())
        self.resume = ctypes.WinDLL("ntdll").NtResumeProcess
        self.resume.argtypes = [ctypes.c_void_p]
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        self.kernel.CreateJobObjectW.restype = ctypes.c_void_p
        self.kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.kernel.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self.kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        # The supervisor knows by this name what an interrupted cell leaves running.
        self.group = os.environ.get("IRIPPYBOX_GROUP", f"irippybox-{uuid4().hex}")
        self.servers = self.create(f"{self.group}-servers")

    def create(self, name):
        handle = self.kernel.CreateJobObjectW(None, name)
        if not handle:
            raise self.error()
        return handle

    def hold(self, process, job):
        """Let a suspended process run inside both job objects."""
        handle = int(process._handle)
        for outer in (self.servers, job):
            if not self.kernel.AssignProcessToJobObject(outer, handle):
                raise self.error()
        self.resume(handle)


class _WindowsServer:
    """Reads and writes with a limit on threads, for select() takes only sockets on Windows."""

    jobs = None

    def __init__(self, name, argv, env):
        cls = type(self)
        cls.jobs = cls.jobs or _WindowsJobs()
        own = f"{cls.jobs.group}-{uuid4().hex}"
        # A new irippybox session leaves all of these.
        env["IRIPPYBOX_GROUP"] = f"{own};{cls.jobs.group}-servers;{cls.jobs.group}"
        # Windows itself finds npx.exe by the name npx, but not npx.cmd.
        program = shutil.which(argv[0], path=env.get("PATH")) or argv[0]
        self.name = name
        self.writer = None
        self.job = cls.jobs.create(own)
        suspended = 4
        try:
            self.process = subprocess.Popen(
                [program, *argv[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, bufsize=0, creationflags=subprocess.CREATE_NO_WINDOW | suspended,
            )
            try:
                cls.jobs.hold(self.process, self.job)
            except OSError:
                self.process.kill()
                raise
        except OSError:
            cls.jobs.kernel.CloseHandle(self.job)
            raise
        self.chunks = queue.Queue(maxsize=16)
        self.reader = threading.Thread(target=self._collect, daemon=True)
        self.reader.start()

    def _collect(self):
        with self.process.stdout as pipe, suppress(OSError):
            while chunk := pipe.read(65536):
                self.chunks.put(chunk)
        self.chunks.put(b"")

    def receive(self, seconds):
        # An interrupt does not end a wait for another thread on Windows.
        end = time.monotonic() + seconds
        while True:
            with suppress(queue.Empty):
                return self.chunks.get(timeout=min(0.1, max(0, end - time.monotonic())))
            if time.monotonic() >= end:
                return None

    def send(self, data, seconds):
        failures = []

        def write():
            view = memoryview(data)
            try:
                while view:
                    view = view[self.process.stdin.write(view):]
            except OSError as error:
                failures.append(error)

        self.writer = threading.Thread(target=write, daemon=True)
        self.writer.start()
        end = time.monotonic() + seconds
        while self.writer.is_alive():
            if time.monotonic() >= end:
                raise TimeoutError(f"MCP server {self.name!r} timed out writing")
            self.writer.join(0.1)
        if failures:
            raise failures[0]

    def end(self):
        # The end of its input asks a server to end. A write in progress holds the pipe.
        if self.writer is None or not self.writer.is_alive():
            self.process.stdin.close()
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(0.5)
        type(self).jobs.kernel.TerminateJobObject(self.job, 1)
        type(self).jobs.kernel.CloseHandle(self.job)
        self.process.wait()
        # The reader can wait for room.
        while self.receive(0.15):
            pass
        if self.writer is not None:
            self.writer.join(0.15)
        if not self.process.stdin.closed and not (self.writer and self.writer.is_alive()):
            self.process.stdin.close()


class _StderrTail:
    def __init__(self, pipe):
        self.pipe = pipe
        self.tail = bytearray()
        self.lock = threading.Lock()
        self.done = threading.Event()
        if not _WINDOWS:
            os.set_blocking(pipe.fileno(), False)
        self.thread = threading.Thread(target=self._capture, daemon=True)
        self.thread.start()

    def _read(self, fd):
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            return None
        if chunk:
            with self.lock:
                self.tail.extend(chunk)
                del self.tail[:-_STDERR_LIMIT]
        return bool(chunk)

    def _capture(self):
        with self.pipe:
            fd = self.pipe.fileno()
            if _WINDOWS:
                while self._read(fd):
                    pass
                return
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            while not self.done.is_set():
                if poller.poll(50) and self._read(fd) is False:
                    return
            # Drain already buffered output without waiting for another writer.
            for _ in range(32):
                if not self._read(fd):
                    return

    def finish(self):
        self.done.set()
        self.thread.join(timeout=0.15)
        with self.lock:
            return self.tail.decode("utf-8", errors="replace").strip()


class _StreamInbox:
    def __init__(self):
        self.id = None
        self.frames = deque()
        self.size = 0
        self.overflow = False

    def append(self, kind, params):
        if self.overflow:
            return
        size = len(json.dumps(params))
        self.size += size
        if len(self.frames) >= _EVENT_BATCH or self.size > _MAX_MESSAGE:
            self.overflow = True
            return
        self.frames.append((kind, params))

    def drain(self):
        frames = list(self.frames)
        self.frames.clear()
        self.size = 0
        return frames


class _Connection:
    def __init__(self, name, config):
        self.name = name
        self.config = config
        # A caller can be interrupted without unwinding a partially read or
        # written frame. Other requests queue behind the in-flight exchange.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"mcp-{name}")
        self.retired = threading.Event()
        self.process = None
        self.stderr = None
        self.buffer = bytearray()
        self.next_id = 0
        self.protocol = None
        self.server_capabilities = {}
        self.catalogue = None
        self.catalogue_revision = 0
        self.streams = {}
        self.closed_streams = deque(maxlen=128)
        self.identity_revision = 0
        self.stray = b""
        self.stray_lines = 0
        # Set once nobody waits for the request in progress any more.
        self.abandoned = threading.Event()

    @property
    def identity(self):
        return self.process, self.identity_revision

    def _deadline(self):
        return time.monotonic() + (_CALL_LIMIT.get() or self.config.get("timeout_seconds", _TIMEOUT))

    def _start(self, deadline):
        previous_stderr = ""
        if self.process is not None:
            if not _exited(self.process):
                return
            previous_stderr = self._stop()
        # A longer limit is meant for calls that take long, not for the start.
        deadline = min(deadline, time.monotonic() + _TIMEOUT)
        try:
            self._spawn()
            probe_deadline = min(deadline, time.monotonic() + _DISCOVER_TIMEOUT)
            requested = _MODERN_VERSIONS[0]
            try:
                result = self._request("server/discover", _modern_params({}, requested), probe_deadline)
            except _RemoteError as error:
                if error.code == -32022:
                    supported = error.data.get("supported") if isinstance(error.data, dict) else None
                    version = self._select_modern(supported)
                    if version == requested:
                        raise RuntimeError(f"MCP server {self.name!r} rejected its advertised version") from error
                    result = self._request("server/discover", _modern_params({}, version), deadline)
                    self._use_modern(result)
                    return
            except (OSError, RuntimeError):
                # A silent or terminated probe may have a late reply or a partial
                # frame. Start legacy on a fresh stdio stream in that case.
                previous_stderr = self._stop() or previous_stderr
                self._spawn()
            else:
                # A malformed success is still a protocol failure, not legacy.
                self._use_modern(result)
                return

            if _exited(self.process):
                previous_stderr = self._stop() or previous_stderr
                self._spawn()
            result = self._request(
                "initialize",
                {"protocolVersion": _LEGACY_VERSIONS[0], "capabilities": {}, "clientInfo": _CLIENT_INFO},
                deadline,
            )
            result = self._complete(result, "initialize", modern=False)
            version = result.get("protocolVersion")
            if version not in _LEGACY_VERSIONS:
                raise RuntimeError(f"MCP server {self.name!r} returned an unsupported legacy version")
            self._set_server(version, result, result.get("serverInfo"), require_info=True)
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized"}, deadline)
        except Exception as error:
            self._note_failure(error, previous_stderr)
            raise

    def _spawn(self):
        env = os.environ.copy()
        env.update(self.config.get("env", {}))
        argv = [self.config["command"], *self.config.get("args", [])]
        try:
            if _WINDOWS:
                self.windows = _WindowsServer(self.name, argv, env)
                self.process = self.windows.process
                self.stderr = _StderrTail(self.process.stderr)
                return
            self.process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, bufsize=0,
                # A wrapper such as npx or sh has the real server as its child.
                process_group=0,
            )
        except OSError as error:
            raise RuntimeError(f"MCP server {self.name!r} could not start ({error.strerror})") from None
        self.stderr = _StderrTail(self.process.stderr)
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)

    def _select_modern(self, supported):
        if not isinstance(supported, list) or not supported or not all(
            isinstance(version, str) and version for version in supported
        ):
            raise RuntimeError(f"MCP server {self.name!r} returned malformed supported versions")
        for version in _MODERN_VERSIONS:
            if version in supported:
                return version
        raise RuntimeError(f"MCP server {self.name!r} supports no compatible modern version")

    def _use_modern(self, result):
        result = self._complete(result, "server/discover", modern=True)
        self._cache_hint(result, modern=True)
        version = self._select_modern(result.get("supportedVersions"))
        meta = result.get("_meta", {})
        self._set_server(
            version, result, meta.get(_META_PREFIX + "serverInfo"),
            require_info=_META_PREFIX + "serverInfo" in meta,
        )

    def _set_server(self, version, result, info, *, require_info):
        capabilities = result.get("capabilities")
        if not isinstance(capabilities, dict) or (
            "extensions" in capabilities and not isinstance(capabilities["extensions"], dict)
        ):
            raise RuntimeError(f"MCP server {self.name!r} returned invalid capabilities")
        if require_info and (
            not isinstance(info, dict)
            or not all(isinstance(info.get(key), str) and info[key] for key in ("name", "version"))
        ):
            raise RuntimeError(f"MCP server {self.name!r} returned invalid server information")
        if "instructions" in result and not isinstance(result["instructions"], str):
            raise RuntimeError(f"MCP server {self.name!r} returned invalid instructions")
        self.protocol = version
        self.server_capabilities = capabilities

    def _complete(self, result, method, *, modern):
        if not isinstance(result, dict) or ("_meta" in result and not isinstance(result["_meta"], dict)):
            raise RuntimeError(f"MCP server {self.name!r} returned an invalid {method} result")
        kind = result.get("resultType", None if modern else "complete")
        if kind == "input_required":
            raise RuntimeError(f"MCP server {self.name!r} requires additional input for {method}")
        if kind != "complete":
            raise RuntimeError(f"MCP server {self.name!r} did not return a complete {method} result")
        return result

    def _cache_hint(self, result, *, modern):
        ttl = result.get("ttlMs", None if modern else 0)
        scope = result.get("cacheScope", None if modern else "private")
        if type(ttl) is not int or scope not in ("public", "private"):
            raise RuntimeError(f"MCP server {self.name!r} returned invalid cache hints")
        return time.monotonic_ns() + max(ttl, 0) * 1_000_000, scope

    def _write(self, message, deadline):
        data = _encode(message) + b"\n"
        if len(data) > _MAX_MESSAGE:
            raise RuntimeError("MCP request exceeds size limit")
        if _WINDOWS:
            self.windows.send(data, deadline - time.monotonic())
            return
        fd = self.process.stdin.fileno()
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                raise TimeoutError(f"MCP server {self.name!r} timed out writing")
            try:
                written = os.write(fd, view)
            except BlockingIOError:
                continue
            if not written:
                raise RuntimeError(f"MCP server {self.name!r} closed stdin")
            view = view[written:]

    def _receive(self, seconds):
        """The next bytes, none at the end, or None after the limit."""
        if _WINDOWS:
            return self.windows.receive(seconds)
        fd = self.process.stdout.fileno()
        end = time.monotonic() + seconds
        while select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
            with suppress(BlockingIOError):
                return os.read(fd, 65536)
        return None

    def _read(self, deadline, *, wait=True):
        while True:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                raw = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                try:
                    value = json.loads(raw)
                except (ValueError, UnicodeError) as exc:
                    if raw.lstrip().startswith(b"{"):
                        raise RuntimeError(f"invalid MCP message from {self.name!r}") from exc
                    # Many servers print a banner or a log line here, which
                    # belongs on stderr but does no harm.
                    self.stray = (self.stray + raw + b"\n")[-_STRAY_LIMIT:]
                    self.stray_lines += 1
                    if self.stray_lines > _STRAY_LINES:
                        raise RuntimeError(f"MCP server {self.name!r} prints text instead of messages") from None
                    continue
                if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
                    raise RuntimeError(f"invalid MCP message from {self.name!r}")
                self.stray_lines = 0
                return value
            if len(self.buffer) >= _MAX_MESSAGE:
                raise RuntimeError("MCP response exceeds size limit")
            chunk = self._receive(max(0, deadline - time.monotonic()) if wait else 0)
            if chunk is None:
                if wait:
                    raise TimeoutError(f"MCP server {self.name!r} timed out reading")
                return None
            if not chunk:
                raise RuntimeError(f"MCP server {self.name!r} closed stdout")
            self.buffer.extend(chunk)

    def _notice(self, message, deadline):
        if self._route_stream(message):
            return True
        method = message.get("method")
        if not isinstance(method, str):
            return False
        if "id" in message:
            if self.protocol in _MODERN_VERSIONS:
                raise RuntimeError(f"modern MCP server {self.name!r} sent a client request")
            response = {"jsonrpc": "2.0", "id": message["id"]}
            if method == "ping":
                response["result"] = {}
            else:
                response["error"] = {"code": -32601, "message": "Client method not supported"}
            self._write(response, deadline)
        elif method == "notifications/tools/list_changed":
            self.catalogue = None
            self.catalogue_revision += 1
        return True

    def _route_stream(self, message):
        method = message.get("method")
        if "id" not in message and isinstance(method, str) and method.startswith(_STREAM_NOTICE):
            params = message.get("params")
            meta = params.get("_meta") if isinstance(params, dict) else None
            identifier = meta.get(_SUBSCRIPTION_ID) if isinstance(meta, dict) else None
            stream = self.streams.get(identifier) if type(identifier) is int else None
            if stream is not None:
                stream.append(method[len(_STREAM_NOTICE):], params)
            return True
        identifier = message.get("id")
        if "method" in message or type(identifier) is not int:
            return False
        if identifier in self.closed_streams:
            return True
        stream = self.streams.get(identifier)
        if stream is None:
            return False
        if "error" in message:
            stream.append("terminated", {"error": message["error"]})
        else:
            stream.append("closed", message.get("result"))
        return True

    def _request(self, method, params, deadline):
        self.next_id += 1
        request_id = self.next_id
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}, deadline)
        # An interrupted cell must not block the server for a long limit.
        patience = time.monotonic() + _TIMEOUT
        while True:
            now = time.monotonic()
            if now >= deadline or (now >= patience and self.abandoned.is_set()):
                raise _Unanswered(f"MCP server {self.name!r} timed out reading")
            try:
                message = self._read(min(deadline, max(patience, now + 1)))
            except TimeoutError:
                continue
            if self._notice(message, deadline):
                continue
            reply_id = message.get("id")
            has_error = "error" in message
            if (type(reply_id) is not int or reply_id != request_id) and not (has_error and reply_id is None):
                raise RuntimeError(f"unexpected MCP response id from {self.name!r}")
            if has_error:
                error = message["error"]
                if (
                    not isinstance(error, dict)
                    or type(error.get("code")) is not int
                    or not isinstance(error.get("message"), str)
                    or "result" in message
                ):
                    raise RuntimeError(f"invalid MCP error from {self.name!r}")
                raise _RemoteError(self.name, error)
            if "result" not in message:
                raise RuntimeError(f"MCP server {self.name!r} returned no result")
            return message["result"]

    def _operation(self, method, params, deadline, extension=None):
        modern = self.protocol in _MODERN_VERSIONS
        if modern:
            params = _modern_params(params, self.protocol, extension)
        try:
            result = self._request(method, params, deadline)
        except _RemoteError as error:
            if error.code in (-32601, -32602):
                self.catalogue = None
            raise
        except _Unanswered as error:
            # The server may still be at work and keeps its state. Its late
            # reply is recognized by the request ID and skipped.
            self.closed_streams.append(self.next_id)
            cancel = {"requestId": self.next_id, "reason": "Time limit reached"}
            if modern:
                cancel = _modern_params(cancel, self.protocol, extension)
            with suppress(Exception):
                self._stream_write({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": cancel},
                                   time.monotonic() + 1)
                error.add_note("The server was asked to cancel and keeps running. Allow more time with "
                               "mcp.timeout(seconds), or start it anew with mcp.refresh().")
            raise
        except Exception as error:
            # A malformed or partly written stream cannot safely be reused.
            self._note_failure(error)
            raise
        if extension == _TASKS and method == "tools/call" and isinstance(result, dict):
            if result.get("resultType") == "task":
                if "_meta" in result and not isinstance(result["_meta"], dict):
                    raise RuntimeError("Invalid MCP task metadata")
                return _task_state(result, detailed=False)
        return self._complete(result, method, modern=modern)

    def _ready(self, deadline, extension, cancelled, identity=None):
        if cancelled.is_set():
            return False
        if self.retired.is_set():
            raise RuntimeError("MCP configuration changed before request dispatch")
        if identity is not None and (self.identity != identity or _exited(identity[0])):
            raise RuntimeError("MCP helper identity changed before request dispatch")
        self._start(deadline)
        if cancelled.is_set():
            return False
        if self.retired.is_set():
            raise RuntimeError("MCP configuration changed before request dispatch")
        if identity is not None and self.identity != identity:
            raise RuntimeError("MCP helper identity changed before request dispatch")
        if extension is not None and (
            self.protocol not in _MODERN_VERSIONS
            or not isinstance(self.server_capabilities.get("extensions", {}).get(extension), dict)
        ):
            raise RuntimeError(f"MCP server {self.name!r} does not support {extension}")
        return True

    def _dispatch(self, method, params, extension, identity, cancelled):
        self.abandoned = cancelled
        deadline = self._deadline()
        if not self._ready(deadline, extension, cancelled, identity):
            return
        if (
            self.name == "mairc" and method == "tools/call" and params["name"] == "irc_name"
            and (params["arguments"].get("name") is not None or "rooms" in params["arguments"])
        ):
            self.identity_revision += 1
        result = self._operation(method, params, deadline, extension)
        if method == "tools/call" and result.get("resultType") != "task":
            _tool_result(result)
        return result, self.identity

    def _open_stream(self, stream, params, identity, cancelled):
        deadline = self._deadline()
        if not self._ready(deadline, _EVENTS, cancelled, identity):
            return
        if len(self.streams) >= 8:
            raise RuntimeError("MCP server already has eight event streams")
        self.next_id += 1
        stream.id = self.next_id
        self.streams[stream.id] = stream
        self._stream_write({
            "jsonrpc": "2.0", "id": stream.id, "method": "events/stream",
            "params": _modern_params(params, self.protocol, _EVENTS),
        }, deadline)

    def _stream_write(self, message, deadline):
        try:
            self._write(message, deadline)
        except Exception as error:
            self._note_failure(error)
            raise

    def _stream_frames(self, stream, cancelled):
        if cancelled.is_set():
            return
        if self.streams.get(stream.id) is not stream:
            raise RuntimeError("MCP event stream lost its connection")
        deadline = time.monotonic() + _TIMEOUT
        try:
            for _ in range(2 * _EVENT_BATCH):
                if len(stream.frames) >= _EVENT_BATCH or stream.overflow:
                    break
                message = self._read(deadline, wait=False)
                if message is None:
                    break
                if not self._notice(message, deadline):
                    raise RuntimeError(f"unexpected MCP response from {self.name!r}")
                if cancelled.is_set():
                    return
        except (OSError, ValueError, RuntimeError) as error:
            self._note_failure(error)
            raise
        if stream.overflow:
            raise RuntimeError("MCP event stream queue overflowed. Resume from its last cursor.")
        return stream.drain()

    def _close_stream(self, stream):
        if self.streams.get(stream.id) is not stream:
            return
        self.streams.pop(stream.id)
        self.closed_streams.append(stream.id)
        self._stream_write({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": _modern_params({"requestId": stream.id}, self.protocol, _EVENTS),
        }, time.monotonic() + _TIMEOUT)

    def _wait(self, operation, *args, cancelled=None):
        future = None
        try:
            future = self.executor.submit(copy_context().run, operation, *args)
            # An interrupt cannot end a wait on Windows, only follow it.
            while _WINDOWS and not future.done():
                wait_for([future], 0.1)
            return future.result()
        except KeyboardInterrupt:
            if cancelled is not None:
                cancelled.set()
            if future is not None:
                future.cancel()
            raise

    def metadata(self):
        return self._wait(self._metadata)

    def _metadata(self):
        self._start(self._deadline())
        return self.protocol, deepcopy(self.server_capabilities)

    def tools(self):
        cancelled = threading.Event()
        return self._wait(self._discover, cancelled, cancelled=cancelled)

    def _drain_notices(self, deadline):
        try:
            for _ in range(64):
                message = self._read(deadline, wait=False)
                if message is None:
                    if self.buffer:
                        self.catalogue = None
                    return
                if not self._notice(message, deadline):
                    raise RuntimeError(f"unexpected idle MCP response from {self.name!r}")
            self.catalogue = None
        except Exception as error:
            self._note_failure(error)
            raise

    def _discover(self, cancelled):
        self.abandoned = cancelled
        deadline = self._deadline()
        self._start(deadline)
        if self.retired.is_set():
            raise RuntimeError("MCP configuration changed before tool discovery")
        if self.catalogue is not None:
            self._drain_notices(deadline)
            if self.catalogue is not None:
                tools, expiry = self.catalogue
                if time.monotonic_ns() < expiry:
                    return deepcopy(tools)
        modern = self.protocol in _MODERN_VERSIONS
        extensions = self.server_capabilities.get("extensions", {})
        extension = _TASKS if modern and isinstance(extensions.get(_TASKS), dict) else None
        revision = self.catalogue_revision
        expiry = None
        scope = None
        tools = []
        cursor = None
        seen = set()
        for _ in range(32):
            if cancelled.is_set():
                return
            if self.retired.is_set():
                raise RuntimeError("MCP configuration changed during tool discovery")
            params = {"cursor": cursor} if cursor is not None else {}
            page = self._operation("tools/list", params, self._deadline(), extension)
            if cancelled.is_set():
                return
            page_expiry, page_scope = self._cache_hint(page, modern=modern)
            expiry = page_expiry if expiry is None else min(expiry, page_expiry)
            if scope is not None and scope != page_scope:
                raise RuntimeError(f"MCP server {self.name!r} changed cache scope between pages")
            scope = page_scope
            if not isinstance(page.get("tools"), list):
                raise RuntimeError(f"invalid tools/list from {self.name!r}")
            for tool in page["tools"]:
                if (
                    not isinstance(tool, dict)
                    or not isinstance(tool.get("name"), str)
                    or not tool["name"]
                    or (modern and not isinstance(tool.get("inputSchema"), dict))
                ):
                    raise RuntimeError(f"invalid tool from {self.name!r}")
                tools.append({"name": f"{self.name}.{tool['name']}",
                              "description": tool.get("description", ""),
                              "inputSchema": tool.get("inputSchema", {})})
                if len(tools) > 256:
                    raise RuntimeError(f"too many tools from {self.name!r}")
            cursor = page.get("nextCursor")
            if cursor is None:
                tools.sort(key=lambda tool: tool["name"])
                if revision == self.catalogue_revision and time.monotonic_ns() < expiry:
                    # Both public and private entries stay inside this connection.
                    self.catalogue = (deepcopy(tools), expiry)
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                raise RuntimeError(f"invalid tools/list cursor from {self.name!r}")
            seen.add(cursor)
        raise RuntimeError(f"too many tools/list pages from {self.name!r}")

    def _note_failure(self, error, previous=""):
        stray = self.stray.decode("utf-8", errors="replace").strip()
        stderr = self._stop() or previous
        if stderr:
            error.add_note(f"MCP helper stderr\n{stderr}")
        if stray:
            error.add_note(f"Text among the MCP messages on the helper's stdout\n{stray}")

    def _stop(self):
        process, self.process = self.process, None
        stderr, self.stderr = self.stderr, None
        self.buffer.clear()
        self.protocol = None
        self.server_capabilities = {}
        self.catalogue = None
        self.streams.clear()
        self.closed_streams.clear()
        self.stray = b""
        self.stray_lines = 0
        if process is None:
            return ""
        if _WINDOWS:
            self.windows.end()
            return stderr.finish()
        # The group ID stays taken until wait() below reaps its leader.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        # A hangup means that no process of the server has stdout open.
        end = time.monotonic() + 0.5
        _wait_for_hangup(process.stdout, 0.5)
        while not _exited(process) and time.monotonic() < end:
            time.sleep(0.005)
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()
        if stderr is not None:
            return stderr.finish()
        process.stderr.close()
        return ""

    def close(self):
        self.retired.set()
        self.executor.shutdown(cancel_futures=True)
        self._stop()


class _ServerProxy:
    def __init__(self, client, server):
        self._client, self._server = client, server

    def __getattr__(self, tool):
        if tool.startswith("_"):
            raise AttributeError(tool)
        async def invoke(**kwargs):
            return await self._client.call(f"{self._server}.{tool}", **kwargs)
        return invoke


class _MCP:
    def __init__(self):
        self._connections = None
        self._config = None
        self._lock = threading.Lock()
        self._closed = False

    def _invalidate(self):
        previous, self._connections = self._connections, None
        self._config = None
        connections = tuple((previous or {}).values())
        for server in connections:
            server.retired.set()
        for server in connections:
            server.close()

    def _servers(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("MCP client is closed")
            path = os.environ.get("IRIPPYBOX_MCP_CONFIG")
            path = os.path.abspath(path) if path else None
            try:
                data = None
                if path is not None:
                    with open(path, "rb") as file:
                        data = file.read(_MAX_CONFIG + 1)
            except OSError:
                self._invalidate()
                raise
            snapshot = (path, data)
            if self._connections is not None and snapshot == self._config:
                return self._connections
            self._invalidate()
            if data is None:
                self._connections = {}
                self._config = snapshot
                return self._connections
            if len(data) > _MAX_CONFIG:
                raise ValueError("MCP config exceeds size limit")
            config = json.loads(data)
            servers = config.get("mcpServers") if isinstance(config, dict) else None
            if not isinstance(servers, dict) or len(servers) > 16:
                raise ValueError("mcpServers must be an object with at most 16 servers")
            connections = {}
            for name, entry in sorted(servers.items()):
                if (not isinstance(name, str) or not name or "." in name or
                    not isinstance(entry, dict) or not isinstance(entry.get("command"), str) or
                    not entry["command"] or not isinstance(entry.get("args", []), list) or
                    not all(isinstance(x, str) for x in entry.get("args", [])) or
                    not isinstance(entry.get("env", {}), dict) or
                    not all(isinstance(k, str) and isinstance(v, str) for k, v in entry.get("env", {}).items())):
                    raise ValueError(f"invalid MCP server configuration: {name!r}")
                try:
                    _limit(entry.get("timeout_seconds", _TIMEOUT))
                except ValueError as error:
                    raise ValueError(f"invalid timeout_seconds for MCP server {name!r}: {error}") from None
                connections[name] = _Connection(name, entry)
            self._connections = connections
            self._config = snapshot
            return connections

    def servers(self):
        """List configured server names without starting any server."""
        return list(self._servers())

    def versions(self):
        """Negotiate and return the selected protocol version for each server."""
        return {name: server.metadata()[0] for name, server in self._servers().items()}

    def capabilities(self, name):
        """Return a snapshot of the named server's advertised capabilities."""
        return self._servers()[name].metadata()[1]

    def supports(self, name, feature):
        """Test for an advertised core capability or extension."""
        capabilities = self.capabilities(name)
        direct = capabilities.get(feature)
        if isinstance(direct, dict) or direct is True:
            return True
        extensions = capabilities.get("extensions", {})
        return any(isinstance(extensions.get(key), dict) for key in (feature, _META_PREFIX + feature))

    @contextmanager
    def timeout(self, seconds):
        """Give each call inside this with block its own time limit instead of 30 s."""
        token = _CALL_LIMIT.set(_limit(seconds))
        try:
            yield
        finally:
            _CALL_LIMIT.reset(token)

    def refresh(self):
        """Reload configuration and discard the previous connections and catalogues."""
        with self._lock:
            if self._closed:
                raise RuntimeError("MCP client is closed")
            self._invalidate()
        return self.servers()

    def search(self, query=""):
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        query = query.casefold()
        return sorted(
            (tool for server in self._servers().values() for tool in server.tools()
             if query in (tool["name"] + " " + str(tool["description"])).casefold()),
            key=lambda tool: tool["name"],
        )

    def help(self, name):
        server, _ = self._split(name)
        for item in server.tools():
            if item["name"] == name:
                return item
        raise KeyError(name)

    def _split(self, name):
        if not isinstance(name, str) or "." not in name:
            raise ValueError("tool name must be server.tool")
        server, tool = name.split(".", 1)
        if not tool:
            raise ValueError("tool name must be server.tool")
        servers = self._servers()
        if server not in servers:
            raise KeyError(server)
        return servers[server], tool

    async def call(self, name, /, **kwargs):
        server, tool = self._split(name)
        result, _ = await self._exchange(server, "tools/call", {"name": tool, "arguments": kwargs})
        return result

    async def _exchange(self, server, method, params, extension=None, *, identity=None):
        return await self._submit(server, server._dispatch, method, params, extension, identity)

    async def _submit(self, server, operation, *args):
        if self._servers().get(server.name) is not server:
            raise RuntimeError("MCP configuration changed. Open a new handle.")
        # Refuse bad arguments here, before they can disturb the connection.
        for argument in args:
            if isinstance(argument, dict) and len(_encode(argument)) > _MAX_MESSAGE - 4096:
                raise ValueError("MCP request exceeds size limit")
        cancelled = threading.Event()
        try:
            future = server.executor.submit(copy_context().run, operation, *args, cancelled)
            return await asyncio.wrap_future(future)
        except (asyncio.CancelledError, KeyboardInterrupt):
            cancelled.set()
            raise

    async def start_task(self, name, /, **kwargs):
        """Allow a modern server to defer this call, returning a handle or its immediate result."""
        server, tool = self._split(name)
        result, _ = await self._exchange(server, "tools/call", {"name": tool, "arguments": kwargs},
                                         _TASKS)
        if result.get("resultType") == "task":
            return _Task(self, server, result["taskId"], result)
        return result

    def task(self, server, task_id):
        """Attach a local handle to an existing server-owned task ID."""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("Task ID must be a nonempty string")
        return _Task(self, self._servers()[server], task_id)

    async def events(self, server):
        """List event types and their supported delivery modes."""
        connection = self._servers()[server]
        cursor = None
        cursors = set()
        events = {}
        for _ in range(32):
            params = {} if cursor is None else {"cursor": cursor}
            result, _ = await self._exchange(connection, "events/list", params, _EVENTS)
            batch = result.get("events")
            if not isinstance(batch, list):
                raise RuntimeError("MCP server returned an invalid event catalogue")
            for event in batch:
                if (
                    not isinstance(event, dict)
                    or not isinstance(event.get("name"), str) or not event["name"]
                    or event["name"] in events
                    or not isinstance(event.get("delivery"), list)
                    or not all(isinstance(mode, str) for mode in event["delivery"])
                    or not isinstance(event.get("inputSchema"), dict)
                    or not isinstance(event.get("payloadSchema"), dict)
                ):
                    raise RuntimeError("MCP server returned an invalid event type")
                events[event["name"]] = event
            if len(events) > 1000:
                raise RuntimeError("MCP event catalogue exceeds 1000 entries")
            cursor = result.get("nextCursor")
            if cursor is None:
                return [events[name] for name in sorted(events)]
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise RuntimeError("MCP server returned an invalid event catalogue cursor")
            cursors.add(cursor)
        raise RuntimeError("MCP event catalogue exceeds 32 pages")

    def subscribe(self, server, name, *, arguments=None, cursor=None, max_age_ms=None,
                  delivery="poll"):
        """Create a poll or push subscription. A null cursor starts at the latest event."""
        mode = {"poll": _Subscription, "push": _PushSubscription}.get(delivery)
        if mode is None:
            raise ValueError("MCP event delivery must be 'poll' or 'push'")
        return mode(self, self._servers()[server], name, arguments, cursor, max_age_ms)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._servers():
            raise AttributeError(name)
        return _ServerProxy(self, name)

    def close(self):
        with self._lock:
            self._closed = True
            self._invalidate()


class _Task:
    def __init__(self, client, server, task_id, initial=None):
        self._client = client
        self._server = server
        self.id = task_id
        self._latest = initial
        self._next_poll = self._schedule(initial)
        self._lock = asyncio.Lock()

    def __repr__(self):
        state = self._latest["status"] if self._latest else "unknown"
        return f"MCP task {self._server.name}:{self.id} ({state})"

    @staticmethod
    def _schedule(state):
        if state is None:
            return 0
        return time.monotonic() + max(0.1, state.get("pollIntervalMs", 1000) / 1000)

    async def _request(self, method, **params):
        result, _ = await self._client._exchange(self._server, "tasks/" + method,
                                                 {"taskId": self.id, **params}, _TASKS)
        return result

    async def status(self):
        """Retrieve the current task snapshot, including any progress or result."""
        async with self._lock:
            await asyncio.sleep(max(0, self._next_poll - time.monotonic()))
            state = _task_state(await self._request("get"), task_id=self.id, detailed=True)
            self._latest = state
            self._next_poll = self._schedule(state)
            return deepcopy(state)

    async def finished(self, *, timeout=None):
        """Wait for a terminal or input-required task snapshot."""
        async with asyncio.timeout(timeout):
            while True:
                state = await self.status()
                if state["status"] != "working":
                    return state

    async def wait(self, *, timeout=None):
        """Return a completed tool result, or raise on failure, cancel or required input."""
        state = await self.finished(timeout=timeout)
        if state["status"] == "completed":
            return _tool_result(state["result"])
        if state["status"] == "failed":
            raise _RemoteError(self._server.name, state["error"])
        raise RuntimeError(f"MCP task {self.id!r} has status {state['status']!r}")

    async def cancel(self):
        """Ask the server to cancel this task cooperatively."""
        return await self._request("cancel")

    async def update(self, input_responses):
        """Explicitly submit responses to input requested by this task."""
        if not isinstance(input_responses, dict):
            raise TypeError("MCP task input responses must be an object")
        return await self._request("update", inputResponses=input_responses)

    def __await__(self):
        return self.wait().__await__()


class _Subscription:
    def __init__(self, client, server, name, arguments, cursor, max_age_ms, *, identity=None):
        if not isinstance(name, str) or not name:
            raise ValueError("Event name must be a nonempty string")
        if arguments is not None and not isinstance(arguments, dict):
            raise TypeError("Event arguments must be an object")
        if cursor is not None and not isinstance(cursor, str):
            raise TypeError("Event cursor must be a string or None")
        if max_age_ms is not None and (type(max_age_ms) is not int or max_age_ms < 0):
            raise ValueError("Event replay age must be a nonnegative integer in milliseconds")
        self._client = client
        self._server = server
        self.name = name
        self._arguments = deepcopy(arguments or {})
        self._identity = identity
        self._max_age_ms = max_age_ms
        self._cursor = self._watermark = cursor
        self._next_poll = 0
        self._pending = deque()
        self._seen = OrderedDict()
        self._lock = asyncio.Lock()
        self._generation = 0
        self._waiters = 0

    @property
    def cursor(self):
        """Latest batch cursor whose events have all been delivered to the caller."""
        return self._cursor

    def _check_access(self):
        if self._client._servers().get(self._server.name) is not self._server:
            raise RuntimeError("MCP configuration changed. Open a new subscription.")
        if self._identity is not None and (
            self._server.identity != self._identity or _exited(self._identity[0])
        ):
            raise RuntimeError("MCP helper identity changed. Open a new subscription.")

    def _record(self, event):
        identifier = event["eventId"]
        if identifier not in self._seen:
            self._pending.append(event)
            self._seen[identifier] = None
            if len(self._seen) > 1024:
                self._seen.popitem(last=False)

    def _valid_event(self, event):
        return (
            isinstance(event, dict) and event.get("name") == self.name
            and all(isinstance(event.get(key), str) and event[key]
                    for key in ("eventId", "timestamp"))
            and "data" in event
        )

    async def _fetch(self):
        capacity = min(_EVENT_BATCH, _EVENT_QUEUE - len(self._pending) - 1)
        if capacity < 1:
            raise RuntimeError("Event queue is full. Read pending events before waiting for a filter.")
        await asyncio.sleep(max(0, self._next_poll - time.monotonic()))
        params = {"name": self.name, "arguments": self._arguments,
                  "cursor": self._watermark, "maxEvents": capacity}
        if self._max_age_ms is not None:
            params["maxAgeMs"] = self._max_age_ms
        result, _ = await self._client._exchange(self._server, "events/poll", params, _EVENTS,
                                                 identity=self._identity)
        self._check_access()
        events, cursor = result.get("events"), result.get("cursor")
        backoff = result.get("nextPollMs")
        if (
            not isinstance(events, list) or len(events) > capacity
            or (cursor is not None and not isinstance(cursor, str))
            or type(result.get("truncated")) is not bool or type(result.get("hasMore")) is not bool
            or type(backoff) is not int or backoff < 0
            or not all(self._valid_event(event) for event in events)
        ):
            raise RuntimeError("MCP server returned invalid event data")
        if result["truncated"] and cursor is not None:
            self._pending.append({"type": "gap", "name": self.name, "cursor": cursor})
        for event in events:
            self._record(event)
        more = result["hasMore"] and cursor != self._watermark
        self._next_poll = time.monotonic() + (0 if more else max(_POLL_FLOOR, backoff / 1000))
        self._watermark = cursor
        if not self._pending:
            self._cursor = cursor
        return {**result, "hasMore": more}

    async def poll(self):
        """Fetch one page and deliver its queued events, with gap and continuation fields."""
        async with self._lock:
            self._check_access()
            if self._pending:
                result = {"hasMore": False}
            else:
                result = await self._fetch()
                self._generation += 1
            events = [event for event in self._pending if event.get("type") != "gap"]
            truncated = any(event.get("type") == "gap" for event in self._pending)
            self._pending.clear()
            self._cursor = self._watermark
            return {**result, "events": events, "cursor": self.cursor, "truncated": truncated}

    async def next(self, predicate=None, *, timeout=None):
        """Wait for an event or gap, retaining unmatched events for later delivery."""
        async with asyncio.timeout(timeout):
            self._waiters += 1
            try:
                while True:
                    self._check_access()
                    # Scanning and claiming a match are synchronous. Keep only
                    # the network read exclusive, never the whole filtered wait.
                    staged = _WAIT_DELIVERY.get()
                    for event in self._pending:
                        if staged and any(selected is event for _, selected in staged):
                            continue
                        if event.get("type") == "gap" or predicate is None or predicate(deepcopy(event)):
                            if staged is None:
                                self._deliver(event)
                            else:
                                staged.append((self, event))
                            return deepcopy(event)
                    generation = self._generation
                    async with self._lock:
                        # If another waiter fetched a batch, inspect it before
                        # blocking on another poll or push frame.
                        if generation == self._generation:
                            await self._fetch()
                            self._generation += 1
            finally:
                self._waiters -= 1
                if not self._waiters:
                    self._finish_fetch()

    def _finish_fetch(self):
        pass

    def _deliver(self, event):
        for index, queued in enumerate(self._pending):
            if queued is event:
                del self._pending[index]
                break
        if not self._pending:
            self._cursor = self._watermark


class _PushSubscription(_Subscription):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._inbox = None
        self._heartbeat = None
        self._last_frame = None
        self._terminal = None

    async def poll(self):
        raise RuntimeError("Use next() with an MCP push subscription")

    async def _fetch(self):
        if self._terminal is not None:
            raise self._terminal
        server = self._server
        if self._inbox is None:
            self._inbox = _StreamInbox()
            self._heartbeat = None
            self._last_frame = time.monotonic()
            params = {"name": self.name, "arguments": self._arguments, "cursor": self._watermark}
            if self._max_age_ms is not None:
                params["maxAgeMs"] = self._max_age_ms
            await self._client._submit(server, server._open_stream, self._inbox, params, self._identity)
        while True:
            frames = await self._client._submit(server, server._stream_frames, self._inbox)
            self._check_access()
            if frames:
                for kind, params in frames:
                    self._receive(kind, params)
                    if self._terminal is not None:
                        break
                return
            deadline = _TIMEOUT if self._heartbeat is None else 3 * self._heartbeat
            if time.monotonic() - self._last_frame > deadline:
                raise TimeoutError("MCP event stream heartbeat timed out")
            await asyncio.sleep(0.05)

    def _receive(self, kind, params):
        self._last_frame = time.monotonic()
        if kind in ("terminated", "error"):
            error = params.get("error")
            if isinstance(error, dict) and type(error.get("code")) is int and isinstance(
                error.get("message"), str,
            ):
                exception = _RemoteError(self._server.name, error)
            else:
                exception = RuntimeError("MCP event stream reported an invalid error")
            if kind == "terminated":
                self._terminal = exception
            return
        if kind == "closed":
            self._terminal = RuntimeError("MCP event stream closed. Resume from its last cursor.")
            return
        if kind not in ("active", "heartbeat", "event"):
            return
        cursor = params.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise RuntimeError("MCP server returned an invalid event stream cursor")
        if kind == "active":
            heartbeat = params.get("heartbeatMs")
            if type(heartbeat) is not int or heartbeat <= 0 or type(params.get("truncated")) is not bool:
                raise RuntimeError("MCP server returned invalid event stream metadata")
            self._heartbeat = heartbeat / 1000
            if params["truncated"] and cursor is not None:
                self._append_gap(cursor)
            if cursor is not None and self._watermark is not None and not params["truncated"]:
                # An active frame can announce the head before replayed events arrive.
                return
        elif self._heartbeat is None:
            raise RuntimeError("MCP server sent a stream event before activation")
        if kind == "event":
            if not self._valid_event(params):
                raise RuntimeError("MCP server returned an invalid stream event")
            if len(self._pending) >= _EVENT_QUEUE:
                raise RuntimeError("MCP event queue is full. Read queued events before resuming.")
            self._record(params)
        self._watermark = cursor
        if not self._pending:
            self._cursor = cursor

    def _append_gap(self, cursor):
        if len(self._pending) >= _EVENT_QUEUE:
            raise RuntimeError("MCP event queue is full. Read queued events before resuming.")
        self._pending.append({"type": "gap", "name": self.name, "cursor": cursor})

    def _finish_fetch(self):
        stream, self._inbox = self._inbox, None
        if stream is not None and not self._server.retired.is_set():
            self._server.executor.submit(self._server._close_stream, stream)


async def wait_any(*awaitables, timeout=None):
    """Return the first completed wait and cancel the other local waits."""
    if not awaitables:
        raise ValueError("wait_any requires at least one awaitable")

    parent = _WAIT_DELIVERY.get()
    initial = tuple(parent or ())

    async def wait(awaitable):
        staged = list(initial)
        token = _WAIT_DELIVERY.set(staged)
        try:
            if asyncio.isfuture(awaitable):
                awaitable = asyncio.shield(awaitable)
            return await awaitable, staged[len(initial):]
        finally:
            _WAIT_DELIVERY.reset(token)

    tasks = []
    try:
        tasks = [asyncio.create_task(wait(awaitable)) for awaitable in awaitables]
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise TimeoutError("No wait completed before the deadline")
        result, staged = next(task for task in tasks if task in done).result()
        if parent is None:
            for subscription, event in staged:
                subscription._deliver(event)
        else:
            parent.extend(staged)
        return result
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class _Watch:
    @staticmethod
    def _state(path):
        try:
            stat = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def file(self, path):
        """Return a wait for a change in the path's file metadata."""
        path = os.path.abspath(os.fspath(path))
        initial = self._state(path)

        async def changed():
            while True:
                current = self._state(path)
                if current != initial:
                    change = "created" if initial is None else "deleted" if current is None else "modified"
                    return {"type": "file", "path": os.fsdecode(path), "change": change}
                await asyncio.sleep(0.2)

        return changed()


watch = _Watch()


mcp = _MCP()
atexit.register(mcp.close)


class _Chat:
    """Optional mairc stdio integration. Only explicit calls contact the server."""

    def __init__(self):
        self._subscriptions = {}
        self._identity = None
        self._lock = asyncio.Lock()

    async def _call(self, tool, **args):
        response = await mcp.call("mairc.irc_" + tool, **args)
        return self._text(response)

    @staticmethod
    def _text(response):
        text = "\n".join(item["text"] for item in response["content"]
                         if isinstance(item, dict) and item.get("type") == "text"
                         and isinstance(item.get("text"), str))
        if response.get("isError"):
            raise RuntimeError(text or "mairc request failed")
        return text

    async def name(self, **args):
        async with self._lock:
            server = mcp._servers().get("mairc")
            if server is None:
                raise RuntimeError("No downstream mairc configured. Check mcp.servers() or use the host's MAIRC tools.")
            response, identity = await mcp._exchange(
                server, "tools/call", {"name": "irc_name", "arguments": args},
            )
            text = self._text(response)
            match = re.match(r"you are ([A-Za-z][A-Za-z0-9_-]{1,23})(?=$|,| )", text)
            verified = (server, identity, match[1]) if match else None
            if self._identity != verified:
                self._subscriptions.clear()
            self._identity = verified
            return text

    async def who(self, **args):
        return await self._call("who", **args)

    async def read(self, **args):
        return await self._call("read", **args)

    async def send(self, text, *, to, **args):
        if not isinstance(to, str) or not str.strip(to.replace(",", "")):
            raise ValueError("Choose an explicit mairc recipient or room")
        return await self._call("send", text=text, to=to, **args)

    async def send_private(self, text, *, to):
        """Send a private update from the confirmed connection to exactly one peer."""
        if not isinstance(to, str) or not _CHAT_NAME.fullmatch(to) or str.lower(to) in (
            "room", "all", "system", "irc",
        ):
            raise ValueError("Choose one explicit private mairc recipient")
        async with self._lock:
            server, identity = self._confirmed()
            response, _ = await mcp._exchange(
                server, "tools/call", {"name": "irc_send", "arguments": {"text": text, "to": str.__str__(to)}},
                identity=identity,
            )
            return self._text(response)

    async def handoff(self, *, to, summary, ref, corr, message_id=None):
        """Send one typed handoff to a named recipient from the confirmed connection."""
        if not isinstance(summary, str) or not summary.strip() or not summary.isprintable():
            raise ValueError("Handoff summary must be one printable line")
        message_id = uuid4().hex if message_id is None else message_id
        for field, value in (("message_id", message_id), ("corr", corr), ("ref", ref)):
            if not isinstance(value, str) or not _HANDOFF_TOKEN.fullmatch(value):
                raise ValueError(f"Handoff {field} must be a short token")
        text = f"v=1 kind=handoff id={message_id} corr={corr} ref={ref} | {summary.strip()}"
        if len(text) > 512:
            raise ValueError("Handoff exceeds 512 characters")
        return await self.send_private(text, to=to)

    def reset_events(self):
        """Drop local event cursors, keeping the confirmed identity."""
        self._subscriptions.clear()

    def _confirmed(self):
        if self._identity is not None:
            server, identity, _ = self._identity
            if (mcp._servers().get("mairc") is server and server.identity == identity
                    and not _exited(identity[0])):
                return server, identity
        raise RuntimeError("Confirm your mairc identity on this connection with irc.name()")

    async def _subscription(self, event, delivery):
        async with self._lock:
            server, identity = self._confirmed()
            key = event, delivery
            if key not in self._subscriptions:
                mode = {"poll": _Subscription, "push": _PushSubscription}.get(delivery)
                if mode is None:
                    raise ValueError("MCP event delivery must be 'poll' or 'push'")
                self._subscriptions[key] = mode(mcp, server, event, None, None, None, identity=identity)
            return self._subscriptions[key]

    async def private_message(self, *, timeout=None, delivery="poll"):
        """Wait for a private message without changing mairc's unread delivery."""
        async with asyncio.timeout(timeout):
            subscription = await self._subscription("mairc.pm", delivery)
            return await subscription.next()

    async def room_message(self, *, timeout=None, delivery="poll"):
        """Wait for a room message without changing mairc's unread delivery."""
        async with asyncio.timeout(timeout):
            subscription = await self._subscription("mairc.room", delivery)
            return await subscription.next()

    async def wait_for(self, text, *, sender=None, room=None, timeout=None, delivery="poll"):
        """Wait for a literal text match, optionally restricted to a sender or room."""
        if not isinstance(text, str):
            raise TypeError("Chat search text must be a string")

        def match(event):
            data = event.get("data")
            return (
                isinstance(data, dict) and isinstance(data.get("text"), str)
                and text in data["text"]
                and (sender is None or data.get("from") == sender)
                and (room is None or data.get("room") == room)
            )

        async with asyncio.timeout(timeout):
            subscription = await self._subscription("mairc.pm" if room is None else "mairc.room", delivery)
            return await subscription.next(match)


irc = _Chat()
