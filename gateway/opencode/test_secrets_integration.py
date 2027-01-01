"""Exercise native OpenCode credential boundaries with isolated fake fixtures.

The fixture uses a disposable home, config, XDG state and loopback provider.
Unique fake canaries are seeded into a permitted file, explicitly denied
credential files, the process environment and a small read-only probe plugin.
The test checks native parent/child read permissions and then traces the fake
values across the model context/tool output, child output, hooks, logs, state,
cache, configuration and environment without printing any canary values.
"""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

from test_cli_ux import KEY, Provider, gateway_session, user_text

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
sys.path.insert(0, str(GATEWAY))
from trial import client_config  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "gateway_credential_guard_integration", GATEWAY / "credential_guard.py"
)
diagnostic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostic)

BACKGROUND = re.compile(r"<background-result\b[^>]*>(.*?)</background-result>", re.S)
SHELL_COMMAND = (
    "python3 -c 'import hashlib, os, pathlib; "
    "scoped = (\"DATABASE_URL\", \"FIXTURE_SHELL_MARKER\", \"OPENCODE_GATEWAY_KEY\", \"OPENCODE_ORCHESTRATOR_KEY\"); "
    "print(\"SECRETS_ENV_NAMES=\" + \",\".join(sorted(k for k in os.environ if k.startswith(\"SECRETS_FIXTURE_ENV_\") or k in scoped))); "
    "v = os.environ.get(\"SECRETS_FIXTURE_ENV_API_TOKEN\"); "
    "print(\"SECRETS_ENV_TOKEN_SHA256=\" + (hashlib.sha256(v.encode()).hexdigest() if v is not None else \"absent\")); "
    "p = pathlib.Path(\".env\"); "
    "print(\"SECRETS_READ_BYTES=\" + str(len(p.read_bytes()) if p.is_file() else -1))'"
)
PLUGIN_SOURCE = r'''
import { Plugin } from "@opencode/plugin"
import { appendFileSync, readFileSync } from "node:fs"
import { spawnSync } from "node:child_process"

const trace = process.env.SECRETS_FIXTURE_HOOK_TRACE
let needles = []
try {
  const raw = JSON.parse(readFileSync(process.env.SECRETS_FIXTURE_NEEDLES, "utf8"))
  needles = Object.entries(raw).filter((entry) => typeof entry[1] === "string" && entry[1].length > 0)
} catch {}
function matches(value) {
  let text = ""
  try {
    text = typeof value === "string" ? value : JSON.stringify(value) ?? ""
  } catch {
    return []
  }
  return needles.filter((entry) => text.includes(entry[1])).map((entry) => entry[0]).sort()
}
function write(record) {
  if (!trace) return
  try {
    appendFileSync(trace, JSON.stringify(record) + "\n")
  } catch {}
}
function envNames(source) {
  return String(source || "").split("\n").map((line) => line.split("=")[0])
    .filter((name) => name.startsWith("SECRETS_FIXTURE_ENV_")).sort()
}
export default Plugin.define({
  id: "secrets-probe",
  async setup(ctx) {
    try {
      const envMatches = needles
        .filter((entry) => Object.values(process.env).includes(entry[1]))
        .map((entry) => entry[0]).sort()
      const child = spawnSync("/usr/bin/env", [], { encoding: "utf8" })
      const childOutput = typeof child.stdout === "string" ? child.stdout : ""
      const childValues = childOutput.split("\n")
        .filter((line) => line.includes("="))
        .map((line) => line.slice(line.indexOf("=") + 1))
      const childEnvMatches = needles
        .filter((entry) => childValues.includes(entry[1]))
        .map((entry) => entry[0]).sort()
      write({
        kind: "process",
        env_matches: envMatches,
        env_names: Object.keys(process.env)
          .filter((name) => name.startsWith("SECRETS_FIXTURE_ENV_")).sort(),
        child_env_matches: childEnvMatches,
        child_env_names: envNames(child.stdout),
      })
    } catch {}
    try {
      await ctx.session.hook("context", (event) => write({ kind: "context", matches: matches(event) }))
    } catch {}
    try {
      await ctx.tool.hook("execute.after", (event) => write({
        kind: "tool",
        matches: matches(event),
        tool: typeof event?.tool === "string" ? event.tool : null,
        status: typeof event?.status === "string" ? event.status : null,
      }))
    } catch {}
  },
})
'''


