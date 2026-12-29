"""Black-box checks for explicit execution profiles and limits."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import uuid

from support import WINDOWS


ROOT = Path(__file__).resolve().parents[1]
LINUX = sys.platform == "linux"


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        if not cls.binary.is_file():
            raise AssertionError(f"build irippybox or set IRIPPYBOX_BIN: {cls.binary}")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-profile-")
        self.cwd = Path(self.temp.name)
        self.name = "profile_" + uuid.uuid4().hex[:12]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("IRIPPYBOX_")}
        self.restricted = {**self.env, "IRIPPYBOX_PROFILE": "restricted", "IRIPPYBOX_TEST_SECRET": uuid.uuid4().hex}
        self.limited = dict(self.env)
        if not WINDOWS:
            self.limited["IRIPPYBOX_CPU_SECS"] = "1"
        if LINUX:
            self.limited["IRIPPYBOX_MEMORY_MB"] = "64"

    def tearDown(self):
        try:
            for env in (self.env, self.restricted, {**self.env, "IRIPPYBOX_MAX_ACTIVE": "1"}, self.limited):
                self.cli("stop", env=env, check=False)
        finally:
            self.temp.cleanup()

    def cli(self, *args, env=None, check=True, timeout=8):
        result = subprocess.run([str(self.binary), "--session", self.name, "--json", *args],
                                cwd=self.cwd, env=self.env if env is None else env,
                                capture_output=True, text=True, timeout=timeout, check=False)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            self.fail(f"invalid response: {result.stdout!r} {result.stderr!r}: {error}")
        if check:
            self.assertEqual(result.returncode, 0, (value, result.stderr))
            self.assertTrue(value["ok"], value)
        return value

    def restricted_available(self):
        doctor = self.cli("doctor", env=self.restricted, check=False)
        if not doctor["ok"]:
            detail = doctor["text"].lower()
            if not LINUX:
                self.assertIn("works only on linux", detail)
                self.skipTest("restricted sandbox needs Linux")
            self.assertTrue(any(word in detail for word in ("bwrap", "bubblewrap", "namespace", "pidfd")), doctor)
            self.skipTest("restricted sandbox unavailable on this host")
        self.assertEqual(doctor["profile"], "restricted")

    def test_restricted_python_and_shell_are_read_only_and_environment_is_clean(self):
        self.restricted_available()
        code = """import os
print(os.getcwd())
print(os.environ.get('IRIPPYBOX_TEST_SECRET', 'absent'))
try:
    open('forbidden-python', 'w').close()
except OSError:
    print('readonly')
result = sh('touch forbidden-shell')
print(result.returncode)
"""
        output = self.cli("exec", code, env=self.restricted)["text"].splitlines()
        self.assertEqual(output[:3], ["/workspace", "absent", "readonly"])
        self.assertNotEqual(int(output[3]), 0)
        self.assertFalse((self.cwd / "forbidden-python").exists())
        self.assertFalse((self.cwd / "forbidden-shell").exists())

    def test_restricted_jobs_follow_the_cell_inside_the_sandbox(self):
        self.restricted_available()
        (self.cwd / "inner").mkdir()
        code = "import os; os.chdir('inner'); os.environ['ADDED'] = 'yes'\nprint(sh('pwd; echo $ADDED').stdout)"
        output = self.cli("exec", code, env=self.restricted)["text"]
        self.assertEqual(output.split(), ["/workspace/inner", "yes"])
        # A directory that exists only outside the sandbox is no way out.
        code = "print(sh('ls -d ' + repr(" + repr(str(self.cwd)) + ")).returncode)"
        self.assertNotEqual(self.cli("exec", code, env=self.restricted)["text"].strip(), "0")

    def test_restricted_scratch_space_is_bounded_and_linked_commands_resolve(self):
        self.restricted_available()
        # Debian-style hosts link commands such as awk through /etc/alternatives.
        linked = [str(path) for path in sorted(Path("/usr/bin").iterdir())
                  if path.is_symlink() and os.readlink(path).startswith("/etc/alternatives/")
                  and path.exists() and str(path.resolve()).startswith("/usr/")][:32]
        code = f"""import getpass, os, shutil
