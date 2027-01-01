"""Offline language diagnostics, installer and selection checks."""

import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from support import WINDOWS, home_env, program


ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
NODE = shutil.which("node")
if NODE:
    version = subprocess.check_output([NODE, "-p", "process.versions.node"], text=True)
    if tuple(map(int, version.strip().split(".")[:2])) < (22, 13):
        NODE = None
DOWNLOADS = json.loads((ROOT / "python/runtime_downloads.json").read_text(encoding="utf-8"))


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = Path(folder.name).resolve()
        self.runtimes = self.cwd / "runtime dir"
        self.env = {**home_env(self.cwd), "PATH": str(self.cwd),
                    "IRIPPYBOX_PYTHON": sys.executable, "IRIPPYBOX_RUNTIME_DIR": str(self.runtimes)}

    def call(self, *args, ok=True):
        result = subprocess.run([BINARY, "--json", *args], cwd=self.cwd, env=self.env,
                                capture_output=True, timeout=45)
        self.assertTrue(result.stdout, result.stderr)
        reply = json.loads(result.stdout)
        self.assertEqual(reply["ok"], ok, reply)
        self.assertEqual(result.returncode == 0, ok, reply)
        return reply

    def test_diagnostics_report_missing_languages_without_installing(self):
        self.assertNotIn("languages", self.call("doctor"))
        all_languages = self.call("doctor", "--languages", ok=False)["languages"]
        self.assertEqual(set(all_languages), {"python", "javascript", "typescript", "julia", "rust", "go", "mojo"})
        self.assertIn("setup --lang go --apply", all_languages["go"]["hint"])
        self.assertEqual(all_languages["python"]["version"], ".".join(map(str, sys.version_info[:3])))
        self.assertFalse(all_languages["javascript"]["available"])
        self.assertIn("setup --lang javascript --apply", all_languages["javascript"]["hint"])
        self.assertNotIn("RuntimeError:", all_languages["julia"].get("reason", ""))
        self.assertFalse(self.runtimes.exists())

    def test_setup_previews_are_read_only(self):
        for name, expected in [("js", "javascript"), ("ts", "typescript")]:
            with self.subTest(name=name):
                preview = self.call("setup", "--lang", name)
                self.assertEqual(list(preview["languages"]), [expected])
                self.assertFalse(preview["applied"] or preview["changed"])
                self.assertIn("Node.js", preview["plan"][0])
                if name == "ts":
                    self.assertIn("TypeScript", preview["plan"][1])
        self.assertFalse(self.runtimes.exists())

    def test_go_setup_requires_explicit_packages_and_apply(self):
        program(self.cwd / "go", 'open("ran", "w").close()')
        args = ("setup", "--lang", "go", "--package", "./native")
        plan = self.call(*args, "--package", "example.org/driver")
        self.assertFalse(plan["applied"] or plan["changed"])
        self.assertIn("./native, example.org/driver", plan["text"])
        for invalid in ("./...", "std", "all", "cmd", "example.org/name@latest", ""):
            self.call(*args, f"--package={invalid}", ok=False)
        self.call("setup", "--lang", "js", "--package", "./native", ok=False)
        with patch.dict(self.env, IRIPPYBOX_PROFILE="restricted"):
            self.call(*args, "--apply", ok=False)
        self.assertFalse((self.cwd / "ran").exists())
        self.assertFalse(self.runtimes.exists())

    def test_working_python_is_kept(self):
        reply = self.call("setup", "--lang", "python", "--apply")
        self.assertFalse(reply["changed"])
        self.assertTrue(reply["applied"])
        self.assertEqual(reply["plan"], [])
        self.assertFalse((self.runtimes / "v1/python.current").exists())

    def test_overrides_take_priority_and_invalid_paths_fail_closed(self):
        for name, key in [("python", "IRIPPYBOX_PYTHON"), ("js", "IRIPPYBOX_NODE"),
                          ("julia", "IRIPPYBOX_JULIA_KERNEL")]:
            with self.subTest(name=name), patch.dict(self.env, {key: "missing"}):
                rejected = self.call("setup", "--lang", name, "--apply", ok=False)
                self.assertIn(key, rejected["text"])
                self.assertFalse(rejected["changed"] or rejected["applied"])
        self.assertEqual(list(self.runtimes.glob("v1/*.current")), [])

    def test_invalid_directory_and_restricted_profile(self):
        with patch.dict(self.env, IRIPPYBOX_RUNTIME_DIR="relative"):
            self.assertIn("absolute", self.call("doctor", "--lang", "python", ok=False)["text"])
        with patch.dict(self.env, IRIPPYBOX_PROFILE="restricted"):
            self.assertIn("restricted", self.call("setup", "--lang", "js", "--apply", ok=False)["text"])
        self.assertFalse(self.runtimes.exists())

    def test_invalid_language_and_conflicting_options(self):
        for args in [("setup", "--lang", "xyz"), ("doctor", "--lang", "ts", "--languages")]:
            result = subprocess.run([BINARY, *args], cwd=self.cwd, env=self.env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.runtimes.exists())

    def test_node_version_and_managed_selection(self):
        self.call("setup", "--lang", "python", "--apply")
        root = self.runtimes / "v1"
        home = root / "javascript-abc123"
        home.mkdir()
        program(home / "node", 'print("v22.18.0")')
        override = program(self.cwd / "older", 'print("v22.12.0")')
        pointer = root / "javascript.current"
        pointer.write_text(home.name)
        report = self.call("doctor", "--lang", "js")["languages"]["javascript"]
        self.assertTrue(report["managed"])
        self.assertEqual(report["version"], "22.18.0")
        with patch.dict(self.env, IRIPPYBOX_NODE=str(override)):
            self.assertIn("too old", self.call("doctor", "--lang", "js", ok=False)["text"])
        pointer.write_text("javascript-abc123/../javascript-abc123")
        self.assertFalse(self.call("doctor", "--lang", "js", ok=False)["languages"]["javascript"]["available"])

    def test_rust_library_directory_is_local_to_the_kernel(self):
        locate = runpy.run_path(ROOT / "python/kernel_spec.py")["rust_library_path"]
        libdir = self.cwd / "target libdir"
        libdir.mkdir()
        program(self.cwd / "rustc", f"""
import sys
assert sys.argv[1:] == ["--print", "target-libdir"]
print({str(libdir)!r})
""")
        self.assertEqual(locate(self.env), os.pathsep.join([str(libdir), str(self.cwd)]))
        self.assertEqual(self.env["PATH"], str(self.cwd))
        libdir.rmdir()
        with self.assertRaisesRegex(RuntimeError, "target library directory"):
            locate(self.env)

    @unittest.skipIf(WINDOWS, "Windows can find the Python launcher independently of PATH")
    def test_python_bootstrap_is_explicit_and_idempotent(self):
        self.env.pop("IRIPPYBOX_PYTHON")
        program(self.cwd / "uv", """
from pathlib import Path
import sys
assert sys.argv[1] == "venv" and "--managed-python" in sys.argv
target = Path(sys.argv[-1]) / "bin/python"
target.parent.mkdir(parents=True)
target.symlink_to(sys.executable)
""")
        self.assertIn("uv", self.call("setup", "--lang", "python")["text"])
        self.assertFalse(self.runtimes.exists())
        self.assertTrue(self.call("setup", "--lang", "python", "--apply")["changed"])
        self.assertFalse(self.call("setup", "--lang", "python", "--apply")["changed"])
        self.assertTrue(self.call("doctor", "--lang", "python")["languages"]["python"]["managed"])

    @unittest.skipUnless(NODE, "Requires a Node executable")
    def test_diagnostics_do_not_execute_a_workspace_compiler(self):
        self.env["IRIPPYBOX_NODE"] = NODE
        package = self.cwd / "node_modules/typescript"
        (package / "lib").mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({
            "name": "typescript", "version": "6.0.3", "main": "lib/typescript.js",
        }))
        (package / "lib/typescript.js").write_text("require('fs').writeFileSync('ran', 'x')")
        self.env["NODE_OPTIONS"] = "--require=typescript"
        info = self.call("doctor", "--lang", "ts")["languages"]["typescript"]
        self.assertEqual(info["version"], "6.0.3")
        self.assertFalse(self.call("setup", "--lang", "ts", "--apply")["changed"])
        self.assertFalse((self.cwd / "ran").exists())

    @unittest.skipUnless(os.getenv("IRIPPYBOX_TEST_TS_SETUP"), "Opt in to downloading TypeScript")
    def test_setup_and_run_managed_compiler(self):
        self.assertIsNotNone(NODE, "This check requires Node.js 22.13+")
        self.env["IRIPPYBOX_NODE"] = NODE
        self.addCleanup(subprocess.run, [BINARY, "stop"], env=self.env, cwd=self.cwd,
                        capture_output=True, timeout=15)
        installed = self.call("setup", "--lang", "ts", "--apply")
        self.assertTrue(installed["changed"])
        self.assertTrue(installed["languages"]["typescript"]["managed"])
        self.assertFalse(self.call("setup", "--lang", "ts", "--apply")["changed"])
        self.assertIn("TS2322", self.call("exec", "--lang", "ts", "const x: number = 'oops'", ok=False)["text"])
        self.call("exec", "--lang", "ts", "const x: number = 21")
        self.assertEqual(self.call("exec", "--lang", "js", "x * 2")["text"], "42")


class InstallerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = Path(folder.name)
        self.root = self.cwd / "installs"
        self.root.mkdir()
        # Mirror the embedded program and supply only local fixture URLs.
        self.tools = {"__name__": "offline"}
        for filename in ("installer.py", "go_setup.py", "languages.py"):
            source = (ROOT / "python" / filename).read_text(encoding="utf-8")
            exec(compile(source, filename, "exec"), self.tools)
        self.tools["check"] = lambda *args: {"available": True}

    def archive(self, member):
        path = self.cwd / "fixture.tgz"
        with tarfile.open(path, "w:gz") as archive:
            entry = tarfile.TarInfo(member)
            entry.size = 5
            archive.addfile(entry, io.BytesIO(b"hello"))
        return {"url": path.as_uri(), "sha512": hashlib.sha512(path.read_bytes()).hexdigest()}

    def install(self, source):
        request = {"root": str(self.root), "spec": "", "downloads": {"typescript": {"any": source}}}
        return self.tools["provision"]("typescript", {}, request)

    def test_downloads_are_pinned(self):
        for targets in DOWNLOADS.values():
            for entry in targets.values():
                self.assertTrue(entry["url"].startswith("https://"))
                algorithm = "sha512" if "sha512" in entry else "sha256"
                self.assertEqual(len(bytes.fromhex(entry[algorithm])), hashlib.new(algorithm).digest_size)

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "Needs a Python with extraction filters")
    def test_verify_then_switch_and_keep_previous_on_error(self):
        source = self.archive("package/lib/typescript.js")
        self.install(source)
        pointer = self.root / "typescript.current"
        original = pointer.read_text()
        self.assertEqual((self.root / original / "package/lib/typescript.js").read_bytes(), b"hello")
        with self.assertRaisesRegex(RuntimeError, "Checksum mismatch"):
            self.install({**source, "sha512": "0" * 128})
        self.tools["check"] = lambda *args: {"available": False, "reason": "broken runtime"}
        with self.assertRaisesRegex(RuntimeError, "broken runtime"):
            self.install(source)
        self.assertEqual(pointer.read_text(), original)
        self.assertEqual(set(self.root.iterdir()), {pointer, self.root / original})

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "Needs a Python with extraction filters")
    def test_extraction_cannot_escape_the_installation_directory(self):
        with self.assertRaises(tarfile.TarError):
            self.install(self.archive("../escaped"))
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