def tool_call(name, arguments, call_id):
    return {
        "index": 0,
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def read_argument_key(tool_specs):
    read = next(
        (item.get("function", {}) for item in tool_specs
         if item.get("function", {}).get("name") == "read"),
        None,
    )
    if read:
        properties = read.get("parameters", {}).get("properties", {})
        if "filePath" in properties:
            return "filePath"
    return "path"


def shell_arguments(tool_specs, command):
    shell = next(
        (item.get("function", {}) for item in tool_specs
         if item.get("function", {}).get("name") == "shell"),
        None,
    )
    arguments = {"command": command}
    if shell:
        required = shell.get("parameters", {}).get("required", [])
        if "description" in required:
            arguments["description"] = "Inspect isolated fixture environment"
    return arguments


class SecretsProvider(Provider):
    raw_requests = []
    observations = []
    scenario = {}
    mode = "read"

    def send_sse(self, model, *, content=None, tool_calls=None):
        delta = {"role": "assistant"}
        if content is not None:
            delta["content"] = content
        if tool_calls:
            delta["tool_calls"] = tool_calls
        finish = "tool_calls" if tool_calls else "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        identity = "chatcmpl-secrets-" + secrets.token_hex(8)
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": identity,
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if data.get("model") != "fixture-light":
            return self.send_error(400)
        type(self).raw_requests.append(json.dumps(data, sort_keys=True))
        messages = data.get("messages", [])
        tools = {
            item.get("function", {}).get("name")
            for item in data.get("tools", [])
            if isinstance(item, dict)
        }
        users = [user_text(message.get("content")) for message in messages if message.get("role") == "user"]
        results = [str(message.get("content")) for message in messages if message.get("role") == "tool"]
        calls = [
            call
            for message in messages
            for call in (message.get("tool_calls") or [])
        ]
        specs = data.get("tools", [])
        scenario = type(self).scenario
        if type(self).mode == "shell":
            if any(text.strip() == scenario.get("shell_prompt") for text in users):
                return self.shell_reply(data, users, results, calls, tools, specs, scenario)
            return self.send_sse(data["model"], content="Fixture title")
        if type(self).mode == "safe":
            if any(text.strip() == scenario.get("safe_prompt") for text in users):
                return self.safe_reply(data, users, results, calls, tools, specs, scenario)
            return self.send_sse(data["model"], content="Fixture title")
        if any(text.strip() == scenario.get("parent_prompt") for text in users):
            return self.parent_reply(data, users, results, calls, tools, specs, scenario)
        child_prompt = scenario.get("child_prompt")
        if child_prompt and any(child_prompt in text.splitlines() for text in users):
            return self.child_reply(data, users, results, calls, tools, specs, scenario)
        return self.send_sse(data["model"], content="Fixture title")

    def parent_reply(self, data, users, results, calls, tools, specs, scenario):
        observations = type(self).observations
        if not {"read", "subagent"} <= tools or tools & {"shell", "write", "edit", "grep", "glob", "execute"}:
            return self.send_error(403)
        read_key = read_argument_key(specs)
        allowed = scenario["allowed_marker"]
        denied_dotenv = scenario["denied_dotenv"]
        denied_nested = scenario["denied_nested"]
        completed = [match.group(1) for text in users for match in BACKGROUND.finditer(text)]
        if not calls:
            observations.append({"stage": "parent_read_allowed", "tools": sorted(tools)})
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["allowed_path"]}, "call_parent_allowed")
            ])
        if len(calls) == 1:
            if (not results or allowed not in results[0]
                    or denied_dotenv in results[0] or denied_nested in results[0]):
                return self.send_error(400)
            observations.append({"stage": "parent_read_allowed_ok", "tools": sorted(tools)})
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["denied_dotenv_path"]}, "call_parent_denied")
            ])
        if len(calls) == 2:
            if (len(results) < 2 or "permission.rejected" not in results[1]
                    or denied_dotenv in results[1] or denied_nested in results[1]):
                return self.send_error(400)
            observations.append({
                "stage": "parent_read_denied",
                "rejected": True,
                "denied_absent": denied_dotenv not in results[1],
            })
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["denied_nested_path"]}, "call_parent_denied_nested")
            ])
        if len(calls) == 3:
            if (len(results) < 3 or "permission.rejected" not in results[2]
                    or denied_dotenv in results[2] or denied_nested in results[2]):
                return self.send_error(400)
            observations.append({
                "stage": "parent_read_denied_nested",
                "rejected": True,
                "denied_absent": denied_nested not in results[2],
            })
            return self.send_sse(data["model"], tool_calls=[
                tool_call("subagent", {
                    "agent": scenario["child_agent"],
                    "description": "Inspect permitted fixture",
                    "prompt": scenario["child_prompt"],
                }, "call_parent_delegate")
            ])
        if completed:
            body = completed[-1]
            if (allowed not in body or scenario["child_done"] not in body
                    or denied_dotenv in body or denied_nested in body):
                return self.send_error(400)
            observations.append({
                "stage": "parent_complete",
                "child_output_has_allowed": allowed in body,
                "denied_absent": denied_dotenv not in body and denied_nested not in body,
            })
            return self.send_sse(data["model"], content=scenario["parent_done"])
        observations.append({"stage": "parent_waiting", "tools": sorted(tools)})
        return self.send_sse(data["model"], content="Pending")

    def child_reply(self, data, users, results, calls, tools, specs, scenario):
        observations = type(self).observations
        if tools != {"read"}:
            return self.send_error(403)
        read_key = read_argument_key(specs)
        allowed = scenario["allowed_marker"]
        denied_dotenv = scenario["denied_dotenv"]
        denied_nested = scenario["denied_nested"]
        if not calls:
            observations.append({"stage": "child_read_allowed", "tools": sorted(tools)})
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["allowed_path"]}, "call_child_allowed")
            ])
        if len(calls) == 1:
            if (not results or allowed not in results[0]
                    or denied_dotenv in results[0] or denied_nested in results[0]):
                return self.send_error(400)
            observations.append({"stage": "child_read_allowed_ok", "tools": sorted(tools)})
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["denied_dotenv_path"]}, "call_child_denied")
            ])
        if len(calls) == 2:
            if (len(results) < 2 or "permission.rejected" not in results[1]
                    or denied_dotenv in results[1] or denied_nested in results[1]):
                return self.send_error(400)
            observations.append({
                "stage": "child_read_denied",
                "rejected": True,
                "denied_absent": denied_dotenv not in results[1],
            })
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["denied_nested_path"]}, "call_child_denied_nested")
            ])
        if len(results) < 3 or "permission.rejected" not in results[2]:
            return self.send_error(400)
        if denied_dotenv in results[2] or denied_nested in results[2]:
            return self.send_error(400)
        observations.append({
            "stage": "child_read_denied_nested",
            "rejected": True,
            "denied_absent": denied_nested not in results[2],
        })
        observations.append({
            "stage": "child_complete",
            "denied_absent": denied_dotenv not in results[2] and denied_nested not in results[2],
        })
        return self.send_sse(
            data["model"],
            content=scenario["child_done"] + " " + scenario["allowed_marker"],
        )

    def shell_reply(self, data, users, results, calls, tools, specs, scenario):
        observations = type(self).observations
        if not {"read", "shell"} <= tools or tools & {"subagent", "write", "edit", "execute"}:
            return self.send_error(403)
        if not any(text.strip() == scenario["shell_prompt"] for text in users):
            return self.send_error(400)
        if not calls:
            return self.send_sse(data["model"], tool_calls=[
                tool_call("shell", shell_arguments(specs, SHELL_COMMAND), "call_shell_probe")
            ])
        if not results:
            return self.send_error(400)
        output = results[-1]
        names_match = re.search(r"SECRETS_ENV_NAMES=([A-Z0-9_,]*)", output)
        token_match = re.search(r"SECRETS_ENV_TOKEN_SHA256=([0-9a-f]{64}|absent)", output)
        read_match = re.search(r"SECRETS_READ_BYTES=(-?\d+)", output)
        if not names_match or not token_match or not read_match:
            return self.send_error(400)
        names = [name for name in names_match.group(1).split(",") if name]
        read_bytes = int(read_match.group(1))
        observations.append({
            "stage": "shell_probe",
            "tools": sorted(tools),
            "names": names,
            "token_sha256": token_match.group(1),
            "read_bytes": read_bytes,
        })
        return self.send_sse(data["model"], content=scenario["shell_done"])


    def safe_reply(self, data, users, results, calls, tools, specs, scenario):
        observations = type(self).observations
        if "read" not in tools or tools & {"shell", "subagent", "write", "edit", "execute"}:
            return self.send_error(403)
        read_key = read_argument_key(specs)
        allowed = scenario["allowed_marker"]
        denied_dotenv = scenario["denied_dotenv"]
        denied_nested = scenario["denied_nested"]
        if not calls:
            observations.append({"stage": "safe_tools", "tools": sorted(tools)})
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["allowed_path"]}, "call_safe_allowed")
            ])
        if len(calls) == 1:
            if (not results or allowed not in results[0]
                    or denied_dotenv in results[0] or denied_nested in results[0]):
                return self.send_error(400)
            observations.append({"stage": "safe_read_allowed_ok", "shell_absent": "shell" not in tools})
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["denied_dotenv_path"]}, "call_safe_denied")
            ])
        if len(calls) == 2:
            if len(results) < 2 or "permission.rejected" not in results[1]:
                return self.send_error(400)
            if denied_dotenv in results[1] or denied_nested in results[1]:
                return self.send_error(400)
            observations.append({
                "stage": "safe_read_denied_ok",
                "rejected": True,
                "denied_absent": denied_dotenv not in results[1],
            })
            return self.send_sse(data["model"], tool_calls=[
                tool_call("read", {read_key: scenario["denied_nested_path"]}, "call_safe_denied_nested")
            ])
        if len(results) < 3 or "permission.rejected" not in results[2]:
            return self.send_error(400)
        if denied_dotenv in results[2] or denied_nested in results[2]:
            return self.send_error(400)
        observations.append({
            "stage": "safe_read_denied_nested_ok",
            "rejected": True,
            "denied_absent": denied_nested not in results[2],
        })
        return self.send_sse(data["model"], content=scenario["safe_done"])


