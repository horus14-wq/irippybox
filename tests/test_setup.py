"""Exercise MCP configuration setup without touching real client settings."""

import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest

from support import WINDOWS, home_env, other_python


PROJECT = Path(__file__).resolve().parents[1]
CLIENTS = ("json", "claude", "codex", "grok", "opencode") if WINDOWS else (
    # An entry for Prime Agent needs /usr/bin/env.
    "json", "claude", "codex", "grok", "opencode", "prime-agent")


class SetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get("IRIPPYBOX_BIN", PROJECT / "target/debug/irippybox")).resolve()
        if not cls.binary.is_file():
            raise AssertionError(f"Build irippybox or set IRIPPYBOX_BIN. Missing {cls.binary}")

    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="irippybox-setup-")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex = self.root / "codex"
        self.env = {
            **home_env(self.home),
            "PATH": os.defpath,
            "CODEX_HOME": str(self.codex),
            "IRIPPYBOX_PYTHON": sys.executable,
        }

    def cli(self, action, client, *args, session="example", path=None, check=True, binary=None):
        shared = ["--session", session] if session else []
        command = [str(binary or self.binary), "--json", *shared, action, "--client", client]
        if path is not None:
            command.extend(["--path", str(path)])
        command.extend(args)
        result = subprocess.run(
            command,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if not check:
            return result
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        return json.loads(result.stdout)

    def assert_entry(self, entry):
        self.assertEqual(entry["command"], str(self.binary))
        self.assertEqual(entry["args"], ["--session", "example", "mcp"])
        self.assertEqual(entry["env"]["IRIPPYBOX_MANAGED"], "1")
        interpreter = Path(entry["env"]["IRIPPYBOX_PYTHON"])
        self.assertTrue(interpreter.is_absolute())
        self.assertTrue(interpreter.samefile(sys.executable))
        self.assertEqual(entry["env"]["IRIPPYBOX_MANAGED_PYTHON"], str(interpreter))

    def assert_mode(self, path, mode):
        # Windows has no such modes. A file gets the access of its folder there.
        if not WINDOWS:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_json_preview_install_reinstall_and_uninstall(self):
        config = self.root / "client.json"
        sentinel = secrets.token_hex()
        initial = {
            "mcpServers": {"existing": {"command": "example", "env": {"TOKEN": sentinel}}},
            "nested": {"list": [1, "two", True, None]},
        }
        config.write_text(json.dumps(initial) + "\n", encoding="utf-8")
        config.chmod(0o640)
        original = config.read_bytes()
        original_inode = config.stat().st_ino

        preview = self.cli("install", "json", path=config)
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["applied"])
        self.assertNotIn(sentinel, json.dumps(preview))
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(config.stat().st_ino, original_inode)

        installed = self.cli("install", "json", "--apply", path=config)
        self.assertTrue(installed["changed"])
        self.assertTrue(installed["applied"])
        self.assertNotEqual(config.stat().st_ino, original_inode)
        self.assert_mode(config, 0o640)
        contents = json.loads(config.read_bytes())
        self.assert_entry(contents["mcpServers"].pop("irippybox"))
        self.assertEqual(contents, initial)
        installed_bytes = config.read_bytes()
        installed_inode = config.stat().st_ino

        repeated = self.cli("install", "json", "--apply", path=config)
        self.assertFalse(repeated["changed"])
        self.assertFalse(repeated["applied"])
        self.assertEqual(config.read_bytes(), installed_bytes)
        self.assertEqual(config.stat().st_ino, installed_inode)

        other_session = self.cli("uninstall", "json", "--apply", path=config, session="other", check=False)
        self.assertNotEqual(other_session.returncode, 0)
        preview = self.cli("uninstall", "json", path=config)
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["applied"])
        self.assertEqual(config.read_bytes(), installed_bytes)
        self.assertTrue(self.cli("uninstall", "json", "--apply", path=config)["applied"])
        self.assertEqual(json.loads(config.read_bytes()), initial)
        self.assert_mode(config, 0o640)
        self.assertFalse(self.cli("uninstall", "json", "--apply", path=config)["changed"])

    def test_an_entry_without_a_session_gives_each_agent_its_own(self):
        for client in CLIENTS:
            with self.subTest(client=client):
                config = self.root / f"own-{client}.config"
                preview = self.cli("install", client, session=None, path=config)
                self.assertEqual(preview["args"], ["mcp"])
                self.assertIn("each agent gets its own session", preview["text"])
                self.assertTrue(self.cli("install", client, "--apply", session=None, path=config)["applied"])
                self.assertNotIn("--session", config.read_text(encoding="utf-8"))
                for same in (None, "own"):
                    repeated = self.cli("install", client, "--apply", session=same, path=config)
                    self.assertFalse(repeated["changed"])
                other = self.cli("uninstall", client, "--apply", session="team", path=config, check=False)
                self.assertNotEqual(other.returncode, 0)
                removal = self.cli("uninstall", client, session=None, path=config)
                self.assertIn(f"Command {self.binary} mcp", removal["text"])
                self.assertTrue(self.cli("uninstall", client, "--apply", session=None, path=config)["applied"])
                self.assertNotIn("irippybox", config.read_text(encoding="utf-8"))
        shared = self.cli("install", "json", path=self.root / "shared.json")
        self.assertIn("every agent starts in the shared session example", shared["text"])

    def test_codex_preserves_toml_comments_and_other_sections(self):
        self.codex.mkdir()
        config = self.codex / "config.toml"
        original = (
            "# client note\n"
            'model = "example" # model note\n\n'
            "[mcp_servers.other]\n"
            'command = "/bin/true" # server note\n'
        )
        config.write_text(original, encoding="utf-8")
        installed = self.cli("install", "codex", "--apply")
        self.assertEqual(installed["path"], str(config))
        changed = config.read_text(encoding="utf-8")
        self.assertIn(original, changed)
        contents = tomllib.loads(changed)
        self.assert_entry(contents["mcp_servers"].pop("irippybox"))
        self.assertEqual(contents, tomllib.loads(original))
        self.assertFalse(self.cli("install", "codex", "--apply")["changed"])
        self.assertTrue(self.cli("uninstall", "codex", "--apply")["changed"])
        self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_codex_handles_inline_mcp_table(self):
        config = self.root / "inline.toml"
        original = 'mcp_servers = { other = { command = "example" } } # keep this\n'
        config.write_text(original, encoding="utf-8")
        self.cli("install", "codex", "--apply", path=config)
        contents = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assert_entry(contents["mcp_servers"].pop("irippybox"))
        self.assertEqual(contents, tomllib.loads(original))
        self.assertIn("# keep this", config.read_text(encoding="utf-8"))
        self.cli("uninstall", "codex", "--apply", path=config)
        self.assertEqual(tomllib.loads(config.read_text(encoding="utf-8")), tomllib.loads(original))

    def test_toml_install_and_upgrade_preserve_independent_managed_blocks(self):
        replacement = other_python(self.root / "replacement-python")
        mairc_block = (
            '# model note\nmodel = "example"\n\n'
            '# mairc: begin (managed by `mairc install`; edits inside are replaced)\n'
            '[mcp_servers.mairc]\ncommand = "/usr/bin/mairc"\nargs = ["stdio"]\n'
            '# mairc: end\n'
        )
        for client, text, newline in (
            ("codex", mairc_block, "\r\n"),
            ("grok", mairc_block + '\r\n# other table note\r\n[other]\r\nvalue = 7 # inline note\r\n', "\n"),
        ):
            with self.subTest(client=client):
                config = self.root / f"{client}.toml"
                original = text.replace("\n", newline).encode()
                config.write_bytes(original)
                self.env["IRIPPYBOX_PYTHON"] = sys.executable
                self.cli("install", client, "--apply", path=config)
                installed = config.read_bytes()
                self.assertTrue(installed.startswith(original), installed)
                self.assertIn(b"[mcp_servers.irippybox]", installed[len(original):])
                self.assertFalse(self.cli("install", client, "--apply", path=config)["changed"])

                # A different writer can add another table beyond the irippybox entry.
                suffix = '\n# later note\n[later]\nvalue = 8\n'.replace("\n", newline).encode()
                config.write_bytes(installed + suffix)
                self.env["IRIPPYBOX_PYTHON"] = replacement
                self.assertTrue(self.cli("install", client, "--apply", path=config)["applied"])
                updated = config.read_bytes()
                self.assertTrue(updated.startswith(original), updated)
                self.assertTrue(updated.endswith(suffix), updated)
                python = tomllib.loads(updated.decode())["mcp_servers"]["irippybox"]["env"]["IRIPPYBOX_PYTHON"]
                self.assertEqual(python, replacement)

                self.assertTrue(self.cli("uninstall", client, "--apply", path=config)["applied"])
                self.assertEqual(config.read_bytes(), original + suffix)

    def test_managed_python_upgrade_preserves_other_settings(self):
        replacement = other_python(self.root / "replacement-python")
        for client, original, section, parse in (
            ("json", '{"other": 17}\n', "mcpServers", json.loads),
            ("codex", "# Keep this comment\nother = 17\n", "mcp_servers", tomllib.loads),
        ):
            with self.subTest(client=client):
                config = self.root / f"{client}.config"
                config.write_text(original, encoding="utf-8")
                config.chmod(0o640)
                self.env["IRIPPYBOX_PYTHON"] = sys.executable
                self.cli("install", client, "--apply", path=config)
                installed = config.read_text(encoding="utf-8")
                old = parse(installed)[section]["irippybox"]["env"]["IRIPPYBOX_PYTHON"]
                if client == "codex":
                    installed = re.sub(r"(?m)^(IRIPPYBOX_PYTHON = .+)$", r"\1 # Keep this too", installed)
                    config.write_text(installed, encoding="utf-8")

                self.env["IRIPPYBOX_PYTHON"] = replacement
                preview = self.cli("install", client, path=config)
                self.assertTrue(preview["changed"])
                self.assertFalse(preview["applied"])
                self.assertEqual(preview["previous_interpreter"], old)
                self.assertEqual(preview["interpreter"], replacement)
                self.assertIn(old, preview["text"])
                self.assertIn(replacement, preview["text"])
                self.assertEqual(config.read_text(encoding="utf-8"), installed)

                self.assertTrue(self.cli("install", client, "--apply", path=config)["applied"])
                updated = config.read_text(encoding="utf-8")
                contents = parse(updated)
                self.assertEqual(contents["other"], 17)
                entry = contents[section]["irippybox"]
                self.assert_entry(entry)
                self.assertEqual(entry["env"]["IRIPPYBOX_PYTHON"], replacement)
                self.assert_mode(config, 0o640)
                if client == "codex":
                    self.assertIn("# Keep this comment", updated)
                    self.assertIn("# Keep this too", updated)
                self.assertFalse(self.cli("install", client, "--apply", path=config)["changed"])

                removal = self.cli("uninstall", client, path=config)
                self.assertEqual(removal["previous_interpreter"], replacement)
                self.assertIn(replacement, removal["text"])
                self.assertIn("--session example mcp", removal["text"])
                self.assertEqual(config.read_text(encoding="utf-8"), updated)
                self.assertTrue(self.cli("uninstall", client, "--apply", path=config)["applied"])
                self.assertNotIn("irippybox", parse(config.read_text(encoding="utf-8")).get(section, {}))

    def test_provision_preview_can_plan_an_upgrade_without_writing(self):
        config = self.root / "client.json"
        self.cli("install", "json", "--apply", path=config)
        original = config.read_bytes()
        previous = json.loads(original)["mcpServers"]["irippybox"]["env"]["IRIPPYBOX_PYTHON"]
        self.env.pop("IRIPPYBOX_PYTHON")
        self.env["PATH"] = str(self.root / "no-tools")
        # Windows finds its launcher for Python without PATH. This version is not there.
        self.env["PY_PYTHON3"] = "3.1"
        preview = self.cli("install", "json", "--provision", path=config)
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["applied"])
        self.assertTrue(preview["would_provision"])
        self.assertEqual(preview["previous_interpreter"], previous)
        self.assertIn("<managed Python 3.13>", preview["text"])
        self.assertEqual(config.read_bytes(), original)

    def test_missing_default_configs_are_created_only_on_apply(self):
        roaming = "AppData/Roaming" if WINDOWS else ".config"
        settings = "Library/Application Support" if sys.platform == "darwin" else roaming
        for client, relative in (
            ("claude", ".claude.json"),
            ("cursor", ".cursor/mcp.json"),
            ("claude-desktop", f"{settings}/Claude/claude_desktop_config.json"),
            ("pi", ".pi/agent/mcp.json"),
            ("gemini", ".gemini/settings.json"),
            ("devin", f"{roaming}/devin/mcp_config.json"),
            ("agy", ".gemini/config/mcp_config.json"),
        ):
            with self.subTest(client=client):
                config = self.home / relative
                parent_existed = config.parent.exists()
                self.assertFalse(self.cli("uninstall", client, "--apply")["changed"])
                preview = self.cli("install", client)
                self.assertEqual(preview["path"], str(config))
                self.assertEqual(config.parent.exists(), parent_existed)
                self.assertFalse(config.exists())
                self.assertTrue(self.cli("install", client, "--apply")["applied"])
                self.assert_mode(config, 0o600)
                self.assert_entry(json.loads(config.read_bytes())["mcpServers"]["irippybox"])
                self.assertFalse(self.cli("install", client, "--apply")["changed"])
                self.assertTrue(self.cli("uninstall", client, "--apply")["applied"])
                self.assertNotIn("irippybox", json.loads(config.read_bytes())["mcpServers"])
        self.assertNotEqual(self.cli("install", "json", check=False).returncode, 0)

    def test_client_home_overrides(self):
        for client, variable, name in (
            ("claude", "CLAUDE_CONFIG_DIR", ".claude.json"),
            ("grok", "GROK_HOME", "config.toml"),
            ("pi", "PI_CODING_AGENT_DIR", "mcp.json"),
            ("prime-agent", "PRIME_AGENT_CODING_AGENT_DIR", "settings.json"),
            ("devin", "APPDATA" if WINDOWS else "XDG_CONFIG_HOME", "devin/mcp_config.json"),
            ("opencode", "XDG_CONFIG_HOME", "opencode/opencode.json"),
        ):
            if client == "prime-agent" and client not in CLIENTS:
                continue
            with self.subTest(client=client):
                directory = self.root / client
                self.env[variable] = str(directory)
                config = directory / name
                preview = self.cli("install", client)
                self.assertEqual(preview["path"], str(config))
                self.assertFalse(directory.exists())
                if client == "claude":
                    skill = self.cli("skill", client, "--apply")
                    self.assertEqual(Path(skill["path"]), directory / "skills/irippybox/SKILL.md")
                    self.assertFalse((self.home / ".claude").exists())
                    self.assertTrue(self.cli("install", client, "--apply")["applied"])
                    self.assertTrue(config.exists())
                    self.assertFalse((self.home / ".claude.json").exists())

    def test_grok_roundtrip_preserves_toml_notes(self):
        config = self.home / ".grok/config.toml"
        config.parent.mkdir()
        original = '# Keep this\n[mcp_servers.other]\ncommand = "example"\n'
        config.write_text(original, encoding="utf-8")
        self.assertEqual(self.cli("install", "grok", "--apply")["path"], str(config))
        installed = config.read_text(encoding="utf-8")
        self.assertIn(original, installed)
        self.assert_entry(tomllib.loads(installed)["mcp_servers"]["irippybox"])
        self.assertTrue(self.cli("uninstall", "grok", "--apply")["applied"])
        self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_opencode_v2_roundtrip_preserves_settings(self):
        config = self.home / ".config/opencode/opencode.jsonc"
        config.parent.mkdir(parents=True)
        original = {
            "mcp": {"servers": {"example": {"type": "local", "command": ["example"]}}},
            "model": "example/model",
        }
        config.write_text(json.dumps(original), encoding="utf-8")
        preview = self.cli("install", "opencode")
        self.assertEqual(preview["path"], str(config))
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["applied"])
        self.assertEqual(config.read_text(encoding="utf-8"), json.dumps(original))
        self.assertTrue(self.cli("install", "opencode", "--apply")["applied"])
        self.assertFalse(config.with_suffix(".json").exists())
        installed = json.loads(config.read_bytes())
        entry = installed["mcp"]["servers"].pop("irippybox")
        self.assertEqual(entry.pop("type"), "local")
        command, *args = entry.pop("command")
        self.assert_entry({"command": command, "args": args, "env": entry.pop("environment")})
        self.assertEqual(entry, {})
        self.assertEqual(installed, original)
        self.assertFalse(self.cli("install", "opencode", "--apply")["changed"])
        self.assertTrue(self.cli("uninstall", "opencode", "--apply")["applied"])
        self.assertEqual(json.loads(config.read_bytes()), original)

    def test_opencode_refuses_comments_and_v1_conflicts(self):
        config = self.root / "opencode.jsonc"
        for original in (
            '{\n  // Keep this note\n  "mcp": {}\n}\n',
            '{"mcp":{},}',
            '{"mcp":{"other":{"type":"local","command":["example"]}}}',
            '{"mcp":{"other":{"type":"remote","url":"https://example.invalid"}}}',
            '{"mcp":{"irippybox":{"type":"local","command":["example"]}}}',
            '{"mcp":{"servers":{"irippybox":{"type":"local","command":["example"]}}}}',
        ):
            with self.subTest(original=original):
                config.write_text(original, encoding="utf-8")
                for action in ("install", "uninstall"):
                    result = self.cli(action, "opencode", "--apply", path=config, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(config.read_text(encoding="utf-8"), original)
                    if "note" in original or ",}" in original:
                        self.assertIn("comments or trailing commas", result.stdout + result.stderr)
                    if "other" in original:
                        self.assertIn("OpenCode v1", result.stdout + result.stderr)

    def test_setup_does_not_break_hard_links(self):
        config = self.root / "shared.json"
        config.write_text("{}")
        alias = self.root / "mcp.json"
        os.link(config, alias)
        result = self.cli("install", "json", "--apply", path=alias, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("hard-linked", result.stdout + result.stderr)
        self.assertTrue(config.samefile(alias))
        self.assertEqual(config.read_text(), "{}")

    @unittest.skipUnless(WINDOWS, "other systems have /usr/bin/env")
    def test_prime_agent_is_refused_without_env(self):
        config = self.root / "settings.json"
        refused = self.cli("install", "prime-agent", "--apply", path=config, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("/usr/bin/env", refused.stdout + refused.stderr)
        self.assertFalse(config.exists())

    @unittest.skipIf(WINDOWS, "an entry for Prime Agent needs /usr/bin/env")
    def test_prime_agent_roundtrip_pins_python_in_literal_arguments(self):
        config = self.home / ".prime/agent/settings.json"
        config.parent.mkdir(parents=True)
        initial = {"mcpServers": {"other": {"type": "stdio", "command": "example"}}, "extra": True}
        config.write_text(json.dumps(initial), encoding="utf-8")
        pinned = self.root / "pinned python=test"
        pinned.symlink_to(sys.executable)
        self.env["IRIPPYBOX_PYTHON"] = str(pinned)
        self.env["IRIPPYBOX_MAX_ACTIVE"] = "7"
        preview = self.cli("install", "prime-agent")
        self.assertEqual(preview["path"], str(config))
        self.assertEqual(preview["interpreter"], str(pinned))
        self.assertEqual(json.loads(config.read_bytes()), initial)
        self.assertTrue(self.cli("install", "prime-agent", "--apply")["applied"])
        installed = json.loads(config.read_bytes())
        entry = installed["mcpServers"].pop("irippybox")
        self.assertEqual(installed, initial)
        self.assertEqual(entry["type"], "stdio")
        self.assertEqual(entry["command"], "/usr/bin/env")
        self.assertEqual(entry["args"][0], f"IRIPPYBOX_PYTHON={pinned}")
        self.assertIn(f"IRIPPYBOX_MANAGED_PYTHON={pinned}", entry["args"])
        self.assertIn("IRIPPYBOX_MAX_ACTIVE=7", entry["args"])
        self.assertEqual(entry["args"][-4:], [str(self.binary), "--session", "example", "mcp"])
        self.assertNotIn("env", entry)
        self.assertFalse(self.cli("install", "prime-agent", "--apply")["changed"])

        # Echo a real cell through the generated subprocess arguments without Prime Agent credentials.
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "execute", "arguments": {"code": "6 * 7"}}}
        self.addCleanup(self.stop_session, "example")
        output = subprocess.run(
            [entry["command"], *entry["args"]],
            cwd=self.root,
            env={**self.env, "IRIPPYBOX_PYTHON": "/not/the/pinned/interpreter"},
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        result = json.loads(output.stdout)["result"]
        self.assertEqual(result["content"][0]["text"], "42")

        self.env["IRIPPYBOX_PYTHON"] = sys.executable
        upgrade = self.cli("install", "prime-agent", "--apply")
        self.assertEqual(upgrade["previous_interpreter"], str(pinned))
        self.assertTrue(upgrade["applied"])
        self.assertTrue(self.cli("uninstall", "prime-agent", "--apply")["applied"])
        self.assertEqual(json.loads(config.read_bytes()), initial)

    def stop_session(self, name):
        subprocess.run([self.binary, "--session", name, "stop"], cwd=self.root, env=self.env,
                       capture_output=True, timeout=10, check=False)

    def test_customized_and_colliding_entries_are_preserved(self):
        config = self.root / "client.json"
        config.write_text('{"mcpServers":{"irippybox":{"command":"custom"}}}', encoding="utf-8")
        original = config.read_bytes()
        for action in ("install", "uninstall"):
            result = self.cli(action, "json", "--apply", path=config, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(config.read_bytes(), original)

        managed = self.root / "managed.json"
        self.cli("install", "json", "--apply", path=managed)
        changed = json.loads(managed.read_bytes())
        changed["mcpServers"]["irippybox"]["env"]["IRIPPYBOX_PYTHON"] = "/custom/python"
        managed.write_text(json.dumps(changed), encoding="utf-8")
        original = managed.read_bytes()
        for action in ("install", "uninstall"):
            result = self.cli(action, "json", "--apply", path=managed, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(managed.read_bytes(), original)

    def test_policy_is_preserved_across_shells_and_uninstall_uses_receipt(self):
        carried_key = "IRIPPYBOX_VERIFY_RULES"
        private_label = "fixture-policy-value"
        host_key = "IRIPPYBOX_STATE_DIR"
        private_path = str(self.root / "fixture-private-storage")
        self.env[host_key] = private_path
        self.env["IRIPPYBOX_MAX_TASKS"] = "9"
        for client in CLIENTS:
            with self.subTest(client=client):
                config = self.root / f"{client}.conf"
                self.env[carried_key] = private_label
                self.env["IRIPPYBOX_MAX_ACTIVE"] = "3"
                preview = self.cli("install", client, path=config)
                self.assertEqual(preview["carried_policy"], ["IRIPPYBOX_MAX_ACTIVE", carried_key])
                self.assertEqual(preview["host_only"], [host_key, "IRIPPYBOX_MAX_TASKS"])
                for key in (carried_key, host_key, "IRIPPYBOX_MAX_TASKS"):
                    self.assertIn(key, preview["text"])
                self.assertNotIn(private_label, json.dumps(preview))
                self.assertNotIn(private_path, json.dumps(preview))
                self.assertFalse(config.exists())

                self.assertTrue(self.cli("install", client, "--apply", path=config)["applied"])
                installed = config.read_text(encoding="utf-8")
                self.assertIn(private_label, installed)
                self.assertIn("IRIPPYBOX_MANAGED_POLICY", installed)
                self.assertNotIn(host_key, installed)
                self.assertNotIn("IRIPPYBOX_MAX_TASKS", installed)
                self.assertFalse(self.cli("install", client, "--apply", path=config)["changed"])

                self.env.pop(carried_key)
                self.env.pop("IRIPPYBOX_MAX_ACTIVE")
                result = self.cli("install", client, "--apply", path=config, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("original settings", result.stdout + result.stderr)
                self.assertNotIn(private_label, result.stdout + result.stderr)
                self.assertEqual(config.read_text(encoding="utf-8"), installed)

                removal = self.cli("uninstall", client, path=config)
                self.assertEqual(removal["carried_policy"], ["IRIPPYBOX_MAX_ACTIVE", carried_key])
                self.assertNotIn(private_label, json.dumps(removal))
                self.assertEqual(config.read_text(encoding="utf-8"), installed)
                self.assertTrue(self.cli("uninstall", client, "--apply", path=config)["applied"])
                self.assertNotIn("IRIPPYBOX_MANAGED_POLICY", config.read_text(encoding="utf-8"))

    def test_outgoing_mairc_settings_pin_only_the_config_path(self):
        target = self.root / "client.json"
        outgoing = self.root / "private-servers.json"
        self.env["IRIPPYBOX_MCP_CONFIG"] = ""
        self.assertEqual(self.cli("install", "json", path=target)["carried_policy"], [])
        self.env["IRIPPYBOX_MCP_CONFIG"] = outgoing.name
        missing = self.cli("install", "json", path=target)
        self.assertIn("does not point to a file", missing["text"])
        self.assertNotIn(outgoing.name, json.dumps(missing))
        server = {"command": "/opt/mairc", "args": ["stdio"], "env": {"EXAMPLE": "private-fixture"}}
        outgoing.write_text(json.dumps({"mcpServers": {"mairc": server}}))
        self.env.update(IRIPPYBOX_MCP_CONFIG=outgoing.name, IRIPPYBOX_MAIRC="/opt/mairc")
        preview = self.cli("install", "json", path=target)
        self.assertEqual(preview["carried_policy"], ["IRIPPYBOX_MAIRC", "IRIPPYBOX_MCP_CONFIG"])
        self.assertNotIn("does not point to a file", preview["text"])
        self.assertNotIn(outgoing.name, json.dumps(preview))
        self.cli("install", "json", "--apply", path=target)
        installed = target.read_text()
        self.assertNotIn("private-fixture", installed)
        entry = json.loads(installed)["mcpServers"]["irippybox"]
        self.assertEqual(entry["env"]["IRIPPYBOX_MAIRC"], "/opt/mairc")
        self.assertEqual(entry["env"]["IRIPPYBOX_MCP_CONFIG"], str(outgoing))
        self.env.pop("IRIPPYBOX_MCP_CONFIG")
        self.env.pop("IRIPPYBOX_MAIRC")
        self.assertTrue(self.cli("uninstall", "json", "--apply", path=target)["applied"])

    def test_policy_free_entry_can_be_removed_from_a_shell_with_limits(self):
        config = self.root / "fresh-policy.json"
        self.assertTrue(self.cli("install", "json", "--apply", path=config)["applied"])
        self.env["IRIPPYBOX_MAX_ACTIVE"] = "3"
        preview = self.cli("uninstall", "json", path=config)
        self.assertTrue(preview["changed"])
        self.assertEqual(preview["carried_policy"], [])
        self.assertTrue(self.cli("uninstall", "json", "--apply", path=config)["applied"])
        self.assertNotIn("irippybox", json.loads(config.read_text())["mcpServers"])

    def test_edited_receipt_or_policy_is_preserved(self):
        config = self.root / "client.json"
        self.env["IRIPPYBOX_MAX_ACTIVE"] = "3"
        self.cli("install", "json", "--apply", path=config)
        installed = json.loads(config.read_text(encoding="utf-8"))
        variables = installed["mcpServers"]["irippybox"]["env"]
        receipt = variables["IRIPPYBOX_MANAGED_POLICY"]
        for tampered in (False, True):
            with self.subTest(missing_receipt=tampered):
                if tampered:
                    variables.pop("IRIPPYBOX_MANAGED_POLICY")
                    variables["IRIPPYBOX_MAX_ACTIVE"] = "3"
                else:
                    variables["IRIPPYBOX_MANAGED_POLICY"] = receipt
                    variables["IRIPPYBOX_MAX_ACTIVE"] = "4"
                source = json.dumps(installed)
                config.write_text(source, encoding="utf-8")
                for action in ("install", "uninstall"):
                    result = self.cli(action, "json", "--apply", path=config, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(config.read_text(encoding="utf-8"), source)

    def test_legacy_policy_entry_with_original_settings_remains_managed(self):
        config = self.root / "client.json"
        self.env["IRIPPYBOX_MAX_ACTIVE"] = "3"
        self.cli("install", "json", "--apply", path=config)
        installed = json.loads(config.read_text(encoding="utf-8"))
        variables = installed["mcpServers"]["irippybox"]["env"]
        variables.pop("IRIPPYBOX_MANAGED_POLICY")
        variables["IRIPPYBOX_MANAGED"] = "1"
        legacy = json.dumps(installed)
        config.write_text(legacy, encoding="utf-8")
        self.assertFalse(self.cli("install", "json", "--apply", path=config)["changed"])
        self.assertEqual(config.read_text(encoding="utf-8"), legacy)
        self.env.pop("IRIPPYBOX_MAX_ACTIVE")
        refused = self.cli("uninstall", "json", "--apply", path=config, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(config.read_text(encoding="utf-8"), legacy)
        self.env["IRIPPYBOX_MAX_ACTIVE"] = "3"
        self.assertTrue(self.cli("uninstall", "json", "--apply", path=config)["applied"])

    @unittest.skipIf(WINDOWS, "an entry names the link itself on Windows, so its target can change")
    def test_uninstall_refuses_retargeted_executable_link(self):
        config = self.root / "client.json"
        old = self.root / "irippybox"
        old.symlink_to(self.binary)
        self.cli("install", "json", "--apply", path=config, binary=old)
        original = config.read_bytes()
        new = self.root / "replacement"
        shutil.copy2(self.binary, new)
        old.unlink()
        old.symlink_to(new)
        for action in ("install", "uninstall"):
            result = self.cli(action, "json", "--apply", path=config, check=False, binary=old)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("original executable and --session", result.stdout + result.stderr)
            self.assertEqual(config.read_bytes(), original)

    def test_json_preserves_large_integers_and_precise_literals(self):
        config = self.root / "precise.json"
        large = 18446744073709551617000000000000000001
        literal = "-12.34000000000000000000000000000000001e+50"
        original = (
            f'{{"metadata":{{"integer":{large},"decimal":{literal}}},'
            f'"mcpServers":{{"other":{{"limit":{large}}}}}}}'
        )
        config.write_text(original, encoding="utf-8")
        for action in ("install", "uninstall"):
            self.cli(action, "json", "--apply", path=config)
            current = config.read_text(encoding="utf-8")
            parsed = json.loads(current)
            self.assertEqual(parsed["metadata"]["integer"], large)
            self.assertEqual(parsed["mcpServers"]["other"]["limit"], large)
            self.assertIn(literal, current)

    def test_json_rejects_duplicate_keys_and_excessive_nesting(self):
        config = self.root / "ambiguous.json"
        for original in (
            '{"mcpServers":{},"mcpServers":{}}',
            '{"nested":[{"dup":1,"du\\u0070":2}]}',
            '{"key":' + "[" * 130 + "0" + "]" * 130 + "}",
        ):
            with self.subTest(original=original):
                config.write_text(original, encoding="utf-8")
                result = self.cli("install", "json", "--apply", path=config, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_symlink_and_parse_errors_leave_configuration_untouched(self):
        config = self.root / "real.json"
        config.write_text("{}", encoding="utf-8")
        link = self.root / "linked.json"
        link.symlink_to(config)
        for options in ((), ("--apply",)):
            self.assertNotEqual(self.cli("install", "json", *options, path=link, check=False).returncode, 0)
            self.assertTrue(link.is_symlink())
            self.assertEqual(config.read_bytes(), b"{}")

        original = b'private_token = "test-only-token\n'
        malformed = self.root / "malformed.toml"
        malformed.write_bytes(original)
        result = self.cli("install", "codex", "--apply", path=malformed, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("test-only-token", result.stdout + result.stderr)
        self.assertEqual(malformed.read_bytes(), original)

    def test_a_byte_order_mark_in_a_configuration_is_accepted(self):
        config = self.root / "marked.json"
        config.write_bytes(b'\xef\xbb\xbf{"mcpServers": {"kept": {"command": "true"}}}')
        self.cli("install", "json", "--apply", path=config)
        servers = json.loads(config.read_text(encoding="utf-8-sig"))["mcpServers"]
        self.assertEqual(set(servers), {"kept", "irippybox"})

    def test_skill_preview_install_upgrade_and_remove_without_editing_mcp(self):
        printed = subprocess.run([self.binary, "skill"], env=self.env, cwd=self.home,
                                 text=True, capture_output=True, check=True)
        bundled = (PROJECT / "skills/irippybox/SKILL.md").read_text()
        self.assertEqual(printed.stdout, bundled)
        self.env["IRIPPYBOX_PYTHON"] = "/does/not/exist"
        folders = {
            "claude": ".claude", "codex": ".agents", "cursor": ".cursor", "grok": ".grok",
            "devin": "AppData/Roaming/devin" if WINDOWS else ".config/devin",
            "opencode": ".config/opencode", "gemini": ".gemini",
            "agy": ".gemini/config", "prime-agent": ".prime/agent", "pi": ".pi/agent",
        }
        for client, directory in folders.items():
            with self.subTest(client=client):
                path = self.home / directory / "skills/irippybox/SKILL.md"
                preview = self.cli("skill", client)
                self.assertEqual(preview["path"], str(path))
                self.assertTrue(preview["changed"])
                self.assertFalse(preview["applied"])
                self.assertFalse(path.exists())
                self.assertTrue(self.cli("skill", client, "--apply")["applied"])
                self.assertTrue(path.read_text().startswith(bundled))
                self.assertFalse(self.cli("skill", client, "--apply")["changed"])
                self.assertFalse(self.cli("skill", client, "--remove")["applied"])
                self.assertTrue(path.is_file())
                self.assertTrue(self.cli("skill", client, "--remove", "--apply")["applied"])
                self.assertFalse(path.exists())
                self.assertFalse(self.cli("skill", client, "--remove", "--apply")["changed"])
        self.assertEqual(list(self.home.rglob("*.json")), [])
        self.assertFalse(self.codex.exists())

    def test_skills_are_independent_and_protect_each_other(self):
        flags = {"irippybox": [], "irippybox-mairc": ["--collaboration"], "irippybox-runtimes": ["--runtimes"]}
        conflict = self.cli("skill", "codex", "--runtimes", "--collaboration", "--apply", check=False)
        self.assertNotEqual(conflict.returncode, 0)
        for name, args in flags.items():
            path = self.home / ".agents" / "skills" / name / "SKILL.md"
            self.assertFalse(path.exists())
            self.assertEqual(Path(self.cli("skill", "codex", *args, "--apply")["path"]), path)
            self.assertTrue(path.read_text().startswith((PROJECT / "skills" / name / "SKILL.md").read_text()))
            self.assertFalse(self.cli("skill", "codex", *args, "--apply")["changed"])
            for other, wrong in flags.items():
                if other == name:
                    continue
                before = path.read_bytes()
                for remove in ([], ["--remove"]):
                    result = self.cli("skill", "json", *wrong, *remove, "--apply", path=path, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(path.read_bytes(), before)
            if args:
                edited = path.read_text() + "My local instructions\n"
                path.write_text(edited)
                for remove in ([], ["--remove"]):
                    result = self.cli("skill", "codex", *args, *remove, "--apply", check=False)
                    self.assertNotEqual(result.returncode, 0)
                self.assertEqual(path.read_text(), edited)
        self.assertFalse(self.cli("skill", "codex", "--apply")["changed"])

    def test_skill_managed_updates_keep_private_edits_and_avoid_links(self):
        import hashlib

        path = self.root / "instructions" / "SKILL.md"
        path.parent.mkdir()
        older = "---\nname: irippybox\n---\nOld skill\n"
        digest = hashlib.sha256(older.encode()).hexdigest()
        path.write_bytes(f"{older}\n<!-- irippybox managed skill sha256={digest} -->\n".encode())
        self.assertTrue(self.cli("skill", "json", "--apply", path=path)["applied"])
        self.assertIn("release_task", path.read_text())
        other = self.root / "link" / "SKILL.md"
        other.parent.mkdir()
        other.symlink_to(path)
        sentinel = secrets.token_hex()
        edited = path.read_text().replace("irippybox", sentinel, 1)
        for candidate in (other, path):
            if candidate == path:
                path.write_text(edited)
            for options in (("--apply",), ("--remove", "--apply")):
                result = self.cli("skill", "json", *options, path=candidate, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(sentinel, result.stdout + result.stderr)
                self.assertTrue(other.is_symlink())
        self.assertEqual(path.read_text(), edited)
        result = self.cli("skill", "json", "--apply", path=self.root / "settings.json", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "settings.json").exists())


if __name__ == "__main__":
    unittest.main()
