"""Persistent CPython worker, embedded by the supervisor and run with -u -c."""

import __future__
import ast
import asyncio
import base64
import builtins
import codecs
from collections import deque
import inspect
import io
import itertools
import json
import linecache
import math
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
import time
import traceback
import types


# A cell reply keeps this many characters from the start and end of what it
# printed. A failure keeps both ends too, a displayed value only its start.
OUTPUT_HEAD, OUTPUT_TAIL = 16_000, 8_000
ERROR_HEAD, ERROR_TAIL = 5_000, 3_000
LATE_HEAD, LATE_TAIL = 4_000, 2_000
DETAIL_LIMIT = 8_000
FRAME_LIMIT = 8 * 1024 * 1024
SOURCE_LIMIT = 64_000
HISTORY_SOURCE_LIMIT = 8_192
# The supervisor sends this instead of SIGINT while os.system() waits, because
# Python ignores SIGINT then. Keep it equal to the numbers in src/process.
# Windows has no such signals. There a thread waits for interrupts.
WINDOWS = sys.platform == "win32"
DEFERRED_INTERRUPT = signal.SIGINFO if sys.platform == "darwin" else 42
LAST_VALUE = "@irippybox:last-value"
FUTURE_FLAGS = 0
for feature in __future__.all_feature_names:
    FUTURE_FLAGS |= getattr(__future__, feature).compiler_flag


class Channel:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.forked = False

    def read(self):
        frame = self.reader.readline()
        if not frame:
            raise EOFError
        value = json.loads(frame)
        if not isinstance(value, dict):
            raise ValueError("Protocol frames must be JSON objects")
        return value

    def send(self, value):
        frame = json.dumps(value, ensure_ascii=False).encode("utf-8")
        if len(frame) >= FRAME_LIMIT:
            raise ValueError("Worker protocol message exceeded 8 MiB")
        self.writer.write(frame + b"\n")
        self.writer.flush()

    def leave(self):
        """Cut off a forked child, so that only the session's own process can
        use the connection. The shared descriptor number stays taken."""
        self.forked = True
        null = os.open(os.devnull, os.O_RDWR)
        os.dup2(null, self.writer.fileno(), inheritable=False)
        os.close(null)

    def rpc(self, op, **arguments):
        if self.forked:
            raise RuntimeError("Shell job helpers work only in the session's own process, not in a forked child")
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Shell job helpers must run on the Python cell thread")

        # A complete nested exchange must precede the next cell reply, even
        # when SIGINT arrives while the supervisor is handling the request.
        interrupted = False

        def defer_interrupt(_signum, _frame):
            nonlocal interrupted
            interrupted = True

        handler = signal.signal(signal.SIGINT, defer_interrupt)
        try:
            self.send({"rpc": {"op": op, **arguments}})
            response = self.read()
        finally:
            signal.signal(signal.SIGINT, handler)
        if interrupted:
            if callable(handler):
                handler(signal.SIGINT, None)
            elif handler != signal.SIG_IGN:
                raise KeyboardInterrupt
        if not response.get("ok"):
            raise RuntimeError(response.get("text", "Shell job operation failed"))
        return response


class Capture:
    """Collect the first and the last text written by a cell, within limits."""

    def __init__(self, limit, tail=0):
        self.limit = limit
        self.tail_limit = tail
        self.head = io.StringIO()
        self.tail = ""
        self.characters = 0
        self.newlines = 0
        self.truncated = False
        # A signal handler may print while the same thread is printing.
        self.lock = threading.RLock()

    def write(self, chunk):
        with self.lock:
            retained = self.limit - self.head.tell()
            if retained:
                self.head.write(chunk[:retained])
            if self.tail_limit and len(chunk) > retained:
                self.tail += chunk[max(retained, len(chunk) - self.tail_limit):]
                # Trim only now and then, so many short writes stay cheap.
                if len(self.tail) > 2 * self.tail_limit:
                    self.tail = self.tail[-self.tail_limit:]
            self.characters += len(chunk)
            self.newlines += chunk.count("\n")
            self.truncated |= self.characters > self.limit + self.tail_limit
        return len(chunk)

    def getvalue(self):
        with self.lock:
            head = self.head.getvalue()
            if not self.truncated:
                return head + self.tail
            if not self.tail_limit:
                return f"{head}\n[Python output truncated: this value is longer than the part shown]"
            tail = self.tail[-self.tail_limit:]
            # Prefer whole lines on both sides of the gap.
            if (end := head.rfind("\n") + 1) > self.limit // 2:
                head = head[:end]
            if 0 < (start := tail.find("\n") + 1) < self.tail_limit // 2:
                tail = tail[start:]
            omitted = self.characters - len(head) - len(tail)
            lines = self.newlines - head.count("\n") - tail.count("\n")
            lines = f" ({lines:,} line{'' if lines == 1 else 's'})" if lines else ""
            gap = "" if head.endswith("\n") else "\n"
            return (f"{head}{gap}[Python output truncated: {omitted:,} of {self.characters:,} characters{lines} "
                    "left out here. Keep long output in a variable or a bg() job and print the part you need.]\n"
                    f"{tail}")


