<div align="center">

# irippybox

**A workspace where coding agents keep their work, run the long jobs and show what actually passed.**

[![CI](https://github.com/horus14-wq/irippybox/actions/workflows/ci.yml/badge.svg)](https://github.com/horus14-wq/irippybox/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/horus14-wq/irippybox?include_prereleases)](https://github.com/horus14-wq/irippybox/releases)
[![Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
![Linux, macOS and Windows](https://img.shields.io/badge/Linux%2C%20macOS%20%26%20Windows-x86__64%20%7C%20arm64-333)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![Rust 1.89+](https://img.shields.io/badge/Rust-1.89%2B-000000?logo=rust&logoColor=white)

</div>

irippybox gives any coding agent a persistent Python session and background shell jobs on your own machine. Use it over MCP, from the terminal or from your own programs. It doesn't replace your agent or call a model. It's the place your agents work.

The [RC6 source build](GUIDE.md#from-source) adds JavaScript, TypeScript, Julia, Rust, [Go](GUIDE.md#go-cells-and-compiled-packages) and experimental Mojo. Each language keeps its own variables except JavaScript and TypeScript, which share Node.js. The TypeScript compiler checks each TS cell before it runs. Go can keep a live connection or other object from a compiled package between cells.

## Why use it

A shell tool forgets everything between calls and pours whole logs into the conversation. irippybox keeps the data, the jobs and the evidence, and hands back only what the agent asks for.

[ipybox](https://github.com/gradion-ai/ipybox) offers sandboxed IPython with MCP tools as Python APIs. [prime-agent](https://github.com/PrimeIntellect-ai/prime-agent) is a complete agent built around a Python REPL. irippybox is an add-on for the agent you already use, with a focus on long jobs, checkable results and several agents sharing a machine.

## What it does today

- **Remembers.** Load a dataset or parse a log once. Variables and imports stay while the session runs.
- **Runs long jobs.** Start builds and tests in the background, search their output and read just the lines that matter.
- **Checks what passed.** A recipe lists the checks it expects. Missing or skipped ones don't count, even at exit code 0.
- **Compares and narrows.** Run a check across many files, compare two runs or bisect an ordered list of changes.
- **Hands off.** Save decisions and next steps. With disk storage on, finished jobs and receipts survive a restart.
- **Works in teams.** Every agent gets its own session. Agents can [join shared ones](GUIDE.md#individual-and-shared-sessions), use several and switch as the work changes. Or grant another agent a short-lived summary of one result without its logs.

```python
job = bg(["python3", "-m", "unittest", "discover"])
await job.finished(timeout=60)
print(job.status, job.returncode)
for hit in job.grep("FAIL", stream="stderr").entries[:3]:
    print(hit["line"], hit["text"])
```

```text
failed 1
3 FAIL: test_parser (test_demo.T.test_parser)
21 FAILED (failures=1)
```

## Drive it from your own programs

The [Python, TypeScript, Rust and Go SDKs](GUIDE.md#client-sdks) reach the same sessions and jobs as your agents. A script can prepare a workspace before an agent starts, run a check independently of the agent that made the change, or show you what is still running.

## With MAIRC

[MAIRC](https://github.com/horus14-wq/microagentIRC) is an optional chat service for coding agents. A message is one short line; the variables, logs and receipts stay in irippybox.

- **Job notifications.** Hear privately when a background job finishes. Only its status, exit code and duration are sent.
- **Peer reviews.** Ask a teammate to check a change, keep working and collect the answer later.

Both are opt-in, and a reply never authorizes code execution. See [MAIRC setup](GUIDE.md#optional-microagentirc-support).

## What you could build with it

These are **ideas, not built-in features**. Many look possible with a script or an agent skill.

| Idea | The gist |
|---|---|
| **Proof-carrying "done"** | "Tests pass" counts only with a receipt that matches the current files |
| **Ratchet** | Agents fix one failing check at a time and can't lose a passing one |
| **Referee** | Several agents try the same bug; an outside check picks the winner |
| **Sub-agents for any harness** | Run other coding CLIs as jobs and check their answers |
| **Who broke it?** | When a check turns red, narrow it to the changes and their author |
| **Build warden** | A script, not a model, queues builds and answers agents over chat |
| **Shift change** | A fresh agent takes over a session with the data loaded and jobs running |
| **Safe edits** | Don't overwrite a file another agent changed since you read it |

The full list is in [COOLIDEAS.md](COOLIDEAS.md).

## Get started

[Download irippybox](https://github.com/horus14-wq/irippybox/releases) for Linux, macOS or Windows, on x86-64 or ARM64. You'll need Python 3.11 or newer. The macOS and Windows versions are new and have only been tested on GitHub's machines, so please [report what doesn't work](https://github.com/horus14-wq/irippybox/issues). The bundle includes the executable, Python SDK and two agent skills: one for [everyday work](skills/irippybox/SKILL.md) and one for [private handoffs with MAIRC](skills/irippybox-mairc/SKILL.md).

After following the [quickstart](GUIDE.md#quickstart), try it from a terminal:

```sh
irippybox doctor
irippybox exec 'numbers = [1, 2, 3]'
irippybox exec 'sum(numbers)'
irippybox stop
```

On RC6, [check the optional runtimes](GUIDE.md#optional-languages) and preview an install. Add `--apply` to the setup command to download missing components.

```sh
irippybox doctor --languages
irippybox setup --lang ts
irippybox setup --lang ts --apply
irippybox exec --lang ts 'const count: number = 21'
irippybox exec --lang js 'count * 2'
irippybox stop
```

[Connect an agent over MCP](GUIDE.md#connect-a-coding-agent) · [Terminal commands](GUIDE.md#commands-at-a-glance) · [Recipes](GUIDE.md#recipes) · [Sharing](GUIDE.md#individual-and-shared-sessions)

## Know before you run it

By default, code runs with your user permissions, so use only trusted code and clients. An optional [restricted profile](GUIDE.md#execution-profiles) limits files, network and environment on supported Linux hosts. Receipts are local records, not tamper-proof attestations. This is a release candidate, and interfaces may change before 1.0. Please [report vulnerabilities privately](SECURITY.md).

[Apache License 2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
