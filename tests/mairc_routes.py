"""Exercise private delivery against a real, temporary MAIRC hub.

Set MAIRC_BIN and IRIPPYBOX_BIN to the two executables and put the matching
MAIRC sdk/python/src on PYTHONPATH. Run python3 -B tests/mairc_routes.py.
No installed daemon, credential or workspace is used.
"""

import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib.request import urlopen

from mairc import Mairc, MaircNoticeError


class PrivateRoutes(unittest.TestCase):
    def setUp(self):
        self.mairc = Path(os.environ["MAIRC_BIN"]).resolve(strict=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mairc-routes-")))
        self.hub = self.root / "hub"
        self.worker = self.root / "worker"
        self.hub.mkdir(mode=0o700)
        self.worker.mkdir(mode=0o700)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            address = "127.0.0.1:" + str(probe.getsockname()[1])
        self.url = "http://" + address
        for home in (self.hub, self.worker):
            (home / "config.json").write_text(json.dumps({"listen": address, "private_cooldown_s": 0}))
        self.hub_env = {"HOME": str(self.hub), "MAIRC_HOME": str(self.hub), "PATH": os.environ["PATH"]}
        self.env = {
            "HOME": str(self.worker), "MAIRC_HOME": str(self.worker), "PATH": os.environ["PATH"],
            "IRIPPYBOX_STATE_DIR": str(self.root / "state"), "IRIPPYBOX_MAIRC": str(self.mairc),
        }
        (self.root / "state").mkdir(mode=0o700)
        policy = {
            "version": 1,
            "roles": {
                "report": {"rooms": [], "send": "none", "notices": True},
                "watch": {"rooms": [], "send": "none"},
            },
            "machines": {"east": "report", "west": "report", "viewer": "watch"},
        }
        (self.hub / "policy.json").write_text(json.dumps(policy))
        self.start_hub()
        self.tokens = {}
        for machine in policy["machines"]:
            issued = subprocess.run(
                [self.mairc, "token", "add", machine], env=self.hub_env, cwd=self.hub,
                capture_output=True, text=True, check=True, timeout=5,
            )
            self.tokens[machine] = issued.stdout.splitlines()[1]

    def start_hub(self):
        self.daemon = subprocess.Popen(
            [self.mairc, "daemon"], env=self.hub_env, cwd=self.hub,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self.stop_hub)
        deadline = time.monotonic() + 5
        while self.daemon.poll() is None and time.monotonic() < deadline:
            try:
                with urlopen(self.url + "/healthz", timeout=0.2) as response:
                    if response.read() == b"ok" and (self.hub / "token").exists():
                        return
            except OSError:
                pass
            time.sleep(0.02)
        self.fail("isolated MAIRC hub failed to start")

    def stop_hub(self):
        if self.daemon.poll() is None:
            self.daemon.terminate()
            self.daemon.wait(timeout=5)

    def inbox(self, machine, key=None):
        owner = Mairc(url=self.url, seat=f"@{machine}/env:host", token=self.tokens[machine],
                      as_agent=False, home=self.hub, env=self.hub_env)
        owner.name(machine)
        return owner.notice_inbox(key)

    def test_grant_only_producer_and_policy(self):
        with self.assertRaises(MaircNoticeError) as denied:
            self.inbox("viewer").register("test")
        self.assertEqual(denied.exception.status, 403)
        inbox = self.inbox("east")
        producer = inbox.register("test")
        for args, code in [
            (["--check"], 0),
            (["--status", "completed", "--update", "end", "job completed"], 0),
            (["--status", "completed", "--update", "end", "job completed"], 0),
            (["--status", "failed", "--update", "end", "changed result"], 4),
        ]:
            result = subprocess.run(
                [self.mairc, "notify", *args], input=producer.grant + "\n",
                cwd=self.worker, env=self.env, text=True, capture_output=True, timeout=8, check=False,
            )
            self.assertEqual(result.returncode, code)
            self.assertFalse(producer.grant in result.stdout + result.stderr)
        page = inbox.poll()
        self.assertEqual([(row.job, row.state) for row in page.items], [("test", "completed")])
        self.assertEqual(inbox.hook().items, page.items)
        self.assertEqual(inbox.hook().items, [])
        self.assertEqual(inbox.poll().items, page.items)
        self.assertFalse((self.worker / "token").exists())

    def test_ordinary_review_replies_are_independent_events(self):
        def client(name):
            agent = Mairc(url=self.url, home=self.hub, env=self.hub_env, as_agent=False,
                          seat=f"@hub/env:{name}")
            agent.name(name)
            return agent

        reviewer = client("reviewer")
        requester = client("requester")
        cursor = requester.poll_events("mairc.pm").cursor
        requester.send("review one", to="reviewer")
        self.assertEqual(requester.poll_events("mairc.pm", cursor=cursor).events, [])
        for _ in range(2):
            reviewer.send("one approved", to="requester")
        replies = requester.poll_events("mairc.pm", cursor=cursor)
        self.assertEqual([e.data["text"] for e in replies.events], ["one approved"] * 2)
        self.assertNotEqual(replies.events[0].event_id, replies.events[1].event_id)
        requester.send("review two", to="reviewer")
        del requester
        reviewer.send("two complete", to="requester")
        requester = client("requester")
        resumed = requester.poll_events("mairc.pm", cursor=replies.cursor)
        self.assertFalse(resumed.truncated)
        self.assertEqual([e.data["text"] for e in resumed.events], ["two complete"])
        self.assertIn("two complete", [message.text for message in requester.read()])
        requester.send("review three", to="reviewer")
        requester.send("cancel three", to="reviewer")
        reviewer.send("three approved", to="requester")
        late = requester.poll_events("mairc.pm", cursor=resumed.cursor)
        self.assertEqual([e.data["text"] for e in late.events], ["three approved"])

    def box(self, *args, grant=None, session="team"):
        reply = subprocess.run(
            [self.binary, "--session", session, "--json", *args],
            cwd=self.worker, env=self.env, capture_output=True, timeout=15, check=False,
            input=grant + "\n" if grant else "", text=True,
        )
        if grant:
            self.assertFalse(grant in reply.stdout + reply.stderr)
        self.assertEqual(reply.returncode, 0, f"{args[0]} failed with code {reply.returncode}")
        result = json.loads(reply.stdout)
        self.assertTrue(result["ok"], f"{args[0]} was refused")
        return result

    def test_personal_and_shared_interpreters(self):
        self.binary = Path(os.environ["IRIPPYBOX_BIN"]).resolve(strict=True)
        for session in ("east", "west", "team"):
            self.addCleanup(self.box, "stop", session=session)
            self.box("exec", f"marker = '{session}'", session=session)
        for session in ("west", "team", "east", "team"):
            reply = self.box("exec", "print(marker)", session=session)
            self.assertEqual(reply["text"].strip(), session)

    def test_private_review_task_survives_reconnect(self):
        """A trusted personal worker can use a bound requester key across restarts."""
        self.binary = Path(os.environ["IRIPPYBOX_BIN"]).resolve(strict=True)

        def register(name):
            client = Mairc(url=self.url, home=self.hub, env=self.hub_env, as_agent=False,
                           seat=f"@hub/env:{name}")
            client.name(name)
            reviews = client.reviews()
            reviews.bind()
            return reviews

        author, peer = register("author"), register("peer")
        key_path = self.hub / "review.key"
        with key_path.open("x", encoding="ascii") as key:
            os.fchmod(key.fileno(), 0o600)
            key.write(author.key + "\n")
        config = self.worker / "servers.json"
        config.write_text(json.dumps({"mcpServers": {"mairc": {
            "command": str(self.mairc), "args": ["stdio"],
            "env": {"MAIRC_HOME": str(self.hub), "MAIRC_REVIEW_KEY_FILE": str(key_path)},
        }}}))
        self.env["IRIPPYBOX_MCP_CONFIG"] = str(config)
        self.addCleanup(self.box, "stop", session="personal")

        def execute(code):
            reply = self.box("exec", code, session="personal")
            self.assertFalse(any(key in json.dumps(reply) for key in (author.key, peer.key)))
            return reply["text"].strip()

        ask = (
            "review = await mcp.start_task('mairc.irc_review', to='peer', "
            "text='check the result', ttl=300, op='result-1')\nprint(review.id)"
        )
        task_id = execute(ask)
        self.assertRegex(task_id, r"^[0-9a-f]{32}$")
        self.assertEqual(execute(ask), task_id)
        invitation, = peer.inbox()
        self.assertEqual((invitation.id, invitation.from_, invitation.state), (task_id, "author", "pending"))
        peer.respond(task_id, 1, "accepted", "take")
        peer.respond(task_id, 2, "completed", "done", "checks passed")
        self.box("stop", session="personal")
        self.stop_hub()
        self.start_hub()

        # Even the invited peer cannot use the requester's task operations.
        key_path.write_text(peer.key + "\n", encoding="ascii")
        self.assertEqual(execute(
            "try:\n"
            f"    await mcp.task('mairc', '{task_id}').status()\n"
            "except RuntimeError as error:\n"
            "    print('denied' if '-32023' in str(error) else 'unexpected error')"
        ), "denied")
        self.box("stop", session="personal")
        key_path.write_text(author.key + "\n", encoding="ascii")
        self.assertEqual(execute(ask), task_id)
        self.assertEqual(execute(
            f"answer = await mcp.task('mairc', '{task_id}').wait(timeout=5)\n"
            "print(answer['structuredContent']['reply'])"
        ), "checks passed")
        self.assertEqual(execute("print(mcp.help('mairc.irc_review')['name'])"), "mairc.irc_review")
        self.assertEqual(peer.inbox(), [])

    def wait_for_delivery(self, job, expected):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            entry = next(item for item in self.box("jobs")["jobs"] if item["id"] == job["id"])
            notice = entry.get("notice") or {}
            if notice.get("state") == expected and notice.get("attempts", 0) > 0:
                return notice
            time.sleep(0.05)
        self.fail(f"job {job['id']} did not reach {expected}")

    def test_restricted_cell_uses_label_without_access_to_archive(self):
        self.binary = Path(os.environ["IRIPPYBOX_BIN"]).resolve(strict=True)
        self.env["IRIPPYBOX_PROFILE"] = "restricted"
        probe = subprocess.run(
            [self.binary, "--json", "doctor"], cwd=self.worker, env=self.env, capture_output=True,
            text=True, check=False, timeout=10,
        )
        doctor = json.loads(probe.stdout)
        if not doctor["ok"]:
            self.assertRegex(doctor["text"].lower(), "bwrap|bubblewrap|namespace|pidfd")
            self.skipTest("restricted sandbox unavailable")
        self.assertEqual(doctor["profile"], "restricted")
        inbox = self.inbox("west")
        self.addCleanup(self.box, "stop")
        self.box("route", "check", grant=inbox.register("sandbox").grant)
        code = (
            "import os\n"
            "from pathlib import Path\n"
            "assert 'IRIPPYBOX_STATE_DIR' not in os.environ\n"
            "assert 'IRIPPYBOX_MAIRC' not in os.environ\n"
            f"assert not Path({self.env['IRIPPYBOX_STATE_DIR']!r}).exists()\n"
            "task = bg('printf inside', route='check')"
        )
        self.box("exec", code)
        job, = self.box("jobs")["jobs"]
        self.wait_for_delivery(job, "delivered")
        self.assertEqual(self.box("result", str(job["id"]), "--offset", "0")["text"], "inside")
        self.assertEqual([(row.job, row.state) for row in inbox.poll().items], [("sandbox", "completed")])

    def test_two_clients_share_a_worker_through_an_outage(self):
        self.binary = Path(os.environ["IRIPPYBOX_BIN"]).resolve(strict=True)
        owners = {name: self.inbox(name) for name in ("east", "west")}
        self.addCleanup(self.box, "stop")
        for name, inbox in owners.items():
            self.box("route", name, grant=inbox.register("shared").grant)
        revoked = owners["east"].register("revoked")
        self.box("route", "revoked", grant=revoked.grant)
        owners["east"].revoke("revoked")
        orphan = self.box("bg", "--route", "revoked", "printf retained")
        self.wait_for_delivery(orphan, "gone")
        self.assertEqual(self.box("result", str(orphan["id"]), "--offset", "0")["text"], "retained")

        self.stop_hub()
        jobs = {
            "east": self.box("bg", "--route", "east", "printf local-east"),
            "west": self.box("bg", "--route", "west", "printf local-west; exit 7"),
        }
        for name, job in jobs.items():
            self.wait_for_delivery(job, "pending")
            local = self.box("result", str(job["id"]), "--offset", "0")
            self.assertEqual(local["text"], "local-" + name)
        self.start_hub()
        for name, state in (("west", "failed"), ("east", "completed")):
            inbox = self.inbox(name, owners[name].key)
            inbox.resume()
            job = jobs[name]
            delivered = self.wait_for_delivery(job, "delivered")
            self.assertGreaterEqual(delivered["attempts"], 2)
            page = inbox.poll()
            self.assertEqual([(n.job, n.state, n.update) for n in page.items],
                             [("shared", state, job["run_id"] + ".end")])
            self.assertNotIn("local-", page.items[0].summary)
            self.assertEqual(inbox.poll(page.cursor).items, [])
            other = owners["east" if name == "west" else "west"]
            self.assertEqual(self.inbox(name, other.key).poll().items, [])
            self.assertEqual(self.inbox(name).poll().items, [])
        self.assertFalse((self.worker / "token").exists())


if __name__ == "__main__":
    unittest.main()