class OutputRouter:
    """Send what Python prints to the running cell.

    Between cells it is kept for the next reply, since background threads can
    print at any time. The streams below stay the same for the whole session,
    because logging handlers and libraries keep the one they first saw.
    """

    def __init__(self):
        self.forked = False
        self._reset()

    def _reset(self):
        self.lock = threading.RLock()
        self.decoders = {descriptor: codecs.getincrementaldecoder("utf-8")("replace") for descriptor in (1, 2)}
        self.late = self.capture = Capture(LATE_HEAD, LATE_TAIL)

    def leave(self):
        """In a forked child, write to the real descriptors instead."""
        self.forked = True
        # Another thread of the parent may have held these locks.
        self._reset()

    def _end_bytes(self, descriptor):
        if rest := self.decoders[descriptor].decode(b"", final=True):
            self.capture.write(rest)

    def begin(self, capture):
        """Collect in this capture and return what was printed since end()."""
        with self.lock:
            late = self.late
            for descriptor in self.decoders:
                self._end_bytes(descriptor)
            self.capture = capture
            self.late = Capture(LATE_HEAD, LATE_TAIL)
        return late

    def end(self):
        with self.lock:
            for descriptor in self.decoders:
                self._end_bytes(descriptor)
            self.capture = self.late

    @staticmethod
    def _write_through(descriptor, data):
        while data:
            data = data[os.write(descriptor, data):]

    def write(self, descriptor, text):
        if self.forked:
            self._write_through(descriptor, text.encode("utf-8", errors="replace"))
        else:
            with self.lock:
                self._end_bytes(descriptor)
                self.capture.write(text)
        return len(text)

    def write_bytes(self, descriptor, chunk):
        data = memoryview(chunk).cast("B")
        if self.forked:
            self._write_through(descriptor, data)
        else:
            # Decode in blocks, so a large buffer does not need a second large
            # one. A character may be split between two calls.
            with self.lock:
                for start in range(0, len(data), 1 << 16):
                    self.capture.write(self.decoders[descriptor].decode(data[start:start + (1 << 16)]))
        return len(data)


class BinaryOutput(io.BufferedIOBase):
    mode = "wb"

    def __init__(self, router, descriptor):
        self._router = router
        self._descriptor = descriptor

    def writable(self):
        return True

    def fileno(self):
        return self._descriptor

    def write(self, chunk):
        return self._router.write_bytes(self._descriptor, chunk)

    def close(self):
        """Do nothing. Later cells still need the stream."""


class TextOutput(io.TextIOBase):
    encoding = "utf-8"
    errors = "replace"
    mode = "w"

    def __init__(self, router, descriptor):
        self._router = router
        self._descriptor = descriptor
        self.name = {1: "<stdout>", 2: "<stderr>"}[descriptor]
        self.buffer = BinaryOutput(router, descriptor)

    def writable(self):
        return True

    def fileno(self):
        # What programs write here reaches the reply too, after Python's text.
        return self._descriptor

    def reconfigure(self, *, encoding=None, errors=None, newline=None, line_buffering=None, write_through=None):
        """Accept the options of a console stream. Cell output stays UTF-8."""

    def close(self):
        """Do nothing. Later cells still need the stream."""

    def write(self, chunk):
        if not isinstance(chunk, str):
            raise TypeError("write() requires a string")
        return self._router.write(self._descriptor, chunk)


class OutputText(str):
    """A command output selection with its original line numbers and limits."""

    def __new__(cls, response, stream):
        value = super().__new__(cls, response["text"])
        value.entries = response.get("lines", [])
        value.selection_truncated = response.get("selection_truncated", False)
        value.capture_truncated = response.get(f"{stream}_truncated", False)
        value.note = response.get("note")
        return value

    def __repr__(self):
        # The text stays empty for a search without a hit, so that a condition
        # on it works. Only its display explains what was searched.
        return f"<{self.note}>" if self.note and not self else super().__repr__()

    def tail(self, n=20):
        if n < 0:
            raise ValueError("n must be nonnegative")
        return "\n".join(self.splitlines()[-n:]) if n else ""


_DIAGNOSTIC_PATH = re.compile(
    r"^(?P<path>.+?):(?P<line>\d{1,9})(?::(?P<column>\d{1,9}))?:\s*(?P<body>.+)$"
)
_DIAGNOSTIC_PARENS = re.compile(
    r"^(?P<path>.+?)\((?P<line>\d{1,9})(?:,\s*(?P<column>\d{1,9}))?\):\s*(?P<body>.+)$"
)
_DIAGNOSTIC_HEADER = re.compile(
    r"^(?P<severity>fatal error|error|warning|note|help)"
    r"(?:\[(?P<rust>[A-Za-z0-9_-]+)\]|\s+(?P<code>[A-Za-z]+\d+))?:\s*(?P<message>.*)$"
)
_DIAGNOSTIC_ARROW = re.compile(r"^\s*-->\s+(?P<path>.+?):(?P<line>\d{1,9}):(?P<column>\d{1,9})$")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _json_constant(_):
    raise ValueError("Nonstandard JSON number")


