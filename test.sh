#!/bin/sh
set -eu
cd "$(dirname "$0")"

case "$#:${1:-}" in
    0:|1:--cli|1:--integration|2:--changed) ;;
    *) printf 'Usage: %s [--cli | --integration | --changed BASE_REF]\n' "$0" >&2; exit 2 ;;
esac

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
node --test gateway/opencode/task-signals.test.ts gateway/opencode/free-budget-fallback.test.ts
case "${1:-}" in
    --changed) "$test_python" -B gateway/tooling_changes.py "$2" ;;
    --cli) "$test_python" -B gateway/opencode/cli_regressions.py ;;
    --integration) "$test_python" -B gateway/opencode/cli_regressions.py --live ;;
esac
