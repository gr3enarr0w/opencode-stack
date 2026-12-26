"""Compare isolated and overlapping Mini sessions without retrying failures."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from threading import Barrier
from time import monotonic

if __package__:
    from .test_cli_ux import MINI_READ_TAIL, PTY_READ_SIZE, gateway_session
else:
    from test_cli_ux import MINI_READ_TAIL, PTY_READ_SIZE, gateway_session

MODES = ("mini", "mini-stream")
# Match the session order in test_parallel_cli.py and the PTY wait in test_cli_ux.py.
SUITE_MODES = ("interactive",) * 4 + MODES
PTY_WAIT_MS = 45_000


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
            result = {k: frame[k] for k in fields}
            tail = frame.get("read_tail")
            if valid_read_tail(tail, result):
                result["read_tail"] = tail
            if result["turn"] in (1, 2) and type(frame.get("screen_reply_seen")) is bool:
                result["screen_reply_seen"] = frame["screen_reply_seen"]
            for key in ("cursor_queries", "cursor_responses"):
                value = frame.get(key)
                if type(value) is int and value >= 0:
                    result[key] = value
            return result
    return None


def valid_read_tail(tail, frame):
    if not isinstance(tail, list) or len(tail) != min(frame["reads"], MINI_READ_TAIL):
        return False
    previous_ms = 0
    total_bytes = 0
    for entry in tail:
        if not isinstance(entry, list) or len(entry) != 2 or any(type(v) is not int for v in entry):
            return False
        elapsed_ms, size = entry
        if not previous_ms <= elapsed_ms <= frame["elapsed_ms"] or not 0 < size <= PTY_READ_SIZE:
            return False
        previous_ms = elapsed_ms
        total_bytes += size
    if frame["reads"] <= MINI_READ_TAIL:
        return total_bytes == frame["raw_bytes"]
    return total_bytes < frame["raw_bytes"]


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


def mini_failure(frame):
    if frame is None:
        return dict(failure="no-capture", pty_stop=None)
    if frame["eof"]:
        stop = "eof"
    elif frame["elapsed_ms"] >= PTY_WAIT_MS:
        stop = "deadline"
    else:
        stop = "early-stop"
    if frame["turn"] == 0:
        failure = "startup-incomplete"
    elif frame["stripped_hits"]:
        failure = "incomplete-turn-summary"
    elif frame.get("screen_reply_seen") is True:
        failure = "screen-reply-without-text-match"
    elif stop == "deadline":
        failure = "timeout-before-visible-reply"
    else:
        failure = "missing-visible-reply"
    return dict(failure=failure, pty_stop=stop)


def worker_evidence(output, mode):
    prefix = b"CLI_WORKER "
    for line in output.splitlines():
        if not line.startswith(prefix):
            continue
        try:
            report = json.loads(line[len(prefix):])
        except ValueError:
            continue
        if not isinstance(report, dict) or report.get("mode") != mode:
            continue
        worker = report.get("worker")
        if worker not in ("exited", "timeout", "launch-error") or "opencode_exit" not in report:
            continue
        status = report["opencode_exit"]
        if status is None or type(status) is int:
            return dict(worker=worker, opencode_exit=status)
    return {}


def suite_evidence(output):
    # A runner timeout or crash may leave some or all sessions unreported.
    sections = re.split(rb"(?m)^Session ([1-6]): exit (-?[0-9]{1,3})\r?$", output)
    sessions = []
    for number, code, body in zip(sections[1::3], sections[2::3], sections[3::3]):
        session, status = int(number), int(code)
        mode = SUITE_MODES[session - 1]
        row = dict(evidence(body), session=session, exit=status, mode=mode)
        row.update(worker_evidence(body, mode))
        if status != 0 and mode in MODES:
            row.update(mini_failure(row["frame"]))
        sessions.append(row)
    return dict(evidence(output), worker_timeout=b"subprocess.TimeoutExpired:" in output,
                sessions=sessions)


def failure_rate(rows, expected):
    reported = len(rows)
    failed = sum(row["exit"] != 0 for row in rows)
    return dict(expected=expected, reported=reported, unreported=expected - reported, failed=failed,
                failure_rate=round(failed / reported, 3) if reported else None)


def suite_summary(rows, elapsed_s):
    sessions = [session for row in rows for session in row["sessions"]]
    return dict(group="overlap-suites", summary=True, elapsed_s=elapsed_s,
                suites=failure_rate(rows, len(rows)), sessions=failure_rate(sessions, len(rows) * len(SUITE_MODES)),
                by_mode={mode: failure_rate([row for row in sessions if row["mode"] == mode],
                                            len(rows) * SUITE_MODES.count(mode))
                         for mode in ("interactive", *MODES)},
                mini_failures=dict(Counter(row["failure"] for row in sessions if "failure" in row)))


def suite_environment(root):
    # With no inherited fixture settings, each suite provisions its own
    # loopback gateway. Its CLI sessions already use disposable projects.
    env = {"PATH": os.environ.get("PATH", os.defpath), "TMPDIR": str(root)}
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        directory = root / key.lower()
        directory.mkdir()
        env[key] = str(directory)
    return env


def measure_suite(binary, root, env, barrier):
    command = [sys.executable, "-B", "-u", Path(__file__).resolve().with_name("test_parallel_cli.py"),
               "--binary", binary]
    barrier.wait()
    start = monotonic()
    try:
        child = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError:
        output, status = b"", "launch-error"
    else:
        with child:
            try:
                output, _ = child.communicate(timeout=240)
                status = child.returncode
            except subprocess.TimeoutExpired as error:
                # Kill the runner and its process group; don't drain inherited pipes.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                output, status = error.output or b"", "timeout"
    return dict(suite_evidence(output), exit=status, elapsed_s=round(monotonic() - start, 3),
                group="overlap-suites")


def overlap_suites(binary):
    barrier = Barrier(2)
    with ExitStack() as stack:
        roots = [Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="opencode-suite-")))
                 for _ in range(2)]
        environments = [suite_environment(root) for root in roots]
        start = monotonic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(measure_suite, binary, root, env, barrier)
                       for root, env in zip(roots, environments)]
            rows = [future.result() for future in futures]
        elapsed_s = round(monotonic() - start, 3)
    for index, row in enumerate(rows, 1):
        print(json.dumps(dict(row, suite=index)), flush=True)
    print(json.dumps(suite_summary(rows, elapsed_s)), flush=True)
    return all(row["exit"] == 0 for row in rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--rounds", type=int, default=2, choices=range(1, 11),
                        help="Rounds of the ordinary Mini comparison")
    parser.add_argument("--overlap-suites", action="store_true",
                        help="Run two isolated parallel CLI regression suites once instead")
    args = parser.parse_args()
    binary = args.binary.absolute()
    ok = overlap_suites(binary) if args.overlap_suites else compare(binary, args.rounds)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
