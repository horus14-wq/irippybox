#!/usr/bin/env python3
"""Verify a release archive for this system: ARCHIVE VERSION (no network)."""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile


# The archive name, the Rust targets, and how the executable starts: the magic
# number of 64-bit little-endian ELF or Mach-O, then the machine at an offset.
# On Windows the offset counts from the PE header, and the DOS header names that.
ELF, MACH, DOS = b"\x7fELF\x02\x01", b"\xcf\xfa\xed\xfe", b"MZ"
HOSTS = {
    ("linux", "x86_64"): ("linux_amd64", ("x86_64-unknown-linux-gnu", "x86_64-unknown-linux-musl"), ELF, 18, b"\x3e\0"),
    ("linux", "aarch64"): ("linux_arm64", ("aarch64-unknown-linux-gnu", "aarch64-unknown-linux-musl"), ELF, 18, b"\xb7\0"),
    ("darwin", "x86_64"): ("darwin_amd64", ("x86_64-apple-darwin",), MACH, 4, b"\x07\0\0\x01"),
    ("darwin", "arm64"): ("darwin_arm64", ("aarch64-apple-darwin",), MACH, 4, b"\x0c\0\0\x01"),
    ("win32", "AMD64"): ("windows_amd64", ("x86_64-pc-windows-msvc",), DOS, 4, b"\x64\x86"),
    ("win32", "ARM64"): ("windows_arm64", ("aarch64-pc-windows-msvc",), DOS, 4, b"\x64\xaa"),
}
WINDOWS = sys.platform == "win32"
PROGRAM = "bin/irippybox.exe" if WINDOWS else "bin/irippybox"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def entries(archive):
    """Yield the name, kind, permissions, size and a reader of each entry."""
    if WINDOWS:
        with zipfile.ZipFile(archive) as contents:
            for member in contents.infolist():
                mode = member.external_attr >> 16
                yield (member.filename, stat.S_ISREG(mode), stat.S_IMODE(mode), member.file_size,
                       lambda member=member: contents.read(member))
        return
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            yield (member.name, member.isfile(), member.mode, member.size,
                   lambda member=member: tar.extractfile(member).read())


