"""Black-box checks for the irippybox CLI and MCP stdio entry point."""

from __future__ import annotations

from contextlib import contextmanager
import functools
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import uuid

from support import Lines

WINDOWS = sys.platform == "win32"
if not WINDOWS:
    import fcntl
    import pwd


REPO_ROOT = Path(__file__).resolve().parents[1]
# A shell command that lasts until this file has content, and then prints it.
GATE = "while [ ! -s gate ]; do sleep 0.02; done; cat gate"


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

        # Scripts read stdout, so an empty search explains itself on stderr.
        empty = self.cli("result", str(job_id), "--grep", "^needle")
        self.assertEqual(empty.stdout.strip(), "")
        self.assertIn('No stdout line contains "^needle"', empty.stderr)
        self.assertEqual(self.cli("result", str(job_id), "--stderr").stdout, "warning\n")
        cell = self.cli("exec", f"hits = jobs[{job_id}].grep('^needle'); print(bool(hits)); hits")
        self.assertTrue(cell.stdout.startswith("False\n<No stdout line contains"), cell.stdout)

        jobs = self.cli_json("jobs")
        listed = next(job for job in jobs["jobs"] if job["id"] == job_id)
        self.assertEqual(listed["status"], "completed")

    def test_bounded_result_wait_preserves_active_job_and_wakes_on_exit(self):
        job = self.cli_json("bg", GATE)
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
        current = self.cli_json("bg", GATE)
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


