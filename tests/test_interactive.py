"""Exercise the Apps bridge's actual tool surface and connection-scoped consent."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from support import Lines


ROOT = Path(__file__).resolve().parents[1]


class InteractiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.recipes = self.cwd / ".irippybox/recipes"
        self.recipes.mkdir(parents=True)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("IRIPPYBOX_")}
        self.env.update(IRIPPYBOX_VERIFY_APPROVAL="1", IRIPPYBOX_VERIFY_RULES="exact",
                        IRIPPYBOX_STATE_DIR=str(self.cwd / "state"))
        binary = Path(os.getenv("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        self.argv = [binary, "--session", uuid.uuid4().hex]
        self.addCleanup(subprocess.run, [*self.argv, "stop"], cwd=self.cwd,
                        env=self.env, capture_output=True, timeout=5, check=False)
        self.peer = self.connect()
        self.index = 0

    def connect(self):
        peer = subprocess.Popen([*self.argv, "mcp"], cwd=self.cwd, env=self.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        peer.lines = Lines(peer.stdout)
        self.addCleanup(self.close, peer)
        return peer

    @staticmethod
    def close(peer):
        peer.stdin.close()
        try:
            peer.wait(timeout=5)
        except subprocess.TimeoutExpired:
            peer.kill()
            peer.wait(timeout=5)
        peer.lines.close()

    def call(self, name, arguments, *, peer=None, tasks=False, **fields):
        peer = peer or self.peer
        self.index += 1
        caps = {"elicitation": {"form": {}}, "extensions": {
            "io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}
        }}
        if tasks:
            caps["extensions"]["io.modelcontextprotocol/tasks"] = {}
        params = {"name": name, "arguments": arguments, "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": caps,
        }, **fields}
        message = {"jsonrpc": "2.0", "id": self.index, "method": "tools/call", "params": params}
        peer.stdin.write(json.dumps(message) + "\n")
        peer.stdin.flush()
        line = peer.lines.get(5)
        self.assertTrue(line, name)
        response = json.loads(line)
        self.assertEqual(response["id"], self.index)
        return response

    def test_app_data_is_bounded_and_structured_without_rendering_user_objects(self):
        code = """class Trap:
    def __repr__(self):
        raise AssertionError("unexpected repr")
rows = [{"n": i, "unknown": Trap()} for i in range(50)]
"""
        self.assertFalse(self.call("execute", {"code": code})["result"]["isError"])
        listed = self.call("inspect", {})["result"]["_meta"]["irippybox/details"]["symbols"]
        self.assertIn({"name": "rows", "type": "list", "size": 50}, listed)
        table = self.call("inspect", {"name": "rows"})["result"]["_meta"]["irippybox/details"]["table"]
        self.assertEqual(table["columns"], ["n", "unknown"])
        self.assertEqual(len(table["rows"]), 20)
        self.assertEqual(table["rows"][0], [0, "<Trap>"])
        self.assertTrue(table["truncated"])
        self.call("handoff", {"summary": "Review pending", "decisions": ["Read logs"]})
        dashboard = self.call("dashboard", {})["result"]["structuredContent"]
        self.assertEqual(dashboard["handoff"]["decisions"], ["Read logs"])

    def test_review_cannot_change_mode_cross_connections_or_authorize_other_recipes(self):
        for recipe in ("exact", "other"):
            (self.recipes / f"{recipe}.json").write_text(json.dumps({"command": "true"}))
        accepted = {"verify": {"action": "accept", "content": {"allow": True, "remember": True}}}
        args = {"name": "exact"}
        token = self.call("verify", args)["result"]["requestState"]
        self.assertIn("error", self.call("verify", args, tasks=True, requestState=token, inputResponses=accepted))
        review = self.call("verify", args)["result"]
        schema = review["inputRequests"]["verify"]["params"]["requestedSchema"]
        self.assertIn("remember", schema["properties"])
        retry = {"requestState": review["requestState"], "inputResponses": accepted}
        second = self.connect()
        self.assertIn("error", self.call("verify", args, peer=second, **retry))
        self.assertFalse(self.call("verify", args, **retry)["result"]["isError"])
        self.assertEqual(self.call("verify", args)["result"]["resultType"], "complete")
        self.assertEqual(self.call("verify", args, peer=second)["result"]["resultType"], "input_required")
        revoked = self.call("revoke_verification", args)["result"]["structuredContent"]
        self.assertTrue(revoked["revoked"])
        self.assertEqual(self.call("verify", args)["result"]["resultType"], "input_required")
        other = {"name": "other"}
        review = self.call("verify", other)["result"]
        self.assertNotIn("remember", review["inputRequests"]["verify"]["params"]["requestedSchema"]["properties"])
        self.call("verify", other, requestState=review["requestState"], inputResponses=accepted)
        self.assertEqual(self.call("verify", other)["result"]["resultType"], "input_required")


if __name__ == "__main__":
    unittest.main()
