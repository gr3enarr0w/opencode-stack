#!/usr/bin/env python3
"""Isolated end-to-end acceptance sequence for prompt preparation (#431).

This runs the complete sequence in one disposable manual-acceptance workspace
using the installed OpenCode binary, a synthetic loopback provider, the real
candidate plugin and bridge, and a temporary fixture ``agent_prompt`` module.
It drives the ordinary lead agent configuration (the tracked ``orchestrator``
system prompt) while covering direct handling, actionable guidance with context
reuse, one material clarification, a real failing local check followed by one
scoped correction, cancellation, denied access, an interrupted pending receipt,
disabling the candidate and ordinary execution afterward. It never calls a live
model, hosted service or the real #399 graph and never edits the tracked or
installed profile.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

from prompt_preparation_cli import (  # noqa: E402
    BRIDGE,
    CLEAR_EDIT,
    Model,
    ORIGINAL,
    OVERRIDES,
    PREPARE_REQUEST,
    called_tool_names,
    content_text,
    create_manual_workspace,
    disable_manual_workspace,
    manual_report,
    parsed_result,
    process_exists,
    tool_call,
    write_bridge_fixture,
    write_calls,
)

HERE_OPENCODE = HERE / "opencode.json"
LEAD_PHRASE = "Answer questions directly and briefly"
LEAD_QUESTION_PHRASE = "A preparation suggestion is not by itself a reason to ask."


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for path in (Path.home() / ".local/bin/opencode",
                 Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode"):
        if path.is_file():
            return str(path)
    return None


def assert_ordinary_lead(messages):
    systems = "\n".join(
        content_text(row.get("content")) for row in messages
        if row.get("role") == "system")
    assert LEAD_PHRASE in systems, systems[-500:]
    assert LEAD_QUESTION_PHRASE in systems, systems[-500:]


def find_receipt(root, identifier):
    state_root = root / "state/prompt-preparation"
    if not state_root.is_dir():
        return None, None
    for path in sorted(state_root.glob("*.json")):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(receipt, dict) and receipt.get("id") == identifier:
            return path, receipt
    return None, None


def wait_for_id_receipt(root, identifier, predicate, timeout=45):
    deadline = time.monotonic() + timeout
    receipt = None
    while time.monotonic() < deadline:
        _, receipt = find_receipt(root, identifier)
        if receipt is not None and predicate(receipt):
            path, receipt = find_receipt(root, identifier)
            return path, receipt
        time.sleep(0.05)
    raise AssertionError(
        ("timed out waiting for preparation receipt", identifier, receipt))


def wait_for_pause(root, identifier, process, timeout=45):
    ready = root / "state/prepare-paused.pid"
    deadline = time.monotonic() + timeout
    receipt = None
    while time.monotonic() < deadline:
        assert process.poll() is None, "CLI ended while preparation was paused"
        _, receipt = find_receipt(root, identifier)
        if (receipt is not None and receipt.get("status") == "pending"
                and receipt.get("terminal") is False and ready.is_file()):
            try:
                pid = int(ready.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                pid = None
            if pid is not None and pid > 0:
                return ready, receipt
        time.sleep(0.05)
    raise AssertionError(("timed out waiting for paused preparation", identifier))


def make_graph_python(base, package):
    wrapper = base / "graph-python"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import runpy\n"
        "import sys\n\n"
        f"bridge = {str(BRIDGE)!r}\n"
        f"package = {str(package)!r}\n"
        "if len(sys.argv) != 3 or sys.argv[1] != '-I':\n"
        "    raise SystemExit('unexpected pinned bridge invocation')\n"
        "script = sys.argv[2]\n"
        "if script == bridge:\n"
        "    sys.path.insert(0, package)\n"
        "    sys.argv = [bridge]\n"
        "    runpy.run_path(bridge, run_name='__main__')\n"
        "else:\n"
        "    sys.argv = [script]\n"
        "    runpy.run_path(script, run_name='__main__')\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def base_profile(port):
    config = json.loads(HERE_OPENCODE.read_text(encoding="utf-8"))
    config["instructions"] = []
    config.pop("mcp", None)
    config["plugins"] = []
    config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
    config["providers"]["local-gateway"]["settings"] = {
        "baseURL": f"http://127.0.0.1:{port}/v1",
        "apiKey": "fixture-only",
    }
    return config


def run_sequence(binary, base, server):
    profile_before = HERE_OPENCODE.read_bytes()
    package = write_bridge_fixture(base)
    graph_python = make_graph_python(base, package)
    base_config_path = base / "isolated-profile.json"
    base_config_path.write_text(
        json.dumps(base_profile(server.server_port)), encoding="utf-8")
    root = base / "workspace"
    manifest = create_manual_workspace(
        root, graph_python, base_config=base_config_path)
    project = Path(manifest["project"])
    main_config = Path(manifest["config"])
    cancel_config = Path(manifest["cancel_config"])
    bridge_log = base / "bridge-calls.jsonl"

    def bridge_calls():
        if not bridge_log.is_file():
            return []
        return [
            json.loads(line) for line in
            bridge_log.read_text(encoding="utf-8").splitlines() if line.strip()
        ]

    def workspace_env(config_path, *, mode=None, workspace=None):
        workspace_root = root if workspace is None else workspace
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(workspace_root / "home"),
            "LANG": "en_US.UTF-8",
            "OPENCODE_CONFIG": str(config_path),
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "XDG_CONFIG_HOME": str(workspace_root / "config"),
            "XDG_DATA_HOME": str(workspace_root / "data"),
            "XDG_CACHE_HOME": str(workspace_root / "cache"),
            "XDG_STATE_HOME": str(workspace_root / "state"),
            "XDG_RUNTIME_DIR": str(workspace_root / "runtime"),
            "BRIDGE_CLI_LOG": str(bridge_log),
        }
        if mode is not None:
            env["BRIDGE_CLI_MODE"] = mode
        return env

    main_env = workspace_env(main_config)
    cancel_env = workspace_env(cancel_config)

    def run_turn(env, prompt, respond, *, continue_session=False, timeout=90):
        def wrapped(prompt_seen, tools, messages, outputs):
            assert_ordinary_lead(messages)
            return respond(prompt_seen, tools, messages, outputs)

        server.respond = wrapped
        server.records.clear()
        server.requests.clear()
        server.errors.clear()
        args = [str(binary), "run", "--standalone"]
        if continue_session:
            args.append("--continue")
        args.append(prompt)
        done = subprocess.run(
            args, cwd=project, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout,
        )
        out = done.stdout + done.stderr
        if server.errors:
            raise AssertionError(
                ("provider reported fixture errors", server.errors, out[-1500:]))
        assert done.returncode == 0, (done.returncode, out[-1500:])
        return out, list(server.records)

    # 1. Direct handling: the candidate lead offers prepare_prompt but bypasses
    # it for a clear edit, invokes no executable and creates no state.
    def direct_edit(prompt_seen, tools, messages, outputs):
        assert prompt_seen == CLEAR_EDIT, prompt_seen
        assert "prepare_prompt" in tools, tools
        assert "write" in tools, tools
        assert not any(
            call.get("function", {}).get("name") == "prepare_prompt"
            for row in messages for call in row.get("tool_calls") or [])
        if not write_calls([{"messages": messages}]):
            return tool_call("call_direct_write", "write", {
                "path": "worker.py", "content": "RETRY_COUNT = 5\n",
            }), "tool_calls"
        return {"role": "assistant", "content": "DIRECT_DONE"}, "stop"

    out, records = run_turn(main_env, CLEAR_EDIT, direct_edit)
    assert "DIRECT_DONE" in out, out[-1500:]
    assert called_tool_names(records) == ["write"], called_tool_names(records)
    assert len(write_calls(records)) == 1, write_calls(records)
    assert (project / "worker.py").read_text(encoding="utf-8") == "RETRY_COUNT = 5\n"
    assert bridge_calls() == [], bridge_calls()
    assert not (root / "state/prompt-preparation").exists()

    # 2. Actionable preparation returns validated structured guidance once.
    prepare_id = "integ-prep-r1"
    first_guidance = {}

    def prepare_response(prompt_seen, tools, messages, outputs):
        assert prompt_seen == PREPARE_REQUEST, prompt_seen
        assert "prepare_prompt" in tools and "write" in tools, tools
        args = {
            "id": prepare_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }
        if not outputs:
            return tool_call("call_prep", "prepare_prompt", args), "tool_calls"
        raw = outputs[0]
        result = parsed_result(raw)
        assert result["id"] == prepare_id and result["fallback"] is False, result
        assert result["outcome"] == "draft", result
        assert result["original"] == {
            "id": prepare_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }, result
        guidance = result["structured_guidance"]
        assert guidance["version"] == "1", guidance
        assert guidance["overrides"] == OVERRIDES, guidance
        assert guidance["format_guidance"] == [
            "State the result directly and completely, without unrequested padding."
        ], guidance
        assert guidance["sequencing_guidance"] == [
            "Resolve the request in logical intermediate steps, check each step, then commit to the final conclusion."
        ], guidance
        assert "State the result directly" in raw and raw.count("State the result directly") == 1, raw
        for hidden in ("chain_of_thought", "technique", "guidance_digest"):
            assert hidden not in raw, (hidden, raw)
        first_guidance.update(guidance)
        if not write_calls([{"messages": messages}]):
            return tool_call("call_prep_write", "write", {
                "path": "README.md",
                "content": "[guide](prompting-guide.md)\n",
            }), "tool_calls"
        return {"role": "assistant", "content": "PREPARE_DONE"}, "stop"

    out, records = run_turn(main_env, PREPARE_REQUEST, prepare_response)
    assert "PREPARE_DONE" in out, out[-1500:]
    assert called_tool_names(records) == ["prepare_prompt", "write"], \
        called_tool_names(records)
    assert len(write_calls(records)) == 1, write_calls(records)
    assert (project / "README.md").read_text(encoding="utf-8") == (
        "[guide](prompting-guide.md)\n")
    assert (project / "prompting-guide.md").read_text(encoding="utf-8") == "guide\n"
    calls = bridge_calls()
    assert len(calls) == 1, calls
    assert calls[0] == {
        "request": {
            "id": prepare_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        },
        "guidance_version": "1",
    }, calls
    receipt_path, receipt = find_receipt(root, prepare_id)
    assert receipt_path is not None and receipt["terminal"] is True, receipt
    assert receipt["outcome"] == "draft", receipt
    assert isinstance(receipt.get("structured_guidance"), dict), receipt

    # 3. Context reuse/resume returns the recorded guidance without repeating
    # preparation, edits or questions.
    def calls_since_latest_user(messages):
        index = max(i for i, row in enumerate(messages)
                    if row.get("role") == "user")
        return [call.get("function", {}).get("name")
                for row in messages[index + 1:]
                for call in row.get("tool_calls") or []]

    def resumed_response(prompt_seen, tools, messages, outputs):
        assert any(
            row.get("role") == "user"
            and PREPARE_REQUEST in content_text(row.get("content"))
            for row in messages), "prior user context was not present on resume"
        assert "prepare_prompt" in tools, tools
        args = {
            "id": prepare_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }
        if not outputs:
            return tool_call("call_prep_resume", "prepare_prompt", args), "tool_calls"
        result = parsed_result(outputs[0])
        assert result["duplicate"] is True and result["outcome"] == "draft", result
        assert result["structured_guidance"] == first_guidance, result
        assert "write" not in calls_since_latest_user(messages), \
            calls_since_latest_user(messages)
        return {"role": "assistant", "content": "PREPARE_RESUMED"}, "stop"

    out, records = run_turn(
        main_env, "Reuse the prior preparation guidance without repeating it.",
        resumed_response, continue_session=True)
    assert "PREPARE_RESUMED" in out, out[-1500:]
    assert calls_since_latest_user(records[-1]["messages"]) == ["prepare_prompt"], \
        calls_since_latest_user(records[-1]["messages"])
    assert len(write_calls(records)) == 1, write_calls(records)
    assert len(bridge_calls()) == 1, "resume must not repeat preparation"

    # 4. One material question pauses for clarification and an answer uses a
    # new revision id.
    clarify_id = "integ-clarify-r1"

    def clarify_response(prompt_seen, tools, messages, outputs):
        assert prompt_seen == PREPARE_REQUEST, prompt_seen
        assert "prepare_prompt" in tools, tools
        args = {
            "id": clarify_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }
        if not outputs:
            return tool_call("call_clarify", "prepare_prompt", args), "tool_calls"
        result = parsed_result(outputs[0])
        assert result["id"] == clarify_id and result["fallback"] is False, result
        assert result["outcome"] == "clarify", result
        assert result["material_missing_information"] == [
            "Which link in README.md is broken?"], result
        assert "pause" in result["guidance"].lower(), result
        assert not write_calls([{"messages": messages}]), write_calls(
            [{"messages": messages}])
        return {"role": "assistant", "content": "CLARIFY_PAUSED"}, "stop"

    out, records = run_turn(
        workspace_env(main_config, mode="clarify"), PREPARE_REQUEST,
        clarify_response)
    assert "CLARIFY_PAUSED" in out, out[-1500:]
    assert called_tool_names(records) == ["prepare_prompt"], called_tool_names(records)
    assert not write_calls(records), write_calls(records)
    assert len(bridge_calls()) == 2, bridge_calls()
    _, clarify_receipt = find_receipt(root, clarify_id)
    assert clarify_receipt["terminal"] is True and clarify_receipt["outcome"] == "clarify", \
        clarify_receipt

    answer_id = "integ-clarify-r2"
    answer_text = PREPARE_REQUEST + " Answer: the Installation link is broken."

    def answer_response(prompt_seen, tools, messages, outputs):
        assert prompt_seen == answer_text, prompt_seen
        assert "prepare_prompt" in tools, tools
        args = {
            "id": answer_id, "user_text": answer_text,
            "project_overrides": OVERRIDES,
        }
        if not outputs:
            return tool_call("call_answer", "prepare_prompt", args), "tool_calls"
        result = parsed_result(outputs[0])
        assert result["id"] == answer_id and result["fallback"] is False, result
        assert result["outcome"] == "draft", result
        assert result["original"]["user_text"] == answer_text, result
        assert not write_calls([{"messages": messages}]), write_calls(
            [{"messages": messages}])
        return {"role": "assistant", "content": "CLARIFY_ANSWERED"}, "stop"

    out, records = run_turn(main_env, answer_text, answer_response)
    assert "CLARIFY_ANSWERED" in out, out[-1500:]
    assert called_tool_names(records) == ["prepare_prompt"], called_tool_names(records)
    assert len(bridge_calls()) == 3, bridge_calls()
    assert not write_calls(records), write_calls(records)

    # 5. A real local check is observed failing after preparation, then one
    # scoped correction is made and verified exactly once.
    (project / "README.md").write_text("[guide](missing.md)\n", encoding="utf-8")
    check_id = "integ-check-r1"

    def check_correction(prompt_seen, tools, messages, outputs):
        assert prompt_seen == PREPARE_REQUEST, prompt_seen
        assert "prepare_prompt" in tools and "write" in tools and "shell" in tools, tools
        args = {
            "id": check_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }
        if not outputs:
            return tool_call("call_check_prepare", "prepare_prompt", args), "tool_calls"
        if len(outputs) == 1:
            result = parsed_result(outputs[0])
            assert result["outcome"] == "draft" and result["fallback"] is False, result
            return tool_call("call_check_bad", "write", {
                "path": "README.md", "content": "[guide](broken.md)\n",
            }), "tool_calls"
        if len(outputs) == 2:
            return tool_call("call_check_fail", "shell", {
                "command": "./check.sh",
            }), "tool_calls"
        if len(outputs) == 3:
            failed = outputs[2]
            assert "CHECK_FAILED" in failed and "CHECK_PASSED" not in failed, failed
            return tool_call("call_check_fix", "write", {
                "path": "README.md",
                "content": "[guide](prompting-guide.md)\n",
            }), "tool_calls"
        if len(outputs) == 4:
            return tool_call("call_check_pass", "shell", {
                "command": "./check.sh",
            }), "tool_calls"
        assert len(outputs) == 5, outputs
        passed = outputs[4]
        assert "CHECK_FAILED" not in passed and "CHECK_PASSED" in passed, passed
        return {"role": "assistant", "content": "CHECK_CORRECTION_COMPLETE"}, "stop"

    out, records = run_turn(main_env, PREPARE_REQUEST, check_correction)
    assert "CHECK_CORRECTION_COMPLETE" in out, out[-1500:]
    assert called_tool_names(records) == [
        "prepare_prompt", "write", "shell", "write", "shell",
    ], called_tool_names(records)
    assert len(write_calls(records)) == 2, write_calls(records)
    assert (project / "README.md").read_text(encoding="utf-8") == (
        "[guide](prompting-guide.md)\n")
    assert (project / "prompting-guide.md").read_text(encoding="utf-8") == "guide\n"
    assert len(bridge_calls()) == 4, bridge_calls()

    # 6. Cancellation while paused makes the receipt terminal cancelled; the
    # same revision is not resubmitted or applied on retry.
    trigger = root / "state/pause-preparation"
    ready = root / "state/prepare-paused.pid"
    for path in (trigger, ready):
        if path.exists():
            path.unlink()
    trigger.write_text("pause\n", encoding="utf-8")
    cancel_id = "integ-cancel-r1"
    cancel_state = {"calls": 0}

    def cancel_call(prompt_seen, tools, messages, outputs):
        assert_ordinary_lead(messages)
        if cancel_state["calls"]:
            return {"role": "assistant", "content": "CANCEL_STOP"}, "stop"
        cancel_state["calls"] += 1
        assert "prepare_prompt" in tools, tools
        return tool_call("call_cancel", "prepare_prompt", {
            "id": cancel_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }), "tool_calls"

    server.respond = cancel_call
    server.records.clear()
    server.requests.clear()
    server.errors.clear()
    first = subprocess.Popen(
        [str(binary), "run", "--standalone", PREPARE_REQUEST],
        cwd=project, env=cancel_env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    paused_pid = None
    try:
        ready_path, pending = wait_for_pause(root, cancel_id, first)
        paused_pid = int(ready_path.read_text(encoding="utf-8"))
        assert pending["status"] == "pending" and pending["terminal"] is False, pending
        readme_before_cancel = (project / "README.md").read_text(encoding="utf-8")
        os.kill(first.pid, signal.SIGINT)
        _, cancelled = wait_for_id_receipt(
            root, cancel_id,
            lambda receipt: receipt.get("status") == "terminal"
            and receipt.get("terminal") is True
            and receipt.get("outcome") == "cancelled",
        )
        assert cancelled["reason"] == "preparation was cancelled", cancelled
        try:
            first.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(first.pid, signal.SIGKILL)
            first.wait(timeout=10)
        assert not process_exists(paused_pid), paused_pid
    finally:
        if first.poll() is None:
            os.killpg(first.pid, signal.SIGKILL)
            first.wait(timeout=10)
        if paused_pid is not None and process_exists(paused_pid):
            try:
                os.kill(paused_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for path in (trigger, ready):
            if path.exists():
                path.unlink()
    assert (project / "README.md").read_text(encoding="utf-8") == readme_before_cancel
    assert len(bridge_calls()) == 4, "paused cancellation must not run the graph"

    def cancelled_replay(prompt_seen, tools, messages, outputs):
        assert prompt_seen == PREPARE_REQUEST, prompt_seen
        assert "prepare_prompt" in tools, tools
        if not outputs:
            return tool_call("call_cancel_retry", "prepare_prompt", {
                "id": cancel_id, "user_text": PREPARE_REQUEST,
                "project_overrides": OVERRIDES,
            }), "tool_calls"
        result = parsed_result(outputs[0])
        assert result["outcome"] == "cancelled" and result["duplicate"] is True, result
        assert result["terminal"] is True and result["advice"] is None, result
        assert "No dispatch or edit" in result["guidance"], result
        assert not write_calls([{"messages": messages}]), write_calls(
            [{"messages": messages}])
        return {"role": "assistant", "content": "CANCELLED_NO_RESUBMIT"}, "stop"

    out, records = run_turn(main_env, PREPARE_REQUEST, cancelled_replay)
    assert "CANCELLED_NO_RESUBMIT" in out, out[-1500:]
    assert called_tool_names(records) == ["prepare_prompt"], called_tool_names(records)
    assert not write_calls(records), write_calls(records)
    assert len(bridge_calls()) == 4, "cancelled retry must not resubmit the graph"
    assert (project / "README.md").read_text(encoding="utf-8") == readme_before_cancel

    # 7. A denied write after guidance leaves zero edits and no alternate route.
    denied_config = deepcopy(json.loads(main_config.read_text(encoding="utf-8")))
    denied_permissions = [
        {"action": "*", "resource": "*", "effect": "deny"},
        *[{"action": action, "resource": "*", "effect": "allow"}
          for action in ("read", "edit", "write", "subagent", "prepare_prompt")],
        {"action": "write", "resource": "denied.txt", "effect": "deny"},
        {"action": "edit", "resource": "denied.txt", "effect": "deny"},
    ]
    denied_config["permissions"] = denied_permissions
    denied_config["agents"]["orchestrator"]["permissions"] = deepcopy(
        denied_permissions)
    denied_path = base / "opencode.denied.json"
    denied_path.write_text(json.dumps(denied_config), encoding="utf-8")
    denied_id = "integ-denied-r1"

    def denied_write(prompt_seen, tools, messages, outputs):
        assert prompt_seen == PREPARE_REQUEST, prompt_seen
        assert "prepare_prompt" in tools, tools
        args = {
            "id": denied_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }
        if not outputs:
            return tool_call("call_denied_prepare", "prepare_prompt", args), "tool_calls"
        result = parsed_result(outputs[0])
        assert result["outcome"] == "draft" and result["fallback"] is False, result
        if not write_calls([{"messages": messages}]):
            if "write" not in tools:
                raise AssertionError("write was not offered for denied action check")
            return tool_call("call_denied_write", "write", {
                "path": "denied.txt", "content": "SHOULD_NOT_EXIST\n",
            }), "tool_calls"
        assert len(outputs) == 2, outputs
        assert "permission.rejected" in outputs[1], outputs[1]
        return {"role": "assistant", "content": "DENIED_HANDLED"}, "stop"

    out, records = run_turn(
        workspace_env(denied_path), PREPARE_REQUEST, denied_write)
    assert "DENIED_HANDLED" in out, out[-1500:]
    assert called_tool_names(records) == ["prepare_prompt", "write"], \
        called_tool_names(records)
    assert len(write_calls(records)) == 1, write_calls(records)
    assert not (project / "denied.txt").exists()
    assert (project / "README.md").read_text(encoding="utf-8") == readme_before_cancel
    assert len(bridge_calls()) == 5, bridge_calls()

    # 8. An abrupt SIGKILL can let a detached child write a terminal fallback
    # into the interrupted workspace. Copy the observed real pending receipt
    # into this separate isolated workspace snapshot, as the CLI fixture does,
    # then verify reconcile here without resubmitting or editing.
    resume_id = "integ-resume-r1"
    source_root = base / "interruption-source"
    source_manifest = create_manual_workspace(
        source_root, graph_python, base_config=base_config_path)
    source_project = Path(source_manifest["project"])
    source_cancel_config = Path(source_manifest["cancel_config"])
    source_env = workspace_env(source_cancel_config, workspace=source_root)
    source_trigger = source_root / "state/pause-preparation"
    source_ready = source_root / "state/prepare-paused.pid"
    source_trigger.write_text("pause\n", encoding="utf-8")

    def interrupted_call(prompt_seen, tools, messages, outputs):
        assert_ordinary_lead(messages)
        assert "prepare_prompt" in tools, tools
        return tool_call("call_interrupted", "prepare_prompt", {
            "id": resume_id, "user_text": PREPARE_REQUEST,
            "project_overrides": OVERRIDES,
        }), "tool_calls"

    server.respond = interrupted_call
    server.records.clear()
    server.requests.clear()
    server.errors.clear()
    interrupted = subprocess.Popen(
        [str(binary), "run", "--standalone", PREPARE_REQUEST],
        cwd=source_project, env=source_env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    interrupted_pid = None
    pending_snapshot = None
    snapshot_receipt_path = None
    try:
        ready_path, pending = wait_for_pause(source_root, resume_id, interrupted)
        interrupted_pid = int(ready_path.read_text(encoding="utf-8"))
        assert pending["id"] == resume_id, pending
        assert pending["status"] == "pending" and pending["terminal"] is False, pending
        source_receipt_path, source_receipt = find_receipt(source_root, resume_id)
        assert source_receipt_path is not None and source_receipt == pending, (
            source_receipt_path, source_receipt, pending)
        pending_bytes = source_receipt_path.read_bytes()
        pending_snapshot = deepcopy(json.loads(pending_bytes.decode("utf-8")))
        assert pending_snapshot == pending, pending_snapshot
        snapshot_receipt_path = (
            root / "state/prompt-preparation" / source_receipt_path.name)
        snapshot_receipt_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_receipt_path.write_bytes(pending_bytes)
        assert json.loads(snapshot_receipt_path.read_text(encoding="utf-8")) == pending
        os.killpg(interrupted.pid, signal.SIGKILL)
        interrupted.wait(timeout=10)
        if interrupted_pid is not None and process_exists(interrupted_pid):
            try:
                os.kill(interrupted_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        if interrupted.poll() is None:
            os.killpg(interrupted.pid, signal.SIGKILL)
            interrupted.wait(timeout=10)
        if interrupted_pid is not None and process_exists(interrupted_pid):
            try:
                os.kill(interrupted_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for path in (source_trigger, source_ready):
            if path.exists():
                path.unlink()
    assert pending_snapshot is not None and snapshot_receipt_path is not None
    assert find_receipt(root, resume_id) == (
        snapshot_receipt_path, pending_snapshot)
    assert len(bridge_calls()) == 5, "interrupted preparation must not run the graph"

    def reconcile_response(prompt_seen, tools, messages, outputs):
        assert prompt_seen == PREPARE_REQUEST, prompt_seen
        assert "prepare_prompt" in tools, tools
        if not outputs:
            return tool_call("call_reconcile", "prepare_prompt", {
                "id": resume_id, "user_text": PREPARE_REQUEST,
                "project_overrides": OVERRIDES,
            }), "tool_calls"
        result = parsed_result(outputs[0])
        assert result["outcome"] == "reconcile", result
        assert result["terminal"] is False and result["advice"] is None, result
        assert result["duplicate"] is True, result
        assert "reconcil" in result["guidance"].lower(), result
        assert not write_calls([{"messages": messages}]), write_calls(
            [{"messages": messages}])
        return {"role": "assistant", "content": "RECONCILE_REQUIRED"}, "stop"

    out, records = run_turn(main_env, PREPARE_REQUEST, reconcile_response)
    assert "RECONCILE_REQUIRED" in out, out[-1500:]
    assert called_tool_names(records) == ["prepare_prompt"], called_tool_names(records)
    assert not write_calls(records), write_calls(records)
    assert len(bridge_calls()) == 5, "reconcile must not resubmit the graph"
    assert find_receipt(root, resume_id)[1] == pending_snapshot
    assert (project / "README.md").read_text(encoding="utf-8") == readme_before_cancel

    # 9. Disabling removes only the candidate, preserves earlier settings and
    # leaves ordinary execution working with no preparation tool or state.
    disabled = disable_manual_workspace(root)
    assert disabled == {
        "candidate_absent": True,
        "candidate_entry_removed": True,
        "preserved_settings": True,
    }, disabled

    def ordinary_edit(prompt_seen, tools, messages, outputs):
        assert "prepare_prompt" not in tools, tools
        assert "write" in tools, tools
        if not write_calls([{"messages": messages}]):
            return tool_call("call_ordinary_write", "write", {
                "path": "ordinary.txt", "content": "ordinary edit complete\n",
            }), "tool_calls"
        return {"role": "assistant", "content": "ORDINARY_DONE"}, "stop"

    ordinary_prompt = (
        "Create ordinary.txt with exactly ordinary edit complete. "
        "Change only that file."
    )
    out, records = run_turn(main_env, ordinary_prompt, ordinary_edit)
    assert "ORDINARY_DONE" in out, out[-1500:]
    assert called_tool_names(records) == ["write"], called_tool_names(records)
    assert len(write_calls(records)) == 1, write_calls(records)
    assert (project / "ordinary.txt").read_text(encoding="utf-8") == (
        "ordinary edit complete\n")
    assert not any(
        "prepare_prompt" in row["tools"] for row in server.records), server.records
    assert len(bridge_calls()) == 5, "disabled profile must not invoke preparation"
    ordinary = subprocess.run(
        [str(project / "ordinary-check.sh")], cwd=project,
        capture_output=True, text=True, timeout=15,
    )
    assert ordinary.returncode == 0, ordinary.stdout + ordinary.stderr
    assert "ORDINARY_PASSED" in ordinary.stdout, ordinary.stdout

    report = manual_report(root)
    assert report["redacted"] is True and report["offline"] is True, report
    assert report["preparation"]["records"] == 7, report
    assert report["preparation"]["terminal"] == 6, report
    assert report["preparation"]["pending"] == 1, report
    assert report["preparation"]["invalid"] == 0, report
    assert report["preparation"]["outcomes"] == {
        "draft": 4, "clarify": 1, "fallback-original": 0, "cancelled": 1,
    }, report
    assert report["preparation"]["guidance_records"] == 4, report
    assert report["interruptions"]["cancelled"] == 1, report
    assert report["interruptions"]["pending"] == 1, report
    assert report["interruptions"]["invalid"] == 0, report
    assert report["interruptions"]["reconcile"] == 1, report
    assert report["interruptions"]["denied_target_absent"] is True, report
    assert report["completion"]["failed_checks"] == 1, report
    assert report["completion"]["corrections"] == 1, report
    assert report["completion"]["verifications"] == 1, report
    assert report["completion"]["completed"] is True, report
    assert report["completion"]["ordinary_verifications"] == 1, report
    assert report["completion"]["ordinary_after_disable"] is True, report
    assert report["completion"]["readme_correct"] is True, report
    assert report["completion"]["guide_unchanged"] is True, report
    assert report["disable"] == {
        "plugin_absent": True,
        "preserved_settings": True,
        "state_unchanged_since_disable": True,
    }, report
    encoded = json.dumps(report, sort_keys=True)
    for forbidden in (
        ORIGINAL, PREPARE_REQUEST, "prompting-guide.md", "broken.md",
        "CHECK_FAILED", "CHECK_PASSED", "ordinary edit complete",
        "Which link in README.md is broken?", "SHOULD_NOT_EXIST",
        "chain_of_thought", str(root), str(base),
    ):
        assert forbidden not in encoded, (forbidden, encoded)
    assert json.loads(main_config.read_text(encoding="utf-8")) == json.loads(
        (root / "manual-baseline.json").read_text(encoding="utf-8"))
    assert HERE_OPENCODE.read_bytes() == profile_before
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=default_binary())
    args = parser.parse_args()
    if args.binary is None or not Path(args.binary).is_file():
        parser.error("Supply --binary /path/to/opencode")
    binary = Path(args.binary).resolve()
    with tempfile.TemporaryDirectory(prefix="prompt-prep-integration-") as temp, \
            ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        server.records = []
        server.requests = []
        server.errors = []
        server.respond = None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            report = run_sequence(binary, Path(temp).resolve(), server)
        finally:
            server.shutdown()
    print("Prompt-preparation full sequence integration passed: "
          + json.dumps(report, sort_keys=True) + ".")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
