"""Per-language provisioning, embedded before languages.py."""

import gzip
import hashlib
import http.client
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile


MOJO_VERSION = "1.3.0"
MOJOKERNEL_VERSION = "26.1.0.post4"


def venv_python(home):
    return home / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")


def host():
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(machine, machine)
    return ("windows" if os.name == "nt" else sys.platform) + "-" + arch


def installation_plan(name, active, downloads):
    plan = []
    if name in ("javascript", "typescript"):
        try:
            node_info(active)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            if "IRIPPYBOX_NODE" in os.environ:
                raise RuntimeError("Correct or unset IRIPPYBOX_NODE first") from error
            if host() not in downloads["javascript"]:
                raise RuntimeError(f"Install Node.js 22.13+ manually on {host()}") from error
            plan.append(("javascript", "Install Node.js 26.15.1"))
        if name == "typescript":
            if "IRIPPYBOX_TYPESCRIPT" in os.environ:
                if not plan:
                    raise RuntimeError("Correct or unset IRIPPYBOX_TYPESCRIPT first")
            else:
                plan.append(("typescript", "Install TypeScript 6.0.3 if the compiler is missing"))
        return plan
    key = f"IRIPPYBOX_{name.upper()}_KERNEL"
    if key in os.environ:
        raise RuntimeError(f"Correct or unset {key} to use managed setup")
    adapter = "Create a private Python environment with jupyter-client"
    if name == "julia":
        if shutil.which("julia"):
            runtime = "use Julia on PATH"
        elif host() in downloads[name]:
            runtime = "install Julia 1.13.6"
        else:
            raise RuntimeError(f"Install Julia on PATH first on {host()}")
        step = f"{adapter}, {runtime} and register IJulia"
    elif name == "rust":
        if not shutil.which("rustc") or not shutil.which("cargo"):
            raise RuntimeError("Install a Rust toolchain including cargo and rustc first")
        if shutil.which("evcxr_jupyter"):
            runtime = "use evcxr_jupyter on PATH"
        else:
            runtime = ("install" if host() in downloads[name] else "build with cargo") + " evcxr_jupyter 0.23.0"
        step = f"{adapter}, {runtime} and register the Rust kernel"
    elif name == "mojo":
        if host() not in ("linux-x64", "darwin-arm64"):
            raise RuntimeError(f"No tested Mojo and mojokernel wheel pair for {host()}")
        step = (f"{adapter} and install Mojo {MOJO_VERSION} with mojokernel {MOJOKERNEL_VERSION}. "
                "Check that a string survives across two cells before activation.")
    else:
        raise RuntimeError(f"Unknown language {name}")
    return [(name, step)]


def download(source, home):
    """Stream into a new private directory. Check the whole file before unpacking."""
    algorithm = "sha512" if "sha512" in source else "sha256"
    digest = hashlib.new(algorithm)
    archive = home / "download"
    with urllib.request.urlopen(source["url"], timeout=60) as response, archive.open("xb") as output:
        while block := response.read(1024 * 1024):
            digest.update(block)
            output.write(block)
    if digest.hexdigest() != source[algorithm]:
        raise RuntimeError(f"Checksum mismatch for {source['url']}")
    return archive


def binary(source, home, name):
    archive = download(source, home)
    target = home / (name + (".exe" if os.name == "nt" else ""))
    if source["url"].endswith(".exe"):
        archive.rename(target)
    elif source["url"].endswith(".zip"):
        with zipfile.ZipFile(archive) as package:
            member = next((m for m in package.namelist() if Path(m).name == target.name), None)
            if member is None:
                raise RuntimeError(f"Missing {name} in download")
            with package.open(member) as file, target.open("xb") as output:
                shutil.copyfileobj(file, output)
    else:
        with tarfile.open(archive) as package:
            member = next((m for m in package if m.isfile() and Path(m.name).name == name), None)
            if member is None:
                raise RuntimeError(f"Missing {name} in download")
            with package.extractfile(member) as file, target.open("xb") as output:
                shutil.copyfileobj(file, output)
    archive.unlink(missing_ok=True)
    target.chmod(0o755)
    return target


def unpack(source, home):
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Use a patched Python with tarfile's data filter (3.11.4+)")
    archive = download(source, home)
    with tarfile.open(archive) as package:
        package.extractall(home, filter="data")
    archive.unlink()


