"""Session helpers. The supervisor owns execution, evidence and retention."""

import asyncio
import base64
from collections import defaultdict, deque
from contextlib import contextmanager
import hashlib
import itertools
import json
import os
import re
import stat
import sys
import time
from uuid import uuid4

if sys.platform == "win32":
    import _winapi
else:
    import fcntl

_RECIPE_LIMIT = 256 * 1024
_GIT_STATUS_LIMIT = 256 * 1024
_RECIPE_KINDS = {"python": "py", "verification": "json"}
_OPEN = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)


@contextmanager
def _recipe_dir(name, *, create=False):
    """An open folder that is no link, as a descriptor or on Windows as a path."""
    if sys.platform == "win32":
        with _held_dir(name, create) as path:
            yield path
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(".", flags)
    try:
        for part in (".irippybox", name):
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent
    finally:
        os.close(parent)


@contextmanager
def _held_dir(name, create):
    path = os.getcwd()
    if not path.startswith("\\\\"):
        # Other paths end after 260 characters.
        path = "\\\\?\\" + path
    folder_or_link = 0x02000000 | 0x00200000
    share_read_write = 1 | 2
    held = []
    try:
        for part in (".irippybox", name):
            path = os.path.join(path, part)
            if create:
                try:
                    os.mkdir(path)
                except FileExistsError:
                    pass
            # Without the right to delete, nobody can replace it while this is open.
            held.append(_winapi.CreateFile(path, _winapi.GENERIC_READ, share_read_write, 0,
                                           _winapi.OPEN_EXISTING, folder_or_link, 0))
            found = os.lstat(path)
            if (found.st_reparse_tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)
                    or not stat.S_ISDIR(found.st_mode)):
                raise NotADirectoryError(f"{part} must be a folder and no link")
        yield path
    finally:
        for handle in held:
            _winapi.CloseHandle(handle)


@contextmanager
def _recipe_lock(directory):
    """Let one promotion at a time change the active recipes."""
    if sys.platform != "win32":
        # Closing the folder ends it.
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield
        return
    read_and_delete, open_always, delete_on_close = 0x80010000, 4, 0x04000000
    end = time.monotonic() + 10
    while True:
        try:
            lock = _winapi.CreateFile(os.path.join(directory, ".lock"), read_and_delete, 0, 0,
                                      open_always, delete_on_close, 0)
            break
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.02)
    try:
        yield
    finally:
        _winapi.CloseHandle(lock)


def _inside(directory, name):
    """The path of a file in an open folder, and the descriptor it starts from."""
    return (name, directory) if isinstance(directory, int) else (os.path.join(directory, name), None)


def _recipe_read(directory, name, *, missing=False):
    path, directory = _inside(directory, name)
    try:
        fd = os.open(path, os.O_RDONLY | _OPEN, dir_fd=directory)
    except FileNotFoundError:
        if missing:
            return None
        raise
    with os.fdopen(fd, "rb") as file:
        # Windows follows a link here, which then has another identity.
        opened, named = os.fstat(fd), os.stat(path, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(opened.st_mode) or (directory is None and not os.path.samestat(opened, named)):
            raise ValueError("Recipe must be a regular file")
        data = file.read(_RECIPE_LIMIT + 1)
    if len(data) > _RECIPE_LIMIT:
        raise ValueError("Recipe exceeds 256 KiB")
    return data


def _recipe_write(directory, name, data, *, replace=False):
    path, start = _inside(directory, name)
    temporary, _ = _inside(directory, ".irippybox-" + uuid4().hex)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _OPEN, 0o600, dir_fd=start)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if replace:
            os.replace(temporary, path, src_dir_fd=start, dst_dir_fd=start)
        else:
            try:
                os.link(temporary, path, src_dir_fd=start, dst_dir_fd=start)
            except FileExistsError:
                if _recipe_read(directory, name) != data:
                    raise
        if start is not None:
            os.fsync(start)
    finally:
        try:
            os.unlink(temporary, dir_fd=start)
        except FileNotFoundError:
            pass


