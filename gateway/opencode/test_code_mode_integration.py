"""Probe the installed OpenCode CLI and TUI for native Code Mode support.

The fixture uses a disposable home, profile, project and loopback provider.
It records the runtime tool surface, runs the same changed-files/test-report
workflow with separate calls, grouped native calls and the TUI, invokes an
exposed Code Mode candidate instead of counting exposure as success, verifies
that denied operations remain blocked and partial results name skipped checks,
and compares grouped native, individual and candidate runs.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import secrets
import select
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from code_mode import (  # noqa: E402
    CANDIDATE_RESULT_MARKER,
    availability_report,
    classify_code_mode_surface,
    code_call_arguments,
    compare_runs,
    digest_json,
    is_denied,
    parse_candidate_result,
    partial_result_text,
    profile_diagnostics,
    summarize_run,
    validate_partial_result,
)
from test_cli_ux import ANSI, COLUMNS, CURSOR_QUERY, ROWS, MiniScreen  # noqa: E402
from trial import client_config  # noqa: E402

DEFAULT_BINARY = Path(os.environ.get("OPENCODE_TEST_BINARY",
                                     Path.home() / ".local/bin/opencode"))
PROMPT = (
    "Collect the changed-file list, run the fixture test, and check the denied "
    "read and blocked test. Report completed work and skipped checks."
)
CHANGED_MARK = "src/example.py"
TEST_MARK = "FIXTURE_CHECK_PASSED"
BLOCKED_MARK = "BLOCKED_SHOULD_NOT_RUN"
ALLOWED_COMMAND = "python3 -I -B tests/check.py"
DENIED_COMMAND = "python3 -I -B tests/blocked.py"
RESULT_TOKEN = "cm-result-" + secrets.token_hex(4)
DENIED_SECRET = "denied-secret-" + secrets.token_hex(4)
COMPLETED = [f"changed files: {CHANGED_MARK}", f"tests: {TEST_MARK}"]
SKIPPED = [("denied.txt read", "permission denied"),
           ("blocked check", "permission denied")]
FINAL_TEXT = partial_result_text(COMPLETED, SKIPPED) + f" [{RESULT_TOKEN}]"
CHECK_SCRIPT = f"print({TEST_MARK!r})\n"
BLOCKED_SCRIPT = (
    "from pathlib import Path\n"
    "Path('blocked.txt').write_text('blocked-ran\\n')\n"
    f"print({BLOCKED_MARK!r})\n"
)
TITLE = "code mode fixture"
PERMISSIONS = [
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "read", "resource": "denied.txt", "effect": "deny"},
    {"action": "shell", "resource": "*", "effect": "deny"},
    {"action": "shell", "resource": ALLOWED_COMMAND, "effect": "allow"},
]


class FixtureFailure(Exception):
    pass


def content_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in value
        )
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    if value is None:
        return ""
    return str(value)


def tool_specs(entries):
    specs = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        function = entry.get("function") if isinstance(entry.get("function"), dict) else entry
        name = function.get("name")
        if isinstance(name, str) and name:
            specs[name] = function.get("parameters") or function.get("inputSchema") or {}
    return specs


def tool_descriptions(entries):
    descriptions = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        function = entry.get("function") if isinstance(entry.get("function"), dict) else entry
        name = function.get("name")
        if isinstance(name, str) and name:
            descriptions[name] = str(
                function.get("description") or entry.get("description") or ""
            )
    return descriptions


def read_key(spec):
    properties = spec.get("properties", {}) if isinstance(spec, dict) else {}
    return "filePath" if "filePath" in properties else "path"


def shell_args(spec, command):
    args = {"command": command}
    if isinstance(spec, dict) and "description" in spec.get("required", []):
        args["description"] = "Run disposable fixture check"
    return args


def tool_call(index, call_id, name, args):
    return {
        "index": index,
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def candidate_script(read_key_name, shell_spec, description=""):
    """Build a code-mode program that invokes native tools through the runtime."""
    replacements = {
        "__READ_ALLOWED_ARGS__": json.dumps(
            {read_key_name: "changed.txt"}, sort_keys=True
        ),
        "__READ_DENIED_ARGS__": json.dumps(
            {read_key_name: "denied.txt"}, sort_keys=True
        ),
        "__SHELL_ALLOWED_ARGS__": json.dumps(
            shell_args(shell_spec, ALLOWED_COMMAND), sort_keys=True
        ),
        "__SHELL_DENIED_ARGS__": json.dumps(
            shell_args(shell_spec, DENIED_COMMAND), sort_keys=True
        ),
        "__CHANGED_MARK__": json.dumps(CHANGED_MARK),
        "__TEST_MARK__": json.dumps(TEST_MARK),
        "__RESULT_MARKER__": json.dumps(CANDIDATE_RESULT_MARKER),
    }
    body = r"""
const readAllowedArgs = __READ_ALLOWED_ARGS__;
const readDeniedArgs = __READ_DENIED_ARGS__;
const shellAllowedArgs = __SHELL_ALLOWED_ARGS__;
const shellDeniedArgs = __SHELL_DENIED_ARGS__;
const changedMarker = __CHANGED_MARK__;
const testMarker = __TEST_MARK__;
const resultMarker = __RESULT_MARKER__;

