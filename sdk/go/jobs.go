package irippybox

import (
	"context"
	"errors"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Status describes execution of a shell command independently of whether a CLI call succeeded.
type Status string

// A job runs until it reaches one of the four terminal states.
const (
	Running     Status = "running"
	Completed   Status = "completed"
	Failed      Status = "failed"
	Cancelled   Status = "cancelled"
	Interrupted Status = "interrupted"
)

// Notice tracks delivery of a private completion report. It contains no producer credential.
type Notice struct {
	Route      string  `json:"route"`
	State      string  `json:"state"`
	Update     string  `json:"update"`
	Report     string  `json:"report"`
	Attempts   uint64  `json:"attempts"`
	At         *uint64 `json:"at"`
	DeadlineMS uint64  `json:"deadline_ms"`
}

// JobInfo is a snapshot. Timestamps are Unix milliseconds and unknown exit codes or durations are nil.
type JobInfo struct {
	ID              uint64  `json:"id"`
	RunID           string  `json:"run_id"`
	RunIDGuard      bool    `json:"run_id_guard"`
	Status          Status  `json:"status"`
	ReturnCode      *int    `json:"returncode"`
	StartedAt       uint64  `json:"started_at"`
	UpdatedAt       uint64  `json:"updated_at"`
	FinishedAt      *uint64 `json:"finished_at"`
	DurationMS      *uint64 `json:"duration_ms"`
	StdoutLines     uint64  `json:"stdout_lines"`
	StderrLines     uint64  `json:"stderr_lines"`
	StdoutTruncated bool    `json:"stdout_truncated"`
	StderrTruncated bool    `json:"stderr_truncated"`
	Notice          *Notice `json:"notice"`
}

// JobList reports the session's retained jobs and any active output budget.
type JobList struct {
	Reply
	Jobs []JobInfo `json:"jobs"`
}

// Line preserves a selected line's original one-based position in the stream.
type Line struct {
	Line uint64 `json:"line"`
	Text string `json:"text"`
}

// WaitLimit is the supervisor's advertised maximum wait in milliseconds. Zero selects local backoff.
type WaitLimit uint64

// UnmarshalJSON ignores malformed wait hints so a usable status reply remains readable.
func (limit *WaitLimit) UnmarshalJSON(raw []byte) error {
	ms, err := strconv.ParseUint(string(raw), 10, 64)
	if err != nil {
		ms = 0
	}
	*limit = WaitLimit(ms)
	return nil
}

// Result includes the fields for the requested selection, receipt or verification.
// Read decodes data_base64 into Data. Gap signals skipped bytes before Offset.
type Result struct {
	Reply
	JobInfo
	Lines              []Line    `json:"lines"`
	SelectionTruncated bool      `json:"selection_truncated"`
	Data               []byte    `json:"data_base64"`
	Offset             uint64    `json:"offset"`
	NextOffset         uint64    `json:"next_offset"`
	TotalBytes         uint64    `json:"total_bytes"`
	Gap                bool      `json:"gap"`
	EOF                bool      `json:"eof"`
	PartialLine        bool      `json:"partial_line"`
	Receipt            *Receipt  `json:"receipt"`
	Joined             bool      `json:"joined"`
	Reused             bool      `json:"reused"`
	MaxWaitMS          WaitLimit `json:"max_wait_ms"`
}

// Job is a concurrent handle scoped to one session. A known run stays bound across calls.
type Job struct {
	session *Session
	id      uint64
	mu      sync.Mutex
	runID   string
	guard   bool
}

// ID returns the session-local identifier for reattaching with Session.Job.
func (j *Job) ID() uint64 { return j.id }

// Job attaches by number alone. The first successful read binds this handle to the observed run.
func (s *Session) Job(id uint64) (*Job, error) {
	if id == 0 {
		return nil, errors.New("irippybox job ID must be positive")
	}
	return &Job{session: s, id: id}, nil
}

// JobFrom attaches to a specific run from BG, Jobs, Verify or Resume without another CLI request.
func (s *Session) JobFrom(info JobInfo) (*Job, error) {
	job, err := s.Job(info.ID)
	if err != nil {
		return nil, err
	}
	if err := job.bind(info); err != nil {
		return nil, err
	}
	return job, nil
}

// Jobs lists jobs, including running commands and retained results.
func (s *Session) Jobs(ctx context.Context) (JobList, error) {
	return call[JobList](ctx, s, "", "jobs")
}

var (
	routeLabel = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
	validGrant = regexp.MustCompile(`^[a-f0-9]{64}$`)
)

func checkLabel(label string) error {
	if grantShape.MatchString(label) {
		return errors.New("route label looks like a producer grant")
	}
	if !routeLabel.MatchString(label) {
		return errors.New("route label requires 1–64 ASCII letters, digits, '-', '_', '.' or ':'")
	}
	return nil
}

// RouteReply records when a registered completion route expires and whether it survives a restart.
type RouteReply struct {
	Reply
	Route      string `json:"route"`
	DeadlineMS uint64 `json:"deadline_ms"`
	Durable    bool   `json:"durable"`
}

// Route registers a scoped producer grant through stdin. Use only the label when launching a job.
func (s *Session) Route(ctx context.Context, label, grant string) (RouteReply, error) {
	if err := checkLabel(label); err != nil {
		return RouteReply{}, err
	}
	grant = strings.TrimSpace(grant)
	if !validGrant.MatchString(grant) {
		return RouteReply{}, errors.New("invalid producer grant")
	}
	return call[RouteReply](ctx, s, grant, "route", "--", label)
}

// BG submits a trusted shell command with at most one registered route label and returns its metadata.
func (s *Session) BG(ctx context.Context, command string, route ...string) (Result, error) {
	var args []string
	if len(route) > 1 {
		return Result{}, errors.New("a job accepts at most one route")
	}
	if len(route) == 1 {
		if err := checkLabel(route[0]); err != nil {
			return Result{}, err
		}
		args = append(args, "--route="+route[0])
	}
	return call[Result](ctx, s, "", "bg", append(args, "--", command)...)
}

// Start submits a trusted shell command once and returns a handle to its background job.
func (s *Session) Start(ctx context.Context, command string, route ...string) (*Job, error) {
	reply, err := s.BG(ctx, command, route...)
	if err != nil {
		return nil, err
	}
	return s.JobFrom(reply.JobInfo)
}

func number(v uint64) string { return strconv.FormatUint(v, 10) }

// ErrJobChanged means that a job number now identifies a different run.
var ErrJobChanged = errors.New("irippybox job or run ID changed")

func (j *Job) bind(info JobInfo) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	if info.ID != j.id || (j.runID != "" && info.RunID != j.runID) {
		return ErrJobChanged
	}
	if info.RunID == "" {
		return errors.New("irippybox returned an empty run ID")
	}
	j.runID = info.RunID
	j.guard = j.guard || info.RunIDGuard
	return nil
}

