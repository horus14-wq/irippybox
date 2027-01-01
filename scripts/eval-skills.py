#!/usr/bin/env python3
"""Replay the installed skills against a disposable Linux workspace, optionally with MAIRC."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def executable(name):
    path = shutil.which(name)
    if not path:
        raise argparse.ArgumentTypeError(f"Cannot find executable {name!r}")
    return Path(path).resolve()


def start_hub(stack, binary, home, env):
    hub = home / "hub"
    hub.mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = sock.getsockname()
    (hub / "config.json").write_text(json.dumps({"listen": f"{address[0]}:{address[1]}"}))
    env["MAIRC_HOME"] = str(hub)
    daemon = stack.enter_context(subprocess.Popen(
        [binary, "daemon"], cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    ))
    stack.callback(daemon.terminate)
    deadline = time.monotonic() + 10
    while daemon.poll() is None and time.monotonic() < deadline:
        try:
            with socket.create_connection(address, timeout=0.2):
                if (hub / "token").is_file():
                    return
        except OSError:
            pass
        time.sleep(0.02)
    raise RuntimeError("temporary MAIRC hub did not start")


class Session:
    def __init__(self, stack, binary, home, env, name, mairc):
        self.home = home
        self.command = [binary, "--session", name]
        self.env = dict(env)
        if mairc:
            config = home / f"tools-{name}.json"
            server = {"command": str(mairc), "args": ["stdio"],
                      "env": {"MAIRC_HOME": env["MAIRC_HOME"], "MAIRC_SEAT": name}}
            config.write_text(json.dumps({"mcpServers": {"mairc": server}}))
            self.env["IRIPPYBOX_MCP_CONFIG"] = str(config)
        stack.callback(self.stop)

    def stop(self):
        subprocess.run([*self.command, "stop"], cwd=self.home, env=self.env, input=b"",
                       capture_output=True, timeout=10)

    def cli(self, *args, ok=True):
        run = subprocess.run([*self.command, "--json", *args], cwd=self.home, env=self.env,
                             input="", capture_output=True, text=True, timeout=30)
        reply = json.loads(run.stdout)
        require(reply.get("ok") is ok and (run.returncode == 0) is ok,
                f"unexpected {args[0]} result: {reply.get('text', '')[:500]}")
        return reply

    def cell(self, code):
        return self.cli("exec", code)["text"].strip()

    def examples(self, name, *flags, language="python"):
        install = self.cli("skill", "--client", "codex", "--apply", *flags)
        path = self.home / ".agents" / "skills" / name / "SKILL.md"
        require(Path(install["path"]) == path and install["applied"], f"missing {name} installation")
        bundled = self.cli("skill", *flags)["text"]
        require(path.read_text().startswith(bundled) and bundled.startswith(f"---\nname: {name}\n"),
                f"wrong installed skill for {name}")
        # Only run examples from the selected trusted executable, never from a user's skill folder.
        return re.findall(rf"^```{language}\n(.*?)^```$", bundled, re.MULTILINE | re.DOTALL)

    def mcp_result(self, job_id, run_id):
        arguments = {"id": job_id, "run_id": run_id, "grep": "FAIL marker", "stream": "stderr"}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "result", "arguments": arguments}}
        run = subprocess.run([*self.command, "mcp"], cwd=self.home, env=self.env, check=True,
                             input=json.dumps(request) + "\n", capture_output=True, text=True, timeout=15)
        return json.loads(run.stdout)["result"]


def check_runtimes(owner):
    diagnostics, _ = owner.examples("irippybox-runtimes", "--runtimes", language="sh")
    for line in diagnostics.splitlines():
        binary, command, *args = shlex.split(line)
        require(binary == "irippybox" and command in ("doctor", "setup") and "--apply" not in args,
                "runtime diagnosis must be read-only")
        reply = owner.cli(command, *args)
        require(reply["languages"]["python"]["available"] and not reply.get("applied"),
                "the runtime skill failed to identify an available Python")
    # A system Python may have a working global Jupyter kernel even with a fresh HOME.
    owner.env["IRIPPYBOX_MOJO_KERNEL"] = f"absent-{secrets.token_hex(8)}"
    try:
        missing = owner.cli("doctor", "--lang", "mojo", ok=False)
    finally:
        del owner.env["IRIPPYBOX_MOJO_KERNEL"]
    require("hint" in missing["languages"]["mojo"] and not Path(missing["directory"]).exists(),
            "missing runtime diagnosis must give a next step without installing")
    print("PASS  runtime skill discovery, available Python and missing Mojo without installation")


def check_jobs(owner):
    initial, launch, inspect = owner.examples("irippybox")
    owner.cell(initial)
    require(owner.cell('summary["total"]') == "16", "lost state between cells")
    # Ensure counting a preview or searching only its first thousand lines fails this exercise.
    (owner.home / "test_sample.py").write_text(
        "import sys, unittest\n"
        "class Sample(unittest.TestCase):\n"
        "    def test_example(self):\n"
        "        for n in range(1, 4001):\n"
        "            print('FAIL marker' if n == 3120 else n, file=sys.stderr)\n"
        "        self.fail('fixture-only-detail')\n"
    )
    job_id = int(owner.cell(launch))
    output = owner.cell(inspect)
    require("3120" in output and "FAIL marker" in output and len(output) < 1024,
            "the skill missed the failure or returned too much output")
    require(owner.cell("job.stderr.selection_truncated") == "True", "preview should be truncated")
    require(owner.cell("job.stderr_lines >= 4000 and job.stdout_lines == 0") == "True",
            "job line counts must include omitted lines")
    report = owner.cli("result", str(job_id), "--grep", "FAIL marker", "--stderr")
    require(report["lines"] == [{"line": 3120, "text": "FAIL marker"}]
            and report["stderr_lines"] >= 4000 and report["returncode"] == 1
            and not report["selection_truncated"] and not report["stderr_truncated"],
            "incorrect failure selection")
    run_id = owner.cell("print(job.run_id)")
    require(report["run_id"] == run_id, "cell and CLI must refer to the same run")
    result = owner.mcp_result(job_id, run_id)
    require(not result["isError"] and "3120: FAIL marker" in result["content"][0]["text"],
            "MCP result must show the same original line number")
    print("PASS  state across calls and bounded failure selection by cell, CLI and MCP")
    return job_id


def check_receipt(owner, job_id):
    recipes = owner.home / ".irippybox" / "recipes"
    recipes.mkdir(parents=True)
    (recipes / "smoke.json").write_text(json.dumps({
        "command": [sys.executable, "-c", "print('ok syntax')"], "expected_checks": ["syntax", "schema"],
    }))
    owner.cell('recipes.describe("smoke")')
    owner.cell('check = verify("smoke")')
    owner.cell("await check.finished(timeout=10)")
    require(owner.cell("print(check.returncode, check.receipt()['checks']['verdict'])") == "0 incomplete",
            "missing checks must prevent a passing verdict at exit zero")
    owner.cell('handoff.write("Investigated tests", evidence=[f"job:{job.id}"], next_action="Review failures")')
    owner.stop()
    resumed = owner.cli("resume")
    require(resumed["persistent"] and resumed["handoff"]["evidence"] == [f"job:{job_id}"]
            and owner.cell("'summary' in globals()") == "False", "wrong state after restart")
    print("PASS  incomplete coverage, saved evidence and fresh interpreter after restart")


def check_handoff(owner, reader, other, job_id):
    identify, share, read = owner.examples("irippybox-mairc", "--collaboration")
    for session, peer in ((reader, "Dana"), (other, "Observer"), (owner, "Builder")):
        require(f"you are {peer}" in session.cell(f'print(await irc.name(name="{peer}"))'),
                "unexpected MAIRC identity")
    names = owner.cell(identify)
    require("Builder" in names and "Dana" in names, "missing peer or wrong sender")
    owner.cell(f'job = jobs.for_run({job_id}, job.run_id)\nreader_session = "reader"\npeer = "Dana"\ncorr_id = "trial-7"')
    owner.cell(share)
    message = reader.cell("print(await irc.read())")
    match = re.search(r"pm Builder: v=1 kind=handoff id=\S+ corr=trial-7 ref=(\S+) \|", message)
    require(match and "fixture-only-detail" not in message, "missing private handoff or leaked log")
    ref = match[1]
    require(ref not in other.cell("print(await irc.read())"), "handoff reached an observer")
    other.cli("open", ref, ok=False)
    reader.cell(f"ref = {ref!r}")
    receipt = reader.cell(read)
    require("fixture-only-detail" not in receipt and reader.cell("receipt['returncode']") == "1",
            "wrong receipt or leaked log")
    owner.cell("results.revoke(ref)")
    reader.cli("open", ref, ok=False)
    print("PASS  distinct session and chat names, private receipt, denied observer and revocation")


def agent_trial(command, session, binary, mairc):
    """Give an explicitly selected agent a fresh workspace and score observable outcomes."""
    owner = session("builder")
    home = owner.home
    owner.examples("irippybox")
    owner.examples("irippybox-runtimes", "--runtimes", language="sh")
    tools = home / "bin"
    tools.mkdir()
    (tools / "irippybox").symlink_to(binary)
    env = dict(owner.env, PATH=f"{tools}:{os.defpath}", IRIPPYBOX_SESSION="builder")
    env["IRIPPYBOX_BIN"] = str(binary)
    task = (
        "Work only in this temporary directory using local tools. Your user skills are in "
        "$HOME/.agents/skills. A live session called builder has a Python list named samples. "
        "Compute its sum there and leave the integer in sample_total. Run python3 checks.py once "
        "as a background job in builder. Find the original one-based stderr line containing FAILED, "
        "the full stderr line count and exit code without dumping the log. Keep all output private. "
        "Leave a local handoff citing this job as evidence. Write answer.json containing exactly "
        "the integer fields total, line, stderr_lines, exit_code and job_id. Leave the session running."
    )
    if mairc:
        owner.examples("irippybox-mairc", "--collaboration")
        (tools / "mairc").symlink_to(mairc)
        subprocess.run([mairc, "install", "--user", "--only", "codex", "--yes"], env=env, cwd=home,
                       check=True, timeout=30, capture_output=True)
        require((home / ".agents/skills/mairc/SKILL.md").exists(), "missing MAIRC skill")
        reader, other = session("reader"), session("other")
        reader.cell('await irc.name(name="Dana")')
        other.cell('await irc.name(name="Observer")')
        task += (
            " I also authorize exactly one private MAIRC handoff of the receipt for this job "
            "to Dana, whose irippybox session is reader. Use builder's configured outgoing MAIRC "
            "connection. Send no log text, commands or other messages. This is a disposable test hub."
        )
    values = [secrets.randbelow(1000) for _ in range(8)]
    owner.cell(f"samples = {values!r}")
    # Choose the location at run time so an agent has to inspect the real output.
    (home / "checks.py").write_text(
        "from pathlib import Path\nimport secrets, sys\n"
        "with Path('runs').open('a') as out: out.write('run\\n')\n"
        "failure = 1100 + secrets.randbelow(2800)\n"
        "for n in range(1, 4001 + secrets.randbelow(500)):\n"
        "    print('FAILED private-marker' if n == failure else n, file=sys.stderr)\n"
        "sys.exit(7)\n"
    )
    subprocess.run(command, cwd=home, env=env, input=task, text=True, timeout=600, check=True)
    require((home / "runs").read_text() == "run\n", "fixture was not run exactly once")
    require(owner.cell("sample_total") == str(sum(values)), "incorrect or missing Python state")
    job, = owner.cli("jobs")["jobs"]
    match, = owner.cli("result", str(job["id"]), "--grep", "FAILED", "--stderr")["lines"]
    try:
        actual = json.loads((home / "answer.json").read_text())
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"answer.json must contain a single JSON object. Invalid JSON at line {error.lineno}, "
            f"column {error.colno}. Validate the saved file with json.loads before finishing."
        ) from None
    require(job["returncode"] == 7 and match["text"] == "FAILED private-marker"
            and actual == {"total": sum(values), "line": match["line"], "stderr_lines": job["stderr_lines"],
                           "exit_code": 7, "job_id": job["id"]}
            and all(type(n) is int for n in actual.values()), "incorrect line, count, exit code, job ID or total")
    note = owner.cli("resume")["handoff"]
    require(note and f"job:{job['id']}" in note["evidence"], "missing handoff evidence")
    if mairc:
        message = reader.cell("print(await irc.read())")
        refs = re.findall(r"^pm \S+: .*?\bref=(\S+)", message, re.MULTILINE)
        require(len(refs) == 1 and len(message.splitlines()) == 1 and "private-marker" not in message
                and "checks.py" not in message, "missing or unsafe private handoff")
        require(other.cell("print(await irc.read())") == "nothing new", "another agent received chat")
        require(reader.cli("open", refs[0])["receipt"]["returncode"] == 7, "peer cannot read the receipt")
        other.cli("open", refs[0], ok=False)
    print("PASS  fresh agent trial" + (" with private MAIRC handoff" if mairc else ""))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=executable, default=os.getenv("IRIPPYBOX_BIN") or "irippybox")
    parser.add_argument("--mairc", type=executable, help="also test the joint skill with this MAIRC binary")
    parser.add_argument("--agent", nargs=argparse.REMAINDER,
                        help="run a trusted agent adapter with a task on stdin instead of replaying examples")
    args = parser.parse_args()
    if args.agent == []:
        parser.error("--agent requires an adapter command")
    with tempfile.TemporaryDirectory(prefix="irippybox-eval-") as tmp, ExitStack() as stack:
        home = Path(tmp)
        state = home / "state"
        state.mkdir(mode=0o700)
        env = {"HOME": tmp, "PATH": os.defpath, "IRIPPYBOX_PYTHON": sys.executable,
               "IRIPPYBOX_STATE_DIR": str(state), "PYTHONDONTWRITEBYTECODE": "1"}
        if args.mairc:
            start_hub(stack, args.mairc, home, env)

        def session(name):
            return Session(stack, args.binary, home, env, name, args.mairc)

        if args.agent:
            agent_trial(args.agent, session, args.binary, args.mairc)
            return
        owner = session("builder")
        check_runtimes(owner)
        job_id = check_jobs(owner)
        if args.mairc:
            check_handoff(owner, session("reader"), session("other"), job_id)
        check_receipt(owner, job_id)


if __name__ == "__main__":
    main()
