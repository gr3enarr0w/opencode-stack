"""Deterministic local prompt-preparation executable fixture.

This stands in for the configured local #399 preparation interface in isolated
candidate fixtures. It accepts one request JSON on stdin, logs the invocation,
and writes one result JSON (or malformed/failed output when the behavior asks)
to stdout. It is not a production adapter or a model call.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import time

ORIGINAL = (
    "Fix the broken link in README.md. Change only that file. "
    "The link must resolve locally."
)
OVERRIDES = ["Use relative links."]


def default_result(request):
    return {
        "id": request["id"],
        "intent": "Fix the broken link in README.md.",
        "material_missing_information": [],
        "constraints": list(request.get("project_overrides", [])),
        "assumptions": [],
        "task_boundaries": ["Change only that file."],
        "acceptance_criteria": ["The link must resolve locally."],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--behavior", required=True, type=Path)
    args = parser.parse_args()
    behavior = json.loads(args.behavior.read_text(encoding="utf-8"))
    raw = sys.stdin.read()
    request = json.loads(raw)
    log = Path(behavior["log"])
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "request": request,
            "mode": behavior.get("mode", "normal"),
            "pid": os.getpid(),
        }, ensure_ascii=False) + "\n")
        stream.flush()

    mode = behavior.get("mode", "normal")
    sleep = behavior.get("sleep")
    if sleep:
        time.sleep(float(sleep))
    if behavior.get("exit"):
        return int(behavior["exit"])
    if "raw" in behavior:
        sys.stdout.write(str(behavior["raw"]))
        return 0
    if mode == "timeout":
        time.sleep(60)
        return 0
    if mode == "invalid":
        sys.stdout.write('{"id":' + json.dumps(request["id"]) + ",")
        return 0
    if "result" in behavior:
        result = deepcopy(behavior["result"])
    else:
        result = default_result(request)
        if mode == "clarify":
            result["material_missing_information"] = [
                "Which link in README.md is broken?"
            ]
        elif mode == "contradictory":
            result["task_boundaries"] = [
                "Change only that file.",
                "You may also update CHANGELOG.md.",
            ]
        elif mode == "conflicting-assumption":
            result["assumptions"] = ["Do not use relative links."]
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
