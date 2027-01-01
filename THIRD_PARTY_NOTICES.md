# Third-party notices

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

The optional Go worker is built on the user's machine. Its source and module
checksums are embedded in the CLI. Setup uses Go to obtain
[iXGo 1.3.1](https://github.com/goplus/ixgo/tree/v1.3.1) (Apache 2.0) and its
dependencies. See `golang/go.mod` and `golang/go.sum` for the module versions.
Additional packages selected with `--package` are subject to their own terms.

- `licenses/musl/COPYRIGHT` comes from the [musl 1.2.5 source archive](https://musl.libc.org/releases/musl-1.2.5.tar.gz).
  See [Rust's musl build recipe](https://github.com/rust-lang/rust/blob/1.100.1/src/ci/docker/scripts/musl.sh)
  for the upstream version and patches.
- `licenses/libunwind/LICENSE.TXT` comes from the [LLVM revision used by Rust 1.100.1](https://github.com/rust-lang/llvm-project/blob/0a5579eb649d3634a9c30ac873300cc2944fa070/libunwind/LICENSE.TXT).
