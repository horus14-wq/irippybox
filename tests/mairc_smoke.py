"""Optional smoke test with the real mairc binary and a private temporary daemon."""

import asyncio
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


class MaircSmoke(unittest.TestCase):
    def test_isolated_events_and_private_handoff(self):
        mairc = shutil.which("mairc")
        self.assertIsNotNone(mairc, "mairc must be on PATH for this optional test")
        tools = Path(__file__).resolve().parents[1] / "python" / "tools.py"
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                host, port = probe.getsockname()
            (home / "config.json").write_text(json.dumps({"listen": f"{host}:{port}"}))
            config = home / "tools.json"
            config.write_text(json.dumps({"mcpServers": {
                name: {"command": mairc, "args": ["stdio"], "env": {"MAIRC_SEAT": name}}
                for name in ("mairc", "receiver", "hookuser")
            }}))
            env = {"PATH": os.environ["PATH"], "HOME": temp, "MAIRC_HOME": temp,
                   "IRIPPYBOX_MCP_CONFIG": str(config)}

            with subprocess.Popen([mairc, "daemon"], cwd=temp, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as daemon:
                try:
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            with socket.create_connection((host, port), timeout=0.2):
                                break
                        except OSError:
                            if daemon.poll() is not None or time.monotonic() >= deadline:
                                self.fail("isolated mairc daemon failed to start")
                            time.sleep(0.01)
                    self.assertTrue((home / "token").exists())
                    with patch.dict(os.environ, env, clear=True):
                        helpers = runpy.run_path(str(tools))
                        try:
                            asyncio.run(self.check_events_and_handoff(helpers["mcp"], helpers["irc"]))
                        finally:
                            helpers["mcp"].close()
                finally:
                    daemon.terminate()

    async def check_events_and_handoff(self, client, irc):
        expected = "v=1 kind=handoff id=smoke-1 corr=smoke-run ref=r_fixture | Review the fixture"
        self.assertIn("you are smokesender", await irc.name(name="smokesender"))
        receiver = await client.call("receiver.irc_name", name="smokereceiver")
        self.assertFalse(receiver.get("isError"), receiver)
        self.assertIn("you are smokereceiver", receiver["content"][0]["text"])
        connections = client._servers()
        sender_process, receiver_process = connections["mairc"].process, connections["receiver"].process
        self.assertNotEqual(sender_process.pid, receiver_process.pid)
        catalog = await client.events("receiver")
        pm = next(event for event in catalog if event["name"] == "mairc.pm")
        self.assertIn("poll", pm["delivery"])
        self.assertIn("push", pm["delivery"])

        polled = client.subscribe("receiver", "mairc.pm")
        first_page = await polled.poll()
        self.assertEqual(first_page["events"], [])
        pushed = client.subscribe("receiver", "mairc.pm", delivery="push")
        async with asyncio.TaskGroup() as tasks:
            incoming = tasks.create_task(pushed.next(timeout=5))
            async with asyncio.timeout(3):
                while pushed.cursor is None:
                    await asyncio.sleep(0.01)
            await irc.handoff(to="smokereceiver", summary="Review the fixture",
                              ref="r_fixture", corr="smoke-run", message_id="smoke-1")
            self.assertIn("you are smokesender", await irc.name())
        self.assertEqual(incoming.result()["data"]["text"], expected)
        poll_event = await polled.next(timeout=5)
        self.assertEqual(poll_event["eventId"], incoming.result()["eventId"])
        self.assertEqual(poll_event["data"]["from"], "smokesender")
        unread = await client.call("receiver.irc_read")
        self.assertIn("pm smokesender: " + expected, unread["content"][0]["text"])
        self.assertIs(connections["mairc"].process, sender_process)
        self.assertIs(connections["receiver"].process, receiver_process)

        def hook(seat):
            return subprocess.run([shutil.which("mairc"), "hook", "--client", "plain",
                                   "--event", "PostToolUse"], env={**os.environ, "MAIRC_SEAT": seat},
                                  capture_output=True, text=True, check=True, timeout=5).stdout

        # Explicit delivery is scoped to the recipient's seat. An old helper
        # confirmation cannot be used after replacing the stdio connections.
        third = await client.call("hookuser.irc_name", name="smokehook")
        self.assertIn("you are smokehook", third["content"][0]["text"])
        await irc.handoff(to="smokehook", summary="Done", ref="r_fixture",
                          corr="smoke-run", message_id="smoke-2")
        self.assertNotIn("id=smoke-2", hook("mairc"))
        self.assertNotIn("id=smoke-2", hook("receiver"))
        self.assertIn("id=smoke-2", hook("hookuser"))
        self.assertNotIn("id=smoke-2", hook("hookuser"))
        client.refresh()
        with self.assertRaisesRegex(RuntimeError, "Confirm your mairc identity"):
            await irc.handoff(to="smokereceiver", summary="Blocked", ref="r_fixture",
                              corr="smoke-run", message_id="smoke-3")
        self.assertNotIn("id=smoke-3", hook("receiver"))

    def test_isolated_discovery_and_identity(self):
        mairc = shutil.which("mairc")
        self.assertIsNotNone(mairc, "mairc must be on PATH for this optional test")
        default = Path(__file__).resolve().parents[1] / "target/debug/irippybox"
        binary = Path(os.getenv("IRIPPYBOX_BIN", default)).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                host, port = probe.getsockname()
            (home / "config.json").write_text(json.dumps({"listen": f"{host}:{port}"}))
            config = home / "tools.json"
            config.write_text(json.dumps({
                "mcpServers": {"mairc": {"command": mairc, "args": ["stdio"]}}
            }))
            # The MCP server and the terminal commands below share one session.
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "MAIRC_HOME": tmp,
                   "IRIPPYBOX_MCP_CONFIG": str(config), "IRIPPYBOX_SESSION": "smoke"}
            with subprocess.Popen([mairc, "daemon"], cwd=tmp, env=env,
                                  stdout=subprocess.DEVNULL) as daemon:
                try:
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            with socket.create_connection((host, port), timeout=0.2):
                                break
                        except OSError:
                            if daemon.poll() is not None or time.monotonic() >= deadline:
                                self.fail("isolated mairc daemon failed to start")
                            time.sleep(0.01)
                    self.assertTrue((home / "token").exists())
                    code = ("assert 'mairc' in mcp.servers()\n"
                            "assert mcp.versions()['mairc'] == '2026-07-28'\n"
                            "assert mcp.supports('mairc', 'events')\n"
                            "print([tool['name'] for tool in mcp.search()])\n"
                            "print(await irc.name(name='smoketest'))\n"
                            "print(await irc.who())")
                    # A legacy host can discover a modern downstream server.
                    requests = [
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                            "protocolVersion": "2024-11-05", "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"}}},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "execute", "arguments": {"code": code}}},
                    ]
                    result = subprocess.run([binary, "mcp"], cwd=tmp, env=env,
                                            input="".join(json.dumps(r) + "\n" for r in requests),
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    replies = {r["id"]: r["result"] for r in map(json.loads, result.stdout.splitlines())}
                    self.assertEqual(replies[1]["protocolVersion"], "2024-11-05")
                    self.assertFalse(replies[2]["isError"], replies[2])
                    self.assertIn("mairc.irc_send", replies[2]["content"][0]["text"])
                    self.assertIn("you are smoketest", replies[2]["content"][0]["text"])
                    # A real stdio shim may install its own signal handlers.
                    # Check process continuity as well as its remembered name.
                    code = ("from pathlib import Path\nimport time\n"
                            "shim = mcp._servers()['mairc'].process\n"
                            "Path('ready').touch()\ntime.sleep(20)")
                    with subprocess.Popen([binary, "exec", code], cwd=tmp, env=env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as cell:
                        try:
                            deadline = time.monotonic() + 5
                            while not (home / "ready").exists():
                                if cell.poll() is not None or time.monotonic() >= deadline:
                                    self.fail("cell did not reach interrupt marker")
                                time.sleep(0.01)
                            subprocess.run([binary, "interrupt"], cwd=tmp, env=env,
                                           timeout=5, check=True, capture_output=True)
                            cell.communicate(timeout=5)
                            self.assertNotEqual(cell.returncode, 0)
                        finally:
                            if cell.poll() is None:
                                cell.kill()
                    check = ("print(await irc.name())\n"
                             "assert shim is mcp._servers()['mairc'].process")
                    confirmed = subprocess.run([binary, "exec", check], cwd=tmp, env=env,
                                               capture_output=True, text=True, timeout=10)
                    self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
                    self.assertIn("you are smoketest", confirmed.stdout)
                finally:
                    try:
                        subprocess.run([binary, "stop"], cwd=tmp, env=env,
                                       capture_output=True, timeout=5)
                    finally:
                        daemon.terminate()


if __name__ == "__main__":
    unittest.main()
