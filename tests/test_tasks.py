"""Durable MCP Tasks over real stdio connections and a shared supervisor."""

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
TASKS = "io.modelcontextprotocol/tasks"
CAPS = "io.modelcontextprotocol/clientCapabilities"
VERSION = "io.modelcontextprotocol/protocolVersion"


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.session = uuid.uuid4().hex
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("IRIPPYBOX_")}
        self.env["IRIPPYBOX_STATE_DIR"] = str(self.cwd / "state")
        self.addCleanup(self.stop)

    def stop(self):
        subprocess.run([self.binary, "--session", self.session, "stop"], env=self.env, cwd=self.cwd,
                       timeout=5, capture_output=True, check=False)

    def rpc(self, method, *, opt_in=True, capabilities=None, **fields):
        caps = capabilities or ({"extensions": {TASKS: {}}} if opt_in else {})
        request = {"jsonrpc": "2.0", "id": 1, "method": method,
                   "params": {"_meta": {VERSION: "2026-07-28", CAPS: caps}, **fields}}
        reply = subprocess.run([self.binary, "--session", self.session, "mcp"],
                               cwd=self.cwd, env=self.env, text=True, capture_output=True,
                               input=json.dumps(request) + "\n", timeout=10, check=True)
        return json.loads(reply.stdout)

    def launch(self, command):
        reply = self.rpc("tools/call", name="run_task", arguments={"command": command})
        result = reply["result"]
        self.assertEqual(result["resultType"], "task", reply)
        self.assertGreater(result["pollIntervalMs"], 0)
        self.assertIsNotNone(datetime.fromisoformat(result["createdAt"]).tzinfo)
        return result["taskId"]

    def terminal(self, handle):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            task = self.rpc("tasks/get", taskId=handle)["result"]
            self.assertEqual(task["resultType"], "complete")
            self.assertEqual(task["taskId"], handle)
            if task["status"] != "working":
                self.assertGreater(task["ttlMs"], 0)
                return task
            time.sleep(task["pollIntervalMs"] / 1000)
        self.fail("task did not finish")

    def test_storage_and_per_request_capability_are_required(self):
        args = {"name": "run_task", "arguments": {"command": "touch unexpected"}}
        self.assertIn(TASKS, self.rpc("server/discover")["result"]["capabilities"]["extensions"])
        error = self.rpc("tools/call", opt_in=False, **args)["error"]
        self.assertEqual(error["code"], -32021)
        self.assertIn(TASKS, error["data"]["requiredCapabilities"]["extensions"])
        del self.env["IRIPPYBOX_STATE_DIR"]
        self.assertNotIn(TASKS, self.rpc("server/discover")["result"]["capabilities"]["extensions"])
        self.assertIn("error", self.rpc("tools/call", **args))
        self.assertFalse((self.cwd / "unexpected").exists())

    def test_nonzero_exit_is_a_completed_tool_error_and_survives_restart(self):
        handle = self.launch("echo once >> runs; echo diagnostic >&2; exit 7")
        task = self.terminal(handle)
        self.assertEqual(task["status"], "completed")
        self.assertTrue(task["result"]["isError"])
        self.assertEqual(task["result"]["structuredContent"]["returncode"], 7)
        self.assertIn("diagnostic", json.dumps(task["result"]))
        self.stop()
        restored = self.terminal(handle)
        self.assertEqual(restored["lastUpdatedAt"], task["lastUpdatedAt"])
        self.assertEqual(restored["result"], task["result"])
        self.assertEqual((self.cwd / "runs").read_text(), "once\n")

    def test_verify_distinguishes_command_exit_from_check_verdict(self):
        recipes = self.cwd / ".irippybox/recipes"
        recipes.mkdir(parents=True)
        for observation, verdict in (("skip two", "incomplete"), ("", "incomplete"),
                                     ("fail two", "failed"), ("ok two", "passed")):
            with self.subTest(observation=observation):
                (recipes / "smoke.json").write_text(json.dumps({
                    "command": f"printf 'ok one\\n{observation}\\n'",
                    "expected_checks": ["one", "two"],
                }))
                launched = self.rpc("tools/call", name="verify", arguments={"name": "smoke"})
                task = self.terminal(launched["result"]["taskId"])
                self.assertEqual(task["status"], "completed")
                self.assertIn(verdict, task["statusMessage"])
                result = task["result"]
                self.assertEqual(result["isError"], verdict != "passed")
                self.assertEqual(result["structuredContent"]["returncode"], 0)
                self.assertEqual(result["structuredContent"]["receipt"]["checks"]["verdict"], verdict)

    def test_cancel_and_update_are_acknowledgements_and_handles_are_scoped(self):
        handle = self.launch("sleep 30")
        other = self.session
        self.session = uuid.uuid4().hex
        try:
            # The ID names its session, so it works from another one. The bare
            # handle belongs to the current session, which does not have it.
            self.assertEqual(self.rpc("tasks/get", taskId=handle)["result"]["status"], "working")
            bare = handle.split("/", 1)[1]
            for unknown in (bare, f"{self.session}/{bare}", f"../{bare}"):
                self.assertIn("error", self.rpc("tasks/get", taskId=unknown))
                self.assertIn("error", self.rpc("tasks/cancel", taskId=unknown))
            sessions = subprocess.run([self.binary, "--json", "sessions"], env=self.env, cwd=self.cwd,
                                      timeout=5, capture_output=True, check=True)
            self.assertEqual(json.loads(sessions.stdout)["sessions"], [other], "a wrong ID started a session")
        finally:
            self.stop()
            self.session = other
        self.assertEqual(self.rpc("tasks/get", taskId=handle)["result"]["status"], "working")
        for method, params in (("tasks/update", {"inputResponses": {}}), ("tasks/cancel", {})):
            ack = self.rpc(method, taskId=handle, **params)["result"]
            self.assertEqual(ack["resultType"], "complete")
            self.assertNotIn("status", ack)
        self.assertEqual(self.terminal(handle)["status"], "cancelled")

    def test_running_preview_and_supervisor_interruption_do_not_replay_command(self):
        handle = self.launch("echo once >> attempts; printf 'ready\\n'; exec sleep 30")
        deadline = time.monotonic() + 6
        while True:
            task = self.rpc("tasks/get", taskId=handle)["result"]
            self.assertEqual(task["status"], "working")
            self.assertIsNone(task["ttlMs"])
            if task["_meta"]["irippybox/progress"]["stdoutPreview"] == "ready\n":
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(task["pollIntervalMs"] / 1000)
        job_id = task["_meta"]["irippybox/jobId"]
        chunk = self.rpc("tools/call", name="result", arguments={"id": job_id, "offset": 1, "limit": 3})
        self.assertEqual(chunk["result"]["content"][0]["text"], "ead")
        self.assertEqual(chunk["result"]["_meta"]["irippybox/details"]["next_offset"], 4)
        self.stop()
        task = self.terminal(handle)
        self.assertTrue(task["result"]["isError"])
        self.assertEqual(task["result"]["structuredContent"]["status"], "interrupted")
        self.assertEqual((self.cwd / "attempts").read_text(), "once\n")

    def test_pinned_result_prevents_eviction(self):
        self.env["IRIPPYBOX_MAX_JOBS"] = "1"
        handle = self.launch("true")
        self.assertEqual(self.terminal(handle)["status"], "completed")
        blocked = self.rpc("tools/call", name="run_task", arguments={"command": "touch unexpected"})
        self.assertTrue(blocked["result"]["isError"])
        self.assertFalse((self.cwd / "unexpected").exists())
        self.assertEqual(self.terminal(handle)["status"], "completed")

    def test_task_limit_is_separate_and_a_released_result_frees_its_place(self):
        self.env["IRIPPYBOX_MAX_JOBS"] = "2"
        self.env["IRIPPYBOX_MAX_TASKS"] = "1"
        cli = [self.binary, "--session", self.session, "--json"]
        names = [tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]]
        self.assertIn("release_task", names)
        handle = self.launch("echo kept")
        self.assertEqual(self.terminal(handle)["status"], "completed")
        # The held result takes no job place: two ordinary jobs fit beside it.
        for _ in range(2):
            job = subprocess.run([*cli, "bg", "true"], cwd=self.cwd, env=self.env, text=True,
                                 capture_output=True, timeout=10, check=True)
            self.assertTrue(json.loads(job.stdout)["ok"])
        self.assertEqual(self.terminal(handle)["status"], "completed")
        blocked = self.rpc("tools/call", name="run_task", arguments={"command": "touch unexpected"})["result"]
        self.assertTrue(blocked["isError"])
        self.assertIn("release_task", blocked["content"][0]["text"])
        self.assertTrue(0 < blocked["structuredContent"]["retry_after_ms"] <= 600_000)
        self.assertFalse((self.cwd / "unexpected").exists())

        release = {"name": "release_task", "arguments": {"taskId": handle}}
        self.assertEqual(self.rpc("tools/call", opt_in=False, **release)["error"]["code"], -32021)
        unknown = {"name": "release_task", "arguments": {"taskId": "task_" + "0" * 32}}
        self.assertTrue(self.rpc("tools/call", **unknown)["result"]["isError"])
        self.assertEqual(self.terminal(handle)["status"], "completed")
        for _ in range(2):
            released = self.rpc("tools/call", **release)["result"]
            self.assertFalse(released.get("isError", False), released)
        self.assertIn("error", self.rpc("tasks/get", taskId=handle))
        # The release is saved, and the next task takes the freed place.
        self.stop()
        self.assertIn("error", self.rpc("tasks/get", taskId=handle))
        second = self.launch("true")
        self.assertEqual(self.terminal(second)["status"], "completed")

    def test_running_task_cannot_be_released(self):
        handle = self.launch("sleep 30")
        refused = self.rpc("tools/call", name="release_task", arguments={"taskId": handle})["result"]
        self.assertTrue(refused["isError"])
        self.assertIn("still running", refused["content"][0]["text"])
        self.assertEqual(self.rpc("tasks/get", taskId=handle)["result"]["status"], "working")
        self.rpc("tasks/cancel", taskId=handle)
        self.assertEqual(self.terminal(handle)["status"], "cancelled")
        # A release survives a restart, and repeating it stays harmless.
        for _ in range(2):
            released = self.rpc("tools/call", name="release_task", arguments={"taskId": handle})["result"]
            self.assertFalse(released.get("isError", False), released)
            self.assertIn("error", self.rpc("tasks/get", taskId=handle))
            self.stop()

    def test_dashboard_resource_and_plain_host(self):
        mime = "text/html;profile=mcp-app"
        capabilities = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": [mime]}}}
        plain = self.rpc("tools/list")["result"]["tools"]
        self.assertNotIn("_meta", next(tool for tool in plain if tool["name"] == "dashboard"))
        tools = self.rpc("tools/list", capabilities=capabilities)["result"]["tools"]
        dashboard = next(tool for tool in tools if tool["name"] == "dashboard")
        uri = dashboard["_meta"]["ui"]["resourceUri"]
        resource, = self.rpc("resources/read", uri=uri)["result"]["contents"]
        self.assertEqual(resource["mimeType"], mime)
        self.assertEqual(resource["_meta"]["ui"]["csp"]["connectDomains"], [])
        self.assertIn("ui/initialize", resource["text"])
        self.assertIn("tools/call", resource["text"])

    def test_verification_consent_is_one_shot_and_bound_to_reviewed_recipe(self):
        self.env["IRIPPYBOX_VERIFY_APPROVAL"] = "1"
        recipe = self.cwd / ".irippybox/recipes/check.json"
        recipe.parent.mkdir(parents=True)
        recipe.write_text(json.dumps({"command": "touch old"}))
        call = {"name": "verify", "arguments": {"name": "check"}}
        self.assertEqual(self.rpc("tools/call", **call)["error"]["code"], -32021)
        peer = subprocess.Popen([self.binary, "--session", self.session, "mcp"], env=self.env,
                                cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True)
        # The input closes first, which ends the program and then its output.
        with peer, Lines(peer.stdout) as lines, peer.stdin:
            def send(number, **fields):
                caps = {"elicitation": {"form": {}}, "extensions": {TASKS: {}}}
                params = {"_meta": {VERSION: "2026-07-28", CAPS: caps}, **call, **fields}
                message = {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}
                peer.stdin.write(json.dumps(message) + "\n")
                peer.stdin.flush()
                line = lines.get(5)
                self.assertTrue(line)
                return json.loads(line)

            review = send(1)["result"]
            self.assertEqual(review["resultType"], "input_required")
            self.assertIn("touch old", review["inputRequests"]["verify"]["params"]["message"])
            accept = {"verify": {"action": "accept", "content": {"allow": True}}}
            recipe.write_text(json.dumps({"command": "echo once >> approved"}))
            changed = send(2, requestState=review["requestState"], inputResponses=accept)
            self.assertTrue(changed["result"]["isError"])
            review = send(3)["result"]
            declined = send(4, requestState=review["requestState"],
                            inputResponses={"verify": {"action": "decline"}})
            self.assertTrue(declined["result"]["isError"])
            self.assertFalse((self.cwd / "approved").exists())
            token = send(5)["result"]["requestState"]
            task = send(6, requestState=token, inputResponses=accept)["result"]
            self.assertIn("error", send(7, requestState=token, inputResponses=accept))
        self.assertEqual(self.terminal(task["taskId"])["status"], "completed")
        self.assertEqual((self.cwd / "approved").read_text(), "once\n")
        self.assertFalse((self.cwd / "old").exists())


if __name__ == "__main__":
    unittest.main()