def _recipe_digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _recipe_name(name, kind, digest=None):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name):
        raise ValueError("Recipe name must contain letters, digits, underscores or hyphens")
    if kind not in _RECIPE_KINDS:
        raise ValueError("Recipe kind must be python or verification")
    if digest is not None and (
        not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
    ):
        raise ValueError("Recipe digest must be a SHA-256 hex string")
    suffix = _RECIPE_KINDS[kind]
    return f"{name}.{digest}.{suffix}" if digest else f"{name}.{suffix}"


def _verify_source(source):
    if not isinstance(source, dict) or set(source) - {
        "builtin", "command", "expected_checks", "inputs", "reusable",
    }:
        raise ValueError("Verification export requires a recipe object")
    command = source.get("command")
    if isinstance(command, str):
        valid_command = bool(command) and "\0" not in command
    else:
        valid_command = (isinstance(command, list) and bool(command) and bool(command[0])
                         and all(isinstance(arg, str) and "\0" not in arg for arg in command))
    builtin = source.get("builtin")
    if builtin is None and not valid_command:
        raise ValueError("Verification command must be a shell string or argument vector")
    for field, count, size in (("expected_checks", 128, 160), ("inputs", 256, 1024)):
        values = source.get(field, [])
        if not isinstance(values, list) or len(values) > count or not all(
            isinstance(value, str) and 0 < len(value.encode()) <= size
            and "\0" not in value and (field != "expected_checks" or not set(value) & {"\n", "\r"})
            for value in values
        ):
            raise ValueError(f"Invalid verification {field}")
    if builtin is not None and (
        builtin != "json" or command is not None or source.get("expected_checks")
        or not 1 <= len(source.get("inputs", [])) <= 128
    ):
        raise ValueError("Builtin json requires 1 to 128 inputs without a command or expected checks")
    if type(source.get("reusable", False)) is not bool:
        raise ValueError("Verification reusable must be a boolean")


def _verdict(receipt):
    status = receipt["execution"]["status"]
    if status != "completed":
        return status
    return receipt["checks"]["verdict"] or "completed"


def diff_runs(previous, current):
    """Compare observed evidence without loading either full log."""
    if isinstance(previous, _Batch) and isinstance(current, _Batch):
        return _diff_batches(previous, current)
    a, b = (item.receipt() if hasattr(item, "receipt") else item for item in (previous, current))
    left, right = (r["checks"].get("observations") or {} for r in (a, b))
    changes = {key: (left.get(key), right.get(key)) for key in sorted(left.keys() | right.keys())
               if left.get(key) != right.get(key)}
    same = {}
    for stream in ("stdout", "stderr"):
        before, after = a["evidence"][stream], b["evidence"][stream]
        complete = before["capture_complete"] and after["capture_complete"]
        same[stream] = before["sha256"] == after["sha256"] if complete else None
    return {"verdict": (_verdict(a), _verdict(b)), "changed_checks": changes,
            "same_output": same, "inputs_changed": a["inputs"] != b["inputs"],
            "coverage_known": all(r["checks"]["expected"] is not None for r in (a, b))}


def _diff_batches(previous, current):
    remaining = defaultdict(deque)
    for row in previous.rows:
        remaining[row["item"]].append(row)
    added, changed, incomplete = [], [], []
    compared = 0
    for row in current.rows:
        item = row["item"]
        if not remaining[item]:
            added.append(item)
            continue
        before = remaining[item].popleft()
        compared += 1
        evidence = None
        changes = before["status"] != row["status"] or before.get("reason") != row.get("reason")
        if "job" in before and "job" in row:
            try:
                evidence = diff_runs(previous.receipt(before), current.receipt(row))
            except RuntimeError:
                evidence = None
            if evidence:
                changes = changes or bool(evidence["changed_checks"]) or any(
                    same is False for same in evidence["same_output"].values()
                )
                if not evidence["coverage_known"] or None in evidence["same_output"].values():
                    incomplete.append(item)
            else:
                incomplete.append(item)
        if changes:
            changed.append({"item": item, "status": (before["status"], row["status"]),
                            "evidence": evidence})
    return {"compared": compared, "added": added, "changed": changed, "incomplete": incomplete,
            "removed": [item for item, rows in remaining.items() for _ in rows]}


