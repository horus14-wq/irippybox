#!/usr/bin/env python3
"""Bundle an existing executable and offline dependency notices."""

import argparse
import gzip
import hashlib
import io
import json
import os
import platform
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]


def host_target():
    system = {"linux": "unknown-linux-gnu", "darwin": "apple-darwin", "win32": "pc-windows-msvc"}.get(sys.platform)
    machine = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(
        platform.machine().lower())
    if not system or not machine:
        raise ValueError("specify --target for this system")
    return f"{machine}-{system}"


def metadata(target):
    result = subprocess.run(
        ["cargo", "metadata", "--offline", "--locked", "--format-version", "1", "--filter-platform", target],
        cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode:
        raise ValueError(f"offline cargo metadata failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def inventory(meta, lock):
    packages = {package["id"]: package for package in meta["packages"]}
    nodes = {node["id"]: node for node in meta["resolve"]["nodes"]}
    root = meta["resolve"]["root"]
    if root not in nodes:
        raise ValueError("cargo metadata has no root dependency graph")
    seen, pending = set(), [root]
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        if key not in nodes or key not in packages:
            raise ValueError("cargo metadata has an incomplete dependency graph")
        seen.add(key)
        for dep in nodes[key]["deps"]:
            if any(kind.get("kind") != "dev" for kind in dep["dep_kinds"]):
                pending.append(dep["pkg"])
    locked = {(item["name"], item["version"], item.get("source")): item
              for item in lock["package"]}
    result, files = [], []
    for key in sorted(seen - {root}, key=lambda key: (packages[key]["name"], packages[key]["version"])):
        package = packages[key]
        name, version, source = package["name"], package["version"], package.get("source")
        record = locked.get((name, version, source))
        if record is None or not source or not record.get("checksum"):
            raise ValueError(f"missing locked registry provenance for {name} {version}")
        root_dir = Path(package["manifest_path"]).parent
        licence = package.get("license")
        declared_file = package.get("license_file")
        candidates = [path for path in root_dir.iterdir() if path.is_file() and
                      path.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE", "UNLICENSE"))]
        if declared_file:
            declared = root_dir / declared_file
            if not declared.is_file():
                raise ValueError(f"declared licence file missing for {name} {version}")
            candidates.append(declared)
        candidates = sorted(set(candidates), key=lambda path: str(path))
        license_files = [path for path in candidates if not path.name.upper().startswith("NOTICE")]
        if not licence and not declared_file:
            raise ValueError(f"missing licence declaration for {name} {version}")
        if not license_files:
            raise ValueError(f"missing licence text for {name} {version}; populate the offline cache")
        paths = []
        for index, path in enumerate(candidates):
            # Avoid collisions and do not leak local source paths into the package.
            package_path = f"licenses/{name}-{version}/{index:02}-{path.name}"
            paths.append(package_path)
            files.append((package_path, path.read_bytes(), 0o644))
        result.append({"name": name, "version": version, "source": source,
                       "checksum": record["checksum"], "license": licence,
                       "license_files": paths})
    return result, files


def add(tar, name, data, mode=0o644):
    info = tarfile.TarInfo("irippybox/" + name)
    info.size = len(data)
    info.mode = mode
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    tar.addfile(info, io.BytesIO(data))


def add_zip(archive, name, data, mode=0o644):
    # The oldest date that ZIP can hold keeps the archive reproducible.
    info = zipfile.ZipInfo("irippybox/" + name)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | mode) << 16
    archive.writestr(info, data)


def runtime_notices(target, rust_docs):
    """Collect notices from the toolchain used to compile the release."""
    if rust_docs is None:
        if not target.endswith("-gnu"):
            raise ValueError("a release requires --rust-docs from the build toolchain")
        return []
    docs = Path(rust_docs)
    rust_licenses = sorted((docs / "licenses").glob("*.txt"))
    if not rust_licenses:
        raise ValueError("missing Rust toolchain license texts")
    notices = [("licenses/rust/COPYRIGHT-library.html",
                (docs / "COPYRIGHT-library.html").read_bytes(), 0o644)]
    notices.extend((f"licenses/rust/licenses/{path.name}", path.read_bytes(), 0o644)
                   for path in rust_licenses)
    if target.endswith("-musl"):
        for name in ("musl/COPYRIGHT", "libunwind/LICENSE.TXT"):
            notices.append((f"licenses/{name}", (ROOT / "third_party" / name).read_bytes(), 0o644))
    return notices


def package(binary, output, target, meta=None, *, rust_docs=None):
    binary = Path(binary)
    output = Path(output)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("--binary must name an existing executable")
    if not target.endswith(("-linux-gnu", "-linux-musl", "-apple-darwin", "-windows-msvc")):
        raise ValueError("target must be a Linux, macOS or Windows Rust target")
    windows = target.endswith("-windows-msvc")
    if not output.name.endswith(".zip" if windows else ".tar.gz"):
        raise ValueError("--output must end with .zip for Windows and .tar.gz for other systems")
    lock_bytes = (ROOT / "Cargo.lock").read_bytes()
    lock = tomllib.loads(lock_bytes.decode("utf-8"))
    dependencies, licenses = inventory(meta if meta is not None else metadata(target), lock)
    notices = runtime_notices(target, rust_docs)
    binary_bytes = binary.read_bytes()
    files = [
        ("bin/irippybox.exe" if windows else "bin/irippybox", binary_bytes, 0o755),
        ("python/irippybox/__init__.py", (ROOT / "python/irippybox/__init__.py").read_bytes(), 0o644),
        ("python/irippybox/py.typed", (ROOT / "python/irippybox/py.typed").read_bytes(), 0o644),
        ("skills/irippybox/SKILL.md", (ROOT / "skills/irippybox/SKILL.md").read_bytes(), 0o644),
        ("skills/irippybox-mairc/SKILL.md", (ROOT / "skills/irippybox-mairc/SKILL.md").read_bytes(), 0o644),
        ("skills/irippybox-runtimes/SKILL.md", (ROOT / "skills/irippybox-runtimes/SKILL.md").read_bytes(), 0o644),
        ("README.md", (ROOT / "README.md").read_bytes(), 0o644),
        ("GUIDE.md", (ROOT / "GUIDE.md").read_bytes(), 0o644),
        ("COOLIDEAS.md", (ROOT / "COOLIDEAS.md").read_bytes(), 0o644),
        ("SECURITY.md", (ROOT / "SECURITY.md").read_bytes(), 0o644),
        ("LICENSE", (ROOT / "LICENSE").read_bytes(), 0o644),
        ("THIRD_PARTY_NOTICES.md", (ROOT / "THIRD_PARTY_NOTICES.md").read_bytes(), 0o644),
        ("Cargo.lock", lock_bytes, 0o644),
    ]
    manifest = {"format": 1, "target": target,
                "binary_sha256": hashlib.sha256(binary_bytes).hexdigest(),
                "lockfile_sha256": hashlib.sha256(lock_bytes).hexdigest(),
                "build_provenance": "supplied binary; relationship to lockfile not verified",
                "dependencies": dependencies,
                "runtime_notices": [path for path, _, _ in notices]}
    files.append(("DEPENDENCIES.json", (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(), 0o644))
    files.extend(licenses)
    files.extend(notices)
    # Exclusive creation avoids overwriting an existing package.
    with output.open("xb") as raw:
        if windows:
            with zipfile.ZipFile(raw, "w") as archive:
                for name, data, mode in sorted(files):
                    add_zip(archive, name, data, mode)
            return
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as tar:
                for name, data, mode in sorted(files):
                    add(tar, name, data, mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, help="existing irippybox executable")
    parser.add_argument("--output", required=True, help="new .tar.gz file, or .zip for Windows (never overwritten)")
    parser.add_argument("--target", help="Rust target triple; defaults to the current host")
    parser.add_argument("--rust-docs", type=Path, help="build toolchain's share/doc/rust directory")
    args = parser.parse_args()
    try:
        package(args.binary, args.output, args.target or host_target(), rust_docs=args.rust_docs)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"package failed: {error}\n")
    print(args.output)


if __name__ == "__main__":
    main()