// Snapshot the identity without holding a lock across a waiting CLI call.
// Cancel must be able to run while the supervisor is waiting for this job.
func (j *Job) arguments() (args []string, needsCheck bool) {
	j.mu.Lock()
	defer j.mu.Unlock()
	args = []string{number(j.id)}
	if j.guard {
		args = append(args, "--run-id="+j.runID)
	}
	return args, j.runID != "" && !j.guard
}

func (j *Job) mutationArgs(ctx context.Context) ([]string, error) {
	args, needsCheck := j.arguments()
	if needsCheck {
		// Legacy supervisors cannot check identity atomically with cancellation or sharing.
		if _, err := j.Result(ctx); err != nil {
			return nil, err
		}
		args, _ = j.arguments()
	}
	return args, nil
}

func (j *Job) query(ctx context.Context, command string, options ...string) (Result, error) {
	args, _ := j.arguments()
	reply, err := call[Result](ctx, j.session, "", command, append(args, options...)...)
	if err != nil {
		return reply, err
	}
	if r := reply.Receipt; r != nil && (r.JobID != j.id || r.RunID != reply.RunID) {
		return Result{}, ErrJobChanged
	}
	if err := j.bind(reply.JobInfo); err != nil {
		return Result{}, err
	}
	return reply, nil
}

// Result requests a fresh status summary without fetching output.
func (j *Job) Result(ctx context.Context) (Result, error) {
	return j.summary(ctx, 0)
}

func (j *Job) summary(ctx context.Context, waitMS uint64) (Result, error) {
	if waitMS > 0 {
		return j.query(ctx, "result", "--wait-ms", number(waitMS))
	}
	return j.query(ctx, "result")
}

