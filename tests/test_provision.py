"""Exercise setup without network access or real client configuration."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from support import home_env, program

# Finds no Python before the first other command, and logs each command after that.
UV = """
import os, pathlib, sys
log = pathlib.Path(os.environ["HOME"], "uv.log")
action = sys.argv[2]
if action == "find" and not log.exists():
    sys.exit(1)
with log.open("a") as commands:
    print(*sys.argv[1:], file=commands)
if action == "find":
    print(os.environ["PY_FIXTURE"])
elif action == "dir":
    print(os.environ["UV_ROOT"])
elif action != "install":
    sys.exit(1)
"""


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        default = Path(__file__).resolve().parents[1] / "target/debug/irippybox"
        self.binary = Path(os.getenv("IRIPPYBOX_BIN", default)).resolve()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {**home_env(self.home), "PATH": tmp.name, "PY_FIXTURE": sys.executable}
        self.env["UV_ROOT"] = str(Path(sys.executable).resolve().parent)
        # Windows finds its launcher for Python without PATH. This version is not there.
        self.env["PY_PYTHON3"] = "3.1"
        self.config = self.home / "client.json"
        self.log = self.home / "uv.log"
        program(self.home / "uv", UV)

    def cli(self, *args, success=True):
        response = subprocess.run(
            [self.binary, "--json", *args], cwd=self.home, env=self.env,
            text=True, capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(response.returncode == 0, success, response)
        result = json.loads(response.stdout)
        self.assertEqual(result["ok"], success)
        return result

    def test_preview_and_provision(self):
        args = ["install", "--client", "json", "--path", str(self.config)]
        self.cli(*args, "--apply", success=False)
        preview = self.cli(*args, "--provision")
        self.assertTrue(preview["would_provision"])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.log.exists())
        self.cli(*args, "--provision", "--apply")
        commands = self.log.read_text().splitlines()
        self.assertEqual(commands[0], "python install --no-config --no-bin 3.13")
        self.assertIn("--no-python-downloads", commands[1])
        saved = json.loads(self.config.read_text())["mcpServers"]["irippybox"]
        self.assertTrue(Path(saved["env"]["IRIPPYBOX_PYTHON"]).samefile(sys.executable))
        repeated = self.cli(*args, "--provision", "--apply")
        self.assertFalse(repeated["changed"])
        self.assertEqual(self.log.read_text().count("python install"), 1)
        self.cli("uninstall", *args[1:], "--apply")
        self.assertNotIn("irippybox", json.loads(self.config.read_text()).get("mcpServers", {}))

    def test_no_download_on_override_or_client_conflict(self):
        args = ["install", "--client", "json", "--path", str(self.config), "--apply", "--provision"]
        self.env["IRIPPYBOX_PYTHON"] = "/no-such-python"
        self.cli(*args, success=False)
        del self.env["IRIPPYBOX_PYTHON"]
        self.config.write_text('{"mcpServers":{"irippybox":{"command":"already-set"}}}')
        self.cli(*args, success=False)
        self.assertFalse(self.log.exists())

    def test_managed_interpreter_must_resolve_under_uv_directory(self):
        self.log.touch()
        self.env["UV_ROOT"] = str(self.home)
        link = self.home / "outside"
        link.symlink_to(sys.executable)
        self.env["PY_FIXTURE"] = str(link)
        result = self.cli("install", "--client", "json", "--path", str(self.config),
                          "--apply", "--provision", success=False)
        self.assertIn("outside", result["text"])
        self.assertFalse(self.config.exists())
        self.assertNotIn("install", self.log.read_text())

    def test_discovery_never_creates_client_settings(self):
        self.env["CODEX_HOME"] = str(self.home / "codex")
        targets = self.cli("install")["clients"]
        self.assertIn(str(self.home / "codex/config.toml"), [item["path"] for item in targets])
        self.assertEqual(
            {item["client"] for item in targets},
            {"codex", "claude", "cursor", "claude-desktop", "pi", "gemini", "grok", "devin", "agy", "opencode", "prime-agent"},
        )
        self.assertTrue(all(not item["exists"] for item in targets))
        self.assertFalse((self.home / "codex").exists())
        self.env["IRIPPYBOX_PYTHON"] = sys.executable
        status = self.cli("doctor")
        self.assertEqual(status["clients"], targets)
        self.assertFalse(self.log.exists())
