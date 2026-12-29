"""Exercise the embedded worker over the same socket used by the supervisor."""

import contextlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKER = (
    "EMBEDDED_HELPERS = {'configured_helper': lambda: 77}\n"
    + (ROOT / "python" / "worker.py").read_text(encoding="utf-8")
)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        parent, child = socket.socketpair()
        self.socket = parent
        self.addCleanup(parent.close)
        parent.settimeout(5)
        with child:
            self.worker_fd = child.fileno()
            self.process = subprocess.Popen(
                [sys.executable, "-u", "-c", WORKER],
                cwd=ROOT,
                env={**os.environ, "IRIPPYBOX_FD": str(self.worker_fd)},
                pass_fds=(self.worker_fd,),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        self.addCleanup(self.stop_worker)
        self.reader = parent.makefile("rb")
        self.addCleanup(self.reader.close)

    def stop_worker(self):
        with contextlib.suppress(OSError):
            self.socket.shutdown(socket.SHUT_WR)
        try:
            self.process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate(timeout=5)

    def send_frame(self, message):
        self.socket.sendall(json.dumps(message).encode() + b"\n")

    def send(self, message):
        self.send_frame(message)
        if "op" in message:
            self.respond_to_rpc({"op": "cell_ready", "can_wake": True}, proceed=True)

    def receive(self):
        frame = self.reader.readline()
        self.assertTrue(frame, "worker closed the socket without a reply")
        return json.loads(frame)

    def request(self, op, **arguments):
        self.send({"op": op, **arguments})
        return self.receive()

    def execute(self, code):
        return self.request("execute", code=code)

    def assert_text(self, code, expected):
        reply = self.execute(code)
        self.assertTrue(reply["ok"], reply["text"])
        self.assertEqual(reply["text"], expected)

    def assert_worker_ready(self, marker):
        readable, _, _ = select.select([self.process.stdout], [], [], 5)
        self.assertTrue(readable, f"worker did not reach {marker!r}")
        self.assertEqual(self.process.stdout.readline(), marker + b"\n")

    def test_state_expression_and_future_flags_persist(self):
        self.assert_text(
            "from __future__ import annotations\n"
            "import math\n"
            "base = 40\n"
            "def answer(extra):\n"
            "    return base + math.ceil(extra)",
            "",
        )
        self.assert_text("class Later:\n    field: NotYetDefined\nanswer(1.1)", "42")
        self.assert_text("_, Later.__annotations__", "(42, {'field': 'NotYetDefined'})")
        self.assert_text("from __main__ import base\nbase", "40")

    def test_top_level_await_keeps_the_same_event_loop(self):
        self.assert_text(
            "import asyncio\n"
            "async def current_loop():\n    return asyncio.get_running_loop()\n"
            "loop = await current_loop()",
            "",
        )
        self.assert_text("loop is await current_loop()", "True")
        self.assert_text("await asyncio.sleep(0, result='done')", "'done'")

    def test_output_is_bounded_and_separate_from_raw_fds(self):
        code = (
            "import os, sys\n"
            "os.write(1, b'raw stdout\\n')\n"
            "os.write(2, b'raw stderr\\n')\n"
            "print('stdout')\n"
            "print('stderr', file=sys.stderr)\n"
            "sys.stdout.buffer.write(b'binary\\n')\n"
            "print('\\ud800')\n"
            "print('x' * 100_000)\n"
            "'final value'"
        )
        reply = self.execute(code)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["truncated"])
        self.assertTrue(reply["text"].startswith("stdout\nstderr\nbinary\n?\n"))
        self.assertIn("'final value'", reply["text"])
        self.assertIn("Python output truncated", reply["text"])
        self.assertLess(len(reply["text"]), 32_100)
        self.assertNotIn("raw stdout", reply["text"])
        self.assertNotIn("raw stderr", reply["text"])
        self.assertEqual(self.process.stdout.readline(), b"raw stdout\n")
        self.assertEqual(self.process.stderr.readline(), b"raw stderr\n")
        self.assert_text(
            f"os.get_inheritable({self.worker_fd}), 'IRIPPYBOX_FD' in os.environ",
            "(False, False)",
        )

    def test_errors_keep_state_and_traceback(self):
        reply = self.execute(
            "kept = 17\n"
            "def fail():\n    raise ValueError('example')\n"
            "print('before failure')\n"
            "fail()"
        )
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error_code"], "cell_error")
        self.assertTrue(reply["text"].startswith("before failure\nTraceback"))
        self.assertIn("raise ValueError('example')", reply["text"])
        self.assertIn("ValueError: example", reply["text"])
        self.assertNotIn('File "<string>"', reply["text"])
        self.assertFalse(self.execute("bad =")["ok"])
        self.assertFalse(self.execute("raise SystemExit(7)")["ok"])
        self.assert_text("kept * 2", "34")

    def test_display_stops_before_rendering_omitted_items(self):
        reply = self.execute(
            "class NeverShown:\n"
            "    def __repr__(self): raise AssertionError('evaluated beyond the display limit')\n"
            "big = {'items': [0] * 100_000 + [NeverShown()]}\n"
            "big"
        )
        self.assertTrue(reply["ok"], reply["text"][:200])
        self.assertTrue(reply["truncated"])
        self.assertTrue(reply["text"].startswith("{'items': [0, 0"))
        self.assert_text("_ is big", "True")
        self.assert_text("cycle = []; cycle.append(cycle); cycle", "[[...]]")
        self.assert_text("[(1,), {}, set(), frozenset({1})]", "[(1,), {}, set(), frozenset({1})]")

    def test_sigint_interrupts_async_code_and_keeps_session(self):
        self.send(
            {
                "op": "execute",
                "code": (
                    "import asyncio, os\n"
                    "before_interrupt = 21\n"
                    "os.write(1, b'ready\\n')\n"
                    "await asyncio.sleep(600)"
                ),
            }
        )
        self.assert_worker_ready(b"ready")
        self.process.send_signal(signal.SIGINT)
        reply = self.receive()
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["interrupted"])
        self.assertEqual(reply["error_code"], "interrupted")
        self.assertIn("KeyboardInterrupt", reply["text"])
        self.assert_text("await asyncio.sleep(0, result=before_interrupt * 2)", "42")

    def test_sigint_during_workspace_returns_a_reply(self):
        # This worker runs without the supervisor's syscall wakeup. Let it
        # check pending signals even if SIGINT arrives just before sleep.
        self.assert_text(
            "import os, time\n"
            "original_getcwd = os.getcwd\n"
            "def pause_getcwd():\n"
            "    os.write(1, b'workspace\\n')\n"
            "    while True: time.sleep(0.01)\n"
            "os.getcwd = pause_getcwd",
            "",
        )
        self.send({"op": "workspace"})
        self.assert_worker_ready(b"workspace")
        self.process.send_signal(signal.SIGINT)
        reply = self.receive()
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["interrupted"])
        self.assert_text("os.getcwd = original_getcwd; 6 * 7", "42")

    def test_sigint_cannot_cut_top_level_frames_short(self):
        self.assert_text(
            "import json, os\n"
            "original_loads, original_dumps = json.loads, json.dumps\n"
            "def pause(marker):\n"
            "    os.write(1, marker + b'\\n')\n"
            "    os.read(0, 1)\n"
            "def pause_loads(frame):\n"
            "    if b'framing_probe' in frame:\n"
            "        pause(b'reading frame')\n"
            "    return original_loads(frame)\n"
            "def pause_dumps(frame, **kwargs):\n"
            "    if frame.get('text') == repr('framing_probe'):\n"
            "        pause(b'writing frame')\n"
            "    return original_dumps(frame, **kwargs)\n"
            "json.loads, json.dumps = pause_loads, pause_dumps",
            "",
        )
        self.send_frame({"op": "execute", "code": "'framing_probe'"})
        for marker in (b"reading frame", b"writing frame"):
            self.assert_worker_ready(marker)
            self.process.send_signal(signal.SIGINT)
            self.process.stdin.write(b"x")
            self.process.stdin.flush()
            if marker == b"reading frame":
                self.respond_to_rpc({"op": "cell_ready", "can_wake": True}, proceed=True)
        self.assertEqual(self.receive()["text"], "'framing_probe'")
        self.assert_text("6 * 7", "42")

    def test_workspace_and_inspect_do_not_invoke_user_hooks(self):
        self.assert_text(
            "calls = []\n"
            "class Meta(type):\n"
            "    def __getattribute__(self, name):\n"
            "        calls.append(name)\n"
            "        raise AssertionError(name)\n"
            "    def __eq__(self, other):\n"
            "        calls.append('eq')\n"
            "        raise AssertionError('eq')\n"
            "class Hidden(metaclass=Meta):\n"
            "    def __repr__(self):\n"
            "        calls.append('repr')\n"
            "        raise AssertionError('repr')\n"
            "item = Hidden()\n"
            "values = [item, 2, 3]\n"
            "huge = range(10 ** 1000)",
            "",
        )
        workspace = self.request("workspace")
        self.assertTrue(workspace["ok"])
        self.assertIn(f"Working directory: {ROOT}", workspace["text"])
        self.assertIn("item: Hidden", workspace["text"])
        self.assertIn("values: list (3 items)", workspace["text"])
        self.assertIn("huge: range", workspace["text"])
        self.assertNotIn("sh:", workspace["text"])
        self.assertEqual(self.request("inspect", name="values")["text"], "values: [<Hidden>, 2, 3]")
        self.assertFalse(self.request("inspect", name="calls.append(1)")["ok"])
        self.assertFalse(self.request("inspect", name="missing")["ok"])
        self.assert_text("calls", "[]")

    def test_file_helpers_use_the_workspace(self):
        self.assert_text("read('python/worker.py', 3)", repr('"""'))
        # The filesystem determines the order of Path.glob's results.
        expected = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "python").iterdir() if p.suffix == ".py")
        self.assertIn("python/worker.py", expected)
        self.assert_text("sorted(map(str, find('*.py', 'python')))", repr(expected))
        self.assert_text("len(find('*.py', 'python', limit=1))", "1")

    def test_server_can_supply_embedded_helpers(self):
        self.assert_text("configured_helper()", "77")
        self.assertNotIn("configured_helper", self.request("workspace")["text"])

    def respond_to_rpc(self, expected, **response):
        self.assertEqual(self.receive(), {"rpc": expected})
        self.send_frame({"ok": True, "text": "", **response})

    def test_jobs_and_output_selectors_call_supervisor(self):
        invalid = self.execute("jobs.for_run(7, '')")
        self.assertFalse(invalid["ok"])
        self.assertIn("run_id must be a nonempty string", invalid["text"])
        self.send({"op": "execute", "code": "build = bg(['printf', 'message']); build.id"})
        self.respond_to_rpc({"op": "run", "command": ["printf", "message"], "background": True}, id=7, status="running")
        self.assertEqual(self.receive()["text"], "7")

        self.send({"op": "execute", "code": "jobs()[0]['id'], jobs[7].returncode"})
        self.respond_to_rpc({"op": "jobs"}, jobs=[{"id": 7}])
        self.respond_to_rpc({"op": "result", "id": 7, "action": "summary"}, id=7, status="passed")
        self.respond_to_rpc({"op": "result", "id": 7, "action": "summary"}, id=7, status="passed", returncode=0)
        self.assertEqual(self.receive()["text"], "(7, 0)")

        self.send({"op": "execute", "code": "build.grep('match', limit=2).tail(1)"})
        self.respond_to_rpc(
            {"op": "result", "id": 7, "action": "grep", "pattern": "match", "limit": 2, "stream": "stdout"},
            id=7,
            status="passed",
            text="first match\nsecond match",
        )
        self.assertEqual(self.receive()["text"], "'second match'")

        self.send({"op": "execute", "code": "build.errors"})
        for stream, text in [("stdout", ""), ("stderr", "error: example")]:
            self.respond_to_rpc(
                {"op": "result", "id": 7, "action": "errors", "stream": stream},
                id=7,
                status="passed",
                text=text,
            )
        self.assertEqual(self.receive()["text"], "'error: example'")

    def test_job_notifications_are_opt_in_and_cancel_keeps_handle_valid(self):
        self.send({"op": "execute", "code": "task = bg('example', notify=True); task.id"})
        self.respond_to_rpc(
            {"op": "run", "command": "example", "background": True, "notify": True},
            id=7,
            status="running",
        )
        self.assertEqual(self.receive()["text"], "7")

        self.send({"op": "execute", "code": "message = task.cancel(); message, repr(task)"})
        self.respond_to_rpc({"op": "cancel", "id": 7}, id=7, text="cancellation requested")
        self.assertEqual(self.receive()["text"], "('cancellation requested', '<Job 7: running>')")

    def test_interrupt_during_rpc_keeps_frames_synchronized(self):
        self.send({"op": "execute", "code": "sh('example')"})
        self.assertEqual(self.receive(), {"rpc": {"op": "run", "command": "example", "background": False}})
        self.process.send_signal(signal.SIGINT)
        self.send({"ok": True, "text": "canceled", "id": 9, "status": "canceled"})
        reply = self.receive()
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["interrupted"])
        self.assert_text("6 * 7", "42")


if __name__ == "__main__":
    unittest.main()
