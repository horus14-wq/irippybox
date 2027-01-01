#!/usr/bin/env bash
# Build an isolated iXGo worker and exercise it over the CLI and MCP.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${IRIPPYBOX_BIN:?Set the absolute path of the irippybox build to test}"
: "${IRIPPYBOX_RUNTIME_DIR:?Set a disposable absolute directory for runtime installs}"

(
    cd golang
    test -z "$(gofmt -l .)"
    go vet -mod=readonly ./...
    flags=()
    if [[ "${IRIPPYBOX_TEST_CGO:-}" == 1 ]]; then
        flags+=(-race)
    fi
    go test -mod=readonly -count=1 "${flags[@]}" ./...
)
"$IRIPPYBOX_BIN" setup --lang go --apply
"$IRIPPYBOX_BIN" doctor --lang go
export IRIPPYBOX_TEST_GO=1
cd tests
interpreter=python3
if [[ "${OS:-}" == Windows_NT ]]; then interpreter=python; fi
"$interpreter" -B -m unittest -v \
    test_languages.LanguageTests.test_go \
    test_languages.LanguageTests.test_go_module \
    test_languages.LanguageTests.test_go_compiled_packages \
    test_protocol.ProtocolTests.test_go_execution