def verify(archive, version):
    host = HOSTS.get((sys.platform, platform.machine()))
    require(host, "verification requires Linux, macOS or Windows on x86-64 or ARM64")
    system, triples, magic, offset, machine = host
    expected = f"irippybox_{system}{'.zip' if WINDOWS else '.tar.gz'}"
    require(Path(archive).name == expected, f"archive must be named {expected} for this host")
    required = {
        PROGRAM, "python/irippybox/__init__.py", "python/irippybox/py.typed",
        "skills/irippybox/SKILL.md", "skills/irippybox-mairc/SKILL.md", "skills/irippybox-runtimes/SKILL.md",
        "README.md", "GUIDE.md", "COOLIDEAS.md", "SECURITY.md", "LICENSE", "THIRD_PARTY_NOTICES.md",
        "Cargo.lock", "DEPENDENCIES.json",
    }
    # The names are short because the path of a socket has a limit. On Windows the
    # program in this folder is in use for a moment after its session has stopped.
    with tempfile.TemporaryDirectory(prefix="r-", ignore_cleanup_errors=WINDOWS) as tmp:
        root = Path(tmp).resolve()
        files = {}
        for entry, regular, mode, size, read in entries(archive):
            name = PurePosixPath(entry)
            require(regular, f"unexpected archive entry: {entry}")
            require(len(name.parts) >= 2 and name.parts[0] == "irippybox"
                    and all(p not in (".", "..") for p in entry.split("/"))
                    and not name.is_absolute() and "\\" not in entry and ":" not in entry,
                    f"unsafe archive path: {entry}")
            relative = "/".join(name.parts[1:])
            require(relative not in files, f"duplicate archive entry: {relative}")
            require(size <= 256 * 1024 * 1024, f"oversized entry: {relative}")
            require(mode == (0o755 if relative == PROGRAM else 0o644), f"unexpected permissions: {relative}")
            files[relative] = read()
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
        for key, name in (("binary_sha256", PROGRAM),("lockfile_sha256", "Cargo.lock")):
            require(manifest[key] == hashlib.sha256(files[name]).hexdigest(), f"incorrect {key}")
        for dep in manifest["dependencies"]:
            require(dep["license_files"] and all(p in files for p in dep["license_files"]),
                    "missing dependency license text")
        binary_data = files[PROGRAM]
        if magic == DOS:
            offset += int.from_bytes(binary_data[60:64], "little")
        require(binary_data.startswith(magic) and binary_data.startswith(machine, offset),
                "the executable is for another system")
        for name, data in files.items():
            path = root / "archive" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if name == PROGRAM else 0o644)
        binary = root / "archive" / PROGRAM
        home = root / "h"
        home.mkdir()
        work = root / "work"
        work.mkdir()
        env = {"HOME": str(home), "PATH": os.defpath, "CODEX_HOME": str(home / ".codex"),
               "IRIPPYBOX_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"}
        if WINDOWS:
            env.update(SYSTEMROOT=os.environ["SYSTEMROOT"], USERPROFILE=str(home),
                       APPDATA=str(home / "AppData/Roaming"), LOCALAPPDATA=str(home / "AppData/Local"))

        def run(*args):
            result = subprocess.run(args, cwd=work, env=env, encoding="utf-8", capture_output=True,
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
            require(cli("doctor", "--lang", "python")["languages"]["python"]["available"],
                    "packaged Python diagnostics failed")
            require(not cli("setup", "--lang", "python")["changed"], "setup replaced a working Python")
            cli("exec", "release_value = 42")
            require(cli("exec", "release_value")['text'].strip() == "42", "cell did not persist")
            sdk_check = (
                "import sys; sys.path.insert(0, sys.argv[1]); from irippybox import Session; "
                "s = Session(name='release_check', binary=sys.argv[2]); "
                "assert s.languages('python')['languages']['python']['available']; "
                "assert s.execute('release_value + 1').strip() == '43'"
            )
            run(sys.executable, "-I", "-c", sdk_check, str(root / "archive/python"), str(binary))

            config = home / ".codex/config.toml"
            preview = cli("install", "--client", "codex")
            require(preview["changed"] and not preview["applied"] and not config.exists(), "install preview wrote config")
            require(cli("install", "--client", "codex", "--apply")["applied"], "install failed")
            entry = tomllib.loads(config.read_text("utf-8"))["mcp_servers"]["irippybox"]
            require(entry["command"] == str(binary) and entry["args"] == ["--session", "release_check", "mcp"],
                    "invalid Codex MCP entry")
            require(not cli("install", "--client", "codex", "--apply")["changed"], "install is not idempotent")
            require(not cli("uninstall", "--client", "codex")["applied"] and config.exists(), "uninstall preview changed config")
            require(cli("uninstall", "--client", "codex", "--apply")["applied"], "uninstall failed")
            require("irippybox" not in tomllib.loads(config.read_text("utf-8")).get("mcp_servers", {}), "MCP entry remains")
            require(not cli("uninstall", "--client", "codex", "--apply")["changed"], "uninstall is not idempotent")

            for name, flags in (("irippybox", []), ("irippybox-mairc", ["--collaboration"]),
                                ("irippybox-runtimes", ["--runtimes"])):
                relative = f"skills/{name}/SKILL.md"
                skill = files[relative].decode("utf-8")
                require(run(str(binary), "skill", *flags) == skill, f"embedded {name} differs from archive")
                agent_skill = home / ".agents" / relative
                command = ["skill", *flags, "--client", "codex"]
                preview = cli(*command)
                require(preview["changed"] and not preview["applied"] and not agent_skill.exists(), "skill preview wrote file")
                require(cli(*command, "--apply")["applied"], "skill install failed")
                require(agent_skill.read_text("utf-8").startswith(skill), "installed skill differs")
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
    except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile,
            subprocess.TimeoutExpired) as error:
        raise SystemExit(f"release verification failed: {error}") from error


if __name__ == "__main__":
    main()
