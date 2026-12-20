"""Verify two named OpenCode clients against independent disposable LiteLLM gateways."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from test_cli_ux import gateway_session

COMMAND = Path(__file__).resolve().parents[1] / "named_profiles.py"


def exercise(home, binary, gateways):
    project = home / "project"
    project.mkdir()
    (project / "opencode.json").write_text(json.dumps({"model": "missing/forbidden"}))
    profiles = home / ".local/share/opencode-stack/profiles"
    # The launcher must ignore the ambient key, config and XDG paths.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "OPENCODE_GATEWAY_KEY": "wrong",
        "OPENCODE_CONFIG": str(home / "missing.json"),
        "XDG_DATA_HOME": str(home / "ambient"),
    }
    turns = {}

    def invoke(action, name, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-B", COMMAND, action, "--home", home, "--profile", name, *args],
            cwd=project,
            env=env,
            timeout=45,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        if (result.returncode == 0) != success:
            raise AssertionError(f"Unexpected {action} status for {name}: {result.returncode}")
        return result.stdout

    for name, gateway in gateways.items():
        port = str(urlsplit(gateway["OPENCODE_FIXTURE_GATEWAY"]).port)
        directory = Path(gateway["OPENCODE_FIXTURE_DIR"])
        create = ["--port", port, "--config", directory / "opencode.json"]
        invoke("create", name, *create)
        invoke("create", "collision", *create, success=False)
        assert not (profiles / "collision").exists()
        alpha, beta = "alpha-" + secrets.token_hex(4), "beta-" + secrets.token_hex(4)
        first, second = "ORCHID" + secrets.token_hex(4), "COBALT" + secrets.token_hex(4)
        for prompt in (alpha, beta):
            (directory / prompt).write_text(json.dumps([first, second, alpha, beta, False]))
        turns[name] = (alpha, beta, first, second)
        env[f"OPENCODE_STACK_PROFILE_{name.upper()}_API_KEY"] = gateway["OPENCODE_FIXTURE_KEY"]

    for step in range(2):
        for name in gateways:
            # Resume each client's last session after the other client ran in the same project.
            args = ["--continue"] if step else []
            out = invoke(
                "run", name, "--binary", binary, "--", "run", "--standalone", *args, turns[name][step]
            )
            assert turns[name][step + 2] in out, f"Missing reply for {name} turn {step + 1}"
    for name, gateway in gateways.items():
        sent = (Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests").read_text().splitlines()
        assert [p for p in sent if p != "background"] == list(turns[name][:2])
    assert not (home / "ambient").exists()
    print("Two isolated OpenCode sessions resumed through their own gateways and rejected port reuse.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, gateway_session() as first, gateway_session() as second:
        exercise(Path(tmp), os.environ["OPENCODE_TEST_BINARY"], {"personal": first, "work": second})
