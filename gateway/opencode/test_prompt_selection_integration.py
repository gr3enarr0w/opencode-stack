#!/usr/bin/env python3
"""Isolated local scenario for opt-in prompt selection (PERS-713).

This scenario runs in CLI regression flow but does not launch OpenCode, a
provider, or the real agent-prompt graph. It uses disposable directories, the
real plugin copied into a temporary Node fixture, the real bridge against a
temporary fixture ``agent_prompt`` module, and the production selection helpers.
It checks opt-in activation, pinned graph/bridge executable settings, scoped
credential references, guidance delivery through one handoff without repeated
preparation, redacted outcome codes, and reversible rollback with ordinary
candidate-absent execution.
"""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

from prompt_preparation_cli import (  # noqa: E402
    BRIDGE_FIXTURE_MODULE,
    DEPENDENCY_PROMPT,
    EXAMPLE_PROMPT,
    OVERRIDES,
)
from prompt_selection import (  # noqa: E402
    LEAD_SELECTION_GUIDANCE,
    LEAD_SELECTION_MARKER,
    OUTCOME_CODES,
    RedactedOutcomeLog,
    SelectionHandoff,
    decide_selection,
    disable_selection,
    is_selection_active,
    rollback_selection,
    selection_activation,
)

PLUGIN = HERE / "plugins/prompt-preparation"
BRIDGE = GATEWAY / "prompt_preparation_bridge.py"

HARNESS_SCRIPT = r'''
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs"
import { join } from "node:path"
import { pathToFileURL } from "node:url"

const specPath = process.argv[2]
const spec = JSON.parse(readFileSync(specPath, "utf8"))
const workdir = process.cwd()
const pluginModule = await import(
  pathToFileURL(join(workdir, "plugins/prompt-preparation/index.ts")).href
)
const plugin = pluginModule.default

function listJson(dir) {
  if (!existsSync(dir)) return []
  return readdirSync(dir).filter((name) => name.endsWith(".json")).sort().map((name) => ({
    name,
    content: JSON.parse(readFileSync(join(dir, name), "utf8")),
  }))
}

const options = spec.options || {}
const config = spec.config || {}
const project = spec.project
mkdirSync(project, { recursive: true })
const optionsBefore = JSON.stringify(options)
const configBefore = JSON.stringify(config)
const tools = []
const ctx = {
  options,
  config,
  location: { directory: project },
  session: { hook: async () => {} },
  tool: { transform: async (callback) => callback({ add: (tool) => tools.push(tool) }) },
  event: { subscribe: async function* () {} },
}
await plugin.setup(ctx)
const results = []
for (const step of spec.steps || []) {
  if (step.op === "call") {
    try {
      const response = await tools[0].execute(step.request, { sessionID: step.sessionID || "ses_Selection" })
      results.push(JSON.parse(response.content))
    } catch (error) {
      results.push({ __threw: String(error) })
    }
  }
}
const receipts = listJson(spec.stateDir)
process.stdout.write(JSON.stringify({
  toolCount: tools.length,
  description: tools[0] ? tools[0].description : null,
  optionsMutated: JSON.stringify(options) !== optionsBefore,
  configMutated: JSON.stringify(config) !== configBefore,
  results,
  receipts,
}))
'''


def write_bridge_package(root):
    package = root / "agent-prompt-fixture"
    core = package / "agent_prompt/core"
    core.mkdir(parents=True)
    (package / "agent_prompt/__init__.py").write_text("", encoding="utf-8")
    (package / "agent_prompt/core/__init__.py").write_text("", encoding="utf-8")
    (core / "preparation.py").write_text(BRIDGE_FIXTURE_MODULE, encoding="utf-8")
    return package


def base_config():
    return {
        "providers": {
            "local-gateway": {
                "name": "Local Gateway",
                "env": ["OPENCODE_GATEWAY_KEY"],
                "settings": {
                    "baseURL": "http://127.0.0.1:4412/v1",
                    "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                },
            },
        },
        "plugins": [{
            "package": "./plugins/local-routing",
            "options": {"routingSignals": True},
        }],
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
        ],
        "agents": {
            "orchestrator": {"mode": "primary", "system": "custom lead"},
            "custom": {"mode": "subagent", "model": "local-gateway/custom"},
        },
        "instructions": ["./sprint-instructions.md"],
    }


