"""Integration checks for receipts, shared evidence and session recovery."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("workspace_sdk", ROOT / "python/irippybox/__init__.py")
sdk = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sdk)


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name)
        self.recipes = self.cwd / ".irippybox" / "recipes"
        self.recipes.mkdir(parents=True)
        binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("IRIPPYBOX_")}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.sessions = []
        self.binary = binary
        self.addCleanup(self.cleanup_sessions)

    def cleanup_sessions(self):
        for session in self.sessions:
            session.stop()

    def session(self, name="local"):
        session = sdk.Session(name=name, cwd=self.cwd, binary=self.binary, timeout=10)
        self.sessions.append(session)
        return session

    def recipe(self, **fields):
        (self.recipes / "check.json").write_text(json.dumps(fields))

    def test_handoff_survives_stop_only_with_private_storage(self):
        user = self.session()
        user.handoff("only in memory")
        user.stop()
        self.assertFalse(self.session().resume()["ok"])
        os.environ["IRIPPYBOX_STATE_DIR"] = str(self.cwd / "archive")
        first = self.session("durable")
        first.execute("answer = 42")
        first.progress("Tested")
        first.handoff("Check one more case", next_action="touch unexpected", evidence=("result-1",))
        first.stop()
        again = self.session("durable")
        resume = again.resume()
        self.assertTrue(resume["persistent"])
        self.assertEqual(resume["progress"][0]["message"], "Tested")
        self.assertEqual(resume["handoff"]["evidence"], ["result-1"])
        self.assertIn("touch unexpected", resume["text"])
        self.assertFalse((self.cwd / "unexpected").exists())
        self.assertEqual(again.execute("'answer' in globals()"), "False")
        self.assertIsNone(self.session("different").resume()["handoff"])

    def test_grants_require_live_reader_recheck_revocation_and_hide_logs(self):
        owner, reader, stranger = self.session("build"), self.session("read"), self.session("other")
        job = int(owner.execute("sh('echo secret-marker').id"))
        reader.execute("1")
        stranger.execute("1")
        ref = owner.share(job, "read")
        unavailable = stranger.open_result(ref)
        self.assertFalse(unavailable["ok"])
        self.assertEqual(unavailable["error_code"], "reference_unavailable")
        report = reader.open_result(ref)
        self.assertTrue(report["ok"], report)
        self.assertNotIn("secret-marker", str(report))
        self.assertEqual(report["receipt"]["returncode"], 0)
        self.assertTrue(owner.revoke(ref)["ok"])
        self.assertFalse(reader.open_result(ref)["ok"])
        later = owner.share(job, "read")
        reader.stop()
        replacement = self.session("read")
        replacement.execute("1")
        self.assertFalse(replacement.open_result(later)["ok"])
        self.assertEqual([a["action"] for a in owner.request("audit")["audit"]],
                         ["granted", "read", "revoked", "granted"])

    def test_resume_flags_modified_inputs_and_missing_evidence_across_restart(self):
        os.environ["IRIPPYBOX_STATE_DIR"] = str(self.cwd / "archive")
        self.recipe(builtin="json", inputs=["input"])
        data = self.cwd / "input"
        data.write_text("[]")
        client = self.session()
        job = client.verify("check", wait=True)
        client.handoff("passed", evidence=(f"job:{job['id']}", "job:9999"))
        self.assertEqual(len(client.resume()["warnings"]), 1)
        client.stop()
        data.write_text("invalid")
        resumed = self.session().resume()
        self.assertIn("inputs changed", resumed["text"])
        self.assertIn("missing or expired", resumed["text"])
        self.assertEqual(len(resumed["jobs"]), 1)

    def test_verification_reuse_requires_opt_in_and_known_unchanged_inputs(self):
        session = self.session()
        self.recipe(builtin="json", inputs=["data"], reusable=True)
        data = self.cwd / "data"
        data.write_text("1")
        original = session.verify("check", wait=True)
        self.assertTrue(original["ok"], original)
        again = session.verify("check", wait=True)
        self.assertTrue(again["reused"], again)
        self.assertEqual(again["id"], original["id"])
        data.write_text("2")
        changed = session.verify("check", wait=True)
        self.assertNotEqual(original["id"], changed["id"])
        self.assertNotEqual(session.verify("check", wait=True, fresh=True)["id"], changed["id"])
        data.write_text("broken")
        self.assertFalse(session.verify("check", wait=True)["ok"])
        self.recipe(command="printf 'ok parser\\n'", expected_checks=["parser"], inputs=["data"], reusable=True)
        self.assertNotEqual(session.verify("check", wait=True)["id"], session.verify("check", wait=True)["id"])
        self.recipe(command="printf 'skip parser\\n'", expected_checks=["parser"], inputs=["data"], reusable=True)
        skip = session.verify("check", wait=True)
        self.assertFalse(skip["ok"])
        self.assertNotEqual(skip["id"], session.verify("check", wait=True)["id"])
        self.recipe(command="printf 'ok parser\\n'", expected_checks=["parser"], inputs=["missing"], reusable=True)
        self.assertNotEqual(session.verify("check", wait=True)["id"], session.verify("check", wait=True)["id"])

    def test_concurrent_verifiers_share_one_launch(self):
        self.recipe(command="until test -e release; do sleep 0.01; done; echo ok parser",
                    inputs=["data"], reusable=True, expected_checks=["parser"])
        (self.cwd / "data").write_text("ready")
        client = self.session()
        one = client.verify("check")
        try:
            two = self.session().verify("check")
            self.assertTrue(two["joined"], two)
            self.assertEqual(one["id"], two["id"])
        finally:
            (self.cwd / "release").touch()


if __name__ == "__main__":
    unittest.main()