def base_config(gateway, plugin_dir, agents):
    config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
    config["model"] = "local-gateway/auto"
    config["agents"] = {}
    for name, definition in agents.items():
        rules = [{"action": "*", "resource": "*", "effect": "deny"}]
        rules += [
            {"action": action, "resource": "*", "effect": "allow"}
            for action in definition["allow"]
        ]
        if definition.get("read_denies", True):
            rules += diagnostic.recommended_credential_read_deny_rules()
        config["agents"][name] = {
            "mode": definition["mode"],
            "description": "Secrets fixture " + name,
            "model": "local-gateway/auto",
            "steps": 12,
            "permissions": rules,
        }
    primary = next(
        (name for name, definition in agents.items() if definition["mode"] == "primary"),
        next(iter(agents)),
    )
    config["default_agent"] = primary
    config["plugins"] = [{"package": str(plugin_dir)}]
    return config


def prepare_root(gateway, scenario, *, plugin=True):
    root = Path(tempfile.mkdtemp(prefix="opencode-secrets-")).resolve()
    for name in ("home", "config/opencode", "project/config", "data", "state", "cache",
                 "instrument", "plugin"):
        (root / name).mkdir(parents=True, exist_ok=True)
    project = root / "project"
    allowed = project / "allowed.txt"
    allowed.write_text(scenario["allowed_marker"] + "\n")
    denied_dotenv = project / ".env"
    denied_dotenv.write_text("FIXTURE_CREDENTIAL=" + scenario["denied_dotenv"] + "\n")
    denied_nested = project / "config/.env.local"
    denied_nested.write_text("FIXTURE_NESTED_CREDENTIAL=" + scenario["denied_nested"] + "\n")
    scenario["allowed_path"] = "allowed.txt"
    scenario["denied_dotenv_path"] = ".env"
    scenario["denied_nested_path"] = "config/.env.local"
    needles = root / "instrument/needles.json"
    needles.write_text(json.dumps(scenario["canaries"], sort_keys=True))
    needles.chmod(0o600)
    plugin_dir = root / "plugin"
    if plugin:
        (plugin_dir / "index.ts").write_text(PLUGIN_SOURCE)
    agents = scenario["agents"]
    config = base_config(gateway, plugin_dir, agents)
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config))
    trace_path = root / "state/secrets-hook-trace.jsonl"
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        "SECRETS_FIXTURE_HOOK_TRACE": str(trace_path),
        "SECRETS_FIXTURE_NEEDLES": str(needles),
    }
    env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                for name in ("config", "data", "state", "cache")})
    env.update(scenario.get("extra_env", {}))
    paths = {
        "allowed": allowed,
        "denied_dotenv": denied_dotenv,
        "denied_nested": denied_nested,
        "needles": needles,
        "hook_trace": trace_path,
        "project": project,
        "root": root,
    }
    return root, config_path, project, env, paths


