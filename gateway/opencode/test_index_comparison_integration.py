"""Independent native capability check and disposable-index comparison fixture.

This script only collects evidence for the local-index story.  It makes no
behavior change and activates no index.  ``--binary`` runs the real installed
OpenCode executable against disposable loopback fixtures with a temporary
HOME/XDG tree.  ``--unit`` exercises only the in-process fixture index and
decision policy.

The comparison deliberately records what was observed.  Missing native
symbol/LSP support, missing tool timings, a version mismatch or failed fixture
controls remain unverified instead of being treated as a measured improvement.
"""

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from threading import Thread
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
for path in (str(HERE), str(HERE.parent)):
    if path not in sys.path:
        sys.path.insert(0, path)

if __package__:
    from ..index_comparison import (
        CREDENTIAL_FILE,
        CREDENTIAL_PATTERN,
        DEFINITION_LINE,
        FAKE_CREDENTIAL_MARKER,
        FAKE_CREDENTIAL_VALUE,
        FINAL_TEXT,
        FIXTURE_FILES,
        GENERATED_IGNORED_MARKER,
        HOST,
        IGNORED_GENERATED_FILE,
        IGNORED_LOG_FILE,
        IGNORED_LOG_MARKER,
        OBSOLETE_FILE,
        OBSOLETE_MARKER,
        PRICING_TEMPLATE,
        QUESTIONS,
        RATES_CHANGED,
        RATES_CHANGED_MARKER,
        RATES_ORIGINAL,
        RATES_ORIGINAL_MARKER,
        TARGET_VERSION,
        THRESHOLD,
        TOKEN,
        WORKTREE_A_MARKER,
        WORKTREE_B_MARKER,
        CandidateIndex,
        IndexStore,
        Question,
        build_inventory,
        collect_fixture,
        decide_from_report,
        evaluate_threshold,
        exercise_index_controls,
        find_symbol_tool,
        find_text_search_tool,
        measure_candidate_index,
        prepare_worktrees,
        search_tool_arguments,
        symbol_tool_arguments,
        tokenize,
        tool_definitions,
        write_project,
    )
    from ..lsp import LspBridge, running_server
    from ..test_index_comparison import IndexFixtureTests
    from ..test_lsp import write_fixture_server
    from .fixture_proxy import proxy
    from .test_context_session import text, turn_result
else:
    from index_comparison import (
        CREDENTIAL_FILE,
        CREDENTIAL_PATTERN,
        DEFINITION_LINE,
        FAKE_CREDENTIAL_MARKER,
        FAKE_CREDENTIAL_VALUE,
        FINAL_TEXT,
        FIXTURE_FILES,
        GENERATED_IGNORED_MARKER,
        HOST,
        IGNORED_GENERATED_FILE,
        IGNORED_LOG_FILE,
        IGNORED_LOG_MARKER,
        OBSOLETE_FILE,
        OBSOLETE_MARKER,
        PRICING_TEMPLATE,
        QUESTIONS,
        RATES_CHANGED,
        RATES_CHANGED_MARKER,
        RATES_ORIGINAL,
        RATES_ORIGINAL_MARKER,
        TARGET_VERSION,
        THRESHOLD,
        TOKEN,
        WORKTREE_A_MARKER,
        WORKTREE_B_MARKER,
        CandidateIndex,
        IndexStore,
        Question,
        build_inventory,
        collect_fixture,
        decide_from_report,
        evaluate_threshold,
        exercise_index_controls,
        find_symbol_tool,
        find_text_search_tool,
        measure_candidate_index,
        prepare_worktrees,
        search_tool_arguments,
        symbol_tool_arguments,
        tokenize,
        tool_definitions,
        write_project,
    )
    from lsp import LspBridge, running_server
    from test_index_comparison import IndexFixtureTests
    from test_lsp import write_fixture_server
    from fixture_proxy import proxy

    # Direct script execution adds GATEWAY ahead of this directory on
    # sys.path, where gateway/test_context_session.py shadows the sibling
    # helper by module name. Load the sibling fixture by path instead.
    import importlib.util

    _session_path = HERE / "test_context_session.py"
    _spec = importlib.util.spec_from_file_location(
        "_opencode_test_context_session", _session_path
    )
    if _spec is None or _spec.loader is None:
        raise ImportError(f"Cannot load context session fixture: {_session_path}")
    _session = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_session)
    text, turn_result = _session.text, _session.turn_result


