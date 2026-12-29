"""Exercise workflow helpers through the CLI and the persistent Python worker."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from support import WINDOWS


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("workflow_sdk", ROOT / "python/irippybox/__init__.py")
sdk = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sdk)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.cwd = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binary = Path(os.getenv("IRIPPYBOX_BIN", ROOT / "target/local/debug/irippybox")).resolve()
        env = {key: value for key, value in os.environ.items() if not key.startswith("IRIPPYBOX_")}
        env["IRIPPYBOX_PYTHON"] = sys.executable
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.session = sdk.Session(name="workflow", cwd=self.cwd, binary=binary)
        self.addCleanup(self.session.stop)

    def execute(self, code):
        return self.session.execute(code)

    def check_cell_error(self, code, detail):
        with self.assertRaises(sdk.IrippyboxError) as failure:
            self.execute(code)
        self.assertIn(detail, failure.exception.reply["text"])
        self.assertNotIn(detail, str(failure.exception))

    def test_recipe_promotion_and_rollback_preserve_reviewed_bytes(self):
        first_source = 'print("first")\n'
        second_source = 'print("second")\n'
        self.execute(
            f'first = recipes.export("example", {first_source!r})\n'
            'assert recipes.list(kind="python") == []\n'
            f'assert recipes.review("example", first["digest"])["source"] == {first_source!r}'
        )
        self.assertFalse((self.cwd / ".irippybox/recipes/example.py").exists())
        self.check_cell_error('recipes.promote("example", first["digest"])', "explicit approval")
        self.execute('recipes.promote("example", first["digest"], approve=True)')
        clean = sdk.Session(name="recipe-check", cwd=self.cwd, binary=self.session.binary)
        self.addCleanup(clean.stop)
        self.assertEqual(clean.request("run", "example")["text"].strip(), "first")

        self.execute(f'second = recipes.export("example", {second_source!r})')
        self.check_cell_error('recipes.promote("example", second["digest"], approve=True)',
                              "changed since review")
        self.execute(
            'review = recipes.review("example", second["digest"])\n'
            'recipes.promote("example", second["digest"], '
            'current_digest=review["current_digest"], approve=True)'
        )
        self.assertEqual(clean.request("run", "example")["text"].strip(), "second")
        self.execute(
            'recipes.rollback("example", first["digest"], '
            'current_digest=second["digest"], approve=True)'
        )
        self.assertEqual(clean.request("run", "example")["text"].strip(), "first")

        active = self.cwd / ".irippybox/recipes/example.py"
        active.write_text("print('edited by someone else')\n")
        self.check_cell_error(
            'recipes.promote("example", second["digest"], current_digest=first["digest"], approve=True)',
            "changed since review",
        )
        self.assertEqual(active.read_text(), "print('edited by someone else')\n")

    def test_recipe_rejects_tampered_drafts_and_symlink_targets(self):
        source = "print(42)\n"
        code = f'import json\nprint(json.dumps(recipes.export("check", {source!r})))'
        draft = json.loads(self.execute(code))
        draft_path = self.cwd / draft["path"]
        draft_path.write_text("print(100)\n")
        self.check_cell_error(f'recipes.promote("check", {draft["digest"]!r}, approve=True)',
                              "bytes changed since review")
        outside = self.cwd / "outside"
        outside.mkdir()
        drafts = self.cwd / ".irippybox/recipe-drafts"
        drafts.rename(drafts.with_name("previous-drafts"))
        drafts.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            self.execute(code)
        self.assertEqual(list(outside.iterdir()), [])

    def test_promoted_builtin_json_recipe_validates_document(self):
        (self.cwd / "data.json").write_text('{"ready": true}')
        verdict = self.execute(
            'draft = recipes.export("document", {"builtin": "json", "inputs": ["data.json"]}, '
            'kind="verification")\n'
            'recipes.promote("document", draft["digest"], kind="verification", approve=True)\n'
            'check = verify("document")\n'
            'await check.finished()\n'
            'print(check.receipt()["checks"]["verdict"])'
        )
        self.assertEqual(verdict.strip(), "passed")

    def test_map_batch_comparison_and_bisect_use_real_receipts(self):
        program = (
            "import sys; from pathlib import Path; "
            "good = int(sys.argv[1]) < int(Path('threshold').read_text()); "
            "print('ok check' if good else 'fail check'); sys.exit(not good)"
        )
        spec = {"command": [sys.executable, "-c", program, "{item}"], "expected_checks": ["check"]}
        (self.cwd / "threshold").write_text("3")
        self.execute(
            f'draft = recipes.export("check", {spec!r}, kind="verification")\n'
            'recipes.promote("check", draft["digest"], kind="verification", approve=True)\n'
            'baseline = await recipes.map("check", ["1", "2", "3"], max_parallel=2)\n'
            'assert [row["item"] for row in baseline.failures()] == ["3"]'
        )
        (self.cwd / "threshold").write_text("2")
        result = json.loads(self.execute(
            'import json\n'
            'current = await recipes.map("check", ["1", "2", "4"], max_parallel=2)\n'
            'comparison = diff_runs(baseline, current)\n'
            'boundary = await recipes.bisect("check", ["0", "1", "2", "3", "4"])\n'
            'print(json.dumps([comparison, boundary]))'
        ))
        changes, bisect = result
        self.assertEqual(changes["compared"], 2)
        self.assertEqual(changes["added"], ["4"])
        self.assertEqual(changes["removed"], ["3"])
        self.assertEqual([change["item"] for change in changes["changed"]], ["2"])
        self.assertEqual(changes["changed"][0]["status"], ["passed", "failed"])
        self.assertFalse(changes["changed"][0]["evidence"]["same_output"]["stdout"])
        self.assertEqual(bisect["first_failure"], "2")
        self.assertLessEqual(len(bisect["jobs"]), 5)

    def test_watch_race_preserves_job_and_exports_progress_and_handoff(self):
        program = ("from pathlib import Path\nimport time\n"
                   "Path('watched').touch()\n"
                   "while not Path('release').exists(): time.sleep(0.01)")
        output = json.loads(self.execute(
            'import json\nfrom pathlib import Path\n'
            'change = watch.file("watched")\n'
            f'job = bg({[sys.executable, "-c", program]!r})\n'
            'event = await wait_any(job.finished(), change, timeout=3)\n'
            'assert job.status == "running"\n'
            'Path("release").touch()\n'
            'await job.finished(timeout=3)\n'
            'progress.tick("Watched file changed", job=job.id)\n'
            'handoff.write("Review the result", next_action="touch forbidden", evidence=["watched"])\n'
            'print(json.dumps([event, json.loads(handoff.export())]))'
        ))
        self.assertEqual(output[0]["change"], "created")
        self.assertEqual(output[1]["progress"][0]["message"], "Watched file changed")
        self.assertEqual(output[1]["handoff"]["next_action"], "touch forbidden")
        self.assertFalse((self.cwd / "forbidden").exists())

    def test_git_status_parses_nul_delimited_paths(self):
        subprocess.run(["git", "init", "--quiet", "--initial-branch=workflow"], cwd=self.cwd,
                       capture_output=True, check=True)
        # Windows allows no newline in a name.
        names = {"with spaces", "wïth äccents" if WINDOWS else "with\nnewline"}
        for name in names:
            (self.cwd / name).touch()
        status = json.loads(self.execute('import json\nprint(json.dumps(git.status()))'))
        self.assertEqual(status["branch"], "workflow")
        self.assertEqual({row["path"] for row in status["files"]}, names)
        self.assertTrue(all(row["worktree"] == "?" for row in status["files"]))

    def test_history_is_opt_in_bounded_redacted_and_ephemeral(self):
        self.execute('not_collected = "skip this cell"')
        self.assertEqual(self.execute('history.recent()').strip(), "[]")
        self.execute("history.enable(limit=2)")
        self.execute('evicted = "older than the cap"')
        retained = 'secret = "raw-source-fixture"'
        self.execute(retained)
        self.check_cell_error('raise ValueError("failed deliberately")', "failed deliberately")
        result = json.loads(self.execute(
            'import json\n'
            'recent = history.recent()\n'
            'chosen = recent[-1]["id"]\n'
            'print(json.dumps([recent, history[chosen], history.source(chosen), '
            'history.export([chosen]), history.export([chosen], include_source=True)]))'
        ))
        recent, entry, source, summary, exported = result
        self.assertEqual([item["status"] for item in recent], ["error", "ok"])
        self.assertTrue(all("source" not in item for item in recent))
        self.assertEqual(entry, recent[-1])
        self.assertNotIn("raw-source-fixture", summary)
        self.assertIn(retained, exported)
        self.assertEqual(source, retained)
        self.execute("# " + "x" * 9000)
        self.assertEqual(self.execute('history.recent(1)[0]["source_available"]').strip(), "False")
        self.session.stop()
        restarted = sdk.Session(name=self.session.name, cwd=self.cwd, binary=self.session.binary)
        self.addCleanup(restarted.stop)
        self.assertEqual(restarted.execute('history.recent()').strip(), "[]")

    def test_job_parsers_report_line_evidence_and_keep_exit_status(self):
        program = (
            "import sys\n"
            "print('{\"ok\": 1}')\n"
            "print('{\"id\": 1, \"id\": 2}')\n"
            "print('{\"last\": true}')\n"
            "print('src/main.c:4:8: warning: unused name', file=sys.stderr)\n"
            "print('error[E0308]: mismatched types', file=sys.stderr)\n"
            "print(' --> src/main.rs:7:2', file=sys.stderr)\n"
            "print('lib.ts(2,3): error TS2322: bad value', file=sys.stderr)\n"
            "sys.exit(2)\n"
        )
        result = json.loads(self.execute(
            'import json\n'
            f'job = sh({[sys.executable, "-c", program]!r})\n'
            'print(json.dumps([job.json_lines(), job.json_lines(limit=1), job.diagnostics()]))'
        ))
        jsonl, limited, diagnostics = result
        self.assertEqual(jsonl["status"], "partial")
        self.assertEqual(jsonl["job_status"], "failed")
        self.assertEqual(jsonl["returncode"], 2)
        self.assertEqual([row["output_line"] for row in jsonl["entries"]], [1, 3])
        self.assertEqual([row["output_line"] for row in jsonl["errors"]], [2])
        self.assertFalse(jsonl["truncated"])
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["lines_scanned"], 1)
        self.assertEqual(diagnostics["status"], "parsed")
        self.assertEqual([row["output_line"] for row in diagnostics["entries"]], [1, 2, 4])
        self.assertEqual(diagnostics["entries"][1]["location_output_line"], 3)
        self.assertEqual(diagnostics["entries"][1]["code"], "E0308")
        self.assertEqual(diagnostics["entries"][2]["location"],
                         {"path": "lib.ts", "line": 2, "column": 3})

        large_line = 'print("{}"); print("1" + " " * 70000 + "unavailable tail")'
        large = json.loads(self.execute(
            f'large_job = sh({[sys.executable, "-c", large_line]!r})\n'
            'print(json.dumps(large_job.json_lines()))'
        ))
        self.assertTrue(large["truncated"])
        self.assertEqual(large["entries"], [{"output_line": 1, "value": {}}])
        self.assertEqual(large["errors"], [])


if __name__ == "__main__":
    unittest.main()
