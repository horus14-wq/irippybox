"""Build the optional Go kernel and project-specific native bindings."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


GO_WORKER = "irippybox-go.exe" if os.name == "nt" else "irippybox-go"


def go_info(active):
    # Starting a compiled worker here would run every linked package's init.
    home = active.get("go")
    if not home:
        raise RuntimeError("Go worker has not been built")
    path = executable(str(home / GO_WORKER))
    info = json.loads((home / "go.json").read_text(encoding="utf-8"))
    if (not isinstance(info, dict) or
            not all(isinstance(info.get(k), str) for k in ("version", "ixgo")) or
            not isinstance(info.get("packages"), list) or
            not all(isinstance(path, str) for path in info["packages"])):
        raise RuntimeError("Invalid Go worker metadata")
    return {**info, "path": path, "managed": True}


def go_command(cwd, env, *args):
    proc = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=1200)
    if proc.returncode:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(detail[-4000:] or f"{args[0]} exited {proc.returncode}")
    return proc.stdout


def go_workspace(go, build, env):
    """Create a private workspace so Go only updates module sums in the build directory."""
    project = json.loads(go_command(Path.cwd(), {**os.environ, "GOTOOLCHAIN": "local"},
                                    go, "env", "-json", "GOMOD", "GOWORK"))
    work = project["GOWORK"]
    replacements = []
    if work and work != "off":
        spec = json.loads(go_command(build, env, go, "work", "edit", "-json", work))
        base = Path(work).parent
        modules = [base / use["DiskPath"] for use in spec["Use"] or []]
        for rule in spec["Replace"] or []:
            old, new = rule["Old"], rule["New"]
            source = old["Path"] + ("@" + old["Version"] if old.get("Version") else "")
            target = (new["Path"] + "@" + new["Version"] if new.get("Version")
                      else str(base / new["Path"]))
            replacements.append(f"-replace={source}={target}")
    elif project["GOMOD"] and Path(project["GOMOD"]).is_file():
        modules = [Path(project["GOMOD"]).parent]
    else:
        raise RuntimeError("Run setup --package from a Go module or workspace")
    go_command(build, env, go, "work", "init", ".", *modules)
    env["GOWORK"] = str(build / "go.work")
    if replacements:
        go_command(build, env, go, "work", "edit", *replacements)


def go_packages(go, env, selectors):
    # Go emits one JSON object per package. Include transitive BuildIDs so a
    # local implementation change invalidates the cache even if its API is stable.
    raw = go_command(Path.cwd(), env, go, "list", "-deps", "-export",
                     "-json=ImportPath,BuildID,DepOnly,Name,Standard", *selectors)
    decoder = json.JSONDecoder()
    pos, paths, deps = 0, set(), {}
    while pos < len(raw):
        if raw[pos].isspace():
            pos += 1
            continue
        pkg, pos = decoder.raw_decode(raw, pos)
        path = pkg["ImportPath"]
        deps[path] = pkg.get("BuildID", "")
        if not pkg.get("DepOnly"):
            if pkg.get("Standard") or pkg.get("Name") == "main":
                raise RuntimeError(f"Choose an importable non-standard Go package, got {path}")
            paths.add(path)
    if not paths:
        raise RuntimeError("No packages found")
    return sorted(paths), deps


def build_go(request, root, build, go, key):
    env = {**os.environ, "GOWORK": "off", "GOTOOLCHAIN": "local"}
    config = json.loads(go_command(build, env, go, "env", "-json", "GOVERSION", "GOOS", "GOARCH",
                                   "GOHOSTOS", "GOHOSTARCH", "CGO_ENABLED", "GOFLAGS"))
    version = config["GOVERSION"].removeprefix("go")
    release = re.match(r"^(\d+)\.(\d+)", version)
    if not release or tuple(map(int, release.groups())) < (1, 26):
        raise RuntimeError(f"Need Go 1.26+ on PATH, found {version}")
    if config["GOOS"] != config["GOHOSTOS"] or config["GOARCH"] != config["GOHOSTARCH"]:
        raise RuntimeError("Unset cross-compilation GOOS and GOARCH to build a local Go worker")
    sources = request["go_sources"]
    for name, src in sources.items():
        (build / name).write_text(src, encoding="utf-8")
    ixgo = re.search(r"github.com/goplus/ixgo v(\S+)", sources["go.mod"])[1]
    packages, deps = [], {}
    if request["packages"]:
        go_workspace(go, build, env)
        packages, deps = go_packages(go, env, request["packages"])
    identity = json.dumps([sources, config, packages, deps], sort_keys=True)
    digest = hashlib.sha256(identity.encode()).hexdigest()[:24]
    prefix = f"{key}-{digest}_"
    for cached in root.glob(prefix + "*"):
        try:
            go_info({"go": cached})
            return cached
        except (OSError, ValueError, RuntimeError):
            pass

    if packages:
        exporter = build / ("ixgo.exe" if os.name == "nt" else "ixgo")
        go_command(build, {**env, "GOWORK": "off"}, go, "build", "-mod=readonly",
                   "-o", exporter, "github.com/goplus/ixgo/cmd/ixgo")
        go_command(build, env, exporter, "export", "-outdir", "bindings", *packages)
        imports = ["package main"]
        for path in packages:
            if not (build / "bindings" / path / "export.go").is_file():
                raise RuntimeError(f"iXGo could not export {path}")
            imports.append('import _ ' + json.dumps("irippybox.local/worker/bindings/" + path))
        (build / "bindings.go").write_text("\n".join(imports) + "\n", encoding="utf-8")
    binary = build / GO_WORKER
    go_command(build, env, go, "build", "-mod=readonly", "-buildvcs=false", "-ldflags=-s -w",
               "-o", binary, ".")
    metadata = go_command(build, env, go, "version", "-m", binary)
    checksum = re.search(r"github.com/goplus/ixgo v\S+ (h1:\S+)", sources["go.sum"])[1]
    if f"\tdep\tgithub.com/goplus/ixgo\tv{ixgo}\t{checksum}" not in metadata:
        raise RuntimeError(f"Workspace dependencies conflict with iXGo {ixgo}")
    info = {"version": version, "ixgo": ixgo, "packages": packages}
    home = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    try:
        binary.rename(home / GO_WORKER)
        (home / "go.json").write_text(json.dumps(info), encoding="utf-8")
    except BaseException:
        shutil.rmtree(home, ignore_errors=True)
        raise
    return home


def go_setup(request, active, reply):
    root = Path(request["root"])
    packages = request["packages"]
    key = request["go_key"] if packages else "go"
    for path in packages:
        if (not path or path.startswith("-") or "..." in path or "@" in path or
                path in ("all", "std", "cmd") or any(c.isspace() for c in path)):
            raise RuntimeError(f"Use one concrete Go package per --package, got {path!r}")
    if not shutil.which("go"):
        raise RuntimeError("Install Go 1.26+ on PATH first")
    plan = ["Build or reuse a private iXGo worker with Go 1.26+"]
    if packages:
        plan.append("Compile this folder's complete package list: " + ", ".join(packages))
    elif active.get("go") and active["go"].name.startswith(request["go_key"] + "-"):
        plan.append("Switch this folder back to the default Go worker without compiled packages")
    reply["plan"] = plan
    if request["mode"] == "preview":
        return [f"Would set up Go in {root}", *plan]
    with tempfile.TemporaryDirectory(dir=root) as temp:
        home = build_go(request, root, Path(temp), executable("go"), key)
    info = go_info({"go": home})
    if home != active.get("go"):
        select_runtime(root, key, home)
        if not packages:
            (root / (request["go_key"] + ".current")).unlink(missing_ok=True)
        reply["changed"] = True
    reply["languages"]["go"] = {"available": True, **info}
    detail = ("Setup complete. Run irippybox reset --lang go to switch a live Go session."
              if reply["changed"] else "Already available. No changes needed.")
    return [describe("go", reply["languages"]["go"]), detail]
