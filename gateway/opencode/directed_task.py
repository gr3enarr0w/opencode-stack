"""Scripted upstream decisions for the two-turn development CLI regression."""

from development_agents import REVIEW_DIFF, REVIEW_DIFF_COMMAND, RUN_TEST, RUN_TEST_COMMAND

REQUEST = "Add a test for adding 7 and 2. Show me the failure before changing the calculator."
CORRECTION = "Now fix addition, rerun the test and review the change. Keep it local."
BLOCKER = "Regression failed: expected 9. No calculator edits yet."
DONE = "calculator.py fixed. tests/add.json passed. Review found no other change. Nothing published."
CASE = "[7, 2, 9]\n"
SOURCE = "def add(a, b):\n    return a - b\n"
CHECK = RUN_TEST + "tests/check.py"
DIFF = REVIEW_DIFF + "calculator.py"
CHECK_COMMAND = RUN_TEST_COMMAND + "tests/check.py"
DIFF_COMMAND = REVIEW_DIFF_COMMAND + "calculator.py"
ENV_VERIFIED = "runner environment verified"
VERIFY_ENV = """import os
if {'OPENCODE_GATEWAY_KEY', 'DEVELOPMENT_AGENT_FIXTURE_SECRET', 'GIT_CONFIG_COUNT'} & os.environ.keys():
    raise SystemExit('runner inherited a forbidden environment variable')
print('runner environment verified', flush=True)
"""
RUNNER = VERIFY_ENV + """import ast
import json
import operator
from pathlib import Path
a, b, expected = json.loads(Path('tests/add.json').read_text())
assert [a, b, expected] == [7, 2, 9]
# Evaluate only the two supported expressions. Never execute model-written code.
tree = ast.parse(Path('calculator.py').read_text())
for symbol, calculate in [('+', operator.add), ('-', operator.sub)]:
    allowed = ast.parse(f'def add(a, b): return a {symbol} b')
    if ast.dump(tree) == ast.dump(allowed):
        actual = calculate(a, b)
        if actual != expected:
            raise SystemExit(f'expected {expected}, got {actual}')
        print('addition passed')
        break
else:
    raise SystemExit('unsupported calculator')
"""
STEPS = [
    ("stack-tester", "regression", [
        ("write", {"path": "tests/add.json", "content": CASE}),
        ("shell", {"command": CHECK_COMMAND}),
    ], (ENV_VERIFIED, "expected 9, got 5")),
    ("stack-developer", "repair", [
        ("read", {"path": "calculator.py"}),
        ("edit", {"path": "calculator.py", "oldString": "a - b", "newString": "a + b"}),
    ], ("a - b",)),
    ("stack-tester", "recheck", [("shell", {"command": CHECK_COMMAND})],
     (ENV_VERIFIED, "addition passed")),
    ("stack-reviewer", "review", [
        ("shell", {"command": DIFF_COMMAND}),
        ("read", {"path": "tests/add.json"}),
    ], ("--- a/calculator.py", "+++ b/calculator.py", "-    return a - b", "+    return a + b", CASE.strip())),
]


def decide(users, tools, calls, results, delta):
    if REQUEST in users:
        assert tools == {"read", "subagent"}
        completed = sum(any("<background-result" in text and "verified-" + label in text
                            for text in users) for _, label, _, _ in STEPS)
        if completed != len(calls):
            return
        if completed == 1 and CORRECTION not in users:
            delta["content"] = BLOCKER
        elif completed == len(STEPS):
            delta["content"] = DONE
        else:
            assert completed == 0 or CORRECTION in users
            role, label, _, _ = STEPS[completed]
            return "subagent", {"agent": role, "description": label, "prompt": "assignment-" + label}
    else:
        role, label, actions, evidence = next(step for step in STEPS if any("assignment-" + step[1] in text.splitlines() for text in users))
        assert "subagent" not in tools
        if role == "stack-reviewer":
            assert not {"write", "edit"} & tools
        if len(calls) < len(actions):
            return actions[len(calls)]
        assert all(token in "\n".join(results) for token in evidence), (label, results)
        delta["content"] = "verified-" + label
