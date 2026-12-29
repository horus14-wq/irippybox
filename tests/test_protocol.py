"""Black-box MCP stdio version negotiation and modern metadata checks."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
MODERN = "2026-07-28"
LEGACY = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
VERSION = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO = "io.modelcontextprotocol/serverInfo"


def request(request_id, method, params=None):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def modern_params(**fields):
    return {"_meta": {VERSION: MODERN, CAPABILITIES: {}}, **fields}


class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        if not cls.binary.is_file():
            raise AssertionError(f"build irippybox or set IRIPPYBOX_BIN: {cls.binary}")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-protocol-")
        self.cwd = Path(self.temp.name)
        self.session = "protocol_" + uuid.uuid4().hex[:12]
        self.env = os.environ.copy()
        for name in ("IRIPPYBOX_STATE_DIR", "IRIPPYBOX_MCP_CONFIG", "IRIPPYBOX_PYTHON", "IRIPPYBOX_SESSION"):
            self.env.pop(name, None)

    def tearDown(self):
        try:
            subprocess.run([str(self.binary), "--session", self.session, "stop"], cwd=self.cwd,
                           env=self.env, capture_output=True, timeout=5, check=False)
        finally:
            self.temp.cleanup()

    def exchange(self, *requests):
        result = subprocess.run([str(self.binary), "--session", self.session, "mcp"],
                                cwd=self.cwd, env=self.env, text=True, capture_output=True,
                                input="".join(json.dumps(item) + "\n" for item in requests),
                                timeout=10, check=True)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(replies), len(requests), (replies, result.stderr))
        return {reply["id"]: reply for reply in replies}

    def test_legacy_handshake_and_tool_catalog_for_all_versions(self):
        for version in LEGACY:
            with self.subTest(version=version):
                replies = self.exchange(
                    request(1, "initialize", {"protocolVersion": version, "capabilities": {},
                                              "clientInfo": {"name": "test", "version": "1"}}),
                    request(2, "tools/list"),
                )
                self.assertEqual(replies[1]["result"]["protocolVersion"], version)
                self.assertIn("tools", replies[1]["result"]["capabilities"])
                names = {tool["name"] for tool in replies[2]["result"]["tools"]}
                self.assertTrue({"execute", "jobs", "interrupt", "result"} <= names)

    def test_mcp_guards_recovered_job_identity_and_private_watches(self):
        command = [str(self.binary), "--session", self.session, "--json", "bg", "sleep 30"]
        launch = subprocess.run(command, cwd=self.cwd, env=self.env, text=True,
                                capture_output=True, timeout=10, check=True)
        job = json.loads(launch.stdout)
        saved = {"id": job["id"], "run_id": job["run_id"]}
        stale = {**saved, "run_id": "older_run"}
        replies = self.exchange(
            request(1, "tools/list", modern_params()),
            *(request(i, "tools/call", modern_params(name=name, arguments=stale))
              for i, name in enumerate(("result", "receipt", "cancel"), 2)),
            request(5, "tools/call", modern_params(name="result", arguments={**saved, "watch": True})),
            request(6, "tools/call", modern_params(name="cancel", arguments={**saved, "run_id": ""})),
            request(7, "tools/call", modern_params(name="cancel", arguments=saved)),
        )
        catalog = {t["name"]: t["inputSchema"] for t in replies[1]["result"]["tools"]}
        for i, name in enumerate(("result", "receipt", "cancel"), 2):
            self.assertEqual(catalog[name]["properties"]["run_id"]["minLength"], 1)
            self.assertTrue(replies[i]["result"]["isError"])
            self.assertEqual(replies[i]["result"]["structuredContent"]["error_code"], "run_changed")
        watched = replies[5]["result"]["structuredContent"]
        self.assertEqual(watched["status"], "running")
        self.assertTrue(watched["watching"])
        self.assertEqual(replies[6]["error"]["code"], -32602)
        self.assertFalse(replies[7]["result"]["isError"])

    def test_unknown_legacy_version_selects_latest_supported(self):
        reply = self.exchange(request(1, "initialize", {"protocolVersion": "1900-01-01",
                    "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}))[1]
        self.assertEqual(reply["result"]["protocolVersion"], LEGACY[-1])

    def test_modern_discovery_and_catalogue_have_metadata_and_cache_hints(self):
        replies = self.exchange(request(1, "server/discover", modern_params()),
                                request(2, "tools/list", modern_params()))
        discover = replies[1]["result"]
        self.assertEqual(discover["resultType"], "complete")
        self.assertEqual(discover["supportedVersions"], [MODERN])
        self.assertEqual(discover["capabilities"]["tools"], {})
        self.assertEqual(discover["_meta"][SERVER_INFO]["name"], "irippybox")
        self.assertTrue(discover["_meta"][SERVER_INFO]["version"])
        for result in (discover, replies[2]["result"]):
            self.assertEqual(result["resultType"], "complete")
            self.assertEqual(result["ttlMs"], 3_600_000)
            self.assertEqual(result["cacheScope"], "private")
        names = {tool["name"] for tool in replies[2]["result"]["tools"]}
        self.assertTrue({"execute", "jobs"} <= names)

    def test_skills_are_static_discoverable_and_match_the_installer(self):
        self.env["IRIPPYBOX_PYTHON"] = "/missing/python"
        replies = self.exchange(
            request(1, "server/discover", modern_params()),
            request(2, "skills/list", modern_params()),
            request(3, "resources/list", modern_params()),
            request(4, "skills/get", modern_params(uri="ui://irippybox/dashboard.html")),
            request(5, "resources/read", modern_params(uri="skill://irippybox/../SKILL.md")),
            request(6, "skills/get", modern_params()),
        )
        extensions = replies[1]["result"]["capabilities"]["extensions"]
        self.assertEqual(extensions["io.modelcontextprotocol/skills"], {})
        for key in (4, 5, 6):
            self.assertEqual(replies[key]["error"]["code"], -32602)
        entries = replies[2]["result"]["skills"]
        self.assertEqual({e["frontmatter"]["name"] for e in entries}, {"irippybox", "irippybox-mairc"})
        resources = {r["uri"]: r["mimeType"] for r in replies[3]["result"]["resources"]}
        self.assertIn("ui://irippybox/dashboard.html", resources)
        for entry in entries:
            name = entry["frontmatter"]["name"]
            uri = f"skill://{name}/SKILL.md"
            self.assertEqual(resources[uri], "text/markdown")
            detail = self.exchange(
                request(1, "skills/get", modern_params(uri=uri)),
                request(2, "resources/read", modern_params(uri=uri)),
            )
            self.assertEqual(detail[1]["result"]["skill"], entry)
            for result in (replies[2]["result"], replies[3]["result"], *(v["result"] for v in detail.values())):
                self.assertEqual(result["resultType"], "complete")
                self.assertEqual(result["cacheScope"], "private")
                self.assertGreater(result["ttlMs"], 0)
            raw = (ROOT / "skills" / name / "SKILL.md").read_bytes()
            self.assertEqual(detail[2]["result"]["contents"], [
                {"uri": uri, "mimeType": "text/markdown", "text": raw.decode()}
            ])
            front = dict(line.split(": ", 1) for line in raw.decode().split("---\n", 2)[1].splitlines())
            self.assertEqual(entry["frontmatter"], front)
            self.assertEqual(entry["uri"], uri)
            self.assertEqual(entry["resources"], [
                {"uri": uri, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}
            ])
        for version in LEGACY:
            reply = self.exchange(
                request(1, "initialize", {"protocolVersion": version, "capabilities": {},
                                          "clientInfo": {"name": "test", "version": "1"}}),
                request(2, "resources/read", {"uri": "skill://irippybox/SKILL.md"}),
                request(3, "skills/list"),
            )
            self.assertTrue(reply[2]["result"]["contents"][0]["text"].startswith("---\nname: irippybox\n"))
            self.assertEqual(reply[3]["error"]["code"], -32601)
        sessions = subprocess.check_output([self.binary, "--json", "sessions"], cwd=self.cwd, env=self.env)
        self.assertEqual(json.loads(sessions)["sessions"], [])

    def test_direct_modern_execute_and_jobs_without_handshake(self):
        execute = self.exchange(request(1, "tools/call", modern_params(name="execute",
                    arguments={"code": "print(6 * 7)"})))[1]["result"]
        self.assertEqual(execute["resultType"], "complete")
        self.assertFalse(execute["isError"])
        self.assertEqual(execute["content"][0]["text"].strip(), "42")
        jobs = self.exchange(request(2, "tools/call", modern_params(name="jobs", arguments={})))[2]["result"]
        self.assertEqual(jobs["resultType"], "complete")
        self.assertFalse(jobs["isError"])
        self.assertIn("jobs", jobs["structuredContent"])

    def test_direct_legacy_tool_call_without_handshake(self):
        reply = self.exchange(request(1, "tools/call", {"name": "execute",
                                  "arguments": {"code": "print('direct')"}}))[1]
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual(reply["result"]["content"][0]["text"].strip(), "direct")

    def test_unsupported_modern_revision_and_missing_capabilities_are_rejected_before_execution(self):
        side_effect = "from pathlib import Path; Path('side-effect').write_text('bad')"
        arguments = {"name": "execute", "arguments": {"code": side_effect}}
        unsupported = self.exchange(request(1, "tools/call", {
            "_meta": {VERSION: "2099-01-01", CAPABILITIES: {}}, **arguments}))[1]
        self.assertEqual(unsupported["error"]["code"], -32022)
        self.assertEqual(unsupported["error"]["data"]["requested"], "2099-01-01")
        self.assertIn(MODERN, unsupported["error"]["data"]["supported"])
        malformed = self.exchange(request(2, "tools/call", {"_meta": {VERSION: MODERN}, **arguments}))[2]
        self.assertEqual(malformed["error"]["code"], -32602)
        self.assertFalse((self.cwd / "side-effect").exists())

    def test_modern_ping_and_initialize_are_not_supported(self):
        replies = self.exchange(request(1, "ping", modern_params()),
                                request(2, "initialize", modern_params()))
        self.assertEqual(replies[1]["error"]["code"], -32601)
        self.assertEqual(replies[2]["error"]["code"], -32601)

    def test_queued_calls_keep_the_protocol_of_each_request(self):
        tool = {"name": "execute", "arguments": {"code": "6 * 7"}}
        messages = (
            request(1, "initialize", {"protocolVersion": LEGACY[0], "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "1"}}),
            request(2, "tools/call", tool),
            request(3, "tools/call", modern_params(**tool)),
            request(4, "tools/call", tool),
        )
        replies = self.exchange(*messages)
        for key in (2, 4):
            self.assertNotIn("resultType", replies[key]["result"])
            self.assertNotIn("structuredContent", replies[key]["result"])
            self.assertEqual(replies[key]["result"]["content"][0]["text"], "42")
        self.assertEqual(replies[3]["result"]["resultType"], "complete")
        self.assertFalse(replies[3]["result"]["structuredContent"]["truncated"])

    def test_rejected_metadata_cannot_fall_back_to_legacy_execution(self):
        args = {"name": "execute", "arguments": {"code": "open('unexpected','w').close()"}}
        messages = [request(i, "tools/call", {"_meta": meta, **args})
                    for i, meta in enumerate(([], {CAPABILITIES: {}}, {VERSION: MODERN, CAPABILITIES: []}))]
        replies = self.exchange(*messages)
        for i in range(len(messages)):
            self.assertEqual(replies[i]["error"]["code"], -32602)
        self.assertFalse((self.cwd / "unexpected").exists())

    def test_a_line_that_is_not_utf8_gets_a_parse_error_and_the_connection_stays_open(self):
        later = json.dumps(request(2, "tools/list", modern_params())).encode() + b"\n"
        result = subprocess.run([str(self.binary), "--session", self.session, "mcp"], cwd=self.cwd,
                                env=self.env, capture_output=True, timeout=10, check=True,
                                input=b'{"jsonrpc":"2.0","id":1,"method":"\xff\xfe"}\n' + later)
        first, second = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual((first["id"], first["error"]["code"]), (None, -32700))
        self.assertEqual(second["id"], 2)
        self.assertTrue(second["result"]["tools"])


if __name__ == "__main__":
    unittest.main()
