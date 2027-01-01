"""Sync and asyncio clients against isolated local sessions and fake CLIs."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
import unittest
from unittest.mock import patch

from support import WINDOWS, home_env, program, runs


ROOT = Path(__file__).resolve().parents[1]
SDK_PATH = ROOT / "python/irippybox/__init__.py"
SPEC = importlib.util.spec_from_file_location("irippybox_sdk", SDK_PATH)
sdk = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(sdk)


def live_binary() -> Path:
    return Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()


def live_env(cwd: Path) -> dict[str, str]:
    """This folder is also the home, so its name is short: the path of a socket has a limit."""
    return {**home_env(cwd), "PATH": os.defpath, "IRIPPYBOX_PYTHON": sys.executable}


class SessionSdkTests(unittest.TestCase):
    def test_relative_environment_binary_is_resolved_before_child_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as cwd:
            with patch.dict(os.environ, {"IRIPPYBOX_BIN": "./bin/irippybox"}):
                session = sdk.Session(name="shared", cwd=cwd)
        self.assertEqual(session.binary, str(Path("./bin/irippybox").resolve()))

    def test_execute_sends_code_on_stdin_and_keeps_raw_access(self) -> None:
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok":true,"text":"hello"}\n', stderr=""
            )

        with patch.object(sdk.subprocess, "run", side_effect=fake_run):
            session = sdk.Session(
                name="explicit",
                cwd=".",
                binary="./irippybox",
            )
            self.assertEqual(session.execute("print('hello')"), "hello")
            raw = session.request("inspect", "answer")
            self.assertEqual(session.execute("40 + 2", language="rust"), "hello")
            self.assertEqual(calls[-1][0][4:], ["exec", "--lang", "rust", "-"])
            self.assertEqual(calls[-1][1]["input"], "40 + 2")
            self.assertEqual(session.execute("n := 42", language="go"), "hello")
            self.assertEqual(calls[-1][0][4:], ["exec", "--lang", "go", "-"])

        argv, kwargs = calls[0]
        self.assertNotIn("print('hello')", argv)
        self.assertEqual(argv[4:], ["exec", "-"])
        self.assertEqual(kwargs["input"], "print('hello')")
        self.assertEqual(kwargs["cwd"], Path.cwd())
        self.assertEqual(session.binary, str(Path("./irippybox").resolve()))
        self.assertTrue(raw["ok"])

    def test_execute_result_preserves_metadata_on_failure(self) -> None:
        response = {"ok": False, "text": "cell failed", "truncated": True}
        reply = subprocess.CompletedProcess([], 1, stdout=json.dumps(response), stderr="")
        session = sdk.Session(name="explicit", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run", return_value=reply) as launch:
            self.assertEqual(session.execute_result("raise ValueError()"), response)
            self.assertEqual(launch.call_args.args[0][4:], ["exec", "-"])
            self.assertEqual(launch.call_args.kwargs["input"], "raise ValueError()")
            self.assertEqual(launch.call_args.kwargs["timeout"], 30.0)
            with self.assertRaisesRegex(sdk.IrippyboxError, "Python execution failed") as failed:
                session.execute("raise ValueError()")
            self.assertEqual(failed.exception.reply, response)
            self.assertNotIn(response["text"], str(failed.exception))
            self.assertNotIn(response["text"], repr(failed.exception))

    def test_checked_failure_keeps_new_codes_but_displays_only_known_ones(self) -> None:
        session = sdk.Session(name="named")
        for code, message in [("busy", "Could not start job (busy)"),
                              ("busy\nprivate", "Could not start job"), (None, "Could not start job")]:
            failed = {"ok": False, "text": "retry later"}
            if code is not None:
                failed["error_code"] = code
            with patch.object(session, "request", return_value=failed):
                with self.assertRaises(sdk.IrippyboxError) as error:
                    session.start("true")
                self.assertEqual(str(error.exception), message)
                self.assertEqual(error.exception.error_code, code)
                self.assertEqual(error.exception.reply, failed)

    def test_auto_stop_defaults_to_generated_names_only(self) -> None:
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok":true,"text":"ok"}\n', stderr=""
            )

        with patch.object(sdk.subprocess, "run", side_effect=fake_run):
            with sdk.Session(binary="irippybox") as owned:
                owned.execute("pass")
            with sdk.Session(name="shared", binary="irippybox") as shared:
                shared.jobs()

        self.assertEqual([argv[4] for argv in calls], ["exec", "stop", "jobs"])

    def test_close_outside_a_context_is_idempotent_and_respects_ownership(self) -> None:
        reply = subprocess.CompletedProcess([], 0, stdout='{"ok":true,"text":"ok"}', stderr="")
        with patch.object(sdk.subprocess, "run", return_value=reply) as launch:
            for session in (sdk.Session(), sdk.Session(name="shared")):
                session.jobs()
                session.close()
                session.close()
                with self.assertRaisesRegex(RuntimeError, "stopped|closed"):
                    session.jobs()
            self.assertEqual([c.args[0][4] for c in launch.call_args_list], ["jobs", "stop", "jobs"])

    def test_close_recognizes_absent_sessions_and_preserves_other_errors(self) -> None:
        for failed in ({"ok": False, "text": "gone", "error_code": "no_session"},
                       {"ok": False, "text": "no active session 'test'"}):
            session = sdk.Session()
            with patch.object(session, "request", return_value=failed) as request:
                session.close()
                session.close()
                request.assert_called_once_with("stop")
        busy = {"ok": False, "text": "no active session 'test'", "error_code": "busy"}
        session = sdk.Session()
        with patch.object(session, "request", return_value=busy) as request:
            with self.assertRaises(sdk.IrippyboxError) as error:
                session.close()
            self.assertEqual(error.exception.error_code, "busy")
            with self.assertRaisesRegex(ValueError, "original") as original:
                with session:
                    raise ValueError("original")
            self.assertIn("cleanup", original.exception.__notes__[0])
            request.return_value = {"ok": True, "text": "stopped"}
            session.close()
            self.assertEqual(request.call_count, 3)

    def test_explicit_auto_stop_and_result_options(self) -> None:
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok":true,"text":"ok"}\n', stderr=""
            )

        with patch.object(sdk.subprocess, "run", side_effect=fake_run):
            with sdk.Session(name="shared", auto_stop=True, binary="irippybox") as session:
                session.result(9, grep="--- FAIL", stderr=True)
                session.bg("-n hello")

        self.assertEqual(calls[0][4:], ["result", "9", "--grep=--- FAIL", "--stderr"])
        self.assertEqual(calls[1][4:], ["bg", "--", "-n hello"])
        self.assertEqual(calls[2][4], "stop")

    def test_cli_parity_preserves_hyphen_prefixed_values(self) -> None:
        reply = subprocess.CompletedProcess([], 0, stdout='{"ok":true,"text":"ok"}', stderr="")
        session = sdk.Session(name="explicit", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run", return_value=reply) as launch:
            for result in (
                session.doctor(), session.sessions(), session.audit(),
                session.run("-recipe", "--session", "literal", ""),
                session.describe("-check"),
                session.verify("-check", wait=True, fresh=True),
                session.handoff("-summary", next_action="-next", evidence=["job:7"],
                                decisions=["-first", "-second"], open_questions=["-question"]),
            ):
                self.assertTrue(result["ok"])
        self.assertEqual([call.args[0][4:] for call in launch.call_args_list], [
            ["doctor"], ["sessions"], ["audit"],
            ["run", "--", "-recipe", "--session", "literal", ""],
            ["verify", "--show", "--", "-check"],
            ["verify", "--wait", "--fresh", "--", "-check"],
            ["handoff", "--next=-next", "--evidence=job:7", "--decision=-first",
             "--decision=-second", "--question=-question", "--", "-summary"],
        ])

    def test_handoff_rejects_nonstring_fields_without_starting_cli(self) -> None:
        session = sdk.Session(name="explicit", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run") as launch:
            for field, value in [("evidence", ["job:7", 7]), ("decisions", b""),
                                 ("open_questions", {"question": "text"}), ("next_action", 7)]:
                with self.subTest(field=field), self.assertRaisesRegex(TypeError, field):
                    session.handoff("summary", **{field: value})
            with self.assertRaisesRegex(TypeError, "summary"):
                session.handoff(7)
        launch.assert_not_called()

    def test_verify_rejects_show_combined_with_execution_options_without_starting_cli(self) -> None:
        session = sdk.Session(name="explicit", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run") as launch:
            for flag in ("wait", "fresh"):
                with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "show=True"):
                    session.verify("check", show=True, **{flag: True})
        launch.assert_not_called()

    def test_route_grant_uses_stdin_and_label_uses_argv(self) -> None:
        grant = "0123456789abcdef" * 4
        reply = subprocess.CompletedProcess([], 0, stdout='{"ok":true,"text":"ok"}', stderr="")
        session = sdk.Session(name="explicit", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run", return_value=reply) as launch:
            self.assertTrue(session.route("-build", grant)["ok"])
            self.assertTrue(session.bg("-command", route="-build")["ok"])
            for label in (grant, f"\t{grant.upper()}\n", f"\n{grant} "):
                with self.assertRaisesRegex(ValueError, "looks like a producer grant") as error:
                    session.route(label, "-build")
                self.assertNotIn(label.strip(), str(error.exception))
                with self.assertRaisesRegex(ValueError, "looks like a producer grant"):
                    session.bg("true", route=label)
            for label in ("with spaces", f"{grant[:32]}\n{grant[32:]}", "wrong/shape"):
                with self.assertRaisesRegex(ValueError, "must be 1-64 ASCII"):
                    session.bg("true", route=label)
            with self.assertRaisesRegex(TypeError, "route label must be a string"):
                session.route(7, grant)
        self.assertEqual(launch.call_count, 2)
        register, start = launch.call_args_list
        self.assertEqual(register.args[0][4:], ["route", "--", "-build"])
        self.assertNotIn(grant, register.args[0])
        self.assertEqual(register.kwargs["input"], grant)
        self.assertEqual(start.args[0][4:], ["bg", "--route=-build", "--", "-command"])
        self.assertIsNone(start.kwargs["input"])

    def test_route_error_omits_unstructured_output(self) -> None:
        grant = "0123456789abcdef" * 4
        reply = subprocess.CompletedProcess([], 1, stdout=grant, stderr=grant)
        session = sdk.Session(name="explicit", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run", return_value=reply):
            with self.assertRaises(RuntimeError) as failed:
                session.route("test", grant)
        self.assertNotIn(grant, str(failed.exception))

    def test_rejects_malformed_envelopes_and_json_escaped_route_secrets(self) -> None:
        session = sdk.Session(name="named", binary="/test/irippybox")
        with patch.object(sdk.subprocess, "run") as launch:
            for payload in ('{}', '{"ok":1,"text":"hi"}', '{"ok":true,"text":null}'):
                launch.return_value = subprocess.CompletedProcess([], 0, stdout=payload, stderr="")
                with self.assertRaisesRegex(RuntimeError, "boolean ok"):
                    session.jobs()
            grant = "a" * 64
            payload = '{"ok":true,"text":"ok","unexpected":["' + "\\u0061" * 64 + '"]}'
            launch.return_value = subprocess.CompletedProcess([], 0, stdout=payload, stderr="")
            with self.assertRaisesRegex(RuntimeError, "sensitive route") as failed:
                session.route("test", grant)
            self.assertNotIn(grant, str(failed.exception))
            launch.return_value = subprocess.CompletedProcess([], 1, stdout="private output", stderr="private error")
            with self.assertRaisesRegex(RuntimeError, "no JSON") as malformed:
                session.execute("pass")
            self.assertNotIn("private", str(malformed.exception))

    def test_handles_validate_ids_and_keep_structured_failures(self) -> None:
        session = sdk.Session(binary="/test/irippybox")
        refused = {"ok": False, "text": "try again", "retry_after_ms": 600}
        with patch.object(session, "request", return_value=refused) as request:
            for job_id in (0, -1, 2**64, True, 1.5, "1"):
                for method in (session.job, session.receipt, session.result, session.cancel):
                    with self.subTest(job_id=job_id, method=method), self.assertRaises(ValueError):
                        method(job_id)
                with self.assertRaises(ValueError):
                    session.share(job_id, "reader")
            job = session.job(7)
            for invalid in ("", "private value", "\x00", "0" * 64, 7):
                with self.assertRaisesRegex(ValueError, "run_id"):
                    session.job(7, run_id=invalid)
            for timeout in (-1, float("inf"), float("nan")):
                with self.assertRaises(ValueError):
                    job.wait(timeout)
            with self.assertRaises(TimeoutError):
                job.wait(timeout=0)
            request.assert_not_called()
            self.assertEqual(session.bg("true"), refused)
            self.assertEqual(job.result(), refused)
            with self.assertRaisesRegex(sdk.IrippyboxError, "Could not start job") as error:
                session.start("true")
            self.assertEqual(error.exception.reply["retry_after_ms"], 600)
            with self.assertRaisesRegex(sdk.IrippyboxError, "Could not query job"):
                job.wait()
            request.return_value = {"ok": True, "id": True}
            with self.assertRaisesRegex(RuntimeError, "job ID"):
                session.start("true")
            request.return_value = {"ok": True, "id": 7, "text": "", "run_id_guard": True}
            with self.assertRaisesRegex(RuntimeError, "run_id"):
                session.start("true")
            request.return_value["run_id"] = "one"
            with self.assertRaisesRegex(RuntimeError, "status"):
                job.wait()
            request.return_value = {"ok": True, "text": "", "id": 99, "status": "completed"}
            with self.assertRaisesRegex(RuntimeError, "ID"):
                job.wait()
            request.return_value["id"] = 7
            with self.assertRaisesRegex(RuntimeError, "metadata"):
                job.wait()

    def test_bounded_wait_limits_each_call_and_keeps_the_session_timeout(self) -> None:
        session = sdk.Session(binary="/test/irippybox", timeout=9)
        expired = subprocess.TimeoutExpired(["irippybox", "result", "private argument"], 1)
        with patch.object(sdk.subprocess, "run", side_effect=expired) as run:
            with self.assertRaises(TimeoutError) as error:
                session.job(7).wait(timeout=1)
            self.assertNotIn("private argument", "".join(traceback.format_exception(error.exception)))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][4:], ["result", "7"])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 1)
            self.assertGreater(run.call_args.kwargs["timeout"], 0)
            self.assertEqual(session.timeout, 9)
            unlimited = sdk.Session(name="named", timeout=None)
            with self.assertRaises(TimeoutError):
                unlimited.job(7).wait(timeout=1)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 1)

    def test_wait_uses_advertised_limit_with_room_for_cli_overhead(self) -> None:
        running = {"ok": True, "text": "running", "status": "running", "returncode": None,
                   "id": 7, "run_id": "original", "max_wait_ms": 5000}
        done = dict(running, status="completed", returncode=0)
        for cli, total, offered, limit in [(30, 90, 5000, 5000), (1, 60, 5000, 500),
                                           (20, 1, 5000, 500), (30, 90, 250, 250),
                                           (None, None, 9000, 5000)]:
            with self.subTest(cli=cli, total=total, offered=offered):
                session = sdk.Session(name="named", timeout=cli)
                replies = [dict(running, max_wait_ms=offered), done]
                with patch.object(session, "request", side_effect=replies) as request, patch.object(
                    sdk.time, "monotonic", return_value=100.0
                ):
                    self.assertEqual(session.job(7).wait(total), done)
                first, second = request.call_args_list
                self.assertEqual(first.args, ("result", "7"))
                self.assertEqual(second.args[:3], ("result", "7", "--wait-ms"))
                self.assertEqual(int(second.args[3]), limit)
        with patch.object(session, "request", side_effect=[running, dict(done, run_id="changed")]):
            with self.assertRaisesRegex(RuntimeError, "run_id"):
                session.job(7).wait()
        with patch.object(session, "request", side_effect=[running, dict(done, run_id="changed")]):
            with self.assertRaisesRegex(RuntimeError, "run_id"):
                session.start("true").wait()

    def test_wait_backs_off_without_a_valid_advertisement(self) -> None:
        session = sdk.Session(name="named")
        running = {"ok": True, "text": "", "id": 3, "run_id": "legacy",
                   "status": "running", "returncode": None}
        replies = [running, *(dict(running, max_wait_ms=v) for v in (None, 0, -1, True, "5000")),
                   dict(running, status="completed", returncode=0)]
        with patch.object(session, "request", side_effect=replies) as request, patch.object(
            sdk.time, "sleep"
        ) as pause:
            self.assertEqual(session.job(3).wait()["returncode"], 0)
        self.assertEqual([call.args for call in request.call_args_list], [("result", "3")] * 7)
        self.assertEqual([call.args[0] for call in pause.call_args_list], [0.1, 0.2, 0.4, 0.8, 1, 1])

    def test_guarded_launch_and_reconnect_protect_every_job_request(self) -> None:
        session = sdk.Session(name="named")
        running = {"ok": True, "text": "", "id": 7, "run_id": "one", "run_id_guard": True,
                   "status": "running", "returncode": None, "max_wait_ms": 5000}
        done = dict(running, status="completed", returncode=0, reference="ref",
                    receipt={"job_id": 7, "run_id": "one"})
        with patch.object(session, "request", return_value=done) as request:
            job = session.start("true")
            job.result()
            job.tail()
            job.grep("match", stderr=True)
            job.lines()
            job.read()
            job.receipt()
            job.cancel()
            self.assertEqual(job.share("reader"), "ref")
            self.assertEqual(job.wait(), done)
            self.assertEqual(len(request.call_args_list), 10)
            for call in request.call_args_list[1:]:
                self.assertEqual(call.args[-1], "--run-id=one")
        with patch.object(session, "request", side_effect=[running, done]) as request:
            attached = session.job(7)
            self.assertIsNone(attached.run_id)
            attached.wait()
            self.assertEqual(attached.run_id, "one")
            first, last = request.call_args_list
            self.assertEqual(first.args, ("result", "7"))
            self.assertEqual(last.args, ("result", "7", "--wait-ms", "5000", "--run-id=one"))
        attached = session.job(7, run_id="one")
        with patch.object(session, "request", return_value=done) as request:
            attached.cancel()
            self.assertEqual([call.args for call in request.call_args_list],
                             [("result", "7"), ("cancel", "7", "--run-id=one")])
            request.return_value = dict(done, receipt={"job_id": 7, "run_id": "two"})
            with self.assertRaises(sdk.IrippyboxError) as invalid:
                attached.receipt()
            self.assertEqual(invalid.exception.error_code, "run_changed")

    def test_legacy_mutations_check_identity_immediately_before_proceeding(self) -> None:
        session = sdk.Session(name="named")
        first = {"ok": True, "text": "", "id": 7, "run_id": "one"}
        changed = dict(first, run_id="two", text="private replacement")
        with patch.object(session, "request", return_value=first) as request:
            job = session.start("true")
            request.return_value = changed
            for action in (job.cancel, lambda: job.share("reader")):
                with self.assertRaises(sdk.IrippyboxError) as error:
                    action()
                self.assertEqual(error.exception.error_code, "run_changed")
                self.assertNotIn("private", str(error.exception.reply))
            self.assertEqual([c.args[0] for c in request.call_args_list], ["bg", "result", "result"])
            request.return_value = first
            self.assertTrue(job.cancel()["ok"])
            self.assertEqual([c.args for c in request.call_args_list[-2:]], [("result", "7"), ("cancel", "7")])

    def test_live_old_handle_cannot_read_share_or_cancel_a_recycled_job(self) -> None:
        binary = live_binary()
        with tempfile.TemporaryDirectory(prefix="sdk-") as cwd:
            with patch.dict(os.environ, live_env(Path(cwd)), clear=True), sdk.Session(
                cwd=cwd, binary=binary
            ) as session, sdk.Session(cwd=cwd, binary=binary) as reader:
                reader.execute("pass")
                previous = session.start("true")
                previous.wait(timeout=5)
                self.assertTrue(sdk.Session(name=session.name, cwd=cwd, binary=binary).stop()["ok"])
                current = session.start("exec sleep 30")
                self.assertEqual(previous.id, current.id)
                self.assertNotEqual(previous.run_id, current.run_id)
                saved = session.job(previous.id, run_id=previous.run_id)
                for action in (saved.cancel, previous.result, previous.receipt, previous.tail, previous.cancel,
                               lambda: previous.share(reader.name), lambda: previous.wait(timeout=1)):
                    with self.subTest(action=action), self.assertRaises(sdk.IrippyboxError) as error:
                        action()
                    self.assertEqual(error.exception.error_code, "run_changed")
                    self.assertNotIn(current.run_id, str(error.exception.reply))
                self.assertEqual(current.result()["status"], "running")
                self.assertTrue(current.cancel()["ok"])
                self.assertEqual(current.wait(timeout=5)["status"], "cancelled")
                ref = current.share(reader.name)
                self.assertEqual(reader.open_result(ref)["receipt"]["run_id"], current.run_id)

    def test_live_job_handles_keep_exit_status_and_selection_metadata(self) -> None:
        binary = live_binary()
        with tempfile.TemporaryDirectory(prefix="sdk-") as cwd:
            with patch.dict(os.environ, live_env(Path(cwd)), clear=True), sdk.Session(
                cwd=cwd, binary=binary
            ) as session:
                job = session.start("printf 'one\\ntwo\\n'; echo '--- FAIL' >&2; exit 7")
                self.assertIsInstance(job, sdk.Job)
                reply = session.job(job.id).wait(timeout=5)
                self.assertEqual((reply["ok"], reply["status"], reply["returncode"]), (True, "failed", 7))
                self.assertEqual(job.receipt()["receipt"]["run_id"], reply["run_id"])
                self.assertEqual(job.grep("--- FAIL", stderr=True)["text"], "--- FAIL")
                self.assertEqual(job.lines(1, 1)["lines"], [{"line": 1, "text": "one"}])
                self.assertEqual(base64.b64decode(job.read(1, limit=2)["data_base64"]), b"ne")
                tail = job.tail(1)
                self.assertEqual(tail["lines"], [{"line": 2, "text": "two"}])
                self.assertFalse(tail["selection_truncated"])
                self.assertFalse(tail["stdout_truncated"])
                self.assertFalse(job.cancel()["ok"])
                self.assertFalse(session.job(job.id + 1).result()["ok"])
                with self.assertRaisesRegex(sdk.IrippyboxError, "Could not query job") as missing:
                    session.job(job.id + 1).wait()
                self.assertIn("job not found", missing.exception.reply["text"])

    def test_live_bounded_wait_does_not_cancel_a_running_job(self) -> None:
        binary = live_binary()
        with tempfile.TemporaryDirectory(prefix="sdk-") as cwd:
            with patch.dict(os.environ, live_env(Path(cwd)), clear=True), sdk.Session(
                cwd=cwd, binary=binary
            ) as session:
                raw = session.bg("exec sleep 30")
                self.assertIsInstance(raw, dict)
                job = session.job(raw["id"])
                with self.assertRaises(TimeoutError):
                    job.wait(timeout=0.1)
                self.assertEqual(job.result()["status"], "running")
                self.assertTrue(job.cancel()["ok"])
                self.assertEqual(job.wait(timeout=5)["status"], "cancelled")

    def test_live_session_persists_and_reset_clears_state(self) -> None:
        binary = live_binary()
        with tempfile.TemporaryDirectory(prefix="sdk-") as cwd:
            env = live_env(Path(cwd))
            with patch.dict(os.environ, env, clear=True), sdk.Session(cwd=cwd, binary=binary) as session:
                session.execute("sdk_value = 8")
                self.assertEqual(session.execute("print(sdk_value + 1)").strip(), "9")
                self.assertTrue(session.reset()["ok"])
                self.assertEqual(
                    session.execute("print(globals().get('sdk_value', 'cleared'))").strip(),
                    "cleared",
                )

    def test_live_recipe_and_handoff_roundtrip(self) -> None:
        binary = live_binary()
        with tempfile.TemporaryDirectory(prefix="sdk-") as cwd:
            directory = Path(cwd)
            recipes = directory / ".irippybox/recipes"
            recipes.mkdir(parents=True)
            (recipes / "-recipe.py").write_text("print(__import__('json').dumps(args))\n")
            (recipes / "-check.json").write_text(json.dumps({"command": ["touch", "ran-check"]}))
            env = live_env(directory)
            with patch.dict(os.environ, env, clear=True), sdk.Session(cwd=cwd, binary=binary) as session:
                result = session.run("-recipe", "--session", "literal", "--", "", "two words")
                self.assertTrue(result["ok"], result)
                self.assertEqual(json.loads(result["text"]), ["--session", "literal", "--", "", "two words"])
                self.assertTrue(session.describe("-check")["ok"])
                self.assertFalse((directory / "ran-check").exists())
                self.assertTrue(session.handoff("-summary", evidence="job:7", decisions="-decision",
                                                open_questions="-question")["ok"])
                handoff = session.resume()["handoff"]
                self.assertEqual(handoff["evidence"], ["job:7"])
                self.assertEqual(handoff["decisions"], ["-decision"])
                self.assertEqual(handoff["open_questions"], ["-question"])
                self.assertIn(session.name, session.sessions()["sessions"])
                self.assertEqual(session.audit()["audit"], [])
                self.assertTrue(session.doctor()["ok"])


class AsyncSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.binary = live_binary()
        # Windows can hold the file of a program for a moment after its end.
        directory = tempfile.TemporaryDirectory(prefix="sdk-", ignore_cleanup_errors=WINDOWS)
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.enterContext(patch.dict(os.environ, live_env(self.cwd), clear=True))

    def session(self, **options):
        return sdk.AsyncSession(cwd=self.cwd, binary=self.binary, **options)

    def fake_cli(self, source: str) -> None:
        self.binary = program(self.cwd / "fake-cli", source)

    async def marker(self, name: str) -> None:
        async with asyncio.timeout(5):
            while not (self.cwd / name).exists():
                await asyncio.sleep(0.01)

    async def ended(self, name: str) -> None:
        """Wait for the end of the process that wrote its ID to this file."""
        pid = int((self.cwd / name).read_text())
        async with asyncio.timeout(5):
            while runs(pid):
                await asyncio.sleep(0.01)

    async def assert_reaped(self, name: str) -> None:
        if WINDOWS:
            # Nothing is reaped there. The Python of a stand-in ends just after its launcher.
            await self.ended(name)
            return
        with self.assertRaises(ChildProcessError):
            os.waitpid(int((self.cwd / name).read_text()), os.WNOHANG)

    async def test_async_protocol_and_errors(self) -> None:
        self.fake_cli("""