def _json_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("JSON number exceeds the finite float range")
    return value


def _diagnostic_location(match):
    return {"path": match["path"], "line": int(match["line"]),
            "column": int(match["column"]) if match["column"] else None}


def _parse_diagnostics(lines):
    entries = []
    pending = None
    for row in lines:
        text = _ANSI.sub("", row["text"]).strip()
        if pending is not None and (arrow := _DIAGNOSTIC_ARROW.fullmatch(text)):
            pending["location"] = _diagnostic_location(arrow)
            pending["location_output_line"] = row["line"]
            pending = None
            continue
        located = _DIAGNOSTIC_PATH.fullmatch(text) or _DIAGNOSTIC_PARENS.fullmatch(text)
        header = _DIAGNOSTIC_HEADER.fullmatch(located["body"] if located else text)
        if header is not None:
            entry = {"output_line": row["line"], "severity": header["severity"],
                     "code": header["rust"] or header["code"], "message": header["message"],
                     "location": _diagnostic_location(located) if located else None}
            entries.append(entry)
            pending = entry if located is None else None
    return entries


def parse_job_lines(job, stream, limit, parser):
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Parse limit must be between 1 and 1000 lines")
    page = job.read(stream=stream)
    snapshot = job._snapshot
    data = base64.b64decode(page["data_base64"])
    lines = data.split(b"\n")
    if lines[-1] == b"" or not page["eof"]:
        lines.pop()
    running = snapshot["status"] == "running"
    truncated = page["gap"] or page["total_bytes"] > page["next_offset"] or len(lines) > limit
    truncated = truncated or (not running and not page["eof"])
    rows = []
    errors = []
    for index, line in enumerate(lines[:limit], 1):
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            errors.append({"output_line": index, "message": "Invalid UTF-8"})
        else:
            rows.append({"line": index, "text": text})
    if parser == "jsonl":
        entries = []
        for row in rows:
            if not row["text"].strip():
                continue
            try:
                value = json.loads(row["text"], object_pairs_hook=_json_pairs,
                                   parse_constant=_json_constant, parse_float=_json_float)
            except (ValueError, RecursionError) as error:
                errors.append({"output_line": row["line"], "message": str(error)[:200]})
            else:
                entries.append({"output_line": row["line"], "value": value})
    else:
        entries = _parse_diagnostics(rows)
    if truncated or running or (entries and errors):
        status = "partial"
    elif errors:
        status = "invalid"
    elif entries:
        status = "parsed"
    elif any(row["text"].strip() for row in rows):
        status = "unrecognized"
    else:
        status = "empty"
    return {"job": job.id, "job_status": snapshot["status"], "returncode": snapshot["returncode"],
            "stream": stream, "status": status, "truncated": truncated, "lines_scanned": min(limit, len(lines)),
            "entries": entries, "errors": errors}



