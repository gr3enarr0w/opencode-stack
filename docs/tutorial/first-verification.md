# Learn the local OpenCode workflow

In this lesson, run the project tests and watch a local fixture exercise an OpenCode task through routing, escalation, and feedback review. You will finish with a working feedback export and a clear distinction between the checkout and the running installation.

## Before you start

Use the Mac where the stack is already installed. You need Python 3.12 with the project's pinned LiteLLM dependency, plus Node.js with TypeScript test support. For this lesson's integration step, you also need the installed OpenCode CLI, Engram, and the local Strands listener. The fixtures use temporary profiles, synthetic inputs, and local listeners.

## 1. Run the tests from the checkout

```sh
cd "$HOME/Development/opencode-stack"
./test.sh
```

Expect the Python regression suites and the OpenCode plugin unit tests to finish successfully. The runner looks for an explicit `OPENCODE_STACK_TEST_PYTHON` executable, a checkout-local `.venv`, or the installed gateway's virtual environment. Use the version in [versions.json](../../gateway/versions.json) if the runner reports a LiteLLM version mismatch.

## 2. Exercise a synthetic task

```sh
./test.sh --integration
```

Watch for these three results:

1. The routing fixture demonstrates a failed check after an attempted repair. A local test double also rejects one request with a budget response, and the client retries on the pinned free route.
2. The Engram fixture exercises the approval, rejection, deferral, and dismissal form paths in an isolated store.
3. The decision-review fixture submits labels for a tool choice, a metered model route, and a loaded skill.

The entire run uses local fixtures. A passing suite demonstrates how the components exchange signals. Provider availability and account billing are checked separately.

## 3. Create an empty-profile export

Create a temporary profile and ask the same exporter used in daily work to write its reviewed labels:

```sh
lesson_dir=$(mktemp -d)
mkdir "$lesson_dir/home"
HOME="$lesson_dir/home" python3 -B \
  "$PWD/gateway/opencode/plugins/engram-memory/memory.py" \
  export-feedback "$lesson_dir/feedback.jsonl"
wc -l < "$lesson_dir/feedback.jsonl"
```

Expect `0`. The exporter works on a fresh profile even before it has any reviews. The file stays in the temporary directory. The integration tests from step 2 verify the populated case in their own temporary profiles.

The checkout is your source baseline. Your running gateway still lives in `~/.config/rex/gateway`, and OpenCode reads its active user configuration from `~/.config/opencode`. For regular tasks, use the existing `local-gateway/auto` model. See the [how-to guide](../how-to.md) when you want to attach an image, review a decision, or apply a configuration change.