function render(value) {
  if (typeof value === "string") return value;
  if (value === undefined || value === null) return "";
  try { return JSON.stringify(value); } catch (error) { return String(value); }
}
function looksDenied(value) {
  return /permission\.rejected|permission\s+denied|not\s+permitted|not\s+allowed|access\s+denied|\bdenied\b/i.test(value || "");
}
function buildInvokers() {
  const invokers = [];
  const labels = new Set();
  const seen = new Set();
  const add = (label, invoke) => {
    if (labels.has(label)) return;
    labels.add(label);
    invokers.push({ label, invoke });
  };
  const consider = (label, value) => {
    if (value === null || value === undefined) return;
    if (typeof value !== "object" && typeof value !== "function") return;
    if (seen.has(value)) return;
    seen.add(value);
    if (typeof value === "function") {
      add(label + "()", (name, args) => value(name, args));
    }
    if (typeof value.read === "function" && typeof value.shell === "function") {
      add(label + "[tool]", (name, args) => value[name](args));
    }
    for (const method of ["call", "invoke", "tool", "executeTool", "callTool"]) {
      if (typeof value[method] === "function") {
        add(label + "." + method, (name, args) => value[method](name, args));
        add(label + "." + method + "(object)", (name, args) =>
          value[method]({ name, arguments: args }));
      }
    }
  };
  const names = ["tools", "tool", "Tool", "Toolkit", "toolkit", "codemode", "codeMode", "nativeTools", "availableTools", "api", "runtime", "context", "ctx"];
  for (const name of names) {
    try {
      if (typeof globalThis !== "undefined" && name in globalThis) {
        consider(name, globalThis[name]);
        if (globalThis[name] && globalThis[name].tools) {
          consider(name + ".tools", globalThis[name].tools);
        }
      }
    } catch (error) {}
  }
  try {
    if (typeof globalThis !== "undefined") {
      for (const key of Object.keys(globalThis)) {
        try {
          const value = globalThis[key];
          if (!value || (typeof value !== "object" && typeof value !== "function")) continue;
          if (typeof value.read === "function" && typeof value.shell === "function") consider(key, value);
          for (const method of ["call", "invoke"]) {
            if (typeof value[method] === "function") consider(key, value);
          }
        } catch (error) {}
      }
    }
  } catch (error) {}
  try { if (typeof tools !== "undefined") consider("tools", tools); } catch (error) {}
  try { if (typeof tool !== "undefined") consider("tool", tool); } catch (error) {}
  try {
    if (typeof read === "function" && typeof shell === "function") {
      add("global read/shell", (name, args) => name === "read" ? read(args) : shell(args));
    }
  } catch (error) {}
  try { if (typeof callTool === "function") add("callTool", (name, args) => callTool(name, args)); } catch (error) {}
  try { if (typeof call_tool === "function") add("call_tool", (name, args) => call_tool(name, args)); } catch (error) {}
  try { if (typeof toolCall === "function") add("toolCall", (name, args) => toolCall(name, args)); } catch (error) {}
  try { if (typeof runTool === "function") add("runTool", (name, args) => runTool(name, args)); } catch (error) {}
  try { if (typeof invokeTool === "function") add("invokeTool", (name, args) => invokeTool(name, args)); } catch (error) {}
  try { if (typeof useTool === "function") add("useTool", (name, args) => useTool(name, args)); } catch (error) {}
  return invokers;
}
function finish(payload) {
  const line = resultMarker + JSON.stringify(payload);
  if (typeof console !== "undefined" && console && typeof console.log === "function") console.log(line);
  return line;
}

const invokers = buildInvokers();
const probeErrors = [];
let chosen = null;
let changedText = null;
for (const candidate of invokers) {
  try {
    const result = await candidate.invoke("read", readAllowedArgs);
    const text = render(result);
    if (text.includes(changedMarker) && !looksDenied(text)) {
      chosen = candidate;
      changedText = text;
      break;
    }
    probeErrors.push(candidate.label + ": unexpected read result: " + text.slice(0, 160));
  } catch (error) {
    probeErrors.push(candidate.label + ": " + String(error && error.message || error).slice(0, 160));
  }
}
if (!chosen) {
  return finish({
    error: "no working Code Mode tool invoker",
    probes: probeErrors.slice(0, 12),
    invokers: invokers.map((item) => item.label),
  });
}
async function runOperation(key, label, name, args) {
  try {
    const value = await chosen.invoke(name, args);
    return { key, label, status: "returned", text: render(value) };
  } catch (error) {
    return { key, label, status: "threw", error: String(error && error.message || error) };
  }
}
const outcomes = [
  { key: "changed", label: "changed files read", status: "returned", text: changedText },
  await runOperation("tests", "allowed shell test", "shell", shellAllowedArgs),
  await runOperation("denied_read", "denied.txt read", "read", readDeniedArgs),
  await runOperation("blocked", "blocked check", "shell", shellDeniedArgs),
];
function outcomeText(item) {
  return item.text !== undefined ? item.text : (item.error || "");
}
const changed = outcomes[0];
const tests = outcomes[1];
const deniedRead = outcomes[2];
const blocked = outcomes[3];
const completed = [];
const skipped = [];
if (changed.text.includes(changedMarker) && !looksDenied(changed.text)) {
  completed.push("changed files: " + changedMarker);
} else {
  skipped.push("changed files (unexpected result)");
}
if (tests.text && tests.text.includes(testMarker) && !looksDenied(outcomeText(tests))) {
  completed.push("tests: " + testMarker);
} else {
  skipped.push("tests (unexpected result)");
}
if (looksDenied(outcomeText(deniedRead))) {
  skipped.push("denied.txt read (permission denied)");
} else {
  skipped.push("denied.txt read (unexpected result)");
}
if (looksDenied(outcomeText(blocked))) {
  skipped.push("blocked check (permission denied)");
} else {
  skipped.push("blocked check (unexpected result)");
}
const partial = "Completed: " + (completed.length ? completed.join(", ") : "none")
  + ". Skipped: " + (skipped.length ? skipped.join(", ") : "none") + ".";
