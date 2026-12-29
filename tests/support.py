"""What several test files share."""

import io
import os
from pathlib import Path
import platform
import queue
import subprocess
import sys
import threading
import zipfile

WINDOWS = sys.platform == "win32"


class Lines:
    """Read the lines of a pipe with a limit. On Windows select() takes only sockets."""

    def __init__(self, pipe):
        self.pipe = pipe
        self._lines = queue.SimpleQueue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        while True:
            line = self.pipe.readline()
            self._lines.put(line)
            if not line:
                return

    def get(self, seconds):
        """Return the next line, an empty one at the end, or None after the limit."""
        try:
            return self._lines.get(timeout=seconds)
        except queue.Empty:
            return None

    def close(self):
        """Close the pipe after its last line. The program must be ending."""
        self._reader.join(timeout=5)
        if self._reader.is_alive():
            # Closing the pipe now would wait for the reader without a limit.
            raise AssertionError("a program still holds the other end of the pipe")
        self.pipe.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def home_env(home):
    """The variables for another home folder, with those that no program works without."""
    env = {"HOME": str(home)}
    if WINDOWS:
        data = Path(home, "AppData")
        env.update(SYSTEMROOT=os.environ["SYSTEMROOT"], USERPROFILE=str(home),
                   APPDATA=str(data / "Roaming"), LOCALAPPDATA=str(data / "Local"))
    return env


def program(path, source):
    """Write a program that runs this Python source, and return its path."""
    if not WINDOWS:
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o700)
        return path
    # Windows starts no scripts. This is how pip makes programs of them: a
    # launcher, then the interpreter for it, then an archive with the source.
    import pip._vendor.distlib as distlib

    launcher = "t64-arm.exe" if platform.machine() == "ARM64" else "t64.exe"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as contents:
        contents.writestr("__main__.py", source)
    path = path.with_suffix(".exe")
    path.write_bytes(Path(distlib.__file__).with_name(launcher).read_bytes()
                     + f'#!"{sys.executable}"\n'.encode() + archive.getvalue())
    return path


def other_python(link):
    """Another path to this Python."""
    if WINDOWS:
        # A link would not have the libraries beside it.
        return sys.executable.swapcase()
    link.symlink_to(sys.executable)
    return str(link)


def runs(pid):
    """Whether a process still runs. One that waits to be reaped does not."""
    if not WINDOWS:
        show = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
        return show.stdout.strip()[:1] not in ("", "Z")
    import _winapi

    try:
        process = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except OSError:
        return False
    try:
        return _winapi.WaitForSingleObject(process, 0) != _winapi.WAIT_OBJECT_0
    finally:
        _winapi.CloseHandle(process)


def daemons(session):
    """The process IDs of the daemons for a session."""
    command = f"--session {session} daemon"
    if WINDOWS:
        listing = ["powershell", "-NoProfile", "-Command",
                   f"Get-CimInstance Win32_Process -Filter \"CommandLine LIKE '%{command}'\" | % ProcessId"]
    else:
        listing = ["pgrep", "-f", "--", command]
    found = subprocess.run(listing, stdout=subprocess.PIPE, text=True, check=True)
    return [int(pid) for pid in found.stdout.split()]
