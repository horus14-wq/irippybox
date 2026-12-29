"""Black-box checks for the irippybox CLI and MCP stdio entry point."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import unittest.mock
import uuid


REPO_ROOT = Path(__file__).resolve().parents[1]


def executable() -> Path:
    configured = os.environ.get("IRIPPYBOX_BIN")
    path = Path(configured) if configured else REPO_ROOT / "target" / "debug" / "irippybox"
    return path.expanduser().resolve()


class IrippyboxE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = executable()
        if not cls.binary.is_file():
            raise AssertionError(
                f"irippybox executable not found at {cls.binary}; set IRIPPYBOX_BIN"
            )

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-e2e-")
        self.cwd = Path(self.temp.name)
        self.session = "e2e_" + uuid.uuid4().hex[:12]

    def tearDown(self) -> None:
        try:
            self.cli("stop", check=False, timeout=5)
        finally:
            self.temp.cleanup()

    def cli(
        self, *args: str, check: bool = True, timeout: float = 20
    ) -> subprocess.CompletedProcess[str]:
        command = [str(self.binary), "--session", self.session, *args]
        result = subprocess.run(
            command,
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        if check and result.returncode != 0:
            self.fail(
                f"command failed ({result.returncode}): {command!r}\n"
                f"stdout: {result.stdout}\nstderr: {result.stderr}"
            )
        return result

    def cli_json(self, *args: str) -> dict:
        output = self.cli("--json", *args).stdout
        try:
            return json.loads(output)
        except json.JSONDecodeError as error:
            self.fail(f"--json did not return one JSON value: {output!r} ({error})")

    def wait_for_job(self, job_id: int) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            reply = self.cli_json("result", str(job_id))
            if reply.get("status") != "running":
                return reply
            time.sleep(0.02)
        self.fail(f"job {job_id} did not finish within five seconds")

    def mcp_calls(self, *calls):
        requests = [
            json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                        "params": {"name": name, "arguments": args}})
            for i, (name, args) in enumerate(calls)
        ]
        result = subprocess.run(
            [str(self.binary), "--session", self.session, "mcp"],
            input="\n".join(requests) + "\n", text=True, cwd=self.cwd,
            capture_output=True, check=True, timeout=15,
        )
        replies = sorted(map(json.loads, result.stdout.splitlines()), key=lambda r: r["id"])
        self.assertEqual(len(replies), len(calls), replies)
        for reply in replies:
            self.assertFalse(reply["result"]["isError"], reply)
        return [r["result"]["content"][0]["text"] for r in replies]

    def test_pipeline_large_log_selection_and_notice_once(self):
        setup, selection = self.mcp_calls(
            ("execute", {"code": "log = sh(['seq', '40000'])\nlog.summary()"}),
            ("execute", {"code": "print(log.lines(39999, 40000))"}),
        )
        self.assertIn("40000 stdout lines", setup)
        self.assertLess(len(setup), 200)
        self.assertEqual(selection.strip(), "39999\n40000")
        job = self.cli_json("exec", "bg('true', notify=True).id")
        self.wait_for_job(int(job["text"]))
        first, = self.mcp_calls(("jobs", {}))
        second, = self.mcp_calls(("jobs", {}))
        self.assertIn("[irippybox] job 2: completed", first)
        self.assertNotIn("[irippybox]", second)

    def test_empty_jobs_has_human_message_and_unchanged_json(self):
        self.cli("exec", "pass")
        plain = self.cli("jobs")
        self.assertEqual(plain.stdout, "No jobs in this session.\n")
        self.assertEqual(plain.stderr, "")
        machine = self.cli_json("jobs")
        self.assertTrue(machine["ok"])
        self.assertEqual(machine["jobs"], [])
        self.assertEqual(machine["text"], "")

    def test_installed_entry_launches_mcp_and_shares_the_named_cli_session(self):
        config = self.cwd / "agent.json"
        self.cli("install", "--client", "json", "--path", str(config), "--apply")
        server = json.loads(config.read_text())["mcpServers"]["irippybox"]
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "execute", "arguments": {"code": "via_client = 42"}}}
        client = subprocess.run(
            [server["command"], *server["args"]], cwd=self.cwd,
            env={**os.environ, **server["env"]}, input=json.dumps(request) + "\n",
            text=True, capture_output=True, check=True, timeout=15,
        )
        self.assertFalse(json.loads(client.stdout)["result"]["isError"])
        self.assertEqual(self.cli_json("exec", "via_client")["text"], "42")

    def test_programmatic_call_to_another_session(self):
        config = self.cwd / "servers.json"
        config.write_text(json.dumps({"mcpServers": {"other": {
            "command": str(self.binary), "args": ["--session", "other", "mcp"]
        }}}))
        with unittest.mock.patch.dict(os.environ, {"IRIPPYBOX_MCP_CONFIG": str(config)}):
            try:
                result = self.cli_json("exec", "r = await mcp.other.execute(code='6*7')\nprint(r['content'][0]['text'])")
                self.assertEqual(result["text"].strip(), "42")
            finally:
                subprocess.run([str(self.binary), "--session", "other", "stop"],
                               cwd=self.cwd, capture_output=True, timeout=5)

    def test_explicit_interpreter_override_and_config(self):
        config = json.loads(self.cli("config").stdout)["mcpServers"]["irippybox"]
        self.assertEqual(Path(config["command"]).resolve(), self.binary)
        self.assertEqual(config["args"], ["--session", self.session, "mcp"])
        with unittest.mock.patch.dict(os.environ, {"IRIPPYBOX_PYTHON": "./python3"}):
            error = self.cli("doctor", check=False)
            self.assertNotEqual(error.returncode, 0)
            self.assertIn("absolute path", error.stderr)

    def test_named_sessions_have_independent_namespaces(self):
        self.session = "-" + self.session  # Valid names must survive daemon and CLI argument parsing.
        self.cli("exec", "value = 1")
        other = self.session + "_two"
        args = [str(self.binary), "--session", other]
        try:
            subprocess.run([*args, "exec", "value = 2"], cwd=self.cwd, capture_output=True,
                           timeout=5, check=True)
            sessions = self.cli_json("sessions")["sessions"]
            self.assertEqual(sorted(sessions), sorted([self.session, other]))
            self.assertEqual(self.cli("exec", "value").stdout.strip(), "1")
        finally:
            subprocess.run([*args, "stop"], cwd=self.cwd, capture_output=True,
                           timeout=5, check=False)

    def test_recipe_and_restart(self):
        folder = self.cwd / ".irippybox" / "recipes"
        folder.mkdir(parents=True)
        (folder / "example.py").write_text("only_here = 1\nprint(args[0], answer)")
        self.cli("exec", "answer = 42")
        self.assertEqual(self.cli("run", "example", "one ' two").stdout.strip(), "one ' two 42")
        self.assertNotIn("only_here", self.cli("inspect").stdout)
        self.cli("stop")
        self.assertEqual(self.cli("exec", "'answer' in globals()").stdout.strip(), "False")

    def test_recipe_errors_are_compact_and_missing_recipe_is_structured(self):
        folder = self.cwd / ".irippybox" / "recipes"
        folder.mkdir(parents=True)
        source_marker = "PRIVATE_RECIPE_SOURCE_MARKER"
        argument = "PRIVATE_RECIPE_ARGUMENT_MARKER"
        (folder / "broken.py").write_text(
            f"# {source_marker}\n" + "# padding\n" * 1500
            + "raise ValueError('recipe failure marker')\n"
        )
        result = self.cli("--json", "run", "broken", argument, check=False)
        self.assertNotEqual(result.returncode, 0)
        reply = json.loads(result.stdout)
        self.assertFalse(reply["ok"])
        self.assertIn("ValueError: recipe failure marker", reply["text"])
        self.assertIn(".irippybox/recipes/broken.py", reply["text"])
        self.assertIn("line 1502", reply["text"])
        self.assertNotIn(source_marker, reply["text"])
        self.assertNotIn(argument, reply["text"])

        missing = self.cli("--json", "run", "missing", check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stderr, "")
        error = json.loads(missing.stdout)
        self.assertFalse(error["ok"])
        self.assertIn("open recipe", error["text"])
        plain = self.cli("run", "missing", check=False)
        self.assertNotEqual(plain.returncode, 0)
        self.assertEqual(plain.stdout, "")
        self.assertIn("open recipe", plain.stderr)

    def test_verify_show_missing_recipe_names_workspace_file(self):
        directory = self.cwd / ".irippybox" / "recipes"
        for folder, cause in ((None, "open .irippybox directory"), (directory, "open recipe")):
            with self.subTest(cause=cause):
                if folder is not None:
                    folder.mkdir(parents=True)
                plain = self.cli("verify", "example-check", "--show", check=False)
                self.assertEqual(plain.returncode, 1)
                self.assertEqual(plain.stdout, "")
                self.assertIn("Create .irippybox/recipes/example-check.json", plain.stderr)
                self.assertIn(cause, plain.stderr)
                self.assertIn("os error 2", plain.stderr)

        machine = self.cli("--json", "verify", "example-check", "--show", check=False)
        self.assertEqual(machine.returncode, 1)
        response = json.loads(machine.stdout)
        self.assertFalse(response["ok"])
        self.assertIn("open recipe", response["text"])

        invalid = self.cli("verify", "../invalid", "--show", check=False)
        self.assertEqual(invalid.returncode, 1)
        self.assertIn("recipe name must contain only ASCII", invalid.stderr)
        self.assertNotIn("../invalid", invalid.stderr)

    def test_mcp_tools_and_cli_share_persistent_python_session(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "execute", "arguments": {"code": "shared_value = 40"}}},
        ]
        result = subprocess.run(
            [str(self.binary), "--session", self.session, "mcp"],
            cwd=self.cwd,
            input="\n".join(json.dumps(request) for request in requests) + "\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        by_id = {reply["id"]: reply for reply in replies}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(by_id[2]["result"]["tools"][0]["name"], "execute")
        self.assertFalse(by_id[3]["result"]["isError"])
        self.assertEqual(
            self.cli_json("exec", "print(shared_value + 2)")["text"].strip(), "42"
        )

    def test_background_job_result_filtering_and_metadata(self) -> None:
        started = self.cli_json(
            "bg", "printf 'first\\nneedle: found\\nlast\\n'; printf 'warning\\n' >&2"
        )
        job_id = started["id"]
        finished = self.wait_for_job(job_id)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["stdout_lines"], 3)
        self.assertEqual(finished["stderr_lines"], 1)

        selected = self.cli_json("result", str(job_id), "--grep", "needle")
        self.assertEqual(selected["text"], "needle: found")
        self.assertEqual(selected["lines"][0]["line"], 2)

        jobs = self.cli_json("jobs")
        listed = next(job for job in jobs["jobs"] if job["id"] == job_id)
        self.assertEqual(listed["status"], "completed")

    def test_bounded_result_wait_preserves_active_job_and_wakes_on_exit(self):
        os.mkfifo(self.cwd / "gate")
        job = self.cli_json("bg", "cat gate")
        job_id = str(job["id"])
        waiting = self.cli_json("result", job_id, "--wait-ms", "10")
        self.assertEqual(waiting["status"], "running")
        self.assertEqual(waiting["max_wait_ms"], 5000)
        self.assertNotEqual(self.cli("result", job_id, "--wait-ms", "5001", check=False).returncode, 0)
        with subprocess.Popen(
            [self.binary, "--session", self.session, "--json", "result", job_id,
             "--wait-ms", "5000", "--tail", "1"],
            cwd=self.cwd, stdout=subprocess.PIPE, text=True,
        ) as waiter:
            # The supervisor must remain available to other requests during this wait.
            self.assertEqual(self.cli_json("jobs")["jobs"][0]["status"], "running")
            self.cli("exec", "sh('printf done > gate')")
            stdout, _ = waiter.communicate(timeout=10)
            self.assertEqual(waiter.returncode, 0)
        finished = json.loads(stdout)
        self.assertEqual(finished["run_id"], waiting["run_id"])
        self.assertEqual((finished["status"], finished["text"]), ("completed", "done"))

    @unittest.mock.patch.dict(os.environ)
    def test_run_guard_rejects_recycled_job_numbers_after_restart(self):
        os.environ.pop("IRIPPYBOX_STATE_DIR", None)
        original = self.cli_json("bg", "true")
        self.assertTrue(original["run_id_guard"])
        self.wait_for_job(original["id"])
        self.cli("stop")
        os.mkfifo(self.cwd / "gate")
        current = self.cli_json("bg", "cat gate")
        self.assertEqual(current["id"], original["id"])
        self.assertNotEqual(current["run_id"], original["run_id"])
        number = str(current["id"])
        guard = "--run-id=" + current["run_id"]
        stale = "--run-id=" + original["run_id"]
        self.assertEqual(self.cli("result", number, "--run-id=", check=False).returncode, 2)
        self.assertEqual(self.cli_json("exec", f"print(jobs.for_run({number}, {current['run_id']!r}).run_id)")["text"].strip(),
                         current["run_id"])
        failed = self.cli("--json", "exec", f"jobs.for_run({number}, {original['run_id']!r})", check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("different run", json.loads(failed.stdout)["text"])
        reader = self.session + "_reader"
        with unittest.mock.patch.object(self, "session", reader):
            self.cli("exec", "1")
        try:
            for action in [
                ("result", number, "--wait-ms", "5000"),
                ("receipt", number),
                ("cancel", number),
                ("share", number, "--to", reader),
            ]:
                with self.subTest(action=action[0]):
                    failed = self.cli("--json", *action, stale, check=False)
                    self.assertEqual(failed.returncode, 1)
                    self.assertEqual(json.loads(failed.stdout)["error_code"], "run_changed")
                    self.assertNotIn(current["run_id"], failed.stdout)
            self.assertEqual(self.cli_json("result", number, guard)["status"], "running")
            self.cli_json("cancel", number, guard)
            self.assertEqual(self.wait_for_job(current["id"])["status"], "cancelled")
            receipt = self.cli_json("receipt", number, guard)["receipt"]
            self.assertEqual(receipt["run_id"], current["run_id"])
            self.assertTrue(self.cli_json("share", number, guard, "--to", reader)["ok"])
        finally:
            with unittest.mock.patch.object(self, "session", reader):
                self.cli("stop", check=False)

    def test_interrupt_running_shell_and_reuse_interpreter(self):
        self.cli("exec", "answer = 42")
        with subprocess.Popen(
            [str(self.binary), "--session", self.session, "--json", "exec",
             "sh('touch started && exec sleep 30')"],
            cwd=self.cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as cell:
            try:
                deadline = time.monotonic() + 5
                while not (self.cwd / "started").exists():
                    if time.monotonic() >= deadline or cell.poll() is not None:
                        self.fail("shell did not reach its ready marker")
                    time.sleep(0.01)
                busy = self.cli("--json", "exec", "1", check=False)
                self.assertEqual(json.loads(busy.stdout)["error_code"], "busy")
                self.cli("interrupt")
                stdout, stderr = cell.communicate(timeout=5)
                self.assertTrue(json.loads(stdout)["interrupted"], stderr)
                self.assertEqual(json.loads(stdout)["error_code"], "interrupted")
            finally:
                if cell.poll() is None:
                    self.cli("stop", check=False)
        self.assertEqual(self.cli("exec", "answer").stdout.strip(), "42")

    def test_background_cancellation_and_worker_crash_recovery(self):
        def failure(*args):
            result = self.cli("--json", *args, check=False)
            self.assertNotEqual(result.returncode, 0)
            reply = json.loads(result.stdout)
            self.assertFalse(reply["ok"])
            return reply

        self.assertEqual(failure("stop")["error_code"], "no_session")
        job = self.cli_json("bg", "exec sleep 30")
        self.assertEqual(failure("result", "999")["error_code"], "job_not_found")
        self.cli("cancel", str(job["id"]))
        self.assertEqual(self.wait_for_job(job["id"])["status"], "cancelled")
        self.assertEqual(failure("cancel", str(job["id"]))["error_code"], "job_not_running")
        self.assertEqual(failure("exec", "1 / 0")["error_code"], "cell_error")
        crash = failure("exec", "import os; os._exit(7)")
        self.assertEqual(crash["error_code"], "worker_lost")
        self.assertIn("No code was replayed", crash["text"])
        self.assertEqual(self.cli("exec", "40 + 2").stdout.strip(), "42")
        self.assertEqual(self.cli_json("result", str(job["id"]))["status"], "cancelled")

    def test_project_module_cannot_shadow_worker_imports(self) -> None:
        # The worker imports token through tokenize. A project file of that
        # name must not stop it from starting. The standard module stays loaded,
        # and other project modules are still imported from the directory.
        (self.cwd / "token.py").write_text("PROJECT = 'mine'\n", encoding="utf-8")
        (self.cwd / "project_local.py").write_text("VALUE = 42\n", encoding="utf-8")
        reply = self.cli(
            "exec",
            "import token, project_local; print(hasattr(token, 'PROJECT'), project_local.VALUE)",
        )
        self.assertEqual(reply.stdout.strip(), "False 42")

    def test_worker_death_reports_python_stderr(self) -> None:
        crash = self.cli(
            "exec",
            "import os; os.write(2, b'fatal: native library aborted\\n'); os._exit(7)",
            check=False,
        )
        self.assertNotEqual(crash.returncode, 0)
        self.assertIn("No code was replayed", crash.stderr)
        self.assertIn("fatal: native library aborted", crash.stderr)
        self.assertEqual(self.cli("exec", "40 + 2").stdout.strip(), "42")

    def test_values_that_start_with_a_hyphen(self) -> None:
        self.assertEqual(self.cli("exec", "-1 + 3").stdout.strip(), "2")
        self.assertEqual(self.cli("exec", "print('-1')").stdout, "-1\n")
        job = self.cli_json("bg", "printf '%s\\n' '--- FAIL: one' 'ok two'")
        self.wait_for_job(job["id"])
        found = self.cli_json("result", str(job["id"]), "--grep", "--- FAIL")
        self.assertEqual(found["lines"], [{"line": 1, "text": "--- FAIL: one"}])
        # The shell, not the argument parser, rejects a command it cannot run.
        rejected = self.cli_json("bg", "-no-such-command")
        self.assertEqual(self.wait_for_job(rejected["id"])["returncode"], 127)

    def test_reset_clears_python_state_and_stop_closes_session(self) -> None:
        self.cli("exec", "temporary_name = 'present'")
        self.cli("reset")
        missing = self.cli_json("exec", "print(globals().get('temporary_name', 'missing'))")
        self.assertIn("missing", missing["text"])

        stopped = self.cli_json("stop")
        self.assertTrue(stopped["ok"])
        absent = self.cli("jobs", check=False)
        self.assertNotEqual(absent.returncode, 0)


if __name__ == "__main__":
    unittest.main()
