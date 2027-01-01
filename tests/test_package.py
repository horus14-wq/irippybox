"""Test distribution contents and licence validation without network access."""

import hashlib
import importlib.util
import json
import re
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("irippybox_package", ROOT / "scripts/package.py")
packager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(packager)


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="irippybox-package-")
        self.path = Path(self.temp.name)
        self.binary = self.path / "binary"
        self.binary.write_bytes(b"#!/bin/sh\necho irippybox\n")
        self.binary.chmod(0o755)
        self.source = self.path / "crate"
        self.source.mkdir()
        (self.source / "Cargo.toml").write_text("[package]\nname = 'example'\nversion = '1'\n")
        (self.source / "LICENSE-MIT").write_bytes(b"test licence text\n")
        (self.source / "NOTICE").write_bytes(b"test notice\n")
        locked = tomllib.loads((ROOT / "Cargo.lock").read_text())
        dependency = next(item for item in locked["package"] if item.get("checksum"))
        crate = {**dependency, "id": "dep", "manifest_path": str(self.source / "Cargo.toml"),
                 "license": "MIT", "license_file": None}
        self.meta = {"packages": [{"id": "root", "name": "irippybox", "version": "0"}, crate],
                     "resolve": {"root": "root", "nodes": [
                         {"id": "root", "deps": [{"pkg": "dep", "dep_kinds": [{"kind": None}]}]},
                         {"id": "dep", "deps": []}]}}

    def tearDown(self):
        self.temp.cleanup()

    def test_bundle_contents_checksums_licences_and_reproducibility(self):
        first, second = self.path / "first.tar.gz", self.path / "second.tar.gz"
        for output in (first, second):
            packager.package(self.binary, output, "x86_64-unknown-linux-gnu", self.meta)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with tarfile.open(first, "r:gz") as tar:
            names = set(tar.getnames())
            for path in ("bin/irippybox", "python/irippybox/__init__.py", "python/irippybox/py.typed",
                         "skills/irippybox/SKILL.md", "skills/irippybox-mairc/SKILL.md",
                         "skills/irippybox-runtimes/SKILL.md",
                         "LICENSE", "README.md", "GUIDE.md", "COOLIDEAS.md", "THIRD_PARTY_NOTICES.md",
                         "Cargo.lock", "DEPENDENCIES.json"):
                self.assertIn("irippybox/" + path, names)
            for document in ("README.md", "GUIDE.md", "COOLIDEAS.md", "SECURITY.md"):
                page = tar.extractfile("irippybox/" + document).read().decode("utf-8")
                for link in re.findall(r"\]\(([^)]+)\)", page):
                    target = urlsplit(link)
                    if not target.scheme and target.path:
                        with self.subTest(document=document, link=link):
                            self.assertIn("irippybox/" + target.path, names)
                            if target.fragment and target.path.endswith(".md"):
                                contents = tar.extractfile("irippybox/" + target.path).read().decode()
                                headings = re.findall(r"^#+ (.+)$", contents, re.MULTILINE)
                                self.assertIn(target.fragment, [h.lower().replace(" ", "-") for h in headings])
            manifest = json.load(tar.extractfile("irippybox/DEPENDENCIES.json"))
            self.assertEqual(manifest["binary_sha256"], hashlib.sha256(self.binary.read_bytes()).hexdigest())
            self.assertIn("not verified", manifest["build_provenance"])
            dependency, = manifest["dependencies"]
            self.assertEqual(dependency["license"], "MIT")
            contents = [tar.extractfile("irippybox/" + path).read() for path in dependency["license_files"]]
            self.assertIn(b"test licence text\n", contents)
            self.assertIn(b"test notice\n", contents)
        with self.assertRaises(FileExistsError):
            packager.package(self.binary, first, "x86_64-unknown-linux-gnu", self.meta)

    def test_static_package_includes_toolchain_and_runtime_notices(self):
        output = self.path / "static.tar.gz"
        target = "x86_64-unknown-linux-musl"
        with self.assertRaisesRegex(ValueError, "--rust-docs"):
            packager.package(self.binary, output, target, self.meta)
        docs = self.path / "rust"
        (docs / "licenses").mkdir(parents=True)
        (docs / "COPYRIGHT-library.html").write_text("toolchain report")
        for name in ("MIT", "Apache-2.0"):
            (docs / "licenses" / f"{name}.txt").write_text(name)
        packager.package(self.binary, output, target, self.meta, rust_docs=docs)
        with tarfile.open(output, "r:gz") as tar:
            manifest = json.load(tar.extractfile("irippybox/DEPENDENCIES.json"))
            self.assertEqual(manifest["target"], target)
            for path in ("musl/COPYRIGHT", "libunwind/LICENSE.TXT"):
                self.assertIn("licenses/" + path, manifest["runtime_notices"])
                self.assertEqual(tar.extractfile("irippybox/licenses/" + path).read(),
                                 (ROOT / "third_party" / path).read_bytes())
            self.assertEqual(tar.extractfile("irippybox/licenses/rust/COPYRIGHT-library.html").read(),
                             b"toolchain report")
        mac = self.path / "mac.tar.gz"
        with self.assertRaisesRegex(ValueError, "--rust-docs"):
            packager.package(self.binary, mac, "aarch64-apple-darwin", self.meta)
        packager.package(self.binary, mac, "aarch64-apple-darwin", self.meta, rust_docs=docs)
        with tarfile.open(mac, "r:gz") as tar:
            notices = json.load(tar.extractfile("irippybox/DEPENDENCIES.json"))["runtime_notices"]
        self.assertIn("licenses/rust/licenses/MIT.txt", notices)
        self.assertFalse([path for path in notices if "musl" in path])
        with self.assertRaisesRegex(ValueError, "Linux, macOS or Windows"):
            packager.package(self.binary, self.path / "other.tar.gz", "x86_64-unknown-freebsd", self.meta)
        target = "aarch64-pc-windows-msvc"
        with self.assertRaisesRegex(ValueError, "zip for Windows"):
            packager.package(self.binary, self.path / "other.tar.gz", target, self.meta, rust_docs=docs)
        first, second = self.path / "first.zip", self.path / "second.zip"
        for output in (first, second):
            packager.package(self.binary, output, target, self.meta, rust_docs=docs)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with zipfile.ZipFile(first) as archive:
            self.assertIsNone(archive.testzip())
            program = archive.getinfo("irippybox/bin/irippybox.exe")
            self.assertEqual(program.external_attr >> 16, 0o100755)
            self.assertEqual(archive.read(program), self.binary.read_bytes())
            manifest = json.loads(archive.read("irippybox/DEPENDENCIES.json"))
            self.assertEqual({name.removeprefix("irippybox/") for name in archive.namelist()}
                             & set(manifest["runtime_notices"]), set(manifest["runtime_notices"]))
        self.assertEqual(manifest["target"], target)
        self.assertIn("licenses/rust/licenses/MIT.txt", manifest["runtime_notices"])
        with self.assertRaises(FileExistsError):
            packager.package(self.binary, first, target, self.meta, rust_docs=docs)

    def test_refuses_missing_license_text_before_creating_package(self):
        (self.source / "LICENSE-MIT").rename(self.path / "outside")
        output = self.path / "missing.tar.gz"
        with self.assertRaisesRegex(ValueError, "missing licence text"):
            packager.package(self.binary, output, "x86_64-unknown-linux-gnu", self.meta)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
