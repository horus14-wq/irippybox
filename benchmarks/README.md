# How long does a cell take?

These are local CLI measurements of irippybox 0.9.0-rc6 on a shared Linux x86-64
host with 12 AMD EPYC virtual CPUs. The [raw samples](rc6-linux-x86_64.json)
include runtime versions, process counts and the build identifier. Times include
launching the CLI and waiting for its response.

| Runtime | First cell | Warm cell | Resident memory | Interrupt |
|---|---:|---:|---:|---:|
| Python 3.14.4 | 223 ms | 9.6 ms | 34 MiB | 16 ms |
| JavaScript on Node 26.5.0 | 223 ms | 11.9 ms | 69 MiB | 97 ms |
| TypeScript 6.0.3 on Node 26.5.0 | 1.47 s | 36.8 ms | 276 MiB | 98 ms |
| Julia 1.13.6 | 1.98 s | 16.2 ms | 340 MiB | 484 ms |
| Rust 1.100.1 with Evcxr 0.23.0 | 19.19 s | 1.04 s | 609 MiB | 18 ms |
| Mojo 0.26.1.0 with mojokernel | 8.58 s | 1.66 s | 460 MiB | 1.03 s |

The table shows the median of three fresh sessions per language and 21 warm
calls per language. Host load varied. Rust startup ranged from 11.2 to 19.4 s.
Mojo varied especially widely, with warm calls between 1.57 and 6.75 s. These
small samples describe the cost of interactive calls on this machine. They
do not measure the speed of the languages on large computations.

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
  and Julia sleep. JavaScript and TypeScript run a synchronous loop. Rust polls
  a file every 10 ms and Mojo checks it on each iteration. All 18 trials returned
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
