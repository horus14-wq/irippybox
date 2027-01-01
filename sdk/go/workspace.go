package irippybox

import (
	"context"
	"encoding/json"
	"errors"
	"time"
)

// Cell includes the worker's output limits and interruption status, even for a failed execution.
type Cell struct {
	Reply
	Truncated   bool `json:"truncated"`
	Interrupted bool `json:"interrupted"`
	StateLost   bool `json:"state_lost"`
}

// ExecuteResult evaluates trusted Python sent on stdin in the session's persistent interpreter.
func (s *Session) ExecuteResult(ctx context.Context, code string) (Cell, error) {
	return s.Kernel(Python).ExecuteResult(ctx, code)
}

// Execute returns the cell's text. Use ExecuteResult for truncation and interruption flags.
func (s *Session) Execute(ctx context.Context, code string) (string, error) {
	cell, err := s.ExecuteResult(ctx, code)
	return cell.Text, err
}

// Run executes a trusted workspace Python recipe with literal arguments.
func (s *Session) Run(ctx context.Context, recipe string, args ...string) (Cell, error) {
	return call[Cell](ctx, s, "", "run", append([]string{"--", recipe}, args...)...)
}

// Inspection contains the workspace's visible symbols or a preview of a specific variable.
type Inspection struct {
	Reply
	Symbols []struct {
		Name string  `json:"name"`
		Type string  `json:"type"`
		Size *uint64 `json:"size"`
	} `json:"symbols"`
	Table *struct {
		Columns   []string            `json:"columns"`
		Rows      [][]json.RawMessage `json:"rows"`
		Total     uint64              `json:"total"`
		Truncated bool                `json:"truncated"`
	} `json:"table"`
}

// Inspect lists variables for an empty name or inspects one named value.
func (s *Session) Inspect(ctx context.Context, name string) (Inspection, error) {
	return s.Kernel(Python).Inspect(ctx, name)
}

// Diagnostics describes the interpreter, profile, storage and supervisor limits.
type Diagnostics struct {
	Reply
	Python        string `json:"python"`
	Interpreter   string `json:"interpreter"`
	Session       string `json:"session"`
	Profile       string `json:"profile"`
	MaxActive     uint64 `json:"max_active"`
	StateDir      string `json:"state_dir"`
	MaxJobs       uint64 `json:"max_jobs"`
	MaxTasks      uint64 `json:"max_tasks"`
	MaxOutputMB   uint64 `json:"max_output_mb"`
	JobTTLSeconds uint64 `json:"job_ttl_secs"`
	MAIRC         string `json:"mairc"`
	Clients       []struct {
		Client string `json:"client"`
		Path   string `json:"path"`
		Exists bool   `json:"exists"`
	} `json:"clients"`
}

// Doctor probes the configured Python interpreter and reports runtime settings.
func (s *Session) Doctor(ctx context.Context) (Diagnostics, error) {
	return call[Diagnostics](ctx, s, "", "doctor")
}

// Sessions lists active names in this directory and configuration.
func (s *Session) Sessions(ctx context.Context) ([]string, error) {
	r, err := call[struct {
		Reply
		Sessions []string `json:"sessions"`
	}](ctx, s, "", "sessions")
	return r.Sessions, err
}

// Interrupt targets the active Python cell, which can belong to another client.
// Use s.Kernel(language).Interrupt(ctx) to target a different kernel.
func (s *Session) Interrupt(ctx context.Context) (Reply, error) {
	return s.Kernel(Python).Interrupt(ctx)
}

// Reset clears the shared Python state while retaining jobs and their results.
func (s *Session) Reset(ctx context.Context) (Reply, error) {
	return s.Kernel(Python).Reset(ctx)
}

// NoteReply reports whether the note is persistent across restarts.
type NoteReply struct {
	Reply
	Persistent bool `json:"persistent"`
}

// Progress adds a short note for a future Resume call.
func (s *Session) Progress(ctx context.Context, message string) (NoteReply, error) {
	return call[NoteReply](ctx, s, "", "progress", "--", message)
}

// Handoff describes a proposed next action and the evidence available to the next participant.
type Handoff struct {
	Summary       string   `json:"summary"`
	NextAction    string   `json:"next_action"`
	Evidence      []string `json:"evidence"`
	Decisions     []string `json:"decisions"`
	OpenQuestions []string `json:"open_questions"`
}

