import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


STUB = r'''
import json, os, socket, subprocess, sys
gate_method = os.environ.get("IRIPPYBOX_TEST_GATE_METHOD")
mode = os.environ.get("TEST_MCP_MODE", "legacy")
modern = mode == "modern"
task_mode = os.environ.get("TEST_MCP_TASKS")
tasks_extension = "io.modelcontextprotocol/tasks"
task_status = "working"
task_gets = 0
stream_requests = {}
journal = os.environ.get("TEST_MCP_JOURNAL")
if mode == "startup_failure":
    print("startup diagnostic", file=sys.stderr, flush=True)
    sys.exit(2)
def emit(response, notice=None):
    if os.environ.get("TEST_MCP_NO_CURSOR"):
        response.get("result", {}).pop("cursor", None)
        response.get("params", {}).pop("cursor", None)
    frames = [response] if notice is None else [response, notice]
    sys.stdout.write("".join(json.dumps(frame) + "\n" for frame in frames))
    sys.stdout.flush()
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if journal:
        with open(journal, "a") as log:
            log.write(json.dumps({"pid": os.getpid(), **request}) + "\n")
    if "id" not in request:
        if method == "notifications/cancelled":
            stream_id = request["params"]["requestId"]
            # The answer to a cancelled call can still arrive.
            stream_requests.pop(stream_id, None)
            emit({"jsonrpc": "2.0", "id": stream_id, "result": {"resultType": "complete"}})
        continue
    response = {"jsonrpc": "2.0", "id": request["id"]}
    client_caps = request.get("params", {}).get("_meta", {}).get("io.modelcontextprotocol/clientCapabilities", {})
    tasks_enabled = tasks_extension in client_caps.get("extensions", {})
    notice = None
    gated = method == gate_method
    if gated:
        gate_method = None
        with socket.socket(socket.AF_UNIX) as gate:
            gate.connect(os.environ["IRIPPYBOX_TEST_GATE_SOCKET"])
            gate.sendall(b"S")
            if gate.recv(1) != b"R":
                raise RuntimeError("test gate closed")
    if method == "server/discover":
        if mode == "silent":
            continue
        if mode == "exits":
            sys.exit(0)
        if mode == "unsupported":
            emit({**response, "error": {"code": -32022, "message": "unsupported",
                  "data": {"supported": ["2027-01-01"], "requested": "2026-07-28"}}})
            continue
        if mode == "malformed":
            emit({**response, "result": {"resultType": "complete", "supportedVersions": ["2026-07-28"]}})
            continue
        if not modern:
            emit({**response, "error": {"code": -32005, "message": "legacy discovery error"}})
            continue
        result = {
            "supportedVersions": ["2026-07-28", "2025-11-25"],
            "capabilities": {"tools": {"listChanged": True},
                             "extensions": {"io.modelcontextprotocol/events": {}}},
            "ttlMs": 1234, "cacheScope": "private",
        }
        if task_mode:
            result["capabilities"]["extensions"][tasks_extension] = {}
    elif method == "initialize":
        result = {"protocolVersion": os.environ.get("TEST_MCP_VERSION", "2024-11-05"),
                  "capabilities": {}, "serverInfo": {"name": "stub", "version": "1"}}
    elif method == "tools/list":
        more = request["params"].get("cursor")
        if more == "interrupted":
            raise RuntimeError("cancelled discovery requested another page")
        paginated = os.environ.get("TEST_MCP_PAGINATION")
        tool = os.environ.get("TEST_MCP_LAST_TOOL", "extra") if more else "echo"
        result = {"tools": [{"name": tool, "description": os.environ.get("TEST_MCP_DESCRIPTION", "Echo arguments"),
                             "inputSchema": {"type": "object"}}]}
        if task_mode == "catalogue" and more and tasks_enabled:
            result["tools"].append({"name": "defer", "description": "Deferred review",
                                    "inputSchema": {"type": "object"}})
        if modern:
            result.update(ttlMs=100 if more else 1000, cacheScope="private")
        if paginated and not more:
            result["nextCursor"] = "page-two"
        if gated:
            result["nextCursor"] = "interrupted"
    elif method == "tools/call":
        name = request["params"]["name"]
        if name == "stream_message":
            for stream_id, event_name in stream_requests.items():
                emit({"jsonrpc": "2.0", "method": "notifications/events/event",
                      "params": {"eventId": "statement", "name": event_name,
                                 "timestamp": "2026-12-22T12:00:00Z", "data": {"text": "streamed"},
                                 "cursor": "delivered",
                                 "_meta": {"io.modelcontextprotocol/subscriptionId": stream_id}}})
        if name == "irc_name" and os.environ.get("TEST_MCP_EVENTS"):
            result = {"resultType": "complete", "content": [{"type": "text", "text": "you are fixture"}]}
            emit({**response, "result": result})
            continue
        if name == "defer":
            if task_mode == "catalogue" and not tasks_enabled:
                emit({**response, "error": {"code": -32021, "message": "Tasks capability required"}})
                continue
            if task_mode == "crash":
                sys.exit(0)
            state = {"resultType": "task", "taskId": "durable-id", "status": task_status,
                     "createdAt": "2026-12-22T12:00:00Z", "lastUpdatedAt": "2026-12-22T12:00:00Z",
                     "ttlMs": 10000, "pollIntervalMs": 1}
            emit({**response, "result": state})
            continue
        if name == "crash":
            sys.exit(0)
        if name == "hang":
            continue
        if name == "stray":
            print("Listening on port 1234\n\n[info] ready", flush=True)
        if name == "child":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            request["params"]["arguments"] = {"pid": child.pid}
        if name == "diagnostic":
            sys.stderr.buffer.write(b"discard-this-marker\n" + b"x" * 400_000 + b"\nfinal diagnostic\n")
            sys.stderr.flush()
            # Keep stderr open in a descendant while the failed helper exits.
            subprocess.Popen(
                [sys.executable, "-c",
                 "import socket,sys; s=socket.socket(socket.AF_UNIX); s.settimeout(5); "
                 "s.connect(sys.argv[1]); s.sendall(b'S'); "
                 "assert s.recv(1)==b'R'; s.sendall(b'D')",
                 os.environ["TEST_MCP_STDERR_GATE"]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True,
            )
            sys.exit(2)
        if name == "change":
            notice = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        if name == "input":
            emit({**response, "result": {"resultType": "input_required", "inputRequests": {}}})
            continue
        result = {"content": [{"type": "text", "text": json.dumps(request["params"]["arguments"])}]}
    elif method == "tasks/get":
        task_gets += 1
        if task_status == "working":
            if task_mode == "input":
                task_status = "input_required"
            elif task_gets > 1 and task_mode != "slow":
                task_status = "completed"
        result = {"taskId": request["params"]["taskId"], "status": task_status,
                  "createdAt": "2026-12-22T12:00:00Z", "lastUpdatedAt": "2026-12-22T12:00:00Z",
                  "ttlMs": 10000, "pollIntervalMs": 1}
        if task_status == "completed":
            result["result"] = {"content": [{"type": "text", "text": "finished"}]}
        elif task_status == "input_required":
            result["inputRequests"] = {"reply": {"method": "elicitation/create", "params": {}}}
    elif method == "tasks/update":
        task_status = "completed"
        result = {}
    elif method == "tasks/cancel":
        task_status = "cancelled"
        result = {}
    elif method == "events/list":
        result = {"events": [{"name": name, "delivery": ["poll", "push"], "inputSchema": {"type": "object"},
                              "payloadSchema": {"type": "object"}}
                             for name in ("mairc.room", "mairc.pm")]}
    elif method == "events/poll":
        params = request["params"]
        cursor = params["cursor"]
        events = []
        result = {"events": events, "cursor": "ready", "truncated": False,
                  "hasMore": True, "nextPollMs": 0}
        def event(identifier, text):
            return {"eventId": identifier, "name": params["name"], "timestamp": "2026-12-22T12:00:00Z",
                    "data": {"from": "fixture", "text": text}}
        if cursor == "ready":
            events.extend([event("1", "unmatched"), event("2", "build-ready")])
            result["cursor"] = "more"
        elif cursor == "more":
            events.extend([event("2", "build-ready"), event("3", "third message")])
            result.update(cursor="later", hasMore=False)
        elif cursor == "expired":
            result.update(cursor="fresh", truncated=True, hasMore=False)
        elif cursor:
            result.update(cursor=cursor, hasMore=False)
    elif method == "events/stream":
        stream_id = request["id"]
        stream_requests[stream_id] = request["params"]["name"]
        meta = {"io.modelcontextprotocol/subscriptionId": stream_id}
        emit({"jsonrpc": "2.0", "method": "notifications/events/active",
              "params": {"cursor": "start", "truncated": False, "heartbeatMs": 200,
                         "_meta": meta}})
        emit({"jsonrpc": "2.0", "method": "notifications/events/heartbeat",
              "params": {"cursor": "quiet", "_meta": meta}})
        continue
    else:
        raise RuntimeError(method)
    if modern and method != "initialize":
        result["resultType"] = "complete"
    emit({**response, "result": result}, notice)
'''


