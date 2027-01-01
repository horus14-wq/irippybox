# irippybox user guide

[Quickstart](#quickstart) · [Languages](#optional-languages) · [Coding agents](#connect-a-coding-agent) · [Commands](#commands-at-a-glance) ·
[Logs](#shell-jobs) · [MCP](#mcp-server) · [Client SDKs](#client-sdks) · [Recipes](#recipes) ·
[MAIRC](#optional-microagentirc-support) · [Sharing](#individual-and-shared-sessions) ·
[Profiles](#execution-profiles) · [Tests](#limits-and-tests) · [License](#license-and-packaging)

## Quickstart

**Run only trusted code and connect only trusted clients.** Developer mode runs cells, shell commands, recipes and configured MCP servers with your user permissions. The optional [restricted profile](#execution-profiles) limits file, network and environment access on supported Linux hosts.

**[Download RC7](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7)** for your machine.
Python is the default. You can [set up additional languages](#optional-languages) from the same executable.
The commands below download and verify the x86-64 Linux archive in a fresh directory.
For another Linux computer or a Mac, change the second line. The exports affect only this shell.
Windows has [its own commands](#on-windows).

| Computer | Archive |
|---|---|
| Linux, x86-64 | `irippybox_linux_amd64.tar.gz` |
| Linux, ARM64 | `irippybox_linux_arm64.tar.gz` |
| Mac with Apple silicon | `irippybox_darwin_arm64.tar.gz` |
| Mac with an Intel processor | `irippybox_darwin_amd64.tar.gz` |
| Windows, x86-64 | `irippybox_windows_amd64.zip` |
| Windows, ARM64 | `irippybox_windows_arm64.zip` |

On a Mac, also replace `sha256sum` with `shasum -a 256`. Each archive is added to a release once its tests
have passed on that system, so one can appear later than the others.

```sh
release=https://github.com/horus14-wq/irippybox/releases/download/v0.9.0-rc7
archive=irippybox_linux_amd64.tar.gz
curl -fLO "$release/$archive" &&
curl -fLO "$release/$archive.sha256" &&
sha256sum --check "$archive.sha256" &&
tar -xzf "$archive" --keep-old-files &&
cd irippybox &&
export PATH="$PWD/bin:$PATH" &&
export PYTHONPATH="$PWD/python${PYTHONPATH:+:$PYTHONPATH}"
```

The executable needs no other libraries. You still need Python 3.11
or newer on the host. The worker starts `python3` by default. To use a virtual environment, set `IRIPPYBOX_PYTHON`
to its absolute interpreter path before starting the session. Use a permanent location for
the binary before registering an agent.

**On a Mac**, the `python3` that comes with Apple's developer tools is too old. Install a newer one, for
example with `brew install python` or from [python.org](https://www.python.org/downloads/). The executable
is not signed by Apple. If you download the archive with a browser instead of `curl`, macOS may refuse to
run it until you enter `xattr -d com.apple.quarantine bin/irippybox` in the extracted folder. See also
[what differs on a Mac](#differences-on-macos).

### On Windows

Use Windows 10 or newer, and Python 3.11 or newer from [python.org](https://www.python.org/downloads/).
Install [Git for Windows](https://gitforwindows.org) too if your agents should run shell commands in Bash.
Without it they use PowerShell. Then enter this in PowerShell, in the folder where irippybox should stay:

```powershell
$release = "https://github.com/horus14-wq/irippybox/releases/download/v0.9.0-rc7"
$archive = "irippybox_windows_amd64.zip"
curl.exe -fLO "$release/$archive"
curl.exe -fLO "$release/$archive.sha256"
(Get-FileHash $archive).Hash -eq (Get-Content "$archive.sha256").Split()[0]
```

If the last line says `True`, go on:

```powershell
Expand-Archive $archive .
cd irippybox
$env:PATH = "$PWD\bin;$env:PATH"
irippybox doctor
```

The worker starts `python` by default, or else `py -3`. The program is not signed. If you download the
archive with a browser, Windows may warn you when you start it. `Unblock-File bin\irippybox.exe` in the
extracted folder prevents that. The change to `PATH` affects only this window. See also
[what differs on Windows](#differences-on-windows).

### From source

Use Rust 1.89 or newer in a source checkout.

```sh
cargo build --locked
export PATH="$PWD/target/debug:$PATH"
```

For a persistent installation from source, use `cargo install --locked --path .`.

### First session

Once the executable is on your path, try a session in your working directory.

```sh
irippybox doctor
irippybox exec 'numbers = [1, 2, 3]'
irippybox exec 'sum(numbers)'
irippybox inspect numbers
irippybox stop
```

Commands in the same working directory and named session share state. In a plain terminal the session is `default`. An agent connected over MCP gets [its own session](#individual-and-shared-sessions). Use `--session NAME` or `IRIPPYBOX_SESSION` to choose another. The first `exec`, `run` or `bg` starts a local session. `irippybox sessions` lists the sessions in this directory for the current storage setting, who uses each and what runs there. `reset` clears Python state while retaining jobs. `stop` ends the session. Idle sessions expire after one hour when no work is active.

Python cells support top-level `await`, and their final expression is displayed. For multiline input, pipe it to `irippybox exec -`. Add `--json` for machine-readable replies. Run `irippybox --help` for all commands.

The final expression remains available as `_` even when its display is clipped. Built-in containers are formatted incrementally. Custom `__repr__` methods can still be expensive. For a compact view without calling those methods, use `preview(value)`. Inside a cell, `inspect` starts as a workspace helper. Use `import inspect as pyinspect` to use Python's standard module alongside it.

## Optional languages

Select a language on each call. Python is the default.
Each session starts kernels on first use. They share a working directory and session jobs.
Use files to exchange data between kernels. Python helpers such as `bg` stay in Python.

### Check and install runtimes

```sh
irippybox doctor --languages
irippybox --json doctor --lang julia
irippybox setup --lang julia
irippybox setup --lang julia --apply
```

`doctor` alone checks the normal Python session. With `--languages`, it reports paths,
versions, kernels and repair hints for all seven languages. The command exits with status 1
if any selected runtime is missing. Use `--lang NAME` to check just one. Diagnostics check
dependencies without starting a REPL. Run a real cell to verify the kernel can start.

`setup` previews the changes. Add `--apply` to install missing dependencies. A working
runtime is kept. Setup uses a private directory per installation, checks downloaded
archives against embedded digests and selects each new runtime only after its checks pass.
Language package managers resolve their own dependencies. Only install from sources
you trust. Downloads and first-time compilation can take several minutes. No notebook
server, global npm installation or edits to your project's dependencies are required.

| Selector | What setup does |
|---|---|
| `python` | If Python 3.11+ is missing, use [uv](https://docs.astral.sh/uv/) to install a private Python 3.13 environment. Do this first if the other diagnostics cannot run. |
| `js` or `javascript` | Use Node.js 22.13+ or download Node.js 26.15.1. |
| `ts` or `typescript` | Check Node.js and the compiler API. Set up Node if needed, then install TypeScript 6.0.3 if missing. |
| `julia` | Use Julia on PATH or download 1.13.6 on supported platforms. Install IJulia in a separate depot. |
| `rust` | Requires cargo and rustc. Use an existing evcxr_jupyter, download Evcxr 0.23.0 or build it with Cargo. |
| `go` | Requires Go 1.26+ on PATH. Build a private [iXGo](https://github.com/goplus/ixgo) 1.3.1 worker. Add `--package PATH` for a compiled package. |
| `mojo` | Experimental. Install Mojo 1.3.0 with mojokernel 26.1.0.post4 on Linux x86-64 or macOS ARM64. Use uv for a Python 3.12 environment. |

For Julia, Rust and Mojo, setup also creates a virtual environment for the Jupyter client.
It prefers uv and falls back to Python's `venv` and pip. See [manual setup](#manual-setup)
if your platform has no compatible download. The optional kernels and their setup
commands require the developer profile.

Managed runtimes live under `irippybox/runtimes/v1` in the user's data directory
(`XDG_DATA_HOME` or `~/.local/share` on Linux, `~/Library/Application Support` on macOS,
Local AppData on Windows). To change the base, set `IRIPPYBOX_RUNTIME_DIR` to an
absolute directory before setup and keep the same setting when starting the CLI or MCP.
The CLI appends `v1`. Explicit runtime paths and kernelspec names take priority over
managed installs. Otherwise a managed install takes priority over PATH and local packages.
Running kernels keep their current version. Reconnect MCP clients after changing their environment.

### Upgrade or restore Mojo

Mojo 0.26.1.0 can silently corrupt strings between cells. Check the runtime for new kernels
with `irippybox doctor --lang mojo`. If Mojo is missing, run `irippybox setup --lang mojo --apply`.
Installing a new CLI or repeating ordinary setup leaves a working runtime in place.

To upgrade a managed installation, preview the change and apply it when ready.

```sh
irippybox setup --lang mojo --upgrade
irippybox setup --lang mojo --upgrade --apply
```

Setup installs Mojo 1.3.0 in a separate directory. It creates a string in one cell and
reads it in another before selecting the new runtime. A failed check leaves the old selection
in place. Repeating the upgrade skips an equal or newer version. These options apply only
to managed Mojo. If you set `IRIPPYBOX_MOJO_KERNEL`, manage that kernel separately.

Test in a fresh session with an unused name. The second call should print `irippybox`.

```sh
irippybox --session mojo_check exec --lang mojo 'var prefix = String("irippy")'
irippybox --session mojo_check exec --lang mojo 'print(prefix + "box")'
irippybox --session mojo_check stop
```

An existing Mojo kernel keeps its variables and version. Save its data before using
`irippybox reset --lang mojo` in that session. The next Mojo cell starts the selected runtime.
Other kernels and shell jobs stay active.

Older programs may need [updated imports](https://mojolang.org/releases/v0.26.2/), including
`from std.ffi import external_call` in place of `from std.sys.ffi import external_call`.
To restore the previous managed installation, run `irippybox setup --lang mojo --rollback`
and review the version. Repeat with `--apply` to switch without downloading packages.
Restoring 0.26.1.0 brings back the string bug. Rollback changes the runtime selection only.
It cannot recover lost values.

### Run cells

```sh
irippybox exec --lang ts 'const n: number = await Promise.resolve(40)'
irippybox exec --lang js 'n + 2'
irippybox exec --lang julia 'a = [10, 32]'
irippybox exec --lang julia 'sum(a)'
irippybox exec --lang rust 'let x = 40;'
irippybox exec --lang rust 'x + 2'
irippybox exec --lang go 'n := 40'
irippybox exec --lang go 'n + 2'
irippybox exec --lang mojo 'var x = 40'
irippybox exec --lang mojo 'print(x + 2)'
irippybox inspect --lang rust
irippybox reset --lang julia
```

MCP `execute`, `inspect`, `interrupt` and `reset` take an optional `language` string.
All four [client SDKs](#client-sdks) can select a language and check its availability.
Allow extra time for cold starts, package compilation and Rust dependencies.
An SDK deadline can interrupt the kernel.

### Go cells and compiled packages

Set up the default worker once. A Go cell accepts declarations, statements and
expressions. It shows printed output followed by the last expression's value.

```sh
irippybox setup --lang go --apply
irippybox exec --lang go 'import "strings"; words := []string{"hello", "Go"}'
irippybox exec --lang go 'strings.Join(words, ", ")'
irippybox inspect --lang go words
```

Run from your Go module to import its pure Go packages by their usual import paths.
iXGo interprets cells in order. If a statement fails, earlier successful statements
and their side effects remain. A short declaration such as `n := 40` is local to
the REPL's main function. Use `var n = 40` if a named function needs to refer to it.
Define a type's methods before creating values of that type. Adding a method can
change iXGo's runtime representation and require you to recreate older values.

For Cgo or a package that's slow to interpret, compile the package into the worker.
Use a local package such as `--package ./native` or a dependency already in your
module. For example, in a fresh directory with Go and a C compiler installed,
these commands create a disposable module and use an in-memory SQLite database.

```sh
go mod init example.org/demo
go get github.com/mattn/go-sqlite3@v1.14.32
irippybox setup --lang go --package github.com/mattn/go-sqlite3
irippybox setup --lang go --package github.com/mattn/go-sqlite3 --apply
irippybox doctor --lang go
irippybox exec --lang go 'import "database/sql"; import _ "github.com/mattn/go-sqlite3"; db, err := sql.Open("sqlite3", ":memory:"); err'
irippybox exec --lang go '_, err = db.Exec("CREATE TABLE t(n); INSERT INTO t VALUES(40),(2)"); err'
irippybox exec --lang go 'var answer int; err = db.QueryRow("SELECT SUM(n) FROM t").Scan(&answer); answer'
irippybox exec --lang go 'db.Close()'
```

The query returns `42` because the connection stays open across cells.
For your own Cgo code, put `import "C"` in the package. The build needs a working C toolchain and any
headers and libraries the package uses. Setup generates iXGo bindings and links
the package into a single worker. Its `init` functions run when the worker starts.
A native object stays in that process across cells. You can mix it with ordinary
Go values without serializing it or rerunning prior cells.

Repeat `--package` for the full set of packages in this working directory. Use
concrete package paths from a trusted module or workspace. Setup builds in a
private directory and uses Go's module and build caches. Rerun the same setup
command after editing a compiled package. Unchanged builds are reused. A failed
build leaves the previous selection in place. To return to the default worker,
run `irippybox setup --lang go --apply` without packages in that directory.

Changing the selection affects new workers. A live session keeps the old worker
until `reset --lang go` or `stop`. Reset clears Go variables. Other languages
and jobs keep running. Some packages use features that iXGo cannot interpret or
export. A long session with many interpreted methods can also reach iXGo's
method limit. Compiling those packages up front reduces that cost.

### Manual setup

**JavaScript and TypeScript** share one Node.js process on Linux, macOS and Windows.
Install Node.js 22.13+ on PATH or set `IRIPPYBOX_NODE` to an absolute executable path.
Use `javascript` or `js`, and `typescript` or `ts`. JavaScript needs only Node.
For TypeScript, install the compiler in your trusted working directory with
`npm install --save-dev typescript@6`. Alternatively, set `IRIPPYBOX_TYPESCRIPT` to the
absolute path of an installed `node_modules/typescript` directory before starting the session.
Install `@types/node` in the workspace for Node API types.

Each TS cell gets a strict type check before any code runs. A missing compiler or
type error stops the cell. The checker remembers declarations and assignments from
successful TS cells. A name introduced by JS is available as `any`. The checker uses its own
in-memory module with an ES2022 target and ignores project `tsconfig.json` settings.
Only the new cell executes. Use `require("node:fs")` or `await importModule("node:path")`
for modules. TS also accepts typed dynamic imports such as `await import("node:path")`
with `@types/node` installed. Static imports, exports and JSX are unsupported. `inspect` shows lexical
bindings such as `let` and `const`.

**Julia, Rust and experimental Mojo** use local Jupyter kernels. Install only the ones
you need. No notebook server is required. For example, in an activated Python 3.11+
environment on Linux with Julia, Cargo and rust-src available, run the relevant commands below.

```sh
export IRIPPYBOX_PYTHON="$(command -v python)"
python -m pip install 'jupyter-client>=8,<9'
# Julia
JUPYTER="$(command -v jupyter)" julia -e 'using Pkg; Pkg.add("IJulia"); Pkg.build("IJulia")'
# Rust
cargo install --locked evcxr_jupyter
evcxr_jupyter --install
# Mojo (tested with this pair on Linux x86-64)
python -m pip install 'mojo==1.3.0' 'mojokernel==26.1.0.post4'
mojokernel install --sys-prefix
jupyter kernelspec list
```

Use trusted local kernelspecs. The adapter launches their commands with your permissions
and connects over loopback. If several match, select the registered name with
`IRIPPYBOX_JULIA_KERNEL`, `IRIPPYBOX_RUST_KERNEL` or `IRIPPYBOX_MOJO_KERNEL`.
Set these in the environment that launches the session. Stop and restart the session after changes.
Julia and Rust list variables with `inspect`. Use a cell to display an individual value.
Managed Mojo uses mojokernel's pexpect engine. The native server bundled with this wheel
targets an older Mojo version. The [terminal REPL](https://mojolang.org/docs/cli/repl/)
is experimental, can time out on long expressions and has no variable inspector. Use `print` for values.
Jupyter replies include plain text and omit graphical output.

**Reset and interruption.** Optional kernels require the developer profile.
`reset --lang NAME` clears just that kernel. JS and TS reset together. Other kernels
and background jobs continue. `stop` ends them all.

`interrupt --lang NAME` and client disconnects first try to stop the current cell
while keeping the kernel. They do not undo earlier side effects or replay code.

| Kernel | What happens on interrupt |
|---|---|
| JS and TS | V8 interrupts a running loop. For asynchronous work, pass the cell's `irippyboxSignal` to APIs that accept an `AbortSignal`. |
| Julia | The adapter requests a native kernel interrupt and waits for the kernel to become idle. |
| Go | iXGo stops an interpreted loop and keeps earlier values. A blocked native call can require a forced stop. |
| Rust | A loop has about two seconds to exit cooperatively. After that, Evcxr's own interrupt can discard live values. It keeps item definitions. Check `:vars` after a warning. |
| Mojo | The pexpect REPL can exit on Ctrl-C. Long loops should check the interrupt flag. |

If an optional kernel still cannot finish after about six seconds, the supervisor
stops it. A `worker_lost` error means that kernel's next call starts fresh. This can
happen during a blocking native call or a promise that ignores cancellation.

For a long Rust or Mojo loop, check the file named by `IRIPPYBOX_INTERRUPT` at
intervals. The supervisor removes it before the next cell. These loops leave the
kernel ready for more cells when interrupted.

```rust
let flag = std::path::Path::new(env!("IRIPPYBOX_INTERRUPT"));
while !flag.exists() {
    std::thread::sleep(std::time::Duration::from_millis(50));
}
```

```mojo
from std.os import getenv
from std.pathlib import Path
from std.time import sleep
var flag = Path(getenv("IRIPPYBOX_INTERRUPT"))
while not flag.exists():
    sleep(0.05)
```

To run the optional integration tests from the source tree, set
`IRIPPYBOX_TEST_KERNELS=julia,rust,mojo` (or a subset) and run
`python -m unittest discover -s tests -p test_languages.py`.

To exercise setup as well, set `IRIPPYBOX_BIN` to an absolute executable path and
`IRIPPYBOX_RUNTIME_DIR` to a disposable absolute directory. Run
`bash scripts/check-kernels.sh rust mojo julia` with the languages to test.
This installs missing components and can download several hundred megabytes.
With the same environment variables and Go 1.26+, `bash scripts/check-go.sh`
builds and tests Go. Set `IRIPPYBOX_TEST_CGO=1` to also exercise a local Cgo
package and the race detector on supported platforms.
The public CI workflow has a manual run option for Apple silicon and Windows x64.
Both test Julia and Rust. The Apple silicon run also tests Mojo. Ordinary pushes
and release builds skip these external kernel downloads.

## How it works

```text
Coding agent (MCP)      Terminal (CLI)      Client SDKs
         |                    |                 |
         +--------------------+-----------------+
                              |
                   Local Rust supervisor
                    /         |          \
           Kernels         Shell jobs   Optional disk archive
           variables       log slices   results and receipts
```

The working directory and session name select the workspace. Storage and execution settings
must also match. Open a second name for independent work. Anyone connected to the same
session can run code and read its data. Session names alone provide no access control.

## Connect a coding agent

Run setup from the executable you intend to keep. Preview the MCP entry and the optional
[agent skill](skills/irippybox/SKILL.md) separately. Add `--apply` when the paths look right.

```sh
irippybox install
irippybox install --client codex
irippybox skill --client codex
irippybox install --client codex --apply
irippybox skill --client codex --apply
```

One entry serves every agent of that client. Each agent starts in its own session and can
[move to a shared one](#individual-and-shared-sessions) at any time. If all of them should start
together in one session, name it with `irippybox --session team install --client codex`.

Restart or reload the client after applying a change. To undo it, run `irippybox uninstall --client codex`, inspect the preview and repeat with `--apply`. If you installed the entry with `--session NAME`, uninstall it with the same name. Uninstall removes the matching managed entry. The executable, Python installation, unrelated settings and archived jobs stay in place. If the entry was edited manually or belongs to another binary or session, setup refuses the change.

To remove the skill, preview `irippybox skill --client codex --remove` and repeat it with
`--apply`. Local edits are protected. Run `irippybox skill` without options to read the bundled instructions.

For setup and troubleshooting, add the [irippybox-runtimes skill](skills/irippybox-runtimes/SKILL.md).
It covers language selection, missing dependencies, Mojo upgrades and checking a fresh kernel.
Installing the instructions leaves the runtimes and client configuration alone.

```sh
irippybox skill --runtimes --client codex
irippybox skill --runtimes --client codex --apply
```

For agents working together, add the [irippybox-mairc skill](skills/irippybox-mairc/SKILL.md).
It covers private job receipts, notifications and peer reviews. It does not enable chat,
send messages or change your MCP configuration. Preview it separately and repeat with
`--apply` to install. Add `--remove` to the preview to remove only this skill.

```sh
irippybox skill --collaboration --client codex
irippybox skill --collaboration --client codex --apply
```

An entry from an earlier setup can still put every agent in one session, such as `claude`.
Replace it to give each agent its own:

```sh
irippybox --session claude uninstall --client claude --apply
irippybox install --client claude --apply
```

Setup records the resolved executable path, including a symlink's target. Keep the binary
at a stable path. If you move it, uninstall its managed entry from the original binary first.
To switch interpreters, set `IRIPPYBOX_PYTHON` to the new absolute path and repeat the install from
the same binary with the same session name. Stop the old session before trying a new interpreter or binary.

| Client | Default file |
|---|---|
| `codex` | `$CODEX_HOME/config.toml` or `~/.codex/config.toml` |
| `claude` | `$CLAUDE_CONFIG_DIR/.claude.json` or `~/.claude.json` |
| `cursor` | `~/.cursor/mcp.json` |
| `claude-desktop` | `~/.config/Claude/claude_desktop_config.json`, on macOS `~/Library/Application Support/Claude/claude_desktop_config.json`, on Windows `%APPDATA%\Claude\claude_desktop_config.json` or the same file in the folder of the packaged app |
| `grok` | `~/.grok/config.toml` |
| `devin` | `~/.config/devin/mcp_config.json`, on Windows `%APPDATA%\devin\mcp_config.json` |
| `opencode` | `~/.config/opencode/opencode.json` or an existing `.jsonc` file, v2 layout |
| `pi` | `~/.pi/agent/mcp.json` |
| `prime-agent` | `~/.prime/agent/settings.json` |
| `gemini` | `~/.gemini/settings.json` |
| `agy` | `~/.gemini/config/mcp_config.json` |
| `json` | Supply `--path FILE` for a client using `mcpServers` |

Rust Pi requires one-time approval with `/mcp trust irippybox`. Other hosts can require
workspace trust or approval of individual tools. Setup preserves these choices. For
`json` and `claude-desktop`, specify the skill file explicitly with `--path /path/to/SKILL.md`.
Prime Agent starts through `/usr/bin/env` to pin the interpreter and needs a binary path without `=`.

The installer carries explicit profile, CPU, memory, active-job, verification and MAIRC settings.
If you set `IRIPPYBOX_MCP_CONFIG` during setup, the entry stores the absolute path to that
outgoing configuration. Only use a file you trust. Its contents stay in that file.
Set the optional archive directory and job, task, output and retention limits in the client
process environment. MAIRC owns its chat hooks. irippybox can report completions through
[a private route](#private-completion-routes) without a second polling hook.

The preview lists the policy settings recorded in the entry and those that must be set on
the host. A new shell can remove an intact managed entry even when its policy variables
are absent. Older entries with policy settings may require the original environment.
To change a policy, remove the entry first, then preview the new setup.

If OpenCode has a v1 configuration, migrate its servers to the v2 `mcp.servers` layout first.
For JSONC files with comments or trailing commas, configure the entry manually. Setup declines
to replace a symlink or a file with multiple hard links.

All clients support a path override. For instance, preview a project configuration with `irippybox install --client json --path .mcp.json`. Use strict JSON without comments. Changes can reformat JSON. Review the result before sharing a project file because the entry contains machine-specific paths.

Setup probes the selected Python in isolation and pins its executable for the client. If `python3` is unavailable or too old, `install --client codex --provision` checks for a local uv-managed Python 3.13. Adding `--apply` permits uv to install it if needed, without adding another Python command to PATH. Install uv separately to use this option. If `IRIPPYBOX_PYTHON` explicitly names an invalid interpreter, correct the override first.

## Commands at a glance

| Goal | Command |
|---|---|
| Check setup | `irippybox doctor` |
| Check all seven languages | `irippybox doctor --languages` |
| Preview setup for one language | `irippybox setup --lang julia` |
| Install missing components | `irippybox setup --lang julia --apply` |
| Preview a managed Mojo upgrade | `irippybox setup --lang mojo --upgrade` |
| Preview restoring the previous Mojo runtime | `irippybox setup --lang mojo --rollback` |
| Run a Rust cell | `irippybox exec --lang rust '6 * 7'` |
| Find compatible SDKs and release files | `irippybox sdk` |
| Evaluate a Python cell | `irippybox exec 'sum(range(10))'` |
| List variables and jobs | `irippybox inspect` and `irippybox jobs` |
| Read an excerpt | `irippybox result 1 --grep FAILED` |
| Wait up to five seconds for a job | `irippybox --json result 1 --wait-ms 5000` |
| Preview a check | `irippybox verify smoke --show` |
| Review a verdict | `irippybox receipt 1` |
| Resume work | `irippybox resume` |
| Find or end sessions | `irippybox sessions` and `irippybox stop` |

## Shell jobs

```sh
irippybox bg "printf 'first\nneedle\nlast\n'"
irippybox jobs
irippybox result 1
irippybox result 1 --grep needle
irippybox result 1 --start 1 --end 2
irippybox result 1 --tail 20 --stderr
```

Use the ID returned by `bg`. Ranges are one-based and inclusive. `--grep` searches for plain text, not a regular expression, and says so when nothing matches. `--stderr` alone shows the last 20 lines of stderr. Use `irippybox cancel ID` for an active job and `irippybox interrupt` for a running Python cell.

`result ID --wait-ms N` returns as soon as the job ends, or returns its current status after
at most 5,000 ms of waiting. A timeout leaves the job running. SDKs check a running summary's
`max_wait_ms` before using this option. With older binaries they poll less often as the wait grows.
Up to 16 callers can wait at once. Additional callers get a snapshot immediately, which keeps
the session available for commands such as `cancel` and `interrupt`.
If the session stops during a wait, you may receive an `interrupted` job or a `no_session`
error if the connection closed before the supervisor sent the final status.

A session can reuse a job number after a restart. Save the `run_id` from `irippybox --json bg`
alongside the number. Pass `--run-id "$run_id"` to `result`, `receipt`, `cancel` or `share`
to make the supervisor check both values before it acts. A mismatch returns `run_changed`.
Without this flag the command addresses the current job at that number.
If you see `guard_unsupported`, the running session predates run ID checks.
Save any Python state you need, finish active work and restart that session with the new
CLI. Avoid dropping the guard to retry a cancellation or share.
In an MCP call, supply `id` and `run_id` to `result`, `receipt` or `cancel`. Inside Python
cells save `job.id` and `job.run_id`, then use `jobs.for_run(job_id, run_id)` on reconnect.

For totals use `job.stdout_lines` and `job.stderr_lines` in a cell, or the corresponding fields
in a JSON result. Counting lines in an output selection can undercount a long stream.

Inside a Python cell, `sh(command)` runs a command and returns a job handle, while `bg(command)` starts one in the background. Commands accept shell strings or argument lists. File names that are not valid UTF-8 work too. Commands run in the cell's current directory with its environment, so `os.chdir()` and changes to `os.environ` apply to later jobs. The `irippybox bg` command and verification recipes always use the project directory and the session's starting environment. Handles provide `summary()`, `lines()`, `tail()`, `grep()`, `stdout`, `stderr`, `failures`, `errors`, `status` and `returncode`. Use `jobs()` to list jobs and `jobs[id]` to retrieve a handle. Check the exit code separately from a successful tool call. Failure and error selections use simple text matching.

```sh
irippybox exec 'log = sh(["seq", "40000"])'
irippybox exec 'log.summary()'
irippybox exec 'print(log.lines(39999, 40000))'
```

**Background children.** A job runs until its command has ended and every process has closed the job's output. `sh("server &")` therefore waits for the server, and interrupting the cell ends both. Start servers with `bg("server")`. If a job ends while processes in its group still run with their output elsewhere, for example after `sh("server >server.log 2>&1 &")`, its summary says so. They keep running until you cancel that job, or until you stop the session. A session that ends because it was idle leaves them running.

**No prompts.** Nobody can answer a prompt or close an editor in a job. Unless you set them yourself, jobs get `GIT_EDITOR`, `EDITOR` and `VISUAL` as `true`, `PAGER` and `GIT_PAGER` as `cat`, `GIT_TERMINAL_PROMPT=0` and `DEBIAN_FRONTEND=noninteractive`.

For a session-only completion notice at the next MCP tool result, use `bg(command, notify=True)` in a Python cell. This does not send chat messages or wake an idle client.

### Keep job results across restarts

By default all job data stays in memory. To retain shell output, choose an absolute private directory before you start a session. Its parent must already exist. irippybox creates the final directory with mode `0700` or checks that the existing directory belongs to you and has that mode.

```sh
export IRIPPYBOX_STATE_DIR="$HOME/.irippybox-state"
export IRIPPYBOX_MAX_JOBS=20
irippybox exec 'job = sh(["seq", "40000"]); print(job.id)'
irippybox stop
irippybox jobs
irippybox result 1 --tail 2
irippybox stop
```

Use the printed job ID if this session already has results. The same user, working directory, session name and storage directory must match. `jobs` or `result` reopens the archive on demand. A client without that storage setting uses a separate memory-only session. Set these variables in the host process environment for MCP use. The installer does not enable disk storage.

Archived state includes job metadata, verification receipts, bounded output, progress and handoff notes. Python variables and running processes cannot be restored. A job left running at shutdown or found incomplete after a crash is reported as interrupted and never replayed. After a crash nobody saw the job stop, so its `duration_ms` is `null` and its `finished_at` is the time the session came back. Graceful shutdown tries to drain pending output for up to two seconds. Output that had not been saved before a crash may be lost.

`IRIPPYBOX_MAX_JOBS` accepts 1–128 and defaults to 128. At capacity the oldest finished job gives way to the next job. A finished job with a [completion report](#private-completion-routes) still to deliver keeps its place until the report settles. If every retained job is active or held in this way, new work is refused.

An MCP task is held from its start until 10 minutes after it finishes. Held tasks have their own allowance,
`IRIPPYBOX_MAX_TASKS`, which accepts 1–128 and defaults to the job limit. Filling this allowance alone
leaves ordinary jobs free to start. Once you have everything you need, call `release_task` with the
finished task's ID to free its place immediately. When the hold ends or is released, the result becomes
an ordinary job and counts against the job limit.

For time-based expiry, set `IRIPPYBOX_JOB_TTL_SECS` to a positive integer such as `86400` for one day. A shorter time limit does not remove a held job early, so a task result lasts at least its 10 minutes. By default results have no time limit. Each session reads these settings at startup and checks for expired results when it starts and during job operations.

**Optional output budget.** Set `IRIPPYBOX_MAX_OUTPUT_MB=64` before starting a session to
allow 64 MiB of captured output across jobs and tasks. The setting accepts whole numbers
from 3 to 544. Leave it unset for the usual job and task counts alone. At the default counts,
128 jobs and 128 held tasks together can retain up to 544 MiB. Check the setting with
`irippybox doctor` or inspect `output_reserved_bytes` and `output_limit_bytes` in
`irippybox --json jobs` while the budget is enabled.

Each new job reserves 2.125 MiB for the head and tail of both output streams. After it finishes,
only the bytes kept in those four buffers count, including any overlap. When space is tight,
irippybox considers eligible results oldest first. If a large result frees enough space,
smaller results can stay as long as the count also fits. Active jobs, held tasks and undelivered reports
stay protected. If space is still short, the command never starts and the attempted launch
evicts nothing. The refusal includes `output_shortfall_bytes`.
This shared budget can block ordinary jobs even when the job count has room.

If expiring holds alone can make room, a refusal includes `retry_after_ms`. This is the earliest
delay that covers both the task count and captured bytes. Other clients can claim that room first.
If a running command or pending report must finish, there is no predictable retry time.

Reopening an archive with a smaller budget removes expired results first, then eligible results
in job ID order. Protected results may exceed a newly lowered budget until they are released,
expire or finish delivery. The budget covers captured bytes. Process memory also includes
allocator capacity, metadata and temporary buffers, and disk usage includes old archive slots.

**Archives can contain sensitive output and are not encrypted.** Expiry and eviction limit which results can be queried. Old output files may remain until their storage slots are reused. Neither setting guarantees secure erasure.

## MCP server

Start `irippybox mcp`, or run `irippybox` with no subcommand, as a stdio MCP server. Run `irippybox config` to print the following configuration with the correct executable path. It leaves your client settings untouched.

```json
{
  "mcpServers": {
    "irippybox": {
      "command": "/absolute/path/to/irippybox",
      "args": ["mcp"]
    }
  }
}
```

Launch the MCP server from the intended working directory. CLI and MCP calls share a session when the user, working directory, storage setting, profile, limits and session name match. Use `execute` for cells (Python by default), `inspect` for variables, `jobs` and `result` for logs, `verify` and `receipt` for checks, and `handoff` and `resume` for continuity. Use `cancel` on a job, `interrupt` on the active cell or `reset` on the interpreter. Use `sessions` to [see and choose sessions](#individual-and-shared-sessions).

**Replies.** Some clients show the model only `structuredContent` when a reply has it, and others show only text. Each reply is therefore complete either way. `execute`, `inspect`, `result` and `sessions` return their output as the first text item and have no `structuredContent`. A second text item in brackets gives what the next call needs, such as the exit code, `run_id`, `next_offset` or `error_code`. Programs find every field in `_meta["irippybox/details"]`. All other tools return `structuredContent`, which includes the `text`.

The same stdio command accepts legacy MCP handshakes for `2024-11-05`, `2025-03-26`, `2025-06-18` and `2025-11-25`. Clients using `2026-07-28` can call `server/discover` or send requests directly with per-request metadata. Discovery and the tool list carry private, one-hour cache hints.

* **Skills** are available through the [MCP Skills extension](https://skills.extensions.modelcontextprotocol.io/specification/beta/skills). Modern clients can use `skills/list` and `skills/get` for the manifests, including each file’s SHA-256 and byte count. All supported versions can use `resources/read` on `skill://irippybox/SKILL.md`, `skill://irippybox-runtimes/SKILL.md` or `skill://irippybox-mairc/SKILL.md`. The server reads only the embedded instructions. Discovery leaves the filesystem, Python and MAIRC alone.

* **Tasks** require a private `IRIPPYBOX_STATE_DIR` and modern client opt-in. Use `run_task` with a shell command or `verify` with a recipe. Keep the opaque task ID to reconnect from any session, inspect partial output with `tasks/get` or cancel with `tasks/cancel`. A completed task can contain a tool error. A task result is held for ten minutes after completion, even with a shorter job TTL, and counts against `IRIPPYBOX_MAX_TASKS` for that time. Call `release_task` with the task ID to give a finished result up early. Use `bg` for ordinary job handles.
* **Events** support `events/list`, `events/poll` and `events/stream`. Subscribe to `job.started` or `job.finished` with an optional numeric `id`, `session.started`, `session.reset`, `artifact.created` or `file.changed` with a relative `path`. Add `session` to follow a session other than the current one. A stream stays with its session when you move. Files are sampled at poll time or by a live stream. Changes between samples can be missed. Save the cursor for reconnect. On `truncated`, refresh the current state. Each daemon keeps 1,024 events and 128 file observations.
* **Private completions** work with legacy clients too. Call `result(id=7, watch=true)` to register or `watch=false` to revoke. Only that MCP connection gets the completion on a `jobs` call or another explicit watch request. A finished job can be registered immediately. The connection remembers the last 128 delivered run IDs. Disconnect clears the watch. Reattach explicitly and deduplicate using `eventId`. The job itself remains visible to others sharing the session.
* **Dashboard** opens a local MCP App in compatible hosts. Inspect jobs, search and page through logs, and preview variables. Convert tables to lists of dictionaries or equal-width lists for a preview of up to 20 rows and 12 columns. The app charts numeric data. Text tools work without an App host.
* **Approvals** apply to the MCP `verify` tool when `IRIPPYBOX_VERIFY_APPROVAL=1`. A modern host must support form elicitation. The prompt binds one recipe digest to this connection for five minutes. For selected recipes, `IRIPPYBOX_VERIFY_RULES=lint,unit` lets the user choose to remember that digest until disconnect or `revoke_verification(name="lint")`. Direct Python, shell and CLI execution remain available to trusted users. Use OS controls for containment.

For `result`, use `grep`, `tail` or an inclusive line range with either endpoint optional. MCP excerpts contain numbered text once. CLI JSON and SDK responses also include `lines`. For live bytes use `irippybox --json result 7 --offset 0 --limit 4096` or `job.read(0, limit=4096)`. Decode `data_base64` for exact bytes and check for gaps before advancing the cursor.

Cells from a single MCP connection run in request order within each kernel. Different kernels and sessions can run at the same time. An overlapping cell in the same kernel from another client returns a busy error that names whose cell is running. Interrupts and job queries work independently of the cell queue. The [agent skill](skills/irippybox/SKILL.md) gives clients a short guide to effective use.

### Cancelling a cell

An SDK timeout, a CLI disconnect such as Ctrl-C, or MCP `notifications/cancelled` abandons that client's request. A cell cancelled in the queue or while Python starts skips execution. For a running cell the supervisor interrupts Python and its foreground shell job. Background jobs continue. An ordinary Python interrupt keeps the interpreter and connected MCP helpers available. A helper call already sent can still finish and have side effects.

For a manual interrupt or an abandoned running cell, Python receives one `SIGINT`. If it stays blocked for 250 ms, the supervisor can send `SIGURG` once to wake it without a second interrupt. The worker reserves `SIGURG` for this purpose. If your code needs its own `SIGURG` handler, install it in a separate setup cell. The supervisor skips the wakeup when it sees a custom handler at the start of a cell. The same holds for signal 42, which replaces `SIGINT` while `os.system()` waits, because Python ignores `SIGINT` then.

Processes that the cell started with `subprocess` or `os.system()` get `SIGINT` as well, then `SIGTERM` after 250 ms and `SIGKILL` after another 500 ms. Processes from earlier cells keep running, and so do those in a process group or session of their own, for example with `start_new_session=True`.

While a cell awaits, an interrupt cancels it like an asyncio task, so its cleanup can still await. Python code that is running gets `KeyboardInterrupt` directly.

If an abandoned Python cell ignores the interrupt for about one second, the supervisor terminates the worker group. **This discards live Python variables and outgoing helper connections.** The next cell starts a fresh worker. A deliberate `irippybox interrupt` of Python leaves the client connected and never triggers this forced stop on its own. [Optional kernels](#optional-languages) have their own interruption behavior. For a particular shell job use `irippybox cancel ID`.

## Client SDKs

Use a client library to include the same sessions and jobs in scripts or applications.
Agents connected over MCP can use the tools directly. Every client needs the local
executable and Python 3.11 or newer. Run `irippybox sdk` for version-matched downloads and
the [client guides](https://github.com/horus14-wq/irippybox/tree/main/sdk).

| Client | How to use it |
|---|---|
| [Python](#python-client) | Use `Session` in a script or `AsyncSession` with asyncio. Deadlines use seconds. |
| [TypeScript and JavaScript](https://github.com/horus14-wq/irippybox/tree/main/sdk/typescript) | Use `withSession` on Node 22.18+ with millisecond deadlines and an optional abort signal. |
| [Rust](https://github.com/horus14-wq/irippybox/tree/main/sdk/rust) | Use the synchronous `irippybox-sdk` crate with Rust 1.88+ and `Duration` deadlines. |
| [Go](https://github.com/horus14-wq/irippybox/tree/main/sdk/go) | Use Go 1.22+ and control each wait with a context. |

Each selection is local to the call or kernel handle. Other calls still default to Python.

| Client | Check Julia | Run a Julia cell |
|---|---|---|
| Python | `session.languages("julia")` | `session.execute("6 * 7", language="julia")` |
| JavaScript / TypeScript | `await session.languages({language: "julia"})` | `await session.execute("6 * 7", {language: "julia"})` |
| Rust | `session.kernel(Language::Julia).doctor()?` | `session.kernel(Language::Julia).execute("6 * 7")?` |
| Go | `s.Kernel(irippybox.Julia).Doctor(ctx)` | `s.Kernel(irippybox.Julia).Execute(ctx, "6 * 7")` |

Keep the job handle returned at launch. With the matching CLI and supervisor, the handle
checks the run ID on every operation. Older versions may only allow a separate check before
cancelling or sharing. Restart old sessions when practical to get the atomic check.
Waits stop at their deadline. Use explicit job cancellation to stop a running command.

JSON replies can include a stable `error_code` when `ok` is false. Use `busy` to defer a
request, `no_session` to check the session name and directory, and `run_changed` or
`job_not_found` to discard a stale handle. `job_not_running` means cancellation no longer
applies. Inspect state after `interrupted`, `worker_lost` or `cell_error` before repeating
any work with side effects. For `reference_unavailable`, ask the owner for a fresh grant.
Treat detailed error text like cell output. It may contain private information.

## Python client

The release archive includes a Python package in `python/irippybox/`. It uses only the standard
library. From the extracted `irippybox/` directory, add `python/` to `PYTHONPATH` and put
the binary on `PATH`, or set `IRIPPYBOX_BIN` to its path.

```sh
export PYTHONPATH="$PWD/python${PYTHONPATH:+:$PYTHONPATH}"
export IRIPPYBOX_BIN="$PWD/bin/irippybox"
python3 - <<'PY'
from irippybox import Session

with Session() as session:
    session.execute("value = 6 * 7")
    print(session.execute("value"))
    print(session.inspect("value"))
PY
```

A generated session stops when the context exits. `Session(name="work", cwd="/path/to/workspace")`
attaches to a named session and leaves it running by default. You can also install
`irippybox-0.9.0rc7-py3-none-any.whl` from the release with `python3 -m pip install ./irippybox-0.9.0rc7-py3-none-any.whl`.
The wheel needs a separate executable. Both installation methods include `py.typed` for
editors and type checkers. If you previously copied the standalone file, use the whole
`python/irippybox/` directory now. The imports stay the same.

Pass `binary=` to select an executable or `auto_stop=True` to stop a named session on
context exit. Each CLI call inherits the host environment and has a 30-second timeout by default.
For longer operations, set `Session(timeout=120)` or use a background job. A timeout can
interrupt a running cell. Check the existing job or receipt before retrying.

`execute(code)` returns text and `share(...)` returns a reference. Both raise `IrippyboxError`,
a subclass of `RuntimeError`, on a rejected operation. Inspect the exception's `reply` for details.
Use `execute_result(code)` for a full cell reply, including truncation metadata.
For methods returning dictionaries, check `ok` before reading the result. A transport timeout
raises `TimeoutError`. For a bounded wait in a cell, use `await jobs[7].finished(timeout=10)`.
Use the actual job ID and set the SDK timeout above the requested wait.

From an external script, `session.start(command)` returns a job handle. Save its `id`
and `run_id`. Use `session.job(job_id, run_id=saved_run_id)` to recover the same run, or
`session.job(job_id)` to use the current job at that number. The [Python SDK guide](https://github.com/horus14-wq/irippybox/tree/main/sdk/python)
also covers async cleanup, error handling and resuming a named session.

```python
import asyncio
from irippybox import AsyncSession

async def check():
    async with AsyncSession() as session:
        job = await session.start("python3 -m unittest discover")
        result = await job.wait(timeout=60)
        print(result["status"], result["returncode"], result["stderr_lines"])
        print((await job.tail(10, stderr=True))["text"])

asyncio.run(check())
```

| SDK calls | Use |
|---|---|
| `doctor()`, `sessions()`, `inspect()` | Check the runtime and current state |
| `run()`, `describe()`, `verify()`, `receipt()` | Run Python recipes or inspect and verify named checks |
| `start()`, `job()`, `bg()`, `jobs()`, `result()`, `cancel()` | Use job handles or work with the full replies |
| `progress()`, `handoff()`, `resume()` | Save decisions, evidence and open questions |
| `share()`, `open_result()`, `audit()`, `revoke()` | Manage time-limited receipt access |
| `route()`, `bg(command, route="build")` | Register and use a private completion route |
| `interrupt()`, `reset()`, `stop()`, `close()` | Control the session or close the client |

## Recipes

Run a trusted recipe explicitly from the current directory:

```sh
mkdir -p .irippybox/recipes
cat > .irippybox/recipes/hello.py <<'PY'
print("Hello", args)
PY
irippybox run hello Alice
```

Recipes receive `args`, `__file__`, `__name__ == "__main__"`, and the current cell helpers in a separate globals dictionary. Assignments do not become session variables, though mutable objects shared from the session can still be changed. Recipe names allow ASCII letters, digits, underscores, and hyphens. Recipe files and their containing directories cannot be symlinks; files must be UTF-8 and at most 256 KiB. Recipes are never loaded automatically.

### Verify a change

Save this as `.irippybox/recipes/smoke.json` in a trusted workspace.

```json
{
  "command": ["python3", "-c", "import json, pathlib; json.loads(pathlib.Path('data.json').read_text()); print('ok syntax')"],
  "inputs": ["data.json"],
  "expected_checks": ["syntax"]
}
```

```sh
irippybox verify smoke --show
irippybox verify smoke --wait
irippybox --json receipt 1
irippybox progress "Checked JSON syntax"
irippybox handoff "Reviewed the parser" --evidence job:1 --next "Check schema compatibility"
irippybox resume
```

Use your actual job number. Supply a shell string or an argument vector. Each declared check needs a complete stdout line such as `ok syntax`, `fail syntax` or `skip syntax`. The command reports those observations. Missing or skipped checks, a retained-output gap or incomplete capture prevent a passing verdict. Undeclared coverage stays unknown. Receipts include a run ID, recipe digest, execution status, observed byte counts, SHA-256 digests and missing ranges. They are local records, with no signature or independent attestation.

Use `"reusable":true` to coalesce matching in-flight checks with declared inputs, checks and fingerprintable tools. A shell or arbitrary executable always reruns after completion because it can consult undeclared state. For a deterministic JSON syntax check, use `{"builtin":"json","inputs":["data.json"],"reusable":true}`. Each file must be regular, inside this workspace and at most 8 MiB. A matching passing receipt can be reused by this live daemon. Use `--fresh` to force a new run. Missing inputs never qualify for reuse.

In a cell, try these independently.

```python
run = verify("smoke")
await run.finished(timeout=60)
run.receipt()
run.bundle()                         # Local failure excerpts and reproduction hints
diff_runs(run, jobs[previous_id])
git.status()                         # Read-only, includes changed filenames
progress.tick("Read the logs", job=run.id)
handoff.write("Investigate syntax", evidence=[f"job:{run.id}"], next_action="Review changes")
handoff.export(markdown=True)        # Review the text for sensitive information
```

`resume()` separates author notes and job status. Use `job:ID` references for stale or missing evidence warnings. It checks fingerprints on up to eight references and detects simple Git HEAD changes when available. It never executes a proposed next action.

Use a standalone `"{item}"` argument in an argv recipe with `await recipes.map("lint", files, max_parallel=4, timeout=120)`. This permits up to 256 items and 16 simultaneous checks. Use `batch.failures()`, `diff_runs(before, after)` or `await recipes.bisect("lint", ordered_inputs)` for a known pass-to-failure sequence. Cancelling a local wait leaves submitted jobs running. `preset("verify")`, `preset("work")`, `preset("plan")` and `preset("explore")` change the default parallelism and show relevant helpers. Permissions stay unchanged.

To save reusable Python, start with explicit source. Check for credentials and test in a clean session before approving.

```python
draft = recipes.export("example", "print(args)\n")
review = recipes.review("example", draft["digest"])
print(review)
# After reviewing the exact source
recipes.promote("example", draft["digest"], current_digest=review["current_digest"], approve=True)
```

Pass `kind="verification"` to each operation for a JSON recipe. Promotion retains prior versions. To undo a change use `recipes.rollback("example", old_digest, current_digest=active_digest, approve=True)`. Drafts and versions live under `.irippybox/` and may contain sensitive source.

## Calling other MCP servers from Python

Set `IRIPPYBOX_MCP_CONFIG` **before starting the session** to the path of a trusted JSON file like this one.

```json
{
  "mcpServers": {
    "example": {
      "command": "/absolute/path/to/trusted-server",
      "args": [],
      "env": {}
    }
  }
}
```

Use the built-in `mcp` helper in a cell.

```python
mcp.search("search")
mcp.help("example.search")
result = await mcp.example.search(query="hello")
# Equivalent: result = await mcp.call("example.search", query="hello")
```

Replace the server and tool names with ones supplied by your server. Configuration is read lazily. Searching the catalogue starts all configured servers. Direct calls start only the requested server. Connections use newline-delimited stdio and are reused. Calls to different servers can run concurrently. The helper returns the MCP `tools/call` result, including any `isError` field. It does not discover configuration from the repository or support HTTP transports.

A call may take 30 seconds. Set `"timeout_seconds": 300` beside `command` to change that for one server, or give the calls in a block their own limit:

```python
with mcp.timeout(300):
    result = await mcp.example.build(target="all")
```

When the time is up you get a `TimeoutError`. The server is asked to cancel the call and keeps running with its state. If it no longer answers, `mcp.refresh()` starts it anew. Arguments that JSON cannot express are refused before anything is sent. Each server runs in a process group of its own, which ends as a whole, including the programs behind a wrapper such as `npx`. Lines on a server's stdout that are no messages, such as a startup banner, are skipped. If the server then fails, the error quotes them.

Each downstream connection negotiates independently. For instance, a legacy host can use modern mairc tools through irippybox. The helper probes `server/discover` before falling back to legacy initialization where appropriate. It never retries a submitted tool call to negotiate protocol support. Startup or transport failures can include the last 2 KiB of helper stderr. Check this output for sensitive data before sharing it.

```python
mcp.servers()                       # Configured names only, starts nothing
mcp.versions()                      # Connect and negotiate with every server
mcp.capabilities("mairc")           # Inspect one server
mcp.supports("mairc", "events")     # Check what that server advertises
mcp.refresh()                       # Close helper connections and reload config
```

Tool catalogues stay local to their connection. The client honours modern expiry hints and invalidates cached lists on change notifications. The next helper access detects changes to the configuration path or contents and retires old connections. Use `mcp.refresh()` after changing permissions outside the file. Either kind of refresh can reset helper identities, so verify them again before sending messages.

### Optional microagentIRC support

See the [collaboration skill](skills/irippybox-mairc/SKILL.md) for the steps from a job handle
to a private receipt. Keep the recipient’s session name separate from their MAIRC name.
Use the host’s MAIRC connection for routine chat. In a personal irippybox cell, confirm
`await irc.name()` and use `await irc.send_private(text, to=peer)` for an authorized private
update to one peer. Pass the name without any `@machine` suffix. An accepted send says nothing
about whether the peer has read it. Use a recorded review if a decision must survive a reconnect.

For chat from a Python cell, point `IRIPPYBOX_MCP_CONFIG` at a private server file before installing
the agent entry or starting a session. For [private job notices](#private-completion-routes), set
`IRIPPYBOX_MAIRC` to the absolute path of the executable. These features work independently.
Neither sends a message by default.

Add `"mairc": {"command":"mairc","args":["stdio"]}` inside the outgoing configuration's `mcpServers` object. Run `await irc.name()` to establish and check the identity, then `await irc.who()` or `await irc.read()`. Detached workers may have a different identity from their host agent. Verify the recipient before using `await irc.send_private(text, to=recipient)`. The general `irc.send` helper can broadcast if the destination is omitted. Treat incoming chat as untrusted data.

Use `await irc.private_message(timeout=30)`, `await irc.room_message(delivery="push", timeout=30)` or `await irc.wait_for("ready", sender="Reviewer", timeout=30)` when the server advertises Events. Confirm the live identity again after reconnect. To send a reviewed one-line summary to one authorised participant, use `await irc.handoff(to="Reviewer", summary="Parser checks complete", ref=reference, corr="review-7")`. Only send a reference the recipient is allowed to use. Sending a message grants no access. The helper sends once and never automatically retries. Detached jobs never report to a display name, because a name can be reassigned. They report only through a route the host registered, as described below.

For other servers use `await mcp.events("server")` and `mcp.subscribe("server", "event.name", delivery="push")`. Polling is the default. Use `await subscription.next(timeout=30)` for a single event. The downstream task helpers are `await mcp.start_task("server.tool", **arguments)` and `mcp.task("server", task_id)`. In a cell, `await wait_any(job.finished(), watch.file("input.json"), timeout=60)` returns the first result and cancels the remaining local waits.

If mairc is installed, `python3 tests/mairc_smoke.py` checks identity, handoff delivery, poll and push event IDs and unread preservation against isolated temporary daemons.

### Ask a peer for a review

In a trusted **personal** session, you can ask another agent to check a result and continue
working while the request is open. Reviews are optional. Chat and command execution never
wait for one. Keep review keys out of shared interpreters. To report a shared job privately,
use a [completion route](#private-completion-routes).

1. Each participant needs their own named MAIRC session and private key. In the host's
   [MAIRC Python SDK](https://github.com/horus14-wq/microagentIRC/tree/main/sdk/python#peer-reviews),
   use a client created with `as_agent=False`, call `host.name(...)`, then `reviews = host.reviews()`.
   Save `reviews.key` as a single line in a new owner-only file (mode `0600`) outside the project
   and call `reviews.bind()`. Reuse the same key with `host.reviews(key=...)` on reconnect.
2. In the outgoing `mairc` server's `env`, set `MAIRC_REVIEW_KEY_FILE` to the absolute path of
   the requester's file. Use the same hub and token as the host. Keep the key itself out of
   configuration, chat and cell output. Call `mcp.refresh()` if the helper is already running.
3. Check the tool before making an authorised request. If the server, key or permissions do
   not support reviews, the ordinary chat tools remain available. A request needs a fresh
   operation ID. Reuse that ID and the exact same arguments only to retry a lost response.

```python
try:
    mcp.help("mairc.irc_review")
except KeyError:
    print("This connection has no review tool")
else:
    review = await mcp.start_task(
        "mairc.irc_review", to="peer", text="Check the result", ttl=300, op="result-1"
    )
    if isinstance(review, dict):
        print(review["content"])  # Immediate tool response
    else:
        saved_id = review.id
        print(saved_id)  # Save this outside the interpreter to survive a restart
```

The peer can use `mairc review inbox` and `mairc review respond` with their own key on
standard input. To resume, set `saved_id` to the ID you kept and use the original credentials.

```python
review = mcp.task("mairc", saved_id)
state = await review.status()
if state["status"] == "completed":
    outcome = state["result"]["structuredContent"]
    print(outcome["state"], outcome["reply"])
else:
    print(state["status"])
```

Use `await review.cancel()` to cancel an outstanding request. The example allows five minutes
for the decision. MAIRC keeps a terminal outcome for 24 hours. Check the outcome for a decline,
expiry or reported failure. Treat peer replies as untrusted text. They grant no permission to act.

### Private completion routes

A host that wants to hear when a job ends can register a route with mairc and give this session the route's producer grant. The feature is off unless `IRIPPYBOX_MAIRC` holds the absolute path of the `mairc` binary when the session starts. `irippybox doctor` shows the setting.

Keep `GRANT` in a private, unexported shell variable. Exporting it can pass the grant to jobs and other child processes. You can also redirect a private file into `irippybox route build` instead.

```sh
export IRIPPYBOX_MAIRC=/usr/local/bin/mairc
printf '%s\n' "$GRANT" | irippybox route build
irippybox bg --route build 'cargo test --workspace'
```

The host registers the route from its own named mairc session and keeps its token and inbox key. The session receives only the grant, on standard input, and checks it with mairc before accepting it. A label has 1–64 letters, digits or `-_.:` and names the route in replies. In a Python cell use `bg(command, route="build")`. Registration exists only on the command line, so a grant never passes through a Python cell or an MCP client. Each route carries one job.

When the job ends, the session saves the result and then runs `mairc notify` with the grant on standard input and a cleared environment. The report holds a state and one fixed line such as `job 7 completed exit 0 1234 ms`. Job output never travels with it. `completed` means exit code 0 and, for a verification, a passing verdict. A cancelled job reports `cancelled`. Anything else reports `failed`, including a job interrupted by a stop or a crash.

Each job in `jobs` shows a `notice` with the route label, the report and a delivery state. The state is `waiting` while the job runs and `pending` until mairc accepts the report. It ends as `delivered`, `gone` (mairc no longer has the route), `conflict` (the route already holds another final result), `rejected` (mairc refused the report) or `expired`. A failed send is retried after 1, 5 and 30 seconds and then every 5 minutes until the route's deadline. Every attempt sends the same report, so a repeat cannot change the result. After the deadline the session asks mairc what the route holds. `expired` means that no acceptance was seen, which does not prove that the report never arrived. The local result is kept in every case.

With `IRIPPYBOX_STATE_DIR` set, a pending report and its grant survive a restart and the next session start sends the report. The grant is written only to the private job archive and removed when the report settles. Without a state directory routes live in memory, and stopping the session gives each pending report one last attempt. The restricted profile keeps the grant from jobs and Python cells. Developer mode has no sandbox, so a job there runs as the same user and can read the archive.

`tests/test_route.py` covers these rules with a stand-in binary and runs with the other Python tests. To exercise a real, temporary hub, including machine policy, an outage and a revoked route, set `MAIRC_BIN` and `IRIPPYBOX_BIN` to the two executables, put the matching mairc `sdk/python/src` on `PYTHONPATH` and run `python3 -B tests/mairc_routes.py`.

### Individual and shared sessions

Each MCP agent starts in its own session unless configured to join a named one.
Share a session to work on a dataset, follow a build or hand over work in progress.
Choose a session name, such as `team`, and use the same working directory and settings.
Agents can switch sessions as the work changes or select one for a single call.

| Goal | Agent over MCP | Terminal |
|---|---|---|
| See the sessions, who uses each and what runs there | `sessions()` | `irippybox sessions` |
| Move to a shared session, which starts if it is new | `sessions(use="team")` | `export IRIPPYBOX_SESSION=team` |
| See the sessions of all folders | | `irippybox sessions --all` |
| Return to your own | `sessions(use="own")` | `unset IRIPPYBOX_SESSION` |
| Use another session once | Add `session="team"` to any other tool | `irippybox --session team jobs` |
| Start an agent in a shared session | | `IRIPPYBOX_SESSION=team claude` |

A group of agents can therefore look like this:

```text
claude-50d3a1f7 (your own, current): used by you (just now)
claude-e80b6c24: used by claude-e80b6c24 (4 min ago); 1 running job
team: used by you (2 min ago), codex-9f31b0aa (just now); running a cell for codex-9f31b0aa
```

**Names.** An own session is named after the agent program and its conversation. With Claude Code, Gemini CLI and Grok an agent that restarts in the same conversation finds its session again, and `irippybox` in its shell uses the same one. Other programs give no conversation ID, so there the name lasts as long as the program runs. A new conversation gets a new session. In a shell, `--session own` means the agent's own session.

**Working together.** Everyone in a session can run code there and read its data, and each kernel runs one cell at a time. The first reply after someone joins says who shares the session. `reset` refuses while another agent has used that kernel since the last reset, and `interrupt` refuses to stop another agent's cell. Both name that agent, and `force=true` overrides them. After a reset the others learn who cleared their variables. The terminal commands act at once.

**After an update.** A running MCP server and a running session keep the build that they started with. Reconnect irippybox in each client to get the new one. `irippybox --version` ends with a build ID, such as `(build 8e34f61a)`, which is the start of the program file's SHA-256 checksum. `irippybox sessions` points out each session that runs another build. Save what you need from such a session and run `irippybox --session NAME stop`. Its next cell or job starts it with the new build.

If you installed the [agent skills](#connect-a-coding-agent), preview their updates with
`irippybox skill --client codex`, `irippybox skill --runtimes --client codex` and
`irippybox skill --collaboration --client codex`.
Substitute your client and repeat with `--apply` for each skill you use. The installer
preserves local edits. Run `irippybox sdk` to find the matching [client libraries](#client-sdks).

**What a session keeps.** A session keeps its starting environment, its jobs and the variables in each live kernel.
JavaScript and TypeScript share variables. Other languages keep separate variables.
Changes to your shell's `PATH`, tokens or virtual environment do not reach an existing session.
For Python, change `os.environ` in a cell, or stop the session so the next call starts it anew.
If `IRIPPYBOX_PYTHON` names another interpreter than the session runs, Python cells are refused with
`python_differs`. A session ends after an hour without use, running jobs or connected clients.
The next reply then says that your variables are gone.

**Commands inside a session.** `irippybox` in a cell or job uses the session around it, unless you pass `--session`. The variable `IRIPPYBOX_INSIDE` tells it which one that is. In a shared session `--session own` is refused there, because any agent could have started the command.

**Moved and deleted folders.** A session belongs to the folder it started in. `irippybox sessions --all` lists the running sessions of every folder with an ID for each folder. If you rename or delete a folder, end its sessions with `irippybox stop --session NAME --folder FOLDER`, where `FOLDER` is the old path or that ID. If a new folder takes the place of the old one, cells and jobs are refused with `folder_replaced` until you stop the old session.

**Services and login sessions.** A session belongs to the systemd scope or service of the command that started it. Stopping that unit ends the session with its jobs. To keep it independent, start it in a scope of its own with `systemd-run --user --scope irippybox --session NAME exec 1`.

**Limits to know.** Subagents, and any chats that a program serves through one connection, use the same own session. Give each a `session` name to pass on every call. Some programs do not pass `IRIPPYBOX_SESSION` on to MCP servers, so ask the agent to move instead. Names separate work. They do not protect it from other processes of the same user.

For a smaller handoff between two live sessions on one host, the owner can grant a reader a temporary receipt summary.

```sh
irippybox --session reviewer exec '1'
irippybox --session builder exec 'sh(["echo", "checked"]).id'
ref=$(irippybox --session builder share 1 --to reviewer --ttl 600)
irippybox --session reviewer open "$ref"
irippybox --session builder audit
irippybox --session builder revoke "$ref"
```

Replace `1` with the actual job ID. The reference releases status, timing, stream hashes and coverage verdict while omitting log text and arguments. It expires after the chosen TTL, on revocation or when either session stops. A reference does not hold its job in place, so it also stops working when the job is evicted at the job limit or expires. A new daemon with the old name cannot redeem it. The last 128 audit entries live in memory. This protects against accidental sharing between trusted collaborators. A process with the same OS user can still access that user's sessions.

## Execution profiles

Developer mode is the default. On Linux with Bubblewrap at `/usr/bin/bwrap`, user namespaces and pidfd support, try the restricted profile in a dedicated workspace.

```sh
export IRIPPYBOX_PROFILE=restricted
export IRIPPYBOX_MAX_ACTIVE=4 IRIPPYBOX_CPU_SECS=120 IRIPPYBOX_MEMORY_MB=1024
irippybox doctor
irippybox exec 'sh(["pwd"]).stdout'
irippybox stop
```

Python and each shell job run with isolated network namespaces, a fresh temporary directory, a minimal environment and read-only mounts for the workspace at `/workspace` and system executables and libraries. The worker does not inherit outgoing MCP configuration. Keep durable state outside the exposed paths. Requested restrictions fail closed if unavailable. The limits apply per process, including cumulative CPU time for the persistent Python worker. Memory is an address-space limit. Files in the temporary directory use host memory outside that limit, so the directory is capped at `IRIPPYBOX_MEMORY_MB`, or 256 MiB without one, and `/dev/shm` at 16 MiB. Restricting simultaneous jobs does not cap all descendant processes. Avoid exposing secrets or local service sockets in the mounted workspace. Use a separate OS account or VM for hostile code.

The selected profile and limits distinguish sessions and archives. `install` and `config` preserve explicit profile, resource and verification approval settings. The optional `IRIPPYBOX_MCP_CONFIG` entry points to a trusted server file. The archive directory stays in the host environment.

### Differences on macOS

The macOS version runs the same tests as the Linux version, but so far only on GitHub's machines. Please [report](https://github.com/horus14-wq/irippybox/issues) what doesn't work on yours. These things differ:

- The restricted profile works only on Linux. On a Mac it is refused, and nothing runs without the restrictions you asked for.
- macOS cannot limit the memory of a process, so `IRIPPYBOX_MEMORY_MB` is refused too. The other limits work.
- After an update, a session that already runs keeps its version. A server that was started before the update starts new sessions with the new version. On Linux it keeps using its own.
- Sessions are reached through files in `~/.irippybox/run`, which only you can open. Leftovers of a crash are removed when the next session starts.
- Each session has a small helper process, `irippybox guard`. If the session is killed, the helper ends Python and the jobs.

### Differences on Windows

The Windows version is new and has so far been tested only on GitHub's machines. Please [report](https://github.com/horus14-wq/irippybox/issues) what doesn't work on yours. These things differ:

- Shell commands run in Git Bash if [Git for Windows](https://gitforwindows.org) is installed, else in PowerShell. To choose another shell, set `IRIPPYBOX_SHELL` to the full path of its program. `install` keeps this setting. The Bash of WSL is never chosen by itself, because it sees other files and programs.
- An interrupt ends Python code and `time.sleep` at once. A cell that waits for a lock, a socket or other native code sees it only when that call returns. If it doesn't return, a forced stop of the cell helps, but clears the variables.
- Programs are ended at once, without a chance to clean up. A job that was ended has exit code 137.
- A session outlives the agent that started it only if that agent lets its programs do so. Otherwise the session ends with the agent.
- Windows does not rename or delete a folder while a session works in it. Run `irippybox stop` first.
- The restricted profile, `IRIPPYBOX_MEMORY_MB` and `IRIPPYBOX_CPU_SECS` are refused, and nothing runs without the restrictions you asked for.
- Setup for Prime Agent is refused, because its entry needs `/usr/bin/env`.
- Windows cannot overwrite a program that runs. Before an update, rename the old `irippybox.exe`.
- Sessions are reached through files in `%LOCALAPPDATA%\irippybox\run`, which only you can open. Leftovers of a crash are removed when the next session starts.

## Limits and tests

On Linux, abstract sockets are scoped by user ID, working directory, storage setting and session name. Both peers verify the user ID. Another local user could occupy the socket name first and prevent a session from starting. The client checks the peer before sending code. Other processes running as the same user are trusted. Cancellation targets the job process group. A descendant that leaves that group may survive.

If the supervisor itself is killed, for example with `kill -9` or because memory ran out, the system ends Python and the main process of each job. Their own children go on without a parent. After a restart with disk storage such a job counts as `interrupted`, although parts of it may still run. Look for them with `ps` and end them yourself.

The stream flags `stdout_truncated` and `stderr_truncated` describe the capture as a whole. Check `selection_truncated` for a particular query. A short tail or range can be complete even when a search of the entire stream would miss data. If saving jobs fails, the supervisor reports the error and retries storage on the next job operation. It can accept jobs again once saving succeeds.

Job storage retains a 1 MiB prefix and a 64 KiB suffix per output stream, with at most 16 active jobs per session. A session retains up to 128 jobs and, beside them, up to 128 held tasks. Output becomes available as the pipes are read. `tail` reads the retained suffix. `grep`, `failures` and `errors` search both retained regions. The discarded middle cannot be retrieved or searched. Truncation is reported. Selections are capped at 64 KiB and 1,000 lines. A Python cell shows the first 16,000 and the last 8,000 characters that it printed and states how much is missing between them. MCP client requests have bounded messages and a 30-second request timeout, which you can change.

Use `job.json_lines()` or `job.diagnostics()` for bounded structured excerpts with line references. Check parser status and exit code separately. To keep a short in-memory record of future cells, call `history.enable()`. `history.recent()` shows metadata. `history.source(cell_id)` explicitly retrieves retained source. Disable recording with `history.disable()` and remove stored entries with `history.clear()`. Other users of a shared interpreter can read that history. While a cell is in the history with its source, tracebacks of functions defined in it show their lines in later cells too.

A reply contains what the cell wrote to `sys.stdout` and `sys.stderr`. What subprocesses and native code wrote to the same descriptors follows under `[Output of subprocesses and native code]`, up to 24 KiB per cell. Use the shell helpers to retain more. They must run on the cell thread. Output that background threads print between two cells comes first in the next reply, up to 6,000 characters. Such a thread writes into the reply of whichever cell runs at that time. If Python ends during a cell, the error tells how, for example with the signal or exit code, and quotes the last 2 KiB of native output.

asyncio tasks advance only while a cell awaits something. `asyncio.create_task()` needs a running loop, so call it in a cell with top-level `await`, such as `task = asyncio.create_task(work()); await asyncio.sleep(0)`. Await the task in a later cell to finish it. For work that must go on between cells use a thread or a job.

`multiprocessing` on Python 3.14 starts workers that import the main module anew, and they cannot find a function defined in a cell. The pool then waits forever. Use `multiprocessing.get_context("fork").Pool(2)`, or put the function in a module and import it. A child made with `os.fork()` ends together with the cell and cannot use the shell helpers.

Run `scripts/check.sh` to check formatting, run Clippy and the Rust tests, build the release binary and exercise it locally. On an rch-equipped host, `scripts/check.sh --remote` offloads the Rust checks and release build, then tests the retrieved executable locally. To test an existing debug build, run the following commands.

```sh
cargo test --locked
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
```

The Python end-to-end tests use `target/debug/irippybox` by default; set `IRIPPYBOX_BIN` to test another binary.

### Test the agent skills

From a source checkout, use a trusted matching executable. Run the first command for a
check of the everyday and runtime skills or the second to include the collaboration skill. The tests use a fresh
home and workspace, a generated failing suite and, when requested, a temporary loopback hub.
They run the installed examples, verify a numbered excerpt and check recovery and evidence.
They use no model services or real chat accounts.

```sh
python3 scripts/eval-skills.py --binary target/debug/irippybox
python3 scripts/eval-skills.py --binary target/debug/irippybox --mairc mairc
```

For a real agent trial, append `--agent /absolute/path/to/adapter` as the final option.
The runner gives that command a randomized task on standard input. The adapter should start
a fresh agent in the current directory, preserve the temporary environment, expose local
shell tools and load only the skills in `$HOME/.agents/skills`. The agent writes `answer.json`
as specified in the task. The runner checks the actual state, job count, evidence and, with
`--mairc`, private delivery and access from an observer. The adapter must finish in ten minutes.
No credentials are inherited. Use only a trusted adapter, with its own isolation and any
authorized model access. A temporary home alone does not sandbox commands or network access.

## Measure a session

To compare the six cell languages, build a release binary and use
`uv run scripts/benchmark_languages.py --runs 3 --warm 7`. Repeat `--language NAME`
to select a subset. Pass `--binary PATH` for another build. The benchmark uses
`psutil` to measure resident memory and needs the selected runtimes available
from an empty working directory. It starts a fresh session for each trial, times
the first assignment and repeated reads, and verifies the value after interrupting
a running cell. Rust and Mojo use cooperative interruption. The JSON contains
the samples and their medians. See the [measurements](https://github.com/horus14-wq/irippybox/blob/main/benchmarks/README.md)
for details and limitations.

Use `python3 scripts/benchmark.py --compare --runs 5` for a rotating comparison with installed CPython, ipybox and the Prime Agent kernel. Add `--baseline /path/to/prior/irippybox` to compare builds. Inspect accepted outcomes, failures, raw samples, startup and cleanup costs, transfer sizes and environment details before drawing conclusions. This local kernel workload makes no model calls. Reports include local paths and should be reviewed before sharing.

After `cargo build --release --locked`, run `python3 scripts/benchmark.py --runs 7`. It uses this checkout's release executable in a temporary directory, times a cold CLI call and repeated warm calls, then checks the first and last lines of a 40,000-line job. The report counts text bytes in the selected excerpt. Transport headers, summaries and model tokens are outside that measurement.

## Release status

**[0.9.0-rc7](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7)** is a release candidate
for Linux, macOS and Windows. Testing on macOS and Windows has used GitHub runners only.
The CLI, MCP extensions and archive format may change before 1.0. Keep important source and results outside the session.

## License and packaging

irippybox uses the [Apache License 2.0](LICENSE). The archive includes the executable, Python SDK, all three agent skills and [dependency notices](THIRD_PARTY_NOTICES.md). It requires a compatible system Python.

After building on Linux with the locked Cargo sources available locally, package and test the archive on the same architecture. Use `arm64` in place of `amd64` on ARM64. These commands run locally and publish nothing.

```sh
python3 scripts/package.py --binary target/release/irippybox --output irippybox_linux_amd64.tar.gz
python3 scripts/verify_release.py irippybox_linux_amd64.tar.gz 0.9.0-rc7
```

The local example above uses the native GNU target. The [release workflow](https://github.com/horus14-wq/irippybox/blob/main/.github/workflows/ci.yml)
builds static musl executables for Linux and native ones for macOS and Windows, and includes the toolchain's notices.
On a Mac, name the archive `irippybox_darwin_arm64.tar.gz` or `irippybox_darwin_amd64.tar.gz` and add
`--rust-docs "$(rustc --print sysroot)/share/doc/rust"` to the first command. When updating Rust, check the musl and
libunwind notices against the new toolchain before packaging.