def isolated_env(root, config_path=None, token=None):
    root = Path(root)
    for name in ("home", "config", "data", "cache", "state", "tmp"):
        (root / name).mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "TEMP": str(root / "tmp"),
        "TMP": str(root / "tmp"),
        "LANG": "en_US.UTF-8",
        "TERM": "xterm-256color",
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }
    for name in ("config", "data", "cache", "state"):
        env[f"XDG_{name.upper()}_HOME"] = str(root / name)
    if config_path is not None:
        env["OPENCODE_CONFIG"] = str(config_path)
    if token is not None:
        env["OPENCODE_GATEWAY_KEY"] = token
    return env


def build_client_config(proxy_client, endpoint, mcp_url=None):
    parsed = urlparse(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "::1", "localhost")
        or not parsed.port
        or parsed.path != "/v1"
    ):
        raise ValueError("Expected an isolated loopback fixture endpoint")
    provider = json.loads(json.dumps(proxy_client["providers"]["local-gateway"]))
    provider["settings"] = {
        "baseURL": endpoint,
        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
        "includeUsage": True,
    }
    source_models = provider.get("models") or {}
    base_model = source_models.get("work") or source_models.get("light") or source_models.get("auto")
    if not isinstance(base_model, dict):
        raise ValueError("Generated fixture profile did not offer a light-compatible model")
    model = json.loads(json.dumps(base_model))
    model["name"] = "Index comparison fixture"
    model["limit"] = {"context": 100000, "output": 4096}
    model.pop("id", None)
    provider["models"] = {"light": model}
    policies = proxy_client.get("policies") or [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
    ]
    config = {
        "$schema": "https://opencode.ai/config.json",
        "model": "local-gateway/light",
        "small_model": "local-gateway/light",
        "enabled_providers": ["local-gateway"],
        "providers": {"local-gateway": provider},
        "policies": json.loads(json.dumps(policies)),
        "compaction": {"auto": False, "prune": False},
    }
    if mcp_url is not None:
        parsed_mcp = urlparse(mcp_url)
        if (
            parsed_mcp.scheme != "http"
            or parsed_mcp.hostname not in ("127.0.0.1", "::1", "localhost")
            or not parsed_mcp.port
            or parsed_mcp.path != "/mcp"
        ):
            raise ValueError("Expected an isolated loopback fixture MCP endpoint")
        config["mcp"] = {
            "servers": {
                "lsp": {
                    "type": "remote",
                    "url": mcp_url,
                    "oauth": False,
                    "codemode": False,
                }
            }
        }
        config["permissions"] = [
            {"action": action, "resource": "*", "effect": "allow"}
            for action in (
                "read",
                "grep",
                "glob",
                "lsp_status",
                "lsp_diagnostics",
                "lsp_definition",
                "lsp_references",
            )
        ]
    return config


