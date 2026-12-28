#!/usr/bin/env bash
# Run from any directory. Remote mode returns a named executable for local integration tests.
set -euo pipefail
cd "$(dirname "$0")/.."

case "${1:-}" in
    --remote)
        export RCH_REQUIRE_REMOTE=1
        unset CARGO_TARGET_DIR
        runner=(rch exec -- cargo)
        ;;
    "") runner=(cargo) ;;
    *) echo "Usage: scripts/check.sh [--remote]" >&2; exit 2 ;;
esac

unset IRIPPYBOX_STATE_DIR IRIPPYBOX_MAX_JOBS IRIPPYBOX_MAX_TASKS IRIPPYBOX_JOB_TTL_SECS IRIPPYBOX_MAX_OUTPUT_MB
cargo fmt --check
"${runner[@]}" clippy --locked --all-targets -- -D warnings
"${runner[@]}" test --locked --all-targets
build_args=()
output=${CARGO_TARGET_DIR:-$PWD/target}
if [[ -n "${IRIPPYBOX_BUILD_TARGET:-}" ]]; then
    build_args=(--target "$IRIPPYBOX_BUILD_TARGET")
    output="$output/$IRIPPYBOX_BUILD_TARGET"
fi
"${runner[@]}" build --locked --release --bin irippybox "${build_args[@]}"
export IRIPPYBOX_BIN="$output/release/irippybox"
"$IRIPPYBOX_BIN" doctor
python3 -B -m unittest discover -s tests
if command -v mairc >/dev/null; then
    python3 -B tests/mairc_smoke.py
fi