class Job:
    """A live reference to a shell job managed outside the interpreter."""

    def __init__(self, channel, snapshot):
        self._channel = channel
        self._snapshot = snapshot
        self.id = snapshot["id"]
        self.reused = snapshot.get("reused", False)
        self.joined = snapshot.get("joined", False)

    def __repr__(self):
        return f"<Job {self.id}: {self._snapshot['status']}>"

    def _query(self, action="summary", **arguments):
        self._snapshot = self._channel.rpc("result", id=self.id, action=action, **arguments)
        return self._snapshot

    def result(self):
        """Refresh the handle and return immediately, including while running."""
        self._query()
        return self

    def summary(self):
        return self._query()["text"]

    @property
    def run_id(self):
        """A stable identifier to save with the job number before reconnecting."""
        return self._snapshot["run_id"]

    def cancel(self):
        if self.joined:
            raise RuntimeError("Cancel the local wait or ask the original job owner to cancel")
        return self._channel.rpc("cancel", id=self.id)["text"]

    def receipt(self):
        """Return evidence from the supervisor without evaluating job output."""
        return self._query("receipt")["receipt"]

    def read(self, offset=0, *, stream="stdout", limit=65536):
        """Read bytes since offset. Use data_base64 for exact binary boundaries."""
        return self._query("read", offset=offset, stream=stream, limit=limit)

    def json_lines(self, *, stream="stdout", limit=100):
        """Parse bounded JSON Lines and keep the original output line numbers."""
        return parse_job_lines(self, stream, limit, "jsonl")

    def diagnostics(self, *, stream="stderr", limit=200):
        """Parse bounded compiler diagnostics with references into job output."""
        return parse_job_lines(self, stream, limit, "diagnostics")

    async def finished(self, *, timeout=None):
        """Stop waiting on timeout without cancelling the job."""
        async with asyncio.timeout(timeout):
            while self.status == "running":
                await asyncio.sleep(0.1)
        return self

    def share(self, to, *, ttl=600):
        return self._channel.rpc("share", id=self.id, to=to, ttl=ttl)["reference"]

    def bundle(self):
        """Inspect a failure locally. Review excerpts before sharing them."""
        return failure_bundle(self)

    @property
    def status(self):
        return self._query()["status"]

    @property
    def returncode(self):
        return self._query()["returncode"]

    @property
    def duration_ms(self):
        return self._query()["duration_ms"]

    @property
    def stdout_lines(self):
        """Total observed stdout lines, including lines omitted from the preview."""
        return self._query()["stdout_lines"]

    @property
    def stderr_lines(self):
        """Total observed stderr lines, including lines omitted from the preview."""
        return self._query()["stderr_lines"]

    def _selection(self, action, stream, **arguments):
        return OutputText(self._query(action, stream=stream, **arguments), stream)

    def lines(self, start=1, end=None, *, stream="stdout"):
        """Select one-based line numbers, with both endpoints included."""
        arguments = {"start": start}
        if end is not None:
            arguments["end"] = end
        return self._selection("lines", stream, **arguments)

    def tail(self, n=20, *, stream="stdout"):
        return self._selection("tail", stream, n=n)

    def grep(self, pattern, *, limit=100, stream="stdout"):
        """Select lines containing this plain text, which is not a regular expression."""
        return self._selection("grep", stream, pattern=pattern, limit=limit)

    @property
    def stdout(self):
        return self.lines()

    @property
    def stderr(self):
        return self.lines(stream="stderr")

    def _diagnostics(self, action):
        stdout = self._selection(action, "stdout")
        stderr = self._selection(action, "stderr")
        return "\n".join(filter(None, (stdout, stderr)))

    @property
    def failures(self):
        return self._diagnostics("failures")

    @property
    def errors(self):
        return self._diagnostics("errors")


class JobList(list):
    def __init__(self, response):
        super().__init__(response["jobs"])
        self.text = response["text"]

    def __repr__(self):
        return self.text


class Jobs:
    def __init__(self, channel):
        self._channel = channel

    def __call__(self):
        return JobList(self._channel.rpc("jobs"))

    def __getitem__(self, job_id):
        return Job(self._channel, self._channel.rpc("result", id=job_id, action="summary"))

    def for_run(self, job_id, run_id):
        """Recover a handle only if the saved number still names this exact run."""
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a nonempty string")
        return self[{"job": job_id, "run_id": run_id}]


def type_name(value):
    # The built-in descriptor bypasses a user-defined metaclass.
    return type.__dict__["__name__"].__get__(type(value))


def sized_type(value):
    cls = type(value)
    return any(cls is kind for kind in (str, bytes, bytearray, list, tuple, dict, set, frozenset))


def preview(value, limit=5, depth=2):
    """Display an excerpt of built-in values without invoking user hooks."""
    cls = type(value)
    if cls is str or cls is bytes:
        return repr(value[:120]) + ("…" if len(value) > 120 else "")
    if cls is int and value.bit_length() > 400:
        return f"<int, {value.bit_length()} bits>"
    if value is None or any(cls is kind for kind in (bool, int, float, complex)):
        return repr(value)
    if depth > 0:
        if cls is dict:
            items = (
                f"{preview(key, limit, depth - 1)}: {preview(item, limit, depth - 1)}"
                for key, item in itertools.islice(value.items(), limit)
            )
            return "{" + ", ".join(items) + (", …" if len(value) > limit else "") + "}"
        if cls is list or cls is tuple:
            items = [preview(item, limit, depth - 1) for item in itertools.islice(value, limit)]
            if len(value) > limit:
                items.append("…")
            body = ", ".join(items)
            if cls is tuple:
                return "(" + body + ("," if len(value) == 1 and items else "") + ")"
            return "[" + body + "]"
    if sized_type(value):
        return f"<{type_name(value)}, {len(value)} items>"
    return f"<{type_name(value)}>"