def failure_bundle(job):
    receipt = job.receipt()
    tails = {stream: str(job.tail(12, stream=stream))[:4096] for stream in ("stdout", "stderr")}
    text = "\n".join(tails.values()).casefold()
    reason = next((name for hint, name in (
        ("permission denied", "permission"), ("timed out", "timeout"),
        ("could not compile", "compile"), ("no space left", "storage"),
        ("no such file", "missing input")) if hint in text), "unknown")
    recipe = receipt["inputs"]["recipe"]
    reproduce = None if not recipe else ["irippybox", "verify", "--fresh", "--wait", "--", recipe["name"]]
    return {"receipt": receipt, "excerpts": tails, "possible_cause": reason, "reproduce": reproduce}


class _Batch:
    def __init__(self, channel, rows):
        self._channel = channel
        self.rows = rows

    def receipt(self, row):
        return self._channel.rpc("result", id=row["job"], action="receipt")["receipt"]

    def failures(self):
        return [row for row in self.rows if row["status"] not in ("passed", "completed")]

    def __repr__(self):
        return f"<Batch {len(self.rows)} checks, {len(self.failures())} failed or incomplete>"


class _Recipes:
    def __init__(self, worker):
        self.worker = worker
        self.parallelism = 4

    def list(self, *, kind="verification"):
        suffix = "." + _RECIPE_KINDS[kind]
        try:
            with _recipe_dir("recipes") as directory:
                def regular(name):
                    path, start = _inside(directory, name)
                    return stat.S_ISREG(os.stat(path, dir_fd=start, follow_symlinks=False).st_mode)

                return sorted(
                    name[:-len(suffix)] for name in os.listdir(directory)
                    if name.endswith(suffix) and regular(name)
                )[:256]
        except FileNotFoundError:
            return []

    def describe(self, name, *, item=None):
        return self.worker.channel.rpc("verify", name=name, describe=True, item=item)

    def export(self, name, source, *, kind="python"):
        """Write an inert draft from explicit source and return its digest."""
        live = _recipe_name(name, kind)
        if kind == "verification":
            _verify_source(source)
            source = json.dumps(source, indent=2, ensure_ascii=False) + "\n"
        elif not isinstance(source, str):
            raise TypeError("Python recipe export requires explicit source text")
        data = source.encode()
        if len(data) > _RECIPE_LIMIT:
            raise ValueError("Recipe exceeds 256 KiB")
        if kind == "python":
            compile(source, live, "exec", dont_inherit=True)
        digest = _recipe_digest(data)
        draft = _recipe_name(name, kind, digest)
        with _recipe_dir("recipe-drafts", create=True) as directory:
            _recipe_write(directory, draft, data)
        return {"name": name, "kind": kind, "digest": digest,
                "path": f".irippybox/recipe-drafts/{draft}"}

    def review(self, name, digest, *, kind="python"):
        """Inspect exact draft bytes and the current active digest before approval."""
        live = _recipe_name(name, kind)
        data = self._version("recipe-drafts", name, digest, kind)
        try:
            with _recipe_dir("recipes") as directory:
                previous = _recipe_digest(_recipe_read(directory, live, missing=True))
        except FileNotFoundError:
            previous = None
        return {"name": name, "kind": kind, "digest": digest,
                "current_digest": previous, "source": data.decode()}

    def promote(self, name, digest, *, kind="python", current_digest=None, approve=False):
        """Install an approved draft with an exact active-version match."""
        return self._activate("recipe-drafts", name, digest, kind, current_digest, approve)

    def rollback(self, name, digest, *, kind="python", current_digest, approve=False):
        """Restore an exact saved version with an exact active-version match."""
        return self._activate("recipe-versions", name, digest, kind, current_digest, approve)

    @staticmethod
    def _version(folder, name, digest, kind):
        if digest is None:
            raise ValueError("A reviewed recipe digest is required")
        version = _recipe_name(name, kind, digest)
        with _recipe_dir(folder) as directory:
            data = _recipe_read(directory, version)
        if _recipe_digest(data) != digest:
            raise RuntimeError("Recipe bytes changed since review")
        return data

    def _activate(self, folder, name, digest, kind, current_digest, approve):
        if approve is not True:
            raise ValueError("Recipe activation requires explicit approval")
        live = _recipe_name(name, kind)
        if current_digest is not None:
            _recipe_name(name, kind, current_digest)
        data = self._version(folder, name, digest, kind)
        with _recipe_dir("recipes", create=True) as active, _recipe_lock(active):
            before = _recipe_read(active, live, missing=True)
            previous = _recipe_digest(before)
            if previous == digest:
                return {"digest": digest, "previous_digest": previous, "changed": False}
            if current_digest != previous:
                raise RuntimeError("Active recipe changed since review")
            with _recipe_dir("recipe-versions", create=True) as versions:
                _recipe_write(versions, _recipe_name(name, kind, digest), data)
                if before is not None:
                    _recipe_write(versions, _recipe_name(name, kind, previous), before)
                approval = f"{name}.{digest}.{_RECIPE_KINDS[kind]}.approval"
                record = json.dumps({"name": name, "kind": kind, "digest": digest,
                                     "approved": True}, sort_keys=True)
                _recipe_write(versions, approval, record.encode())
            if _recipe_read(active, live, missing=True) != before:
                raise RuntimeError("Active recipe changed during promotion")
            _recipe_write(active, live, data, replace=before is not None)
        return {"digest": digest, "previous_digest": previous, "changed": True}

    def verify(self, name, *, fresh=False, notify=False, item=None, digest=None):
        args = {"name": name, "fresh": fresh, "notify": notify}
        if item is not None:
            args["item"] = item
        if digest is not None:
            args["digest"] = digest
        return Job(self.worker.channel, self.worker.channel.rpc("verify", **args))

    async def map(self, name, inputs, *, max_parallel=None, timeout=None, fresh=False):
        """Bound fan-out and return a compact batch. Detached work remains in jobs()."""
        limit = self.parallelism if max_parallel is None else max_parallel
        if type(limit) is not int or not 1 <= limit <= 16:
            raise ValueError("max_parallel must be from 1 to 16")
        if isinstance(inputs, (str, bytes)):
            raise TypeError("map inputs must be an iterable of strings")
        items = list(itertools.islice(inputs, 257))
        if len(items) > 256 or not all(isinstance(s, str) and 0 < len(s.encode()) <= 4096 for s in items):
            raise ValueError("expected at most 256 nonempty string inputs")
        if not items:
            return _Batch(self.worker.channel, [])
        results = [None] * len(items)
        pending = iter(enumerate(items))

        async def consume():
            for index, item in pending:
                try:
                    job = self.verify(name, item=item, fresh=fresh)
                    await job.finished()
                    results[index] = {"item": item, "job": job.id, "status": _verdict(job.receipt()),
                                      "reused": job.reused, "joined": job.joined}
                except RuntimeError as error:
                    results[index] = {"item": item, "status": "error", "reason": str(error)[:512]}

        async with asyncio.timeout(timeout):
            async with asyncio.TaskGroup() as group:
                for _ in range(min(limit, len(items))):
                    group.create_task(consume())
        return _Batch(self.worker.channel, results)

    def preset(self, name):
        """Set default fan-out and show the relevant entry points. Never changes permissions."""
        modes = {"plan": (1, "recipes.list(), resume()"), "work": (4, "bg(), jobs()"),
                 "verify": (2, "verify(), diff_runs()"), "explore": (2, "preview(), find()")}
        if name not in modes:
            raise ValueError("choose plan, work, verify or explore")
        self.parallelism, help_text = modes[name]
        return {"preset": name, "max_parallel": self.parallelism, "helpers": help_text}

    async def bisect(self, name, ordered_inputs, *, max_runs=16):
        """Find the first failing input in a known monotonic sequence."""
        values = list(itertools.islice(ordered_inputs, 65537))
        if (not 2 <= len(values) <= 65536 or type(max_runs) is not int or not 2 <= max_runs <= 32
                or not all(isinstance(value, str) and 0 < len(value.encode()) <= 4096 for value in values)):
            raise ValueError("need 2..65536 inputs and a budget of 2..32 runs")
        evidence = []

        async def passed(index):
            if len(evidence) >= max_runs:
                raise RuntimeError("bisect budget exhausted")
            job = self.verify(name, item=values[index], fresh=True)
            await job.finished()
            status = _verdict(job.receipt())
            evidence.append(job.id)
            if status not in ("passed", "completed", "failed"):
                raise RuntimeError(f"job {job.id} has no decisive result")
            return status != "failed"

        low, high = 0, len(values) - 1
        if not await passed(low) or await passed(high):
            raise ValueError("expected first input to pass and last input to fail")
        while high - low > 1:
            mid = (low + high) // 2
            if await passed(mid):
                low = mid
            else:
                high = mid
        return {"first_failure": values[high], "index": high, "jobs": evidence}


