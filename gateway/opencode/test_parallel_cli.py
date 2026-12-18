"""Run four isolated TUI and two mini sessions concurrently against loopback fixtures."""

import argparse
from contextlib import nullcontext
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys

if __package__:
    from .test_cli_ux import gateway_session
else:
    from test_cli_ux import gateway_session

HERE = Path(__file__).resolve().parent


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
            futures = [pool.submit(subprocess.run, args, capture_output=True, text=True, timeout=180, env=env)
                       for args in commands]
            results = [future.result() for future in futures]
    for index, result in enumerate(results, 1):
        print(f"Session {index}: exit {result.returncode}\n{result.stdout}{result.stderr}")
    if any(result.returncode for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