def table_preview(value):
    """Only inspect exact builtins, and keep each dimension bounded."""
    if (type(value) is not list and type(value) is not tuple) or not value:
        return None
    sample = value[:20]
    first = sample[0]
    if type(first) is dict and 0 < len(first) <= 12:
        keys = list(first)
        if any(type(key) is not str or len(key) > 80 for key in keys):
            return None
        if any(type(row) is not dict or len(row) != len(keys)
               or any(type(k) is not str for k in row) or row.keys() != first.keys()
               for row in sample):
            return None
        rows = [[row[k] for k in keys] for row in sample]
        columns = [key.encode(errors="replace").decode() for key in keys]
    elif ((type(first) is list or type(first) is tuple) and 0 < len(first) <= 12
          and all(type(row) is type(first) and len(row) == len(first) for row in sample)):
        columns = [str(i) for i in range(len(first))]
        rows = sample
    else:
        return None

    def cell(x):
        if x is None or type(x) is bool or (type(x) is float and math.isfinite(x)):
            return x
        if type(x) is int and x.bit_length() <= 53:
            return x
        if type(x) is str:
            return x[:100].encode(errors="replace").decode() + ("…" if len(x) > 100 else "")
        return preview(x, depth=0)[:100].encode(errors="replace").decode()

    return {"columns": columns, "rows": [[cell(x) for x in row] for row in rows],
            "total": len(value), "truncated": len(value) > len(rows)}


def display_value(value, output, parents=()):
    """Render built-in containers directly into the bounded cell display."""
    if output.truncated:
        return
    cls = type(value)
    if cls is str or cls is bytes or cls is bytearray:
        output.write(repr(value[:output.limit]))
        return
    if cls is list:
        left, right = "[", "]"
    elif cls is tuple:
        left, right = "(", ",)" if len(value) == 1 else ")"
    elif cls is dict or (cls is set and value):
        left, right = "{", "}"
    elif cls is frozenset and value:
        left, right = "frozenset({", "})"
    else:
        output.write(repr(value))
        return
    if id(value) in parents:
        output.write(left + "..." + right)
        return
    if len(parents) >= 64:
        output.truncated = True
        return
    parents = (*parents, id(value))
    output.write(left)
    items = value.items() if cls is dict else value
    for index, item in enumerate(items):
        if index:
            output.write(", ")
        if cls is dict:
            key, item = item
            display_value(key, output, parents)
            output.write(": ")
        display_value(item, output, parents)
        if output.truncated:
            return
    output.write(right)


def read(path, limit=DETAIL_LIMIT, *, encoding="utf-8"):
    """Read the requested number of text characters from a local file."""
    if limit < 0:
        raise ValueError("limit must be nonnegative")
    with Path(path).open(encoding=encoding, errors="replace") as file:
        return file.read(limit)


def find(pattern, path=".", limit=100):
    """Return the first matching paths, using Path.glob patterns."""
    return list(itertools.islice(Path(path).glob(pattern), limit))


def reply(ok, text, **fields):
    # Rust's JSON parser requires Unicode scalar values.
    clean_text = text.encode("utf-8", errors="replace").decode("utf-8")
    if not ok:
        fields["error_code"] = "interrupted" if fields.get("interrupted") else "cell_error"
    return {"ok": ok, "text": clean_text, **fields}


def cell_filename(number):
    return f"<irippybox cell {number}>"


def job_text(value):
    """Prepare a command, path or variable for the supervisor.

    Linux allows any bytes in them, while protocol frames hold only Unicode.
    Other types pass unchanged and get the supervisor's error message.
    """
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if isinstance(value, str):
        try:
            value = os.fsencode(value)
        except UnicodeEncodeError:
            raise ValueError(f"Shell jobs cannot take text with a lone surrogate: {value[:80]!a}") from None
    if not isinstance(value, bytes):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(value).decode("ascii")}


def environment():
    """Copy the variables. Windows has them only as text."""
    return dict(os.environ if WINDOWS else os.environb)


class Exit:
    """Replace the exit() of interactive Python, which also closes stdin."""

    def __repr__(self):
        return "exit() ends this cell. Python and its variables stay until the session is reset or stopped."

    def __call__(self, code=None):
        raise SystemExit(code)


