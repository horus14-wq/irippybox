"""Cross-kernel behavior. Opt into installed Jupyter runtimes explicitly."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from support import runs


ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
TYPESCRIPT = Path(os.environ.get("IRIPPYBOX_TYPESCRIPT", ROOT / "sdk/typescript/node_modules/typescript"))


def node_available():
    node = os.environ.get("IRIPPYBOX_NODE", "node")
    if not shutil.which(node):
        return False
    version = subprocess.check_output([node, "-p", "process.versions.node"], text=True)
    return tuple(map(int, version.strip().split(".")[:2])) >= (22, 13)


NODE = node_available()
requires_node = unittest.skipUnless(NODE, "Node.js 22.13+")
requires_ts = unittest.skipUnless(NODE and TYPESCRIPT.exists(), "Node.js and the TypeScript compiler API")
requires_go = unittest.skipUnless(os.environ.get("IRIPPYBOX_TEST_GO"), "run scripts/check-go.sh")


class LanguageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = folder.name
        self.env = os.environ.copy()
        if TYPESCRIPT.exists():
            self.env["IRIPPYBOX_TYPESCRIPT"] = str(TYPESCRIPT.resolve())
        self.addCleanup(subprocess.run, [BINARY, "stop"], cwd=self.cwd, env=self.env,
                        capture_output=True, timeout=15)

    def request(self, *args):
        result = subprocess.run([BINARY, "--json", *args], cwd=self.cwd, env=self.env, text=True,
                                capture_output=True, timeout=180)
        self.assertTrue(result.stdout, result.stderr)
        return json.loads(result.stdout)

    def call(self, *args, ok=True):
        reply = self.request(*args)
        self.assertEqual(reply["ok"], ok, reply)
        return reply["text"]

    @contextmanager
    def running(self, language, code):
        ready = Path(self.cwd, "ready")
        ready.unlink(missing_ok=True)
        with subprocess.Popen([BINARY, "--json", "exec", "--lang", language, code],
                              cwd=self.cwd, env=self.env, stdout=subprocess.PIPE, text=True) as pending:
            try:
                limit = time.monotonic() + 120
                while not ready.exists():
                    if pending.poll() is not None:
                        self.fail(pending.communicate()[0])
                    self.assertLess(time.monotonic(), limit)
                    time.sleep(.05)
                yield pending
            finally:
                if pending.poll() is None:
                    pending.kill()

    def interrupt(self, pending, language, error="interrupted"):
        self.assertEqual(self.call("interrupt", "--lang", language), "Interrupt sent")
        reply = json.loads(pending.communicate(timeout=15)[0])
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(reply["error_code"], error, reply)
        return reply

    def test_bad_language_does_not_run_python(self):
        invalid = subprocess.run([BINARY, "exec", "--lang", "bad", "open('ran', 'w')"],
                                 cwd=self.cwd, capture_output=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertFalse(Path(self.cwd, "ran").exists())

    @requires_go
    def test_go(self):
        self.call("exec", "x = 777")
        report = self.request("doctor", "--lang", "go")["languages"]["go"]
        self.assertEqual(report["packages"], [])
        self.assertTrue(report["ixgo"])
        self.assertFalse(self.request("setup", "--lang", "go", "--apply")["changed"])
        code = '''import (
            "fmt"
            "os"
            "strings"
        )
        x := 40
        fmt.Println("hello")
        x + 2 // trailing comment'''
        self.assertEqual(self.call("exec", "--lang", "go", code), "hello\n42")
        self.assertEqual(self.call("exec", "--lang", "go", 'fmt.Printf("%d", x)'), "40")
        self.assertIn("var x", self.call("inspect", "--lang", "go"))
        self.assertEqual(self.call("inspect", "--lang", "go", "x"), "40")
        self.call("inspect", "--lang", "go", "x++;x", ok=False)
        self.assertIn("boom", self.call("exec", "--lang", "go", 'panic("boom")', ok=False))
        self.call("exec", "--lang", "go", 'x = "no"', ok=False)
        huge = self.request("exec", "--lang", "go", 'strings.Repeat("界", 50000)')
        self.assertTrue(huge["truncated"])
        self.assertNotIn("\ufffd", huge["text"])
        native = self.request("exec", "--lang", "go", 'fmt.Print(strings.Repeat("z", 100000), "END")')
        self.assertTrue(native["truncated"])
        self.assertTrue(native["text"].endswith("END"))
        # A replay of this call would recreate a marker removed by the test.
        self.call("exec", "--lang", "go", 'os.WriteFile("once", nil, 0600)')
        marker = Path(self.cwd, "once")
        marker.unlink()
        with self.running("go", 'os.WriteFile("ready", nil, 0600); for {}') as pending:
            self.interrupt(pending, "go")
        self.assertEqual(self.call("exec", "--lang", "go", "x+2"), "42")
        self.assertFalse(marker.exists())
        self.call("reset", "--lang", "go")
        self.call("exec", "--lang", "go", "x", ok=False)
        self.assertEqual(self.call("exec", "x"), "777")

    @requires_go
    def test_go_module(self):
        root = Path(self.cwd)
        (root / "go.mod").write_text("module example.org/demo\n\ngo 1.26.0\n")
        (root / "go-calc").mkdir()
        (root / "go-calc" / "calc.go").write_text("package calc\nfunc Twice(x int) int {return x*2}\n")
        code = 'import "example.org/demo/go-calc"; n := 21; calc.Twice(n)'
        self.assertEqual(self.call("exec", "--lang", "go", code), "42")
        self.assertEqual(self.call("exec", "--lang", "go", "calc.Twice(n+1)"), "44")

    @unittest.skipUnless(os.environ.get("IRIPPYBOX_TEST_CGO"), "requires a working C compiler")
    def test_go_compiled_packages(self):
        root = Path(self.cwd)
        sdk = "github.com/horus14-wq/irippybox/sdk/go"
        mod = (f"module example.org/demo\n\ngo 1.26.0\n\nrequire {sdk} v0.0.0\n"
               f'replace {sdk} => "{(ROOT / "sdk/go").as_posix()}"\n')
        (root / "go.mod").write_text(mod)
        (root / "native").mkdir()
        src = root / "native" / "counter.go"
        source = '''package native
// static int add(int x, int y) { return x+y; }
import "C"
import "os"
func init() { os.WriteFile("initialized", nil, 0600) }
type Counter struct { n int }
func New(n int) *Counter {return &Counter{n:n}}
func (c *Counter) Add(x int) int {
    c.n=int(C.add(C.int(c.n),C.int(x)))
    return c.n
}
'''
        src.write_text(source)
        setup = ("setup", "--lang", "go", "--package", "./native", "--package", sdk)
        self.call("exec", "--lang", "go", "x:=41")
        self.assertFalse(self.request(*setup)["changed"])
        first = self.request(*setup, "--apply")
        self.assertTrue(first["ok"] and first["changed"], first)
        packages = ["example.org/demo/native", sdk]
        self.assertEqual(first["languages"]["go"]["packages"], packages)
        self.assertFalse(self.request(*setup, "--apply")["changed"])
        old = self.request("doctor", "--lang", "go")["languages"]["go"]
        self.assertEqual(old["packages"], packages)
        self.assertFalse((root / "initialized").exists())
        self.assertEqual(self.call("exec", "--lang", "go", "x+1"), "42")
        self.call("reset", "--lang", "go")
        self.call("exec", "--lang", "go", 'import "example.org/demo/native"; c:=native.New(40)')
        self.assertTrue((root / "initialized").is_file())
        self.assertEqual(self.call("exec", "--lang", "go", f'import "{sdk}"; irippybox.Go'), "go")
        self.assertEqual(self.call("exec", "--lang", "go", "c.Add(2)"), "42")
        with self.running("go", 'import "os"; os.WriteFile("ready",nil,0600); for {}') as pending:
            self.interrupt(pending, "go")
        self.assertEqual(self.call("exec", "--lang", "go", "c.Add(1)"), "43")
        src.write_text("bad go code")
        failed = self.request(*setup, "--apply")
        self.assertFalse(failed["ok"] or failed["changed"] or failed["applied"], failed)
        self.assertEqual(self.request("doctor", "--lang", "go")["languages"]["go"], old)
        src.write_text(source.replace("return x+y;", "return x+y+1;"))
        rebuilt = self.request(*setup, "--apply")
        self.assertTrue(rebuilt["ok"] and rebuilt["changed"], rebuilt)
        self.assertEqual(self.call("exec", "--lang", "go", "c.Add(1)"), "44")
        self.call("reset", "--lang", "go")
        code = 'import "example.org/demo/native"; native.New(39).Add(2)'
        self.assertEqual(self.call("exec", "--lang", "go", code), "42")
        other = json.loads(subprocess.check_output(
            [BINARY, "--json", "doctor", "--lang", "go"], env=self.env, cwd=root / "native"))
        self.assertEqual(other["languages"]["go"]["packages"], [])
        self.assertEqual((root / "go.mod").read_text(), mod)
        self.assertFalse((root / "go.sum").exists())
        plain = self.request("setup", "--lang", "go", "--apply")
        self.assertTrue(plain["ok"] and plain["changed"], plain)
        self.assertEqual(plain["languages"]["go"]["packages"], [])

    @requires_ts
    def test_node_shares_js_ts_and_isolates_python(self):
        self.call("exec", "x = 777")
        self.call("exec", "--lang", "typescript", "const x: number = await Promise.resolve(41)")
        self.assertEqual(self.call("exec", "--lang", "js", "x + 1"), "42")
        self.assertEqual(self.call("inspect", "--lang", "ts", "x"), "41")
        self.assertIn("x", self.call("inspect", "--lang", "javascript"))
        self.assertIn("oops", self.call("exec", "--lang", "js", "throw Error('oops')", ok=False))
        self.assertEqual(self.call("exec", "--lang", "ts", "({x})"), "{ x: 41 }")
        self.call("reset", "--lang", "js")
        self.assertEqual(self.call("exec", "--lang", "js", "typeof x"), "'undefined'")
        self.assertIn("TS2304", self.call("exec", "--lang", "ts", "x", ok=False))
        self.assertEqual(self.call("exec", "x"), "777")

    @requires_ts
    def test_type_errors_prevent_side_effects_and_types_span_cells(self):
        def ts(code, ok=True):
            return self.call("exec", "--lang", "ts", code, ok=ok)
        ts("interface Box { value: number }")
        write = "require('node:fs').appendFileSync('count', 'x')"
        error = ts(write + "\nconst b: Box = {value: 'wrong'}", ok=False)
        self.assertIn("TS2322 at 2:", error)
        self.assertFalse(Path(self.cwd, "count").exists())
        ts("const b: Box = (" + write + ", {value: 42})")
        self.assertIn("TS2339", ts("b.value.toUpperCase()", ok=False))
        self.assertIn("TS2322", ts("b.value = 'bad'", ok=False))
        self.assertEqual(ts("b.value"), "42")
        self.assertEqual(ts("enum Color { Blue, Red }; Color.Red"), "1")
        self.assertEqual(Path(self.cwd, "count").read_text(), "x")
        self.call("exec", "--lang", "js", "const other = 1")
        self.assertEqual(ts("other + b.value"), "43")

    @requires_ts
    def test_types_follow_assignments_and_dynamic_imports(self):
        def ts(code, ok=True):
            return self.call("exec", "--lang", "ts", code, ok=ok)
        ts("let x: number | string = 42")
        ts("x = 'hello'")
        self.assertEqual(ts("x.toUpperCase()"), "'HELLO'")
        self.assertIn("TS2322", ts("const n: number = x", ok=False))
        Path(self.cwd, "values.mjs").write_text("export const value = 42")
        Path(self.cwd, "values.d.mts").write_text("export declare const value: number")
        ts("const {value} = await import('./values.mjs')")
        self.assertEqual(ts("value"), "42")
        self.assertIn("TS2339", ts("value.toUpperCase()", ok=False))

    @requires_node
    def test_missing_compiler_cannot_silently_run_unchecked_code(self):
        self.env["IRIPPYBOX_TYPESCRIPT"] = str(Path(self.cwd, "missing"))
        failure = self.call("exec", "--lang", "ts", "const x: number = 'oops'", ok=False)
        self.assertIn("IRIPPYBOX_TYPESCRIPT", failure)
        self.assertEqual(self.call("exec", "--lang", "js", "typeof x"), "'undefined'")

    @requires_ts
    def test_mcp_orders_js_and_ts_in_one_queue(self):
        cells = [("typescript", "const v: number = await Promise.resolve(40)"),
                 ("js", "v + 2"), ("javascript", "throw Error('oops')"), ("ts", "v")]
        lines = [json.dumps({"jsonrpc": "2.0", "id": index, "method": "tools/call",
                             "params": {"name": "execute", "arguments": {"language": lang, "code": code}}})
                 for index, (lang, code) in enumerate(cells)]
        response = subprocess.run([BINARY, "--session", "default", "mcp"], cwd=self.cwd,
                                  input="\n".join(lines) + "\n", text=True, capture_output=True,
                                  check=True, timeout=45, env=self.env)
        replies = {msg["id"]: msg["result"] for msg in map(json.loads, response.stdout.splitlines())}
        self.assertEqual(replies[1]["content"][0]["text"].splitlines()[0], "42")
        self.assertTrue(replies[2]["isError"])
        self.assertEqual(replies[3]["content"][0]["text"].splitlines()[0], "40")

    @requires_node
    def test_node_interrupt_preserves_state_and_isolates_python(self):
        self.call("exec", "x = 17")
        self.call("exec", "--lang", "js", "const x = 42")
        for loop in ["while (true) {}", "for (;;) {}",
                     "await require('node:timers/promises').setTimeout(60000, 0, {signal:irippyboxSignal})"]:
            with self.subTest(loop=loop), self.running(
                    "js", "require('node:fs').writeFileSync('ready', ''); " + loop) as pending:
                self.assertEqual(self.call("exec", "x"), "17")
                self.assertTrue(self.interrupt(pending, "ts")["interrupted"])
                self.assertEqual(self.call("exec", "--lang", "js", "x"), "42")
        self.assertEqual(self.call("exec", "x"), "17")

    @requires_node
    def test_node_interrupt_allows_slow_abort_cleanup(self):
        self.call("exec", "--lang", "js", "let x = 41")
        # Deliberately outlast the watchdog's 75 ms wait for a blocked event loop.
        code = """
            require('node:fs').writeFileSync('ready', '')
            try {
                await require('node:timers/promises').setTimeout(60000, 0, {signal: irippyboxSignal})
            } finally {
                const end = Date.now() + 200
                while (Date.now() < end) {}
                x++
            }
        """
        with self.running("js", code) as pending:
            self.assertTrue(self.interrupt(pending, "js")["interrupted"])
        self.assertEqual(self.call("exec", "--lang", "js", "x"), "42")

    @requires_ts
    def test_disconnected_client_keeps_node_values_and_types(self):
        self.call("exec", "--lang", "ts", "const x: number = 42")
        with self.running("ts", "require('node:fs').writeFileSync('ready', ''); while (true) {}") as pending:
            pending.kill()
        limit = time.monotonic() + 15
        while True:
            reply = self.request("exec", "--lang", "ts", "x")
            if reply.get("error_code") != "busy":
                break
            self.assertLess(time.monotonic(), limit)
            time.sleep(.05)
        self.assertEqual(reply["text"], "42")
        self.assertIn("TS2339", self.call("exec", "--lang", "ts", "x.noSuchMethod()", ok=False))

    @requires_node
    def test_unresponsive_kernel_stops_without_replaying_code(self):
        self.call("exec", "x = 17")
        self.call("exec", "--lang", "js", "const x = 42; require('node:fs').appendFileSync('count', 'x')")
        code = ("require('node:fs').writeFileSync('ready', ''); "
                "await require('node:timers/promises').setTimeout(60000)")
        with self.running("js", code) as pending:
            reply = self.interrupt(pending, "js", error="worker_lost")
            self.assertIn("No code was replayed", reply["text"])
        self.assertEqual(self.call("exec", "--lang", "js", "typeof x"), "'undefined'")
        self.assertEqual(Path(self.cwd, "count").read_text(), "x")
        self.assertEqual(self.call("exec", "x"), "17")

    def test_jupyter(self):
        requested = os.getenv("IRIPPYBOX_TEST_KERNELS")
        if not requested:
            self.skipTest("Set IRIPPYBOX_TEST_KERNELS=julia,rust,mojo to test installed kernels")
        cells = {"julia": ("x = 40", "x + 2"), "rust": ("let x = 40;", "x + 2"),
                 "mojo": ("var x = 40", "print(x + 2)")}
        for language in requested.split(","):
            with self.subTest(language=language):
                assign, read = cells[language]
                self.call("exec", "--lang", language, assign)
                self.call("exec", "--lang", language, "unknown_irippybox_variable", ok=False)
                self.assertEqual(self.call("exec", "--lang", language, read).strip(), "42")
                if language != "mojo":
                    self.assertIn("x", self.call("inspect", "--lang", language))
                else:
                    # 0.26.1.0 returned success but corrupted strings across
                    # cell boundaries, including some outputs without NULs.
                    self.call("exec", "--lang", "mojo", 'var prefix = String("irippy")')
                    self.assertEqual(self.call("exec", "--lang", "mojo", 'print(prefix + "box")'), "irippybox")
                    word = "0123456789abcdef" * 3
                    self.call("exec", "--lang", "mojo", f'var long_word = String("{word}")')
                    self.call("exec", "--lang", "mojo", 'long_word += "!"')
                    self.assertEqual(self.call("exec", "--lang", "mojo", "print(long_word)"), word + "!")
                if language == "julia":
                    code = 'write("ready", "ok"); sleep(60)'
                elif language == "rust":
                    code = ('std::fs::write("ready", "ok").unwrap(); '
                            'while !std::path::Path::new(env!("IRIPPYBOX_INTERRUPT")).exists() {'
                            'std::thread::sleep(std::time::Duration::from_millis(10)); }')
                else:
                    for setup in ["from std.os import getenv", "from std.pathlib import Path",
                                  'var flag = Path(getenv("IRIPPYBOX_INTERRUPT"))']:
                        self.call("exec", "--lang", language, setup)
                    code = 'with open("ready", "w") as f:\n    f.write("ok")\n    while not flag.exists():\n        pass'
                with self.running(language, code) as pending:
                    self.assertNotIn("state_lost", self.interrupt(pending, language))
                self.assertEqual(self.call("exec", "--lang", language, read).strip(), "42")
                if language == "mojo":
                    self.assertEqual(self.call("exec", "--lang", "mojo", "print(prefix)"), "irippy")
                if language == "rust":
                    self.call("exec", "--lang", language, "fn retained() -> i32 { 17 }")
                    code = ('std::fs::write("ready", "ok").unwrap(); '
                            'std::thread::sleep(std::time::Duration::from_secs(60));')
                    with self.running(language, code) as pending:
                        reply = self.interrupt(pending, language)
                    self.assertTrue(reply["state_lost"])
                    self.assertIn(":vars", reply["text"])
                    self.assertEqual(self.call("exec", "--lang", language, "retained()"), "17")
                    read = "retained()"
                self.call("reset", "--lang", language)
                self.call("exec", "--lang", language, read, ok=False)
                if language == "mojo" and os.name == "posix":
                    self.check_mojo_forced_stop()

    def check_mojo_forced_stop(self):
        # The pexpect backend starts a terminal outside the worker's session.
        # Check its actual evaluator, which can outlive both parent processes.
        self.call("exec", "--lang", "mojo", "from std.ffi import external_call")
        pid = int(self.call("exec", "--lang", "mojo", 'print(external_call["getpid", Int32]())'))
        self.assertGreater(pid, 1)
        self.assertTrue(runs(pid), "Mojo evaluator did not start")
        self.call("exec", "answer = 42")
        code = 'with open("ready", "w") as f:\n    f.write("ok")\n    while True:\n        pass'
        with self.running("mojo", code) as pending:
            self.assertEqual(self.call("exec", "answer"), "42")
            self.interrupt(pending, "mojo", error="worker_lost")
        self.assertEqual(self.call("exec", "answer"), "42")
        deadline = time.monotonic() + 5
        while runs(pid):
            if time.monotonic() >= deadline:
                state = subprocess.run(["ps", "-o", "pid=,ppid=,pgid=,stat=,comm=", "-p", str(pid)],
                                       capture_output=True, text=True)
                self.fail(f"Mojo process survived a forced stop: {state.stdout.strip()}")
            time.sleep(.05)
