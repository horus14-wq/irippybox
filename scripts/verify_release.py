#!/usr/bin/env python3
"""Verify a release archive for this system: ARCHIVE VERSION (no network)."""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import subprocess
import sys
import tarfile
import tempfile
import tomllib


# The archive name, the Rust targets, and how the executable starts: the magic
# number of 64-bit little-endian ELF or Mach-O, then the machine at an offset.
ELF, MACH = b"\x7fELF\x02\x01", b"\xcf\xfa\xed\xfe"
HOSTS = {
    ("linux", "x86_64"): ("linux_amd64", ("x86_64-unknown-linux-gnu", "x86_64-unknown-linux-musl"), ELF, 18, b"\x3e\0"),
    ("linux", "aarch64"): ("linux_arm64", ("aarch64-unknown-linux-gnu", "aarch64-unknown-linux-musl"), ELF, 18, b"\xb7\0"),
    ("darwin", "x86_64"): ("darwin_amd64", ("x86_64-apple-darwin",), MACH, 4, b"\x07\0\0\x01"),
    ("darwin", "arm64"): ("darwin_arm64", ("aarch64-apple-darwin",), MACH, 4, b"\x0c\0\0\x01"),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(archive, version):
    host = HOSTS.get((sys.platform, platform.machine()))
    require(host, "verification requires Linux or macOS on x86-64 or ARM64")
    system, triples, magic, offset, machine = host
    require(Path(archive).name == f"irippybox_{system}.tar.gz",
            f"archive must be named irippybox_{system}.tar.gz for this host")
    required = {
        "bin/irippybox", "python/irippybox/__init__.py", "python/irippybox/py.typed",
        "skills/irippybox/SKILL.md", "skills/irippybox-mairc/SKILL.md",
        "README.md", "GUIDE.md", "COOLIDEAS.md", "SECURITY.md", "LICENSE", "THIRD_PARTY_NOTICES.md",
        "Cargo.lock", "DEPENDENCIES.json",
    }
    with tempfile.TemporaryDirectory(prefix="irippybox-release-") as tmp:
        root = Path(tmp).resolve()
        files = {}
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                name = PurePosixPath(member.name)
                require(member.isfile() and not member.issym() and not member.islnk(),
                        f"unexpected archive entry: {member.name}")
                require(len(name.parts) >= 2 and name.parts[0] == "irippybox"
                        and all(p not in (".", "..") for p in member.name.split("/"))
                        and not name.is_absolute(), f"unsafe archive path: {member.name}")
                relative = "/".join(name.parts[1:])
                require(relative not in files, f"duplicate archive entry: {relative}")
                require(member.size <= 256 * 1024 * 1024, f"oversized entry: {relative}")
                require(member.mode == (0o755 if relative == "bin/irippybox" else 0o644),
                        f"unexpected permissions: {relative}")
                files[relative] = tar.extractfile(member).read()
        require(required <= files.keys(), f"missing archive entries: {sorted(required - files.keys())}")
        require(all(name in required or name.startswith("licenses/") for name in files),
                "unexpected archive contents")
        manifest = json.loads(files["DEPENDENCIES.json"])
        require(manifest["format"] == 1 and manifest["target"] in triples,
                "incorrect dependency manifest target")
        runtime = set(manifest["runtime_notices"])
        require(all(path.startswith("licenses/") and files.get(path) for path in runtime),
                "missing runtime license text")
        if not manifest["target"].endswith("-gnu"):
            require({"licenses/rust/COPYRIGHT-library.html", "licenses/rust/licenses/MIT.txt",
                     "licenses/rust/licenses/Apache-2.0.txt"} <= runtime, "missing Rust notices")
        if manifest["target"].endswith("-musl"):
            require({"licenses/musl/COPYRIGHT", "licenses/libunwind/LICENSE.TXT"} <= runtime, "missing musl notices")
        for key, name in (("binary_sha256", "bin/irippybox"), ("lockfile_sha256", "Cargo.lock")):
            require(manifest[key] == hashlib.sha256(files[name]).hexdigest(), f"incorrect {key}")
        for dep in manifest["dependencies"]:
            require(dep["license_files"] and all(p in files for p in dep["license_files"]),
                    "missing dependency license text")
        binary_data = files["bin/irippybox"]
        require(binary_data.startswith(magic) and binary_data.startswith(machine, offset),
                "the executable is for another system")
        for name, data in files.items():
            path = root / "archive" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if name == "bin/irippybox" else 0o644)
        binary = root / "archive/bin/irippybox"
        home = root / "home"
        home.mkdir()
        work = root / "work"
        work.mkdir()
        env = {"HOME": str(home), "PATH": os.defpath, "CODEX_HOME": str(home / ".codex"),
               "IRIPPYBOX_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"}

        def run(*args):
            result = subprocess.run(args, cwd=work, env=env, text=True, capture_output=True,
                                    timeout=30, check=False, stdin=subprocess.DEVNULL)
            require(result.returncode == 0, f"command failed {args[1:]}: {result.stderr} {result.stdout}")
            return result.stdout

        def cli(*args):
            response = json.loads(run(str(binary), "--session", "release_check", "--json", *args))
            require(response.get("ok") is True, f"CLI error: {response}")
            return response

        try:
            build = manifest["binary_sha256"][:8]
            require(run(str(binary), "--version").strip() == f"irippybox {version} (build {build})", "wrong version")
            sdk = cli("sdk")
            require(sdk["version"] == version and sdk["release"].endswith("/v" + version),
                    "wrong SDK release")
            cli("doctor")
            cli("exec", "release_value = 42")
            require(cli("exec", "release_value")['text'].strip() == "42", "cell did not persist")
            sdk_check = (
                "import sys; sys.path.insert(0, sys.argv[1]); from irippybox import Session; "
                "s = Session(name='release_check', binary=sys.argv[2]); "
                "assert s.execute('release_value + 1').strip() == '43'"
            )
            run(sys.executable, "-I", "-c", sdk_check, str(root / "archive/python"), str(binary))

            config = home / ".codex/config.toml"
            preview = cli("install", "--client", "codex")
            require(preview["changed"] and not preview["applied"] and not config.exists(), "install preview wrote config")
            require(cli("install", "--client", "codex", "--apply")["applied"], "install failed")
            entry = tomllib.loads(config.read_text())["mcp_servers"]["irippybox"]
            require(entry["command"] == str(binary) and entry["args"] == ["--session", "release_check", "mcp"],
                    "invalid Codex MCP entry")
            require(not cli("install", "--client", "codex", "--apply")["changed"], "install is not idempotent")
            require(not cli("uninstall", "--client", "codex")["applied"] and config.exists(), "uninstall preview changed config")
            require(cli("uninstall", "--client", "codex", "--apply")["applied"], "uninstall failed")
            require("irippybox" not in tomllib.loads(config.read_text()).get("mcp_servers", {}), "MCP entry remains")
            require(not cli("uninstall", "--client", "codex", "--apply")["changed"], "uninstall is not idempotent")

            for name, flags in (("irippybox", []), ("irippybox-mairc", ["--collaboration"])):
                relative = f"skills/{name}/SKILL.md"
                skill = files[relative].decode("utf-8")
                require(run(str(binary), "skill", *flags) == skill, f"embedded {name} differs from archive")
                agent_skill = home / ".agents" / relative
                command = ["skill", *flags, "--client", "codex"]
                preview = cli(*command)
                require(preview["changed"] and not preview["applied"] and not agent_skill.exists(), "skill preview wrote file")
                require(cli(*command, "--apply")["applied"], "skill install failed")
                require(agent_skill.read_text().startswith(skill), "installed skill differs")
                require(not cli(*command, "--apply")["changed"], "skill install is not idempotent")
                require(not cli(*command, "--remove")["applied"] and agent_skill.exists(), "skill removal preview changed file")
                require(cli(*command, "--remove", "--apply")["applied"] and not agent_skill.exists(), "skill removal failed")
                require(not cli(*command, "--remove", "--apply")["changed"], "skill removal is not idempotent")
        finally:
            subprocess.run([str(binary), "--session", "release_check", "stop"], cwd=work, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
    print(f"Verified {Path(archive).name} ({version}, {system})")


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: verify_release.py ARCHIVE VERSION")
    try:
        verify(sys.argv[1], sys.argv[2])
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"release verification failed: {error}") from error


if __name__ == "__main__":
    main()