def run_install(home, env, *args):
    # Keep package manager logs off stdout, which is a single CLI reply.
    result = subprocess.run(args, cwd=home, env=env, stdin=subprocess.DEVNULL,
                            stdout=sys.stderr, stderr=sys.stderr, timeout=1800)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} exited {result.returncode}. Check installation output")


def install_julia_artifacts(home, env, julia, artifacts):
    """Validate the original Unix file modes before Windows loses them on extraction."""
    # The digests come from the Windows x64 entries in the JLL Artifacts.toml
    # files. Verify both the compressed download and the original Git tree.
    verify = """
using Tar
archive, expected, destination = ARGS
Tar.tree_hash(archive; skip_empty=true) == expected || error("Julia artifact tree mismatch")
Tar.extract(archive, destination)
"""
    folder = home / "depot/artifacts"
    folder.mkdir(parents=True, exist_ok=True)
    for source in artifacts.values():
        tree = source["git-tree-sha1"]
        compressed = download(source, home)
        archive = home / "artifact.tar"
        with gzip.open(compressed, "rb") as contents, archive.open("xb") as output:
            shutil.copyfileobj(contents, output)
        run_install(home, env, julia, "--startup-file=no", "--history-file=no",
                    "-e", verify, archive, tree, folder / tree)
        compressed.unlink()
        archive.unlink()


# Exercise the same terminal engine as the managed kernel. Reading a version
# or evaluating both expressions in one cell misses the RC6 string bug.
MOJO_SMOKE = """
from mojokernel.engines.pexpect_engine import PexpectEngine
engine = PexpectEngine()
try:
    engine.start()
    first = engine.execute('var prefix = String("irippy")')
    second = engine.execute('print(prefix + "box")')
    if not (first.success and second.success and second.stdout.strip() == "irippybox"):
        raise SystemExit("Mojo did not preserve a string across cells. Runtime not activated.")
finally:
    engine.shutdown()
"""


def install_jupyter(name, home, sources, request):
    tools = {}
    exec(request["spec"], tools)
    env = tools["kernel_environment"](home, name)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    bindir = venv_python(home).parent
    interpreter = venv_python(home)
    packages = ["jupyter-client>=8,<9"]
    if name == "mojo":
        packages.extend([f"mojo=={MOJO_VERSION}", f"mojokernel=={MOJOKERNEL_VERSION}"])
    uv = shutil.which("uv")
    if uv:
        base = "3.12" if name == "mojo" else sys.executable
        run_install(home, env, uv, "venv", "--no-config", "--no-project", "--python", base, home / "venv")
        run_install(home, env, uv, "pip", "install", "--no-config", "--python", interpreter, *packages)
    else:
        run_install(home, env, sys.executable, "-I", "-m", "venv", home / "venv")
        run_install(home, env, interpreter, "-I", "-m", "pip", "install", *packages)
    if name == "julia":
        julia = shutil.which("julia")
        if not julia:
            unpack(sources[host()], home)
            # The macOS tarball wraps the runtime in an application bundle.
            filename = "julia.exe" if os.name == "nt" else "julia"
            julia = next(home.glob(f"**/bin/{filename}"), None)
            if not julia:
                raise RuntimeError("Julia executable missing from download")
        env["JUPYTER"] = str(bindir / ("jupyter.exe" if os.name == "nt" else "jupyter"))
        env.setdefault("JULIA_NUM_PRECOMPILE_TASKS", "4")
        packages = '["IJulia"]'
        if host() == "windows-x64":
            install_julia_artifacts(home, env, julia, request["downloads"]["julia_windows_artifacts"])
            packages = ('[Pkg.PackageSpec(name="IJulia"), '
                        'Pkg.PackageSpec(name="ZeroMQ_jll", version=v"4.3.6+0"), '
                        'Pkg.PackageSpec(name="libsodium_jll", version=v"1.0.21+0")]')
        run_install(home, env, julia, "--startup-file=no", "--history-file=no",
                    "-e", f'using Pkg; Pkg.add({packages}); Pkg.build("IJulia"); import IJulia')
    elif name == "rust":
        evcxr = shutil.which("evcxr_jupyter")
        if not evcxr:
            if host() in sources:
                evcxr = binary(sources[host()], home, "evcxr_jupyter")
            else:
                run_install(home, env, "cargo", "install", "--locked", "--root", home,
                            "--version", "=0.23.0", "evcxr_jupyter")
                evcxr = home / "bin" / ("evcxr_jupyter.exe" if os.name == "nt" else "evcxr_jupyter")
            (home / "evcxr-version").write_text("0.23.0", encoding="utf-8")
        run_install(home, env, evcxr, "--install")
    else:
        run_install(home, env, interpreter, "-I", "-m", "mojokernel", "install", "--sys-prefix")
        run_install(home, env, interpreter, "-I", "-c", MOJO_SMOKE)