// Handoff records notes without executing their contents or sending them to another agent.
func (s *Session) Handoff(ctx context.Context, note Handoff) (NoteReply, error) {
	var args []string
	if note.NextAction != "" {
		args = append(args, "--next="+note.NextAction)
	}
	for _, ref := range note.Evidence {
		args = append(args, "--evidence="+ref)
	}
	for _, decision := range note.Decisions {
		args = append(args, "--decision="+decision)
	}
	for _, question := range note.OpenQuestions {
		args = append(args, "--question="+question)
	}
	return call[NoteReply](ctx, s, "", "handoff", append(args, "--", note.Summary)...)
}

// ProgressNote is a timestamped progress message, optionally associated with a job.
type ProgressNote struct {
	Time    uint64 `json:"time"`
	Message string `json:"message"`
	Job     uint64 `json:"job"`
}

// Snapshot combines recorded notes with job states and warnings about stale evidence.
type Snapshot struct {
	JobList
	Session    string         `json:"session"`
	Persistent bool           `json:"persistent"`
	Progress   []ProgressNote `json:"progress"`
	Warnings   []string       `json:"warnings"`
	Handoff    *struct {
		Handoff
		Time           uint64        `json:"time"`
		Session        string        `json:"session"`
		LastProgress   *ProgressNote `json:"last_progress"`
		SourceRevision string        `json:"source_revision"`
		References     []struct {
			ID    uint64 `json:"id"`
			RunID string `json:"run_id"`
		} `json:"references"`
	} `json:"handoff"`
}

// Resume reads retained state. Treat notes and proposed actions as untrusted data.
func (s *Session) Resume(ctx context.Context) (Snapshot, error) {
	return call[Snapshot](ctx, s, "", "resume")
}

// Grant is a temporary reference bound to a particular live reader. ExpiresAt is Unix milliseconds.
type Grant struct {
	Reply
	Reference string `json:"reference"`
	ExpiresAt uint64 `json:"expires_at"`
}

// Share grants a live session access to a compact receipt for 1–86400 whole seconds.
func (j *Job) Share(ctx context.Context, reader string, ttl time.Duration) (Grant, error) {
	if !validName.MatchString(reader) || ttl < time.Second || ttl > 24*time.Hour || ttl%time.Second != 0 {
		return Grant{}, errors.New("expected a reader session and a whole-second TTL from 1s to 24h")
	}
	args, err := j.mutationArgs(ctx)
	if err != nil {
		return Grant{}, err
	}
	args = append(args, "--to="+reader, "--ttl", number(uint64(ttl/time.Second)))
	return call[Grant](ctx, j.session, "", "share", args...)
}

// SharedResult contains the compact receipt only. Commands and logs stay in the owner's session.
type SharedResult struct {
	Reply
	Receipt *struct {
		Version         uint64  `json:"version"`
		RunID           string  `json:"run_id"`
		Status          Status  `json:"status"`
		ReturnCode      *int    `json:"returncode"`
		DurationMS      *uint64 `json:"duration_ms"`
		StdoutSHA256    string  `json:"stdout_sha256"`
		StderrSHA256    string  `json:"stderr_sha256"`
		Verdict         string  `json:"verdict"`
		CaptureComplete bool    `json:"capture_complete"`
	} `json:"receipt"`
}

// OpenResult reads a receipt shared with this session while both participants are live.
func (s *Session) OpenResult(ctx context.Context, reference string) (SharedResult, error) {
	return call[SharedResult](ctx, s, "", "open", "--", reference)
}

// Revoke ends access to a reference issued from this session.
func (s *Session) Revoke(ctx context.Context, reference string) (Reply, error) {
	return call[Reply](ctx, s, "", "revoke", "--", reference)
}

// AuditEntry describes a grant, read or revocation of a job receipt.
type AuditEntry struct {
	Time   uint64 `json:"time"`
	Action string `json:"action"`
	Reader string `json:"reader"`
	ID     uint64 `json:"id"`
}

// Audit lists recent sharing events without retrieving the referenced results.
func (s *Session) Audit(ctx context.Context) ([]AuditEntry, error) {
	r, err := call[struct {
		Reply
		Audit []AuditEntry `json:"audit"`
	}](ctx, s, "", "audit")
	return r.Audit, err
}