import json, sys
command = sys.argv[4]
data = sys.stdin.buffer.read().decode()
if command == 'route':
    print(data, file=sys.stderr)
    raise SystemExit(1)
if command == 'array':
    print('[]')
    raise SystemExit()
if command == 'bg':
    print(json.dumps({'ok': False, 'text': 'busy', 'retry_after_ms': 500}))
    raise SystemExit(1)
response = {'ok': True, 'text': data, 'argv': sys.argv[4:]}
if command == 'result':
    response.update(id=int(sys.argv[5]), run_id='original')
print(json.dumps(response))
""")
        session = self.session()
        self.assertEqual(await session.execute("print('π')"), "print('π')")
        self.assertEqual((await session.execute_result(""))["argv"], ["exec", "-"])
        self.assertEqual((await session.execute_result("1", language="julia"))["argv"],
                         ["exec", "--lang", "julia", "-"])
        self.assertEqual((await session.languages())["argv"], ["doctor", "--languages"])
        self.assertEqual((await session.languages("python"))["argv"], ["doctor", "--lang", "python"])
        self.assertEqual((await session.run("-recipe", "--"))["argv"], ["run", "--", "-recipe", "--"])
        self.assertEqual((await session.job(4).grep("-dash", stderr=True))["argv"],
                         ["result", "4", "--grep=-dash", "--stderr"])
        self.assertFalse((await session.bg("true"))["ok"])
        with self.assertRaises(sdk.IrippyboxError) as refused:
            await session.start("true")
        self.assertEqual(refused.exception.reply["retry_after_ms"], 500)
        with self.assertRaisesRegex(RuntimeError, "object"):
            await session.request("array")
        grant = "abc7" * 16
        with self.assertRaisesRegex(RuntimeError, "route") as invalid:
            await session.route("test", grant)
        self.assertNotIn(grant, str(invalid.exception))
        with self.assertRaisesRegex(ValueError, "producer grant"):
            await session.start("true", route=grant)
        with self.assertRaises(FileNotFoundError) as missing:
            await sdk.AsyncSession(binary=self.cwd / "missing").jobs()
        self.assertIn("IRIPPYBOX_BIN", missing.exception.__notes__[0])

    async def test_cancel_between_launch_and_transport_delivery_still_reaps_cli(self) -> None:
        self.fake_cli("import time\ntime.sleep(5)\n")
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec
        launched = asyncio.Event()
        deliver = asyncio.Event()
        transport = None

        async def delayed_launch(*args, **kwargs):
            nonlocal transport
            transport, protocol = await spawn(*args, **kwargs)
            launched.set()
            await deliver.wait()
            return transport, protocol

        with patch.object(loop, "subprocess_exec", new=delayed_launch):
            call = asyncio.create_task(self.session().execute("pass"))
            try:
                async with asyncio.timeout(5):
                    await launched.wait()
                    call.cancel()
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    call.cancel()
                    deliver.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await call
                self.assertIsNotNone(transport.get_returncode())
                self.assertTrue(transport.is_closing())
            finally:
                deliver.set()
                if transport is not None:
                    transport.close()

    async def test_close_waits_for_a_just_submitted_execution_before_stopping(self) -> None:
        owner = self.session()
        call = asyncio.create_task(owner.execute("42"))
        await owner.close()
        self.assertEqual(await call, "42")
        # /proc/net/unix can briefly list the accepted stop socket after the
        # listener has closed. Query the session itself to detect an orphan.
        probe = await self.session(name=owner.name).inspect()
        self.assertFalse(probe["ok"])
        self.assertIn("no active session", probe["text"])
        with self.assertRaisesRegex(RuntimeError, "stopped|closed"):
            await owner.execute("43")

    async def test_close_preserves_original_exception_and_allows_shutdown_retry(self) -> None:
        session = self.session()
        busy = {"ok": False, "text": "busy", "error_code": "busy"}
        with patch.object(session, "_send", return_value=busy) as send:
            with self.assertRaises(sdk.IrippyboxError) as refused:
                await session.close()
            self.assertEqual(refused.exception.error_code, "busy")
            with self.assertRaisesRegex(ValueError, "original") as original:
                async with session:
                    raise ValueError("original")
            self.assertIn("cleanup", original.exception.__notes__[0])
            send.return_value = {"ok": True, "text": "stopped"}
            await session.close()
            await session.close()
            self.assertEqual(send.await_count, 3)

    async def test_live_old_async_handle_cannot_cancel_a_recycled_job(self) -> None:
        async with self.session() as session:
            previous = await session.start("true")
            await previous.wait(timeout=5)
            self.assertTrue((await self.session(name=session.name).stop())["ok"])
            current = await session.start("exec sleep 30")
            self.assertEqual(previous.id, current.id)
            self.assertNotEqual(previous.run_id, current.run_id)
            with self.assertRaises(sdk.IrippyboxError) as error:
                await previous.cancel()
            self.assertEqual(error.exception.error_code, "run_changed")
            self.assertEqual((await current.result())["status"], "running")
            self.assertTrue((await current.cancel())["ok"])

    async def test_cancel_reaps_one_cli_even_with_inherited_pipes(self) -> None:
        self.fake_cli("""
