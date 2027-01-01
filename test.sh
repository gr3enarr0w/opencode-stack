#!/bin/sh
set -eu
cd "$(dirname "$0")"

case "$#:${1:-}" in
    1:--signoff)
        case "${OPENCODE_TEST_WORKERS:-4}" in
            [1-8]) ;;
            *) echo 'OPENCODE_TEST_WORKERS must be 1 to 8' >&2; exit 2 ;;
        esac ;;
    0:|1:--cli|1:--integration|2:--changed) ;;
    1:--live-mini)
        exec "${OPENCODE_STACK_TEST_PYTHON:-python3}" -B gateway/opencode/live_mini.py
        ;;
    1:--comprehensive)
        : "${OPENCODE_TEST_GATEWAY:?Set the scoped gateway base URL}"
        : "${OPENCODE_TEST_MODEL:?Select a hosted route}"
        : "${OPENCODE_TEST_KEY:?Supply the scoped gateway key}"
        ;;
    *) printf 'Usage: %s [--cli | --signoff | --integration | --live-mini | --comprehensive | --changed BASE_REF]\n' "$0" >&2; exit 2 ;;
esac

# Keep the hosted credential out of the offline suites and fixture processes.
if [ "${1:-}" = --comprehensive ]; then
    unset hosted_key
    hosted_key=$OPENCODE_TEST_KEY
    unset OPENCODE_TEST_KEY
fi

if [ -n "${OPENCODE_STACK_TEST_PYTHON:-}" ]; then
    test_python=$OPENCODE_STACK_TEST_PYTHON
elif [ -x .venv/bin/python ]; then
    test_python=.venv/bin/python
elif [ -x "$HOME/.config/rex/gateway/runtime/litellm-venv/bin/python" ]; then
    test_python=$HOME/.config/rex/gateway/runtime/litellm-venv/bin/python
else
    test_python=python3
fi
export LITELLM_LOCAL_MODEL_COST_MAP=True
export LITELLM_LOG=CRITICAL

if ! "$test_python" -B -c 'from importlib.metadata import version; assert version("litellm") == "1.113.4"' 2>/dev/null; then
    printf '%s\n' 'Install the pinned LiteLLM dependency or set OPENCODE_STACK_TEST_PYTHON.' >&2
    exit 1
fi

"$test_python" -B -m unittest discover -s gateway -p 'test_*.py'
"$test_python" -B -m unittest discover -s gateway/opencode -p 'test_*feedback.py'
# The relay is deployed as a separate Python import root on Forge.
"$test_python" -B -m unittest discover -s gateway/forge -p 'test_*.py'
"$test_python" -B -m unittest discover -s gateway/opencode -p 'test_gsd_waves_controller.py'
node --test gateway/opencode/plugin-prefix.test.ts gateway/opencode/task-signals.test.ts gateway/opencode/free-budget-fallback.test.ts gateway/opencode/plugins/local-skill-router/selector.test.mjs gateway/opencode/compaction-receipt.test.ts
case "${1:-}" in
    --signoff) "$test_python" -B gateway/opencode/cli_regressions.py --signoff ;;
    --changed) "$test_python" -B gateway/tooling_changes.py "$2" ;;
    --cli) "$test_python" -B gateway/opencode/cli_regressions.py ;;
    --comprehensive)
        OPENCODE_TEST_BINARY=$("$test_python" -B -c '
from pathlib import Path
from gateway.opencode.cli_regressions import default_binary
print(Path(default_binary() or "opencode").absolute())')
        export OPENCODE_TEST_BINARY
        "$test_python" -B gateway/opencode/cli_regressions.py
        "$test_python" -B gateway/opencode/test_engram_form_integration.py
        OPENCODE_TEST_KEY="$hosted_key" "$test_python" -B gateway/opencode/hosted_probe.py \
            --endpoint "$OPENCODE_TEST_GATEWAY" --model "$OPENCODE_TEST_MODEL" \
            --key-env OPENCODE_TEST_KEY --binary "$OPENCODE_TEST_BINARY"
        ;;
    --integration) "$test_python" -B gateway/opencode/cli_regressions.py --live ;;
esac
