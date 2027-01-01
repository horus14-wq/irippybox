---
name: irippybox-runtimes
description: Diagnose missing or stale irippybox language kernels, set up trusted runtimes, upgrade or roll back managed Mojo, and verify state across cells.
---

# Set up and troubleshoot irippybox runtimes

## Identify what will run

Run these in the client's working directory and environment. Substitute the affected language for Python.

```sh
irippybox doctor --lang python
irippybox setup --lang python
```

- `doctor --lang` shows what a **new** kernel will use. A running kernel can still use an older version. Compare `irippybox --version`, session name and working directory before diagnosing lost state.
- `irippybox --json doctor --languages` reports every language. Inspect the individual entries even when it exits 1. A missing optional runtime does not prevent using the others.
- Setup previews changes. Add `--apply` only for an authorized install or switch. Dependencies and kernels run with user permissions. Optional languages need the developer profile.
- Check explicit interpreter and kernel overrides before installing. If using `IRIPPYBOX_RUNTIME_DIR`, use the same absolute base directory for setup and the host launching MCP. Reconnect a client after changing its environment.

## Pick the smallest change

| Symptom | Check |
|---|---|
| Python works in a shell but fails in MCP | Check the client's `IRIPPYBOX_PYTHON`. A virtual environment can differ from the shell's Python. |
| JavaScript works but TypeScript fails | Check `doctor --lang ts`. Install a missing compiler with `setup --lang ts`. A type error prevents that cell from running. JS and TS share variables and reset together. |
| Go cannot import a package | Check the module directory and Go 1.26+. For Cgo preview `irippybox setup --lang go --package ./native`. Repeat `--package` for every compiled package to keep. A new worker starts on the next Go start or reset. |
| Julia or Rust cannot start | Check `IRIPPYBOX_JULIA_KERNEL` or `IRIPPYBOX_RUST_KERNEL` and the selected Jupyter environment. Rust also needs cargo and rustc on PATH. |
| An interrupted cell lost variables | Check the returned error and test one known value. In Rust use `:vars`. A forced stop discards kernel state. Check for side effects before retrying. |

## Upgrade experimental Mojo

Mojo 0.26.1.0 can silently corrupt strings across cells. On Linux x86-64 or Apple silicon, use `irippybox setup --lang mojo` for a missing runtime. A working install stays selected on ordinary setup.

For an existing managed installation, preview `irippybox setup --lang mojo --upgrade`. Add `--apply` to install Mojo 1.3.0 alongside it and test string persistence before switching. An explicit `IRIPPYBOX_MOJO_KERNEL` selects an external environment. Leave it intact unless the user wants to change it.

Verify in a fresh session. In the same directory, choose an unused session name and run these as **separate** cells. The second should print `irippybox`.

```sh
irippybox --session mojo_check exec --lang mojo 'var prefix = String("irippy")'
irippybox --session mojo_check exec --lang mojo 'print(prefix + "box")'
irippybox --session mojo_check stop
```

Stop only the session you created. Save live data before resetting any kernel. For older code, try `from std.ffi import external_call` in place of `from std.sys.ffi import external_call`. If necessary, preview `irippybox setup --lang mojo --rollback` and review the version and warnings before adding `--apply`. Rolling back to 0.26.1.0 restores its string bug.

See the [language guide](https://github.com/horus14-wq/irippybox/blob/main/GUIDE.md#optional-languages) for manual setup, platform support and cooperative cancellation.
