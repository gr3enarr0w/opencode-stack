"""Exercise the independent developer role with an enabled MCP server."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from test_cli_ux import gateway_session
from test_development_agents_integration import (
    MCP_ARGS,
    MCP_CONTROL,
    MCP_SERVER,
    MCP_TOOL,
    MCP_WIRE_TOOL,
    SUCCESS,
    DevelopmentProvider,
    exercise,
    role_mcp,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from install_development_agents import install
from trial import client_config


class SingleWorkerOverlap:
    """Let one developer session pass the provider's two-worker barrier."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def notify_all(self):
        pass

    def wait_for(self, predicate, timeout=None):
        return True


class DeveloperMCPProvider(DevelopmentProvider):
    overlap = SingleWorkerOverlap()


def control_mcp(gateway, mcp):
    """Prove the same merged config exposes the MCP connector outside the roles."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "project", "data", "state", "cache"):
            (root / name).mkdir(parents=True)
        project = root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        config["mcp"] = {"servers": {MCP_SERVER: {
            "type": "remote",
            "url": f"http://127.0.0.1:{mcp.server_port}/mcp",
            "oauth": False,
            "codemode": False,
        }}}
        config.setdefault("agents", {})["mcp-control"] = {
            "mode": "primary",
            "model": "local-gateway/auto",
        }
        config["permissions"] = [
            {"action": action, "resource": "*", "effect": "allow"}
            for action in ("edit", "read", "shell", "subagent", MCP_TOOL)
        ]
        config_path = root / "config/opencode/opencode.json"
        config_path.write_text(json.dumps(config))
        install(
            project,
            {"developer_files": ["src/main.py"], "test_files": [], "checks": []},
            "install",
        )
        env = {
            "HOME": str(root / "home"),
            "PATH": os.environ["PATH"],
            "OPENCODE_CONFIG": str(config_path),
            "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        env.update({
            f"XDG_{name.upper()}_HOME": str(root / name)
            for name in ("config", "data", "state", "cache")
        })
        fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
        (fixture / "assignment").write_text(json.dumps({"role": "general"}))
        methods_before = len(mcp.methods)
        calls_before = len(mcp.calls)
        result = subprocess.run(
            [os.environ["OPENCODE_TEST_BINARY"], "run", "--standalone", "--format", "json",
             "--agent", "mcp-control", "--title", "mcp control", MCP_CONTROL],
            cwd=project, env=env, capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL,
        )
        assert result.returncode == 0, (result.stderr, result.stdout)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        errors = [event for event in events if event["type"] == "error"]
        assert not errors, errors
        texts = [event["part"]["text"] for event in events if event["type"] == "text"]
        assert texts and texts[-1] == SUCCESS, texts
        methods = mcp.methods[methods_before:]
        assert methods.count("tools/call") == 1, methods
        assert mcp.calls[calls_before:] == [(MCP_WIRE_TOOL, MCP_ARGS)]


if __name__ == "__main__":
    with gateway_session(DeveloperMCPProvider) as fixture:
        with role_mcp() as mcp:
            exercise(fixture, "stack-developer", mcp=mcp)
            assert not mcp.calls
            control_mcp(fixture, mcp)
    print(
        "Independent developer role kept assigned edits, denied shell, delegation, "
        "sibling, external and MCP access under merged permissions."
    )