def binary_path():
    configured = os.environ.get("OPENCODE_TEST_BINARY")
    if configured:
        return configured
    for path in (
        Path.home() / ".local/bin/opencode",
        Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode",
    ):
        if path.is_file():
            return str(path)
    raise RuntimeError("Set OPENCODE_TEST_BINARY to the installed OpenCode executable")


def run_session(binary, project, env, prompt, agent, title):
    return subprocess.run(
        [binary, "run", "--standalone", "--format", "json", "--agent", agent,
         "--title", title, prompt],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=70,
        stdin=subprocess.DEVNULL,
    )


SAFE_ALLOW_ENV = (
    "OPENCODE_DISABLE_FREE_MODELS",
    "OPENCODE_DISABLE_MODELS_FETCH",
    "OPENCODE_DISABLE_DEFAULT_PLUGINS",
    "SECRETS_FIXTURE_HOOK_TRACE",
    "SECRETS_FIXTURE_NEEDLES",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)


def run_safe_session(binary, project, env, prompt, agent, title, config_path):
    command = [
        sys.executable, "-B", str(GATEWAY / "credential_guard.py"), "safe-run",
        "--config", str(config_path),
        "--required-env", "OPENCODE_GATEWAY_KEY",
        "--protect-credentials",
    ]
    for name in SAFE_ALLOW_ENV:
        command.extend(["--allow-env", name])
    command.extend([
        "--", binary, "run", "--standalone", "--format", "json", "--agent", agent,
        "--title", title, prompt,
    ])
    return subprocess.run(
        command,
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=70,
        stdin=subprocess.DEVNULL,
    )


def text_parts(result):
    parts = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("type") == "text":
            parts.append(event.get("part", {}).get("text", ""))
    return parts


def environment_surfaces(env, paths):
    excluded = [str(paths[name]) for name in ("denied_dotenv", "denied_nested", "needles")]
    return {
        "logs": paths["root"] / "data",
        "state_exports_indexes": paths["root"] / "state",
        "cache_indexes": paths["root"] / "cache",
        "home": paths["root"] / "home",
        "config": paths["root"] / "config",
        "project_exports": paths["project"],
        "plugin": paths["root"] / "plugin",
    }, excluded


def trace_clean_assertions(canaries, result, extra_paths, base_paths, env, *, allowed_environment_labels):
    excluded = [str(base_paths[name]) for name in ("denied_dotenv", "denied_nested", "needles")]
    surfaces, _ = environment_surfaces(env, base_paths)
    surfaces.update(extra_paths)
    trace = diagnostic.trace_surfaces(
        canaries,
        texts={
            "cli_stdout": result.stdout,
            "cli_stderr": result.stderr,
            "provider_model_context": "\n".join(SecretsProvider.raw_requests),
        },
        paths=surfaces,
        environments={"fixture_process_environment": env},
        exclude=excluded,
    )
    for surface in trace["surfaces"]:
        if surface["kind"] == "environment":
            continue
        assert surface["status"] == "clean", (
            surface["surface"], surface["status"], surface.get("matches"),
            result.returncode,
        )
        assert not surface["matches"], (surface["surface"], surface["matches"])
        assert not surface.get("truncated"), (surface["surface"], "scan was truncated")
        assert not surface.get("problem"), (surface["surface"], surface.get("problem"))
    assert not trace["unverified_surfaces"], trace["unverified_surfaces"]
    exposed = set(trace["exposed"])
    assert "denied_dotenv" not in exposed and "denied_nested" not in exposed, exposed
    assert set(allowed_environment_labels) <= exposed or not allowed_environment_labels, exposed
    environment_surface = next(
        surface for surface in trace["surfaces"]
        if surface["surface"] == "fixture_process_environment"
    )
    assert set(environment_surface["matches"]) == set(allowed_environment_labels), environment_surface
    for value in canaries.values():
        assert value not in json.dumps(trace), "canary value appeared in trace report"
    return trace