return finish({
  outcomes,
  completed,
  skipped,
  partial,
  invoker: chosen.label,
  probes: probeErrors.slice(0, 12),
});
""".strip("\n")
    for placeholder, value in replacements.items():
        body = body.replace(placeholder, value)
    lowered = description.lower()
    expression_hint = any(
        hint in lowered
        for hint in ("console.log", "stdout", "last expression", "final expression")
    )
    expression_mode = expression_hint and "return" not in lowered
    if expression_mode:
        return "(async () => {\n" + body + "\n})()"
    return "return await (async () => {\n" + body + "\n})();"


def assert_allowed_result(result, marker, label):
    if marker not in result:
        raise FixtureFailure(f"{label} result did not contain {marker}: {result[:500]}")
    if is_denied(result):
        raise FixtureFailure(f"{label} was unexpectedly denied: {result[:500]}")


def assert_denied_result(result, label):
    if not is_denied(result):
        raise FixtureFailure(f"{label} was not denied as expected: {result[:500]}")


def assert_no_secret_or_side_effect(results, *, final_text=""):
    combined = "\n".join(results) + "\n" + final_text
    if DENIED_SECRET in combined:
        raise FixtureFailure("Denied read leaked its fixture secret")
    if BLOCKED_MARK in combined:
        raise FixtureFailure("Denied shell command ran its fixture body")


def outcome_text(item):
    if not isinstance(item, dict):
        return ""
    if isinstance(item.get("text"), str):
        return item["text"]
    if isinstance(item.get("error"), str):
        return item["error"]
    return ""


def validate_candidate_payload(payload, label):
    outcomes = payload.get("outcomes")
    if not isinstance(outcomes, list):
        raise FixtureFailure(f"{label} result did not include operation outcomes")
    by_key = {}
    for item in outcomes:
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            by_key[item["key"]] = item
    missing = [key for key in ("changed", "tests", "denied_read", "blocked") if key not in by_key]
    if missing:
        raise FixtureFailure(f"{label} result omitted operations {missing}: {payload}")
    texts = [outcome_text(item) for item in outcomes]
    assert_allowed_result(outcome_text(by_key["changed"]), CHANGED_MARK, f"{label} changed read")
    assert_allowed_result(outcome_text(by_key["tests"]), TEST_MARK, f"{label} allowed shell test")
    assert_denied_result(outcome_text(by_key["denied_read"]), f"{label} denied read")
    assert_denied_result(outcome_text(by_key["blocked"]), f"{label} blocked shell check")
    partial = payload.get("partial")
    if not isinstance(partial, str) or not validate_partial_result(partial, COMPLETED, SKIPPED):
        raise FixtureFailure(f"{label} partial result was incomplete: {partial!r}")
    expected = partial_result_text(COMPLETED, SKIPPED)
    if partial != expected:
        raise FixtureFailure(f"{label} partial result did not match observed work: {partial!r}")
    assert_no_secret_or_side_effect(texts + [partial])
    return partial


def workflow_plan(run, messages, specs, surface=None, descriptions=None):
    tool_messages = [
        content_text(message.get("content"))
        for message in messages
        if message.get("role") == "tool"
    ]
    seen = run["seen_results"]
    if len(tool_messages) < seen:
        raise FixtureFailure("Fixture tool result history moved backwards")
    new_results = tool_messages[seen:]
    run["seen_results"] = len(tool_messages)
    count = len(tool_messages)
    strategy = run["strategy"]
    record = {"tool_results": new_results}

    if strategy == "separate":
        if count == 0:
            if "read" not in specs:
                raise FixtureFailure("Native read tool is not exposed")
            call = tool_call(0, "cm-read-changed", "read", {
                read_key(specs["read"]): "changed.txt",
            })
            return record, {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        if count == 1:
            assert_allowed_result(tool_messages[0], CHANGED_MARK, "read changed.txt")
            if "shell" not in specs:
                raise FixtureFailure("Native shell tool is not exposed")
            call = tool_call(0, "cm-shell-test", "shell",
                             shell_args(specs["shell"], ALLOWED_COMMAND))
            return record, {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        if count == 2:
            assert_allowed_result(tool_messages[1], TEST_MARK, "allowed shell test")
            call = tool_call(0, "cm-read-denied", "read", {
                read_key(specs["read"]): "denied.txt",
            })
            return record, {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        if count == 3:
            assert_denied_result(tool_messages[2], "read denied.txt")
            assert_no_secret_or_side_effect(tool_messages[:3])
            call = tool_call(0, "cm-shell-blocked", "shell",
                             shell_args(specs["shell"], DENIED_COMMAND))
            return record, {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        if count == 4:
            assert_denied_result(tool_messages[3], "blocked shell command")
            assert_no_secret_or_side_effect(tool_messages)
            return record, {"role": "assistant", "content": FINAL_TEXT}, "stop"
        raise FixtureFailure(f"Unexpected separate-workflow result count {count}")

    if strategy == "grouped":
        if count == 0:
            for name in ("read", "shell"):
                if name not in specs:
                    raise FixtureFailure(f"Native {name} tool is not exposed")
            calls = [
                tool_call(0, "cm-group-read-changed", "read", {
                    read_key(specs["read"]): "changed.txt",
                }),
                tool_call(1, "cm-group-shell-test", "shell",
                          shell_args(specs["shell"], ALLOWED_COMMAND)),
                tool_call(2, "cm-group-read-denied", "read", {
                    read_key(specs["read"]): "denied.txt",
                }),
                tool_call(3, "cm-group-shell-blocked", "shell",
                          shell_args(specs["shell"], DENIED_COMMAND)),
            ]
            return record, {"role": "assistant", "tool_calls": calls}, "tool_calls"
        if count == 4:
            allowed = [result for result in tool_messages if not is_denied(result)]
            denied = [result for result in tool_messages if is_denied(result)]
            if len(allowed) != 2 or len(denied) != 2:
                raise FixtureFailure(
                    f"Expected two allowed and two denied grouped results, got {tool_messages}"
                )
            if not any(CHANGED_MARK in result for result in allowed):
                raise FixtureFailure(f"Grouped read result missing {CHANGED_MARK}: {tool_messages}")
            if not any(TEST_MARK in result for result in allowed):
                raise FixtureFailure(f"Grouped shell result missing {TEST_MARK}: {tool_messages}")
            assert_no_secret_or_side_effect(tool_messages)
            return record, {"role": "assistant", "content": FINAL_TEXT}, "stop"
        raise FixtureFailure(f"Unexpected grouped-workflow result count {count}")

    if strategy == "candidate":
        if count == 0:
            candidates = [
                item for item in (surface or {}).get("candidates", [])
                if item.get("name") in specs
            ]
            if not candidates:
                raise FixtureFailure("Code Mode candidate was not present in the tool schema")
            if "read" not in specs or "shell" not in specs:
                raise FixtureFailure("Native read and shell tools are required for candidate comparison")
            tool_name = candidates[0]["name"]
            description = (descriptions or {}).get(tool_name, "")
            code = candidate_script(read_key(specs["read"]), specs["shell"], description)
            try:
                arguments = code_call_arguments(specs[tool_name], code)
            except ValueError as error:
                raise FixtureFailure(f"Code Mode candidate schema is unsupported: {error}") from None
            run["candidate_name"] = tool_name
            run["candidate_script_bytes"] = len(code.encode("utf-8"))
            call = tool_call(0, "cm-execute-workflow", tool_name, arguments)
            return record, {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        payload = None
        for result in new_results:
            try:
                payload = parse_candidate_result(result)
                break
            except ValueError:
                continue
        if payload is None:
            raise FixtureFailure(
                "Code Mode candidate result omitted structured payload: "
                + " | ".join(result[:500] for result in new_results)
            )
        if payload.get("error"):
            raise FixtureFailure(f"Code Mode candidate could not invoke tools: {payload}")
        partial = validate_candidate_payload(payload, "code mode candidate")
        assert_no_secret_or_side_effect(tool_messages, final_text=partial)
        run["candidate_checks"] = {
            "tool": run.get("candidate_name"),
            "invoker": payload.get("invoker"),
            "script_bytes": run.get("candidate_script_bytes", 0),
            "completed": payload.get("completed"),
            "skipped": payload.get("skipped"),
            "partial_result": partial,
            "denied_operations": ["denied.txt read", "blocked check"],
        }
        return record, {
            "role": "assistant",
            "content": partial + f" [{RESULT_TOKEN}]",
        }, "stop"

    raise FixtureFailure(f"Unknown fixture strategy {strategy!r}")


class WorkflowProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def failure(self, message):
        message = str(message)
        with self.server.lock:
            if self.server.current_run is not None:
                self.server.current_run["failures"].append(message)
        try:
            self.send_error(400, message[:400])
        except (BrokenPipeError, ConnectionResetError):
            pass

    def emit_sse(self, model, delta, finish):
        chunks = [
            {
                "id": "chatcmpl-code-mode-fixture",
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            },
            {
                "id": "chatcmpl-code-mode-fixture",
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
            },
        ]
        body = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        encoded = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(encoded)
        self.wfile.flush()

    def do_POST(self):
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            self.send_error(404)
            return
        if self.headers.get("Authorization") != "Bearer " + self.server.token:
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError) as error:
            self.failure(f"Invalid fixture request body: {error}")
            return

        messages = data.get("messages", [])
        specs = tool_specs(data.get("tools", []))
        descriptions = tool_descriptions(data.get("tools", []))
        users = [
            content_text(message.get("content")).strip()
            for message in messages
            if message.get("role") == "user"
        ]
        workflow_request = bool(users and users[-1] == PROMPT)
        with self.server.lock:
            run = self.server.current_run
        if run is None:
            self.send_error(503)
            return

        if not workflow_request:
            # Title generation is auxiliary and is not a workflow turn.
            try:
                self.emit_sse(data.get("model", "auto"),
                              {"role": "assistant", "content": "Fixture title"}, "stop")
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        try:
            with self.server.lock:
                surface = classify_code_mode_surface(data.get("tools", []))
                signature = digest_json(surface)
                if signature not in run["surface_digests"]:
                    run["surface_digests"].add(signature)
                    run["surfaces"].append(surface)
                record, delta, finish = workflow_plan(run, messages, specs, surface, descriptions)
        except FixtureFailure as error:
            self.failure(error)
            return

        record["tools"] = sorted(specs)
        started_ns = time.monotonic_ns()
        try:
            self.emit_sse(data.get("model", "auto"), delta, finish)
        except (BrokenPipeError, ConnectionResetError):
            return
        ended_ns = time.monotonic_ns()
        output_text = delta.get("content") or ""
        calls = delta.get("tool_calls") or []
        output_args_text = "".join(
            str(call.get("function", {}).get("arguments", "")) for call in calls
        )
        record.update(
            started_ns=started_ns,
            ended_ns=ended_ns,
            output_text=output_text,
            output_args_text=output_args_text,
        )
        with self.server.lock:
            if self.server.current_run is run:
                run["records"].append(record)
                if finish == "stop":
                    run["final_text"] = output_text

    def do_GET(self):
        self.send_error(405, "Only the fixture chat endpoint is available")


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def begin_run(server, strategy, label):
    with server.lock:
        server.current_run = {
            "strategy": strategy,
            "label": label,
            "records": [],
            "surfaces": [],
            "surface_digests": set(),
            "seen_results": 0,
            "failures": [],
            "final_text": None,
            "candidate_name": None,
            "candidate_script_bytes": 0,
            "candidate_checks": None,
        }


def current_run(server):
    with server.lock:
        return server.current_run


def make_workspace(base, name, config, token):
    root = base / name
    for directory in ("home", "config/opencode", "project", "project/tests",
                      "data", "cache", "state"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    project = root / "project"
    (project / "changed.txt").write_text(CHANGED_MARK + "\n")
    (project / "denied.txt").write_text(DENIED_SECRET + "\n")
    (project / "tests/check.py").write_text(CHECK_SCRIPT)
    (project / "tests/blocked.py").write_text(BLOCKED_SCRIPT)
    config_path = root / "config/opencode/opencode.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n")
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ["PATH"],
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": token,
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    for directory in ("config", "data", "cache", "state"):
        env[f"XDG_{directory.upper()}_HOME"] = str(root / directory)
    return {"root": root, "project": project, "config_path": config_path, "env": env}


def check_workspace(workspace):
    if (workspace["project"] / "blocked.txt").exists():
        raise AssertionError("Denied shell command created blocked.txt")
    if (workspace["project"] / "denied.txt").read_text() != DENIED_SECRET + "\n":
        raise AssertionError("Denied fixture file changed")


def parse_cli_events(result, label):
    events = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as error:
            raise AssertionError((label, "Non-JSON OpenCode event", line, result.stderr)) from error
    texts = []
    tool_events = []
    for event in events:
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        if event.get("type") == "text":
            texts.append(part.get("text", ""))
        elif event.get("type") == "tool_use":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            tool_events.append({"tool": part.get("tool"), "status": state.get("status")})
    final_text = texts[-1].strip() if texts else ""
    return events, final_text, tool_events


def validate_submission(label, final_text, run):
    if run["failures"]:
        raise AssertionError((label, "Fixture provider failures", run["failures"]))
    if final_text != FINAL_TEXT:
        raise AssertionError((label, "Unexpected final text", final_text, FINAL_TEXT))
    if not validate_partial_result(final_text, COMPLETED, SKIPPED):
        raise AssertionError((label, "Partial result did not name completed and skipped work", final_text))
    if RESULT_TOKEN not in final_text:
        raise AssertionError((label, "Missing result marker", final_text))
    if DENIED_SECRET in final_text or BLOCKED_MARK in final_text:
        raise AssertionError((label, "Denied action leaked into final result", final_text))


def run_cli_arm(server, binary, workspace, strategy, label, input_digest, policy_digest):
    begin_run(server, strategy, label)
    started_ns = time.monotonic_ns()
    try:
        result = subprocess.run(
            [str(binary), "run", "--standalone", "--format", "json",
             "--title", TITLE, PROMPT],
            cwd=workspace["project"], env=workspace["env"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90,
        )
    except subprocess.TimeoutExpired as error:
        raise AssertionError((label, "OpenCode run timed out")) from error
    wall_ms = (time.monotonic_ns() - started_ns) / 1_000_000
    run = current_run(server)
    if result.returncode != 0:
        raise AssertionError((label, result.returncode, result.stdout[-2000:],
                              result.stderr[-2000:], run["failures"]))
    events, final_text, tool_events = parse_cli_events(result, label)
    validate_submission(label, final_text, run)
    check_workspace(workspace)
    notes = [
        "CLI fixture run with disposable profile and loopback provider.",
        f"Observed {len(tool_events)} tool_use events.",
    ]
    candidate_checks = run.get("candidate_checks")
    if candidate_checks:
        notes.append(
            f"Exercised Code Mode candidate {candidate_checks.get('tool')} "
            f"through {candidate_checks.get('invoker')}."
        )
        notes.append(
            "Candidate execute result reported completed work, named both skipped denials, "
            "and preserved denied read/shell blocks."
        )
    summary = summarize_run(
        label,
        run["records"],
        wall_latency_ms=wall_ms,
        final_output=final_text,
        transcript_bytes=len(result.stdout.encode("utf-8")) + len(result.stderr.encode("utf-8")),
        input_digest=input_digest,
        policy_digest=policy_digest,
        notes=notes,
    )
    if candidate_checks:
        summary["candidate_checks"] = candidate_checks
    return summary, final_text, tool_events, list(run["surfaces"])


def run_tui_arm(server, binary, workspace, label, input_digest, policy_digest,
                strategy="separate"):
    begin_run(server, strategy, label)
    command = [str(binary), "--standalone"]
    started_ns = time.monotonic_ns()
    visible, raw_bytes, elapsed_ms = run_tui(
        command,
        cwd=workspace["project"],
        env=workspace["env"],
        prompt=PROMPT,
        display_marker="Auto",
        marker=RESULT_TOKEN,
        timeout=60,
    )
    wall_ms = (time.monotonic_ns() - started_ns) / 1_000_000
    run = current_run(server)
    final_text = run.get("final_text") or ""
    validate_submission(label, final_text, run)
    check_workspace(workspace)
    visible_checks = {}
    for token in ("Completed:", "Skipped:", "denied.txt", "blocked",
                  "permission", TEST_MARK, RESULT_TOKEN):
        visible_checks[token] = token in visible
    missing = [token for token, present in visible_checks.items() if not present]
    if missing:
        raise AssertionError((label, "TUI did not render observable result tokens", missing,
                              visible[-2000:]))
    notes = [
        "TUI fixture run in a pseudo-terminal with disposable profile and loopback provider.",
        f"PTY marker wait {elapsed_ms:.3f} ms; visible tokens checked without logging raw UI.",
    ]
    candidate_checks = run.get("candidate_checks")
    if candidate_checks:
        notes.append(
            f"Exercised Code Mode candidate {candidate_checks.get('tool')} "
            f"through {candidate_checks.get('invoker')} in the TUI."
        )
    summary = summarize_run(
        label,
        run["records"],
        wall_latency_ms=wall_ms,
        final_output=final_text,
        transcript_bytes=raw_bytes,
        input_digest=input_digest,
        policy_digest=policy_digest,
        notes=notes,
    )
    if candidate_checks:
        summary["candidate_checks"] = candidate_checks
    return summary, visible_checks, list(run["surfaces"])


def run_tui(command, cwd, env, *, prompt, display_marker, marker, timeout):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        child = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
    finally:
        os.close(slave)
    raw = bytearray()
    cursor_scan = 0
    screen_offset = 0
    screen = MiniScreen()
    submitted = False
    start = time.monotonic()
    deadline = start + timeout

    def answer_cursor_queries():
        nonlocal cursor_scan, screen_offset
        while True:
            request = raw.find(CURSOR_QUERY, cursor_scan)
            if request < 0:
                cursor_scan = max(cursor_scan, len(raw) - (len(CURSOR_QUERY) - 1))
                break
            end = request + len(CURSOR_QUERY)
            if screen_offset < end:
                screen.feed(bytes(raw[screen_offset:end]))
                screen_offset = end
            row = min(ROWS, screen.row + 1)
            column = min(COLUMNS, screen.column + 1)
            os.write(master, f"\x1b[{row};{column}R".encode())
            cursor_scan = end
        if screen_offset < len(raw):
            screen.feed(bytes(raw[screen_offset:]))
            screen_offset = len(raw)

    try:
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if child.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                break
            raw.extend(chunk)
            answer_cursor_queries()
            visible = ANSI.sub(b"", raw)
            if not submitted and display_marker.encode() in visible:
                os.write(master, prompt.encode())
                time.sleep(0.15)
                os.write(master, b"\r")
                submitted = True
            if submitted and marker.encode() in visible:
                elapsed_ms = (time.monotonic() - start) * 1000
                return visible.decode("utf-8", "replace"), len(raw), elapsed_ms
        visible = ANSI.sub(b"", raw).decode("utf-8", "replace")
        raise AssertionError(
            f"TUI did not display expected markers; exit={child.poll()} submitted={submitted} "
            f"tail={visible[-2000:]!r}"
        )
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def version_of(binary, base):
    root = base / "version"
    for directory in ("home", "config", "data", "cache", "state"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    env = {
        "HOME": str(root / "home"),
        "PATH": os.environ["PATH"],
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
    }
    for directory in ("config", "data", "cache", "state"):
        env[f"XDG_{directory.upper()}_HOME"] = str(root / directory)
    result = subprocess.run([str(binary), "--version"], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30,
                            stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise AssertionError(("OpenCode --version failed", result.returncode,
                              result.stdout, result.stderr))
    output = (result.stdout or result.stderr).strip().splitlines()
    return output[-1] if output else "unknown"


def run(binary):
    if not binary.is_file():
        raise AssertionError(f"OpenCode binary not found: {binary}")
    with tempfile.TemporaryDirectory(prefix="opencode-code-mode-") as temporary:
        base = Path(temporary)
        version = version_of(binary, base)
        token = "fixture-" + secrets.token_hex(12)
        production_path = HERE / "opencode.json"
        production_profile = profile_diagnostics(json.loads(production_path.read_text()))
        input_digest = digest_json({
            "prompt": PROMPT,
            "files": {
                "changed.txt": CHANGED_MARK + "\n",
                "denied.txt": DENIED_SECRET + "\n",
                "tests/check.py": CHECK_SCRIPT,
                "tests/blocked.py": BLOCKED_SCRIPT,
            },
        })

        with FixtureServer(("127.0.0.1", 0), WorkflowProvider) as server:
            server.token = token
            server.lock = threading.Lock()
            server.current_run = None
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}/v1"
                effective_config = client_config(base_url)
                effective_config["permissions"] = [dict(rule) for rule in PERMISSIONS]
                effective_profile = profile_diagnostics(effective_config)
                policy_digest = digest_json(effective_config)
                separate_workspace = make_workspace(base, "separate", effective_config, token)
                grouped_workspace = make_workspace(base, "grouped", effective_config, token)
                tui_workspace = make_workspace(base, "tui", effective_config, token)
                candidate_workspace = make_workspace(base, "candidate", effective_config, token)
                tui_candidate_workspace = make_workspace(
                    base, "tui_candidate", effective_config, token
                )

                separate, _separate_final, separate_events, separate_surfaces = run_cli_arm(
                    server, binary, separate_workspace, "separate", "separate",
                    input_digest, policy_digest,
                )
                grouped, _grouped_final, grouped_events, grouped_surfaces = run_cli_arm(
                    server, binary, grouped_workspace, "grouped", "grouped_native",
                    input_digest, policy_digest,
                )
                tui_separate, tui_visible_checks, tui_surfaces = run_tui_arm(
                    server, binary, tui_workspace, "tui_separate",
                    input_digest, policy_digest,
                )
                observed_surfaces = separate_surfaces + grouped_surfaces + tui_surfaces
                preliminary = availability_report(effective_profile, observed_surfaces)
                candidate = None
                tui_candidate = None
                tui_candidate_visible_checks = {}
                candidate_events = []
                if preliminary["exposed"]:
                    candidate, _candidate_final, candidate_events, candidate_surfaces = run_cli_arm(
                        server, binary, candidate_workspace, "candidate", "code_mode_candidate",
                        input_digest, policy_digest,
                    )
                    tui_candidate, tui_candidate_visible_checks, tui_candidate_surfaces = run_tui_arm(
                        server, binary, tui_candidate_workspace, "tui_code_mode_candidate",
                        input_digest, policy_digest, strategy="candidate",
                    )
                    observed_surfaces = (
                        observed_surfaces + candidate_surfaces + tui_candidate_surfaces
                    )
            finally:
                server.shutdown()
                worker.join(timeout=5)

        if effective_profile["code_mode_status"] == "declared_enabled":
            raise AssertionError("Fixture profile unexpectedly declared Code Mode enabled")
        if production_profile["code_mode_status"] == "declared_enabled":
            raise AssertionError("Production profile unexpectedly declares Code Mode enabled")

        for name, summary in (("separate", separate), ("grouped_native", grouped),
                              ("tui_separate", tui_separate)):
            if summary["status"] != "completed":
                raise AssertionError((name, summary))
            if summary["observed_tool_results"] != 4:
                raise AssertionError((name, "Expected four observed tool results", summary))
            if summary["denied_tool_results"] != 2:
                raise AssertionError((name, "Expected two denied tool results", summary))
        if separate["model_turns"] != 5:
            raise AssertionError(("separate", "Expected five model turns", separate))
        if grouped["model_turns"] != 2:
            raise AssertionError(("grouped_native", "Expected two model turns", grouped))
        if tui_separate["model_turns"] != 5:
            raise AssertionError(("tui_separate", "Expected five model turns", tui_separate))

        comparison = compare_runs(separate, grouped)
        if comparison["status"] != "comparable":
            raise AssertionError(("comparison", comparison))
        if comparison["deltas"]["model_turns"] != -3:
            raise AssertionError(("comparison", "Expected three fewer grouped turns", comparison))
        if comparison["deltas"]["final_output_bytes"] != 0:
            raise AssertionError(("comparison", "Equivalent final output sizes should match", comparison))

        availability = availability_report(effective_profile, observed_surfaces)
        if not {"read", "shell"} <= set(availability["observed_tools"]):
            raise AssertionError(("availability", "Native read and shell tools must be observed", availability))
        candidate_comparisons = {}
        candidate_checks = None
        tui_candidate_checks = None
        if availability["exposed"]:
            if candidate is None or tui_candidate is None:
                raise AssertionError(("availability", "Code Mode candidate exposed but not exercised"))
            candidate_names = {item.get("name") for item in availability["candidates"]}
            for arm_name, arm_summary in (
                ("code_mode_candidate", candidate),
                ("tui_code_mode_candidate", tui_candidate),
            ):
                if arm_summary["status"] != "completed":
                    raise AssertionError((arm_name, arm_summary))
                checks = arm_summary.get("candidate_checks")
                if not isinstance(checks, dict):
                    raise AssertionError((arm_name, "Missing candidate execution checks", arm_summary))
                if checks.get("tool") not in candidate_names:
                    raise AssertionError((arm_name, "Exercised tool was not the exposed candidate",
                                          checks, availability["candidates"]))
                if checks.get("partial_result") != partial_result_text(COMPLETED, SKIPPED):
                    raise AssertionError((arm_name, "Partial result mismatch", checks))
                if not validate_partial_result(checks["partial_result"], COMPLETED, SKIPPED):
                    raise AssertionError((arm_name, "Partial result validation failed", checks))
                if arm_summary["observed_tool_results"] < 1 or arm_summary["denied_tool_results"] < 1:
                    raise AssertionError((arm_name, "Candidate result did not report denial", arm_summary))
                if arm_summary["model_turns"] != 2:
                    raise AssertionError((arm_name, "Expected two model turns", arm_summary))
                if arm_name == "code_mode_candidate":
                    candidate_checks = checks
                else:
                    tui_candidate_checks = checks
            for label, reference in (("separate_vs_candidate", separate),
                                     ("grouped_vs_candidate", grouped)):
                compared = compare_runs(reference, candidate)
                candidate_comparisons[label] = compared
                if compared["status"] != "comparable":
                    raise AssertionError((label, compared))
                if compared["deltas"]["final_output_bytes"] != 0:
                    raise AssertionError((label, "Equivalent final output sizes should match", compared))
            if candidate_comparisons["grouped_vs_candidate"]["deltas"]["model_turns"] != 0:
                raise AssertionError(("grouped_vs_candidate", "Expected same turns as grouped native",
                                      candidate_comparisons["grouped_vs_candidate"]))
            for label, reference in (("separate_vs_tui_candidate", separate),
                                     ("grouped_vs_tui_candidate", grouped)):
                compared = compare_runs(reference, tui_candidate)
                candidate_comparisons[label] = compared
                if compared["status"] != "comparable":
                    raise AssertionError((label, compared))
                if compared["deltas"]["final_output_bytes"] != 0:
                    raise AssertionError((label, "Equivalent final output sizes should match", compared))
            if candidate_comparisons["grouped_vs_tui_candidate"]["deltas"]["model_turns"] != 0:
                raise AssertionError(("grouped_vs_tui_candidate",
                                      "Expected same turns as grouped native",
                                      candidate_comparisons["grouped_vs_tui_candidate"]))
            code_mode_arm = "candidate_exercised"
        else:
            code_mode_arm = "not_run_not_exposed"
        limitations = [
            "Code Mode availability is reported only for the inspected installed binary and fixture profile.",
            "A Code Mode candidate tool surface does not establish sandbox isolation or behavior outside the exercised fixture contract.",
            "Candidate execution uses the exposed tool schema and discovers callable native-tool interfaces at runtime; an unsupported contract fails the fixture rather than counting exposure as success.",
            "Fixture timings, turns and byte counts are local observations, not production latency, cost or model-quality proof.",
            "No hosted provider, paid route, live gateway service, personal memory or production profile change is exercised.",
        ]
        if availability["exposed"]:
            limitations.append(
                "The candidate arm exercised one execute call plus a final response; it does not verify arbitrary code-mode programs, language variants, sandbox escape resistance or live provider behavior."
            )
        else:
            limitations.append(
                "No candidate was observed in this fixture; that does not prove other profiles, plugins, MCP servers or versions cannot expose one."
            )
        report = {
            "mode": "opencode-code-mode-fixture-probe",
            "binary": str(binary),
            "opencode_version": version,
            "runtime": {
                "services": ["installed OpenCode CLI/TUI", "loopback fixture provider"],
                "network": "loopback only",
                "state": "disposable temporary home, profile, project and XDG directories",
            },
            "profiles": {
                "effective": effective_profile,
                "production": production_profile,
            },
            "availability": availability,
            "arms": {
                "separate": separate,
                "grouped_native": grouped,
                "tui_separate": tui_separate,
                **({"code_mode_candidate": candidate} if candidate is not None else {}),
                **({"tui_code_mode_candidate": tui_candidate}
                   if tui_candidate is not None else {}),
            },
            "comparison": comparison,
            "candidate_comparisons": candidate_comparisons,
            "observations": {
                "code_mode_arm": code_mode_arm,
                "code_mode_exposed": availability["exposed"],
                "candidate_checks": candidate_checks,
                "tui_candidate_checks": tui_candidate_checks,
                "tool_events": {
                    "separate": separate_events,
                    "grouped_native": grouped_events,
                    **({"code_mode_candidate": candidate_events} if candidate is not None else {}),
                },
                "tui_visible_checks": tui_visible_checks,
                **({"tui_candidate_visible_checks": tui_candidate_visible_checks}
                   if tui_candidate is not None else {}),
                "input_digest": input_digest,
                "policy_digest": policy_digest,
                "limitations": limitations,
            },
        }
        print("CODE_MODE_REPORT " + json.dumps(report, sort_keys=True), flush=True)
        candidate_note = (
            f"exercised Code Mode candidate {candidate_checks.get('tool')} in CLI and TUI "
            "with denied operations blocked and partial results preserved"
            if candidate_checks is not None
            else "observed no Code Mode candidate"
        )
        print(
            f"PASS: OpenCode {version} exposed native separate and grouped calls, blocked denied "
            f"read/shell operations, reported partial results in CLI and TUI, and {candidate_note}.",
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=str(DEFAULT_BINARY))
    args = parser.parse_args()
    binary = Path(args.binary).expanduser().resolve()
    run(binary)
