"""Run four isolated TUI sessions concurrently against loopback fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=shutil.which("opencode"))
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /path/to/opencode")
    command = [sys.executable, "-B", str(HERE / "test_cli_ux.py"),
               "--binary", str(Path(args.binary).absolute()), "--mode", "interactive"]
    # Include a generated profile alongside the three tracked-template sessions.
    commands = [command] * 3 + [command + ["--generated"]]
    with ThreadPoolExecutor(max_workers=len(commands)) as pool:
        futures = [pool.submit(subprocess.run, args, capture_output=True, text=True, timeout=120)
                   for args in commands]
        results = [future.result() for future in futures]
    for index, result in enumerate(results, 1):
        print(f"Session {index}: exit {result.returncode}\n{result.stdout}{result.stderr}")
    if any(result.returncode for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
