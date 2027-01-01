// The worker runs in the session's directory. Its standard streams belong
// to user code, including native packages. Only control carries JSON.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/goplus/ixgo"
	// The bytecode backend reuses named types across REPL revisions.
	_ "github.com/goplus/ixgo/backend/bytecode"
	_ "github.com/goplus/ixgo/pkg"
	_ "github.com/goplus/reflectx/icall/icall8192"
)

type request struct {
	Op, Code, Name string
}

type reply struct {
	OK          bool   `json:"ok"`
	Text        string `json:"text"`
	Truncated   bool   `json:"truncated,omitempty"`
	ErrorCode   string `json:"error_code,omitempty"`
	Interrupted bool   `json:"interrupted,omitempty"`
}

func result(text string, err error) reply {
	r := reply{OK: err == nil}
	if err != nil {
		text, r.ErrorCode = err.Error(), "cell_error"
	}
	if len(text) > 24000 {
		head, tail := 16000, len(text)-8000
		for !utf8.RuneStart(text[head]) && head > 0 {
			head--
		}
		for tail < len(text) && !utf8.RuneStart(text[tail]) {
			tail++
		}
		text = text[:head] + "\n[…truncated…]\n" + text[tail:]
		r.Truncated = true
	}
	r.Text = strings.ToValidUTF8(text, "\uFFFD")
	return r
}

var interrupted = reply{Text: "Interrupted", ErrorCode: "interrupted", Interrupted: true}

type kernel struct {
	ctx       *ixgo.Context
	repl      *ixgo.Repl
	interrupt string
}

func newKernel(interrupt string) *kernel {
	ctx := ixgo.NewContext(ixgo.OptionLoadRutimeImethod)
	return &kernel{ctx, ixgo.NewRepl(ctx), interrupt}
}

func (k *kernel) cancelled() bool {
	_, err := os.Stat(k.interrupt)
	return err == nil
}

// Repl.Interp returns the previous committed interpreter during Eval. Capture
// the new one at entry instead. Hooks are bound at compilation, so a goroutine
// from an older revision cannot redirect a later interrupt to its interpreter.
func (k *kernel) eval(src string) ([]*ixgo.Eval, error) {
	var current atomic.Pointer[ixgo.Interp]
	k.ctx.SetFuncHook(func(info *ixgo.FuncInfo) {
		if info.Frame.Function != nil {
			current.CompareAndSwap(nil, info.Frame.Function.Interp)
		}
	}, nil)
	done := make(chan struct{})
	stopped := make(chan struct{})
	defer func() {
		close(done)
		<-stopped
	}()
	go func() {
		defer close(stopped)
		tick := time.NewTicker(15 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-done:
				return
			case <-tick.C:
				if active := current.Load(); active != nil && k.cancelled() {
					active.Abort()
					return
				}
			}
		}
	}()
	_, values, err := k.repl.Eval(src)
	return values, err
}

func (k *kernel) run(q request) (r reply) {
	defer func() {
		if p := recover(); p != nil {
			r = result("", fmt.Errorf("Go panic: %v", p))
		}
		if k.cancelled() {
			r = interrupted
		}
	}()
	switch q.Op {
	case "workspace", "inspect":
		return k.inspect(q.Name)
	case "execute":
		return k.execute(q.Code)
	default:
		return result("", fmt.Errorf("unknown Go operation %q", q.Op))
	}
}

func serve(conn io.ReadWriter) error {
	in, out := json.NewDecoder(conn), json.NewEncoder(conn)
	k := newKernel(os.Getenv("IRIPPYBOX_INTERRUPT"))
	for {
		var q request
		if err := in.Decode(&q); err != nil {
			return err
		}
		if err := out.Encode(map[string]any{"rpc": map[string]string{"op": "cell_ready"}}); err != nil {
			return err
		}
		var ack struct{ OK, Proceed bool }
		if err := in.Decode(&ack); err != nil {
			return err
		}
		r := interrupted
		if ack.OK && ack.Proceed {
			r = k.run(q)
		}
		if err := out.Encode(r); err != nil {
			return err
		}
	}
}

func main() {
	conn, err := control()
	if err == nil {
		err = serve(conn)
		conn.Close()
	}
	if err != nil && !errors.Is(err, io.EOF) {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
