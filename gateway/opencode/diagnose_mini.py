"""Compare isolated and overlapping Mini sessions without retrying failures."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Barrier
from time import monotonic

if __package__:
    from .test_cli_ux import gateway_session
else:
    from test_cli_ux import gateway_session

MODES = ("mini", "mini-stream")


def frame_counts(output):
    fields = ("started_ms", "elapsed_ms", "reads", "eof", "raw_bytes", "stripped_bytes",
              "raw_hits", "stripped_hits", "prior_summaries", "later_summaries", "rows", "columns", "turn")
    for line in output.splitlines():
        if not line.startswith(b"MINI_FRAME "):
            continue
        try:
            frame = json.loads(line[len(b"MINI_FRAME "):])
        except ValueError:
            continue
        if isinstance(frame, dict) and all(type(frame.get(k)) is int for k in fields):
            return {k: frame[k] for k in fields}
    return None


def evidence(output):
    """Keep fixed diagnostic fields only. Never publish terminal contents."""
    match = re.search(rb"opencode v([0-9]+\.[0-9]+\.[0-9]+)", output)
    return {
        "version": match[1].decode() if match else None,
        "frame": frame_counts(output),
        "visible_turns_verified": b"PASS: LiteLLM light and deep tiers" in output,
        "missing_reply": b"Missing visible reply" in output,
        "missing_summary": b"Missing turn summary" in output,
        "received": b"mini text received=True" in output,
        "committed": b"assistant UI commit=True" in output,
    }


def measure(binary, mode, gateway, barrier=None):
    cmd = [sys.executable, "-B", Path(__file__).with_name("test_cli_ux.py"),
           "--binary", binary, "--mode", mode]
    if barrier:
        barrier.wait(timeout=10)
    start = monotonic()
    try:
        child = subprocess.run(cmd, env={**os.environ, **gateway}, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=130)
        result = evidence(child.stdout)
        result["exit"] = child.returncode
    except subprocess.TimeoutExpired as error:
        result = evidence(error.output or b"")
        result["exit"] = "timeout"
    result.update(mode=mode, elapsed_s=round(monotonic() - start, 3),
                  group="overlap" if barrier else "solo")
    return result


def compare(binary, rounds):
    # Each process generates its own markers. Give each session an independent
    # proxy, upstream, request log, OpenCode home and project.
    rows = []
    for index in range(rounds):
        for mode in MODES:
            with gateway_session() as gateway:
                rows.append(measure(binary, mode, gateway))
        with ExitStack() as stack:
            gateways = [stack.enter_context(gateway_session()) for _ in MODES]
            barrier = Barrier(len(MODES))
            with ThreadPoolExecutor(max_workers=len(MODES)) as pool:
                futures = [pool.submit(measure, binary, mode, gateway, barrier)
                           for mode, gateway in zip(MODES, gateways)]
                rows.extend(f.result() for f in futures)
        for row in rows[-4:]:
            print(json.dumps(dict(row, iteration=index + 1, pty=[36, 120])), flush=True)
    return all(r["exit"] == 0 and r["visible_turns_verified"] for r in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--rounds", type=int, default=2, choices=range(1, 11))
    args = parser.parse_args()
    raise SystemExit(0 if compare(args.binary.absolute(), args.rounds) else 1)