from pathlib import Path
import os, subprocess, sys, time
holder = '''
from pathlib import Path
import time
deadline = time.monotonic() + 10
while not Path('release').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path('done').touch()
'''
holder = subprocess.Popen([sys.executable, '-c', holder], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
Path('holder').write_text(str(holder.pid))
Path('pid').write_text(str(os.getpid()))
Path('ready').touch()
time.sleep(10)
""")
        # Also leave stdin full. The child never reads the source.
        call = asyncio.create_task(self.session().execute("x" * 500_000))
        try:
            await self.marker("ready")
            call.cancel()
            done, _ = await asyncio.wait({call}, timeout=2)
            self.assertIn(call, done)
            with self.assertRaises(asyncio.CancelledError):
                await call
            await self.assert_reaped("pid")
            self.assertFalse((self.cwd / "done").exists())
        finally:
            (self.cwd / "release").touch()
            await self.marker("done")
            await self.ended("holder")
            await asyncio.gather(call, return_exceptions=True)

    async def test_cancel_advertised_wait_disconnects_the_poll_only(self) -> None:
        self.fake_cli("""
from pathlib import Path
import json, sys, time
args = sys.argv[4:]
with Path('calls').open('a') as out:
    print(*args, file=out)
if args == ['result', '7', '--wait-ms', '5000']:
    Path('waiting').touch()
    time.sleep(15)
print(json.dumps({'ok':True, 'text':'running', 'status':'running', 'id':7,
                  'run_id':'one', 'returncode':None, 'max_wait_ms':5000}))
""")
        session = self.session(name="shared")
        job = session.job(7)
        wait = asyncio.create_task(job.wait())
        await self.marker("waiting")
        wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait
        self.assertEqual((await job.result())["status"], "running")
        await session.close()
        await session.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await session.jobs()
        self.assertEqual((self.cwd / "calls").read_text().splitlines(),
                         ["result 7", "result 7 --wait-ms 5000", "result 7"])

    async def test_wait_deadline_bounds_a_stalled_poll_without_affecting_another_call(self) -> None:
        self.fake_cli("""
from pathlib import Path
import os, sys, time
job_id = sys.argv[5]
Path('pid' + job_id).write_text(str(os.getpid()))
Path('ready' + job_id).touch()
deadline = time.monotonic() + 10
while not Path('release').exists() and time.monotonic() < deadline:
    time.sleep(0.01)
print('{"ok":true,"text":"released","id":%s,"run_id":"one"}' % job_id)
""")
        session = self.session(timeout=5)
        first = asyncio.create_task(session.job(1).wait(timeout=0.6))
        await self.marker("ready1")
        second = asyncio.create_task(session.job(2).result())
        try:
            await self.marker("ready2")
            self.assertEqual(session.timeout, 5)
            done, _ = await asyncio.wait({first, second}, timeout=2)
            self.assertEqual(done, {first})
            with self.assertRaises(TimeoutError):
                await first
            await self.assert_reaped("pid1")
        finally:
            (self.cwd / "release").touch()
            await asyncio.gather(first, second, return_exceptions=True)
        self.assertEqual((await second)["text"], "released")

    async def test_live_cancelling_an_active_cell_preserves_background_jobs(self) -> None:
        async with self.session() as session:
            await session.execute("answer = 42")
            job = await session.start("exec sleep 30")
            self.assertIsInstance(job, sdk.AsyncJob)
            cell = asyncio.create_task(session.execute(
                "import time\nfrom pathlib import Path\nPath('ready').touch()\ntime.sleep(20)"
            ))
            await self.marker("ready")
            self.assertEqual((await job.result())["status"], "running")
            cell.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cell
            async with asyncio.timeout(5):
                while True:
                    result = await session.execute_result("answer")
                    if result["ok"]:
                        break
                    self.assertIn("busy", result["text"])
                    await asyncio.sleep(0.01)
            self.assertEqual(result["text"], "42")
            with self.assertRaises(TimeoutError):
                await job.wait(timeout=0.1)
            self.assertEqual((await job.result())["status"], "running")
            self.assertTrue((await job.cancel())["ok"])
            self.assertEqual((await job.wait(timeout=5))["status"], "cancelled")
        self.assertTrue((await session.stop())["ok"])
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            await session.jobs()

    async def test_live_named_session_reattach_and_output_limits(self) -> None:
        async with self.session(name="shared", auto_stop=True) as owner:
            async with self.session(name=owner.name) as client:
                await client.execute("value = 9")
                job = await client.start("head -c 1200000 /dev/zero | tr '\\0' 'x'; echo; echo end")
            self.assertEqual(await owner.execute("value"), "9")
            attached = owner.job(job.id, run_id=job.run_id)
            status = await attached.wait(timeout=5)
            self.assertEqual(status["returncode"], 0)
            self.assertTrue(status["stdout_truncated"])
            tail, lines = await asyncio.gather(attached.tail(1), attached.lines(1, 2))
            self.assertEqual(tail["text"], "end")
            self.assertFalse(tail["selection_truncated"])
            self.assertTrue(tail["stdout_truncated"])
            self.assertTrue(lines["selection_truncated"])
            self.assertEqual(base64.b64decode((await attached.read(limit=1))["data_base64"]), b"x")
            self.assertTrue((await attached.receipt())["receipt"]["evidence"]["stdout"]["gaps"])

    async def test_live_shared_verification_and_recovery(self) -> None:
        os.environ["IRIPPYBOX_STATE_DIR"] = str(self.cwd / "archive")
        recipes = self.cwd / ".irippybox/recipes"
        recipes.mkdir(parents=True)
        (self.cwd / "data.json").write_text("{}")
        (recipes / "smoke.json").write_text(json.dumps({
            "builtin": "json", "inputs": ["data.json"], "reusable": True,
        }))
        async with self.session(name="checks", auto_stop=True) as session:
            self.assertTrue((await session.describe("smoke"))["ok"])
            check = await session.verify("smoke", wait=True)
            self.assertEqual(check["receipt"]["checks"]["verdict"], "passed")
            self.assertTrue((await session.verify("smoke", wait=True))["reused"])
            job = session.job(check["id"])
            async with self.session() as reader:
                await reader.execute("pass")
                self.assertEqual((await job.receipt())["run_id"], check["run_id"])
                ref = await job.share(to=reader.name)
                public = (await reader.open_result(ref))["receipt"]
                self.assertEqual(public["run_id"], check["run_id"])
                self.assertNotIn("evidence", public)
                await session.revoke(ref)
                self.assertFalse((await reader.open_result(ref))["ok"])
            await session.progress("Checked JSON")
            await session.handoff("Smoke check", evidence=f"job:{job.id}")
        async with self.session(name="checks", auto_stop=True) as resumed:
            state = await resumed.resume()
            self.assertEqual(state["warnings"], [])
            self.assertEqual(state["handoff"]["evidence"], [f"job:{job.id}"])
            self.assertEqual((await resumed.job(job.id).receipt())["run_id"], check["run_id"])


if __name__ == "__main__":
    unittest.main()
