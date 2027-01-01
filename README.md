<div align="center">

# irippybox

**Persistent, multi-language workspaces for coding agents.**

[![CI](https://github.com/horus14-wq/irippybox/actions/workflows/ci.yml/badge.svg)](https://github.com/horus14-wq/irippybox/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/horus14-wq/irippybox?include_prereleases)](https://github.com/horus14-wq/irippybox/releases)
[![Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

[Quickstart](#quickstart) · [Languages](#languages) · [Connect an agent](GUIDE.md#connect-a-coding-agent) · [User guide](GUIDE.md)

</div>

Run code on your machine, keep variables between calls and let long jobs run in the background.
Your agent can search a build log and bring just the relevant lines into the conversation.
Connect your existing agent over [MCP](GUIDE.md#connect-a-coding-agent), use the terminal or
write a script with one of [four client SDKs](GUIDE.md#client-sdks).

**[Download RC7](https://github.com/horus14-wq/irippybox/releases/tag/v0.9.0-rc7)** for Linux, macOS or Windows.
Start with Python. [Add JavaScript, TypeScript, Julia, Rust, Go or experimental Mojo](GUIDE.md#check-and-install-runtimes)
as you need them.

For example, an agent can start a test suite, work on something else and come back to the
same `tests` object. Here it finds a failing test and pulls one line from the traceback.

```console
$ irippybox exec 'tests = bg("python3 -m unittest")'
Started session 'default' with a fresh Python
$ irippybox exec 'await tests.finished(timeout=60)'
<Job 1: failed>
$ irippybox exec 'print(tests.failures)'
FAIL: test_empty_input (test_parser.ParserTests.test_empty_input)
FAILED (failures=1)
$ irippybox result 1 --stderr --grep AssertionError
AssertionError: None != []
```

## Quickstart

You'll need **Python 3.11+**. Code runs with your user permissions by default.
[Verify and unpack the archive](GUIDE.md#quickstart) for your machine (x86-64 or ARM64),
then add its `bin` directory to your `PATH`. See the [PowerShell instructions](GUIDE.md#on-windows)
for Windows or [build from source](GUIDE.md#from-source) with Rust 1.89+.

Try this in a fresh directory. The second `exec` reads the list from the first and returns `[602]`.
`stop` ends the session and clears its variables.

```sh
irippybox doctor
irippybox exec 'latency_ms = [84, 91, 602, 78]'
irippybox exec '[ms for ms in latency_ms if ms > 100]'
irippybox stop
```

**Connect an agent.** Preview the MCP configuration with `irippybox install --client codex`
or `irippybox install --client claude`. If the paths look right, repeat with `--apply` and
reload the client. See [other clients and uninstall instructions](GUIDE.md#connect-a-coding-agent).

## Languages

Use `irippybox exec --lang NAME` to choose a language for each call. Python is
the default. Each runtime starts on first use and keeps its variables while the session runs.
JavaScript and TypeScript share one Node.js runtime. Other languages have separate variables
and can exchange data through files.

| `--lang` | Language and runtime |
|---|---|
| `python` | **Python** 3.11+ with `bg()` and `jobs()` helpers |
| `js` | **JavaScript** on Node.js 22.13+ with top-level `await` |
| `ts` | **TypeScript** on Node.js with strict type checking before each cell runs |
| `julia` | **Julia** via IJulia without a notebook server |
| `rust` | **Rust** via Evcxr with Cargo and rustc |
| `go` | **Go** via iXGo (Go 1.26+ for setup) with [module imports and compiled Cgo packages](GUIDE.md#go-cells-and-compiled-packages) |
| `mojo` | **Mojo 1.3** (experimental) via mojokernel on Linux x86-64 and Apple silicon |

Run `irippybox doctor --languages` to check availability. Install only the runtimes you need.
Here TypeScript creates a typed list and JavaScript joins its entries into `'parser, auth'`.

```sh
irippybox setup --lang ts            # Preview the install
irippybox setup --lang ts --apply    # Install missing components
irippybox exec --lang ts 'const failed: string[] = ["parser", "auth"]'
irippybox exec --lang js 'failed.join(", ")'
irippybox stop
```

Already using Mojo? Version 0.26.1.0 can corrupt strings between cells.
Run `irippybox setup --lang mojo --upgrade` to [preview an upgrade](GUIDE.md#upgrade-or-restore-mojo).

[Runtime setup and requirements](GUIDE.md#check-and-install-runtimes) · [Examples and interrupts](GUIDE.md#optional-languages) · [Startup and warm cell timings](https://github.com/horus14-wq/irippybox/blob/main/benchmarks/README.md)

## Background jobs and verification

- **Search logs.** Start a [shell job](GUIDE.md#shell-jobs) with `irippybox bg "cargo test"`. Use the returned job ID with `irippybox result` to search, tail or read a range of lines.
- **Verify results.** A [verification recipe](GUIDE.md#verify-a-change) lists expected checks. A missing or skipped check prevents a passing verdict, even at exit code 0. Inspect the receipt with `irippybox receipt JOB_ID`.
- **Compare runs.** Use [recipes](GUIDE.md#recipes) to check many files, compare results or bisect an ordered list of inputs.
- **Pick up later.** [Optional disk storage](GUIDE.md#keep-job-results-across-restarts) keeps finished jobs and receipts across restarts. Live variables end with the session.

## Working with other agents

Each MCP agent starts in its own session by default. Use a [shared session](GUIDE.md#individual-and-shared-sessions)
whenever collaborators need the same live variables or jobs. One agent can load a dataset
for another to analyze, or several agents can follow a single build.

Pick a session name and use the same working directory. For example, ask each agent to
“join the irippybox session `team`”. From a terminal, `irippybox --session team jobs`
lists that session's jobs. Everyone who joins can read the data and run code.

You can also grant another session temporary access to a receipt summary without sharing the logs.
Record the next step with `irippybox handoff` and read it with `irippybox resume`.

## SDKs and integrations

- The [Python, TypeScript, Rust and Go SDKs](GUIDE.md#client-sdks) let a script prepare a session, run a check or inspect a job alongside an agent. Run `irippybox sdk` to find matching clients.
- [MAIRC](GUIDE.md#optional-microagentirc-support) adds opt-in job notifications and peer reviews. Chat replies never authorize execution.
- The bundle includes skills for [everyday use](skills/irippybox/SKILL.md), [runtime setup and troubleshooting](skills/irippybox-runtimes/SKILL.md) and [MAIRC collaboration](skills/irippybox-mairc/SKILL.md).

## Security and release status

**Run only trusted code and connect only trusted clients.** The [restricted profile](GUIDE.md#execution-profiles)
limits file, network and environment access for Python and shell jobs on supported Linux hosts.
Optional languages require developer mode. Receipts are local records and can be modified.
[Report vulnerabilities privately](SECURITY.md).

Interfaces may change before 1.0. So far, macOS and Windows testing has used GitHub runners only.
Please [report issues](https://github.com/horus14-wq/irippybox/issues) from your own machine.

## Credits

Thanks to the [ipybox](https://github.com/gradion-ai/ipybox) team for showing how to combine
Python, shell commands and MCP tools. [Prime Agent](https://github.com/PrimeIntellect-ai/prime-agent)
informed our approach to persistent interpreters and cancellation.

The optional runtimes use [Node.js](https://github.com/nodejs/node), [TypeScript](https://github.com/microsoft/TypeScript),
[IJulia](https://github.com/JuliaLang/IJulia.jl), [Evcxr](https://github.com/evcxr/evcxr),
[iXGo](https://github.com/goplus/ixgo) and [mojokernel](https://github.com/AnswerDotAI/mojokernel).
See [third-party notices](THIRD_PARTY_NOTICES.md) for dependencies and
[project ideas](COOLIDEAS.md#where-the-inspiration-came-from) for more sources of inspiration.

[Apache License 2.0](LICENSE)
