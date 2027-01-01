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
DETAILS = "irippybox/details"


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

    def test_language_selection_is_explicit_and_validated(self):
        replies = self.exchange(
            request(1, "tools/list", modern_params()),
            request(2, "tools/call", modern_params(name="execute",
                    arguments={"language": "unknown", "code": "open('ran', 'w')"})),
            request(3, "tools/call", modern_params(name="execute",
                    arguments={"language": "python", "code": "6 * 7"})),
        )
        tools = {tool["name"]: tool for tool in replies[1]["result"]["tools"]}
        for name in ("execute", "inspect", "interrupt", "reset"):
            language = tools[name]["inputSchema"]["properties"]["language"]
            self.assertEqual(language["default"], "python")
            self.assertTrue({"julia", "mojo", "rust", "go", "javascript", "typescript"} <= set(language["enum"]))
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertFalse((self.cwd / "ran").exists())
        self.assertEqual(replies[3]["result"]["content"][0]["text"].strip(), "42")

    @unittest.skipUnless(os.environ.get("IRIPPYBOX_TEST_GO"), "run scripts/check-go.sh")
    def test_go_execution(self):
        def go(index, tool, **args):
            return request(index, "tools/call", modern_params(name=tool, arguments={"language": "go", **args}))

        replies = self.exchange(go(1, "execute", code="n := 41"),
                                go(2, "execute", code="n+1"),
                                go(3, "inspect", name="n"))
        self.assertEqual(replies[2]["result"]["content"][0]["text"].strip(), "42")
        self.assertEqual(replies[3]["result"]["content"][0]["text"].strip(), "41")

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
            part = replies[i]["result"]
            fields = part["_meta"][DETAILS] if name == "result" else part["structuredContent"]
            self.assertEqual(fields["error_code"], "run_changed")
        watched = replies[5]["result"]["_meta"][DETAILS]
        self.assertEqual(watched["status"], "running")
        self.assertTrue(watched["watching"])
        self.assertTrue(replies[6]["result"]["isError"])
        self.assertEqual(replies[6]["result"]["content"][0]["text"], "run_id must be a nonempty string")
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

    def test_the_dashboard_is_described_as_what_the_client_can_show(self):
        ui = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
        for capabilities, pictured in (({}, False), (ui, True)):
            with self.subTest(pictured=pictured):
                params = modern_params()
                params["_meta"]["io.modelcontextprotocol/clientCapabilities"] = capabilities
                tools = self.exchange(request(1, "tools/list", params))[1]["result"]["tools"]
                dashboard = next(tool for tool in tools if tool["name"] == "dashboard")
                self.assertEqual("like resume" in dashboard["description"], not pictured)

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
        self.assertEqual({e["frontmatter"]["name"] for e in entries},
                         {"irippybox", "irippybox-mairc", "irippybox-runtimes"})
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
        self.assertFalse(replies[3]["result"]["_meta"][DETAILS]["truncated"])

    def test_every_reply_makes_sense_from_its_text_or_its_fields_alone(self):
        """A host may show the model only one of the two parts."""
        launch = subprocess.run([str(self.binary), "--session", self.session, "--json", "bg", "echo out"],
                                cwd=self.cwd, env=self.env, text=True, capture_output=True, timeout=10, check=True)
        job = {"id": json.loads(launch.stdout)["id"]}
        calls = {
            "execute": ({"code": "print('out')"}, "out"),
            "inspect": ({}, None),
            "result": ({**job, "offset": 0}, None),
            "sessions": ({}, self.session),
            "jobs": ({}, None),
            "resume": ({}, None),
            "dashboard": ({}, None),
            "handoff": ({"summary": "Next"}, "Recorded"),
            "receipt": (job, "job 1"),
            "verify": ({"name": "missing"}, None),
            "cancel": (job, None),
            "interrupt": ({}, "No running cell"),
            "reset": ({}, "Python reset"),
        }
        catalog = self.exchange(request(1, "tools/list", modern_params()))[1]["result"]["tools"]
        without_storage = {tool["name"] for tool in catalog} - {"run_task", "release_task"}
        self.assertEqual(without_storage, set(calls))
        for name, (arguments, expected) in calls.items():
            with self.subTest(tool=name):
                reply = self.exchange(request(1, "tools/call", modern_params(name=name, arguments=arguments)))
                result = reply[1]["result"]
                text = result["content"][0]["text"]
                if expected:
                    self.assertIn(expected, text)
                if "structuredContent" in result:
                    self.assertEqual(result["structuredContent"]["text"], text)
                else:
                    self.assertIn(name, {"execute", "inspect", "result", "sessions"})

    def test_a_result_states_in_its_text_what_the_next_read_needs(self):
        command = [str(self.binary), "--session", self.session, "--json", "exec", "sh('printf 123456; exit 3')"]
        subprocess.run(command, cwd=self.cwd, env=self.env, capture_output=True, timeout=10, check=False)
        reply = self.exchange(
            request(1, "tools/call", modern_params(name="result", arguments={"id": 1, "offset": 0, "limit": 4})),
            request(2, "tools/call", modern_params(name="result", arguments={"id": 9})),
        )
        page = reply[1]["result"]
        self.assertEqual(page["content"][0]["text"], "1234")
        run = page["_meta"][DETAILS]["run_id"]
        for part in ("job 1 failed", "exit 3", f"run_id {run}", "bytes 0-4 of 6", "next_offset 4"):
            self.assertIn(part, page["content"][1]["text"])
        self.assertIn("job_not_found", reply[2]["result"]["content"][1]["text"])

    def test_a_refused_argument_says_why_where_the_model_can_read_it(self):
        calls = (
            ("sessions", {"use": "a/b"}, "session names require"),
            ("execute", {"code": "print(1)", "session": "my session"}, "session names require"),
            ("execute", {"code": "print(1)", "sesion": "x"}, "unexpected argument: sesion"),
            ("result", {"id": 2, "start": 3, "end": 2}, "end must be at least start"),
            ("result", {"id": 2, "grep": "FAIL", "tail": 1}, "cannot be combined with tail"),
        )
        for wrap in (modern_params, dict):
            replies = self.exchange(
                *(request(i, "tools/call", wrap(name=name, arguments=arguments))
                  for i, (name, arguments, _) in enumerate(calls)),
                request(90, "tools/call", wrap(name="missing", arguments={})),
                request(91, "nothing/here", wrap()),
            )
            for i, (name, _, reason) in enumerate(calls):
                with self.subTest(tool=name, reason=reason):
                    result = replies[i]["result"]
                    self.assertTrue(result["isError"])
                    self.assertIn(reason, result["content"][0]["text"])
                    self.assertEqual(result["content"][1]["text"], "[error_code invalid_arguments]")
            # Other errors have no result, so their message has to hold the reason.
            self.assertEqual(replies[90]["error"],
                             {"code": -32602, "message": "Invalid params: unknown tool: missing"})
            self.assertEqual(replies[91]["error"]["message"], "Method not found: nothing/here")

    def test_a_job_read_explains_an_empty_search_and_honours_a_lone_stream(self):
        command = "printf 'alpha\\nFAIL one\\nbeta\\n'; seq 1 30 >&2; exit 3"
        subprocess.run([str(self.binary), "--session", self.session, "exec", f"sh({command!r})"],
                       cwd=self.cwd, env=self.env, capture_output=True, timeout=10, check=False)
        reads = ({"grep": "^FAIL"}, {"grep": "FAIL"}, {"grep": "99", "stream": "stderr"},
                 {"stream": "stderr"}, {"stream": "stdout"}, {})
        replies = self.exchange(
            request(99, "tools/list", modern_params()),
            *(request(i, "tools/call", modern_params(name="result", arguments={"id": 1, **read}))
              for i, read in enumerate(reads)),
        )
        texts = [replies[i]["result"]["content"][0]["text"] for i in range(len(reads))]
        self.assertEqual(texts[0], 'No stdout line contains "^FAIL". The search is for plain text, not a '
                                   "regular expression. 30 stderr lines were not searched.")
        self.assertEqual(texts[1], "2: FAIL one")
        self.assertIn('No stderr line contains "99"', texts[2])
        self.assertEqual(texts[3].splitlines(), [f"{n}: {n}" for n in range(11, 31)])
        self.assertEqual(texts[4].splitlines(), ["1: alpha", "2: FAIL one", "3: beta"])
        self.assertTrue(texts[5].startswith("job 1: failed, exit 3"))
        schema = next(tool for tool in replies[99]["result"]["tools"] if tool["name"] == "result")
        self.assertIn("not a regular expression", schema["inputSchema"]["properties"]["grep"]["description"])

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
