"""Black-box tests for durable, bounded shell-job retention."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from support import WINDOWS

REPO_ROOT = Path(__file__).resolve().parents[1]


def executable() -> Path:
    configured = os.environ.get("IRIPPYBOX_BIN")
    path = Path(configured) if configured else REPO_ROOT / "target" / "debug" / "irippybox"
    return path.expanduser().resolve()


class JobRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = executable()
        if not cls.binary.is_file():
            raise AssertionError(f"irippybox executable not found at {cls.binary}")

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-retention-")
        self.root = Path(self.temp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.cwd_a = self.root / "cwd-a"
        self.cwd_b = self.root / "cwd-b"
        self.cwd_a.mkdir()
        self.cwd_b.mkdir()
        self.env = os.environ.copy()
        for key in ("IRIPPYBOX_JOB_TTL_SECS", "IRIPPYBOX_MAX_TASKS", "IRIPPYBOX_MAX_OUTPUT_MB"):
            self.env.pop(key, None)
        self.env["IRIPPYBOX_STATE_DIR"] = str(self.state_dir)
        self.env["IRIPPYBOX_MAX_JOBS"] = "2"
        self.sessions: set[tuple[Path, str]] = set()

    def tearDown(self) -> None:
        for cwd, name in self.sessions:
            self.call(cwd, name, "stop", check=False, timeout=5)
        self.temp.cleanup()

    def call(
        self,
        cwd: Path,
        name: str,
        command: str,
        *args: str,
        check: bool = True,
        timeout: float = 15,
        env: dict[str, str] | None = None,
    ) -> dict:
        self.sessions.add((cwd, name))
        argv = [str(self.binary), "--session", name, "--json", command, *args]
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=self.env if env is None else env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        try:
            response = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            self.fail(
                f"command returned no JSON: {argv!r}\n"
                f"stdout: {completed.stdout}\nstderr: {completed.stderr} ({error})"
            )
        if check and (completed.returncode != 0 or not response.get("ok")):
            self.fail(f"command failed: {argv!r}\n{response}\n{completed.stderr}")
        return response

    def start_job(self, cwd: Path, name: str, command: str) -> int:
        return int(self.call(cwd, name, "bg", command)["id"])

    def wait_job(self, cwd: Path, name: str, job_id: int, status: str) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.call(cwd, name, "result", str(job_id))
            if result.get("status") == status:
                return result
            time.sleep(0.02)
        self.fail(f"job {job_id} did not reach status {status}")

    def test_completed_job_result_survives_stop_and_python_state_does_not(self) -> None:
        name = "persist_" + uuid.uuid4().hex[:8]
        self.call(self.cwd_a, name, "exec", "session_only_value = 'before stop'")
        job_id = self.start_job(self.cwd_a, name, "printf 'durable-result\\n'")
        result = self.wait_job(self.cwd_a, name, job_id, "completed")
        self.assertEqual(result["returncode"], 0)
        self.assertTrue(self.call(self.cwd_a, name, "stop")["ok"])

        # These calls start a fresh daemon from the session archive.
        jobs = self.call(self.cwd_a, name, "jobs")["jobs"]
        self.assertEqual([job["id"] for job in jobs], [job_id])
        restored = self.call(self.cwd_a, name, "result", str(job_id), "--grep", "durable")
        self.assertEqual(restored["text"], "durable-result")
        lost = self.call(
            self.cwd_a,
            name,
            "exec",
            "print(globals().get('session_only_value', 'python-state-lost'))",
        )
        self.assertEqual(lost["text"].strip(), "python-state-lost")

        next_id = self.start_job(self.cwd_a, name, "printf 'new-job\\n'")
        self.wait_job(self.cwd_a, name, next_id, "completed")
        self.assertGreater(next_id, job_id)

    def test_partial_work_is_interrupted_and_never_replayed(self):
        name = "interrupted"
        job_id = self.start_job(self.cwd_a, name, "echo started && touch ready && exec sleep 30")
        deadline = time.monotonic() + 5
        while not (self.cwd_a / "ready").exists():
            if time.monotonic() >= deadline:
                self.fail("job did not write its output")
            time.sleep(0.01)
        self.call(self.cwd_a, name, "stop")
        recovered = self.call(self.cwd_a, name, "result", str(job_id))
        self.assertEqual(recovered["status"], "interrupted")
        self.assertEqual(recovered["returncode"], 137 if WINDOWS else -signal.SIGKILL)
        self.assertEqual(
            self.call(self.cwd_a, name, "result", str(job_id), "--tail", "1")["text"], "started"
        )
        self.assertFalse(self.call(self.cwd_a, name, "cancel", str(job_id), check=False)["ok"])

    def test_untrusted_or_invalid_storage_does_not_fall_back_to_memory(self):
        def share(shared: bool) -> None:
            if WINDOWS:
                # This is the group of all users.
                change = ["/grant", "*S-1-1-0:(OI)(CI)R"] if shared else ["/remove", "*S-1-1-0"]
                subprocess.run(["icacls", self.state_dir, *change], stdout=subprocess.DEVNULL, check=True)
            else:
                self.state_dir.chmod(0o755 if shared else 0o700)

        share(True)
        self.assertFalse(self.call(self.cwd_a, "badroot", "doctor", check=False)["ok"])
        refused = self.call(self.cwd_a, "badroot", "exec", "print(1)", check=False)
        self.assertFalse(refused["ok"])
        self.assertIn("no access for others" if WINDOWS else "0700", refused["text"])
        share(False)
        self.assertTrue(self.call(self.cwd_a, "badroot", "doctor")["ok"])
        self.env["IRIPPYBOX_MAX_JOBS"] = "0"
        self.assertFalse(self.call(self.cwd_a, "badlimit", "doctor", check=False)["ok"])
        self.assertFalse(self.call(self.cwd_a, "badlimit", "jobs", check=False)["ok"])

    def test_expired_job_does_not_cost_a_newer_one_its_place_on_reopen(self):
        name = "expire_before_limit"
        self.env["IRIPPYBOX_JOB_TTL_SECS"] = "3600"
        ids = []
        for text in ("fresh", "old"):
            ids.append(self.start_job(self.cwd_a, name, f"echo {text}"))
            self.wait_job(self.cwd_a, name, ids[-1], "completed")
        self.call(self.cwd_a, name, "stop")
        # The job with the higher ID finished long ago. The other is still fresh.
        path, = self.state_dir.glob("session-*/snapshot.json")
        data = json.loads(path.read_text())
        next(job for job in data["jobs"] if job["id"] == ids[1])["finished_at"] = 1
        path.write_text(json.dumps(data))
        self.env["IRIPPYBOX_MAX_JOBS"] = "1"
        jobs = self.call(self.cwd_a, name, "jobs")["jobs"]
        self.assertEqual([job["id"] for job in jobs], [ids[0]])

    def test_lower_limit_applies_on_reopen_and_stays_pruned(self):
        name = "shrink"
        for text in ("first", "second"):
            last = self.start_job(self.cwd_a, name, f"echo {text}")
            self.wait_job(self.cwd_a, name, last, "completed")
        self.call(self.cwd_a, name, "stop")
        for limit in (1, 2):
            self.env["IRIPPYBOX_MAX_JOBS"] = str(limit)
            jobs = self.call(self.cwd_a, name, "jobs")["jobs"]
            self.assertEqual([job["id"] for job in jobs], [last])
            self.call(self.cwd_a, name, "stop")

    def test_damaged_index_is_reported_without_replacing_it(self):
        name = "damaged"
        job = self.start_job(self.cwd_a, name, "echo evidence")
        self.wait_job(self.cwd_a, name, job, "completed")
        self.call(self.cwd_a, name, "stop")
        path, = self.state_dir.glob("session-*/snapshot.json")
        data = json.loads(path.read_text())
        data["jobs"][0]["elapsed_ms"] = 2**65
        damaged = json.dumps(data)
        path.write_text(damaged)
        result = self.call(self.cwd_a, name, "jobs", check=False)
        self.assertFalse(result["ok"])
        self.assertIn("invalid duration", result["text"])
        self.assertEqual(path.read_text(), damaged)

    def test_temporary_storage_failure_recovers_without_restarting(self):
        name = "storage_recovery"
        self.call(self.cwd_a, name, "exec", "preserved = 42")
        first = self.start_job(self.cwd_a, name, "printf before")
        self.wait_job(self.cwd_a, name, first, "completed")
        archive, = self.state_dir.glob("session-*")
        obstruction = archive / "snapshot.tmp"
        obstruction.mkdir()
        failed = self.call(self.cwd_a, name, "bg", "true", check=False)
        self.assertFalse(failed["ok"])
        self.assertIn("storage_error", self.call(self.cwd_a, name, "jobs"))
        obstruction.rename(self.root / "obstruction")
        second = self.start_job(self.cwd_a, name, "printf after")
        self.assertEqual(second, first + 1)
        self.wait_job(self.cwd_a, name, second, "completed")
        self.assertEqual(self.call(self.cwd_a, name, "exec", "preserved")["text"], "42")
        self.call(self.cwd_a, name, "stop")
        for job, expected in ((first, "before"), (second, "after")):
            result = self.call(self.cwd_a, name, "result", str(job), "--tail", "1")
            self.assertEqual(result["text"], expected)
            self.assertNotIn("storage_error", result)

    def test_active_limit_releases_capacity_on_completion(self):
        self.env["IRIPPYBOX_MAX_JOBS"] = "20"
        name = "capacity"
        active = [self.start_job(self.cwd_a, name, "exec sleep 30") for _ in range(16)]
        denied = self.call(self.cwd_a, name, "bg", "echo rejected", check=False)
        self.assertFalse(denied["ok"])
        self.assertIn("active job limit", denied["text"])
        self.call(self.cwd_a, name, "cancel", str(active[0]))
        self.wait_job(self.cwd_a, name, active[0], "cancelled")
        replacement = self.start_job(self.cwd_a, name, "echo admitted")
        self.wait_job(self.cwd_a, name, replacement, "completed")

    # More than the 1 MiB head and 64 KiB tail kept for each stream, so a
    # finished job counts 2.125 MiB: the same as the room held for a running one.
    FULL = "head -c 1200000 /dev/zero | tr '\\0' o; head -c 1200000 /dev/zero | tr '\\0' e >&2"

    def finished_job(self, name: str, command: str) -> int:
        job = self.start_job(self.cwd_a, name, command)
        self.wait_job(self.cwd_a, name, job, "completed")
        return job

    def job_ids(self, name: str) -> list[int]:
        return [job["id"] for job in self.call(self.cwd_a, name, "jobs")["jobs"]]

    def test_output_limit_setting_is_validated_and_reported(self):
        name = "output_setting"
        self.assertIsNone(self.call(self.cwd_a, name, "doctor")["max_output_mb"])
        for bad in ("0", "2", "545", "3.5", "many"):
            self.env["IRIPPYBOX_MAX_OUTPUT_MB"] = bad
            self.assertFalse(self.call(self.cwd_a, name, "doctor", check=False)["ok"], bad)
            self.assertFalse(self.call(self.cwd_a, name, "jobs", check=False)["ok"], bad)
        for good in (3, 544):
            self.env["IRIPPYBOX_MAX_OUTPUT_MB"] = str(good)
            self.assertEqual(self.call(self.cwd_a, name, "doctor")["max_output_mb"], good)

    def test_output_limit_holds_room_for_each_running_job(self):
        self.env.update(IRIPPYBOX_MAX_JOBS="20", IRIPPYBOX_MAX_OUTPUT_MB="3")
        name = "output_running"
        active = self.start_job(self.cwd_a, name, "exec sleep 30")
        # The running job has printed nothing, and its full size is still held.
        denied = self.call(self.cwd_a, name, "bg", "echo rejected", check=False)
        self.assertFalse(denied["ok"])
        self.assertIn("job output limit reached", denied["text"])
        self.assertEqual(denied["output_shortfall_bytes"], 1280 * 1024)
        self.assertNotIn("retry_after_ms", denied)
        self.call(self.cwd_a, name, "cancel", str(active))
        self.wait_job(self.cwd_a, name, active, "cancelled")
        admitted = self.finished_job(name, "echo admitted")
        self.assertEqual(self.job_ids(name), [active, admitted])

    def test_output_limit_evicts_the_oldest_jobs_by_size_not_by_count(self):
        self.env.update(IRIPPYBOX_MAX_JOBS="20", IRIPPYBOX_MAX_OUTPUT_MB="5")
        name = "output_evict"
        first = self.finished_job(name, self.FULL)
        second = self.finished_job(name, self.FULL)
        self.assertEqual(self.job_ids(name), [first, second])
        # Two full jobs and room for a third do not fit in 5 MiB. One gives way.
        small = [self.finished_job(name, "echo small")]
        self.assertEqual(self.job_ids(name), [second, *small])
        # Small results fit beside the full one, so nothing else gives way.
        for _ in range(3):
            small.append(self.finished_job(name, "echo small"))
        self.assertEqual(self.job_ids(name), [second, *small])
        kept = self.call(self.cwd_a, name, "result", str(second), "--tail", "1")
        self.assertTrue(kept["ok"])

    def test_refused_start_at_the_output_limit_evicts_nothing(self):
        self.env.update(IRIPPYBOX_MAX_JOBS="20", IRIPPYBOX_MAX_OUTPUT_MB="3")
        name = "output_refused"
        small = self.finished_job(name, "echo small")
        active = self.start_job(self.cwd_a, name, "exec sleep 30")
        # Removing the small result would not make room, so it stays.
        denied = self.call(self.cwd_a, name, "bg", "echo rejected", check=False)
        self.assertFalse(denied["ok"])
        self.assertIn("job output limit reached", denied["text"])
        self.assertEqual(self.job_ids(name), [small, active])
        self.call(self.cwd_a, name, "cancel", str(active))
        self.wait_job(self.cwd_a, name, active, "cancelled")

    def test_output_limit_keeps_small_results_when_a_large_one_frees_enough(self):
        self.env.update(IRIPPYBOX_MAX_JOBS="20", IRIPPYBOX_MAX_OUTPUT_MB="3")
        name = "output_spare"
        first = self.finished_job(name, "printf small")
        large = self.finished_job(name, self.FULL)
        self.assertEqual(self.job_ids(name), [first, large])
        latest = self.finished_job(name, "printf new")
        listed = self.call(self.cwd_a, name, "jobs")
        self.assertEqual([job["id"] for job in listed["jobs"]], [first, latest])
        self.assertEqual(listed["output_reserved_bytes"], 2 * len("smallnew"))
        self.assertEqual(listed["output_limit_bytes"], 3 * 1024 * 1024)

    def task_rpc(self, name: str):
        self.sessions.add((self.cwd_a, name))

        def rpc(method: str, **fields) -> dict:
            metadata = {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {"extensions": {"io.modelcontextprotocol/tasks": {}}},
            }
            request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": metadata, **fields}}
            result = subprocess.run(
                [str(self.binary), "--session", name, "mcp"],
                cwd=self.cwd_a, env=self.env, input=json.dumps(request) + "\n",
                text=True, capture_output=True, check=True, timeout=10,
            )
            return json.loads(result.stdout)

        return rpc

    def finished_task(self, rpc, command: str) -> str:
        handle = rpc("tools/call", name="run_task", arguments={"command": command})["result"]["taskId"]
        deadline = time.monotonic() + 5
        while (status := rpc("tasks/get", taskId=handle)["result"]["status"]) == "working":
            if time.monotonic() >= deadline:
                self.fail("task did not finish")
            time.sleep(0.02)
        self.assertEqual(status, "completed")
        return handle

    def test_output_limit_never_takes_a_held_task_result(self):
        self.env.update(IRIPPYBOX_MAX_JOBS="20", IRIPPYBOX_MAX_TASKS="1", IRIPPYBOX_MAX_OUTPUT_MB="3")
        name = "output_task"
        rpc = self.task_rpc(name)
        handle = self.finished_task(rpc, self.FULL)
        held = self.job_ids(name)
        self.assertEqual(len(held), 1)
        # The held result and a new job do not fit in 3 MiB. The promise wins.
        denied = self.call(self.cwd_a, name, "bg", "echo rejected", check=False)
        self.assertFalse(denied["ok"])
        self.assertIn("job output limit reached", denied["text"])
        # The room comes back when the hold on the finished result ends.
        self.assertTrue(0 < denied["retry_after_ms"] <= 600_000, denied)
        # A task hits both limits. Its MCP caller receives one combined delay.
        refused = rpc("tools/call", name="run_task", arguments={"command": "touch unexpected"})["result"]
        self.assertTrue(refused["isError"])
        details = refused["structuredContent"]
        self.assertIn("task limit of 1 reached", refused["content"][0]["text"])
        self.assertEqual(details["output_shortfall_bytes"], 1280 * 1024)
        self.assertTrue(0 < details["retry_after_ms"] <= 600_000)
        self.assertFalse((self.cwd_a / "unexpected").exists())
        self.assertEqual(rpc("tasks/get", taskId=handle)["result"]["status"], "completed")
        # Once the client gives the result up, it gives way like any other job.
        released = rpc("tools/call", name="release_task", arguments={"taskId": handle})["result"]
        self.assertFalse(released.get("isError", False), released)
        admitted = self.finished_job(name, "echo admitted")
        self.assertEqual(self.job_ids(name), [admitted])

    def test_lower_output_limit_applies_on_reopen_and_stays_pruned(self):
        self.env["IRIPPYBOX_MAX_JOBS"] = "20"
        name = "output_shrink"
        first = self.finished_job(name, self.FULL)
        second = self.finished_job(name, self.FULL)
        small = self.finished_job(name, "echo small")
        self.assertEqual(self.job_ids(name), [first, second, small])
        self.call(self.cwd_a, name, "stop")
        # 4.25 MiB is kept. Only the oldest job has to go to fit 3 MiB.
        self.env["IRIPPYBOX_MAX_OUTPUT_MB"] = "3"
        self.assertEqual(self.job_ids(name), [second, small])
        self.call(self.cwd_a, name, "stop")
        self.env.pop("IRIPPYBOX_MAX_OUTPUT_MB")
        self.assertEqual(self.job_ids(name), [second, small])

    def test_expiry_on_reopen_is_durable_and_preserves_id_sequence(self):
        name = "expire"
        self.env["IRIPPYBOX_JOB_TTL_SECS"] = "0"
        self.assertFalse(self.call(self.cwd_a, name, "doctor", check=False)["ok"])
        self.env["IRIPPYBOX_JOB_TTL_SECS"] = "3600"
        first = self.start_job(self.cwd_a, name, "echo old")
        self.wait_job(self.cwd_a, name, first, "completed")
        self.call(self.cwd_a, name, "stop")
        # Age a test record deterministically, without waiting for a wall clock.
        path, = self.state_dir.glob("session-*/snapshot.json")
        data = json.loads(path.read_text())
        self.assertGreater(data["jobs"][0]["finished_at"], 0)
        data["jobs"][0]["finished_at"] = 1
        path.write_text(json.dumps(data))
        self.assertEqual(self.call(self.cwd_a, name, "jobs")["jobs"], [])
        self.call(self.cwd_a, name, "stop")
        self.env.pop("IRIPPYBOX_JOB_TTL_SECS")
        self.assertEqual(self.call(self.cwd_a, name, "jobs")["jobs"], [])
        self.assertGreater(self.start_job(self.cwd_a, name, "echo new"), first)

    def test_expired_task_stops_pinning_without_replaying(self):
        self.env["IRIPPYBOX_MAX_JOBS"] = "1"
        name = "task_expiry"
        rpc = self.task_rpc(name)
        handle = self.finished_task(rpc, "echo once >> executions")
        self.call(self.cwd_a, name, "stop")
        snapshot, = self.state_dir.glob("session-*/snapshot.json")
        data = json.loads(snapshot.read_text())
        data["jobs"][0]["started_at"] = data["jobs"][0]["updated_at"] = 1
        snapshot.write_text(json.dumps(data))
        self.assertIn("error", rpc("tasks/get", taskId=handle))
        next_id = self.start_job(self.cwd_a, name, "echo next")
        self.wait_job(self.cwd_a, name, next_id, "completed")
        self.assertEqual((self.cwd_a / "executions").read_text(), "once\n")

    def test_large_recipe_index_survives_restart(self):
        self.env["IRIPPYBOX_MAX_JOBS"] = "20"
        name = "large_index"
        recipes = self.cwd_a / ".irippybox" / "recipes"
        recipes.mkdir(parents=True)
        checks = [f"{i:03}" + "x" * 157 for i in range(128)]
        (recipes / "many.json").write_text(json.dumps({"command": "true", "expected_checks": checks}))
        ids = []
        for _ in range(13):
            job_id = self.call(self.cwd_a, name, "verify", "many")["id"]
            self.wait_job(self.cwd_a, name, job_id, "completed")
            ids.append(job_id)
        self.call(self.cwd_a, name, "stop")
        snapshot, = self.state_dir.glob("session-*/snapshot.json")
        self.assertGreater(snapshot.stat().st_size, 256 * 1024)
        self.assertEqual([job["id"] for job in self.call(self.cwd_a, name, "jobs")["jobs"]], ids)

    def test_reduced_limit_preserves_promised_tasks(self):
        name = "pinned_after_limit_change"
        rpc = self.task_rpc(name)
        handles = [self.finished_task(rpc, "true") for _ in range(2)]
        self.call(self.cwd_a, name, "stop")
        self.env["IRIPPYBOX_MAX_JOBS"] = "1"
        for handle in handles:
            self.assertEqual(rpc("tasks/get", taskId=handle)["result"]["status"], "completed")
        # Held results are outside the job limit, so an ordinary job still starts.
        # Both allowances are now one. Two results are held, so both must lapse.
        self.call(self.cwd_a, name, "bg", "true")
        refused = rpc("tools/call", name="run_task", arguments={"command": "touch unexpected"})["result"]
        self.assertTrue(refused["isError"])
        self.assertIn("task limit of 1 reached", refused["content"][0]["text"])
        self.assertTrue(0 < refused["structuredContent"]["retry_after_ms"] <= 600_000)
        self.assertFalse((self.cwd_a / "unexpected").exists())
        for handle in handles:
            self.assertEqual(rpc("tasks/get", taskId=handle)["result"]["status"], "completed")

    def test_shared_name_different_storage_choices(self):
        name = "private"
        original = self.env.pop("IRIPPYBOX_STATE_DIR")
        try:
            self.call(self.cwd_a, name, "exec", "unarchived = 42")
            self.env["IRIPPYBOX_STATE_DIR"] = original
            persisted = self.call(self.cwd_a, name, "exec", "'unarchived' in globals()")
            self.assertEqual(persisted["text"], "False")
        finally:
            self.env.pop("IRIPPYBOX_STATE_DIR", None)
            self.call(self.cwd_a, name, "stop", check=False)
            self.env["IRIPPYBOX_STATE_DIR"] = original

    def test_sessions_are_isolated_by_cwd_and_name(self) -> None:
        shared_name = "same_name_" + uuid.uuid4().hex[:6]
        other_name = "other_name_" + uuid.uuid4().hex[:6]
        first = self.start_job(self.cwd_a, shared_name, "printf 'cwd-a\\n'")
        second = self.start_job(self.cwd_b, shared_name, "printf 'cwd-b\\n'")
        third = self.start_job(self.cwd_a, other_name, "printf 'other-session\\n'")

        self.wait_job(self.cwd_a, shared_name, first, "completed")
        self.wait_job(self.cwd_b, shared_name, second, "completed")
        self.wait_job(self.cwd_a, other_name, third, "completed")
        checks = [
            (self.cwd_a, shared_name, first, "cwd-a"),
            (self.cwd_b, shared_name, second, "cwd-b"),
            (self.cwd_a, other_name, third, "other-session"),
        ]
        for cwd, name, job_id, expected in checks:
            listed = self.call(cwd, name, "jobs")["jobs"]
            self.assertEqual([job["id"] for job in listed], [job_id])
            output = self.call(cwd, name, "result", str(job_id), "--grep", expected)
            self.assertEqual(output["text"], expected)

    def test_eviction_keeps_active_job_and_ids_never_repeat(self) -> None:
        name = "bounded_" + uuid.uuid4().hex[:8]
        active = self.start_job(self.cwd_a, name, "exec sleep 30")
        old = self.start_job(self.cwd_a, name, "printf 'old-completed\\n'")
        self.wait_job(self.cwd_a, name, old, "completed")

        newest = self.start_job(self.cwd_a, name, "printf 'new-completed\\n'")
        self.wait_job(self.cwd_a, name, newest, "completed")
        listed = self.call(self.cwd_a, name, "jobs")["jobs"]
        ids = {job["id"] for job in listed}
        self.assertIn(active, ids)
        self.assertIn(newest, ids)
        self.assertNotIn(old, ids)
        self.assertEqual(self.call(self.cwd_a, name, "result", str(active))["status"], "running")

        self.call(self.cwd_a, name, "cancel", str(active))
        self.wait_job(self.cwd_a, name, active, "cancelled")
        self.call(self.cwd_a, name, "stop")
        later = self.start_job(self.cwd_a, name, "printf 'after-restart\\n'")
        self.wait_job(self.cwd_a, name, later, "completed")
        self.assertGreater(later, newest)

    def test_memory_only_sessions_keep_jobs_without_state_dir(self) -> None:
        name = "memory_" + uuid.uuid4().hex[:8]
        memory_env = self.env.copy()
        memory_env.pop("IRIPPYBOX_STATE_DIR")
        job_id = int(
            self.call(
                self.cwd_a,
                name,
                "bg",
                "printf 'memory-only\\n'",
                env=memory_env,
            )["id"]
        )
        self.wait_job_with_env(self.cwd_a, name, job_id, "completed", memory_env)
        result = self.call(
            self.cwd_a,
            name,
            "result",
            str(job_id),
            "--grep",
            "memory-only",
            env=memory_env,
        )
        self.assertEqual(result["text"], "memory-only")
        self.call(self.cwd_a, name, "stop", env=memory_env)

    def wait_job_with_env(
        self, cwd: Path, name: str, job_id: int, status: str, env: dict[str, str]
    ) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.call(cwd, name, "result", str(job_id), env=env)
            if result.get("status") == status:
                return result
            time.sleep(0.02)
        self.fail(f"job {job_id} did not reach status {status}")


if __name__ == "__main__":
    unittest.main()
