# How long does a cell take?

These are local CLI measurements of irippybox 0.9.0-rc6 on a shared Linux x86-64
host with 12 AMD EPYC virtual CPUs. The [raw samples](rc6-linux-x86_64.json)
include runtime versions, process counts and the build identifier. Times include
launching the CLI and waiting for its response.

| Runtime | First cell | Warm cell | Resident memory | Interrupt |
|---|---:|---:|---:|---:|
| Python 3.14.4 | 215 ms | 5.2 ms | 34 MiB | 8.4 ms |
| JavaScript on Node 26.5.0 | 154 ms | 7.3 ms | 69 MiB | 91.8 ms |
| TypeScript 6.0.3 on Node 26.5.0 | 1.28 s | 27.0 ms | 267 MiB | 97.6 ms |
| Julia 1.13.6 | 1.67 s | 11.6 ms | 334 MiB | 421 ms |
| Go 1.26.8 with iXGo 1.3.1 | 28.4 ms | 7.8 ms | 25 MiB | 27.8 ms |
| Rust 1.100.1 with Evcxr 0.23.0 | 11.76 s | 689 ms | 614 MiB | 20.2 ms |
| Mojo 0.26.1.0 with mojokernel | 7.43 s | 1.61 s | 452 MiB | 1.04 s |

The table shows the median of three fresh sessions per language and 21 warm
calls per language. Host load varied. Rust startup ranged from 11.05 to 14.56 s.
Warm Mojo calls took 1.52 to 1.79 s. Go used the default worker. Building it,
loading modules and compiling Cgo packages are outside these timings. These
small samples describe the cost of interactive calls on this machine.

## What is measured

- **First cell** starts a new session and assigns 40 to a variable. The runtime
  is installed beforehand. Package, compiler and filesystem caches can be warm.
- **Warm cell** adds 2 to the saved value and checks the answer. Each session
  gets seven calls. A TypeScript cell includes strict type checking. JavaScript
  and TypeScript use separate sessions for this comparison.
- **Resident memory** sums the daemon and all its descendants after the warm
  calls. This includes any adapters and compiler services. Shared pages can count
  more than once. Short-lived compiler processes can finish before sampling.
- **Interrupt** runs a blocking cell, waits for a marker that it has started,
  then times the interrupt command through the original client's return. Python
  and Julia sleep. Go, JavaScript and TypeScript run a synchronous loop. Rust polls
  a file every 10 ms and Mojo checks it on each iteration. All 21 trials returned
  an interrupted result and the next cell still gave 42. Forced termination
  can discard state. See [interrupt behavior](../GUIDE.md#optional-languages).

## Reproduce

Build the release executable and [set up the runtimes](../GUIDE.md#check-and-install-runtimes).
Use a trusted checkout and make sure the selected runtimes are available from an
empty directory. On Linux x86-64, the recorded run used the static musl target.

```sh
rustup target add x86_64-unknown-linux-musl
cargo build --locked --release --target x86_64-unknown-linux-musl
export IRIPPYBOX_BIN="$PWD/target/x86_64-unknown-linux-musl/release/irippybox"
"$IRIPPYBOX_BIN" doctor --languages
uv run scripts/benchmark_languages.py --runs 3 --warm 7 > results.json
```

For a native build on another system, use `cargo build --locked --release` and
omit the target-specific environment variable. To compare only two kernels,
append `--language python --language rust`. The script accepts a `--binary`
override. It uses Python 3.11+ and psutil. Each trial stops its own session.
