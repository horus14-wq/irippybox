package irippybox_test

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	irippybox "github.com/horus14-wq/irippybox/sdk/go"
)

// Windows starts no shell scripts. There a copy of this test program hands the
// script beside it to the shell that comes with Git.
func TestMain(m *testing.M) {
	self, err := os.Executable()
	if err != nil || filepath.Base(self) != "test cli.exe" {
		os.Exit(m.Run())
	}
	cmd := exec.Command("sh", append([]string{strings.TrimSuffix(self, ".exe")}, os.Args[1:]...)...)
	cmd.Stdin, cmd.Stdout = os.Stdin, os.Stdout
	if err := cmd.Run(); err != nil && cmd.ProcessState == nil {
		fmt.Fprintln(os.Stderr, "the tests need the sh of Git on PATH:", err)
		os.Exit(2)
	}
	os.Exit(cmd.ProcessState.ExitCode())
}

// The stand-in exposes argv and simulates damaged or malicious replies that the real CLI never emits.
func fixture(t *testing.T, body string) (*irippybox.Session, string) {
	t.Helper()
	return fixtureTimeout(t, body, 0)
}

func fixtureTimeout(t *testing.T, body string, timeout time.Duration) (*irippybox.Session, string) {
	t.Helper()
	dir := t.TempDir()
	binary := filepath.Join(dir, "test cli")
	script := "#!/bin/sh\nset -eu\nprintf '%s\\n' \"$@\" >> args\n" + body
	if err := os.WriteFile(binary, []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS == "windows" {
		self, err := os.Executable()
		if err != nil {
			t.Fatal(err)
		}
		program, err := os.ReadFile(self)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(binary+".exe", program, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	return open(t, irippybox.Options{
		Dir: dir, Name: "-owner", Timeout: timeout,
		Env: environment(dir, "IRIPPYBOX_BIN="+binary, "PRIVATE=keep-private"),
	}), dir
}

func TestLanguageSelection(t *testing.T) {
	s, dir := fixture(t, `if test "$3" = exec; then cat > cell; fi
printf '%s\n' '{"ok":true,"text":"42"}'
`)
	ctx := context.Background()
	if _, err := s.Kernel(irippybox.Go).Execute(ctx, "n := 42"); err != nil {
		t.Fatal(err)
	}
	k := s.Kernel(irippybox.Rust)
	if value, err := k.Execute(ctx, "let x = 42;"); err != nil || value != "42" {
		t.Fatal(value, err)
	}
	if _, err := k.Inspect(ctx, "-x"); err != nil {
		t.Fatal(err)
	}
	if _, err := k.Interrupt(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := k.Reset(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := k.Doctor(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Languages(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Kernel("invalid").Execute(ctx, "ignored"); err == nil {
		t.Fatal("unsupported language accepted")
	}
	args, err := os.ReadFile(filepath.Join(dir, "args"))
	prefix := "--session=-owner\n--json\n"
	want := prefix + "exec\n--lang\ngo\n-\n" +
		prefix + "exec\n--lang\nrust\n-\n" + prefix + "inspect\n--lang\nrust\n--\n-x\n" +
		prefix + "interrupt\n--lang\nrust\n" + prefix + "reset\n--lang\nrust\n" +
		prefix + "doctor\n--lang\nrust\n" + prefix + "doctor\n--languages\n"
	if err != nil || string(args) != want {
		t.Fatalf("unexpected argv %q %v", args, err)
	}
	if cell, err := os.ReadFile(filepath.Join(dir, "cell")); err != nil || string(cell) != "let x = 42;" {
		t.Fatal("source not sent through stdin")
	}
}

func TestCredentialAndCodeStayOnStdin(t *testing.T) {
	s, dir := fixture(t, `cat > "$3.input"
printf '%s\n' '{"ok":true,"text":"accepted"}'
`)
	ctx := context.Background()
	code, grant := "print('value')\n# second line", strings.Repeat("ab", 32)
	for _, label := range []string{grant, strings.ToUpper(grant), " " + grant, "bad label"} {
		if _, err := s.Route(ctx, label, grant); err == nil || strings.Contains(err.Error(), label) {
			t.Fatal("unsafe route label")
		}
		if _, err := s.Start(ctx, "true", label); err == nil || strings.Contains(err.Error(), label) {
			t.Fatal("unsafe job route label")
		}
	}
	if _, err := s.Execute(ctx, code); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Route(ctx, "-check", grant); err != nil {
		t.Fatal(err)
	}
	if _, err := s.BG(ctx, "--command", "-check"); err != nil {
		t.Fatal(err)
	}
	for file, want := range map[string]string{
		"args": "--session=-owner\n--json\nexec\n-\n" +
			"--session=-owner\n--json\nroute\n--\n-check\n" +
			"--session=-owner\n--json\nbg\n--route=-check\n--\n--command\n",
		"exec.input":  code,
		"route.input": grant,
		"bg.input":    "",
	} {
		if data, err := os.ReadFile(filepath.Join(dir, file)); err != nil || string(data) != want {
			t.Fatalf("unexpected request in %s", file)
		}
	}
	if strings.Contains(fmt.Sprintf("%+v %#v", s, s), "keep-private") {
		t.Fatal("session formatting disclosed a child environment variable")
	}
}

func TestBadRepliesDoNotExposeGrantsOrRepeatRegistration(t *testing.T) {
	grant := strings.Repeat("ab", 32)
	for _, body := range []string{
		`cat >&2; printf invalid; exit 1`,
		`cat; exit 1`,
		`printf '{"ok":false,"text":"%s"}' "$(cat)"; exit 1`,
		`printf '{"ok":true,"route":"%s","text":"ok"}' "$(cat)"`,
	} {
		s, dir := fixture(t, body)
		reply, err := s.Route(context.Background(), "check", grant)
		if err == nil || strings.Contains(fmt.Sprintf("%+v %#v", reply, err), grant) {
			t.Fatal("accepted an invalid route reply or leaked the credential")
		}
		args, err := os.ReadFile(filepath.Join(dir, "args"))
		if err != nil || strings.Count(string(args), "--json") != 1 {
			t.Fatal("route registration repeated after an uncertain response")
		}
	}
}

func TestCancellationOnlyDisconnectsThisRequest(t *testing.T) {
	s, dir := fixture(t, "cd /; exec sleep 30") // Windows removes no folder that is in use.
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := s.Start(cancelled, "ignored"); !errors.Is(err, context.Canceled) {
		t.Fatalf("pre-cancelled start: %v", err)
	}
	ctx, stop := context.WithTimeout(context.Background(), time.Second)
	defer stop()
	if _, err := s.Execute(ctx, "pass"); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("cell timeout: %v", err)
	}
	args, err := os.ReadFile(filepath.Join(dir, "args"))
	if err != nil || string(args) != "--session=-owner\n--json\nexec\n-\n" {
		t.Fatal("unexpected submission, retry or session-wide interruption")
	}
}

func TestMalformedAndRefusedJobs(t *testing.T) {
	ctx := context.Background()
	s, dir := fixture(t, `printf '{"ok":false,"text":"busy","retry_after_ms":500}'; exit 1`)
	_, err := s.Start(ctx, "true")
	var rejected *irippybox.CommandError
	if !errors.As(err, &rejected) || rejected.Reply.RetryAfterMS != 500 {
		t.Fatalf("lost backoff: %v", err)
	}
	if args, err := os.ReadFile(filepath.Join(dir, "args")); err != nil || strings.Count(string(args), "--json") != 1 {
		t.Fatal("retried a rejected job")
	}
	for _, data := range []string{
		`{"id":1,"text":"no ok"}`,
		`{"ok":true,"text":"no ID"}`,
		`{"ok":true,"text":"bad status","id":1,"run_id":"run","status":"unknown"}`,
		`{"ok":true,"text":"missing run ID","id":1,"status":"completed"}`,
		`{"ok":true,"text":"wrong job","id":2,"status":"completed"}`,
	} {
		client, _ := fixture(t, "printf '%s' '"+data+"'")
		handle, err := client.Job(1)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := handle.Wait(ctx); err == nil {
			t.Fatalf("accepted malformed job metadata: %s", data)
		}
	}
}

func TestCommandErrorDisplaysOnlyRecognizedCodes(t *testing.T) {
	for _, code := range []string{
		"job_not_found", "job_not_running", "run_changed", "busy", "no_session", "reference_unavailable",
		"cell_error", "interrupted", "worker_lost", "guard_unsupported", "busy-private", "",
	} {
		body := `printf '%s' '{"ok":false,"text":"private message","error_code":"` + code + `"}'; exit 1`
		s, _ := fixture(t, body)
		reply, err := s.Jobs(context.Background())
		var rejected *irippybox.CommandError
		if !errors.As(err, &rejected) || rejected.Reply.ErrorCode != code || reply.ErrorCode != code {
			t.Fatalf("lost CLI error code %q", code)
		}
		want := "irippybox jobs failed"
		if code != "" && code != "busy-private" {
			want += " (" + code + ")"
		}
		if err.Error() != want || fmt.Sprintf("%#v", err) != want {
			t.Fatalf("unsafe or missing error details for %q", code)
		}
	}
}

func TestClosePrefersErrorCodeAndRecognizesLegacyCLI(t *testing.T) {
	for _, tc := range []struct {
		name    string
		reply   string
		success bool
	}{
		{"coded", `{"ok":false,"text":"already gone","error_code":"no_session"}`, true},
		{"legacy", `{"ok":false,"text":"no active session 'test' in this directory"}`, true},
		{"busy", `{"ok":false,"text":"no active session 'test'","error_code":"busy"}`, false},
		{"unknown", `{"ok":false,"text":"no active session 'test'","error_code":"new_code"}`, false},
		{"blank", `{"ok":false,"text":"no active session 'test'","error_code":""}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, dir := fixture(t, `if [ "$3" = jobs ] || [ -f tried ]; then
  echo '{"ok":true,"text":"ok"}'
  exit 0
fi
: > tried
cat <<'REPLY'
`+tc.reply+`
REPLY
exit 1`)
			s := open(t, irippybox.Options{
				Binary: filepath.Join(dir, "test cli"), Dir: dir, Env: environment(dir),
			})
			if _, err := s.Jobs(context.Background()); err != nil {
				t.Fatal(err)
			}
			if err := s.Close(); (err == nil) != tc.success {
				t.Fatalf("unexpected close result: %v", err)
			}
			if _, err := s.Jobs(context.Background()); errors.Is(err, irippybox.ErrClosed) != tc.success {
				t.Fatalf("unexpected handle state after close: %v", err)
			}
		})
	}
}

func TestMissingBinaryOrDirectoryPointsToConfiguration(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "missing")
	_, err := irippybox.New(irippybox.Options{Binary: missing})
	if err == nil || !strings.Contains(err.Error(), "IRIPPYBOX_BIN") {
		t.Fatalf("missing executable: %v", err)
	}
	s := open(t, irippybox.Options{Binary: os.Args[0], Dir: missing, Name: "named"})
	_, err = s.Jobs(context.Background())
	if !errors.Is(err, os.ErrNotExist) || !strings.Contains(err.Error(), "Options.Dir") {
		t.Fatalf("missing directory: %v", err)
	}
}

func TestStopRacingNamedCloseNeverClaimsAnUnsentStop(t *testing.T) {
	s, dir := fixture(t, `echo '{"ok":true,"text":"stopped"}'`)
	start := make(chan struct{})
	closed := make(chan error, 1)
	go func() {
		<-start
		closed <- s.Close()
	}()
	close(start)
	stopped := s.Stop(context.Background())
	if err := <-closed; err != nil && !errors.Is(err, irippybox.ErrClosed) {
		t.Fatal(err)
	}
	args, err := os.ReadFile(filepath.Join(dir, "args"))
	switch {
	case stopped == nil:
		if err != nil || string(args) != "--session=-owner\n--json\nstop\n" {
			t.Fatalf("Stop succeeded without stopping: %q %v", args, err)
		}
	case errors.Is(stopped, irippybox.ErrClosed):
		if !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("detached handle issued a command: %q %v", args, err)
		}
	default:
		t.Fatal(stopped)
	}
}

const (
	running  = `{"ok":true,"text":"pending","id":7,"run_id":"first","status":"running","returncode":null`
	finished = `{"ok":true,"text":"done","id":7,"run_id":"first","status":"completed","returncode":0}`
)

// Each CLI invocation consumes exactly one reply. Additional requests fail immediately.
func sequence(replies ...string) string {
	var script strings.Builder
	// The arithmetic removes the spaces that wc prints on macOS.
	script.WriteString("printf '%s\\n' \"$*\" >> calls\ncase $(($(wc -l < calls))) in\n")
	for i, data := range replies {
		fmt.Fprintf(&script, "%d) echo '%s' ;;\n", i+1, data)
	}
	return script.String() + "*) exit 2 ;;\nesac\n"
}

func calls(t *testing.T, dir string) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, "calls"))
	if err != nil {
		t.Fatal(err)
	}
	return strings.ReplaceAll(string(data), "--session=-owner --json ", "")
}

func TestWaitUsesAdvertisedIntervalsWithoutResubmitting(t *testing.T) {
	s, dir := fixture(t, sequence(
		running+"}",
		running+`,"max_wait_ms":6500}`,
		running+`,"max_wait_ms":750}`,
		finished,
	))
	ctx := context.Background()
	job, err := s.Start(ctx, "true")
	if err != nil {
		t.Fatal(err)
	}
	if r, err := job.Wait(ctx); err != nil || r.Status != irippybox.Completed {
		t.Fatalf("completion: %+v %v", r, err)
	}
	want := "bg -- true\nresult 7\nresult 7 --wait-ms 5000\nresult 7 --wait-ms 750\n"
	if got := calls(t, dir); got != want {
		t.Fatalf("expected one submit, one probe and two waits, got %q", got)
	}
}

func TestWaitBudgetsForContextAndCLITimeouts(t *testing.T) {
	for _, tc := range []struct {
		name           string
		call, deadline time.Duration
	}{
		{"context", 30 * time.Second, 2 * time.Second},
		{"CLI", 2 * time.Second, 30 * time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, dir := fixtureTimeout(t, sequence(running+`,"max_wait_ms":5000}`, finished), tc.call)
			job, err := s.Job(7)
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), tc.deadline)
			defer cancel()
			if _, err := job.Wait(ctx); err != nil {
				t.Fatal(err)
			}
			got := calls(t, dir)
			ms, err := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(got, "result 7\nresult 7 --wait-ms "), "\n"))
			if err != nil || ms < 1 || ms > 1000 {
				t.Fatalf("expected a wait within half of the shorter budget, got %q", got)
			}
		})
	}
}

func TestWaitAbandonsOnlyThePendingRequest(t *testing.T) {
	s, dir := fixture(t, `printf '%s\n' "$*" >> calls
if [ "${5-}" = "--wait-ms" ]; then cd /; exec sleep 30; fi
echo '`+running+`,"max_wait_ms":5000}'`)
	job, err := s.Job(7)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if _, err := job.Wait(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("wait deadline: %v", err)
	}
	if r, err := job.Result(context.Background()); err != nil || r.Status != irippybox.Running {
		t.Fatalf("lost job after deadline: %+v %v", r, err)
	}
	got := calls(t, dir)
	if !strings.HasPrefix(got, "result 7\nresult 7 --wait-ms ") || !strings.HasSuffix(got, "\nresult 7\n") ||
		strings.Count(got, "\n") != 3 {
		t.Fatalf("unexpected requests after timeout: %q", got)
	}
}

func TestWaitFallsBackWhenHintIsMissingOrInvalid(t *testing.T) {
	for _, hint := range []string{"", `,"max_wait_ms":-1`, `,"max_wait_ms":"5000"`, `,"max_wait_ms":true`} {
		s, dir := fixture(t, sequence(running+hint+"}", finished))
		job, err := s.Job(7)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := job.Wait(context.Background()); err != nil {
			t.Fatalf("hint %q: %v", hint, err)
		}
		if got := calls(t, dir); got != "result 7\nresult 7\n" {
			t.Fatalf("sent unsupported options for %q: %q", hint, got)
		}
	}
}

func TestWaitRejectsReusedJobID(t *testing.T) {
	replaced := strings.Replace(finished, "first", "second", 1)
	for _, launch := range []bool{false, true} {
		s, dir := fixture(t, sequence(running+`,"max_wait_ms":5000}`, replaced))
		ctx := context.Background()
		var job *irippybox.Job
		var err error
		if launch {
			job, err = s.Start(ctx, "true")
		} else {
			job, err = s.Job(7)
		}
		if err != nil {
			t.Fatal(err)
		}
		if _, err := job.Wait(ctx); !errors.Is(err, irippybox.ErrJobChanged) {
			t.Fatalf("accepted a different run after %q: %v", calls(t, dir), err)
		}
	}
}

func TestGuardedJobRequests(t *testing.T) {
	ctx := context.Background()
	s, dir := fixture(t, sequence(
		running+`,"run_id_guard":true}`,
		running+`,"max_wait_ms":5000}`, finished,
		finished, finished, finished, finished,
		strings.TrimSuffix(finished, "}")+`,"receipt":{"job_id":7,"run_id":"first"}}`,
		`{"ok":true,"text":"shared","reference":"private"}`,
		`{"ok":false,"text":"different run","error_code":"run_changed"}`,
	))
	job, err := s.Start(ctx, "true")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := job.Wait(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := job.Tail(ctx, 2, irippybox.Stdout); err != nil {
		t.Fatal(err)
	}
	if _, err := job.Grep(ctx, "signal", irippybox.Stderr); err != nil {
		t.Fatal(err)
	}
	if _, err := job.Lines(ctx, 1, 2, irippybox.Stdout); err != nil {
		t.Fatal(err)
	}
	if _, err := job.Read(ctx, 0, 8, irippybox.Stdout); err != nil {
		t.Fatal(err)
	}
	if _, err := job.Receipt(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := job.Share(ctx, "reader", time.Minute); err != nil {
		t.Fatal(err)
	}
	_, err = job.Cancel(ctx)
	var rejected *irippybox.CommandError
	if !errors.Is(err, irippybox.ErrJobChanged) || !errors.As(err, &rejected) ||
		rejected.Reply.ErrorCode != irippybox.CodeRunChanged {
		t.Fatalf("lost typed stale-handle error: %v", err)
	}
	want := `bg -- true
result 7 --run-id=first
result 7 --run-id=first --wait-ms 5000
result 7 --run-id=first --tail 2
result 7 --run-id=first --grep=signal --stderr
result 7 --run-id=first --start 1 --end 2
result 7 --run-id=first --offset 0 --limit 8
receipt 7 --run-id=first
share 7 --run-id=first --to=reader --ttl 60
cancel 7 --run-id=first
`
	if got := calls(t, dir); got != want {
		t.Fatalf("a job request lost its run ID or retried: %q", got)
	}
}

func TestNumericHandleBindsOnFirstRead(t *testing.T) {
	ctx := context.Background()
	s, dir := fixture(t, sequence(
		running+`,"run_id_guard":true}`, finished, finished,
		`{"ok":true,"text":"cancelled"}`,
	))
	job, err := s.Job(7)
	if err != nil {
		t.Fatal(err)
	}
	status, err := job.Result(ctx)
	if err != nil {
		t.Fatal(err)
	}
	recovered, err := s.JobFrom(status.JobInfo)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := job.Result(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := recovered.Result(ctx); err != nil {
		t.Fatal(err)
	}
	bare, err := s.Job(8)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := bare.Cancel(ctx); err != nil {
		t.Fatal(err)
	}
	want := "result 7\nresult 7 --run-id=first\nresult 7 --run-id=first\ncancel 8\n"
	if got := calls(t, dir); got != want {
		t.Fatalf("unexpected reattachment or bare-ID request: %q", got)
	}
}

func TestLegacyJobRefusesReusedRunBeforeMutation(t *testing.T) {
	ctx := context.Background()
	replaced := strings.Replace(finished, "first", "second", 1)
	wrongReceipt := strings.TrimSuffix(finished, "}") + `,"receipt":{"job_id":7,"run_id":"second"}}`
	s, dir := fixture(t, sequence(running+"}", replaced, replaced, replaced, wrongReceipt))
	job, err := s.Start(ctx, "true")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := job.Cancel(ctx); !errors.Is(err, irippybox.ErrJobChanged) {
		t.Fatalf("cancelled a different run: %v", err)
	}
	if _, err := job.Share(ctx, "reader", time.Minute); !errors.Is(err, irippybox.ErrJobChanged) {
		t.Fatalf("shared a different run: %v", err)
	}
	if r, err := job.Tail(ctx, 2, irippybox.Stdout); !errors.Is(err, irippybox.ErrJobChanged) || r.Text != "" {
		t.Fatalf("returned another run's output: %+v %v", r, err)
	}
	if r, err := job.Receipt(ctx); !errors.Is(err, irippybox.ErrJobChanged) || r.Receipt != nil {
		t.Fatalf("returned another run's receipt: %+v %v", r, err)
	}
	want := "bg -- true\nresult 7\nresult 7\nresult 7 --tail 2\nreceipt 7\n"
	if got := calls(t, dir); got != want {
		t.Fatalf("unexpected legacy mutation or retry: %q", got)
	}
}
