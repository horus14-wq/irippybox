"""Black-box coverage for cancellation and session reuse."""

import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("irippybox_cancel_sdk", ROOT / "python/irippybox.py")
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
        self.buffer = b""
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
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise AssertionError(f"no response for {request_id}; received {self.messages}")
            data = os.read(self.process.stdout.fileno(), 65536)
            if not data:
                raise AssertionError(f"MCP process exited; received {self.messages}")
            self.buffer += data
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                self.messages.append(json.loads(line))

    def close(self):
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)
        if self.process.stdout:
            self.process.stdout.close()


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

    def test_abandoned_cell_ignoring_interrupt_does_not_block_queue(self):
        peer = self.peer()
        peer.call(1, "import signal; signal.signal(signal.SIGINT, signal.SIG_IGN); old = 1; "
                  + self.blocked("stubborn"))
        self.wait_marker("stubborn", peer.process)
        peer.cancel(1)
        peer.call(2, "'old' in globals()")
        reply = peer.wait_id(2)["result"]
        self.assertEqual(reply["content"][0]["text"], "False")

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