def select_runtime(root, name, home):
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as selection:
        selection.write(home.name.encode("ascii"))
    try:
        os.replace(selection.name, root / (name + ".current"))
    finally:
        Path(selection.name).unlink(missing_ok=True)


def previous_mojo(home):
    # Store the predecessor inside the new installation. A single atomic
    # .current switch then commits the new runtime and its rollback path.
    marker = home / "previous"
    if not marker.is_file() or marker.is_symlink():
        raise RuntimeError("No previous managed Mojo installation to restore")
    entry = marker.read_text(encoding="ascii")
    if not re.fullmatch(r"mojo-[a-zA-Z0-9_]+", entry) or entry == home.name:
        raise RuntimeError("Invalid previous Mojo selection")
    previous = home.parent / entry
    if previous.is_symlink() or not previous.is_dir():
        raise RuntimeError("Previous Mojo installation is missing or unsafe")
    return previous


def change_mojo(request, active, reply):
    home = active.get("mojo")
    if "IRIPPYBOX_MOJO_KERNEL" in os.environ:
        raise RuntimeError("Unset IRIPPYBOX_MOJO_KERNEL to change the managed Mojo installation")
    if not home or home.is_symlink() or not home.is_dir():
        raise RuntimeError("A managed Mojo installation is required. Use irippybox setup --lang mojo first")
    current = reply["languages"]["mojo"]
    lines = [describe("mojo", current)]
    version = current.get("version")
    if request["change"] == "rollback":
        previous = previous_mojo(home)
        target = check("mojo", {"mojo": previous}, request["spec"])
        if not target["available"] or not target.get("version"):
            raise RuntimeError("Cannot restore previous Mojo installation. " + target.get("reason", "Unknown version"))
        plan = [f"Restore the previous managed Mojo {target['version']} from {previous}"]
        if target.get("hint"):
            plan.append(target["hint"])
    else:
        if not version or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
            raise RuntimeError("Cannot determine the managed Mojo version. Check irippybox doctor --lang mojo")
        if tuple(map(int, version.split("."))) >= tuple(map(int, MOJO_VERSION.split("."))):
            return [*lines, "Managed Mojo is already at or above the bundled version. No changes needed."]
        plan = [f"Upgrade managed Mojo {version} to {MOJO_VERSION} and keep {version} for rollback.",
                *[step for _, step in installation_plan("mojo", active, request["downloads"])]]
    reply["plan"] = plan
    if request["mode"] == "preview":
        return [*lines, *plan, "Preview only. Add --apply to switch runtimes."]
    if request["change"] == "rollback":
        select_runtime(home.parent, "mojo", previous)
        active["mojo"] = previous
    else:
        target = provision("mojo", active, request)
    reply["languages"]["mojo"] = target
    reply["changed"] = True
    return [describe("mojo", target), "New Mojo kernels will use this installation. Running kernels keep their state."]


def provision(name, active, request):
    root = Path(request["root"])
    sources = request["downloads"].get(name, {})
    home = Path(tempfile.mkdtemp(prefix=name + "-", dir=root))
    try:
        if name == "javascript":
            binary(sources[host()], home, "node")
        elif name == "typescript":
            unpack(sources["any"], home)
        else:
            install_jupyter(name, home, sources, request)
        report = check(name, {**active, name: home}, request["spec"])
        if not report["available"]:
            raise RuntimeError(report["reason"])
        if name == "mojo":
            if report.get("version") != MOJO_VERSION or report.get("mojokernel") != MOJOKERNEL_VERSION:
                raise RuntimeError("Mojo installation does not match the requested versions")
            if request.get("change") == "upgrade":
                (home / "previous").write_text(active[name].name, encoding="ascii")
        select_runtime(root, name, home)
    except BaseException:
        shutil.rmtree(home, ignore_errors=True)
        raise
    active[name] = home
    return report
