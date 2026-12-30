"""Black-box tests for private completion routes through a stand-in mairc binary."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest
import uuid

from support import WINDOWS, daemons, program


REPO_ROOT = Path(__file__).resolve().parents[1]
GRANT = "0123456789abcdef" * 4

# Logs the grant and the arguments of each call, answers the route check with a
# deadline ten minutes ahead and otherwise exits with the code the test wrote.
STUB = """
import json, pathlib, sys
log = pathlib.Path({log!r})
grant = sys.stdin.readline().strip()
with (log / "calls").open("a") as calls:
    print(grant, *sys.argv[1:], file=calls)
if sys.argv[1:3] == ["notify", "--check"]:
    print(json.dumps({{"items": [], "cursor": 0, "deadline_ms": {deadline}}}))
    sys.exit()
code = log / "code"
sys.exit(int(code.read_text()) if code.exists() else 0)
"""


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configured = os.environ.get("IRIPPYBOX_BIN")
        path = Path(configured) if configured else REPO_ROOT / "target" / "debug" / "irippybox"
        cls.binary = path.expanduser().resolve()
        if not cls.binary.is_file():
            raise AssertionError(f"irippybox executable not found at {cls.binary}")

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-route-")
        self.root = Path(self.temp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.cwd = self.root / "cwd"
        self.cwd.mkdir()
        self.log = self.root / "log"
        self.log.mkdir()
        deadline = int(time.time() * 1000) + 600_000
        self.stub = program(self.root / "mairc", STUB.format(log=str(self.log), deadline=deadline))
        self.env = os.environ.copy()
        for key in ("IRIPPYBOX_JOB_TTL_SECS", "IRIPPYBOX_MAX_JOBS", "IRIPPYBOX_PROFILE", "IRIPPYBOX_SESSION"):
            self.env.pop(key, None)
        self.env["IRIPPYBOX_STATE_DIR"] = str(self.state_dir)
        self.env["IRIPPYBOX_MAIRC"] = str(self.stub)
        self.name = "route_" + uuid.uuid4().hex[:8]

    def tearDown(self) -> None:
        self.call("stop", check=False)
        self.temp.cleanup()

    def call(self, command: str, *args: str, check: bool = True, stdin: str | None = None, env=None) -> dict:
        argv = [str(self.binary), "--session", self.name, "--json", command, *args]
        completed = subprocess.run(
            argv,
            cwd=self.cwd,
            env=self.env if env is None else env,
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        try:
            response = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            self.fail(f"no JSON from {argv!r}\nstdout: {completed.stdout}\nstderr: {completed.stderr} ({error})")
        if check and (completed.returncode != 0 or not response.get("ok")):
            self.fail(f"command failed: {argv!r}\n{response}\n{completed.stderr}")
        return response

    def calls(self) -> list[str]:
        path = self.log / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def script(self, code: int) -> None:
        # Replace the file in one step so the stub never reads a half-written code.
        fresh = self.log / "code.new"
        fresh.write_text(f"{code}\n")
        fresh.replace(self.log / "code")

    def notice(self, job_id: int) -> dict:
        jobs = self.call("jobs")["jobs"]
        return next(job for job in jobs if job["id"] == job_id).get("notice") or {}

    def wait_notice(self, job_id: int, state: str, timeout: float = 15) -> dict:
        deadline = time.monotonic() + timeout
        notice = {}
        while time.monotonic() < deadline:
            notice = self.notice(job_id)
            if notice.get("state") == state:
                return notice
            time.sleep(0.05)
        self.fail(f"notice of job {job_id} stayed {notice} instead of {state}")

    def stored(self) -> str:
        # The lock file is empty, and on Windows only its holder can read it.
        return "".join(
            path.read_text(errors="replace")
            for path in self.state_dir.rglob("*") if path.is_file() and path.name != "lock"
        )

    def test_route_is_refused_when_delivery_is_not_configured(self) -> None:
        env = dict(self.env)
        del env["IRIPPYBOX_MAIRC"]
        refused = self.call("route", "build", stdin=GRANT + "\n", check=False, env=env)
        self.assertFalse(refused["ok"])
        self.assertIn("not configured", refused["text"])
        self.assertEqual(self.calls(), [])

    def test_bad_labels_and_grants_never_reach_mairc(self) -> None:
        for label, grant in (("has space", GRANT), ("build", GRANT.upper()), ("build", "short")):
            refused = self.call("route", label, stdin=grant + "\n", check=False)
            self.assertFalse(refused["ok"], refused)
        self.assertEqual(self.calls(), [])
        unknown = self.call("bg", "--route", "nobody", "true", check=False)
        self.assertIn("not registered", unknown["text"])

    def test_a_routed_job_sends_one_report_and_the_grant_stays_private(self) -> None:
        ready = self.call("route", "build", stdin=GRANT + "\n")
        self.assertEqual(ready["route"], "build")
        self.assertTrue(ready["durable"])
        self.assertNotIn(GRANT, json.dumps(ready))
        self.assertIn(GRANT, self.stored(), "the grant is kept for a restart until the report is accepted")

        started = self.call("bg", "--route", "build", "env; printf 'local result\\n'")
        job_id = started["id"]
        notice = self.wait_notice(job_id, "delivered")
        self.assertEqual(notice["route"], "build")
        self.assertEqual(notice["report"], "completed")
        self.assertEqual(notice["update"], started["run_id"] + ".end")

        log = self.calls()
        self.assertEqual(len(log), 2, log)
        self.assertEqual(log[0], f"{GRANT} notify --check")
        prefix = f"{GRANT} notify --status completed --update {started['run_id']}.end job {job_id} completed exit 0 "
        self.assertTrue(log[1].startswith(prefix), log)
        self.assertRegex(log[1], r" \d+ ms$")

        output = self.call("result", str(job_id), "--offset", "0")["text"]
        self.assertIn("local result", output)
        replies = [
            output,
            json.dumps(self.call("jobs")),
            json.dumps(self.call("receipt", str(job_id))),
            json.dumps(self.call("resume")),
        ]
        for reply in replies:
            self.assertNotIn(GRANT, reply)
        self.assertNotIn(GRANT, self.stored(), "a delivered route leaves no grant behind")

        reused = self.call("bg", "--route", "build", "true", check=False)
        self.assertFalse(reused["ok"], "a route carries one job")

    def test_a_python_cell_can_route_a_job_by_label(self) -> None:
        self.call("route", "cell", stdin=GRANT + "\n")
        self.call("exec", "job = bg('exit 4', route='cell')")
        job_id = self.call("jobs")["jobs"][0]["id"]
        notice = self.wait_notice(job_id, "delivered")
        self.assertEqual(notice["report"], "failed")
        self.assertIn("--status failed", self.calls()[1])
        self.assertIn(f"job {job_id} failed exit 4", self.calls()[1])

    def test_a_pending_report_survives_a_restart_and_is_resent_unchanged(self) -> None:
        self.script(75)
        self.call("route", "tests", stdin=GRANT + "\n")
        job_id = self.call("bg", "--route", "tests", "printf kept")["id"]
        deadline = time.monotonic() + 10
        while self.notice(job_id).get("attempts", 0) < 1:
            self.assertLess(time.monotonic(), deadline, "no delivery attempt")
            time.sleep(0.05)
        self.assertEqual(self.notice(job_id)["state"], "pending")
        self.assertEqual(self.call("result", str(job_id), "--offset", "0")["text"], "kept")

        self.call("stop")
        self.assertIn(GRANT, self.stored())
        self.script(0)
        # Reading the archived jobs starts a fresh daemon, which sends what is pending.
        self.wait_notice(job_id, "delivered")
        reports = [line for line in self.calls() if "--status" in line]
        self.assertGreaterEqual(len(reports), 2, reports)
        self.assertEqual(len(set(reports)), 1, reports)
        self.assertNotIn(GRANT, self.stored())

    def test_a_route_mairc_dropped_is_recorded_and_the_result_is_kept(self) -> None:
        self.script(3)
        self.call("route", "lost", stdin=GRANT + "\n")
        job_id = self.call("bg", "--route", "lost", "printf kept")["id"]
        self.wait_notice(job_id, "gone")
        self.assertEqual(self.call("result", str(job_id), "--offset", "0")["text"], "kept")
        self.assertEqual(len(self.calls()), 2, "a final refusal is not retried")
        self.assertNotIn(GRANT, self.stored())

    def test_stopping_the_session_reports_a_running_job_as_failed(self) -> None:
        self.call("route", "long", stdin=GRANT + "\n")
        job_id = self.call("bg", "--route", "long", "exec sleep 30")["id"]
        self.call("stop")
        reports = [line for line in self.calls() if "--status" in line]
        self.assertEqual(len(reports), 1, reports)
        self.assertIn(f"--status failed --update", reports[0])
        self.assertIn(f"job {job_id} interrupted", reports[0])
        self.assertEqual(self.notice(job_id)["state"], "delivered")

    def test_a_job_lost_with_its_daemon_is_reported_as_failed_after_recovery(self) -> None:
        self.call("route", "crash", stdin=GRANT + "\n")
        # On a busy Windows machine, finding the daemon alone can take half a minute.
        job_id = self.call("bg", "--route", "crash", "exec sleep 300")["id"]
        found = daemons(self.name)
        self.assertTrue(found)
        for pid in found:
            # On Windows this ends a process at once, and there is no SIGKILL.
            os.kill(pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)
        deadline = time.monotonic() + 10
        while True:
            # The address stays taken until the killed daemon is gone.
            recovered = self.call("jobs", check=False)
            if recovered.get("ok"):
                break
            self.assertLess(time.monotonic(), deadline, recovered)
            time.sleep(0.05)
        notice = self.wait_notice(job_id, "delivered")
        self.assertEqual(notice["report"], "failed")
        reports = [line for line in self.calls() if "--status" in line]
        self.assertEqual(len(reports), 1, reports)
        self.assertIn(f"job {job_id} interrupted exit unknown duration unknown", reports[0])


if __name__ == "__main__":
    unittest.main()
