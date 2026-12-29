"""Black-box verification receipts and incremental byte reads."""

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]


class ReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        if not cls.binary.is_file():
            raise AssertionError(f"build irippybox or set IRIPPYBOX_BIN: {cls.binary}")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-receipt-")
        self.cwd = Path(self.temp.name)
        self.state = self.cwd / "state"
        self.state.mkdir(mode=0o700)
        self.recipes = self.cwd / ".irippybox" / "recipes"
        self.recipes.mkdir(parents=True)
        self.name = "receipt_" + uuid.uuid4().hex[:12]
        self.env = os.environ.copy()
        self.env["IRIPPYBOX_STATE_DIR"] = str(self.state)
        for key in ("IRIPPYBOX_JOB_TTL_SECS", "IRIPPYBOX_PROFILE", "IRIPPYBOX_MCP_CONFIG"):
            self.env.pop(key, None)

    def tearDown(self):
        try:
            self.call("stop", check=False)
        finally:
            self.temp.cleanup()

    def call(self, *args, check=True):
        result = subprocess.run([str(self.binary), "--session", self.name, "--json", *args],
                                cwd=self.cwd, env=self.env, capture_output=True, text=True,
                                timeout=15, check=False)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            self.fail(f"no JSON reply: {result.stdout!r} {result.stderr!r}: {error}")
        if check:
            self.assertEqual(result.returncode, 0, (value, result.stderr))
            self.assertTrue(value["ok"], value)
        return value

    def recipe(self, name, command, checks):
        data = json.dumps({"command": command, "expected_checks": checks}).encode()
        (self.recipes / f"{name}.json").write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def test_skipped_check_is_incomplete_and_receipt_survives_restart(self):
        digest = self.recipe("smoke", "printf 'ok one\\nskip two\\n'", ["one", "two"])
        result = self.call("verify", "smoke", "--wait", check=False)
        self.assertFalse(result["ok"])
        receipt = result["receipt"]
        self.assertEqual(receipt["inputs"]["recipe"]["digest"], digest)
        self.assertEqual(receipt["checks"]["passed"], 1)
        self.assertEqual(receipt["checks"]["skipped"], 1)
        self.assertEqual(receipt["checks"]["verdict"], "incomplete")
        job_id = receipt["job_id"]
        self.call("stop")
        restored = self.call("receipt", str(job_id))["receipt"]
        self.assertEqual(restored, receipt)

    def test_digest_and_failure_observation_cover_discarded_middle(self):
        prefix = "x" * (1024 * 1024 + 32)
        suffix = "z" * (64 * 1024 + 32)
        output = (prefix + "\nfail beta\n" + suffix + "\n").encode()
        program = ("import sys; sys.stdout.buffer.write("
                   "b'x' * (1024*1024+32) + b'\\nfail beta\\n' + b'z' * (64*1024+32) + b'\\n')")
        self.recipe("large", [sys.executable, "-c", program], ["beta"])
        result = self.call("verify", "large", "--wait", check=False)
        self.assertFalse(result["ok"])
        receipt = result["receipt"]
        evidence = receipt["evidence"]["stdout"]
        self.assertEqual(evidence["sha256"], hashlib.sha256(output).hexdigest())
        self.assertEqual(evidence["bytes_observed"], len(output))
        self.assertEqual(evidence["digest_state"], "complete")
        self.assertTrue(evidence["gaps"])
        self.assertEqual(receipt["checks"]["observations"]["beta"], "failed")
        self.assertEqual(receipt["checks"]["verdict"], "failed")

    def test_running_job_output_is_available_by_byte_offset(self):
        job = self.call("bg", "printf 'one\\npart'; touch ready; exec sleep 30")
        deadline = time.monotonic() + 5
        while not (self.cwd / "ready").exists():
            if time.monotonic() >= deadline:
                self.fail("job did not start")
            time.sleep(0.01)
        # The marker file can appear before the daemon has read the pipe.
        while True:
            chunk = self.call("result", str(job["id"]), "--offset", "0", "--limit", "64")
            if chunk["next_offset"] == 8 or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        self.assertEqual(base64.b64decode(chunk["data_base64"]), b"one\npart")
        self.assertEqual(chunk["next_offset"], 8)
        self.assertFalse(chunk["gap"])
        self.assertFalse(chunk["eof"])
        self.assertTrue(chunk["partial_line"])
        later = self.call("result", str(job["id"]), "--offset", "4", "--limit", "64")
        self.assertEqual(base64.b64decode(later["data_base64"]), b"part")
        self.call("cancel", str(job["id"]))


if __name__ == "__main__":
    unittest.main()