def module():
    path = Path(__file__).resolve().parents[1] / "python" / "tools.py"
    spec = importlib.util.spec_from_file_location("irippy_tools", path)
    result = importlib.util.module_from_spec(spec)
    result.IRIPPYBOX_VERSION = "0.3.99-test"
    spec.loader.exec_module(result)
    return result


class MCPTests(unittest.TestCase):
    @contextmanager
    def configured(self, *, name="stub", **options):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "servers.json"
            journal = Path(temp) / "requests.jsonl"
            entry = {"command": sys.executable, "args": ["-u", "-c", STUB],
                     "env": {"TEST_MCP_JOURNAL": str(journal), **options}}
            config.write_text(json.dumps({"mcpServers": {name: entry}}))
            with patch.dict(os.environ, {"IRIPPYBOX_MCP_CONFIG": str(config)}):
                helpers = module()
                try:
                    yield helpers, config, journal
                finally:
                    helpers.mcp.close()

    def requests(self, journal):
        return [json.loads(line) for line in journal.read_text().splitlines()]

    def test_modern_discovery_capabilities_and_request_metadata(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, journal):
            client = helpers.mcp
            self.assertEqual(client.servers(), ["stub"])
            self.assertFalse(journal.exists())
            self.assertEqual(client.versions(), {"stub": "2026-07-28"})
            self.assertTrue(client.supports("stub", "tools"))
            self.assertTrue(client.supports("stub", "events"))
            self.assertFalse(client.supports("stub", "resources"))
            offered = client.capabilities("stub")
            offered["tools"].clear()
            self.assertTrue(client.capabilities("stub")["tools"]["listChanged"])

            self.assertEqual(client.help("stub.echo")["name"], "stub.echo")
            result = asyncio.run(client.call("stub.echo", value=42))
            self.assertEqual(json.loads(result["content"][0]["text"]), {"value": 42})
            requests = self.requests(journal)
            self.assertEqual([request["method"] for request in requests],
                             ["server/discover", "tools/list", "tools/call"])
            for request in requests:
                self.assertEqual(request["params"]["_meta"], {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "irippybox", "version": "0.3.99-test"},
                    "io.modelcontextprotocol/clientCapabilities": {},
                })

    def test_legacy_discovery_error_negotiates_each_legacy_version(self):
        for version in ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"):
            with self.subTest(version=version), self.configured(TEST_MCP_VERSION=version) as (helpers, _, journal):
                self.assertEqual(helpers.mcp.versions(), {"stub": version})
                self.assertEqual(helpers.mcp.search()[0]["name"], "stub.echo")
                requests = self.requests(journal)
                self.assertEqual([request["method"] for request in requests],
                                 ["server/discover", "initialize", "notifications/initialized", "tools/list"])
                self.assertEqual(requests[1]["params"]["protocolVersion"], "2025-11-25")
                self.assertEqual(requests[1]["params"]["clientInfo"]["version"], "0.3.99-test")
                self.assertNotIn("_meta", requests[-1]["params"])
                self.assertEqual(len({request["pid"] for request in requests}), 1)

    def test_silent_or_exited_probe_restarts_into_legacy(self):
        for mode in ("silent", "exits"):
            with self.subTest(mode=mode), self.configured(TEST_MCP_MODE=mode) as (helpers, _, journal):
                # Keep the default probe timeout. A shorter one can end the
                # probe before a slow stub has started and recorded it.
                self.assertEqual(helpers.mcp.versions(), {"stub": "2024-11-05"})
                # The initialized notification has no reply. Wait for a
                # subsequent response before inspecting the server's journal.
                self.assertEqual(helpers.mcp.search()[0]["name"], "stub.echo")
                probe, initialize, initialized, listing = self.requests(journal)
                self.assertEqual([probe["method"], initialize["method"], initialized["method"], listing["method"]],
                                 ["server/discover", "initialize", "notifications/initialized", "tools/list"])
                self.assertNotEqual(probe["pid"], initialize["pid"])
                self.assertEqual(initialize["pid"], listing["pid"])

    def test_modern_protocol_failures_do_not_fall_back(self):
        for mode, message in (("unsupported", "compatible modern version"), ("malformed", "invalid cache hints")):
            with self.subTest(mode=mode), self.configured(TEST_MCP_MODE=mode) as (helpers, _, journal):
                with self.assertRaisesRegex(RuntimeError, message):
                    helpers.mcp.versions()
                self.assertEqual([request["method"] for request in self.requests(journal)], ["server/discover"])
        with self.configured(TEST_MCP_VERSION="9999-01-01") as (helpers, _, journal):
            with self.assertRaisesRegex(RuntimeError, "unsupported legacy version"):
                helpers.mcp.versions()
            self.assertEqual([request["method"] for request in self.requests(journal)],
                             ["server/discover", "initialize"])

    def test_catalogue_is_private_and_expires_at_earliest_page(self):
        with self.configured(TEST_MCP_MODE="modern", TEST_MCP_PAGINATION="1") as (helpers, config, journal):
            client = helpers.mcp
            now = [0]
            with patch.object(helpers.time, "monotonic_ns", side_effect=lambda: now[0]):
                first = client.search()
                first[0]["inputSchema"].clear()
                now[0] = 99_000_000
                self.assertEqual(client.help("stub.echo")["inputSchema"], {"type": "object"})
                self.assertEqual(sum(request["method"] == "tools/list" for request in self.requests(journal)), 2)
                now[0] = 100_000_000
                self.assertEqual([tool["name"] for tool in client.search()], ["stub.echo", "stub.extra"])
                self.assertEqual(sum(request["method"] == "tools/list" for request in self.requests(journal)), 4)

                asyncio.run(client.call("stub.change"))
                self.assertEqual(len(client.search()), 2)
                self.assertEqual(sum(request["method"] == "tools/list" for request in self.requests(journal)), 6)

                prior = client._servers()["stub"]
                settings = json.loads(config.read_text())
                settings["mcpServers"]["stub"]["env"]["TEST_MCP_DESCRIPTION"] = "New configuration"
                config.write_text(json.dumps(settings))
                self.assertEqual(client.refresh(), ["stub"])
                self.assertIsNone(prior.process)
                self.assertIsNone(client._servers()["stub"].process)
                self.assertEqual(client.help("stub.echo")["description"], "New configuration")

    def test_tool_calls_are_never_replayed_on_transport_or_input_failure(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, journal):
            with self.assertRaisesRegex(RuntimeError, "requires additional input"):
                asyncio.run(helpers.mcp.call("stub.input"))
            with self.assertRaisesRegex(RuntimeError, "closed stdout"):
                asyncio.run(helpers.mcp.call("stub.crash"))
            asyncio.run(helpers.mcp.call("stub.echo"))
            calls = [request for request in self.requests(journal) if request["method"] == "tools/call"]
            self.assertEqual([request["params"]["name"] for request in calls], ["input", "crash", "echo"])
            self.assertEqual(calls[0]["pid"], calls[1]["pid"])
            self.assertNotEqual(calls[1]["pid"], calls[2]["pid"])

    def test_bad_arguments_are_refused_before_they_reach_the_server(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, journal):
            client = helpers.mcp
            asyncio.run(client.call("stub.echo"))
            process = client._servers()["stub"].process
            for value, error in ((object(), TypeError), (float("nan"), ValueError),
                                 ("\ud800", ValueError), ("x" * helpers._MAX_MESSAGE, ValueError)):
                with self.subTest(error=error), self.assertRaises(error):
                    asyncio.run(client.call("stub.echo", value=value))
            asyncio.run(client.call("stub.echo", value="fine"))
            self.assertIs(client._servers()["stub"].process, process)
            calls = [request for request in self.requests(journal) if request["method"] == "tools/call"]
            self.assertEqual(len(calls), 2)

    def test_a_timeout_keeps_the_server_and_can_be_changed(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, config, journal):
            client = helpers.mcp
            asyncio.run(client.call("stub.echo"))
            process = client._servers()["stub"].process
            with client.timeout(0.3), self.assertRaisesRegex(TimeoutError, "timed out") as failed:
                asyncio.run(client.call("stub.hang"))
            self.assertIn("mcp.timeout(seconds)", "\n".join(failed.exception.__notes__))
            asyncio.run(client.call("stub.echo"))
            self.assertIs(client._servers()["stub"].process, process)
            cancelled = [request for request in self.requests(journal)
                         if request["method"] == "notifications/cancelled"]
            self.assertEqual(len(cancelled), 1)

            settings = json.loads(config.read_text())
            settings["mcpServers"]["stub"]["timeout_seconds"] = 0.3
            config.write_text(json.dumps(settings))
            client.refresh()
            with self.assertRaises(TimeoutError):
                asyncio.run(client.call("stub.hang"))
            for wrong in (0, -1, "30", True, 1e9):
                settings["mcpServers"]["stub"]["timeout_seconds"] = wrong
                config.write_text(json.dumps(settings))
                with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "timeout_seconds"):
                    client.refresh()
            for wrong in (0, "30", None):
                with self.subTest(limit=wrong), self.assertRaises((TypeError, ValueError)):
                    with client.timeout(wrong):
                        self.fail("a wrong limit was accepted")

    def test_text_between_messages_is_skipped(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, _):
            result = asyncio.run(helpers.mcp.call("stub.stray", value=1))
            self.assertEqual(json.loads(result["content"][0]["text"]), {"value": 1})

    def test_a_server_ends_with_the_processes_it_started(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, _):
            result = asyncio.run(helpers.mcp.call("stub.child"))
            show = ["ps", "-o", "stat=", "-p", str(json.loads(result["content"][0]["text"])["pid"])]
            state = lambda: subprocess.run(show, capture_output=True, text=True).stdout.strip()
            self.assertNotIn(state()[:1], ("", "Z"))
            helpers.mcp.close()
            deadline = time.monotonic() + 5
            # A dead child can wait to be reaped.
            while state()[:1] not in ("", "Z"):
                self.assertLess(time.monotonic(), deadline, "the child still runs")
                time.sleep(0.02)

    def test_startup_failure_includes_helper_stderr(self):
        with self.configured(TEST_MCP_MODE="startup_failure") as (helpers, _, _):
            with self.assertRaises((RuntimeError, OSError)) as failed:
                helpers.mcp.versions()
            self.assertIn("startup diagnostic", "\n".join(failed.exception.__notes__))

    def test_stderr_tail_is_bounded_and_does_not_wait_for_descendants(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, config, _):
            gate = config.with_name("stderr.sock")
            settings = json.loads(config.read_text())
            settings["mcpServers"]["stub"]["env"]["TEST_MCP_STDERR_GATE"] = str(gate)
            config.write_text(json.dumps(settings))
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(gate))
                listener.listen()
                listener.settimeout(5)
                with self.assertRaisesRegex(RuntimeError, "closed stdout") as failed:
                    asyncio.run(helpers.mcp.call("stub.diagnostic"))
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(5)
                    self.assertEqual(peer.recv(1), b"S")
                    peer.sendall(b"R")
                    self.assertEqual(peer.recv(1), b"D")
            diagnostic = "\n".join(failed.exception.__notes__)
            self.assertIn("final diagnostic", diagnostic)
            self.assertNotIn("discard-this-marker", diagnostic)
            self.assertLessEqual(len(diagnostic), helpers._STDERR_LIMIT + len("MCP helper stderr\n"))

    def test_config_edits_and_path_changes_retire_previous_connections(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, config, journal):
            client = helpers.mcp
            self.assertEqual(client.help("stub.echo")["description"], "Echo arguments")
            original = client._servers()["stub"]
            settings = json.loads(config.read_text())
            settings["mcpServers"]["stub"]["env"]["TEST_MCP_DESCRIPTION"] = "Changed"
            config.write_text(json.dumps(settings))
            self.assertEqual(client.help("stub.echo")["description"], "Changed")
            self.assertIsNone(original.process)

            current = client._servers()["stub"]
            replacement = config.with_name("different.json")
            replacement.write_bytes(config.read_bytes())
            os.environ["IRIPPYBOX_MCP_CONFIG"] = str(replacement)
            self.assertEqual(client.servers(), ["stub"])
            self.assertIsNone(current.process)
            client.help("stub.echo")
            current = client._servers()["stub"]
            replacement.write_text('{"mcpServers":{}}')
            with self.assertRaises(KeyError):
                asyncio.run(client.call("stub.echo"))
            self.assertIsNone(current.process)
            self.assertFalse(any(item["method"] == "tools/call" for item in self.requests(journal)))

    def test_cancelling_tool_during_handshake_prevents_dispatch(self):
        for method, mode in (("server/discover", "modern"), ("initialize", "legacy"), ("tools/call", "modern")):
            with self.subTest(method=method), self.configured(TEST_MCP_MODE=mode) as (helpers, config, journal):
                path = config.with_name("gate.sock")
                settings = json.loads(config.read_text())
                settings["mcpServers"]["stub"]["env"].update(
                    IRIPPYBOX_TEST_GATE_METHOD=method, IRIPPYBOX_TEST_GATE_SOCKET=str(path)
                )
                config.write_text(json.dumps(settings))
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(str(path))
                    listener.listen()
                    listener.setblocking(False)

                    async def run():
                        loop = asyncio.get_running_loop()
                        pending = asyncio.create_task(helpers.mcp.call("stub.echo", name="cancelled"))
                        peer, _ = await asyncio.wait_for(loop.sock_accept(listener), 5)
                        with peer:
                            self.assertEqual(await asyncio.wait_for(loop.sock_recv(peer, 1), 5), b"S")
                            pending.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await pending
                            await loop.sock_sendall(peer, b"R")
                        await helpers.mcp.call("stub.echo", name="next")

                    asyncio.run(run())
                calls = [request["params"]["arguments"]["name"]
                         for request in self.requests(journal) if request["method"] == "tools/call"]
                self.assertEqual(calls, ["cancelled", "next"] if method == "tools/call" else ["next"])

    def test_catalogues_and_search_have_stable_name_order(self):
        with self.configured(TEST_MCP_MODE="modern", TEST_MCP_PAGINATION="1",
                             TEST_MCP_LAST_TOOL="alpha") as (helpers, config, _):
            entry = json.loads(config.read_text())["mcpServers"]["stub"]
            config.write_text(json.dumps({"mcpServers": {"z": entry, "a": entry}}))
            client = helpers.mcp
            self.assertEqual(client.servers(), ["a", "z"])
            self.assertEqual([tool["name"] for tool in client._servers()["a"].tools()],
                             ["a.alpha", "a.echo"])
            self.assertEqual([tool["name"] for tool in client.search()],
                             ["a.alpha", "a.echo", "z.alpha", "z.echo"])

    def test_interrupted_discovery_keeps_the_process_and_its_frames(self):
        for method in ("initialize", "tools/list"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "gate.sock"
                config = Path(temp) / "servers.json"
                config.write_text(json.dumps({"mcpServers": {"stub": {
                    "command": sys.executable,
                    "args": ["-u", "-c", STUB],
                    "env": {
                        "IRIPPYBOX_TEST_GATE_METHOD": method,
                        "IRIPPYBOX_TEST_GATE_SOCKET": str(path),
                    },
                }}}))
                with socket.socket(socket.AF_UNIX) as listener, patch.dict(
                    os.environ, {"IRIPPYBOX_MCP_CONFIG": str(config)}
                ):
                    listener.bind(str(path))
                    listener.listen()
                    listener.settimeout(5)
                    helpers = module()
                    helpers._TIMEOUT = 5
                    self.addCleanup(helpers.mcp.close)
                    client = helpers.mcp
                    server = client._servers()["stub"]
                    release = threading.Event()

                    def interrupt():
                        peer, _ = listener.accept()
                        with peer:
                            peer.settimeout(5)
                            self.assertEqual(peer.recv(1), b"S")
                            os.kill(os.getpid(), signal.SIGINT)
                            if not release.wait(5):
                                raise TimeoutError("interrupted call did not return")
                            peer.sendall(b"R")

                    with ThreadPoolExecutor(max_workers=1) as controller:
                        signal_sent = controller.submit(interrupt)
                        try:
                            with self.assertRaises(KeyboardInterrupt):
                                client.search()
                            process = server.process
                        finally:
                            release.set()
                        signal_sent.result(timeout=5)

                    self.assertEqual([tool["name"] for tool in client.search()], ["stub.echo"])
                    self.assertIs(server.process, process)
                    response = asyncio.run(client.call("stub.echo", value=42))
                    self.assertEqual(json.loads(response["content"][0]["text"]), {"value": 42})
                    self.assertIs(server.process, process)
                    client.close()

    def test_mairc_explicit_recipient_and_name_argument(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "servers.json"
            config.write_text(json.dumps({"mcpServers": {
                "mairc": {"command": sys.executable, "args": ["-u", "-c", STUB]}
            }}))
            with patch.dict(os.environ, {"IRIPPYBOX_MCP_CONFIG": str(config)}):
                helpers = module()
                try:
                    reply = asyncio.run(helpers.irc.name(name="example"))
                    self.assertEqual(json.loads(reply), {"name": "example"})
                    with self.assertRaises(ValueError):
                        asyncio.run(helpers.irc.send("hello", to=" "))
                    sent = asyncio.run(helpers.irc.send("hello", to="#test"))
                    self.assertEqual(json.loads(sent), {"text": "hello", "to": "#test"})
                finally:
                    helpers.mcp.close()

    def test_modern_task_can_resume_and_retrieve_output_without_replay(self):
        with self.configured(TEST_MCP_MODE="modern", TEST_MCP_TASKS="yes") as (helpers, _, journal):
            async def run():
                client = helpers.mcp
                handle = await client.start_task("stub.defer")
                self.assertEqual(handle.id, "durable-id")
                self.assertEqual((await handle.status())["status"], "working")
                client.refresh()
                resumed = client.task("stub", handle.id)
                self.assertEqual((await resumed)["content"][0]["text"], "finished")

            asyncio.run(run())
            requests = self.requests(journal)
            calls = [item for item in requests if item["method"] == "tools/call"]
            self.assertEqual(len(calls), 1)
            for item in calls + [item for item in requests if item["method"] == "tasks/get"]:
                capabilities = item["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
                self.assertEqual(capabilities, {"extensions": {"io.modelcontextprotocol/tasks": {}}})

    def test_tasks_catalogue_discovery_does_not_opt_ordinary_calls_into_tasks(self):
        with self.configured(
            TEST_MCP_MODE="modern", TEST_MCP_TASKS="catalogue", TEST_MCP_PAGINATION="yes",
        ) as (helpers, _, journal):
            client = helpers.mcp
            self.assertEqual(client.help("stub.defer")["description"], "Deferred review")
            self.assertEqual([tool["name"] for tool in client.search("Deferred review")], ["stub.defer"])
            with self.assertRaisesRegex(RuntimeError, "Tasks capability required"):
                asyncio.run(client.call("stub.defer"))
            handle = asyncio.run(client.start_task("stub.defer"))
            self.assertEqual(handle.id, "durable-id")

            requests = self.requests(journal)
            key = "io.modelcontextprotocol/clientCapabilities"
            tasks = {"extensions": {"io.modelcontextprotocol/tasks": {}}}
            self.assertEqual(requests[0]["params"]["_meta"][key], {})
            lists = [item for item in requests if item["method"] == "tools/list"]
            self.assertIn("page-two", [item["params"].get("cursor") for item in lists])
            for item in lists:
                self.assertEqual(item["params"]["_meta"][key], tasks)
            calls = [item for item in requests if item["method"] == "tools/call"]
            self.assertEqual([item["params"]["_meta"][key] for item in calls], [{}, tasks])

    def test_task_input_and_cancellation_are_explicit(self):
        with self.configured(TEST_MCP_MODE="modern", TEST_MCP_TASKS="input") as (helpers, _, journal):
            async def run():
                handle = await helpers.mcp.start_task("stub.defer")
                state = await handle.finished()
                self.assertEqual(state["status"], "input_required")
                self.assertIn("reply", state["inputRequests"])
                await handle.update({"reply": {"result": {"action": "decline"}}})
                self.assertEqual((await handle.finished())["status"], "completed")
                await handle.cancel()
                self.assertEqual((await handle.status())["status"], "cancelled")

            asyncio.run(run())
            self.assertEqual([item["method"] for item in self.requests(journal)].count("tools/call"), 1)

    def test_task_opt_in_fails_cleanly_on_legacy_or_dropped_start(self):
        for mode in ("legacy", "modern"):
            with self.subTest(mode=mode), self.configured(
                TEST_MCP_MODE=mode, TEST_MCP_TASKS="crash",
            ) as (helpers, _, journal):
                with self.assertRaises(RuntimeError):
                    asyncio.run(helpers.mcp.start_task("stub.defer"))
                calls = [item for item in self.requests(journal) if item["method"] == "tools/call"]
                self.assertEqual(len(calls), int(mode == "modern"))

    def test_event_paging_replays_cursor_deduplicates_and_surfaces_gap(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, journal):
            async def run():
                client = helpers.mcp
                catalog = await client.events("stub")
                self.assertEqual([event["name"] for event in catalog], ["mairc.pm", "mairc.room"])
                stream = client.subscribe("stub", "mairc.pm")
                self.assertEqual((await stream.poll())["cursor"], "ready")
                self.assertEqual((await stream.next())["eventId"], "1")
                self.assertEqual(stream.cursor, "ready")
                self.assertEqual((await stream.next())["eventId"], "2")
                self.assertEqual(stream.cursor, "more")
                self.assertEqual((await stream.next())["eventId"], "3")
                self.assertEqual(stream.cursor, "later")

                gap = client.subscribe("stub", "mairc.pm", cursor="expired")
                self.assertEqual(await gap.next(), {"type": "gap", "name": "mairc.pm", "cursor": "fresh"})
                self.assertEqual(gap.cursor, "fresh")
                client.refresh()
                resumed = client.subscribe("stub", "mairc.pm", cursor=stream.cursor)
                self.assertEqual((await resumed.poll())["cursor"], "later")

            asyncio.run(run())
            polls = [item for item in self.requests(journal) if item["method"] == "events/poll"]
            self.assertEqual([item["params"]["cursor"] for item in polls],
                             [None, "ready", "more", "expired", "later"])
            for item in polls:
                caps = item["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
                self.assertEqual(caps, {"extensions": {"io.modelcontextprotocol/events": {}}})

    def test_mairc_wait_preserves_unmatched_and_unread_chat(self):
        with self.configured(name="mairc", TEST_MCP_MODE="modern", TEST_MCP_EVENTS="yes") as (
            helpers, _, journal,
        ):
            async def run():
                with self.assertRaisesRegex(RuntimeError, "Confirm your mairc identity"):
                    await helpers.irc.private_message()
                await helpers.irc.name()
                event = await helpers.irc.wait_for("build-ready", sender="fixture", timeout=2)
                self.assertEqual(event["eventId"], "2")
                self.assertEqual((await helpers.irc.private_message())["eventId"], "1")
                self.assertEqual((await helpers.irc.private_message())["eventId"], "3")
                with self.assertRaises(TimeoutError):
                    await helpers.irc.private_message(timeout=0.02)

            asyncio.run(run())
            requests = self.requests(journal)
            self.assertEqual({item["pid"] for item in requests}, {requests[0]["pid"]})
            self.assertEqual([item["params"]["name"] for item in requests if item["method"] == "tools/call"],
                             ["irc_name"])

    def test_same_subscription_filters_share_one_poll_and_preserve_unmatched(self):
        with self.configured(name="mairc", TEST_MCP_MODE="modern", TEST_MCP_EVENTS="yes") as (
            helpers, _, journal,
        ):
            async def run():
                await helpers.irc.name()
                winner = await helpers.wait_any(
                    helpers.irc.wait_for("not-available"),
                    helpers.irc.wait_for("build-ready"), timeout=2,
                )
                self.assertEqual(winner["eventId"], "2")
                self.assertEqual((await helpers.irc.private_message(timeout=1))["eventId"], "1")
                self.assertEqual((await helpers.irc.private_message(timeout=1))["eventId"], "3")

            asyncio.run(run())
            cursors = [req["params"]["cursor"] for req in self.requests(journal)
                       if req["method"] == "events/poll"]
            self.assertEqual(cursors[:2], [None, "ready"])

    def test_omitted_cursors_and_concurrent_waiters_on_one_push_stream(self):
        with self.configured(TEST_MCP_MODE="modern", TEST_MCP_NO_CURSOR="yes") as (helpers, _, journal):
            async def run():
                client = helpers.mcp
                poll = client.subscribe("stub", "mairc.pm", cursor="ready")
                page = await poll.poll()
                self.assertIsNone(page["cursor"])
                self.assertEqual([event["eventId"] for event in page["events"]], ["1", "2"])
                sub = client.subscribe("stub", "mairc.pm", delivery="push")
                unmatched = asyncio.create_task(sub.next(lambda event: event["eventId"] == "other"))
                matched = asyncio.create_task(sub.next(lambda event: event["eventId"] == "statement"))
                async with asyncio.timeout(2):
                    while not any(req["method"] == "events/stream" for req in self.requests(journal)):
                        await asyncio.sleep(0.01)
                    await client.call("stub.stream_message")
                    self.assertEqual((await matched)["eventId"], "statement")
                self.assertIsNone(sub.cursor)
                self.assertFalse(unmatched.done())
                self.assertNotIn("notifications/cancelled", [req["method"] for req in self.requests(journal)])
                unmatched.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await unmatched
                await client.call("stub.echo")

            asyncio.run(run())
            methods = [req["method"] for req in self.requests(journal)]
            self.assertEqual(methods.count("events/stream"), 1)
            self.assertEqual(methods.count("notifications/cancelled"), 1)

    def test_mairc_missing_configuration_explains_host_fallback(self):
        with self.configured() as (helpers, _, journal):
            with self.assertRaisesRegex(RuntimeError, "No downstream mairc configured"):
                asyncio.run(helpers.irc.name())
            self.assertFalse(journal.exists())

    def test_handoff_requires_confirmed_identity_and_one_private_recipient(self):
        with self.configured(name="mairc", TEST_MCP_MODE="modern", TEST_MCP_EVENTS="yes") as (
            helpers, _, journal,
        ):
            valid = {"to": "helper", "summary": "Review the test", "ref": "r_123", "corr": "test-42",
                     "message_id": "stable-1"}

            async def run():
                with self.assertRaisesRegex(RuntimeError, "Confirm your mairc identity"):
                    await helpers.irc.handoff(**valid)
                with self.assertRaisesRegex(RuntimeError, "Confirm your mairc identity"):
                    await helpers.irc.send_private("hello", to="helper")
                self.assertFalse(journal.exists())
                await helpers.irc.name()
                for name in (None, "", " ", "#all", "one,two", "Room", "a", "agent@host", "Dana\n"):
                    with self.assertRaises(ValueError):
                        await helpers.irc.send_private("hello", to=name)
                with self.assertRaises(ValueError):
                    await helpers.irc.send("hello", to=" , , ")
                self.assertEqual(json.loads(await helpers.irc.send_private("hello", to="Dana_1")),
                                 {"text": "hello", "to": "Dana_1"})
                for override in ({"to": "#all"}, {"to": "one,two"}, {"ref": "x | y"},
                                 {"summary": "new\nline"}, {"corr": "a b"}):
                    with self.assertRaises(ValueError):
                        await helpers.irc.handoff(**(valid | override))
                reply = json.loads(await helpers.irc.handoff(**valid))
                self.assertEqual(reply, {
                    "to": "helper",
                    "text": "v=1 kind=handoff id=stable-1 corr=test-42 ref=r_123 | Review the test",
                })
                await helpers.mcp.call("mairc.irc_name", name="someone")
                with self.assertRaisesRegex(RuntimeError, "Confirm your mairc identity"):
                    await helpers.irc.handoff(**valid)
                with self.assertRaisesRegex(RuntimeError, "Confirm your mairc identity"):
                    await helpers.irc.private_message()

            asyncio.run(run())
            sends = [item for item in self.requests(journal)
                     if item["params"].get("name") == "irc_send"]
            self.assertEqual(len(sends), 2)

    def test_racing_ready_subscriptions_preserves_the_other_event(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, _):
            async def run():
                first = helpers.mcp.subscribe("stub", "mairc.pm", cursor="ready")
                second = helpers.mcp.subscribe("stub", "mairc.room", cursor="ready")
                # Leave one already-buffered occurrence in both subscriptions.
                await first.next()
                await second.next()
                winner = await helpers.wait_any(first.next(), second.next(), timeout=1)
                self.assertEqual(winner["name"], "mairc.pm")
                self.assertEqual((await second.next())["eventId"], "2")

            asyncio.run(run())

    def test_stream_multiplexes_calls_advances_heartbeat_and_cancels(self):
        with self.configured(TEST_MCP_MODE="modern") as (helpers, _, journal):
            async def wait_until(predicate):
                async with asyncio.timeout(2):
                    while not predicate():
                        await asyncio.sleep(0.01)

            async def run():
                client = helpers.mcp
                subscription = client.subscribe("stub", "mairc.pm", delivery="push")
                pending = asyncio.create_task(subscription.next())
                await wait_until(lambda: subscription.cursor == "quiet")
                reply = await client.call("stub.stream_message", value=41)
                self.assertEqual(json.loads(reply["content"][0]["text"]), {"value": 41})
                self.assertEqual((await pending)["eventId"], "statement")
                self.assertEqual(subscription.cursor, "delivered")

                pending = asyncio.create_task(subscription.next())
                await wait_until(lambda: sum(item["method"] == "events/stream"
                                             for item in self.requests(journal)) == 2)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                reply = await client.call("stub.echo", value=42)
                self.assertEqual(json.loads(reply["content"][0]["text"]), {"value": 42})

            asyncio.run(run())
            requests = self.requests(journal)
            opens = [item for item in requests if item["method"] == "events/stream"]
            closes = [item for item in requests if item["method"] == "notifications/cancelled"]
            self.assertEqual([item["params"]["cursor"] for item in opens], [None, "delivered"])
            self.assertEqual([item["params"]["requestId"] for item in closes], [item["id"] for item in opens])
            self.assertEqual({item["pid"] for item in requests}, {requests[0]["pid"]})

    def test_file_watch_composes_with_a_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "watched"
            helpers = module()
            try:
                initial = helpers.watch.file(path)
                path.write_text("created after registering")
                result = asyncio.run(helpers.wait_any(initial, asyncio.sleep(60), timeout=1))
                self.assertEqual(result, {"type": "file", "path": str(path), "change": "created"})
                with self.assertRaises(TimeoutError):
                    asyncio.run(helpers.wait_any(helpers.watch.file(path), timeout=0.01))
            finally:
                helpers.mcp.close()

    def test_lazy_explicit_configuration_discovery_and_concurrent_calls(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "servers.json"
            entry = {"command": sys.executable, "args": ["-u", "-c", STUB]}
            config.write_text(json.dumps({"mcpServers": {"one": entry, "two": entry}}))
            with patch.dict(os.environ, {"IRIPPYBOX_MCP_CONFIG": str(config)}):
                client = module().mcp
                try:
                    servers = client._servers()
                    self.assertTrue(all(s.process is None for s in servers.values()))
                    self.assertEqual([t["name"] for t in client.search("echo")], ["one.echo", "two.echo"])
                    self.assertEqual(client.help("one.echo")["inputSchema"], {"type": "object"})

                    async def run():
                        return await asyncio.gather(client.call("one.echo", value=1),
                                                    client.two.echo(value=2))

                    first, second = asyncio.run(run())
                    self.assertEqual(json.loads(first["content"][0]["text"]), {"value": 1})
                    self.assertEqual(json.loads(second["content"][0]["text"]), {"value": 2})
                finally:
                    client.close()
                self.assertTrue(all(s.process is None for s in servers.values()))

    def test_no_config_starts_no_servers(self):
        with patch.dict(os.environ, {}, clear=True):
            client = module().mcp
            try:
                self.assertEqual(client.search(""), [])
                with self.assertRaises(KeyError):
                    asyncio.run(client.call("missing.tool"))
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
