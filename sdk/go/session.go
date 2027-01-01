// Package irippybox controls persistent language kernels and shell jobs through the local irippybox CLI.
//
// Calls accept a context and never retry a submitted operation. A lost reply can
// mean the operation took effect. Use Jobs or Resume before deciding what to do.
// Developer mode runs trusted code with the caller's permissions.
package irippybox

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// Options selects a session and the environment inherited by each CLI invocation.
type Options struct {
	Name    string        // Empty generates a unique name. Explicit names can share state.
	Dir     string        // Working directory, defaulting to the current directory at New.
	Binary  string        // Defaults to IRIPPYBOX_BIN, then irippybox on the caller's PATH.
	Env     []string      // Complete child environment. Nil takes a snapshot of os.Environ.
	Timeout time.Duration // Per CLI call, default 30 seconds. A shorter context deadline wins.
}

// Session is safe for concurrent use. Create one with New and defer Close.
type Session struct {
	name, dir, binary string
	env               []string
	timeout           time.Duration
	owned             bool

	mu       sync.Mutex
	active   int
	idle     chan struct{}
	closing  bool
	closed   bool
	detached bool
}

var (
	validName  = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,48}$`)
	grantShape = regexp.MustCompile(`(?i)[0-9a-f]{64}`)
	// ErrClosed means the handle is closing or closed. No CLI request was made.
	ErrClosed = errors.New("irippybox session closed")
)

// New resolves paths before changing directories and leaves session startup to the first operation.
func New(opts Options) (*Session, error) {
	s := &Session{name: opts.Name, owned: opts.Name == "", timeout: opts.Timeout}
	if s.owned {
		var id [12]byte
		if _, err := rand.Read(id[:]); err != nil {
			return nil, err
		}
		s.name = "sdk_" + hex.EncodeToString(id[:])
	}
	if !validName.MatchString(s.name) {
		return nil, errors.New("session name requires 1–48 ASCII letters, digits, '.', '_' or '-'")
	}
	if s.timeout < 0 {
		return nil, errors.New("negative irippybox timeout")
	}
	if s.timeout == 0 {
		s.timeout = 30 * time.Second
	}
	s.env = append([]string{}, opts.Env...)
	if opts.Env == nil {
		s.env = os.Environ()
	}
	binary := opts.Binary
	if binary == "" {
		for _, kv := range s.env {
			if path, ok := strings.CutPrefix(kv, "IRIPPYBOX_BIN="); ok {
				binary = path
			}
		}
		if binary == "" {
			binary = "irippybox"
		}
	}
	path, err := exec.LookPath(binary)
	if err != nil {
		return nil, fmt.Errorf("check IRIPPYBOX_BIN, Options.Binary and PATH for the irippybox executable (%w)", err)
	}
	if s.binary, err = filepath.Abs(path); err != nil {
		return nil, err
	}
	if s.dir, err = filepath.Abs(opts.Dir); err != nil {
		return nil, err
	}
	return s, nil
}

// Name returns the session name to use when reconnecting in the same workspace.
func (s *Session) Name() string { return s.name }

// String identifies the session without printing the child environment.
func (s *Session) String() string { return "irippybox session " + s.name }

// GoString also keeps the environment out of debug formatting.
func (s *Session) GoString() string { return s.String() }

// Reply contains the common CLI fields. Only some replies carry resource or storage details.
type Reply struct {
	OK                   bool   `json:"ok"`
	Text                 string `json:"text"`
	SessionNote          string `json:"session_note,omitempty"`
	ErrorCode            string `json:"error_code,omitempty"`
	StorageError         string `json:"storage_error"`
	RetryAfterMS         uint64 `json:"retry_after_ms"`
	OutputLimitBytes     uint64 `json:"output_limit_bytes"`
	OutputReservedBytes  uint64 `json:"output_reserved_bytes"`
	OutputShortfallBytes uint64 `json:"output_shortfall_bytes"`
}

func (r Reply) common() Reply { return r }

// Known CLI error codes are safe to include in error messages. Older CLIs may omit the code.
const (
	CodeJobNotFound          = "job_not_found"
	CodeJobNotRunning        = "job_not_running"
	CodeRunChanged           = "run_changed"
	CodeGuardUnsupported     = "guard_unsupported"
	CodeBusy                 = "busy"
	CodeNoSession            = "no_session"
	CodeReferenceUnavailable = "reference_unavailable"
	CodeCellError            = "cell_error"
	CodeInterrupted          = "interrupted"
	CodeWorkerLost           = "worker_lost"
)

// CommandError preserves a rejected command's structured metadata. Text and unknown codes may contain private output.
type CommandError struct {
	Command     string
	Reply       Reply
	codeMissing bool
}

// Error includes only the SDK command and a recognized error code.
func (e *CommandError) Error() string {
	message := "irippybox " + e.Command + " failed"
	switch e.Reply.ErrorCode {
	case CodeJobNotFound, CodeJobNotRunning, CodeRunChanged, CodeBusy, CodeNoSession, CodeReferenceUnavailable,
		CodeCellError, CodeInterrupted, CodeWorkerLost, CodeGuardUnsupported:
		return message + " (" + e.Reply.ErrorCode + ")"
	}
	return message
}

// GoString keeps private reply fields out of debug formatting.
func (e *CommandError) GoString() string { return e.Error() }

// Is matches ErrJobChanged for a run mismatch detected by the supervisor.
func (e *CommandError) Is(target error) bool {
	return target == ErrJobChanged && e.Reply.ErrorCode == CodeRunChanged
}

// The CLI limits stdin and protocol frames to 8 MiB. Reject oversized code before
// starting a process to prevent execution of just the first part of a cell.
const maxFrame = 8 << 20

type output struct {
	buf      bytes.Buffer
	overflow bool
}

// Write bounds memory even if a faulty CLI emits more than one frame.
func (o *output) Write(p []byte) (int, error) {
	if len(p) > maxFrame-o.buf.Len() {
		o.overflow = true
		return 0, errors.New("irippybox reply exceeds 8 MiB")
	}
	return o.buf.Write(p)
}

func invoke[T interface{ common() Reply }](ctx context.Context, s *Session, input, command string, args ...string) (T, error) {
	var zero, result T
	if len(input) >= maxFrame || !utf8.ValidString(input) {
		return zero, errors.New("irippybox input must be UTF-8 under 8 MiB")
	}
	ctx, cancel := context.WithTimeout(ctx, s.timeout)
	defer cancel()
	argv := append([]string{"--session=" + s.name, "--json", command}, args...)
	cmd := exec.CommandContext(ctx, s.binary, argv...)
	cmd.Dir, cmd.Env = s.dir, s.env
	cmd.Stdin = strings.NewReader(input)
	var stdout output
	cmd.Stdout = &stdout
	// A wrapper's descendant may inherit a pipe after the CLI exits.
	cmd.WaitDelay = 250 * time.Millisecond
	err := cmd.Run()
	if ctx.Err() != nil {
		return zero, ctx.Err()
	}
	if errors.Is(err, os.ErrNotExist) {
		return zero, fmt.Errorf("check IRIPPYBOX_BIN and the working directory in Options.Dir (%w)", err)
	}
	var exit *exec.ExitError
	if err != nil && (!errors.As(err, &exit) || exit.ExitCode() != 1) {
		return zero, fmt.Errorf("irippybox %s: %w", command, err)
	}
	data := stdout.buf.Bytes()
	var envelope struct {
		OK        *bool           `json:"ok"`
		Text      *string         `json:"text"`
		ErrorCode json.RawMessage `json:"error_code"`
	}
	if stdout.overflow || json.Unmarshal(data, &envelope) != nil || envelope.OK == nil || envelope.Text == nil ||
		json.Unmarshal(data, &result) != nil || (err != nil && *envelope.OK) {
		return zero, fmt.Errorf("invalid JSON reply from irippybox %s", command)
	}
	if command == "route" {
		// Check decoded fields as a faulty CLI might JSON-escape an echoed grant.
		decoded, _ := json.Marshal(result)
		if grantShape.Match(decoded) {
			return zero, errors.New("irippybox returned sensitive route data")
		}
	}
	if !*envelope.OK {
		return result, &CommandError{Command: command, Reply: result.common(), codeMissing: envelope.ErrorCode == nil}
	}
	return result, nil
}

func call[T interface{ common() Reply }](ctx context.Context, s *Session, input, command string, args ...string) (T, error) {
	s.mu.Lock()
	if s.closed || s.closing {
		s.mu.Unlock()
		var zero T
		return zero, ErrClosed
	}
	if s.active == 0 {
		s.idle = make(chan struct{})
	}
	s.active++
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		s.active--
		if s.active == 0 {
			close(s.idle)
		}
		s.mu.Unlock()
	}()
	return invoke[T](ctx, s, input, command, args...)
}

// Close waits for current CLI calls and stops generated sessions. Named sessions remain available to peers.
func (s *Session) Close() error {
	ctx, cancel := context.WithTimeout(context.Background(), s.timeout)
	defer cancel()
	return s.finish(ctx, false)
}

// Stop ends the session for every participant and closes this handle on success.
// If Close already detached this handle from a named session, Stop returns ErrClosed.
func (s *Session) Stop(ctx context.Context) error { return s.finish(ctx, true) }

func (s *Session) finish(ctx context.Context, force bool) (err error) {
	s.mu.Lock()
	if s.closed {
		defer s.mu.Unlock()
		if force && s.detached {
			return ErrClosed
		}
		return nil
	}
	if s.closing {
		s.mu.Unlock()
		return ErrClosed
	}
	s.closing = true
	idle := s.idle
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		s.closing, s.closed = false, err == nil
		s.detached = s.closed && !force && !s.owned
		s.mu.Unlock()
	}()
	if idle != nil {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-idle:
		}
	}
	if force || (s.owned && idle != nil) {
		reply, err := invoke[Reply](ctx, s, "", "stop")
		if err != nil && reply.ErrorCode != CodeNoSession {
			// A legacy CLI may report a session that already stopped only in the text.
			var rejected *CommandError
			if !errors.As(err, &rejected) || !rejected.codeMissing || !strings.HasPrefix(reply.Text, "no active session '") {
				return err
			}
		}
	}
	return nil
}
