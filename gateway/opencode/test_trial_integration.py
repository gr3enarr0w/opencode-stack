"""Exercise trial sessions without disturbing an existing OpenCode installation."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

from test_cli_ux import gateway_session, terminal

TRIAL = Path(__file__).resolve().parents[1] / "trial.py"


def exercise(home, binary, original, trial):
    project = home / "project"
    project.mkdir()
    config = json.loads((Path(__file__).parent / "opencode.json").read_text())
    provider = config["providers"]["local-gateway"]
    provider["settings"] = {
        "baseURL": original["OPENCODE_FIXTURE_GATEWAY"],
        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
    }
    config = {
        "model": config["model"],
        "enabled_providers": ["local-gateway"],
        "providers": {"local-gateway": provider},
        "policies": config.get("policies", []),
    }
    config_path = home / "existing.json"
    config_path.write_text(json.dumps(config))
    # The ordinary project selects the original client's compatibility alias.
    (project / "opencode.json").write_text(json.dumps({"model": "local-gateway/work"}))
    (home / "bin").mkdir()
    (home / "bin/opencode").symlink_to(binary)
    env = {
        "PATH": str(home / "bin") + os.pathsep + os.environ["PATH"],
        "HOME": str(home),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_STATE_HOME": str(home / "state"),
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": original["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
    }
    marker = home / "data" / "distinctive-state"
    marker.parent.mkdir(parents=True)
    marker.write_text("existing installation")
    prompts = [["alpha-" + secrets.token_hex(4), "beta-" + secrets.token_hex(4)] for _ in range(2)]
    replies = [
        ["ORCHID" + secrets.token_hex(4), "COBALT" + secrets.token_hex(4)],
        ["AMBER" + secrets.token_hex(4), "VIOLET" + secrets.token_hex(4)],
    ]
    for gateway, pair, answers in zip((original, trial), prompts, replies):
        for prompt in pair:
            (Path(gateway["OPENCODE_FIXTURE_DIR"]) / prompt).write_text(
                json.dumps([*answers, *pair, False])
            )

    def run(command, variables, success=True):
        result = subprocess.run(
            command,
            cwd=project,
            env=variables,
            capture_output=True,
            text=True,
            timeout=45,
            stdin=subprocess.DEVNULL,
        )
        assert (result.returncode == 0) == success, (result.returncode, result.stdout, result.stderr)
        return result.stdout + result.stderr

    assert replies[0][0] in run(["opencode", "run", "--standalone", prompts[0][0]], env)

    def snapshot():
        return {
            str(p.relative_to(home)): p.read_bytes()
            for root in (home / "data", home / "config", home / "state", home / "cache", project)
            if root.exists()
            for p in root.rglob("*")
            if p.is_file()
        } | {"existing.json": config_path.read_bytes()}

    before = snapshot()
    trial_env = {
        **env,
        "OPENCODE_TRIAL_GATEWAY_URL": trial["OPENCODE_FIXTURE_GATEWAY"],
        "OPENCODE_TRIAL_GATEWAY_KEY": trial["OPENCODE_FIXTURE_KEY"],
    }
    prefix = [sys.executable, "-B", str(TRIAL)]
    terminal(prefix, home, trial_env, [], turns=[(prompts[1][0], replies[1][0])], display_model="Auto")
    assert replies[1][1] in run(prefix + ["--continue", "--prompt", prompts[1][1]], trial_env)
    assert snapshot() == before, "Trial modified existing configuration or session state"
    missing = dict(trial_env)
    del missing["OPENCODE_TRIAL_GATEWAY_KEY"]
    assert "missing trial gateway key" in run(
        prefix + ["--prompt", "missing-key"], missing, success=False
    )
    assert snapshot() == before
    assert replies[0][1] in run(["opencode", "run", "--standalone", "--continue", prompts[0][1]], env)
    for gateway, expected in zip((original, trial), prompts):
        sent = (Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests").read_text().splitlines()
        assert [p for p in sent if p != "background"] == expected
    print("Trial and original sessions resumed independently; missing trial key was refused.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, gateway_session() as first, gateway_session() as second:
        exercise(Path(tmp), str(Path(os.environ["OPENCODE_TEST_BINARY"]).resolve()), first, second)