class CellHistory:
    def __init__(self):
        self._cells = None
        self._generation = 0

    def enable(self, *, limit=32):
        """Start recording subsequent cells in memory."""
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("History limit must be between 1 and 64 cells")
        self._forget(len(self._cells or ()) - limit)
        self._cells = deque(self._cells or (), maxlen=limit)
        self._generation += 1

    def disable(self):
        """Stop recording and clear retained cells."""
        self.clear()
        self._cells = None

    def clear(self):
        """Clear retained cells and skip the current cell."""
        self._forget(len(self._cells or ()))
        self._generation += 1

    def _forget(self, count):
        # Tracebacks show source lines of a cell for as long as it is kept.
        for _ in range(count):
            linecache.cache.pop(cell_filename(self._cells.popleft()["id"]), None)

    def _start(self):
        return (self._generation, time.monotonic_ns()) if self._cells is not None else None

    def _finish(self, started, cell_id, source, status):
        """Record a cell and return whether its source is kept."""
        if started is None or started[0] != self._generation:
            return False
        size = len(source.encode("utf-8", errors="replace"))
        self._forget(len(self._cells) + 1 - self._cells.maxlen)
        self._cells.append({
            "id": cell_id, "status": status, "duration_ms": (time.monotonic_ns() - started[1]) // 1_000_000,
            "source_bytes": size, "source_available": size <= HISTORY_SOURCE_LIMIT,
            "source": source if size <= HISTORY_SOURCE_LIMIT else None,
        })
        return size <= HISTORY_SOURCE_LIMIT

    def recent(self, limit=10, *, include_source=False):
        """Return newest cells first. Summaries contain metadata only."""
        if type(limit) is not int or not 0 <= limit <= 64:
            raise ValueError("History query limit must be between 0 and 64 cells")
        return [self._view(cell, include_source) for cell in
                itertools.islice(reversed(self._cells or ()), limit)]

    @staticmethod
    def _view(cell, include_source):
        return {key: value for key, value in cell.items() if key != "source" or include_source is True}

    def __getitem__(self, cell_id):
        return self._view(self._lookup(cell_id), False)

    def _lookup(self, cell_id):
        for cell in self._cells or ():
            if cell["id"] == cell_id:
                return cell
        raise KeyError(cell_id)

    def source(self, cell_id):
        """Retrieve one retained cell's exact source explicitly."""
        source = self._lookup(cell_id)["source"]
        if source is None:
            raise ValueError("Cell source exceeds the history limit")
        return source

    def export(self, cell_ids, *, include_source=False):
        """Return selected cells as text without writing files or running code."""
        ids = list(itertools.islice(cell_ids, 65))
        if len(ids) > 64:
            raise ValueError("History export accepts at most 64 cell IDs")
        blocks = []
        for cell_id in ids:
            cell = self[cell_id]
            heading = f"# Cell {cell['id']} ({cell['status']})"
            blocks.append(f"{heading}\n{self.source(cell_id)}" if include_source is True else heading)
        return "\n\n".join(blocks)