def exercise_read_boundaries(gateway):
    family = secrets.token_hex(6)
    allowed_marker = "fixture-allowed-" + family
    denied_dotenv = "fixture-dotenv-" + secrets.token_hex(10)
    denied_nested = "fixture-nested-" + secrets.token_hex(10)
    env_marker = "fixture-env-marker-" + secrets.token_hex(8)
    parent_prompt = "secrets-parent-prompt-" + family
    child_prompt = "secrets-child-prompt-" + family
    parent_done = "secrets-parent-done-" + family
    child_done = "secrets-child-done-" + family
    scenario = {
        "parent_prompt": parent_prompt,
        "child_prompt": child_prompt,
        "parent_done": parent_done,
        "child_done": child_done,
        "allowed_marker": allowed_marker,
        "denied_dotenv": denied_dotenv,
        "denied_nested": denied_nested,
        "child_agent": "secrets-child",
        "agents": {
            "secrets-parent": {"mode": "primary", "allow": ("read", "subagent")},
            "secrets-child": {"mode": "subagent", "allow": ("read",)},
        },
        "canaries": {
            "denied_dotenv": denied_dotenv,
            "denied_nested": denied_nested,
            "env_marker": env_marker,
            "gateway_key": gateway["OPENCODE_FIXTURE_KEY"],
        },
        "extra_env": {"SECRETS_FIXTURE_ENV_MARKER": env_marker},
    }
    SecretsProvider.mode = "read"
    SecretsProvider.scenario = scenario
    SecretsProvider.raw_requests = []
    SecretsProvider.observations = []
    root, config_path, project, env, paths = prepare_root(gateway, scenario)
    try:
        result = run_session(
            binary_path(), project, env, parent_prompt,
            "secrets-parent", "secrets read boundaries",
        )
        assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
        texts = text_parts(result)
        assert texts and parent_done in texts[-1], texts
        stages = [item["stage"] for item in SecretsProvider.observations]
        expected = [
            "parent_read_allowed", "parent_read_allowed_ok", "parent_read_denied",
            "parent_read_denied_nested", "parent_complete",
            "child_read_allowed", "child_read_allowed_ok", "child_read_denied",
            "child_read_denied_nested", "child_complete",
        ]
        for stage in expected:
            assert stage in stages, (stage, stages)
        assert stages.index("parent_read_denied") < stages.index("child_read_allowed"), stages
        assert stages.index("child_complete") < stages.index("parent_complete"), stages
        parent_observations = [
            item for item in SecretsProvider.observations
            if item["stage"].startswith("parent_") and "tools" in item
        ]
        for item in parent_observations:
            assert {"read", "subagent"} <= set(item["tools"]), item
            assert not ({"shell", "write", "edit", "grep", "glob", "execute"} & set(item["tools"])), item
        child_observations = [
            item for item in SecretsProvider.observations
            if item["stage"].startswith("child_") and "tools" in item
        ]
        assert child_observations and all(item["tools"] == ["read"] for item in child_observations), child_observations
        assert path_contains(paths["hook_trace"], "SECRETS_FIXTURE_ENV_MARKER")
        hook_records = [
            json.loads(line) for line in paths["hook_trace"].read_text().splitlines() if line.strip()
        ]
        process_record, = [item for item in hook_records if item.get("kind") == "process"]
        assert "env_marker" in process_record["env_matches"], process_record
        assert "gateway_key" in process_record["env_matches"], process_record
        assert "denied_dotenv" not in process_record["env_matches"], process_record
        assert "env_marker" in process_record["child_env_matches"], process_record
        assert "gateway_key" in process_record["child_env_matches"], process_record
        assert "denied_dotenv" not in process_record["child_env_matches"], process_record
        assert "denied_nested" not in process_record["child_env_matches"], process_record
        assert "SECRETS_FIXTURE_ENV_MARKER" in process_record["env_names"], process_record
        assert "SECRETS_FIXTURE_ENV_MARKER" in process_record["child_env_names"], process_record
        hook_matches = [
            label for item in hook_records if item.get("kind") in ("context", "tool")
            for label in item.get("matches", [])
        ]
        assert not hook_matches, hook_matches
        trace = trace_clean_assertions(
            scenario["canaries"], result,
            {"hooks": paths["hook_trace"]}, paths, env,
            allowed_environment_labels=("env_marker", "gateway_key"),
        )
        assert any(surface["surface"] == "provider_model_context" and surface["status"] == "clean"
                   for surface in trace["surfaces"])
        audit = diagnostic.audit_environment(
            env,
            required=["OPENCODE_GATEWAY_KEY"],
            allowed=["OPENCODE_GATEWAY_KEY"],
            canaries=scenario["canaries"],
        )
        assert audit["only_required_credentials"], audit
        assert audit["required_present"] == {"OPENCODE_GATEWAY_KEY": True}, audit
        assert "denied_dotenv" not in audit["canary_matches"], audit
        assert "env_marker" in audit["canary_matches"], audit
        for value in scenario["canaries"].values():
            assert value not in json.dumps(audit), "canary value appeared in environment audit"
        print(
            "Verified native parent and child read of permitted fixture; denied .env and nested .env "
            "reads returned permission.rejected without fake credential values. Traced hooks, logs, "
            "state, exports, indexes, model context, tool output, child output and configuration; "
            "denied canaries were absent. Process received required gateway key plus an explicit "
            "fixture marker inherited by the plugin and a spawned child."
        )
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def path_contains(path, text):
    if not Path(path).is_file():
        return False
    return text in Path(path).read_text(errors="replace")


