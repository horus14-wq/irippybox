"""Shared by language diagnostics and the Jupyter adapter."""


def rust_library_path(env):
    """Windows must find the same standard library that Evcxr links into each cell."""
    import os
    from pathlib import Path
    import shutil
    import subprocess

    rustc = shutil.which("rustc", path=env.get("PATH"))
    if not rustc:
        raise RuntimeError("Cannot find rustc on PATH")
    result = subprocess.run([rustc, "--print", "target-libdir"], env=env, timeout=10,
                            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8")
    directory = Path(result.stdout.strip())
    if result.returncode or not directory.is_absolute() or not directory.is_dir():
        raise RuntimeError("rustc did not report a usable target library directory")
    return os.pathsep.join((str(directory), env.get("PATH", os.defpath)))


def kernel_environment(home, language):
    import os
    from pathlib import Path

    env = os.environ.copy()
    if home:
        root = Path(home)
        bindir = root / "venv" / ("Scripts" if os.name == "nt" else "bin")
        env["PATH"] = os.pathsep.join((str(bindir), str(root / "bin"), env.get("PATH", os.defpath)))
        env["VIRTUAL_ENV"] = str(root / "venv")
        env["JUPYTER_PATH"] = env["JUPYTER_DATA_DIR"] = str(root / "venv/share/jupyter")
        if language == "julia":
            env["JULIA_DEPOT_PATH"] = str(root / "depot")
            env["JULIA_LOAD_PATH"] = "@:@v#.#:@stdlib".replace(":", os.pathsep)
            env.pop("JULIA_PROJECT", None)
    if language == "mojo":
        # The native server in the 26.1 wheel targets an older Mojo ABI and
        # loses bindings. Managed installations use the tested terminal engine.
        if home:
            env["MOJO_KERNEL_ENGINE"] = "pexpect"
        else:
            env.setdefault("MOJO_KERNEL_ENGINE", "pexpect")
        env.setdefault("MOJO_KERNEL_LSP", "0")
    return env


def kernel_spec(language):
    import os
    import sys
    from string import Template
    try:
        from jupyter_client.kernelspec import KernelSpecManager
    except ImportError as exc:
        raise RuntimeError(f"Missing jupyter-client in {sys.executable}. "
                           f"Run irippybox setup --lang {language} --apply") from exc
    home = os.getenv("IRIPPYBOX_KERNEL_HOME")
    env = kernel_environment(home, language)
    if home:
        directory = os.path.join(env["JUPYTER_DATA_DIR"], "kernels")
        manager = KernelSpecManager(kernel_dirs=[directory], ensure_native_kernel=False)
    else:
        manager = KernelSpecManager()
    key = f"IRIPPYBOX_{language.upper()}_KERNEL"
    requested = os.getenv(key)
    matches = [name for name, spec in manager.get_all_specs().items()
               if spec["spec"].get("language", "").lower() == language]
    if requested:
        matches = [name for name in matches if name == requested]
    elif language in matches:
        matches = [language]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one {language} kernel, found {matches}. "
                           f"Check jupyter kernelspec list and {key}")
    name = matches[0]
    spec = manager.get_kernel_spec(name)
    env.update({key: Template(value).safe_substitute(env) for key, value in spec.env.items()})
    if language == "rust" and os.name == "nt":
        env["PATH"] = rust_library_path(env)
    args = [part.replace("{resource_dir}", spec.resource_dir).replace("{prefix}", sys.prefix)
            for part in spec.argv]
    if not args or not any("{connection_file}" in arg for arg in args):
        raise RuntimeError(f"Invalid launch command for kernel {name}")
    if args[0] in ("python", "python3", f"python3.{sys.version_info.minor}"):
        args[0] = sys.executable
    return name, spec, args, env