class Worker:
    def __init__(self, channel):
        self.channel = channel
        self.output = OutputRouter()
        self.streams = TextOutput(self.output, 1), TextOutput(self.output, 2)
        sys.stdout, sys.stderr = self.streams
        if not WINDOWS:
            os.register_at_fork(after_in_child=self._leave)
        # Shell jobs get what cells have changed since now.
        self.directory = os.getcwdb()
        self.environment = environment()
        self.runner = asyncio.Runner()
        self.future_flags = 0
        self.cell_number = 0
        self.history = CellHistory()
        self.scope = types.ModuleType("__main__")
        sys.modules["__main__"] = self.scope
        self.namespace = vars(self.scope)
        self.namespace["__builtins__"] = builtins
        builtins.exit = builtins.quit = Exit()
        self.helpers = {
            "sh": self.sh,
            "bg": self.bg,
            "jobs": Jobs(channel),
            "workspace": self.workspace,
            "inspect": self.inspect,
            "preview": preview,
            "read": read,
            "find": find,
            "history": self.history,
        }
        self.helpers.update(globals().get("EMBEDDED_HELPERS", {}))
        if "workflow_helpers" in globals():
            self.helpers.update(workflow_helpers(self))
        self.namespace.update(self.helpers)

    def _leave(self):
        self.output.leave()
        self.channel.leave()

    def _run_job(self, command, **options):
        command = [job_text(part) for part in command] if isinstance(command, (list, tuple)) else job_text(command)
        try:
            directory = os.getcwdb()
        except FileNotFoundError:
            raise FileNotFoundError(
                "The current directory of this session is gone. Choose another with os.chdir()") from None
        if directory != self.directory:
            options["cwd"] = job_text(directory)
        variables = environment()
        if variables != self.environment:
            options["env"] = [
                [job_text(name), job_text(variables[name]) if name in variables else None]
                for name in sorted(variables.keys() | self.environment.keys())
                if variables.get(name) != self.environment.get(name)
            ]
        return Job(self.channel, self.channel.rpc("run", command=command, **options))

    def sh(self, command):
        """Run a shell string or an argument list and return a job handle."""
        return self._run_job(command, background=False)

    def bg(self, command, *, notify=False, route=None):
        """Start a shell string or an argument list in the background.

        route names a completion route the host registered for this session.
        """
        options = {"notify": True} if notify else {}
        if route is not None:
            options["route"] = route
        return self._run_job(command, background=True, **options)

    def _symbols(self):
        return {
            name: value
            for name, value in self.namespace.copy().items()
            if type(name) is str
            and name.isidentifier()
            and not name.startswith("__")
            and name != "_"
            and (name not in self.helpers or self.helpers[name] is not value)
        }

    def workspace(self):
        """Summarize the working directory and user-defined names."""
        symbols = self._symbols()
        lines = [f"Working directory: {os.getcwd()}"]
        for name in sorted(symbols)[:40]:
            value = symbols[name]
            size = f" ({len(value)} items)" if sized_type(value) else ""
            lines.append(f"{name[:100]}: {type_name(value)[:100]}{size}")
        if len(symbols) > 40:
            lines.append(f"… {len(symbols) - 40} more names")
        if not symbols:
            lines.append("No user variables")
        return "\n".join(lines)

    def inspect(self, name=None):
        """Safely display a name or value, or list workspace names."""
        if name is None:
            return self.workspace()
        if type(name) is str and name.isidentifier() and name in self.namespace:
            return f"{name}: {preview(self.namespace[name])}"
        return preview(name)

    def inspect_name(self, name):
        if name is None:
            return self.workspace()
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError("inspect requires a Python variable name")
        if name not in self.namespace:
            raise NameError(f"Unknown workspace name: {name}")
        return self.inspect(name)

    def compile(self, source, *, recipe_wrapper=False):
        self.cell_number += 1
        filename = cell_filename(self.cell_number)
        # Tracebacks can expand the entire failing expression, including all
        # data literals in the generated wrapper. Keep ordinary cells helpful.
        if not recipe_wrapper and len(source) <= SOURCE_LIMIT:
            linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)

        flags = self.future_flags | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        tree = compile(source, filename, "exec", flags | ast.PyCF_ONLY_AST, dont_inherit=True)
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            expression = tree.body[-1]
            target = ast.copy_location(ast.Name(id=LAST_VALUE, ctx=ast.Store()), expression)
            assignment = ast.Assign(targets=[target], value=expression.value)
            tree.body[-1] = ast.copy_location(assignment, expression)

        code = compile(tree, filename, "exec", flags, dont_inherit=True)
        self.future_flags = code.co_flags & FUTURE_FLAGS
        return code

    def _run(self, pending):
        """Run the coroutine of a cell that awaits something."""
        loop = self.runner.get_loop()
        main = None
        cancelled = False

        async def cell():
            nonlocal main
            main = asyncio.current_task()
            return await pending

        def interrupt(_signum, frame):
            # While the loop waits, end the cell by cancelling it, so that its
            # cleanup can still await. Running code gets the exception itself,
            # because it may never return to the loop to notice.
            nonlocal cancelled
            module = str(frame.f_globals.get("__name__")) if frame else ""
            waiting = module == "selectors" or module.partition(".")[0] == "asyncio"
            if (main is None or main.done() or cancelled or not waiting
                    or asyncio.current_task(loop) is not None):
                raise KeyboardInterrupt
            cancelled = True
            main.cancel()
            loop.call_soon_threadsafe(lambda: None)

        # A cell may have chosen its own handler.
        ours = signal.getsignal(signal.SIGINT) is signal.default_int_handler
        if ours:
            signal.signal(signal.SIGINT, interrupt)
        try:
            self.runner.run(cell())
        except asyncio.CancelledError:
            if cancelled:
                raise KeyboardInterrupt from None
            raise
        except (KeyboardInterrupt, SystemExit):
            # The exception can come from another task or a callback. Do not
            # let the rest of this cell go on during later ones.
            if main is not None and not main.done():
                main.cancel()
                self.runner.run(asyncio.wait({main}, timeout=0.5))
            if main is not None and main.done() and not main.cancelled():
                main.exception()
            raise
        finally:
            if main is None or main.done():
                pending.close()
            if ours and signal.getsignal(signal.SIGINT) is interrupt:
                signal.signal(signal.SIGINT, signal.default_int_handler)

    def execute(self, source, *, recipe_wrapper=False):
        if not isinstance(source, str):
            raise ValueError("execute requires Python source text")

        output = Capture(OUTPUT_HEAD, OUTPUT_TAIL)
        detail = Capture(DETAIL_LIMIT)
        ok = True
        interrupted = False
        exit_code = 0
        started = self.history._start()
        sys.stdout, sys.stderr = self.streams
        late = self.output.begin(output)
        try:
            code = self.compile(source, recipe_wrapper=recipe_wrapper)
            # A compiled module cell uses the persistent globals as its locals.
            # Its code object may also be a coroutine for top-level await.
            # The caller is trusted to execute arbitrary Python in this process.
            cell = types.FunctionType(code, self.namespace)
            pending = cell()
            if code.co_flags & inspect.CO_COROUTINE:
                self._run(pending)

            value = self.namespace.pop(LAST_VALUE, None)
            if value is not None:
                self.namespace["_"] = value
                display_value(value, detail)
        except BaseException as error:
            ok = False
            interrupted = isinstance(error, KeyboardInterrupt)
            exit_code = 1
            if isinstance(error, SystemExit) and (error.code is None or isinstance(error.code, int)):
                exit_code = error.code or 0
            frames = error.__traceback__
            while frames and not frames.tb_frame.f_code.co_filename.startswith("<irippybox cell "):
                frames = frames.tb_next
            detail = Capture(ERROR_HEAD, ERROR_TAIL)
            traceback.print_exception(type(error), error, frames, limit=20, file=detail)
        finally:
            self.namespace.pop(LAST_VALUE, None)
            sys.stdout, sys.stderr = self.streams
            if self.channel.forked:
                # The cell called os.fork() and this is the child. It must not
                # carry on as a second worker.
                if exit_code:
                    self.output.write(2, detail.getvalue())
                os._exit(exit_code & 0xFF)
            self.output.end()

        if not self.history._finish(started, self.cell_number, source,
                                    "interrupted" if interrupted else "ok" if ok else "error"):
            linecache.cache.pop(cell_filename(self.cell_number), None)

        capture = output.getvalue()
        display = detail.getvalue()
        truncated = output.truncated or detail.truncated or late.truncated
        if capture and display and not capture.endswith("\n"):
            capture += "\n"
        text = capture + display
        if late.characters:
            text = f"[Printed by background threads since the previous cell]\n{late.getvalue().rstrip()}\n\n{text}"
        if interrupted:
            return reply(False, text, truncated=truncated, interrupted=True)
        return reply(ok, text, truncated=truncated)

    def dispatch(self, request):
        op = request.get("op")
        if op == "execute":
            return self.execute(request.get("code"), recipe_wrapper=request.get("recipe_wrapper") is True)
        if op in ("inspect", "workspace"):
            name = request.get("name") if op == "inspect" else None
            result = reply(True, self.inspect_name(name))
            if name is None:
                symbols = self._symbols()
                result["symbols"] = [
                    {"name": key, "type": type_name(symbols[key])[:100].encode(errors="replace").decode(),
                     "size": len(symbols[key]) if sized_type(symbols[key]) else None}
                    for key in sorted(symbols)[:40] if len(key) <= 256
                ]
            elif (table := table_preview(self.namespace[name])) is not None:
                result["table"] = table
            return result
        raise ValueError(f"Unknown worker operation: {op!r}")