def config_digest(config):
    return hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class BaselineHandler(BaseHTTPRequestHandler):
    """Loopback synthetic provider: captures tools and drives native searches."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self.send_error(400)
            return
        state = self.server
        if self.headers.get("Authorization") != "Bearer " + state.upstream_key:
            self.send_error(403)
            return
        if data.get("model") != "fixture-light":
            self.send_error(403)
            return
        definitions = tool_definitions(data.get("tools") or [])
        messages = data.get("messages") or []
        latest_user = ""
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                latest_user = text(message).strip()
                break
        tool_messages = [
            message for message in messages
            if isinstance(message, dict) and message.get("role") == "tool"
        ]
        with state.lock:
            if not state.tool_defs and definitions:
                state.tool_defs = definitions
            question = state.question
            prompt_matches = bool(
                question is not None and latest_user == question.prompt.strip()
            )
            state.requests.append({
                "request_bytes": len(raw),
                "tool_names": [definition["name"] for definition in definitions],
                "latest_user_matches_question": prompt_matches,
                "tool_result_count": len(tool_messages),
                "tool_result_bytes": sum(len(text(message).encode("utf-8")) for message in tool_messages),
                "tool_contents": [text(message) for message in tool_messages],
            })
            if question is None:
                self.send_chat(data.get("model"), {"role": "assistant", "content": "Fixture title"},
                               "stop", len(raw))
                return
            if tool_messages:
                if prompt_matches:
                    self.send_chat(data.get("model"), {"role": "assistant", "content": FINAL_TEXT},
                                   "stop", len(raw))
                else:
                    self.send_chat(data.get("model"), {"role": "assistant", "content": "Fixture title"},
                                   "stop", len(raw))
                return
            if not prompt_matches:
                self.send_chat(data.get("model"), {"role": "assistant", "content": "Fixture title"},
                               "stop", len(raw))
                return
            search_definition = find_text_search_tool(definitions)
            if search_definition is None:
                self.send_chat(data.get("model"), {"role": "assistant", "content": FINAL_TEXT},
                               "stop", len(raw))
                return
            state.search_tool_name = search_definition["name"]
            calls = []
            for index, pattern in enumerate(question.search_terms):
                arguments = search_tool_arguments(search_definition, pattern)
                if arguments is None:
                    continue
                calls.append({
                    "index": index,
                    "id": f"call_fixture_index_{index}",
                    "type": "function",
                    "function": {
                        "name": search_definition["name"],
                        "arguments": json.dumps(arguments),
                    },
                })
            if not calls:
                state.search_schema_unsupported = True
                self.send_chat(data.get("model"), {"role": "assistant", "content": FINAL_TEXT},
                               "stop", len(raw))
                return
            state.search_calls = calls
            lsp_calls = []
            lsp_tool_names = set()
            for index, (operation, arguments) in enumerate(question.lsp_calls):
                lsp_definition = find_symbol_tool(definitions, operation)
                if lsp_definition is None:
                    state.lsp_schema_unsupported = True
                    continue
                prepared = symbol_tool_arguments(lsp_definition, arguments)
                if prepared is None:
                    state.lsp_schema_unsupported = True
                    continue
                lsp_tool_names.add(lsp_definition["name"])
                lsp_calls.append({
                    "index": index,
                    "id": f"call_fixture_lsp_{index}",
                    "type": "function",
                    "function": {
                        "name": lsp_definition["name"],
                        "arguments": json.dumps(prepared),
                    },
                })
            state.lsp_calls = lsp_calls
            state.lsp_tool_names = sorted(lsp_tool_names)
            self.send_chat(
                data.get("model"),
                {"role": "assistant", "tool_calls": calls + lsp_calls},
                "tool_calls",
                len(raw),
            )

    def send_chat(self, model, delta, finish, request_bytes):
        prompt_tokens = max(1, math.ceil(request_bytes / 4))
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": 1,
            "total_tokens": prompt_tokens + 1,
        }
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        metadata = {
            "id": "chatcmpl-" + secrets.token_hex(8),
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model,
        }
        frames = (
            {"choices": [{"index": 0, "delta": {"role": "assistant", **delta},
                          "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {"choices": [], "usage": usage},
        )
        for frame in frames:
            self.wfile.write(("data: " + json.dumps({**metadata, **frame}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def reset_for(self, question):
        with self.lock:
            self.question = question
            self.tool_defs = []
            self.requests = []
            self.search_tool_name = None
            self.search_calls = []
            self.search_schema_unsupported = False
            self.lsp_calls = []
            self.lsp_tool_names = []
            self.lsp_schema_unsupported = False


def parse_events(stdout):
    events = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def tool_observations(events):
    calls = {}
    for event in events:
        if event.get("type") != "tool_use":
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        state = part.get("state")
        if not isinstance(state, dict):
            continue
        call_id = part.get("callID") or part.get("callId") or part.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call-{len(calls)}"
        timing = state.get("time") if isinstance(state.get("time"), dict) else {}
        previous = calls.get(call_id, {})
        calls[call_id] = {
            "tool": part.get("tool") or previous.get("tool"),
            "status": state.get("status", previous.get("status")),
            "start": timing.get("start", previous.get("start")),
            "end": timing.get("end", previous.get("end")),
        }
    return list(calls.values())


def project_files(root):
    files = []
    for path in sorted(Path(root).rglob("*")):
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if ".git" in relative.parts:
            continue
        if path.is_file() and not path.is_symlink():
            files.append(relative.as_posix())
    return files


def files_in_output(contents, project, known_files):
    blob = "\n".join(contents).replace("\\", "/")
    project_prefix = str(Path(project).resolve()).replace("\\", "/") + "/"
    found = set()
    for relative in known_files:
        if relative in blob or (project_prefix + relative) in blob:
            found.add(relative)
    return found


def run_baseline_question(binary, question, run_root, config, token, project, server):
    config_path = Path(run_root) / "config/opencode/opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    env = isolated_env(run_root, config_path, token)
    server.reset_for(question)
    start = time.monotonic()
    timeout = False
    try:
        result = subprocess.run(
            [
                str(binary), "run", "--standalone", "--format", "json",
                "--model", "local-gateway/light", "--title", "Index comparison baseline",
                question.prompt,
            ],
            cwd=project, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=90,
        )
        elapsed_ms = round((time.monotonic() - start) * 1000, 3)
        stdout, stderr, returncode = result.stdout, result.stderr, result.returncode
    except subprocess.TimeoutExpired as error:
        elapsed_ms = round((time.monotonic() - start) * 1000, 3)
        stdout = error.stdout.decode() if isinstance(error.stdout, bytes) else (error.stdout or "")
        stderr = error.stderr.decode() if isinstance(error.stderr, bytes) else (error.stderr or "")
        returncode = -1
        timeout = True
    events = parse_events(stdout)
    turn = turn_result(events, returncode, elapsed_ms, stderr)
    known_files = project_files(project)
    tool_result_requests = [
        row for row in server.requests if row.get("tool_result_count")
    ]
    last_request = tool_result_requests[-1] if tool_result_requests else {}
    tool_contents = last_request.get("tool_contents") or []
    search_tool = server.search_tool_name
    if search_tool and tool_contents:
        retrieval_bytes = sum(len(content.encode("utf-8")) for content in tool_contents)
        retrieved = files_in_output(tool_contents, project, known_files)
        expected = set(question.relevant_files)
        recalled = sorted(expected & retrieved)
        recall = round(len(recalled) / len(expected), 4) if expected else None
    else:
        retrieval_bytes = None
        retrieved = set()
        recalled = []
        recall = None
    observations = tool_observations(events)
    search_tool_names = {call["function"]["name"] for call in server.search_calls}
    if search_tool:
        search_tool_names.add(search_tool)
    lsp_tool_names = set(server.lsp_tool_names)
    called_tools = search_tool_names | lsp_tool_names
    retrieval_observations = [
        observation for observation in observations
        if observation.get("tool") in called_tools
    ]
    search_observations = [
        observation for observation in observations
        if observation.get("tool") in search_tool_names
    ]
    lsp_observations = [
        observation for observation in observations
        if observation.get("tool") in lsp_tool_names
    ]
    completed = bool(search_observations) and all(
        observation.get("status") == "completed"
        for observation in search_observations
    )
    lsp_completed = bool(lsp_observations) and all(
        observation.get("status") == "completed"
        for observation in lsp_observations
    )
    spans = []
    for observation in retrieval_observations:
        start_time = observation.get("start")
        end_time = observation.get("end")
        if (
            isinstance(start_time, (int, float))
            and isinstance(end_time, (int, float))
            and end_time >= start_time
        ):
            spans.append((start_time, end_time))
    retrieval_elapsed_ms = (
        max(end for _, end in spans) - min(start for start, _ in spans)
        if retrieval_observations and len(spans) == len(retrieval_observations)
        else None
    )
    session_ok = (
        not timeout
        and returncode == 0
        and turn["errors"] == 0
        and len(turn["sessions"]) == 1
        and FINAL_TEXT in turn["text"]
    )
    baseline_established = bool(
        search_tool
        and server.search_calls
        and completed
        and retrieval_bytes is not None
        and not server.search_schema_unsupported
    )
    lsp_text = "\n".join(tool_contents).replace('\\"', '"')
    lsp_output_ok = (
        '"status": "ready"' in lsp_text or '"status": "ok"' in lsp_text
    )
    lsp_failed = (
        '"status": "unavailable"' in lsp_text or '"status": "error"' in lsp_text
    )
    lsp_exercised = bool(
        question.lsp_calls
        and len(server.lsp_calls) == len(question.lsp_calls)
        and not server.lsp_schema_unsupported
        and lsp_completed
        and lsp_output_ok
        and not lsp_failed
    )
    scripted_prompt_tokens = sum(
        max(1, math.ceil(row["request_bytes"] / 4)) for row in server.requests
    )
    return {
        "question_id": question.id,
        "prompt": question.prompt,
        "search_terms": list(question.search_terms),
        "expected_relevant_files": list(question.relevant_files),
        "search_tool": search_tool,
        "search_tool_offered": bool(search_tool),
        "search_calls_issued": len(server.search_calls),
        "search_schema_unsupported": bool(server.search_schema_unsupported),
        "tool_statuses": [
            {"tool": observation.get("tool"), "status": observation.get("status")}
            for observation in retrieval_observations
        ],
        "text_search_established": baseline_established,
        "lsp_calls_issued": len(server.lsp_calls),
        "lsp_tools_called": sorted(lsp_tool_names),
        "lsp_schema_unsupported": bool(server.lsp_schema_unsupported),
        "lsp_tool_statuses": [
            {"tool": observation.get("tool"), "status": observation.get("status")}
            for observation in lsp_observations
        ],
        "lsp_exercised": lsp_exercised,
        "retrieved_files": sorted(retrieved),
        "relevant_files_recalled": recalled,
        "relevant_file_recall": recall,
        "retrieval_context_bytes": retrieval_bytes,
        "synthetic_retrieval_tokens": (
            math.ceil(retrieval_bytes / 4) if retrieval_bytes is not None else None
        ),
        "retrieval_elapsed_ms": retrieval_elapsed_ms,
        "session_elapsed_ms": elapsed_ms,
        "request_count": len(server.requests),
        "total_request_bytes": sum(row["request_bytes"] for row in server.requests),
        "scripted_prompt_tokens": scripted_prompt_tokens,
        "opencode_step_finish_usage": turn["usage"],
        "session_ok": session_ok,
        "timeout": timeout,
        "returncode": returncode,
        "error_count": turn["errors"],
        "final_marker_observed": FINAL_TEXT in turn["text"],
    }, list(server.tool_defs)


def run_tui_probe(binary, question, root, config, token, project, server):
    tui_root = Path(root) / "tui"
    target_project = tui_root / "project"
    target_project.mkdir(parents=True, exist_ok=True)
    shutil.copytree(project, target_project, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    config_path = tui_root / "config/opencode/opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    env = isolated_env(tui_root, config_path, token)
    server.reset_for(question)
    observed = False
    error_type = None
    error_message = None
    try:
        if __package__:
            from .test_cli_ux import terminal
        else:
            from test_cli_ux import terminal
        terminal(
            [str(binary), "--standalone", "--prompt", question.prompt],
            tui_root,
            env,
            [],
            turns=[(question.prompt, FINAL_TEXT)],
        )
        observed = True
    except Exception as error:  # The failure is reported as evidence, not hidden.
        error_type = type(error).__name__
        error_message = str(error)[:1000]
    return {
        "requested": True,
        "observed": observed,
        "error_type": error_type,
        "error_message": error_message,
        "tool_defs": list(server.tool_defs),
        "final_marker_observed": observed,
    }


def collect(binary, *, include_tui=False):
    binary = Path(binary).expanduser().absolute()
    with tempfile.TemporaryDirectory(prefix="opencode-index-comparison-") as tmp:
        root = Path(tmp)
        version_root = root / "version"
        version_env = isolated_env(version_root)
        version_result = subprocess.run(
            [str(binary), "--version"],
            cwd=root, env=version_env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=20,
        )
        if version_result.returncode != 0:
            raise RuntimeError("OpenCode --version failed")
        version = (version_result.stdout or version_result.stderr).strip()
        version_matches = re.search(r"(?<![\d.])" + re.escape(TARGET_VERSION) + r"(?![\d.])", version) is not None

        worktree_a, worktree_b, linked_worktree = prepare_worktrees(root)
        lsp_command = write_fixture_server(root / "tools" / "fixture_lsp.py")
        lsp_server_label = "lsp: deterministic fixture Python language server (gateway/lsp.py loopback MCP)"
        server = FixtureServer((HOST, 0), BaselineHandler)
        server.lock = threading.Lock()
        server.upstream_key = secrets.token_hex(24)
        server.question = None
        server.tool_defs = []
        server.requests = []
        server.search_tool_name = None
        server.search_calls = []
        server.search_schema_unsupported = False
        server.lsp_calls = []
        server.lsp_tool_names = []
        server.lsp_schema_unsupported = False
        upstream = f"http://{HOST}:{server.server_port}/v1"
        proxy_root = root / "proxy"
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            with redirect_stdout(sys.stderr):
                with proxy(proxy_root, upstream, server.upstream_key) as (endpoint, token):
                    proxy_client = json.loads(
                        (proxy_root / "opencode.json").read_text(encoding="utf-8")
                    )
                    bridge = LspBridge(worktree_a, lsp_command, timeout=5)
                    with running_server(bridge, port=0) as mcp_url:
                        config = build_client_config(
                            proxy_client, endpoint, mcp_url=mcp_url,
                        )
                        baseline_results = []
                        tool_defs_runs = []
                        for question in QUESTIONS:
                            run_root = root / "runs" / question.id
                            result, definitions = run_baseline_question(
                                binary, question, run_root, config, token,
                                worktree_a, server,
                            )
                            baseline_results.append(result)
                            tool_defs_runs.append(definitions)
                        tui_result = None
                        if include_tui:
                            tui_result = run_tui_probe(
                                binary, QUESTIONS[0], root, config, token,
                                worktree_a, server,
                            )
                            tool_defs_runs.append(tui_result.pop("tool_defs"))
                        candidate = measure_candidate_index(worktree_a, QUESTIONS)
                        controls = exercise_index_controls(
                            worktree_a, worktree_b, root / "candidate-copy",
                        )
                        if not controls["all_passed"]:
                            failed = [
                                name for name, passed in controls["checks"].items() if not passed
                            ]
                            raise AssertionError(
                                "Candidate index fixture controls failed: " + ", ".join(failed)
                            )
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)

        baseline_by_id = {row["question_id"]: row for row in baseline_results}
        candidate_by_id = {row["question_id"]: row for row in candidate["results"]}
        comparisons = []
        for question in QUESTIONS:
            baseline = baseline_by_id[question.id]
            candidate_row = candidate_by_id[question.id]
            comparisons.append({
                "question_id": question.id,
                "baseline_recall": baseline["relevant_file_recall"],
                "candidate_recall": candidate_row["relevant_file_recall"],
                "baseline_context_bytes": baseline["retrieval_context_bytes"],
                "candidate_context_bytes": candidate_row["retrieval_context_bytes"],
                "baseline_elapsed_ms": baseline["retrieval_elapsed_ms"],
                "candidate_cold_elapsed_ms": candidate_row["cold_elapsed_ms"],
            })
        threshold_result = evaluate_threshold(comparisons)
        inventory = build_inventory(
            tool_defs_runs,
            baseline_results,
            configured_lsp_servers=[lsp_server_label],
        )
        extra_blockers = []
        if include_tui and tui_result and not tui_result.get("observed"):
            extra_blockers.append("tui_probe_not_observed")
        decision = decide_from_report(
            inventory, threshold_result, version_matches, extra_blockers=extra_blockers,
        )
        controls_summary = {
            "all_passed": controls["all_passed"],
            "checks": controls["checks"],
            "ignored_paths": controls["ignored_paths"],
            "credential_paths": controls["credential_paths"],
            "worktree_roots": controls["worktree_roots"],
            "changed_refresh": controls["changed_refresh"],
            "deleted_refresh": controls["deleted_refresh"],
        }
        report = {
            "schema": 1,
            "story": "local-index comparison (#435; blockers #446, #438)",
            "mode": "independent_evidence_only",
            "behavior_changes": "none",
            "activation": "none",
            "binary": {
                "path": str(binary),
                "version": version,
                "target_version": TARGET_VERSION,
                "version_matches_target": version_matches,
                "version_exit": version_result.returncode,
            },
            "isolation": {
                "temporary_home_xdg": True,
                "loopback_only": True,
                "external_credentials_used": False,
                "personal_memory_accessed": False,
                "services": [
                    "real OpenCode binary (requested --binary)",
                    "disposable loopback LiteLLM fixture",
                    "synthetic loopback upstream HTTP server",
                    "deterministic local Python LSP fixture over scoped loopback MCP",
                ],
                "profile": "provider_profiles generate with loopback overrides; installed plugins, instructions, MCP and memory omitted; only the deterministic loopback LSP fixture MCP is attached",
                "local_lsp_fixture": lsp_server_label,
                "config_sha256": config_digest(config),
                "linked_git_worktree": linked_worktree,
                "worktree_kind": "git-linked worktree" if linked_worktree else "separate fixture directories",
                "fixture_guards": {
                    "paid_routes": "disabled in generated fixture profile",
                    "invalid_fixture_key": "rejected by disposable LiteLLM startup check",
                    "upstream_request": "path, authorization, and fixture model validated in synthetic handler",
                    "candidate_controls": "ignore, credential, invalidation, and worktree separation checked",
                },
            },
            "inventory": inventory,
            "baseline": {
                "questions": baseline_results,
                "all_sessions_ok": all(row["session_ok"] for row in baseline_results),
                "text_search_established": all(
                    row["text_search_established"] for row in baseline_results
                ),
                "lsp_baseline_exercised": all(
                    row["lsp_exercised"] for row in baseline_results
                ),
                "native_controls_observed": {
                    "text_search_tool": inventory["baseline_text_search_tool"],
                    "text_search_established": inventory["baseline_text_search_established"],
                    "file_discovery_tools": inventory["file_discovery_tools"],
                    "read_tools": inventory["read_tools"],
                    "symbol_or_lsp_tools": inventory["symbol_navigation_tools"],
                    "lsp_baseline_verified": inventory["lsp_baseline"]["verified"],
                },
            },
            "tui_probe": tui_result,
            "candidate_index": {
                "kind": candidate["kind"],
                "build_elapsed_ms": candidate["build_elapsed_ms"],
                "stats": candidate["stats"],
                "questions": candidate["results"],
                "controls": controls_summary,
            },
            "comparison": {
                "threshold": THRESHOLD,
                "questions": comparisons,
                "assessment": threshold_result,
            },
            "threshold_assessment": threshold_result,
            "index_decision": decision,
            "limitations": [
                "The fixture model and search plan are scripted; they do not measure live model query selection or answer quality.",
                "Token counts are synthetic byte-based proxies, not tokenizer measurements.",
                "The local LSP baseline uses a deterministic fixture language server, not an installed basedpyright, pyright or pylsp server.",
                "Two synthetic cross-module questions in a disposable corpus are not representative of user repositories.",
                "The candidate index is an in-process fixture implementation; it is not persistent product code or an activation.",
                "Installed profile plugins, instructions, MCP servers, memory and TUI behavior require separate authorized verification.",
            ],
            "open_verification": [
                "Reproduce the workflow in the installed OpenCode 2.6.7 TUI with the effective installed profile.",
                "Establish and exercise the installed local LSP server baseline alongside native text search.",
                "Measure real tokenizer/provider token use and elapsed investigation time on representative repositories.",
                "Repeat with an actual candidate index design including persistence, ignore handling and invalidation costs.",
            ],
            "collection_complete": (
                all(row["session_ok"] for row in baseline_results)
                and controls["all_passed"]
                and (not include_tui or bool(tui_result and tui_result.get("observed")))
            ),
        }
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binary", type=Path, help="Path to the installed OpenCode executable")
    mode.add_argument("--unit", action="store_true", help="Run fixture-only unit checks")
    parser.add_argument("--tui", action="store_true", help="Also exercise a real TUI prompt in a pty fixture")
    args = parser.parse_args()
    if args.unit:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(IndexFixtureTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    binary = args.binary.expanduser().absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"Not an executable file: {binary}")
    report = collect(binary, include_tui=args.tui)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["collection_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