print(getpass.getuser())
print(shutil.disk_usage('/tmp').total)
print(shutil.disk_usage('/dev/shm').total)
try:
    open('/dev/forbidden', 'w').close()
    print('writable')
except OSError:
    print('readonly')
open('/dev/null', 'w').close()
open('/dev/shm/allowed', 'w').close()
print([path for path in {linked!r} if not os.path.exists(path)])
"""
        output = self.cli("exec", code, env=self.restricted)["text"].splitlines()
        self.assertEqual(output[0], "user")
        self.assertTrue(0 < int(output[1]) <= 256 * 1024 * 1024, output)
        self.assertTrue(0 < int(output[2]) <= 16 * 1024 * 1024, output)
        self.assertEqual(output[3:], ["readonly", "[]"])

    def test_restricted_and_developer_sessions_are_isolated(self):
        self.restricted_available()
        self.cli("exec", "secret_value = 42")
        result = self.cli("exec", "print('secret_value' in globals())", env=self.restricted)
        self.assertEqual(result["text"].strip(), "False")
        self.assertEqual(self.cli("exec", "secret_value")["text"].strip(), "42")

    def test_restricted_cannot_reach_host_loopback(self):
        self.restricted_available()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            port = listener.getsockname()[1]
            code = f"import socket; print(socket.socket().connect_ex(('127.0.0.1', {port})))"
            self.assertEqual(self.cli("exec", code)["text"].strip(), "0")
            self.assertNotEqual(self.cli("exec", code, env=self.restricted)["text"].strip(), "0")

    def test_restricted_interrupt_preserves_python_state(self):
        self.restricted_available()
        self.cli("exec", "saved = 42", env=self.restricted)
        process = subprocess.Popen([str(self.binary), "--session", self.name, "--json", "exec",
                                    "sh('true'); import time; time.sleep(30)"], cwd=self.cwd,
                                   env=self.restricted, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            # The cell's finished shell job shows that it runs. A Python probe
            # could take the session first and make the cell fail as busy.
            while True:
                rows = self.cli("jobs", env=self.restricted)["jobs"]
                if rows and rows[0]["status"] != "running":
                    break
                if time.monotonic() >= deadline or process.poll() is not None:
                    self.fail("restricted Python cell did not start")
                time.sleep(0.01)
            # Allow the cell to reach its sleep.
            time.sleep(0.1)
            self.cli("interrupt", env=self.restricted)
            stdout, stderr = process.communicate(timeout=5)
            reply = json.loads(stdout)
            self.assertTrue(reply.get("interrupted"), (reply, stderr))
            self.assertEqual(self.cli("exec", "saved", env=self.restricted)["text"].strip(), "42")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

    def test_active_limit_and_invalid_configuration_are_enforced(self):
        invalid = {**self.env, "IRIPPYBOX_MAX_ACTIVE": "0"}
        self.assertFalse(self.cli("doctor", env=invalid, check=False)["ok"])
        invalid = {**self.env, "IRIPPYBOX_PROFILE": "unknown"}
        self.assertFalse(self.cli("doctor", env=invalid, check=False)["ok"])
        limited = {**self.env, "IRIPPYBOX_MAX_ACTIVE": "1"}
        job = self.cli("bg", "exec sleep 30", env=limited)
        refused = self.cli("bg", "echo unexpected", env=limited, check=False)
        self.assertFalse(refused["ok"])
        self.assertIn("active job limit", refused["text"])
        self.cli("cancel", str(job["id"]), env=limited)

    def test_restricted_interrupt_cancels_foreground_shell(self):
        self.restricted_available()
        self.cli("exec", "saved = 73", env=self.restricted)
        process = subprocess.Popen([str(self.binary), "--session", self.name, "--json", "exec",
                                    "sh('exec sleep 30')"], cwd=self.cwd, env=self.restricted,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while True:
                rows = self.cli("jobs", env=self.restricted)["jobs"]
                if any(row["status"] == "running" for row in rows):
                    break
                if time.monotonic() >= deadline or process.poll() is not None:
                    self.fail("restricted shell did not start")
                time.sleep(0.01)
            self.cli("interrupt", env=self.restricted)
            stdout, stderr = process.communicate(timeout=5)
            self.assertTrue(json.loads(stdout).get("interrupted"), stderr)
            self.assertEqual(self.cli("exec", "saved", env=self.restricted)["text"].strip(), "73")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

    def test_installed_configuration_preserves_explicit_policy(self):
        policy = {**self.restricted, "IRIPPYBOX_MAX_ACTIVE": "2", "IRIPPYBOX_CPU_SECS": "20", "IRIPPYBOX_MEMORY_MB": "512"}
        if not LINUX:
            policy["IRIPPYBOX_PROFILE"] = "developer"
            del policy["IRIPPYBOX_MEMORY_MB"]
        if WINDOWS:
            del policy["IRIPPYBOX_CPU_SECS"]
            policy["IRIPPYBOX_SHELL"] = "powershell.exe"
        kept = [key for key in policy if key in ("IRIPPYBOX_PROFILE", "IRIPPYBOX_MAX_ACTIVE", "IRIPPYBOX_CPU_SECS",
                                                 "IRIPPYBOX_MEMORY_MB", "IRIPPYBOX_SHELL")]
        policy.update(IRIPPYBOX_VERIFY_APPROVAL="1", IRIPPYBOX_VERIFY_RULES="test,build")
        path = self.cwd / "client.json"
        self.cli("install", "--client", "json", "--path", str(path), "--apply", env=policy)
        entry = json.loads(path.read_text())["mcpServers"]["irippybox"]
        for key in kept:
            self.assertEqual(entry["env"][key], policy[key])
        self.assertNotIn("IRIPPYBOX_TEST_SECRET", entry["env"])
        self.assertEqual(entry["env"]["IRIPPYBOX_VERIFY_APPROVAL"], "1")
        self.assertEqual(entry["env"]["IRIPPYBOX_VERIFY_RULES"], "test,build")
        # Repeating under a different policy cannot silently replace the managed entry.
        refused = self.cli("install", "--client", "json", "--path", str(path), "--apply", check=False)
        self.assertFalse(refused["ok"])
        self.assertEqual(json.loads(path.read_text())["mcpServers"]["irippybox"], entry)
        toml = self.cwd / "client.toml"
        self.cli("install", "--client", "codex", "--path", str(toml), "--apply", env=policy)
        toml_env = tomllib.loads(toml.read_text())["mcp_servers"]["irippybox"]["env"]
        self.assertEqual(toml_env["IRIPPYBOX_VERIFY_APPROVAL"], "1")
        self.assertEqual(toml_env["IRIPPYBOX_VERIFY_RULES"], "test,build")
        for key in kept:
            self.assertEqual(toml_env[key], policy[key])

    @unittest.skipIf(LINUX, "Linux has a memory limit")
    def test_a_memory_limit_is_refused_where_it_would_not_work(self):
        limited = {**self.env, "IRIPPYBOX_MEMORY_MB": "64"}
        self.assertIn("IRIPPYBOX_MEMORY_MB works only on Linux", self.cli("doctor", env=limited, check=False)["text"])
        self.assertFalse(self.cli("exec", "1", env=limited, check=False)["ok"])

    @unittest.skipUnless(WINDOWS, "other systems have a processor time limit")
    def test_a_processor_time_limit_is_refused_where_it_would_not_work(self):
        limited = {**self.env, "IRIPPYBOX_CPU_SECS": "1"}
        self.assertIn("IRIPPYBOX_CPU_SECS does not work on Windows",
                      self.cli("doctor", env=limited, check=False)["text"])
        self.assertFalse(self.cli("exec", "1", env=limited, check=False)["ok"])

    @unittest.skipIf(WINDOWS, "Windows has neither limit")
    def test_cpu_and_memory_limits_apply_to_jobs(self):
        commands = ["exec python3 -c 'while True: pass'"]
        if LINUX:
            commands.append("exec python3 -c 'bytearray(256 * 1024 * 1024)'")
        for command in commands:
            job = self.cli("bg", command, env=self.limited)
            deadline = time.monotonic() + 8
            while True:
                result = self.cli("result", str(job["id"]), env=self.limited)
                if result["status"] != "running":
                    break
                if time.monotonic() >= deadline:
                    self.fail(f"resource limit did not stop {command!r}")
                time.sleep(0.02)
            self.assertEqual(result["status"], "failed")
            self.assertNotEqual(result["returncode"], 0)


if __name__ == "__main__":
    unittest.main()
