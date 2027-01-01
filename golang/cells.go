package main

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/parser"
	"go/scanner"
	"go/token"
	"sort"
	"strconv"
	"strings"

	"github.com/goplus/ixgo"
)

// iXGo accepts one input at a time. Let Go insert semicolons so that
// declaration groups, multiline literals, comments and blocks stay intact.
func inputs(src string) []string {
	var parts []string
	var scan scanner.Scanner
	file := token.NewFileSet().AddFile("", -1, len(src))
	scan.Init(file, []byte(src), nil, scanner.ScanComments)
	var first, last token.Token
	start, comment, depth := -1, -1, 0
	for {
		p, tok, _ := scan.Scan()
		offset := file.Offset(p)
		switch tok {
		case token.COMMENT:
			if comment < 0 {
				comment = offset
			}
			continue
		case token.LBRACE, token.LBRACK, token.LPAREN:
			depth++
		case token.RBRACE, token.RBRACK, token.RPAREN:
			depth--
		}
		if tok == token.EOF || (tok == token.SEMICOLON && depth == 0) {
			if start >= 0 {
				if comment >= 0 {
					offset = comment
				}
				part := strings.TrimSpace(src[start:offset])
				// A for, if or switch header can contain its own semicolons,
				// even after a composite literal ending with a right brace.
				if tok != token.EOF && (first == token.FOR || first == token.IF || first == token.SWITCH) {
					if last != token.RBRACE {
						continue
					}
					if _, err := parser.ParseFile(token.NewFileSet(), "", "package p\nfunc f(){\n"+part+"\n}", parser.SkipObjectResolution); err != nil {
						continue
					}
				}
				parts = append(parts, part)
				start = -1
			}
			if tok == token.EOF {
				return parts
			}
			continue
		}
		if start < 0 {
			start, first = offset, tok
		}
		comment, last = -1, tok
	}
}

func render(values []*ixgo.Eval) string {
	parts := make([]string, len(values))
	for i, v := range values {
		if c, ok := v.Value.(constant.Value); ok && c.Kind() == constant.String {
			parts[i] = constant.StringVal(c)
		} else {
			parts[i] = fmt.Sprint(v.Value)
		}
	}
	return strings.Join(parts, ", ")
}

// Ordinary fmt.Print calls should just show their output. Keep errors and
// other return values visible, including those from fmt.Sprint.
func (k *kernel) printCall(src string, values []*ixgo.Eval) bool {
	if len(values) != 2 || values[1].Value != nil {
		return false
	}
	expr, _ := parser.ParseExpr(src)
	call, ok := expr.(*ast.CallExpr)
	if !ok {
		return false
	}
	var alias, name string
	switch f := call.Fun.(type) {
	case *ast.SelectorExpr:
		pkg, ok := f.X.(*ast.Ident)
		if !ok {
			return false
		}
		alias, name = pkg.Name, f.Sel.Name
	case *ast.Ident:
		alias, name = ".", f.Name
	default:
		return false
	}
	if name != "Print" && name != "Println" && name != "Printf" {
		return false
	}
	file, err := parser.ParseFile(token.NewFileSet(), "", k.repl.Source(), parser.ImportsOnly)
	if err != nil {
		return false
	}
	for _, spec := range file.Imports {
		if spec.Path.Value == `"fmt"` && ((spec.Name == nil && alias == "fmt") ||
			(spec.Name != nil && spec.Name.Name == alias)) {
			return true
		}
	}
	return false
}

