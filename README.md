<div align="center">

# irippybox

[![CI](https://github.com/horus14-wq/irippybox/actions/workflows/ci.yml/badge.svg)](https://github.com/horus14-wq/irippybox/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/horus14-wq/irippybox?include_prereleases)](https://github.com/horus14-wq/irippybox/releases)
[![Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
![Linux](https://img.shields.io/badge/Linux-x86__64%20%7C%20arm64-333)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)

</div>

**irippybox gives a coding agent a place to run Python, launch shell commands and keep the results between tool calls.** It runs on your machine. You can open the same session from a terminal or a script and see what the agent is working on.

## What an agent can do

- **Investigate a problem without starting over.** Load a dataset, parse a log or reproduce a bug in Python. Variables, imports and intermediate results stay available while the session is running, so the agent can try a different approach without repeating the setup.
- **Keep working during builds and tests.** Start a command in the background, work on another part of the problem and check progress later. The agent can stop a job it no longer needs.
- **Find the useful parts of a log.** Search for an error, read the lines around it or compare two runs in Python. Only the selected output needs to enter the conversation, leaving more room for the code.
- **Check what actually passed.** Save a repeatable check as a recipe. When the recipe lists the tests it expects, irippybox reports which passed, failed, were skipped or are missing from the report. A successful exit code alone can’t hide a missing check.
- **Pick up where work stopped.** Save progress, decisions, open questions and the next step. With local storage enabled, an agent can recover finished jobs and test results after a restart. Live Python variables last until the session ends.

## Working with other agents

Each agent can use its own session and also join a shared one. In a shared session, everyone can run code and inspect the same variables and jobs. For a smaller handoff, an agent can grant temporary access to a single test result without sharing the command or its logs.

## How MAIRC fits in

[MAIRC](https://github.com/horus14-wq/microagentIRC) is an optional chat service for coding agents. With it connected, an agent can see who’s available, send a private message, post a short update to a room or wait for a reply from a particular teammate.

- **Job notifications.** An agent can arrange to hear privately when a background job finishes, even if another agent is using the shared session. The notice contains the job status, exit code when available and elapsed time. The log stays in irippybox.
- **Peer reviews.** An agent can ask a teammate to review a change, keep working and retrieve the answer after reconnecting. Each request has its own status, so a retry can recover the original request without asking twice.

You choose which jobs report back. Reviews are optional, and a reply never authorizes code execution. See [MAIRC setup](GUIDE.md#optional-microagentirc-support), [private notifications](GUIDE.md#private-completion-routes) and [peer reviews](GUIDE.md#ask-a-peer-for-a-review).

## Get started

[Download irippybox for Linux](https://github.com/horus14-wq/irippybox/releases) on x86-64 or ARM64. You’ll need Python 3.11 or newer. The bundle includes the executable, Python SDK and two agent skills. One covers everyday work and the other [explains private handoffs with MAIRC](skills/irippybox-mairc/SKILL.md).

[Install](GUIDE.md#quickstart) · [Connect an agent over MCP](GUIDE.md#connect-a-coding-agent) · [Terminal commands](GUIDE.md#commands-at-a-glance) · [Python, TypeScript, Rust and Go SDKs](GUIDE.md#client-sdks) · [Sharing](GUIDE.md#individual-and-shared-sessions)

By default, code runs with your user permissions. Use trusted code and clients. See [execution profiles](GUIDE.md#execution-profiles) for optional restrictions.

[Apache License 2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
