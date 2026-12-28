"""Tests for the dependency-free Python Session wrapper."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SDK_PATH = Path(__file__).resolve().parents[1] / "python" / "irippybox.py"
SPEC = importlib.util.spec_from_file_location("irippybox_sdk", SDK_PATH)
sdk = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(sdk)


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
            with self.assertRaisesRegex(RuntimeError, "cell failed"):
                session.execute("raise ValueError()")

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
        reply = subprocess.CompletedProcess([], 0, stdout='{"ok":true}', stderr="")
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

    def test_live_session_persists_and_reset_clears_state(self) -> None:
        binary = os.environ.get("IRIPPYBOX_BIN", SDK_PATH.parents[1] / "target/debug/irippybox")
        binary = Path(binary).resolve()
        with tempfile.TemporaryDirectory(prefix="irippybox-sdk-") as cwd:
            env = {"HOME": cwd, "PATH": os.defpath, "IRIPPYBOX_PYTHON": sys.executable}
            with patch.dict(os.environ, env, clear=True), sdk.Session(cwd=cwd, binary=binary) as session:
                session.execute("sdk_value = 8")
                self.assertEqual(session.execute("print(sdk_value + 1)").strip(), "9")
                self.assertTrue(session.reset()["ok"])
                self.assertEqual(
                    session.execute("print(globals().get('sdk_value', 'cleared'))").strip(),
                    "cleared",
                )

    def test_live_recipe_and_handoff_roundtrip(self) -> None:
        binary = os.environ.get("IRIPPYBOX_BIN", SDK_PATH.parents[1] / "target/debug/irippybox")
        binary = Path(binary).resolve()
        with tempfile.TemporaryDirectory(prefix="irippybox-sdk-") as cwd:
            directory = Path(cwd)
            recipes = directory / ".irippybox/recipes"
            recipes.mkdir(parents=True)
            (recipes / "-recipe.py").write_text("print(__import__('json').dumps(args))\n")
            (recipes / "-check.json").write_text(json.dumps({"command": ["touch", "ran-check"]}))
            env = {"HOME": cwd, "PATH": os.defpath, "IRIPPYBOX_PYTHON": sys.executable}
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


if __name__ == "__main__":
    unittest.main()