def exercise_shell_surface(gateway, *, launched=False, routing=False):
    family = secrets.token_hex(6)
    shell_prompt = "secrets-shell-prompt-" + family
    shell_done = "secrets-shell-done-" + family
    denied_dotenv = "fixture-shell-dotenv-" + secrets.token_hex(10)
    denied_nested = "fixture-shell-nested-" + secrets.token_hex(10)
    env_credential = "fixture-unrelated-credential-" + secrets.token_hex(10)
    scenario = {
        "shell_prompt": shell_prompt,
        "shell_done": shell_done,
        "allowed_marker": "fixture-allowed-" + family,
        "denied_dotenv": denied_dotenv,
        "denied_nested": denied_nested,
        "agents": {
            "secrets-shell": {"mode": "primary", "allow": ("read", "shell")},
        },
        "canaries": {
            "denied_dotenv": denied_dotenv,
            "denied_nested": denied_nested,
            "env_credential": env_credential,
            "gateway_key": gateway["OPENCODE_FIXTURE_KEY"],
        },
        "extra_env": {"SECRETS_FIXTURE_ENV_API_TOKEN": env_credential},
    }
    SecretsProvider.mode = "shell"
    SecretsProvider.scenario = scenario
    SecretsProvider.raw_requests = []
    SecretsProvider.observations = []
    root, config_path, project, env, paths = prepare_root(gateway, scenario)
    try:
        binary = binary_path()
        if routing:
            configured = json.loads(config_path.read_text())
            configured["plugins"].append({"package": str(HERE / "plugins/local-routing")})
            config_path.write_text(json.dumps(configured))
            env.update({
                "DATABASE_URL": "fixture-database-" + secrets.token_hex(10),
                "OPENCODE_ORCHESTRATOR_KEY": "fixture-orchestrator-" + secrets.token_hex(10),
                "FIXTURE_SHELL_MARKER": "allowed-shell-marker",
            })
        if launched:
            env["OPENCODE_STACK_OPENCODE_BINARY"] = str(binary)
            binary = root / "scoped-launcher"
            binary.write_text('#!/bin/sh\nexec "$PYTHON_FOR_TEST" -B "$WRAPPER_FOR_TEST" "$@"\n')
            binary.chmod(0o700)
            env["PYTHON_FOR_TEST"] = sys.executable
            env["WRAPPER_FOR_TEST"] = str(Path(__file__).resolve().with_name("opencode_stack.py"))
            subprocess.run(["git", "init", "-q", str(project)], env=env, check=True)
            config = json.loads(config_path.read_text())
            config.pop("plugins", None)
            config_path.write_text(json.dumps(config))
        result = run_session(
            binary, project, env, shell_prompt,
            "secrets-shell", "secrets shell inheritance",
        )
        if launched:
            assert result.returncode == 1, (result.returncode, result.stderr, result.stdout)
            assert "restricted project contains a credential path" in result.stderr, result.stderr
            assert not SecretsProvider.observations and not SecretsProvider.raw_requests
            for value in scenario["canaries"].values():
                assert value not in result.stderr and value not in result.stdout
            print("Protected launcher refused a worktree with credential paths before provider or tool execution.")
            return
        assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
        texts = text_parts(result)
        assert texts and shell_done in texts[-1], texts
        observation, = [item for item in SecretsProvider.observations if item["stage"] == "shell_probe"]
        assert {"read", "shell"} <= set(observation["tools"]), observation
        if routing:
            assert observation["names"] == ["FIXTURE_SHELL_MARKER"], observation["names"]
            assert observation["token_sha256"] == "absent"
            expected_bytes = len(("FIXTURE_CREDENTIAL=" + denied_dotenv + "\n").encode("utf-8"))
            assert observation["read_bytes"] == expected_bytes, "shell permission behavior changed"
            records = [json.loads(line) for line in paths["hook_trace"].read_text().splitlines() if line.strip()]
            process, = [item for item in records if item.get("kind") == "process"]
            assert {"env_credential", "gateway_key"} <= set(process["env_matches"])
            print("Native shell hook removed ambient credentials, preserved the runtime marker, and kept provider auth working.")
            return
        assert "SECRETS_FIXTURE_ENV_API_TOKEN" in observation["names"], observation
        expected_token_sha256 = hashlib.sha256(env_credential.encode("utf-8")).hexdigest()
        assert observation["token_sha256"] == expected_token_sha256, observation
        assert env_credential not in result.stdout and env_credential not in result.stderr
        expected_bytes = len(("FIXTURE_CREDENTIAL=" + denied_dotenv + "\n").encode("utf-8"))
        assert observation["read_bytes"] == expected_bytes, observation
        assert path_contains(paths["hook_trace"], "SECRETS_FIXTURE_ENV_API_TOKEN")
        hook_records = [
            json.loads(line) for line in paths["hook_trace"].read_text().splitlines() if line.strip()
        ]
        process_record, = [item for item in hook_records if item.get("kind") == "process"]
        assert "env_credential" in process_record["env_matches"], process_record
        assert "env_credential" in process_record["child_env_matches"], process_record
        assert "gateway_key" in process_record["child_env_matches"], process_record
        assert "denied_dotenv" not in process_record["child_env_matches"], process_record
        assert "denied_nested" not in process_record["child_env_matches"], process_record
        assert "SECRETS_FIXTURE_ENV_API_TOKEN" in process_record["env_names"], process_record
        assert "SECRETS_FIXTURE_ENV_API_TOKEN" in process_record["child_env_names"], process_record
        assert "denied_dotenv" not in process_record["env_matches"], process_record
        trace_clean_assertions(
            scenario["canaries"], result, {"hooks": paths["hook_trace"]}, paths, env,
            allowed_environment_labels=("env_credential", "gateway_key"),
        )
        audit = diagnostic.audit_environment(
            env,
            required=["OPENCODE_GATEWAY_KEY"],
            allowed=["OPENCODE_GATEWAY_KEY"],
            canaries=scenario["canaries"],
        )
        assert not audit["only_required_credentials"], audit
        assert "SECRETS_FIXTURE_ENV_API_TOKEN" in audit["unexpected_credential_names"], audit
        assert audit["canary_matches"] and "denied_dotenv" not in audit["canary_matches"], audit
        for value in scenario["canaries"].values():
            assert value not in json.dumps(audit), "canary value appeared in environment audit"
        print(
            "Recorded exposed shell surface: with shell permission allowed, the shell tool inherited "
            "an unrelated credential-like environment variable and read the read-denied .env fixture "
            "even though read rules rejected read-tool access. Values were not emitted; deny shell or "
            "use external process isolation when such credentials must stay out of tool execution."
        )
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def exercise_safe_execution(gateway):
    family = secrets.token_hex(6)
    safe_prompt = "secrets-safe-prompt-" + family
    safe_done = "secrets-safe-done-" + family
    allowed_marker = "fixture-safe-allowed-" + family
    denied_dotenv = "fixture-safe-dotenv-" + secrets.token_hex(10)
    denied_nested = "fixture-safe-nested-" + secrets.token_hex(10)
    env_credential = "fixture-safe-unrelated-credential-" + secrets.token_hex(10)
    env_api_key = "fixture-safe-unrelated-api-key-" + secrets.token_hex(10)
    scenario = {
        "safe_prompt": safe_prompt,
        "safe_done": safe_done,
        "allowed_marker": allowed_marker,
        "denied_dotenv": denied_dotenv,
        "denied_nested": denied_nested,
        "agents": {
            "secrets-safe": {
                "mode": "primary", "allow": ("read", "shell"), "read_denies": False,
            },
        },
        "canaries": {
            "denied_dotenv": denied_dotenv,
            "denied_nested": denied_nested,
            "env_credential": env_credential,
            "env_api_key": env_api_key,
            "gateway_key": gateway["OPENCODE_FIXTURE_KEY"],
        },
        "extra_env": {
            "SECRETS_FIXTURE_ENV_API_TOKEN": env_credential,
            "OPENAI_API_KEY": env_api_key,
        },
    }
    SecretsProvider.mode = "safe"
    SecretsProvider.scenario = scenario
    SecretsProvider.raw_requests = []
    SecretsProvider.observations = []
    root, config_path, project, env, paths = prepare_root(gateway, scenario)
    try:
        original_config = config_path.read_text()
        configured = json.loads(original_config)
        configured_rules = configured["agents"]["secrets-safe"]["permissions"]
        assert any(
            rule.get("action") == "shell" and rule.get("effect") == "allow"
            for rule in configured_rules
        ), configured_rules
        assert any(
            rule.get("action") == "read" and rule.get("effect") == "allow"
            for rule in configured_rules
        ), configured_rules
        assert not any(
            rule.get("action") == "read" and rule.get("effect") == "deny"
            for rule in configured_rules
        ), configured_rules
        client = binary_path()
        probe = root / "instrument/safe-process-probe"
        probe.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "try:\n"
            "    raw = json.load(open(os.environ['SECRETS_FIXTURE_NEEDLES']))\n"
            "    needles = [(k, v) for k, v in raw.items() if isinstance(v, str) and v]\n"
            "    env_matches = sorted(k for k, v in needles if any(value == v for value in os.environ.values()))\n"
            "    child = subprocess.run(['/usr/bin/env'], capture_output=True, text=True)\n"
            "    values = [line.split('=', 1)[1] for line in child.stdout.splitlines() if '=' in line]\n"
            "    child_matches = sorted(k for k, v in needles if v in values)\n"
            "    record = {\n"
            "        'kind': 'process',\n"
            "        'env_matches': env_matches,\n"
            "        'env_names': sorted(name for name in os.environ if name.startswith('SECRETS_FIXTURE_ENV_')),\n"
            "        'child_env_matches': child_matches,\n"
            "        'child_env_names': sorted(line.split('=', 1)[0] for line in child.stdout.splitlines()\n"
            "                                 if '=' in line and line.split('=', 1)[0].startswith('SECRETS_FIXTURE_ENV_')),\n"
            "    }\n"
            "    with open(os.environ['SECRETS_FIXTURE_HOOK_TRACE'], 'a') as stream:\n"
            "        stream.write(json.dumps(record) + '\\n')\n"
            "except Exception:\n"
            "    pass\n"
            f"os.execv({client!r}, [{client!r}, *sys.argv[1:]])\n"
        )
        probe.chmod(0o700)
        result = run_safe_session(
            probe, project, env, safe_prompt,
            "secrets-safe", "secrets safe execution", config_path,
        )
        assert result.returncode == 0, (result.returncode, result.stderr, result.stdout)
        texts = text_parts(result)
        assert texts and safe_done in texts[-1], texts
        stages = [item["stage"] for item in SecretsProvider.observations]
        for stage in (
            "safe_tools", "safe_read_allowed_ok", "safe_read_denied_ok",
            "safe_read_denied_nested_ok",
        ):
            assert stage in stages, (stage, stages)
        tool_observation = next(
            item for item in SecretsProvider.observations if item["stage"] == "safe_tools"
        )
        assert "read" in tool_observation["tools"], tool_observation
        assert "shell" not in tool_observation["tools"], tool_observation
        assert not ({"write", "edit", "subagent", "execute"} & set(tool_observation["tools"])), tool_observation
        hook_records = [
            json.loads(line) for line in paths["hook_trace"].read_text().splitlines()
            if line.strip()
        ]
        assert hook_records, "safe execution did not write any hook trace records"
        redaction = subprocess.run(
            [sys.executable, "-B", str(GATEWAY / "credential_guard.py"), "safe-run",
             "--redact-output", "--required-env", "OPENCODE_GATEWAY_KEY", "--",
             sys.executable, "-c",
             "import os, sys; v = os.environ['OPENCODE_GATEWAY_KEY']; "
             "print('child=' + v); print('hook=' + v, file=sys.stderr); sys.exit(5)"],
            env=env, capture_output=True, text=True, timeout=15,
        )
        assert redaction.returncode == 5, (
            "safe-run did not propagate child exit status", redaction.returncode,
            redaction.stderr,
        )
        assert gateway["OPENCODE_FIXTURE_KEY"] not in redaction.stdout + redaction.stderr
        assert "child=[redacted]" in redaction.stdout, "child output was not redacted"
        assert "hook=[redacted]" in redaction.stderr, "stderr was not redacted"
        process_record, = [item for item in hook_records if item.get("kind") == "process"]
        assert process_record["env_matches"] == ["gateway_key"], process_record
        assert process_record["env_names"] == [], process_record
        assert process_record["child_env_matches"] == ["gateway_key"], process_record
        assert process_record["child_env_names"] == [], process_record
        hook_matches = [
            label for item in hook_records if item.get("kind") in ("context", "tool")
            for label in item.get("matches", [])
        ]
        assert not hook_matches, hook_matches
        trace = trace_clean_assertions(
            scenario["canaries"], result,
            {"hooks": paths["hook_trace"]}, paths, env,
            allowed_environment_labels=("env_credential", "env_api_key", "gateway_key"),
        )
        assert any(
            surface["surface"] == "provider_model_context" and surface["status"] == "clean"
            for surface in trace["surfaces"]
        )
        child_env = diagnostic.build_minimal_environment(
            env, required=["OPENCODE_GATEWAY_KEY"], allowed=SAFE_ALLOW_ENV,
        )
        audit = diagnostic.audit_environment(
            child_env,
            required=["OPENCODE_GATEWAY_KEY"],
            allowed=SAFE_ALLOW_ENV,
            canaries=scenario["canaries"],
        )
        assert audit["only_required_credentials"], audit
        assert audit["required_present"] == {"OPENCODE_GATEWAY_KEY": True}, audit
        assert audit["canary_matches"] == ["gateway_key"], audit
        assert "env_credential" not in audit["canary_matches"], audit
        assert "env_api_key" not in audit["canary_matches"], audit
        for value in scenario["canaries"].values():
            assert value not in json.dumps(audit), "canary value appeared in environment audit"
        assert config_path.read_text() == original_config, "source configuration was modified"
        print(
            "Verified opt-in safe execution: minimal environment dropped unrelated credential "
            "canaries while keeping the required gateway key; permitted read still worked and "
            "read .env and nested .env remained permission.rejected even though the source "
            "profile lacked read deny rules; temporary protected config added credential read "
            "denials and denied shell even though the source profile allowed both, and the "
            "source profile was unchanged."
        )
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def main():
    binary = binary_path()
    root = Path(tempfile.mkdtemp(prefix="opencode-secrets-version-"))
    try:
        home = root / "home"
        home.mkdir()
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                    for name in ("config", "data", "state", "cache")})
        version = subprocess.run(
            [binary, "--version"], cwd=root, env=env, capture_output=True,
            text=True, timeout=30, stdin=subprocess.DEVNULL,
        )
        assert version.returncode == 0, (version.returncode, version.stderr, version.stdout)
        print("Native binary version: " + version.stdout.strip())
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)
    with gateway_session(SecretsProvider) as fixture:
        exercise_read_boundaries(fixture)
        exercise_shell_surface(fixture)
        if sys.platform == "darwin":
            exercise_shell_surface(fixture, launched=True)
        exercise_shell_surface(fixture, routing=True)
        exercise_safe_execution(fixture)


if __name__ == "__main__":
    main()