def dispatch_interruptibly(worker, request):
    # SIGINT can unwind dispatch, including the asyncio runner. Restore the
    # framing disposition before returning the reply to the socket loop.
    try:
        try:
            signal.signal(signal.SIGINT, signal.default_int_handler)
            can_wake = (not WINDOWS and signal.getsignal(signal.SIGURG) is _wake_for_interrupt
                        and signal.getsignal(DEFERRED_INTERRUPT) is _interrupt_later)
            if not worker.channel.rpc("cell_ready", can_wake=can_wake)["proceed"]:
                raise KeyboardInterrupt
            return worker.dispatch(request)
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        return reply(False, "KeyboardInterrupt", interrupted=True)


def _wake_for_interrupt(_signum, _frame):
    # A returning handler wakes an interruptible syscall without raising
    # another exception. CPython checks pending signals before retrying it.
    pass


def _interrupt_later(_signum, frame):
    # This runs as soon as os.system() has returned.
    handler = signal.getsignal(signal.SIGINT)
    if callable(handler):
        handler(signal.SIGINT, frame)
    elif handler == signal.SIG_DFL:
        raise KeyboardInterrupt


def _raise_interrupts(event):
    # The supervisor sets this event where it would otherwise send SIGINT.
    import _winapi
    while _winapi.WaitForSingleObject(event, _winapi.INFINITE) == _winapi.WAIT_OBJECT_0:
        signal.raise_signal(signal.SIGINT)


def main():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if WINDOWS:
        event = int(os.environ.pop("IRIPPYBOX_EVENT"))
        os.set_handle_inheritable(event, False)
        threading.Thread(target=_raise_interrupts, args=(event,), name="irippybox interrupts", daemon=True).start()
    else:
        if signal.getsignal(signal.SIGURG) == signal.SIG_DFL:
            signal.signal(signal.SIGURG, _wake_for_interrupt)
        signal.signal(DEFERRED_INTERRUPT, _interrupt_later)
    language = os.environ.pop("IRIPPYBOX_WORKER", "python")
    if language == "python" and "" not in sys.path and not os.environ.get("PYTHONSAFEPATH"):
        # The supervisor leaves this out at first, so that a project file such
        # as token.py cannot replace a standard-library module imported above.
        # Cells still import from the working directory, as with python -c.
        sys.path.insert(0, "")
    descriptor = int(os.environ.pop("IRIPPYBOX_FD"))
    with socket.socket(fileno=descriptor) as transport:
        transport.set_inheritable(False)
        with transport.makefile("rb") as reader, transport.makefile("wb") as writer:
            channel = Channel(reader, writer)
            worker = Worker(channel) if language == "python" else JupyterWorker(channel, language)
            try:
                while True:
                    try:
                        try:
                            request = channel.read()
                        except EOFError:
                            return
                        response = dispatch_interruptibly(worker, request)
                    except Exception as error:
                        response = reply(False, traceback.format_exception_only(type(error), error)[-1])
                    finally:
                        if channel.forked:
                            os._exit(1)
                    try:
                        channel.send(response)
                    except ConnectionError:
                        return
            finally:
                # Nobody reads the output of cells any more.
                sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
                if language == "python":
                    worker.runner.close()


if __name__ == "__main__":
    main()