def main():
    node = shutil.which("node")
    if node is None:
        raise SystemExit("node is required for the isolated prompt-selection scenario")
    controls = []
    with tempfile.TemporaryDirectory(prefix="prompt-selection-cli-") as temp:
        root = Path(temp).resolve()
        project = root / "project"
        project.mkdir()
        state_dir = root / "state"
        (root / "package.json").write_text(
            json.dumps({"type": "module"}), encoding="utf-8")
        shutil.copytree(PLUGIN, root / "plugins/prompt-preparation")
        stub = root / "node_modules/@opencode/plugin"
        stub.mkdir(parents=True)
        (stub / "package.json").write_text(
            json.dumps({
                "name": "@opencode/plugin", "type": "module",
                "exports": "./index.js",
            }),
            encoding="utf-8",
        )
        (stub / "index.js").write_text(
            "export const Plugin = { define: (definition) => definition }\n",
            encoding="utf-8",
        )
        harness = root / "selection-harness.mjs"
        harness.write_text(textwrap.dedent(HARNESS_SCRIPT), encoding="utf-8")
        package = write_bridge_package(root)
        bridge_log = root / "bridge-calls.jsonl"
        graph = root / "fixture-graph-python"
        graph.write_text(
            f"#!{sys.executable}\n" + textwrap.dedent(f'''\
                import runpy
                import sys

                bridge = {str(BRIDGE)!r}
                package = {str(package)!r}
                if len(sys.argv) != 3 or sys.argv[1] != "-I" or sys.argv[2] != bridge:
                    raise SystemExit("unexpected pinned bridge invocation")
                sys.path.insert(0, package)
                sys.argv = [bridge]
                runpy.run_path(bridge, run_name="__main__")
            '''),
            encoding="utf-8",
        )
        graph.chmod(0o755)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root / "home"),
            "BRIDGE_CLI_LOG": str(bridge_log),
        }

        original = base_config()
        activation = selection_activation(
            original,
            graph_python=graph,
            state_dir=state_dir,
            bridge=BRIDGE,
            plugin=PLUGIN,
            timeout_ms=10_000,
        )
        assert original == base_config(), "activation mutated its input config"
        assert activation.baseline == base_config(), activation.baseline
        assert is_selection_active(activation.config)
        assert not is_selection_active(original)
        assert activation.metadata["opt_in"] is True
        assert activation.metadata["provider"] == "local-gateway"
        assert activation.metadata["credential_env"] == "OPENCODE_GATEWAY_KEY"
        assert activation.metadata["lead_agent"] == "orchestrator"
        assert activation.metadata["lead_guidance_injected"] is True
        entry = activation.config["plugins"][-1]
        assert activation.config["plugins"][:-1] == base_config()["plugins"]
        assert entry["package"] == str(PLUGIN), entry
        assert entry["options"] == {
            "executable": str(graph),
            "arguments": ["-I", str(BRIDGE)],
            "stateDir": str(state_dir),
            "timeoutMs": 10_000,
        }, entry["options"]
        assert activation.config["providers"] == base_config()["providers"]
        assert activation.config["permissions"] == base_config()["permissions"]
        assert activation.config["instructions"] == base_config()["instructions"]
        assert activation.config["agents"]["orchestrator"]["system"] == (
            "custom lead\n\n" + LEAD_SELECTION_MARKER + "\n"
            + LEAD_SELECTION_GUIDANCE
        ), activation.config["agents"]["orchestrator"]
        assert activation.config["agents"]["orchestrator"]["mode"] == "primary"
        assert activation.config["agents"]["custom"] == (
            base_config()["agents"]["custom"])
        guidance = LEAD_SELECTION_GUIDANCE.lower()
        for phrase in (
            "dependent parts in dependency order",
            "formatting a report using a supplied example",
            "bypass clear edits or direct requests",
            "skip preparation always wins",
            "without another request or separate inference step",
            "never call prepare_prompt automatically",
        ):
            assert phrase in guidance, phrase
        for prompt in (DEPENDENCY_PROMPT, EXAMPLE_PROMPT):
            decision = decide_selection(prompt)
            assert (decision.action, decision.reason) == (
                "prepare", "material_implicit"), (prompt, decision)
        assert decide_selection(
            "Skip preparation. " + EXAMPLE_PROMPT).reason == "explicit_skip"
        assert decide_selection(EXAMPLE_PROMPT + " Skip preparation.").reason == (
            "explicit_skip")
        assert decide_selection(
            "Set the cache TTL to 120 in settings.py.").action == "bypass"
        controls.append("activation-lead-guidance")

        try:
            selection_activation(
                original, graph_python="python3", state_dir=state_dir,
                bridge=BRIDGE, plugin=PLUGIN)
        except ValueError:
            pass
        else:
            raise AssertionError("relative graph executable was accepted")
        raw = base_config()
        raw["providers"]["local-gateway"]["settings"]["apiKey"] = "raw-secret"
        try:
            selection_activation(
                raw, graph_python=sys.executable, state_dir=state_dir,
                bridge=BRIDGE, plugin=PLUGIN)
        except ValueError:
            pass
        else:
            raise AssertionError("raw gateway credential was accepted")
        controls.append("credential-scope")

        request = {
            "id": "integration-r1",
            "user_text": EXAMPLE_PROMPT,
            "project_overrides": list(OVERRIDES),
        }

        def run_harness(name, spec):
            spec_path = root / name
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            done = subprocess.run(
                [node, str(harness), str(spec_path)],
                cwd=root, env=env, capture_output=True, text=True, timeout=90,
            )
            assert done.returncode == 0, done.stdout + done.stderr
            return json.loads(done.stdout)

        active = run_harness("active-spec.json", {
            "options": entry["options"],
            "config": activation.config,
            "project": str(project),
            "stateDir": str(state_dir),
            "steps": [
                {"op": "call", "request": request, "sessionID": "ses_A"},
                {"op": "call", "request": request, "sessionID": "ses_A"},
            ],
        })
        assert active["toolCount"] == 1, active
        assert not active["optionsMutated"], active
        assert not active["configMutated"], active
        assert len(active["results"]) == 2, active["results"]
        first, repeated = active["results"]
        assert first["outcome"] == "draft" and first["fallback"] is False, first
        assert first["original"] == request, first
        guidance = first["structured_guidance"]
        assert guidance["overrides"] == OVERRIDES, guidance
        assert (
            "Mirror the structure and tone of the supplied examples before adding new content."
            in guidance["format_guidance"]
        ), guidance
        assert (
            "Review the supplied examples first, extract their format, then apply that format to the current request."
            in guidance["sequencing_guidance"]
        ), guidance
        assert repeated["duplicate"] is True, repeated
        assert repeated["structured_guidance"] == guidance, repeated
        assert len(active["receipts"]) == 1, active["receipts"]
        assert active["receipts"][0]["content"]["terminal"] is True
        bridge_rows = [
            json.loads(line)
            for line in bridge_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        assert len(bridge_rows) == 1, bridge_rows
        assert bridge_rows[0] == {
            "request": request, "guidance_version": "1",
        }, bridge_rows

        restarted = run_harness("active-restart.json", {
            "options": entry["options"],
            "config": activation.config,
            "project": str(project),
            "stateDir": str(state_dir),
            "steps": [
                {"op": "call", "request": request, "sessionID": "ses_B"},
            ],
        })
        assert restarted["toolCount"] == 1, restarted
        assert not restarted["optionsMutated"], restarted
        assert not restarted["configMutated"], restarted
        assert len(restarted["results"]) == 1, restarted["results"]
        after_restart = restarted["results"][0]
        assert after_restart["id"] == request["id"], after_restart
        assert after_restart["original"] == request, after_restart
        assert after_restart["duplicate"] is True, after_restart
        assert after_restart["outcome"] == "draft", after_restart
        assert after_restart["structured_guidance"] == guidance, after_restart
        assert len(restarted["receipts"]) == 1, restarted["receipts"]
        assert restarted["receipts"][0]["content"]["terminal"] is True
        bridge_rows = [
            json.loads(line)
            for line in bridge_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        assert len(bridge_rows) == 1, bridge_rows
        controls.append("bridge-guidance-once")
        controls.append("durable-plugin-restart")

        handoff_state = root / "handoff-state"
        ledger = SelectionHandoff(
            permissions=activation.config["permissions"],
            state_dir=handoff_state,
        )
        prepared_calls = []
        prepared = ledger.prepare(
            request,
            lambda value: prepared_calls.append(value) or first,
        )
        assert prepared_calls == [request], prepared_calls
        assert prepared["duplicate"] is False, prepared
        assert prepared["outcome"] == {"code": "attempted"}, prepared
        assert prepared["handoff"]["original"] == request
        assert prepared["handoff"]["scope"] == {
            "task_boundaries": first["advice"]["task_boundaries"],
            "acceptance_criteria": first["advice"]["acceptance_criteria"],
            "constraints": first["advice"]["constraints"],
        }, prepared["handoff"]
        assert prepared["handoff"]["permissions"] == activation.config["permissions"]
        assert prepared["handoff"]["format_guidance"] == guidance["format_guidance"]
        assert prepared["handoff"]["sequencing_guidance"] == guidance["sequencing_guidance"]

        restarted_ledger = SelectionHandoff(
            permissions=activation.config["permissions"],
            state_dir=handoff_state,
        )
        resumed = restarted_ledger.prepare(
            request,
            lambda value: prepared_calls.append(value) or first,
        )
        assert resumed["duplicate"] is True and len(prepared_calls) == 1, resumed
        assert resumed["handoff"] == prepared["handoff"], resumed
        assert resumed["outcome"] == {"code": "attempted"}, resumed

        child_calls = []
        dispatched = restarted_ledger.dispatch(
            request,
            lambda handoff: child_calls.append(handoff) or {"applied": "fixture-child"},
        )
        assert dispatched["duplicate"] is False, dispatched
        assert dispatched["child"] == {"applied": "fixture-child"}, dispatched
        assert len(child_calls) == 1, child_calls
        assert child_calls[0] == prepared["handoff"], child_calls
        assert child_calls[0]["format_guidance"] == guidance["format_guidance"]
        assert child_calls[0]["sequencing_guidance"] == guidance["sequencing_guidance"]

        restarted_after_dispatch = SelectionHandoff(
            permissions=activation.config["permissions"],
            state_dir=handoff_state,
        )
        repeated_dispatch = restarted_after_dispatch.dispatch(
            request, lambda handoff: child_calls.append(handoff) or {})
        assert repeated_dispatch["duplicate"] is True, repeated_dispatch
        assert len(child_calls) == 1, child_calls
        assert repeated_dispatch["child"] == {
            "applied": "fixture-child"}, repeated_dispatch
        accepted = restarted_after_dispatch.accept(request)
        assert accepted["accepted"] is True and accepted["outcome"] == {
            "code": "attempted"}, accepted
        accepted_resume = SelectionHandoff(
            permissions=activation.config["permissions"],
            state_dir=handoff_state,
        ).resume(request)
        assert accepted_resume["dispatched"] is True, accepted_resume
        assert accepted_resume["accepted"] is True, accepted_resume
        assert accepted_resume["child"] == {
            "applied": "fixture-child"}, accepted_resume
        assert accepted_resume["handoff"] == prepared["handoff"], accepted_resume
        controls.append("one-handoff")
        controls.append("durable-handoff-restart")

        uncertain_request = {**request, "id": "integration-uncertain-r1"}
        uncertain_prepared = deepcopy(first)
        uncertain_prepared["original"] = uncertain_request
        uncertain_prepared["advice"]["id"] = uncertain_request["id"]
        uncertain_calls = []
        ledger.prepare(uncertain_request, lambda value: uncertain_prepared)
        try:
            ledger.dispatch(
                uncertain_request,
                lambda handoff: uncertain_calls.append(handoff))
        except ValueError:
            pass
        else:
            raise AssertionError("missing child result was accepted")
        assert len(uncertain_calls) == 1, uncertain_calls
        restarted_uncertain = SelectionHandoff(
            permissions=activation.config["permissions"],
            state_dir=handoff_state,
        )
        try:
            restarted_uncertain.dispatch(
                uncertain_request,
                lambda handoff: uncertain_calls.append(handoff) or {
                    "applied": "must-not-run"})
        except ValueError:
            pass
        else:
            raise AssertionError("uncertain dispatch was repeated")
        assert len(uncertain_calls) == 1, uncertain_calls
        try:
            restarted_uncertain.accept(uncertain_request)
        except ValueError:
            pass
        else:
            raise AssertionError("acceptance without child result succeeded")
        controls.append("uncertain-dispatch-not-repeated")

        log = RedactedOutcomeLog()
        log.record(first)
        log.record(failure_kind="exhausted_review")
        log.record(failure_kind="service_failure")
        snapshot = log.snapshot()
        assert snapshot["redacted"] is True, snapshot
        assert set(snapshot["codes"]) <= set(OUTCOME_CODES), snapshot
        assert snapshot["codes"] == {"attempted": 1, "withheld": 1, "fallback": 1}, snapshot
        assert snapshot["failures"] == {
            "exhausted_review": 1, "service_failure": 1}, snapshot
        serialized = json.dumps(snapshot, sort_keys=True)
        for hidden in (EXAMPLE_PROMPT, "integration-r1", OVERRIDES[0], "raw-secret"):
            assert hidden not in serialized, serialized
        controls.append("redacted-outcomes")

        ordinary_checks = []

        def run_ordinary(restored):
            spec = root / "ordinary-spec.json"
            spec.write_text(json.dumps({
                "options": {},
                "config": restored,
                "project": str(project),
                "stateDir": str(root / "ordinary-state"),
                "steps": [],
            }), encoding="utf-8")
            result = subprocess.run(
                [node, str(harness), str(spec)],
                cwd=root, env=env, capture_output=True, text=True, timeout=90,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            row = json.loads(result.stdout)
            if row["toolCount"] != 0:
                return False
            if row["optionsMutated"] or row["configMutated"]:
                return False
            restored_text = json.dumps(restored, sort_keys=True)
            if "prompt-preparation" in restored_text or "prepare_prompt" in restored_text:
                return False
            # Fixture ordinary direct execution: no candidate tool is exposed and
            # direct file work succeeds with the unchanged config.
            marker = project / "ordinary.txt"
            marker.write_text("ordinary edit complete\n", encoding="utf-8")
            ordinary_checks.append(marker.read_text(encoding="utf-8").strip())
            return ordinary_checks[-1] == "ordinary edit complete"

        rolled_back = rollback_selection(
            activation.config, activation.baseline, run_ordinary=run_ordinary)
        assert rolled_back["config"] == base_config(), rolled_back
        assert rolled_back["candidate_absent"] is True, rolled_back
        assert rolled_back["preserved_settings"] is True, rolled_back
        assert rolled_back["custom_choices_preserved"] is True, rolled_back
        assert rolled_back["original_permissions_preserved"] is True, rolled_back
        assert rolled_back["ordinary_execution_verified"] is True, rolled_back
        assert ordinary_checks == ["ordinary edit complete"], ordinary_checks
        assert len([
            json.loads(line)
            for line in bridge_log.read_text(encoding="utf-8").splitlines()
            if line
        ]) == 1, "rollback or ordinary check invoked preparation"
        assert disable_selection(activation.config) == base_config()
        reactivation = selection_activation(
            rolled_back["config"],
            graph_python=graph,
            state_dir=state_dir,
            bridge=BRIDGE,
            plugin=PLUGIN,
            timeout_ms=10_000,
        )
        assert reactivation.config == activation.config, reactivation.config
        assert reactivation.baseline == base_config(), reactivation.baseline
        assert disable_selection(
            reactivation.config, baseline=reactivation.baseline) == base_config()
        assert len([
            json.loads(line)
            for line in bridge_log.read_text(encoding="utf-8").splitlines()
            if line
        ]) == 1, "reactivation or disablement invoked preparation"
        controls.append("rollback-ordinary")
        controls.append("reversible-reactivation")

    print("Prompt-selection isolated fixture passed: " + ", ".join(controls) + ".")


if __name__ == "__main__":
    main()
