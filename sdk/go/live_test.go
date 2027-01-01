package irippybox_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	irippybox "github.com/horus14-wq/irippybox/sdk/go"
)

func workspace(t *testing.T) (irippybox.Options, context.Context) {
	t.Helper()
	// The path of a socket has a limit, and t.TempDir puts the name of the test into it.
	dir, err := os.MkdirTemp("", "go-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Error(err)
		}
	})
	binary := os.Getenv("IRIPPYBOX_BIN")
	if binary == "" {
		const debug = "../../target/debug/irippybox"
		if _, err := os.Stat(debug); err == nil {
			binary = debug
		}
	}
	python := os.Getenv("IRIPPYBOX_PYTHON")
	if python == "" {
		if python, err = exec.LookPath("python3"); err != nil {
			t.Fatal(err)
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	t.Cleanup(cancel)
	return irippybox.Options{
		Dir:    dir,
		Binary: binary,
		Env:    environment(dir, "IRIPPYBOX_PYTHON="+python),
	}, ctx
}

// environment keeps routes, storage and settings of this user out of the tests.
func environment(home string, extra ...string) []string {
	if runtime.GOOS != "windows" {
		return append([]string{"HOME=" + home, "PATH=/usr/bin:/bin"}, extra...)
	}
	data := filepath.Join(home, "AppData")
	return append([]string{
		"USERPROFILE=" + home, "APPDATA=" + filepath.Join(data, "Roaming"), "LOCALAPPDATA=" + filepath.Join(data, "Local"),
		"PATH=" + os.Getenv("PATH"),
	}, extra...)
}

func TestLiveLanguageSelection(t *testing.T) {
	opts, ctx := workspace(t)
	path, err := exec.LookPath("node")
	if err != nil {
		t.Skip("install Node.js for the live kernel check")
	}
	opts.Env = append(opts.Env, "IRIPPYBOX_NODE="+path)
	s := open(t, opts)
	js := s.Kernel(irippybox.JavaScript)
	report, err := js.Doctor(ctx)
	if err != nil || !report.Languages[irippybox.JavaScript].Available {
		if strings.Contains(report.Text, "too old") {
			t.Skip("Node.js 22.13+ required")
		}
		t.Fatalf("language report: %v %v", report, err)
	}
	if _, err := s.Execute(ctx, "x = 13"); err != nil {
		t.Fatal(err)
	}
	if _, err := js.Execute(ctx, "const x = 42"); err != nil {
		t.Fatal(err)
	}
	if r, err := js.Inspect(ctx, "x"); err != nil || r.Text != "42" {
		t.Fatal(r, err)
	}
	if _, err := s.Kernel(irippybox.TypeScript).Reset(ctx); err != nil {
		t.Fatal(err)
	}
	if x, err := js.Execute(ctx, "typeof x"); err != nil || x != "'undefined'" {
		t.Fatal(x, err)
	}
	if x, err := s.Execute(ctx, "x"); err != nil || x != "13" {
		t.Fatal(x, err)
	}
}

func open(t *testing.T, opts irippybox.Options) *irippybox.Session {
	t.Helper()
	s, err := irippybox.New(opts)
	if err != nil {
		t.Fatalf("set IRIPPYBOX_BIN to a local CLI executable: %v", err)
	}
	t.Cleanup(func() {
		if err := s.Close(); err != nil {
			t.Errorf("cleanup: %v", err)
		}
	})
	return s
}

func TestSessionOwnershipAndCellErrors(t *testing.T) {
	opts, ctx := workspace(t)
	owner := open(t, opts)
	info, err := owner.Doctor(ctx)
	if err != nil || info.Session != owner.Name() || info.Interpreter == "" {
		t.Fatalf("doctor: %+v %v", info, err)
	}
	if _, err := owner.Execute(ctx, "n = 6\nanswer = 7*n"); err != nil {
		t.Fatal(err)
	}
	opts.Name = owner.Name()
	peer := open(t, opts)
	if got, err := peer.Execute(ctx, "print(answer)"); err != nil || strings.TrimSpace(got) != "42" {
		t.Fatalf("shared cell: %q %v", got, err)
	}
	if err := peer.Close(); err != nil {
		t.Fatal(err)
	}
	if err := peer.Stop(ctx); !errors.Is(err, irippybox.ErrClosed) {
		t.Fatalf("Stop on detached peer: %v", err)
	}
	if _, err := peer.Jobs(ctx); !errors.Is(err, irippybox.ErrClosed) {
		t.Fatalf("closed handle: %v", err)
	}
	inspection, err := owner.Inspect(ctx, "")
	if err != nil || len(inspection.Symbols) < 2 {
		t.Fatalf("owner lost state: %+v %v", inspection, err)
	}
	if _, err := owner.Reset(ctx); err != nil {
		t.Fatal(err)
	}
	cell, err := owner.ExecuteResult(ctx, "print(answer)")
	var rejected *irippybox.CommandError
	if !errors.As(err, &rejected) || cell.OK || !strings.Contains(cell.Text, "NameError") || rejected.Reply.Text != cell.Text {
		t.Fatalf("failed cell lost its reply: %+v %v", cell, err)
	}
	if err := owner.Close(); err != nil {
		t.Fatal(err)
	}
	if names, err := open(t, opts).Sessions(ctx); err != nil || slices.Contains(names, opts.Name) {
		t.Fatalf("session still active: %v %v", names, err)
	}
}

func TestJobSelectionsAndPrivateReceipt(t *testing.T) {
	opts, ctx := workspace(t)
	owner, reader := open(t, opts), open(t, opts)
	job, err := owner.Start(ctx, `printf 'one\ntwo\n'; echo '--- FAIL' >&2; exit 7`)
	if err != nil {
		t.Fatal(err)
	}
	attached, err := owner.Job(job.ID())
	if err != nil {
		t.Fatal(err)
	}
	done, err := attached.Wait(ctx)
	if err != nil || done.Status != irippybox.Failed || done.ReturnCode == nil || *done.ReturnCode != 7 {
		t.Fatalf("failed shell job: %+v %v", done, err)
	}
	if jobs, err := owner.Jobs(ctx); err != nil || len(jobs.Jobs) != 1 || jobs.Jobs[0].RunID != done.RunID {
		t.Fatalf("job list: %+v %v", jobs, err)
	}
	tail, err := job.Tail(ctx, 1, irippybox.Stdout)
	if err != nil || tail.SelectionTruncated || !slices.Equal(tail.Lines, []irippybox.Line{{Line: 2, Text: "two"}}) {
		t.Fatalf("tail: %+v %v", tail, err)
	}
	first, err := job.Lines(ctx, 1, 1, irippybox.Stdout)
	if err != nil || first.Text != "one" {
		t.Fatalf("lines: %+v %v", first, err)
	}
	matches, err := job.Grep(ctx, "--- FAIL", irippybox.Stderr)
	if err != nil || matches.Text != "--- FAIL" {
		t.Fatalf("grep: %+v %v", matches, err)
	}
	chunk, err := job.Read(ctx, 1, 2, irippybox.Stdout)
	if err != nil || chunk.Gap || string(chunk.Data) != "ne" || chunk.NextOffset != 3 || !chunk.PartialLine {
		t.Fatalf("bytes: %+v %v", chunk, err)
	}
	local, err := job.Receipt(ctx)
	if err != nil || local.Receipt == nil || local.Receipt.RunID != done.RunID || !local.Receipt.Evidence.Stdout.CaptureComplete {
		t.Fatalf("receipt: %+v %v", local, err)
	}
	if _, err := reader.Execute(ctx, "pass"); err != nil {
		t.Fatal(err)
	}
	grant, err := job.Share(ctx, reader.Name(), time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	shared, err := reader.OpenResult(ctx, grant.Reference)
	if err != nil || shared.Receipt == nil || shared.Receipt.RunID != done.RunID || strings.Contains(shared.Text, "--- FAIL") {
		t.Fatalf("shared receipt: %+v %v", shared, err)
	}
	if _, err := owner.Revoke(ctx, grant.Reference); err != nil {
		t.Fatal(err)
	}
	if _, err := reader.OpenResult(ctx, grant.Reference); err == nil {
		t.Fatal("revoked reference remained accessible")
	}
	events, err := owner.Audit(ctx)
	if err != nil || len(events) != 3 || events[2].Action != "revoked" {
		t.Fatalf("audit: %+v %v", events, err)
	}
}

func TestOutputGapAndCompleteTail(t *testing.T) {
	opts, ctx := workspace(t)
	s := open(t, opts)
	job, err := s.Start(ctx, "head -c 1200000 /dev/zero && echo && echo done")
	if err != nil {
		t.Fatal(err)
	}
	if done, err := job.Wait(ctx); err != nil || !done.StdoutTruncated {
		t.Fatalf("expected bounded capture: %+v %v", done, err)
	}
	tail, err := job.Tail(ctx, 1, irippybox.Stdout)
	if err != nil || !tail.StdoutTruncated || tail.SelectionTruncated || tail.Text != "done" {
		t.Fatalf("complete tail: %+v %v", tail, err)
	}
	r, err := job.Receipt(ctx)
	if err != nil || r.Receipt == nil || len(r.Receipt.Evidence.Stdout.Gaps) != 1 {
		t.Fatalf("missing gap: %+v %v", r, err)
	}
	gap := r.Receipt.Evidence.Stdout.Gaps[0]
	chunk, err := job.Read(ctx, gap.Start, 1, irippybox.Stdout)
	if err != nil || !chunk.Gap || chunk.Offset != gap.End || chunk.NextOffset != gap.End+1 ||
		len(chunk.Data) != 1 || chunk.Data[0] != 0 {
		t.Fatalf("cursor did not advance over the gap: %+v %v", chunk, err)
	}
}

func TestWaitDeadlineLeavesJobRunning(t *testing.T) {
	opts, ctx := workspace(t)
	s := open(t, opts)
	job, err := s.Start(ctx, "exec sleep 30")
	if err != nil {
		t.Fatal(err)
	}
	short, cancel := context.WithTimeout(ctx, 50*time.Millisecond)
	defer cancel()
	if _, err := job.Wait(short); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("bounded wait: %v", err)
	}
	if current, err := job.Result(ctx); err != nil || current.Status != irippybox.Running {
		t.Fatalf("wait changed the job: %+v %v", current, err)
	}
	waited := make(chan error, 1)
	go func() {
		done, err := job.Wait(ctx)
		if err == nil && done.Status != irippybox.Cancelled {
			err = fmt.Errorf("unexpected status after cancellation: %s", done.Status)
		}
		waited <- err
	}()
	if _, err := job.Cancel(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-waited; err != nil {
		t.Fatalf("explicit cancel: %v", err)
	}
}

func TestStopAndResumeNamedSession(t *testing.T) {
	opts, ctx := workspace(t)
	opts.Name = "-saved"
	opts.Env = append(opts.Env, "IRIPPYBOX_STATE_DIR="+filepath.Join(opts.Dir, "archive"))
	attach := func() *irippybox.Session {
		s := open(t, opts)
		t.Cleanup(func() {
			stop, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := s.Stop(stop); err != nil {
				t.Errorf("stop named session: %v", err)
			}
		})
		return s
	}
	first := attach()
	if _, err := first.Execute(ctx, "transient = 1"); err != nil {
		t.Fatal(err)
	}
	job, err := first.Start(ctx, "echo archived")
	if err != nil {
		t.Fatal(err)
	}
	run, err := job.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := first.Progress(ctx, "Finished"); err != nil {
		t.Fatal(err)
	}
	if err := first.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	next := attach()
	state, err := next.Resume(ctx)
	if err != nil || !state.Persistent || len(state.Progress) != 1 || state.Progress[0].Message != "Finished" ||
		len(state.Jobs) != 1 || state.Jobs[0].RunID != run.RunID {
		t.Fatalf("archive did not resume: %+v %v", state, err)
	}
	if value, err := next.Execute(ctx, "print('transient' in globals())"); err != nil || strings.TrimSpace(value) != "False" {
		t.Fatalf("old Python state still live: %q %v", value, err)
	}
}

func TestReusedJobNumberAfterRestart(t *testing.T) {
	opts, ctx := workspace(t)
	owner, reader := open(t, opts), open(t, opts)
	if _, err := reader.Execute(ctx, "pass"); err != nil {
		t.Fatal(err)
	}
	old, err := owner.Start(ctx, "echo original")
	if err != nil {
		t.Fatal(err)
	}
	original, err := old.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	// Stop from a peer so the owner's existing handles survive the session restart.
	opts.Name = owner.Name()
	if err := open(t, opts).Stop(ctx); err != nil {
		t.Fatal(err)
	}
	replacement, err := owner.Start(ctx, "exec sleep 30")
	if err != nil {
		t.Fatal(err)
	}
	current, err := replacement.Result(ctx)
	if err != nil || current.ID != original.ID || current.RunID == original.RunID {
		t.Fatalf("expected a reused job number with a fresh run ID: %+v %v", current, err)
	}
	check := func(operation string, err error) {
		t.Helper()
		if !errors.Is(err, irippybox.ErrJobChanged) {
			t.Fatalf("%s accepted a different run: %v", operation, err)
		}
		var rejected *irippybox.CommandError
		if original.RunIDGuard && (!errors.As(err, &rejected) || rejected.Reply.ErrorCode != irippybox.CodeRunChanged) {
			t.Fatalf("%s missed supervisor's run_changed: %v", operation, err)
		}
	}
	_, err = old.Result(ctx)
	check("result", err)
	_, err = old.Tail(ctx, 1, irippybox.Stdout)
	check("tail", err)
	_, err = old.Receipt(ctx)
	check("receipt", err)
	_, err = old.Share(ctx, reader.Name(), time.Minute)
	check("share", err)
	_, err = old.Cancel(ctx)
	check("cancel", err)
	if r, err := replacement.Result(ctx); err != nil || r.Status != irippybox.Running {
		t.Fatalf("stale handle affected the replacement: %+v %v", r, err)
	}
	if _, err := replacement.Cancel(ctx); err != nil {
		t.Fatal(err)
	}
}

func TestRecipesCoverageAndHandoff(t *testing.T) {
	opts, ctx := workspace(t)
	dir := filepath.Join(opts.Dir, ".irippybox", "recipes")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	for name, data := range map[string]string{
		"-recipe.py":  "import json\nprint(json.dumps(args))\n",
		"-check.json": `{"command":"touch checked && echo 'ok one' && echo 'skip two'","expected_checks":["one","two"]}`,
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	s := open(t, opts)
	arguments := []string{"--session", "other", "--", "", "two words", "$(touch unexpected)"}
	cell, err := s.Run(ctx, "-recipe", arguments...)
	var actual []string
	if err != nil || json.Unmarshal([]byte(cell.Text), &actual) != nil || !slices.Equal(actual, arguments) {
		t.Fatalf("literal recipe arguments: %q %v", cell.Text, err)
	}
	if desc, err := s.Describe(ctx, "-check"); err != nil || len(desc.Recipe.ExpectedChecks) != 2 {
		t.Fatalf("describe: %+v %v", desc, err)
	}
	if _, err := os.Stat(filepath.Join(opts.Dir, "checked")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("preview executed the command")
	}
	check, err := s.Verify(ctx, "-check", irippybox.VerifyOptions{Wait: true, Fresh: true})
	var rejected *irippybox.CommandError
	if !errors.As(err, &rejected) || check.Status != irippybox.Completed || check.Receipt == nil ||
		check.Receipt.Checks.Verdict != "incomplete" || check.Receipt.Checks.Observations["two"] != "skipped" {
		t.Fatalf("incomplete verification: %+v %v", check, err)
	}
	if _, err := s.Progress(ctx, "Checked coverage"); err != nil {
		t.Fatal(err)
	}
	note := irippybox.Handoff{
		Summary:       "-summary",
		Evidence:      []string{fmt.Sprintf("job:%d", check.ID)},
		Decisions:     []string{"-decision"},
		OpenQuestions: []string{"-question"},
		NextAction:    "touch unexpected",
	}
	if _, err := s.Handoff(ctx, note); err != nil {
		t.Fatal(err)
	}
	state, err := s.Resume(ctx)
	if err != nil || state.Handoff == nil || state.Handoff.Summary != note.Summary || len(state.Progress) != 1 ||
		!slices.Equal(state.Handoff.OpenQuestions, note.OpenQuestions) || len(state.Handoff.References) != 1 ||
		state.Handoff.References[0].RunID != check.RunID {
		t.Fatalf("resume: %+v %v", state, err)
	}
	if _, err := os.Stat(filepath.Join(opts.Dir, "unexpected")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("an argument or a proposed action was executed")
	}
}