// iXGo defaults to the last path component as the import name. Go uses
// the declared package name, which can differ for paths like go-sqlite3
// and versioned modules. Ask the same importer that checks the cell.
func (k *kernel) resolveImports(src string) (string, error) {
	if !strings.HasPrefix(src, "import") {
		return src, nil
	}
	file, err := parser.ParseFile(token.NewFileSet(), "", "package main\n"+src, parser.SkipObjectResolution)
	if err != nil || len(file.Imports) == 0 {
		return src, nil // Let the REPL diagnose other input.
	}
	var out strings.Builder
	out.WriteString("import (\n")
	for _, spec := range file.Imports {
		path, err := strconv.Unquote(spec.Path.Value)
		if err != nil {
			return "", err
		}
		if path == "C" {
			return "", fmt.Errorf("put import \"C\" in a Go package and build it with irippybox setup --lang go --package ./native --apply")
		}
		var name string
		if spec.Name != nil {
			name = spec.Name.Name
		} else {
			pkg, err := k.ctx.Importer.Import(path)
			if err != nil {
				return "", fmt.Errorf("cannot import %q: %w\nFor a native package run irippybox setup --lang go --package %s --apply, then reset --lang go", path, err, path)
			}
			name = pkg.Name()
		}
		fmt.Fprintf(&out, "%s %q\n", name, path)
	}
	out.WriteString(")")
	return out.String(), nil
}

func (k *kernel) execute(code string) reply {
	var values []*ixgo.Eval
	var err error
	parts := inputs(code)
	for _, src := range parts {
		if k.cancelled() {
			return interrupted
		}
		// Each interpreted method may need another reflectx trampoline per
		// revision. Leave headroom so a large module does not kill the worker.
		if cap, _, left := ixgo.IcallStat(); cap > 0 && left < 512 {
			return result("", fmt.Errorf("iXGo method table nearly full. Compile method-heavy packages with setup --lang go --package PATH --apply and reset --lang go"))
		}
		src, err = k.resolveImports(src)
		if err != nil {
			return result("", err)
		}
		// A bare receive is both a legal statement and an expression.
		// Request the value explicitly so that the last receive displays it.
		if strings.HasPrefix(src, "<-") {
			if _, parseErr := parser.ParseExpr(src); parseErr == nil {
				src = "(" + src + ")"
			}
		}
		values, err = k.eval(src)
		if err != nil {
			return result("", err)
		}
	}
	if len(values) == 0 || k.printCall(parts[len(parts)-1], values) {
		return result("", nil)
	}
	return result(render(values), nil)
}

// Compiler symbols alone omit short declarations, which iXGo keeps in its
// synthetic main function. Only inspect names that are in the committed AST.
func (k *kernel) inspect(name string) reply {
	names := make(map[string]token.Token)
	source := k.repl.Source()
	if source != "" {
		f, err := parser.ParseFile(token.NewFileSet(), "", source, parser.SkipObjectResolution)
		if err != nil {
			return result("", err)
		}
		for _, decl := range f.Decls {
			switch d := decl.(type) {
			case *ast.GenDecl:
				for _, spec := range d.Specs {
					switch s := spec.(type) {
					case *ast.ValueSpec:
						for _, n := range s.Names {
							names[n.Name] = d.Tok
						}
					case *ast.TypeSpec:
						names[s.Name.Name] = token.TYPE
					}
				}
			case *ast.FuncDecl:
				if d.Recv != nil || strings.HasPrefix(d.Name.Name, "__ixgo_repl_") {
					continue
				}
				if d.Name.Name != "main" {
					names[d.Name.Name] = token.FUNC
					continue
				}
				for _, stmt := range d.Body.List {
					if a, ok := stmt.(*ast.AssignStmt); ok && a.Tok == token.DEFINE {
						for _, x := range a.Lhs {
							if id, ok := x.(*ast.Ident); ok {
								names[id.Name] = token.VAR
							}
						}
					}
				}
			}
		}
	}
	delete(names, "_")
	if name != "" {
		kind, ok := names[name]
		if !ok {
			return result("", fmt.Errorf("unknown Go name %q", name))
		}
		if kind == token.TYPE || kind == token.FUNC {
			return result(kind.String()+" "+name, nil)
		}
		return k.execute(name)
	}
	var list []string
	for n, kind := range names {
		list = append(list, kind.String()+" "+n)
	}
	sort.Strings(list)
	return result(strings.Join(list, "\n"), nil)
}