class Agent:
    """One MCP connection, as an agent host opens it for a conversation."""

    def __init__(self, argv, cwd, env):
        self.process = subprocess.Popen([*map(str, argv)], cwd=cwd, env=env, text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.index = 0
        self.replies = {}
        self.lines = Lines(self.process.stdout)

    def send(self, name, **arguments):
        self.index += 1
        assert self.process.stdin
        self.process.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": self.index, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}) + "\n")
        self.process.stdin.flush()
        return self.index

    def receive(self, index):
        while index not in self.replies:
            line = self.lines.get(15)
            if not line:
                raise AssertionError(f"no reply to call {index}")
            reply = json.loads(line)
            self.replies[reply["id"]] = reply
        return self.replies.pop(index)

    def call(self, name, **arguments):
        return self.receive(self.send(name, **arguments))["result"]

    def run(self, code, **arguments):
        return self.call("execute", code=code, **arguments)["content"][0]["text"]

    def sessions(self, **arguments):
        return self.call("sessions", **arguments)["_meta"]["irippybox/details"]

    def close(self):
        assert self.process.stdin
        self.process.stdin.close()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.lines.close()


class SessionCase(unittest.TestCase):
    """A folder whose sessions end with the test."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="irippybox-sessions-")
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name).resolve()
        self.binary = executable()
        hosts = ("CLAUDE_CODE_SESSION_ID", "GEMINI_SESSION_ID", "GROK_SESSION_ID")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("IRIPPYBOX_") and key not in hosts}
        self.addCleanup(self.stop_all)

    def cli(self, *args, chat=None, check=True):
        env = {**self.env, **({"CLAUDE_CODE_SESSION_ID": chat} if chat else {})}
        result = subprocess.run([self.binary, "--json", *args], cwd=self.cwd, env=env, text=True,
                                capture_output=True, timeout=15, check=check)
        return json.loads(result.stdout)

    def stop_all(self):
        for name in self.cli("sessions")["sessions"]:
            self.cli(f"--session={name}", "stop", check=False)

    def copy_of_program(self):
        """A copy for sessions of this test, in a folder of its own."""
        # Windows can hold the file of a program for a moment after its end.
        directory = tempfile.TemporaryDirectory(prefix="irippybox-copy-", ignore_cleanup_errors=WINDOWS)
        self.addCleanup(directory.cleanup)
        self.addCleanup(self.stop_all)
        return Path(shutil.copy2(self.binary, Path(directory.name).resolve() / self.binary.name))

    def agent(self, chat=None, *args, binary=None, **env):
        if chat:
            env["CLAUDE_CODE_SESSION_ID"] = chat
        agent = Agent([binary or self.binary, *args, "mcp"], self.cwd, {**self.env, **env})
        self.addCleanup(agent.close)
        return agent

    def idle(self):
        """The only session answered and runs no cell. A busy computer can make it miss the answer."""
        text = self.cli("sessions")["text"]
        return "used by" in text and "running a cell" not in text

    def until(self, condition, message, seconds=8):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.02)


@functools.cache
def lister():
    """A PowerShell that lists the sleeps for each line it gets. It takes long to start."""
    script = ("while ($null -ne [Console]::In.ReadLine()) { Get-CimInstance Win32_Process -Filter \"Name='sleep.exe'\" "
              "| ForEach-Object { \"$($_.ProcessId) sleep $($_.CommandLine)\" }; '' }")
    process = subprocess.Popen(["powershell", "-NoProfile", "-Command", script], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    # This closes its input, which ends it.
    unittest.addModuleCleanup(process.__exit__, None, None, None)
    return process


def running(marker):
    """The processes whose command line has this marker, without their shells."""
    if WINDOWS:
        lister().stdin.write("\n")
        lister().stdin.flush()
        listing = list(iter(lister().stdout.readline, "\n"))
    else:
        listing = subprocess.run(["ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True,
                                 check=True).stdout.splitlines()
    rows = [line.split() for line in listing]
    return [int(pid) for pid, *argv in rows if argv[:1] == ["sleep"] and marker in argv]


def run_folder():
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".irippybox/run"


def addresses():
    """The addresses on which sessions listen."""
    if sys.platform == "linux":
        return [word[1:] for word in Path("/proc/net/unix").read_text().split() if word.startswith("@")]
    return [path.name.removesuffix(".lock").partition(".")[2] for path in run_folder().glob("*.lock")]


@contextmanager
def listening(address):
    """Take the place of a session."""
    with socket.socket(socket.AF_UNIX) as listener:
        if sys.platform == "linux":
            listener.bind("\0" + address)
            listener.listen()
            yield listener
            return
        digest = hashlib.sha256(address.encode()).hexdigest()[:16]
        lock, name = run_folder() / f"{digest}.{address}.lock", run_folder() / f"{digest}.sock"
        with open(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            listener.bind(str(name))
            listener.listen()
            try:
                yield listener
            finally:
                name.unlink()
                lock.unlink()


class LifetimeTests(SessionCase):
    """What a session starts with, what it ends and what it says about it."""

    def marker(self):
        # A sleep of this length is ours, and it ends by itself.
        return f"60.{uuid.uuid4().int % 10**12:012}"

    def test_stop_ends_the_session_and_its_processes_before_it_returns(self):
        marker = self.marker()
        for turn in range(12):
            self.cli("--session=loop", "exec",
                     f"import subprocess; child = subprocess.Popen(['sleep', '{marker}'])\nkept = {turn}")
            self.cli("--session=loop", "stop")
            self.assertEqual(self.cli("sessions")["sessions"], [], turn)
            self.until(lambda: not running(marker), "stop left a subprocess", 1)
        self.assertEqual(self.cli("--session=loop", "exec", "'kept' in globals()")["text"], "False")

    def test_stop_ends_what_a_finished_job_left_running(self):
        marker = self.marker()
        self.cli("--session=left", "exec", f"sh('sleep {marker} >/dev/null 2>&1 & echo done').id")
        self.until(lambda: running(marker), "the child did not start")
        jobs = self.cli("--session=left", "jobs")
        self.assertIn("1 background process of it still runs", jobs["text"])
        self.cli("--session=left", "cancel", "1")
        self.until(lambda: not running(marker), "cancel left the child")
        self.cli("--session=left", "exec", f"sh('sleep {marker} >/dev/null 2>&1 & echo done').id")
        self.until(lambda: running(marker), "the second child did not start")
        self.cli("--session=left", "stop")
        self.until(lambda: not running(marker), "stop left the child")

    @unittest.skipUnless(WINDOWS, "only Windows has job objects")
    def test_a_new_session_says_whether_it_ends_with_its_agent(self):
        # An agent that keeps its programs in a job object, which ends with it.
        agent = """
import ctypes, subprocess, sys
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.CreateJobObjectW.restype = kernel.GetCurrentProcess.restype = ctypes.c_void_p
job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
limits = bytearray(144)
limits[16:20] = int(sys.argv[1], 16).to_bytes(4, "little")
assert kernel.SetInformationJobObject(job, 9, bytes(limits), len(limits)), ctypes.get_last_error()
assert kernel.AssignProcessToJobObject(job, ctypes.c_void_p(kernel.GetCurrentProcess())), ctypes.get_last_error()
subprocess.run(sys.argv[2:], check=True)
"""
        ends = "ends with the program that started it"
        kill_on_close, breakaway = 0x2000, 0x800
        for name, flags, bound in (("bound", kill_on_close, True), ("free", kill_on_close | breakaway, False)):
            with self.subTest(name):
                result = subprocess.run([sys.executable, "-c", agent, hex(flags), str(self.binary), "--json",
                                         f"--session={name}", "exec", "1"], cwd=self.cwd, env=self.env, text=True,
                                        capture_output=True, timeout=15, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                note = json.loads(result.stdout)["session_note"]
                self.assertIn("Shell commands run in ", note)
                self.assertEqual(ends in note, bound, note)
                if bound:
                    self.until(lambda: name not in self.cli("sessions")["sessions"], "the session outlived its agent")
                else:
                    self.assertIn(name, self.cli("sessions")["sessions"])

    @unittest.skipIf(WINDOWS, "Windows does not move or delete the folder of a running program")
    def test_a_moved_or_deleted_folder_keeps_its_session_within_reach(self):
        top, folder = self.cwd, self.cwd / "project"
        folder.mkdir()
        self.cwd = folder
        self.cli("--session=moved", "exec", "kept = 1")
        folder.rename(top / "renamed")
        folder.mkdir()
        try:
            refused = self.cli("--session=moved", "exec", "1", check=False)
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["error_code"], "folder_replaced")
            self.assertRegex(self.cli("sessions", "--all")["text"], rf"(?m)^moved in {top}/")
            self.cli("--session=moved", "stop")
            self.cli("--session=moved", "exec", "1")
            shutil.rmtree(folder)
            self.cwd = top
            rows = [row for row in self.cli("sessions", "--all")["details"] if str(top) in row["folder"]]
            self.assertEqual([(row["name"], row["folder_exists"]) for row in rows], [("moved", False)])
            missing = self.cli("--session=other", "stop", "--folder", str(folder), check=False)
            self.assertEqual(missing["error_code"], "no_session")
            self.cli("--session=moved", "stop", "--folder", str(folder))
            self.assertNotIn(str(top), self.cli("sessions", "--all")["text"])
        finally:
            self.cwd = top

    def test_a_session_keeps_its_interpreter_and_says_so(self):
        self.cli("--session=python", "exec", "kept = 1")
        other = self.cwd / "python3"
        other.symlink_to(os.path.realpath(sys.executable))
        self.env["IRIPPYBOX_PYTHON"] = str(other)
        refused = self.cli("--session=python", "exec", "kept", check=False)
        self.assertEqual(refused["error_code"], "python_differs")
        self.assertIn(str(other), refused["text"])
        del self.env["IRIPPYBOX_PYTHON"]
        self.assertEqual(self.cli("--session=python", "exec", "kept")["text"], "1")

    @unittest.skipIf(WINDOWS, "the old Python is a script with an interpreter line")
    def test_an_old_python_is_named_with_what_is_needed(self):
        old = self.cwd / "old-python"
        old.write_text(f"#!{sys.executable}\nimport sys\nsys.version_info, sys.version = (3, 9, 6), '3.9.6 (old)'\n"
                       "exec(sys.argv[sys.argv.index('-c') + 1])\n")
        old.chmod(0o755)
        self.env["IRIPPYBOX_PYTHON"] = str(old)
        for command in (["exec", "1"], ["doctor"]):
            text = self.cli("--session=old", *command, check=False)["text"]
            self.assertIn("irippybox needs Python 3.11 or newer.", text)
            self.assertIn("is Python 3.9.6", text)

        # A newer one that appears on PATH is used at once, without a stop.
        del self.env["IRIPPYBOX_PYTHON"]
        path, folder = self.env["PATH"], self.cwd / "tools"
        folder.mkdir()
        (folder / "python3").symlink_to(old)
        self.env["PATH"] = f"{folder}:{path}"
        self.assertIn("is Python 3.9.6", self.cli("--session=old", "exec", "1", check=False)["text"])
        self.env["PATH"] = f"{Path(sys.executable).parent}:{path}"
        self.assertEqual(self.cli("--session=old", "exec", "6 * 7")["text"], "42")

        # A session that has a job stays, whatever happens to Python.
        self.env["PATH"] = f"{folder}:{path}"
        self.cli("--session=job", "bg", "echo kept")
        self.assertFalse(self.cli("--session=job", "exec", "1", check=False)["ok"])
        self.until(lambda: self.cli("--session=job", "result", "1").get("status") == "completed", "job is gone")

    def test_a_command_inside_a_shared_session_uses_that_session(self):
        first, second = self.agent("chat-one"), self.agent("chat-two")
        first.run("where = 'shared'", session="team")
        first.run("where = 'own session of the first'")
        binary = self.binary.as_posix()
        command = f"{binary} exec 'print(1)'; {binary} --json jobs"
        inside = second.run(f"job = bg({command!r}); 0", session="team")
        self.assertIn("0", inside)
        self.until(lambda: self.cli("--session=team", "result", "1").get("status") != "running", "job hangs")
        text = second.run("print(jobs[1].stdout)", session="team")
        self.assertIn('"text":"job 1: running"', text)
        # The shared session has this job, and the first agent's own has none.
        own = second.run(f"job = bg({f'{binary} --session=own jobs'!r}); 0", session="team")
        self.assertIn("0", own)
        self.until(lambda: self.cli("--session=team", "result", "2").get("status") != "running", "job hangs")
        self.assertIn("any agent can use", second.run("print(jobs[2].stderr)", session="team"))

    @unittest.skipIf(WINDOWS, "Windows passes on only the handles that a program chooses")
    def test_the_session_does_not_hold_descriptors_of_its_starter(self):
        with open(self.cwd / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            subprocess.run([self.binary, "--session=fds", "exec", "1"], cwd=self.cwd, env=self.env,
                           pass_fds=[lock.fileno()], capture_output=True, timeout=15, check=True)
        with open(self.cwd / "lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.cli("--session=fds", "stop")
        piped = subprocess.run(["sh", "-c", '"$1" --session=fds exec 1 3>&1 | cat', "sh", self.binary],
                               cwd=self.cwd, env=self.env, capture_output=True, timeout=10, check=True)
        self.assertEqual(piped.stdout, b"1\n")

    @unittest.skipIf(WINDOWS, "Windows has no such signals")
    def test_the_session_does_not_inherit_ignored_or_blocked_signals(self):
        launcher = ("import os, signal, sys\n"
                    "for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP):\n"
                    "    signal.signal(number, signal.SIG_IGN)\n"
                    "signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGINT, signal.SIGTERM])\n"
                    "os.execv(sys.argv[1], sys.argv[1:])")
        subprocess.run([sys.executable, "-c", launcher, self.binary, "--session=signals", "exec", "1"],
                       cwd=self.cwd, env=self.env, capture_output=True, timeout=15, check=True)
        # A new program keeps the ignored and blocked signals of its starter.
        probe = ("import signal; print(signal.pthread_sigmask(signal.SIG_BLOCK, []), [number for number in (1, 2, 3, 15) "
                 "if signal.getsignal(number) == signal.SIG_IGN])")
        state = self.cli("--session=signals", "exec",
                         f"import sys; print(sh([sys.executable, '-c', {probe!r}]).stdout)")["text"]
        self.assertEqual(state.strip(), "set() []")
        agent = self.agent(None, "--session=signals")
        call = agent.send("execute", code="open('started', 'w').close()\nimport time; time.sleep(30)")
        self.until((self.cwd / "started").exists, "the cell did not start")
        self.cli("--session=signals", "interrupt")
        self.assertIn("KeyboardInterrupt", agent.receive(call)["result"]["content"][0]["text"])

    def test_an_interrupt_ends_the_programs_of_the_cell(self):
        marker, earlier = self.marker(), self.marker()
        agent = self.agent(None, "--session=programs")
        agent.run(f"import asyncio, os, subprocess\nother = subprocess.Popen(['sleep', '{earlier}'])")
        # The second command keeps the shell running beside the program.
        command = f"sleep {marker} & rem" if WINDOWS else f"sleep {marker}; true"
        for start in (f"subprocess.run('{command}', shell=True)",
                      f"os.system('{command}')",
                      f"await (await asyncio.create_subprocess_shell('{command}')).wait()"):
            with self.subTest(start=start):
                call = agent.send("execute", code=f"after = False\n{start}\nafter = True")
                self.until(lambda: running(marker), "the program did not start")
                self.cli("--session=programs", "interrupt")
                self.assertIn("KeyboardInterrupt", agent.receive(call)["result"]["content"][0]["text"])
                self.until(lambda: not running(marker), "the program still runs")
                self.assertEqual(agent.run("after").strip(), "False")
        self.assertTrue(running(earlier), "an earlier program was stopped too")

    def test_the_end_of_python_is_noticed_at_once_and_explained(self):
        if WINDOWS:
            cases = (("import subprocess, os; subprocess.Popen(['sleep', '12']); os.kill(os.getpid(), 9)",
                      "exited with code 9"),
                     ("import ctypes; ctypes.windll.ntdll.NtTerminateProcess(ctypes.c_void_p(-1), 0xC0000005 - (1 << 32))",
                      "access violation"))
        else:
            cases = (("import os, time\nif os.fork() == 0: time.sleep(12)\ntime.sleep(0.2); os.kill(os.getpid(), 9)",
                      "SIGKILL"),
                     # A core limit of 1 keeps the crash reporter of the system out.
                     ("import os, resource; resource.setrlimit(resource.RLIMIT_CORE, (1, 1)); os.kill(os.getpid(), 11)",
                      "SIGSEGV"))
        cases += (("import os; os.write(2, b'last words\\n'); os._exit(3)", "exited with code 3"),)
        lost = {}
        for code, reason in cases:
            with self.subTest(reason=reason):
                before = time.monotonic()
                lost = self.cli("--session=lost", "exec", code, check=False)
                self.assertLess(time.monotonic() - before, 6)
                self.assertEqual(lost["error_code"], "worker_lost")
                self.assertIn(reason, lost["text"])
        self.assertIn("last words", lost["text"])

    def test_the_next_caller_hears_that_python_was_replaced(self):
        code = "import signal\nkept = 1\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\nwhile True: pass"
        with self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run([self.binary, "--session=forced", "exec", code], cwd=self.cwd, env=self.env,
                           capture_output=True, timeout=2)
        # An abandoned cell gets a second to end by itself.
        self.until(self.idle, "the cell still runs")
        after = subprocess.run([self.binary, "--session=forced", "exec", "'kept' in globals()"], cwd=self.cwd,
                               env=self.env, text=True, capture_output=True, timeout=20, check=True)
        self.assertEqual(after.stdout, "False\n")
        self.assertIn("variables", after.stderr)

    def test_a_call_waits_while_an_ended_python_is_removed(self):
        # The child keeps the output open, which makes the removal take longer.
        child = "import subprocess; subprocess.Popen(['sleep', '5'])" if WINDOWS else "if os.fork() == 0: time.sleep(5)"
        code = (f"import os, pathlib, time\n{child}\n"
                "pathlib.Path('started{}').touch(); time.sleep(0.1); os._exit(3)")
        for turn in range(8):
            cell = subprocess.Popen([self.binary, "--session=removed", "exec", code.format(turn)], cwd=self.cwd,
                                    env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.until((self.cwd / f"started{turn}").exists, "the cell does not run")
                self.until(self.idle, "the cell still runs")
                self.assertEqual(self.cli("--session=removed", "exec", "6 * 7")["text"].strip(), "42")
            finally:
                cell.kill()
                cell.wait()

    def test_an_agent_hears_that_its_session_is_a_new_one(self):
        agent = self.agent("chat-one")
        self.assertNotIn("ended", agent.run("kept = 1"))
        self.cli(f"--session={agent.sessions()['own']}", "stop")
        self.assertIn("ended after your last cell", agent.run("print('back')"))
        self.assertNotIn("ended", agent.run("print('again')"))

    def test_native_output_belongs_to_the_reply(self):
        command = "echo child& echo error>&2" if WINDOWS else "echo child; echo error >&2"
        reply = self.cli("--session=native", "exec",
                         f"import subprocess\nprint('python')\n_ = subprocess.run('{command}', shell=True)")
        self.assertEqual(reply["text"],
                         "python\n[Output of subprocesses and native code]\nchild\nerror")
        self.assertEqual(self.cli("--session=native", "exec", "print('next')")["text"].strip(), "next")

    def test_input_has_nobody_to_ask_and_exit_changes_nothing(self):
        for _ in range(2):
            asked = self.cli("--session=input", "exec", "input()", check=False)
            self.assertIn("EOFError", asked["text"])
            self.cli("--session=input", "exec", "exit()", check=False)

    def test_a_closed_output_pipe_is_no_failure(self):
        for command in (["exec", "print('é€' * 100000)"], ["sessions"]):
            process = subprocess.Popen([self.binary, "--session=pipe", *command], cwd=self.cwd, env=self.env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            process.stdout.close()
            errors = process.stderr.read().decode()
            process.stderr.close()
            self.assertEqual(process.wait(timeout=15), 0, errors)
            self.assertNotIn("panicked", errors)

    def test_a_byte_order_mark_does_not_break_source(self):
        shown = subprocess.run([self.binary, "--session=mark", "exec", "-"], cwd=self.cwd, env=self.env,
                               input=b"\xef\xbb\xbf6 * 7", capture_output=True, timeout=15, check=True)
        self.assertEqual(shown.stdout, b"42\n")
        folder = self.cwd / ".irippybox" / "recipes"
        folder.mkdir(parents=True)
        (folder / "marked.py").write_bytes(b"\xef\xbb\xbfprint('marked')")
        self.assertEqual(self.cli("--session=mark", "run", "marked")["text"].strip(), "marked")

    def test_a_job_cannot_wait_for_an_editor(self):
        self.env.update(EDITOR="cat", GIT_EDITOR="cat", PAGER="less")
        text = self.cli("--session=editor", "exec",
                        "print(sh('echo $EDITOR $GIT_EDITOR $PAGER $GIT_TERMINAL_PROMPT; PAGER=mine; echo $PAGER').stdout)")
        self.assertEqual(text["text"].split(), ["true", "true", "cat", "0", "mine"])
        chosen = self.cli("--session=editor", "exec",
                          "import os; os.environ['EDITOR'] = 'ed'\nprint(sh('echo $EDITOR').stdout)")
        self.assertEqual(chosen["text"].strip(), "ed")

    @unittest.skipIf(WINDOWS, "Windows has no process sessions")
    def test_cancel_ends_a_job_whose_descendant_left_its_group(self):
        marker = self.marker()
        leave = "import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])"
        self.cli("--session=group", "bg", f"python3 -c '{leave}' sleep {marker} & sleep {marker}")
        self.until(lambda: len(running(marker)) == 2, "the job did not start")
        try:
            self.cli("--session=group", "cancel", "1")
            self.until(lambda: self.cli("--session=group", "result", "1")["status"] != "running",
                       "the job is still running", 4)
        finally:
            for pid in running(marker):
                os.kill(pid, 9)

    def test_a_search_shows_the_match_in_a_very_long_line(self):
        self.cli("--session=long", "exec",
                 "sh(['python3', '-c', 'print(\"a\" * 100000 + \"NEEDLE ERROR: x\" + \"b\" * 100000)']).id")
        self.assertIn("NEEDLE ERROR: x", self.cli("--session=long", "result", "1", "--grep", "NEEDLE")["text"])


class SessionChoiceTests(SessionCase):
    """Agents have their own session by default and share one on purpose."""

    def test_two_agents_of_one_client_are_separate_and_a_restart_finds_its_session(self):
        first, second = self.agent("chat-one"), self.agent("chat-two")
        first.run("value = 'first'")
        second.run("value = 'second'")
        self.assertEqual(first.run("print(value)").strip(), "first")
        own = first.sessions()["own"]
        self.assertRegex(own, r"^claude-[0-9a-f]{8}$")
        self.assertNotEqual(own, second.sessions()["own"])
        restarted = self.agent("chat-one")
        self.assertEqual(restarted.run("print(value)").strip(), "first")
        # The agent's shell commands reach the same session as its MCP tools.
        self.assertEqual(self.cli("exec", "print(value)", chat="chat-one")["text"].strip(), "first")
        self.assertEqual(self.cli("--session=own", "exec", "print(value)", chat="chat-two")["text"].strip(), "second")
        unknown = self.cli("--session=own", "jobs", check=False)
        self.assertIn("cannot tell which agent", unknown["text"])

    def test_hosts_without_a_conversation_id_still_get_one_session_per_connection(self):
        # One host process can hold several chats, and a nested host inherits
        # the ID of the agent that started it.
        first, second = self.agent(), self.agent()
        # Both start at once, so either can be the first to take the plain name.
        names = sorted(agent.sessions()["own"] for agent in (first, second))
        self.assertEqual(names[1], names[0] + "-2")
        inherited = {**self.env, "CLAUDE_CODE_SESSION_ID": "outer"}
        probe = ("import json,subprocess,sys;call={'jsonrpc':'2.0','id':1,'method':'tools/call',"
                 "'params':{'name':'sessions','arguments':{}}};"
                 "print(subprocess.run(sys.argv[1:],input=json.dumps(call)+chr(10),text=True,"
                 "capture_output=True).stdout)")
        nested = subprocess.run([sys.executable, "-c", probe, str(self.binary), "mcp"], cwd=self.cwd,
                                env=inherited, text=True, capture_output=True, timeout=15, check=True)
        own = json.loads(nested.stdout)["result"]["_meta"]["irippybox/details"]["own"]
        self.assertNotEqual(own, self.agent("outer").sessions()["own"])

    def test_agents_join_a_shared_session_and_return(self):
        first, second = self.agent("one"), self.agent("two")
        mine = first.sessions()["own"]
        first.run("value = 'private'")
        moved = first.call("sessions", use="team")["content"][0]["text"]
        self.assertIn("now in team, a new session", moved)
        first.run("value = 'shared'")
        joined = second.call("sessions", use="team")["content"][0]["text"]
        self.assertIn(f"Also used by {mine}", joined)
        reply = second.call("execute", code="print(value)")
        self.assertIn("shared", reply["content"][0]["text"])
        self.assertIn(f"you share this session's variables and jobs with {mine}", reply["content"][0]["text"])
        self.assertEqual(reply["content"][1]["text"], "[session team]")
        self.assertNotIn("you share", second.run("print(value)"))
        listed = first.call("sessions")["content"][0]["text"]
        self.assertIn("team (current): used by ", listed)
        self.assertIn(f"{mine} (your own): used by you", listed)
        first.call("sessions", use="own")
        self.assertEqual(first.run("print(value)").strip(), "private")
        self.assertTrue(first.call("sessions", use="../bad")["isError"])
        self.assertEqual(first.sessions()["current"], mine)

    def test_one_call_can_use_another_session_without_moving(self):
        agent = self.agent("one")
        agent.run("value = 1")
        agent.run("value = 2", session="review")
        self.assertEqual(agent.run("print(value)").strip(), "1")
        self.assertEqual(agent.run("print(value)", session="review").strip(), "2")
        self.assertEqual(agent.run("print(value)", session="own").strip(), "1")
        agent.run("job = bg('echo there')", session="review")
        self.assertEqual(agent.call("jobs")["structuredContent"]["jobs"], [])
        there = agent.call("jobs", session="review")["structuredContent"]
        self.assertEqual((len(there["jobs"]), there["session"]), (1, "review"))

    def test_a_slow_cell_holds_up_only_its_own_session(self):
        agent = self.agent("one")
        gate = self.cwd / "gate"
        slow = agent.send("execute", code=f"import os, time\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.02)\nprint('slow')")
        self.assertEqual(agent.run("print('quick')", session="other").strip(), "quick")
        self.assertNotIn(slow, agent.replies)
        gate.touch()
        self.assertEqual(agent.receive(slow)["result"]["content"][0]["text"].strip(), "slow")

    def test_an_agent_must_insist_before_it_disturbs_another(self):
        first = self.agent("one", "--session", "team")
        second = self.agent("two", IRIPPYBOX_SESSION="team")
        mine = first.sessions()
        self.assertEqual(mine["current"], "team")
        gate = self.cwd / "gate"
        running = first.send("execute", code=f"kept = 1\nimport os, time\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.02)")
        deadline = time.monotonic() + 10
        while "running a cell for" not in second.call("sessions")["content"][0]["text"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        busy = second.call("execute", code="1")
        self.assertIn(f"busy with a cell from {mine['own']}", busy["content"][0]["text"])
        refused = second.call("interrupt")
        self.assertEqual(refused["structuredContent"]["error_code"], "others_present")
        gate.touch()
        self.assertFalse(first.receive(running)["result"]["isError"])
        refused = second.call("reset")
        self.assertTrue(refused["isError"])
        self.assertIn(mine["own"], refused["structuredContent"]["text"])
        self.assertIn("1", first.run("print(kept)"))
        self.assertFalse(second.call("reset", force=True)["isError"])
        lost = first.call("execute", code="print('kept' in globals())")["content"][0]["text"]
        self.assertIn("False", lost)
        self.assertIn("reset this session, your variables are gone", lost)
        # With nobody else's variables at stake, no force is needed.
        first.run("alone = 1", session="own")
        self.assertFalse(first.call("reset", session="own")["isError"])

    def test_a_watch_stays_with_the_session_of_its_job(self):
        agent = self.agent("one")
        gate = self.cwd / "gate"
        agent.run(f"job = bg('until test -e {gate.as_posix()}; do sleep 0.02; done')")
        watched = agent.call("result", id=1, watch=True)
        self.assertIn("watching", watched["content"][1]["text"])
        agent.call("sessions", use="team")
        agent.run("job = bg('true')")
        gate.touch()
        deadline = time.monotonic() + 10
        while agent.call("jobs", session="own")["structuredContent"]["jobs"][0]["status"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertNotIn("completions", agent.call("jobs")["structuredContent"])

    def test_builds_with_the_same_version_can_be_told_apart(self):
        other = self.copy_of_program()
        # Bytes after the program do not change how it runs, only its identity.
        with other.open("ab") as file:
            file.write(b"another build")
        builds = [hashlib.sha256(path.read_bytes()).hexdigest()[:8] for path in (self.binary, other)]
        for path, build in zip((self.binary, other), builds, strict=True):
            shown = subprocess.run([path, "--version"], text=True, capture_output=True, timeout=10, check=True)
            self.assertRegex(shown.stdout, rf"^irippybox \S+ \(build {build}\)\n$")
        self.assertEqual(self.cli("doctor")["build"], builds[0])
        subprocess.run([other, "--session=theirs", "exec", "1"], cwd=self.cwd, env=self.env,
                       capture_output=True, timeout=15, check=True)
        self.cli("--session=mine", "exec", "1")
        lines = {line.split(":")[0]: line for line in self.cli("sessions")["text"].splitlines()}
        self.assertIn(f"runs another irippybox build ({builds[1]}, this one is {builds[0]})", lines["theirs"])
        self.assertNotIn("build", lines["mine"])

    @unittest.skipIf(WINDOWS, "Python has no Unix sockets on Windows")
    def test_a_session_without_details_says_whether_it_is_old_or_slow(self):
        probe = "probe_" + uuid.uuid4().hex
        self.cli(f"--session={probe}", "exec", "1")
        prefix = next(word for word in addresses() if word.endswith(probe)).removesuffix(probe)
        for name, answer, expected in (("old", b'{"ok":false,"text":"unknown operation"}\n', "older irippybox version"),
                                       ("slow", None, "did not answer in time")):
            with self.subTest(session=name), listening(prefix + name) as listener:
                process = subprocess.Popen([self.binary, "sessions"], cwd=self.cwd, env=self.env,
                                           text=True, stdout=subprocess.PIPE)
                connection, _ = listener.accept()
                with connection:
                    if answer:
                        connection.recv(4096)
                        connection.sendall(answer)
                    text, _ = process.communicate(timeout=15)
                line = next(line for line in text.splitlines() if line.startswith(name))
                self.assertIn(expected, line)

    def test_a_server_survives_an_upgrade_of_its_executable(self):
        installed = self.copy_of_program()
        agent = self.agent("one", binary=installed)
        self.assertTrue(agent.sessions()["own"])
        newer = installed.with_name("irippybox.new")
        shutil.copy2(self.binary, newer)
        if WINDOWS:
            # A running program can be renamed there, but not replaced.
            installed.rename(installed.with_name("irippybox.old"))
        os.replace(newer, installed)
        self.assertEqual(agent.run("print(6 * 7)").strip(), "42")


if __name__ == "__main__":
    unittest.main()
