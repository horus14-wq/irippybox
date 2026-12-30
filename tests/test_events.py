"""Poll and push share an ordered supervisor history across stdio clients."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid

from support import Lines


ROOT = Path(__file__).resolve().parents[1]
EVENTS = "io.modelcontextprotocol/events"
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"


class EventTests(unittest.TestCase):
    def setUp(self):
        binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.argv = [binary, "--session", uuid.uuid4().hex]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("IRIPPYBOX_")}
        self.addCleanup(self.cli, "stop", check=False)
        self.connect()

    def connect(self):
        self.process = subprocess.Popen([*self.argv, "mcp"], cwd=self.cwd, env=self.env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.lines = Lines(self.process.stdout)
        self.addCleanup(self.close, self.process, self.lines)

    @staticmethod
    def close(process, lines):
        process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        lines.close()

    def cli(self, *args, check=True):
        result = subprocess.run([*self.argv, "--json", *args], env=self.env, cwd=self.cwd,
                                capture_output=True, timeout=5, check=check)
        return json.loads(result.stdout) if check else None

    def send(self, method, request_id=1, **params):
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                           "io.modelcontextprotocol/clientCapabilities": {"extensions": {EVENTS: {}}}}
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        self.process.stdin.write(json.dumps(message).encode() + b"\n")

    def receive(self):
        line = self.lines.get(5)
        self.assertTrue(line, "no stdio response")
        return json.loads(line)

    def poll(self, **params):
        self.send("events/poll", name="job.started", **params)
        return self.receive()["result"]

    def test_private_watch_is_connection_local_revocable_and_deduplicated(self):
        def call(name, **args):
            self.send("tools/call", name=name, arguments=args)
            reply = self.receive()["result"]
            self.assertFalse(reply["isError"], reply)
            return reply["_meta"]["irippybox/details"] if name == "result" else reply["structuredContent"]

        job = self.cli("bg", "until test -e ready; do sleep 0.02; done")
        origin = self.process, self.lines
        self.assertTrue(call("result", id=job["id"], watch=True)["watching"])
        self.connect()
        self.assertTrue(call("result", id=job["id"], watch=True)["watching"])
        self.assertFalse(call("result", id=job["id"], watch=False)["watching"])
        (self.cwd / "ready").touch()
        deadline = time.monotonic() + 5
        while self.cli("result", str(job["id"]))["status"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertNotIn("completions", call("jobs"))
        self.process, self.lines = origin
        self.assertNotIn("completions", call("resume"))
        self.assertNotIn("completions", call("result", id=job["id"]))
        notice, = call("jobs")["completions"]
        self.assertEqual(notice, {"eventId": job["run_id"], "id": job["id"], "status": "completed"})
        self.assertNotIn("completions", call("result", id=job["id"], watch=True))
        self.connect()
        self.assertNotIn("completions", call("jobs"))
        self.assertEqual(call("result", id=job["id"], watch=True)["completions"], [notice])

    def test_replay_after_reconnect_filter_pagination_and_restart_gap(self):
        self.send("server/discover")
        self.assertIn(EVENTS, self.receive()["result"]["capabilities"]["extensions"])
        self.send("events/list")
        events = {item["name"]: item for item in self.receive()["result"]["events"]}
        self.assertEqual(set(events["job.started"]["delivery"]), {"poll", "push"})
        first = self.poll(cursor=None)
        self.assertEqual(first["events"], [])
        self.assertGreater(first["nextPollMs"], 0)
        self.close(self.process, self.lines)
        ids = [self.cli("bg", "true")["id"] for _ in range(2)]
        self.connect()
        page = self.poll(cursor=first["cursor"], maxEvents=1)
        self.assertTrue(page["hasMore"])
        event, = page["events"]
        self.assertIsNotNone(datetime.fromisoformat(event["timestamp"]).tzinfo)
        self.assertEqual(event["data"]["id"], ids[0])
        last = self.poll(cursor=page["cursor"])
        self.assertFalse(last["hasMore"])
        aged = self.poll(cursor=first["cursor"], maxAgeMs=0)
        self.assertTrue(aged["truncated"])
        self.assertEqual(aged["events"], [])
        self.assertFalse(self.poll(cursor=aged["cursor"])["truncated"])
        filtered = self.poll(cursor=first["cursor"], arguments={"id": ids[1]})
        self.assertEqual(filtered["events"], last["events"])
        self.assertEqual(filtered["events"][0]["data"]["id"], ids[1])
        self.cli("stop")
        self.assertTrue(self.poll(cursor=last["cursor"])["truncated"])

    def test_push_restarts_at_a_gap_without_acknowledging_replayed_events(self):
        self.cli("bg", "true")
        self.send("events/stream", "recover", name="job.started", cursor="old.1")
        active = self.receive()["params"]
        self.assertTrue(active["truncated"])
        event = self.receive()["params"]
        self.assertNotEqual(active["cursor"], event["cursor"])
        self.send("notifications/cancelled", None, requestId="recover")
        replay = self.poll(cursor=active["cursor"])
        self.assertEqual(replay["events"][0]["eventId"], event["eventId"])
        self.assertEqual(self.poll(cursor=event["cursor"])["events"], [])

    def test_watched_file_is_sampled_by_path_and_never_follows_links(self):
        def sample(path, cursor=None):
            self.send("events/poll", name="file.changed", arguments={"path": path}, cursor=cursor)
            return self.receive()

        initial = sample("log")["result"]["cursor"]
        (self.cwd / "log").write_text("private output")
        change = sample("log", initial)["result"]
        event, = change["events"]
        self.assertEqual(event["data"], {"path": "log", "change": "created"})
        self.assertEqual(sample("log", initial)["result"]["events"], [event])
        self.assertEqual(sample("log", change["cursor"])["result"]["events"], [])
        (self.cwd / "other").symlink_to("log")
        self.assertIn("error", sample("other"))
        self.assertIn("error", sample("../log"))

    def test_stream_multiplexes_heartbeats_events_and_control_messages(self):
        self.send("events/stream", "live", name="job.finished", heartbeatMs=500)
        active = self.receive()
        self.assertEqual(active["method"], "notifications/events/active")
        self.assertEqual(active["params"]["_meta"][SUBSCRIPTION], "live")
        self.assertEqual(self.receive()["method"], "notifications/events/heartbeat")
        job = self.cli("bg", "exit 2")
        for _ in range(8):
            message = self.receive()
            if message["method"] == "notifications/events/event":
                break
        self.assertEqual(message["params"]["data"]["id"], job["id"])
        self.assertEqual(message["params"]["data"]["status"], "failed")
        self.assertEqual(message["params"]["_meta"][SUBSCRIPTION], "live")
        self.send("notifications/cancelled", None, requestId="live")
        self.send("events/list", 5)
        self.assertEqual(self.receive()["id"], 5)
        self.assertIsNone(self.lines.get(0.7))


if __name__ == "__main__":
    unittest.main()
