package irippybox

import (
	"context"
	"errors"
)

// Language is a CLI cell language. JavaScript and TypeScript share Node.js.
type Language string

const (
	Python     Language = "python"
	JavaScript Language = "javascript"
	TypeScript Language = "typescript"
	Julia      Language = "julia"
	Rust       Language = "rust"
	Go         Language = "go"
	Mojo       Language = "mojo"
)

// Kernel selects a language without changing other calls to the same session.
type Kernel struct {
	session  *Session
	language Language
}

// Kernel returns a view of this session with the same lifetime and timeouts.
func (s *Session) Kernel(language Language) Kernel {
	return Kernel{session: s, language: language}
}

func kernelCall[T interface{ common() Reply }](ctx context.Context, k Kernel, input, command string, args ...string) (T, error) {
	switch k.language {
	case Python:
		if command != "doctor" {
			return call[T](ctx, k.session, input, command, args...)
		}
	case JavaScript, TypeScript, Julia, Rust, Go, Mojo, "js", "ts":
	default:
		var zero T
		return zero, errors.New("unknown irippybox language")
	}
	return call[T](ctx, k.session, input, command, append([]string{"--lang", string(k.language)}, args...)...)
}

// ExecuteResult sends trusted cell source on stdin and preserves interruption details.
func (k Kernel) ExecuteResult(ctx context.Context, code string) (Cell, error) {
	return kernelCall[Cell](ctx, k, code, "exec", "-")
}

// Execute evaluates a cell and returns its text.
func (k Kernel) Execute(ctx context.Context, code string) (string, error) {
	cell, err := k.ExecuteResult(ctx, code)
	return cell.Text, err
}

// Inspect lists variables for an empty name, or inspects one value where supported.
func (k Kernel) Inspect(ctx context.Context, name string) (Inspection, error) {
	if name == "" {
		return kernelCall[Inspection](ctx, k, "", "inspect")
	}
	return kernelCall[Inspection](ctx, k, "", "inspect", "--", name)
}

// Interrupt targets this kernel's active cell.
func (k Kernel) Interrupt(ctx context.Context) (Reply, error) {
	return kernelCall[Reply](ctx, k, "", "interrupt")
}

// Reset clears this kernel. JavaScript and TypeScript reset together.
func (k Kernel) Reset(ctx context.Context) (Reply, error) {
	return kernelCall[Reply](ctx, k, "", "reset")
}

// LanguageInfo describes an available runtime or what is missing.
type LanguageInfo struct {
	Available     bool     `json:"available"`
	Path          string   `json:"path"`
	Version       string   `json:"version"`
	Managed       bool     `json:"managed"`
	Kernel        string   `json:"kernel"`
	Adapter       string   `json:"adapter"`
	JupyterClient string   `json:"jupyter_client"`
	Evcxr         string   `json:"evcxr"`
	IXGo          string   `json:"ixgo"`
	Packages      []string `json:"packages"`
	Mojokernel    string   `json:"mojokernel"`
	Node          string   `json:"node"`
	NodeVersion   string   `json:"node_version"`
	Reason        string   `json:"reason"`
	Hint          string   `json:"hint"`
}

// LanguageReport includes unavailable runtimes even when err is a CommandError.
type LanguageReport struct {
	Reply
	Languages map[Language]LanguageInfo `json:"languages"`
}

// Languages checks all runtimes without installing anything.
func (s *Session) Languages(ctx context.Context) (LanguageReport, error) {
	return call[LanguageReport](ctx, s, "", "doctor", "--languages")
}

// Doctor checks the runtime selected by this kernel.
func (k Kernel) Doctor(ctx context.Context) (LanguageReport, error) {
	return kernelCall[LanguageReport](ctx, k, "", "doctor")
}