func (j *Job) waitMillis(ctx context.Context, limit WaitLimit) uint64 {
	budget := j.session.timeout
	if deadline, ok := ctx.Deadline(); ok {
		budget = min(budget, time.Until(deadline))
	}
	// Leave room for process startup, the supervisor connection and JSON decoding.
	if budget < 2*time.Millisecond {
		return 0
	}
	return min(5000, uint64(limit), uint64(budget.Milliseconds()/2))
}

// Wait asks the supervisor to wait for a terminal status, including a failed or cancelled job.
// Older CLIs use local backoff. A changed job or run ID returns ErrJobChanged.
// Cancelling ctx or exceeding its deadline stops waiting and leaves the job running.
func (j *Job) Wait(ctx context.Context) (Result, error) {
	const initial = 100 * time.Millisecond
	backoff := initial
	var waitMS uint64
	for {
		started := time.Now()
		result, err := j.summary(ctx, waitMS)
		if err != nil {
			return result, err
		}
		switch result.Status {
		case Completed, Failed, Cancelled, Interrupted:
			return result, nil
		case Running:
		default:
			return Result{}, errors.New("irippybox returned an invalid job status")
		}
		next := j.waitMillis(ctx, result.MaxWaitMS)
		var delay time.Duration
		if next == 0 {
			delay = backoff
			backoff = min(2*backoff, time.Second)
		} else {
			backoff = initial
			if waitMS > 0 {
				// Avoid rapid retries if a CLI returns early while still running.
				delay = initial - time.Since(started)
			}
		}
		if delay > 0 {
			timer := time.NewTimer(delay)
			select {
			case <-timer.C:
				next = j.waitMillis(ctx, result.MaxWaitMS)
			case <-ctx.Done():
				timer.Stop()
				return Result{}, ctx.Err()
			}
		}
		waitMS = next
	}
}

// Cancel asks the supervisor to terminate this job's process group.
func (j *Job) Cancel(ctx context.Context) (Reply, error) {
	args, err := j.mutationArgs(ctx)
	if err != nil {
		return Reply{}, err
	}
	return call[Reply](ctx, j.session, "", "cancel", args...)
}

// Receipt retrieves the current execution, check coverage and capture evidence.
func (j *Job) Receipt(ctx context.Context) (Result, error) {
	return j.query(ctx, "receipt")
}

// Stream selects a job's output channel.
type Stream int

// Select Stdout for ordinary output and Stderr for diagnostics.
const (
	Stdout Stream = iota
	Stderr
)

func (j *Job) selectOutput(ctx context.Context, stream Stream, options ...string) (Result, error) {
	if stream == Stderr {
		options = append(options, "--stderr")
	} else if stream != Stdout {
		return Result{}, errors.New("unknown job output stream")
	}
	return j.query(ctx, "result", options...)
}

// Tail selects the last n lines. Check SelectionTruncated for an incomplete selection.
func (j *Job) Tail(ctx context.Context, n uint64, stream Stream) (Result, error) {
	return j.selectOutput(ctx, stream, "--tail", number(n))
}

// Grep matches a literal substring, including patterns that begin with a hyphen.
func (j *Job) Grep(ctx context.Context, pattern string, stream Stream) (Result, error) {
	return j.selectOutput(ctx, stream, "--grep="+pattern)
}

// Lines selects an inclusive one-based range. Zero end means through the last available line.
func (j *Job) Lines(ctx context.Context, start, end uint64, stream Stream) (Result, error) {
	if start == 0 || (end != 0 && end < start) {
		return Result{}, errors.New("invalid one-based job line range")
	}
	args := []string{"--start", number(start)}
	if end != 0 {
		args = append(args, "--end", number(end))
	}
	return j.selectOutput(ctx, stream, args...)
}

// Read returns up to limit bytes from a byte offset, even while the job is running.
func (j *Job) Read(ctx context.Context, offset, limit uint64, stream Stream) (Result, error) {
	if limit == 0 || limit > 65536 {
		return Result{}, errors.New("job read limit must be 1–65536 bytes")
	}
	return j.selectOutput(ctx, stream, "--offset", number(offset), "--limit", number(limit))
}
