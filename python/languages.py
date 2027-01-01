"""Read-only probes and setup entry point, embedded in the Rust CLI."""

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys


def executable(command, path=None):
    result = shutil.which(command, path=path)
    if not result:
        raise RuntimeError(f"Cannot find executable {command}")
    return str(Path(result).absolute())


def probe(args, *, env=None):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", errors="replace", env=env, timeout=12)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        reason = detail[-1][:600].removeprefix("RuntimeError: ") if detail else f"{args[0]} exited {result.returncode}"
        raise RuntimeError(reason)
    return result.stdout.strip()


def node_info(active):
    configured = os.environ.get("IRIPPYBOX_NODE")
    if configured is not None and not Path(configured).is_absolute():
        raise RuntimeError("IRIPPYBOX_NODE must be an absolute path")
    home = active.get("javascript") if configured is None else None
    node = executable(str(home / ("node.exe" if os.name == "nt" else "node")) if home else configured or "node")
    env = os.environ.copy()
    env.pop("NODE_OPTIONS", None)
    version = probe([node, "--version"], env=env).removeprefix("v")
    if tuple(map(int, version.split(".")[:2])) < (22, 13):
        raise RuntimeError(f"Node.js {version} at {node} is too old. Need 22.13+")
    return {"path": node, "version": version, "managed": bool(home)}


def compiler_info(active, node):
    configured = os.environ.get("IRIPPYBOX_TYPESCRIPT")
    if configured is not None and not Path(configured).is_absolute():
        raise RuntimeError("IRIPPYBOX_TYPESCRIPT must name an absolute compiler package path")
    home = active.get("typescript") if configured is None else None
    target = str(home / "package") if home else configured or "typescript"
    # Resolve package metadata without executing a project's JavaScript.
    env = os.environ.copy()
    env.pop("NODE_OPTIONS", None)
    try:
        entry = probe([node["path"], "--input-type=commonjs", "-p",
                       "require.resolve(process.argv[1])", "--", target], env=env)
        package = Path(entry).parent.parent
        meta = json.loads((package / "package.json").read_text(encoding="utf-8"))
        version = meta["version"]
        if meta["name"] != "typescript" or int(version.split(".")[0]) not in (5, 6):
            raise RuntimeError(f"Unsupported compiler package at {package}. Install typescript@6")
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        raise RuntimeError(f"Cannot resolve the TypeScript compiler API ({target}). "
                           "Install typescript@6 or check IRIPPYBOX_TYPESCRIPT") from error
    return {"path": str(package), "version": version, "managed": bool(home),
            "node": node["path"], "node_version": node["version"]}


# Run inside the selected Jupyter environment. This shares the adapter's
# kernelspec selection and substitutions but never starts a kernel.
SPEC_PROBE = """
import json, os, sys, shutil
from importlib.metadata import version
language = sys.argv[1]
name, spec, args, env = kernel_spec(language)
exe = shutil.which(args[0], path=env.get('PATH'))
if not exe:
    sys.exit(f'Kernel {name} points at a missing executable: {args[0]}')
info = dict(kernel=name, path=exe, adapter=sys.executable, jupyter_client=version('jupyter-client'))
if language == 'mojo' and 'mojokernel' in args:
    if args[0] == sys.executable:
        info['mojokernel'] = version('mojokernel')
        info['version'] = version('mojo')
    if not shutil.which('mojo', path=env.get('PATH')):
        sys.exit('mojokernel needs mojo on PATH')
if language == 'julia':
    info['version'] = spec.display_name.removeprefix('Julia ')
print(json.dumps(info))
"""


def jupyter_info(language, active, spec_source):
    key = f"IRIPPYBOX_{language.upper()}_KERNEL"
    home = active.get(language) if key not in os.environ else None
    env = os.environ.copy()
    env.pop("IRIPPYBOX_KERNEL_HOME", None)
    interpreter = sys.executable
    if home:
        env["IRIPPYBOX_KERNEL_HOME"] = str(home)
        interpreter = venv_python(home)
    result = probe([interpreter, "-B", "-P", "-c", spec_source + SPEC_PROBE, language], env=env)
    info = json.loads(result)
    info["managed"] = bool(home)
    if language == "mojo" and info.get("version") == "0.26.1.0":
        info["hint"] = "Mojo 0.26.1.0 can corrupt strings between cells. " + (
            "Preview irippybox setup --lang mojo --upgrade" if home else "Check your external Mojo kernel")
    if language == "julia" and home:
        info["version"] = probe([info["path"], "--version"], env=env).removeprefix("julia version ")
    if language == "rust":
        executable("cargo")
        info["version"] = probe([executable("rustc"), "--version"]).split()[1]
        if home and (home / "evcxr-version").exists():
            info["evcxr"] = (home / "evcxr-version").read_text(encoding="utf-8")
    return info


