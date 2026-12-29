package irippybox

import (
	"context"
	"encoding/json"
)

// Recipe identifies a check and the inputs used to decide whether a run can be reused.
type Recipe struct {
	Name             string            `json:"name"`
	Digest           string            `json:"digest"`
	ExpectedChecks   []string          `json:"expected_checks"`
	InputFingerprint string            `json:"input_fingerprint"`
	SourceRevision   string            `json:"source_revision"`
	Builtin          string            `json:"builtin"`
	ToolVersions     map[string]string `json:"tool_versions"`
	Provenance       string            `json:"provenance"`
}

// Description previews a verification recipe. Command can contain a shell string or argument array.
type Description struct {
	Reply
	Recipe   Recipe          `json:"recipe"`
	Command  json.RawMessage `json:"command"`
	Inputs   []string        `json:"inputs"`
	Reusable bool            `json:"reusable"`
	Eligible bool            `json:"eligible"`
	Joinable bool            `json:"joinable"`
}

// Describe inspects a verification recipe without running the command.
func (s *Session) Describe(ctx context.Context, recipe string) (Description, error) {
	return call[Description](ctx, s, "", "verify", "--show", "--", recipe)
}

// VerifyOptions determines whether to wait for the verdict and bypass reuse.
type VerifyOptions struct {
	Wait  bool
	Fresh bool
}

// Verify runs a trusted check. With Wait, an unsuccessful verdict can return both a receipt and an error.
func (s *Session) Verify(ctx context.Context, recipe string, opts VerifyOptions) (Result, error) {
	var args []string
	if opts.Wait {
		args = append(args, "--wait")
	}
	if opts.Fresh {
		args = append(args, "--fresh")
	}
	return call[Result](ctx, s, "", "verify", append(args, "--", recipe)...)
}

// Checks reports self-reported coverage parsed by the supervisor. Nil counts mean unmeasured.
type Checks struct {
	Expected     []string          `json:"expected"`
	Run          *uint64           `json:"run"`
	Passed       *uint64           `json:"passed"`
	Failed       *uint64           `json:"failed"`
	Skipped      *uint64           `json:"skipped"`
	Missing      *uint64           `json:"missing"`
	Observations map[string]string `json:"observations"`
	Verdict      string            `json:"verdict"`
	Source       string            `json:"source"`
}

// ByteRange spans byte offsets from Start inclusive to End exclusive.
type ByteRange struct {
	Start uint64 `json:"start"`
	End   uint64 `json:"end"`
}

// StreamEvidence distinguishes complete capture from the byte ranges still available to read.
type StreamEvidence struct {
	BytesObserved   uint64      `json:"bytes_observed"`
	SHA256          string      `json:"sha256"`
	DigestState     string      `json:"digest_state"`
	CaptureComplete bool        `json:"capture_complete"`
	RetainedRanges  []ByteRange `json:"retained_ranges"`
	Gaps            []ByteRange `json:"gaps"`
}

// Receipt is a local observation of one run, including its execution, coverage and output gaps.
type Receipt struct {
	Version   uint64 `json:"version"`
	RunID     string `json:"run_id"`
	JobID     uint64 `json:"job_id"`
	Integrity string `json:"integrity"`
	Checks    Checks `json:"checks"`
	Inputs    struct {
		Recipe         *Recipe           `json:"recipe"`
		SourceRevision string            `json:"source_revision"`
		ToolVersions   map[string]string `json:"tool_versions"`
		Profile        string            `json:"profile"`
	} `json:"inputs"`
	Execution struct {
		RequestedAction  string  `json:"requested_action"`
		Command          string  `json:"command"`
		WorkingDirectory string  `json:"working_directory"`
		StartedAt        uint64  `json:"started_at"`
		FinishedAt       *uint64 `json:"finished_at"`
		Status           Status  `json:"status"`
		ReturnCode       *int    `json:"returncode"`
	} `json:"execution"`
	Evidence struct {
		Stdout    StreamEvidence `json:"stdout"`
		Stderr    StreamEvidence `json:"stderr"`
		ResultRef uint64         `json:"result_ref"`
	} `json:"evidence"`
}
