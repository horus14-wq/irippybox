package main

import (
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

func TestInputs(t *testing.T) {
	cases := []struct {
		code string
		want []string
	}{
		{"// comment only\n; /* ok */", nil},
		{"import (\n \"fmt\"\n \"os\"\n)\nfmt.Print(\";\") // comment\n42", []string{"import (\n \"fmt\"\n \"os\"\n)", "fmt.Print(\";\")", "42"}},
		{"// π\nπ := `;\n`\nπ /* trailing */", []string{"π := `;\n`", "π"}},
		{"for i:=0; i<3; i++ { n+=i }; n", []string{"for i:=0; i<3; i++ { n+=i }", "n"}},
		{"if a:=[]int{1}; a[0]>0 { n++ }\nn", []string{"if a:=[]int{1}; a[0]>0 { n++ }", "n"}},
		{"func add(a,b int) int {\nreturn a+b\n}\nadd(3,4)", []string{"func add(a,b int) int {\nreturn a+b\n}", "add(3,4)"}},
		{"x := (", []string{"x := ("}},
	}
	for _, c := range cases {
		if got := inputs(c.code); !slices.Equal(got, c.want) {
			t.Errorf("inputs(%q) = %q, want %q", c.code, got, c.want)
		}
	}
}

func expect(t *testing.T, k *kernel, code, want string) {
	t.Helper()
	r := k.run(request{Op: "execute", Code: code})
	if !r.OK || r.Text != want {
		t.Fatalf("%s: %+v, want %q", code, r, want)
	}
}

func TestCells(t *testing.T) {
	k := newKernel(filepath.Join(t.TempDir(), "interrupt"))
	expect(t, k, "// empty", "")
	expect(t, k, "import \"fmt\"\nvar x = 38\nx++\ny := 1\nx+y", "40")
	expect(t, k, "func add(a,b int) int { return a+b }\nadd(x,y)+2", "42")
	expect(t, k, "for i:=0;i<2;i++ { y++ }; fmt.Sprint(add(x,y))", "42")
	expect(t, k, "func pair() (int,string) { return x,\"answer\" }; pair()", "39, answer")
	expect(t, k, "const Greeting = \"hello\"; Greeting", "hello")
	expect(t, k, "type Point struct{ A, B int }; p := Point{x,y}; p.A+p.B", "42")
	for _, code := range []string{"x = \"wrong\"", "unknown(x)", "panic(\"boom\")", "x = ("} {
		if r := k.run(request{Op: "execute", Code: code}); r.OK || r.ErrorCode != "cell_error" {
			t.Fatal(code, r)
		}
		expect(t, k, "x+y", "42")
	}
	if r := k.run(request{Op: "inspect", Name: "x"}); r.Text != "39" {
		t.Fatal(r)
	}
	if r := k.run(request{Op: "inspect", Name: "x++; x"}); r.OK {
		t.Fatal(r)
	}
	expect(t, k, "x", "39")
	ws := k.run(request{Op: "workspace"})
	if !ws.OK || strings.Contains(ws.Text, "__ixgo") {
		t.Fatal(ws)
	}
	for _, name := range []string{"var x", "var y", "const Greeting", "type Point", "func add"} {
		if !strings.Contains(ws.Text, name) {
			t.Errorf("%q missing from %q", name, ws.Text)
		}
	}
}

func TestInterrupt(t *testing.T) {
	dir := t.TempDir()
	k := newKernel(filepath.Join(dir, "interrupt"))
	expect(t, k, "import \"os\"; n := 41; func spin(){ for{} }", "")
	for _, loop := range []string{"for {}", "spin()"} {
		ready := filepath.Join(dir, "ready")
		done := make(chan reply, 1)
		go func() {
			done <- k.run(request{Op: "execute", Code: "os.WriteFile(" + strconv.Quote(ready) + ", nil, 0600); " + loop})
		}()
		limit := time.Now().Add(10 * time.Second)
		for {
			if _, err := os.Stat(ready); err == nil {
				break
			}
			select {
			case r := <-done:
				t.Fatal(r)
			case <-time.After(5 * time.Millisecond):
				if time.Now().After(limit) {
					t.Fatal("loop did not start")
				}
			}
		}
		if err := os.WriteFile(k.interrupt, nil, 0600); err != nil {
			t.Fatal(err)
		}
		select {
		case r := <-done:
			if !r.Interrupted || r.OK {
				t.Fatal(r)
			}
		case <-time.After(5 * time.Second):
			t.Fatal("loop did not stop")
		}
		for _, path := range []string{k.interrupt, ready} {
			if err := os.Remove(path); err != nil {
				t.Fatal(err)
			}
		}
		expect(t, k, "n+1", "42")
	}
}

func TestNamedTypesAndChannelReceives(t *testing.T) {
	k := newKernel(filepath.Join(t.TempDir(), "interrupt"))
	expect(t, k, "type Score struct { N int }; func (s Score) Num() int { return s.N }", "")
	expect(t, k, "score := Score{42}", "")
	expect(t, k, "score.Num()", "42")
	expect(t, k, "func twice(s Score) int {return s.N*2}; twice(score)", "84")
	expect(t, k, "ch := make(chan Score,1); ch <- score; received := <-ch; received.Num()", "42")
	expect(t, k, "nums := make(chan int,1); nums <- score.Num(); <-nums", "42")
	expect(t, k, "import f \"fmt\"; f.Println(score.Num())", "")
}

func TestControlDoesNotRunAbandonedCells(t *testing.T) {
	client, server := net.Pipe()
	defer client.Close()
	defer server.Close()
	if err := client.SetDeadline(time.Now().Add(10 * time.Second)); err != nil {
		t.Fatal(err)
	}
	go serve(server)
	in, out := json.NewDecoder(client), json.NewEncoder(client)
	for _, proceed := range []bool{false, true} {
		if err := out.Encode(request{Op: "execute", Code: "n := 41; n+1"}); err != nil {
			t.Fatal(err)
		}
		var msg struct{ RPC request }
		if err := in.Decode(&msg); err != nil || msg.RPC.Op != "cell_ready" {
			t.Fatal(err, msg)
		}
		if err := out.Encode(map[string]bool{"ok": true, "proceed": proceed}); err != nil {
			t.Fatal(err)
		}
		var r reply
		if err := in.Decode(&r); err != nil || r.OK != proceed || r.Interrupted == proceed || (proceed && r.Text != "42") {
			t.Fatal(err, r)
		}
	}
}

func TestUnicodeLimit(t *testing.T) {
	r := result("start"+strings.Repeat("界", 18000)+"end", nil)
	if !r.Truncated || !utf8.ValidString(r.Text) || strings.ContainsRune(r.Text, utf8.RuneError) ||
		len(r.Text) > 24100 || !strings.HasPrefix(r.Text, "start") || !strings.HasSuffix(r.Text, "end") {
		t.Fatal("bad truncation")
	}
}