class _Notes:
    def __init__(self, channel):
        self.channel = channel

    def tick(self, message, *, job=None):
        return self.channel.rpc("progress", message=message, job=job)["text"]

    def write(self, summary, *, next_action=None, evidence=(), decisions=(), open_questions=()):
        return self.channel.rpc("handoff", summary=summary, next_action=next_action,
                                evidence=list(evidence), decisions=list(decisions),
                                open_questions=list(open_questions))["text"]

    def resume(self):
        return self.channel.rpc("resume")

    def export(self, *, markdown=False):
        """Return only explicit notes. Inspect them before sharing."""
        state = self.resume()
        notes = state["handoff"] or {}
        if not markdown:
            return json.dumps({"version": 1, "handoff": notes, "progress": state["progress"]}, indent=2)
        lines = ["# Handoff", "", notes.get("summary") or "", "", "## Next step", notes.get("next_action") or ""]
        for key in ("evidence", "decisions", "open_questions"):
            lines.extend(("", "## " + key.replace("_", " ").title()))
            lines.extend("- " + value for value in notes.get(key, []))
        return "\n".join(lines)


class _Results:
    def __init__(self, channel):
        self.channel = channel

    def open(self, reference):
        return self.channel.rpc("open", reference=reference)["receipt"]

    def revoke(self, reference):
        return self.channel.rpc("revoke", reference=reference)["text"]

    def audit(self):
        return self.channel.rpc("audit")["audit"]


