"""Black-box coverage for cancellation and session reuse."""

import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

from support import Lines


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
SPEC = importlib.util.spec_from_file_location("irippybox_cancel_sdk", ROOT / "python/irippybox/__init__.py")
sdk = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sdk)

HELPER = r'''
import json, os, sys, time
from pathlib import Path
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "server/discover":
        print(json.dumps({"jsonrpc":"2.0", "id":request["id"],
                          "error":{"code":-32601,"message":"Method not found"}}), flush=True)
        continue
    if request["method"] == "initialize":
        if os.environ.get("WAIT_FOR_INIT") == "yes":
            Path("initializing").touch()
            while not Path("allow-init").exists():
                time.sleep(0.01)
        result = {"protocolVersion":"2024-11-05", "capabilities":{}, "serverInfo":{"name":"helper","version":"1"}}
    elif request["method"] == "tools/call":
        if request["params"]["name"] == "write":
            Path("unexpected-write").touch()
        if request["params"]["name"] == "wait":
            Path("helper-ready").write_text("ready")
            while not Path("helper-release").exists():
                time.sleep(0.01)
        result = {"content":[{"type":"text", "text":str(os.getpid())}]}
    else:
        result = {"tools":[{"name":"pid", "inputSchema":{"type":"object"}}]}
    print(json.dumps({"jsonrpc":"2.0", "id":request["id"], "result":result}), flush=True)
'''


class Peer:
    def __init__(self, argv, cwd, env):
        self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.lines = Lines(self.process.stdout)
        self.messages = []

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def call(self, request_id, code):
        self.send({"jsonrpc":"2.0", "id":request_id, "method":"tools/call",
                   "params":{"name":"execute", "arguments":{"code":code}}})

    def cancel(self, request_id):
        self.send({"jsonrpc":"2.0", "method":"notifications/cancelled",
                   "params":{"requestId":request_id, "reason":"test"}})

    def wait_id(self, request_id, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            for message in self.messages:
                if message.get("id") == request_id:
                    return message
            line = self.lines.get(max(0, deadline - time.monotonic()))
            if line is None:
                raise AssertionError(f"no response for {request_id}; received {self.messages}")
            if not line:
                raise AssertionError(f"MCP process exited; received {self.messages}")
            self.messages.append(json.loads(line))

    def close(self):
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)
        self.lines.close()


class CancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        if not cls.binary.is_file():
            raise AssertionError(f"build irippybox or set IRIPPYBOX_BIN: {cls.binary}")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-cancel-")
        self.cwd = Path(self.temp.name)
        self.name = "cancel_" + uuid.uuid4().hex[:12]
        self.env = os.environ.copy()
        for name in ("IRIPPYBOX_STATE_DIR", "IRIPPYBOX_MCP_CONFIG", "IRIPPYBOX_PYTHON", "IRIPPYBOX_SESSION"):
            self.env.pop(name, None)
        self.env["IRIPPYBOX_PYTHON"] = sys.executable
        self.peers = []

    def tearDown(self):
        try:
            subprocess.run([str(self.binary), "--session", self.name, "stop"], cwd=self.cwd,
                           env=self.env, capture_output=True, timeout=5, check=False)
        finally:
            for peer in self.peers:
                peer.close()
            self.temp.cleanup()

    def cli(self, *args, timeout=5):
        return subprocess.run([str(self.binary), "--session", self.name, *args],
                              cwd=self.cwd, env=self.env, capture_output=True, text=True,
                              timeout=timeout, check=True)

    def peer(self):
        peer = Peer([str(self.binary), "--session", self.name, "mcp"], self.cwd, self.env)
        self.peers.append(peer)
        return peer

    def wait_marker(self, name, process=None):
        deadline = time.monotonic() + 5
        while not (self.cwd / name).exists():
            if time.monotonic() >= deadline or (process is not None and process.poll() is not None):
                self.fail(f"cell did not create {name}")
            time.sleep(0.01)

    def wait_cell(self, code):
        deadline = time.monotonic() + 4
        while True:
            result = subprocess.run([str(self.binary), "--session", self.name, "exec", code],
                                    cwd=self.cwd, env=self.env, capture_output=True, text=True,
                                    timeout=5, check=False)
            if result.returncode == 0:
                return result.stdout.strip()
            if "busy" not in result.stderr.lower() or time.monotonic() >= deadline:
                self.fail(f"cell did not finish: {result.stderr}")
            time.sleep(0.01)

    @staticmethod
    def blocked(marker):
        return f"from pathlib import Path; import time; Path({marker!r}).write_text('ready'); time.sleep(30)"

    def test_sdk_timeout_stops_its_cell(self):
        self.enterContext(mock.patch.dict(os.environ, IRIPPYBOX_PYTHON=sys.executable))
        session = sdk.Session(name=self.name, cwd=self.cwd, binary=self.binary, timeout=5)
        session.execute("preserved = 42")
        session.timeout = 1.0
        with self.assertRaises(TimeoutError):
            session.execute(self.blocked("sdk-ready") + "; Path('sdk-late').write_text('bad')")
        self.assertTrue((self.cwd / "sdk-ready").exists())
        self.assertEqual(self.wait_cell("preserved"), "42")
        self.assertFalse((self.cwd / "sdk-late").exists())

    def test_cli_sigint_disconnect_stops_its_cell(self):
        self.cli("exec", "preserved = 42")
        process = subprocess.Popen([str(self.binary), "--session", self.name, "exec", self.blocked("cli-ready")],
                                   cwd=self.cwd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.wait_marker("cli-ready", process)
            if WINDOWS:
                # Python can send Ctrl-C only to all programs of a console.
                process.terminate()
            else:
                process.send_signal(signal.SIGINT)
            process.communicate(timeout=5)
            self.assertEqual(self.wait_cell("preserved"), "42")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

    def test_mcp_cancel_running_and_queued_without_replies(self):
        peer = self.peer()
        peer.call(11, self.blocked("mcp-ready"))
        self.wait_marker("mcp-ready", peer.process)
        peer.call(12, "from pathlib import Path; Path('queued-ran').write_text('bad')")
        peer.cancel(12)
        peer.cancel(11)
        peer.call(13, "print('after cancellation')")
        response = peer.wait_id(13)
        self.assertFalse(response["result"]["isError"], response)
        self.assertIn("after cancellation", response["result"]["content"][0]["text"])
        self.assertFalse((self.cwd / "queued-ran").exists())
        self.assertFalse({11, 12} & {message.get("id") for message in peer.messages}, peer.messages)

    @unittest.skipIf(WINDOWS, "the stand-in for Python is a script with an interpreter line")
    def test_cancel_before_python_dispatch_preserves_worker(self):
        wrapper = self.cwd / "python-wrapper"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys, time\n"
            "from pathlib import Path\n"
            "def interrupted(signum, frame):\n"
            "    Path('wrapper-interrupted').touch()\n"
            "signal.signal(signal.SIGINT, interrupted)\n"
            "Path('wrapper-ready').write_text(str(os.getpid()))\n"
            "while not Path('wrapper-release').exists():\n"
            "    time.sleep(0.001)\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o700)
        self.env["IRIPPYBOX_PYTHON"] = str(wrapper)
        peer = self.peer()
        peer.call(1, "from pathlib import Path; import time; "
                  "Path('cancelled-ran').touch(); time.sleep(30)")
        self.wait_marker("wrapper-ready", peer.process)
        peer.cancel(1)
        # Ping is answered after the server has synchronously cancelled the
        # call. Hold Python until then, even if the supervisor sends no signal.
        peer.send({"jsonrpc":"2.0", "id":"sync", "method":"ping"})
        peer.wait_id("sync")
        (self.cwd / "wrapper-release").touch()
        peer.call(2, "import os; print(os.getpid())")
        reply = peer.wait_id(2)["result"]
        self.assertFalse(reply["isError"], reply)
        self.assertFalse((self.cwd / "cancelled-ran").exists())
        self.assertFalse((self.cwd / "wrapper-interrupted").exists())
        worker_pid = (self.cwd / "wrapper-ready").read_text()
        self.assertEqual(reply["content"][0]["text"].strip(), worker_pid)
        self.assertNotIn(1, [message.get("id") for message in peer.messages])

    def test_unknown_mcp_cancel_does_not_interrupt_another_client(self):
        owner, other = self.peer(), self.peer()
        owner.call(77, "from pathlib import Path; import time; Path('owner-ready').write_text('ready')\nwhile not Path('release').exists(): time.sleep(0.01)\nprint('owner finished')")
        self.wait_marker("owner-ready", owner.process)
        other.cancel(77)
        other.send({"jsonrpc":"2.0", "id":88, "method":"ping"})
        other.wait_id(88)
        (self.cwd / "release").write_text("go")
        response = owner.wait_id(77)
        self.assertFalse(response["result"]["isError"], response)
        self.assertIn("owner finished", response["result"]["content"][0]["text"])

    def test_cancel_foreground_shell_preserves_python_and_background_job(self):
        peer = self.peer()
        peer.call("run", "value = 42\nother = bg('exec sleep 30')\nsh('touch shell-ready && exec sleep 30')")
        self.wait_marker("shell-ready", peer.process)
        peer.cancel("run")
        peer.call("after", "print(value, jobs()[0]['status'], jobs()[1]['status'])")
        reply = peer.wait_id("after")["result"]
        self.assertEqual(reply["content"][0]["text"].strip(), "42 running cancelled")

    @unittest.skipIf(WINDOWS, "Windows cannot hold signals back")
    def test_pending_interrupt_wakes_blocked_cell_without_losing_state(self):
        self.check_pending_interrupt(manual=False)

    @unittest.skipIf(WINDOWS, "Windows cannot hold signals back")
    def test_manual_interrupt_wakes_blocked_cell_and_returns_interrupted_reply(self):
        self.check_pending_interrupt(manual=True)

    def check_pending_interrupt(self, *, manual):
        # Hold SIGINT pending across a pipe read. Only a different caught
        # signal can put a byte in the pipe, even if it arrives before read.
        peer = self.peer()
        peer.call(1, """
import os, signal
from pathlib import Path
preserved, hits = 42, []
def on_interrupt(signum, frame):
    hits.append(signum)
    raise KeyboardInterrupt
signal.signal(signal.SIGINT, on_interrupt)
reader, writer = os.pipe()
os.set_blocking(writer, False)
old_fd = signal.set_wakeup_fd(writer)
previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
try:
    Path('armed').touch()
    wake = os.read(reader, 1)
finally:
    signal.set_wakeup_fd(old_fd)
    os.close(reader)
    os.close(writer)
    signal.pthread_sigmask(signal.SIG_SETMASK, previous)
""")
        self.wait_marker("armed", peer.process)
        if manual:
            self.cli("interrupt")
            stopped = peer.wait_id(1)["result"]
            self.assertTrue(stopped["isError"], stopped)
            self.assertIn("KeyboardInterrupt", stopped["content"][0]["text"])
        else:
            peer.cancel(1)
        peer.call(2, "print(preserved, len(hits), wake == bytes([signal.SIGURG]))")
        reply = peer.wait_id(2)["result"]
        self.assertFalse(reply["isError"], reply)
        self.assertEqual(reply["content"][0]["text"].strip(), "42 1 True")
        if not manual:
            self.assertNotIn(1, [message.get("id") for message in peer.messages])

    @unittest.skipIf(WINDOWS, "Windows has no SIGURG")
    def test_async_cleanup_respects_existing_signal_handler(self):
        peer = self.peer()
        peer.call(1, """
import asyncio, signal
from pathlib import Path
events = []
def urgent(signum, frame):
    events.append('urgent')
signal.signal(signal.SIGURG, urgent)
""")
        self.assertFalse(peer.wait_id(1)["result"]["isError"])
        peer.call(2, """
try:
    Path('async-ready').touch()
    await asyncio.Event().wait()
finally:
    # Run across the supervisor's wakeup deadline during cancellation.
    await asyncio.sleep(0.4)
    events.append('cleaned')
""")
        self.wait_marker("async-ready", peer.process)
        peer.cancel(2)
        peer.call(3, "await asyncio.sleep(0, result=events)")
        reply = peer.wait_id(3)["result"]
        self.assertFalse(reply["isError"], reply)
        self.assertEqual(reply["content"][0]["text"], "['cleaned']")
        self.assertNotIn(2, [message.get("id") for message in peer.messages])

    def test_abandoned_cell_ignoring_interrupt_does_not_block_queue(self):
        peer = self.peer()
        peer.call(1, "import signal; signal.signal(signal.SIGINT, signal.SIG_IGN); old = 1; "
                  + self.blocked("stubborn"))
        self.wait_marker("stubborn", peer.process)
        peer.cancel(1)
        peer.call(2, "'old' in globals()")
        reply = peer.wait_id(2)["result"]
        text = reply["content"][0]["text"]
        self.assertTrue(text.startswith("False\n"), text)
        self.assertIn("stopped by force, your variables are gone", text)

    @unittest.skipIf(WINDOWS, "no program leaves its job object on Windows")
    def test_cancel_does_not_wait_for_detached_pipe_holder(self):
        peer = self.peer()
        holder = """
import time
from pathlib import Path
Path('pipe-ready').touch()
deadline = time.monotonic() + 8
while not Path('release-pipe').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path('pipe-done').touch()
"""
        command = ("import subprocess, sys; "
                   f"subprocess.run([sys.executable, '-c', {holder!r}], start_new_session=True)")
        peer.call(1, f"import sys\nvalue = 42\nsh([sys.executable, '-c', {command!r}])")
        self.wait_marker("pipe-ready", peer.process)
        try:
            peer.cancel(1)
            peer.call(2, "value")
            reply = peer.wait_id(2)["result"]
            self.assertEqual(reply["content"][0]["text"], "42")
            self.assertFalse((self.cwd / "pipe-done").exists())
        finally:
            (self.cwd / "release-pipe").touch()
            self.wait_marker("pipe-done", peer.process)

    def test_helper_server_survives_python_interrupt(self):
        config = self.cwd / "servers.json"
        config.write_text(json.dumps({"mcpServers":{"helper":{"command":sys.executable,
                          "args":["-u", "-c", HELPER]}}}))
        self.env["IRIPPYBOX_MCP_CONFIG"] = str(config)
        get_pid = "result = await mcp.helper.pid()\nprint(result['content'][0]['text'])"
        pid = int(self.cli("exec", get_pid).stdout.strip())
        cell = subprocess.Popen([str(self.binary), "--session", self.name, "exec", "await mcp.helper.wait()"],
                                cwd=self.cwd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.wait_marker("helper-ready", cell)
            self.cli("interrupt")
            (self.cwd / "helper-release").write_text("go")
            cell.communicate(timeout=5)
            self.assertEqual(int(self.wait_cell(get_pid)), pid)
            if not WINDOWS:
                os.kill(pid, 0)
        finally:
            if cell.poll() is None:
                cell.kill()
                cell.communicate(timeout=2)

    def test_cancel_during_helper_startup_does_not_submit_tool(self):
        config = self.cwd / "servers.json"
        config.write_text(json.dumps({"mcpServers": {"helper": {
            "command": sys.executable, "args": ["-u", "-c", HELPER],
            "env": {"WAIT_FOR_INIT": "yes"},
        }}}))
        self.env["IRIPPYBOX_MCP_CONFIG"] = str(config)
        peer = self.peer()
        peer.call(1, "await mcp.helper.write()")
        self.wait_marker("initializing", peer.process)
        try:
            peer.cancel(1)
            peer.call(2, "6 * 7")
            self.assertEqual(peer.wait_id(2)["result"]["content"][0]["text"], "42")
        finally:
            (self.cwd / "allow-init").touch()
        peer.call(3, "await mcp.helper.pid()")
        self.assertFalse(peer.wait_id(3)["result"]["isError"])
        self.assertFalse((self.cwd / "unexpected-write").exists())


if __name__ == "__main__":
    unittest.main()
