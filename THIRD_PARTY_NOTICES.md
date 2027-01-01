# Third-party notices

## Packaged dependencies

irippybox includes third-party Rust dependencies governed by their respective
licences. The packaged distribution includes a `DEPENDENCIES.json` inventory
of the locked dependencies and their declared licences and source identifiers,
and a `licenses/` directory containing the licence and notice files supplied
with those dependency sources. Refer to those files for their terms and notices.

The package script inventories the local Cargo metadata and lockfile offline.
It requires dependency source files and licence texts to be present locally; it
does not fetch dependencies or publish a package. The inventory describes the
selected target's resolved dependencies. Supplying a prebuilt binary does not
prove it was compiled from this lockfile; the package records the binary and
lockfile SHA-256 digests separately for verification.

The official Linux archives use Rust 1.100.1 and its static musl targets. The
Rust library copyright report and the toolchain's full set of license texts
are in `licenses/rust/`. See `COPYRIGHT-library.html` for the terms that apply
to individual Rust library components. The runtime notices are listed
separately from Cargo dependencies in `DEPENDENCIES.json`.

- `licenses/musl/COPYRIGHT` comes from the [musl 1.2.5 source archive](https://musl.libc.org/releases/musl-1.2.5.tar.gz).
  See [Rust's musl build recipe](https://github.com/rust-lang/rust/blob/1.100.1/src/ci/docker/scripts/musl.sh)
  for the upstream version and patches.
- `licenses/libunwind/LICENSE.TXT` comes from the [LLVM revision used by Rust 1.100.1](https://github.com/rust-lang/llvm-project/blob/0a5579eb649d3634a9c30ac873300cc2944fa070/libunwind/LICENSE.TXT).

## Runtimes and tools

The CLI uses an installed [Python](https://github.com/python/cpython) interpreter.
The [setup commands](GUIDE.md#check-and-install-runtimes) can use existing tools or
install additional components separately. These projects provide the runtime support.

| Language | Projects |
|---|---|
| JavaScript and TypeScript | [Node.js](https://github.com/nodejs/node) runs the cells. The [TypeScript compiler](https://github.com/microsoft/TypeScript) checks TypeScript before execution. |
| Julia | [Julia](https://github.com/JuliaLang/julia) and [IJulia](https://github.com/JuliaLang/IJulia.jl) |
| Rust | The [Rust toolchain](https://github.com/rust-lang/rust) and [Evcxr](https://github.com/evcxr/evcxr) |
| Go | [Go](https://github.com/golang/go) and [iXGo](https://github.com/goplus/ixgo) |
| Mojo | [Mojo](https://mojolang.org/) and Answer.AI's [mojokernel](https://github.com/AnswerDotAI/mojokernel) |

The Julia, Rust and Mojo adapters use [Jupyter Client](https://github.com/jupyter/jupyter_client).
Setup can also use [uv](https://github.com/astral-sh/uv) to manage Python environments.

The optional Go worker is built on the user's machine. Its source and module
checksums are embedded in the CLI. Setup uses Go to obtain
[iXGo 1.3.1](https://github.com/goplus/ixgo/tree/v1.3.1) (Apache 2.0) and its
dependencies. See `golang/go.mod` and `golang/go.sum` for the module versions.
Additional packages selected with `--package` are subject to their own terms.

## Design references

[ipybox](https://github.com/gradion-ai/ipybox) was a reference for Python execution,
shell commands and MCP tools. We studied [Prime Agent's kernel](https://github.com/PrimeIntellect-ai/prime-agent/tree/1e2bfc6b204c0e788a5d029886ce68ce9935b8fa/crates/pa-core/src/kernel)
for session management and cancellation. See [project ideas](COOLIDEAS.md#where-the-inspiration-came-from)
for the projects behind proposed workflows.