class _Git:
    def __init__(self, worker):
        self.worker = worker

    def status(self):
        """Read the current branch and structured worktree changes."""
        job = self.worker.sh(["git", "--no-optional-locks", "status", "--porcelain=v1", "-z",
                              "--branch", "--untracked-files=all"])
        if job.returncode != 0:
            raise RuntimeError(f"git status failed (job {job.id}): {job.tail(5, stream='stderr')}")
        offset = 0
        data = bytearray()
        while True:
            page = job.read(offset)
            if page["gap"] or page["total_bytes"] > _GIT_STATUS_LIMIT:
                raise RuntimeError(f"git status output exceeds the inspection limit (job {job.id})")
            data.extend(base64.b64decode(page["data_base64"]))
            if page["eof"]:
                break
            if page["next_offset"] <= offset:
                raise RuntimeError(f"git status output is incomplete (job {job.id})")
            offset = page["next_offset"]
        records = iter(bytes(data).split(b"\0"))
        branch_record = next(records)
        if not branch_record.startswith(b"## "):
            raise RuntimeError("git status returned an invalid branch record")
        branch = os.fsdecode(branch_record[3:]).partition("...")[0]
        branch = None if branch == "HEAD (no branch)" else branch.removeprefix("No commits yet on ")
        files = []
        for record in records:
            if not record:
                continue
            if record[2:3] != b" ":
                raise RuntimeError("git status returned an invalid file record")
            status = record[:2].decode("ascii")
            fields = {"index": status[0], "worktree": status[1], "path": os.fsdecode(record[3:])}
            if "R" in status or "C" in status:
                original = next(records, b"")
                if not original:
                    raise RuntimeError("git status returned an incomplete rename record")
                fields["original_path"] = os.fsdecode(original)
            files.append(fields)
        return {"branch": branch, "files": files}

    def changed_files(self):
        return [entry["path"] for entry in self.status()["files"]]

    def current_branch(self):
        return self.status()["branch"]


def workflow_helpers(worker):
    recipes = _Recipes(worker)
    notes = _Notes(worker.channel)
    return {"recipes": recipes, "verify": recipes.verify, "preset": recipes.preset,
            "progress": notes, "handoff": notes, "resume": notes.resume,
            "results": _Results(worker.channel), "diff_runs": diff_runs, "git": _Git(worker)}
