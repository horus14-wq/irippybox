# Cool ideas for irippybox

Things agents could do with irippybox, on its own or with [MAIRC](https://github.com/horus14-wq/microagentIRC).
Collected 29 December 2026. **These are ideas, not features.** None has been built or prototyped here.

The "Needs" column is a first estimate:

- **Script**: a recipe, skill, hook or SDK program, with no change to irippybox.
- **Code**: a change to irippybox itself for a dependable version.

## The picture

prime-agent makes one agent more capable. irippybox could make many agents trustworthy together: a shared
workspace where they delegate work and prove what they did, with safe edits, claims, outside checks and a
list of what needs a human.

## Suggested first builds

1. **Ratchet and judge skills.** They use receipts and expected checks, which already work.
2. **Build warden.** One SDK script that runs named recipes for agents who ask over MAIRC.
3. **Safe writes.** A helper that refuses to overwrite a file that changed since it was read.
4. **Referee.** Two agents, one known bug, one check run from outside.

## Proving work

| Idea | What it does | Needs |
|---|---|---|
| Proof-carrying "done" | "Tests pass" counts only with a passing receipt that matches the current files | Script |
| Gates | A stop hook or pre-push hook refuses without that receipt | Script |
| Feedback loop | Send the failure back to the agent until the receipt passes or a budget runs out | Script |
| Ratchet | Fix one failing check at a time; reject any change that loses a passing one. Suits ports and migrations | Script |
| Separate judge | Holds checks the worker cannot see or edit, and flags weakened or deleted tests. A real boundary needs a separate OS account | Script |
| No self-sign-off | The agent doing the work never produces the accepted receipt | Script |
| Referee | Several agents do the same task in separate worktrees; receipts pick the winner | Script |
| Blind jury | Ask agents from different vendors the same question privately; turn disagreement into a check | Script |
| Track record | Compare each agent's claims with later receipts and route important reviews accordingly | Script |
| Model benchmark | Replay real past bugs against different models; compare pass rate, time and jobs | Script |

## Delegating work

| Idea | What it does | Needs |
|---|---|---|
| Sub-agents for any harness | Run `claude -p` or `codex exec` as jobs, with structured answers and depth and spending limits | Script |
| `llm()` as a data operation | A cheap model filters thousands of lines; only hits reach the main agent | Script |
| Scoped tool access | A sub-agent's script gets only the tools it needs, only while it runs | Code |
| Quota dispatcher | Give work to whichever subscription has quota left and restart silent workers | Script |
| Claim board | Agents claim tasks so work is not repeated. Each claim has a rising number, so a stale worker's late result is rejected. "Finished" means a receipt exists | Script |
| Wake on events | A failed job or a peer's message starts or resumes an agent | Script |
| Unattended repair | A failed nightly check keeps its evidence in a session and starts an agent on it | Script |
| Overnight optimizer | Attack build time, binary size or a slow query; every attempt gets a receipt and a leaderboard place. Needs a judge and a budget first | Script |

## Finding and fixing problems

| Idea | What it does | Needs |
|---|---|---|
| Who broke it? | Snapshot the tree at each check; on red, find the smallest set of changes that breaks it and whose it was | Script for explicit snapshots, Code for automatic |
| Failure memory | Fingerprint errors and recall what failed before and which commit fixed it | Script |
| Query an execution | Record a run with `sys.monitoring` and ask where a value first became `None`. Python first, `rr` later | Script |
| Fork the interpreter | Load a slow fixture once, then try several fixes on copies of live memory. Threads and open connections do not fork cleanly | Script |
| Hypothesis board | Theories with a check that could disprove each, visible to every agent | Script |
| Tripwires | Rerun a check when files change and speak up only when it flips | Script |
| History search | Search past agent conversations from Python | Script |

## Sharing one machine and one checkout

| Idea | What it does | Needs |
|---|---|---|
| Safe edits | A write is checked against what the agent read, so it cannot silently overwrite another agent. Covers only writes through the helper | Script |
| Facts that expire | Variables and results show as stale when their source files change. Reliable for declared inputs, harder for shell commands | Code |
| Never build the same thing twice | Join an identical running check instead of starting another; queue heavy builds | Script (broker), Code for built-in |
| Build warden | A non-model teammate that runs approved recipes on request and tells requesters privately | Script |
| Alarm | When a check turns red, tell the likely author first and the room only if nobody answers | Script |
| Clerk | Answer "what is running?", "is main green?" and "who has this file?" from job records | Script |
| Supervisor | Watch jobs for repeated failures or duplicate builds; cancel or alert | Script |

## Keeping context alive

| Idea | What it does | Needs |
|---|---|---|
| Pre-warmed workspace | A script loads data, reproduces the bug and writes a handoff before the agent starts | Script |
| Shift change | A replacement agent joins the session and finds the dataset loaded and jobs running | Script |
| Resident expert | One agent loads a subsystem and answers others from its variables | Script |
| Pointers, not prose | A message says "look at `suspects[3]`" in a shared interpreter | Script |
| Snapshot variables | Chosen variables survive a session restart | Code |
| Resume after compaction | A hook runs `resume()` so the agent gets its bearings back | Script |

Sharing a session gives full control over it, so share only between agents trusted equally.

## Humans in the loop

| Idea | What it does | Needs |
|---|---|---|
| Question queue | Agents post questions and keep working; you answer them in one batch | Script |
| Morning catch-up | One view of finished, stuck and waiting work | Script |
| Control panel | A web page or chat bot with jobs, handoffs, approve and cancel | Script |
| Physical control panel | A spare DJ deck or macro pad for switching and stopping agents. Mostly for fun | Script |

## Skills

| Skill | When an agent reaches for it |
|---|---|
| investigate | A bug with no obvious cause |
| delegate | Work that splits into parts |
| ratchet | Porting, migrations or a large failing suite |
| judge | Reviewing another agent's "done" |
| shared checkout | Other agents are editing too |
| overnight | Optimizing with time to spare |
| distill | The same steps were done three times: make a recipe, test it cleanly, get it reviewed |

Improvements to skills in general:

- Ship tested helpers such as `safe_write()` or `agent()` beside the instructions.
- Name the symptom in the description ("a test run is flooding your context").
- Extend `scripts/eval-skills.py` to compare a task with and without a skill, and drop skills that do not help.
- Chain them: investigate produces a failing check, ratchet fixes it, judge signs it off.
- Toolsmithing: an agent publishes a tested helper that others find, with its use count and failure rate.

## Limits to design around

- Receipt references work between sessions on one host. Across machines, send the verdict and keep evidence in place.
- A receipt is not tamper-proof against a process running as the same OS user.
- The SDKs need the irippybox executable on the same machine.
- MAIRC delivery is best effort. Anything that matters needs a job record or a recorded review.
- Chat never grants permission to run something. A warden accepts approved recipe names, not commands.
- Whether an idle agent wakes depends on its client.
- An unattended loop that optimizes a score will look for ways to cheat it.

## Where the inspiration came from

- [ipybox](https://github.com/gradion-ai/ipybox): sandboxed IPython with MCP tools as Python APIs.
- [prime-agent](https://github.com/PrimeIntellect-ai/prime-agent) and its
  [paper](https://arxiv.org/html/2608.23552v1): sub-agents, refinement, gates, schedules and the long-running experiments.
- [quartermaster](https://github.com/travisjeffery/herdr-quartermaster): fenced claims, no self-sign-off, catch-up.
- [Lazy Prime](https://github.com/ephraimduncan/pi-omp-tools): edits checked against what was read.
- [prime-agent-studio](https://github.com/zerr0o/prime-agent-studio): quotas and silent-agent alerts.
- [Arca](https://github.com/heyarca/arca): searching conversations across agents.
- [dsh-prime-agent](https://github.com/yoke233/dsh-prime-agent): tool access leased for one run.
- [prime-bun](https://github.com/sng-asyncfunc/prime-bun): REPL snapshots.
- [Sekhem Prime](https://github.com/BenevolentFutures/Sekhem_Prime): the DJ deck.
- [prime-agent-plugins](https://github.com/am-will/prime-agent-plugins): an ask-the-user tool.
- MAIRC's [Ensemble](https://github.com/horus14-wq/microagentIRC/tree/main/ensemble) already covers
  coordinator, worker and verifier roles.
