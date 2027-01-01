#!/usr/bin/env bash
# Opt-in native integration. This installs real runtimes into the given directory.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${IRIPPYBOX_BIN:?Set the absolute path of the irippybox build to test}"
: "${IRIPPYBOX_RUNTIME_DIR:?Set a disposable absolute directory for runtime installs}"
if [[ $# -eq 0 ]]; then
    echo "Usage: bash scripts/check-kernels.sh rust [mojo] [julia]" >&2
    exit 2
fi

# The CLI's static-link flags would prevent Evcxr from building shared libraries.
unset RUSTFLAGS
if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
    rustup component add rust-src
    python -m pip install --disable-pip-version-check uv==0.13.1
fi
failed=0
for language in "$@"; do
    if "$IRIPPYBOX_BIN" setup --lang "$language" --apply &&
       "$IRIPPYBOX_BIN" doctor --lang "$language"; then
        (cd tests && IRIPPYBOX_TEST_KERNELS="$language" python -B -m unittest -v test_languages.LanguageTests.test_jupyter) || failed=1
    else
        failed=1
    fi
done
exit "$failed"