def check(language, active, spec_source):
    try:
        if language == "python":
            info = {"version": platform.python_version(), "path": sys.executable,
                    "managed": "python" in active and "IRIPPYBOX_PYTHON" not in os.environ}
        elif language == "javascript":
            info = node_info(active)
        elif language == "typescript":
            info = compiler_info(active, node_info(active))
        elif language == "go":
            info = go_info(active)
        else:
            info = jupyter_info(language, active, spec_source)
        return {"available": True, **info}
    except (OSError, RuntimeError, ValueError, IndexError, subprocess.TimeoutExpired) as error:
        hint = f"irippybox setup --lang {language} --apply"
        reason = str(error).removesuffix(f". Run {hint}")
        if language in ("javascript", "typescript"):
            if "IRIPPYBOX_NODE" in os.environ and "compiler" not in reason:
                hint = "Correct or unset IRIPPYBOX_NODE"
            elif language == "typescript" and "IRIPPYBOX_TYPESCRIPT" in os.environ and "compiler" in reason:
                hint = "Correct or unset IRIPPYBOX_TYPESCRIPT"
        elif language == "go":
            if not shutil.which("go"):
                hint = f"Install Go 1.26+ on PATH, then run {hint}"
        else:
            key = f"IRIPPYBOX_{language.upper()}_KERNEL"
            if key in os.environ:
                hint = f"Correct or unset {key}"
            elif language == "rust" and (not shutil.which("rustc") or not shutil.which("cargo")):
                hint = f"Install rustc and cargo, then run {hint}"
        return {"available": False, "reason": reason, "hint": hint}


def describe(name, info):
    if not info["available"]:
        return f"{name:<12} missing  {info['reason']}\n             {info['hint']}"
    source = "managed" if info["managed"] else "ready"
    details = [info.get("version", ""), info["path"]]
    if "kernel" in info:
        details.append(f"kernel {info['kernel']}")
    if "node_version" in info:
        details.append(f"Node.js {info['node_version']}")
    if "evcxr" in info:
        details.append(f"Evcxr {info['evcxr']}")
    if "ixgo" in info:
        details.append(f"iXGo {info['ixgo']}")
        if info["packages"]:
            details.append("compiled packages " + ", ".join(info["packages"]))
    if "mojokernel" in info:
        details.append(f"mojokernel {info['mojokernel']}")
    if info.get("hint"):
        details.append("\n             " + info["hint"])
    return f"{name:<12} {source:<8} " + "  ".join(filter(None, details))


def main(request):
    mode, selected = request["mode"], request["language"]
    active = {name: Path(value) for name, value in request["active"].items()}
    names = [selected] if selected else request["names"]
    reports = {name: check(name, active, request["spec"]) for name in names}
    ready = all(info["available"] for info in reports.values())
    lines = [describe(name, info) for name, info in reports.items()]
    reply = {"ok": ready, "languages": reports, "directory": request["root"]}
    if mode != "check":
        reply.update(changed=request["installed_python"], applied=False, plan=[])
        if selected == "go" or request.get("change"):
            try:
                lines = (go_setup if selected == "go" else change_mojo)(request, active, reply)
                reply["ok"] = True
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException,
                    EOFError) as error:
                reply["ok"] = False
                lines.append(f"Setup failed. {error}")
        elif ready:
            lines.append("Python installed." if request["installed_python"] else "Already available. No changes needed.")
        else:
            try:
                plan = installation_plan(selected, active, request["downloads"])
                reply["plan"] = [step for _, step in plan]
                if mode == "preview":
                    lines.extend([f"Would install in {request['root']}", *reply["plan"]])
                else:
                    for name, _ in plan:
                        # Installing Node can make an existing compiler usable.
                        if name == "typescript" and check(name, active, request["spec"])["available"]:
                            continue
                        reports[name] = provision(name, active, request)
                        reply["changed"] = True
                    reports[selected] = check(selected, active, request["spec"])
                    if not reports[selected]["available"]:
                        raise RuntimeError(reports[selected]["reason"])
                    lines = [describe(name, info) for name, info in reports.items()]
                    lines.append("Setup complete. Restart existing sessions to use the new runtime.")
                reply["ok"] = True
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError,
                    zipfile.BadZipFile, http.client.HTTPException, EOFError) as error:
                lines.append(f"Setup failed. {error}")
        reply["applied"] = mode == "apply" and reply["ok"]
    reply["text"] = "\n".join(lines)
    return reply


if __name__ == "__main__":
    print(json.dumps(main(request)))
