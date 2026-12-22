"""Run four isolated TUI and two mini sessions concurrently against loopback fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__:
    from .diagnose_mini import MODES, SUITE_MODES, evidence, mini_failure
    from .test_cli_ux import gateway_session
else:
    from diagnose_mini import MODES, SUITE_MODES, evidence, mini_failure
    from test_cli_ux import gateway_session

HERE = Path(__file__).resolve().parent


def run_worker(command, env):
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=180, env=env)
        return result.returncode, "exited", result.stdout
    except subprocess.TimeoutExpired as error:
        return 124, "timeout", error.output or b""
    except OSError:
        return 125, "launch-error", b""


def report_worker(index, status, process, output):
    mode = SUITE_MODES[index - 1]
    capture = evidence(output)
    # A closed PTY alone doesn't tell us whether the OpenCode process failed.
    pty_exit = re.search(rb"(?m)^AssertionError: Missing (?:visible reply|turn summary after) "
                         rb"[^\r\n]*?; exit=(-?\d+); calls=", output)
    row = dict(mode=mode, worker=process, opencode_exit=int(pty_exit[1]) if pty_exit else None)
    lines = [f"Session {index}: exit {status}"]
    if mode in MODES and status:
        row.update(mini_failure(capture["frame"]))
    lines.append("CLI_WORKER " + json.dumps(row))
    # Keep the existing overlap reader's markers, without forwarding raw output.
    if process == "timeout":
        lines.append("subprocess.TimeoutExpired: CLI worker")
    if capture["version"]:
        lines.append(f"opencode v{capture['version']} {mode}")
    if capture["frame"]:
        lines.append("MINI_FRAME " + json.dumps(capture["frame"]))
    for key, marker in (("visible_turns_verified", "PASS: LiteLLM light and deep tiers"),
                        ("missing_reply", "Missing visible reply"), ("missing_summary", "Missing turn summary"),
                        ("received", "mini text received=True"), ("committed", "assistant UI commit=True")):
        if capture[key]:
            lines.append(marker)
    print("\n".join(lines), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=shutil.which("opencode"))
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode")
    command = [sys.executable, "-B", str(HERE / "test_cli_ux.py"),
               "--binary", str(Path(args.binary).absolute()), "--mode"]
    # Include a generated profile alongside the three tracked-template sessions.
    tui = command + ["interactive"]
    commands = [tui] * 3 + [tui + ["--generated"], command + ["mini"], command + ["mini-stream"]]
    context = nullcontext({}) if os.environ.get("OPENCODE_FIXTURE_GATEWAY") else gateway_session()
    with context as gateway_env:
        env = {**os.environ, **gateway_env}
        with ThreadPoolExecutor(max_workers=len(commands)) as pool:
            futures = {pool.submit(run_worker, args, env): index for index, args in enumerate(commands, 1)}
            failed = False
            for future in as_completed(futures):
                status, process, output = future.result()
                report_worker(futures[future], status, process, output)
                failed |= status != 0
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
