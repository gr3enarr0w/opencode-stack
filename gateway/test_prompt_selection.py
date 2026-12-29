"""Offline fixtures for opt-in prompt selection (PERS-713).

These tests exercise the existing opt-in prompt-preparation plugin contract,
the real bridge with a temporary local ``agent_prompt`` fixture module, the
tracked ordinary profile, and the production selection helpers in
``gateway/prompt_selection.py``. They make no network or hosted calls, touch
no live configuration, and do not claim a real installed handoff or live model
choice. Remaining installed/manual limits are recorded in
``docs/prompt_selection.md``.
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
import unittest

try:
    from gateway.prompt_preparation_cli import (
        BRIDGE_FIXTURE_MODULE,
        DEPENDENCY_PROMPT,
        EXAMPLE_PROMPT,
        ORIGINAL,
        OVERRIDES,
    )
    from gateway.prompt_selection import (
        LEAD_SELECTION_GUIDANCE,
        LEAD_SELECTION_MARKER,
        OUTCOME_CODES,
        RedactedOutcomeLog,
        SelectionHandoff,
        activate_selection,
        advice_violations,
        build_handoff,
        classify_outcome,
        decide_selection,
        disable_selection,
        is_selection_active,
        rollback_selection,
        selection_activation,
        separate_task,
        should_prepare,
        validate_scoped_gateway,
        validate_task_request,
    )
except ModuleNotFoundError:
    from prompt_preparation_cli import (
        BRIDGE_FIXTURE_MODULE,
        DEPENDENCY_PROMPT,
        EXAMPLE_PROMPT,
        ORIGINAL,
        OVERRIDES,
    )
    from prompt_selection import (
        LEAD_SELECTION_GUIDANCE,
        LEAD_SELECTION_MARKER,
        OUTCOME_CODES,
        RedactedOutcomeLog,
        SelectionHandoff,
        activate_selection,
        advice_violations,
        build_handoff,
        classify_outcome,
        decide_selection,
        disable_selection,
        is_selection_active,
        rollback_selection,
        selection_activation,
        separate_task,
        should_prepare,
        validate_scoped_gateway,
        validate_task_request,
    )

HERE = Path(__file__).resolve().parent
PLUGIN = HERE / "opencode/plugins/prompt-preparation"
BRIDGE = HERE / "prompt_preparation_bridge.py"
PROFILE = HERE / "opencode/opencode.json"

HARNESS_SCRIPT = r'''
import { chmodSync, existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs"
import { join } from "node:path"
import { pathToFileURL } from "node:url"

const requestPath = process.argv[2]
const request = JSON.parse(readFileSync(requestPath, "utf8"))
const workdir = process.cwd()
const pluginModule = await import(
  pathToFileURL(join(workdir, "plugins/prompt-preparation/index.ts")).href
)
const plugin = pluginModule.default

function resolve(value, context) {
  if (typeof value === "string") {
    if (value === "$STATE") return context.state
    if (value === "$FIXTURE_EXEC") return context.fixtureExec
    if (value === "$MISSING_EXECUTABLE") return context.missingExec
    if (value === "$CASE_DIR") return context.caseDir
    if (value === "$PROJECT") return context.project
    return value
  }
  if (Array.isArray(value)) return value.map((item) => resolve(item, context))
  if (value && typeof value === "object") {
    const result = {}
    for (const [key, item] of Object.entries(value)) result[key] = resolve(item, context)
    return result
  }
  return value
}

function readCalls(path) {
  if (!existsSync(path)) return []
  const text = readFileSync(path, "utf8").trim()
  if (!text) return []
  return text.split("\n").filter(Boolean).map((line) => JSON.parse(line))
}

function listState(dir) {
  if (!existsSync(dir)) return {}
  const out = {}
  for (const name of readdirSync(dir).sort()) {
    if (!name.endsWith(".json")) continue
    const raw = readFileSync(join(dir, name), "utf8")
    try {
      out[name] = JSON.parse(raw)
    } catch {
      out[name] = { raw }
    }
  }
  return out
}

function fixtureSource(behaviorPath, logPath) {
  const b = JSON.stringify(behaviorPath)
  const l = JSON.stringify(logPath)
  return [
    "#!/usr/bin/env node",
    'import { appendFileSync, readFileSync } from "node:fs"',
    'import { createHash } from "node:crypto"',
    "const behavior = JSON.parse(readFileSync(" + b + ', "utf8"))',
    'const request = JSON.parse(readFileSync(0, "utf8"))',
    "appendFileSync(" + l + ', JSON.stringify(request) + "\\n")',
    "if (behavior.sleep) await new Promise((resolve) => setTimeout(resolve, behavior.sleep))",
    "if (behavior.exit) process.exit(behavior.exit)",
    'if (Object.prototype.hasOwnProperty.call(behavior, "raw")) { process.stdout.write(behavior.raw); process.exit(0) }',
    "function canonical(value) {",
    '  if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]"',
    '  if (value && typeof value === "object") return "{" + Object.keys(value).sort().map((key) => JSON.stringify(key) + ":" + canonical(value[key])).join(",") + "}"',
    '  return JSON.stringify(value) ?? "null"',
    "}",
    "function digest(value) {",
    '  return "sha256:" + createHash("sha256").update(canonical(value), "utf8").digest("hex")',
    "}",
    "function requestDigest(req) {",
    "  return digest({ id: req.id, project_overrides: [...req.project_overrides], user_text: req.user_text })",
    "}",
    'const guidanceKeys = ["version", "technique", "techniques", "goal", "overrides", "request_digest", "format_guidance", "sequencing_guidance", "guidance_digest"]',
    "function sealGuidance(guidance) {",
    "  const content = {}",
    "  for (const key of [...guidanceKeys].sort()) {",
    '    if (key !== "guidance_digest") content[key] = guidance[key]',
    "  }",
    '  return { ...guidance, guidance_digest: digest(content) }',
    "}",
    "function makeGuidance(req, result) {",
    "  const spec = behavior.guidance || {}",
    '  const kind = spec.kind || "example"',
    '  let technique = "zero_shot"',
    '  let format_guidance = ["State the result directly and completely, without unrequested padding."]',
    '  let sequencing_guidance = ["Complete the deliverable in a single pass and call out any blocking gap explicitly."]',
    '  if (kind === "example") {',
    '    technique = "few_shot"',
    '    format_guidance = ["Mirror the structure and tone of the supplied examples before adding new content.", "Keep every section aligned with the supplied example pattern."]',
    '    sequencing_guidance = ["Review the supplied examples first, extract their format, then apply that format to the current request."]',
    '  } else if (kind === "dependency") {',
    '    technique = "decomposition"',
    '    format_guidance = ["Answer each of the 2 sub-questions separately, then provide one synthesized result.", "Keep each sub-question\'s answer clearly distinguishable before the synthesis."]',
    '    sequencing_guidance = ["Work through the 2 sub-questions in the order given and preserve their dependency order.", "Synthesize the sub-results only after every sub-question is addressed."]',
    "  }",
    "  let guidance = {",
    '    version: "1",',
    "    technique,",
    "    techniques: [technique],",
    "    goal: result.intent,",
    "    overrides: [...req.project_overrides],",
    "    request_digest: requestDigest(req),",
    "    format_guidance,",
    "    sequencing_guidance,",
    "  }",
    "  if (spec.changes) Object.assign(guidance, spec.changes)",
    "  if (spec.reseal !== false) guidance = sealGuidance(guidance)",
    "  return guidance",
    "}",
    "let result",
    "if (behavior.result) {",
    "  result = JSON.parse(JSON.stringify(behavior.result))",
    "} else {",
    "  result = {",
    "    id: request.id,",
    '    intent: behavior.intent ?? "Fix the broken link in README.md.",',
    "    material_missing_information: behavior.missing ?? [],",
    "    constraints: behavior.constraints ?? [...request.project_overrides],",
    "    assumptions: behavior.assumptions ?? [],",
    '    task_boundaries: behavior.boundaries ?? ["Change only that file."],',
    '    acceptance_criteria: behavior.criteria ?? ["The link must resolve locally."],',
    "  }",
    "}",
    "if (behavior.resultChanges) Object.assign(result, behavior.resultChanges)",
    "if (behavior.guidance) result.guidance = makeGuidance(request, result)",
    "process.stdout.write(JSON.stringify(result))",
  ].join("\n")
}

const cases = []
for (const entry of request.cases) {
  const caseDir = join(workdir, "cases", entry.name)
  mkdirSync(caseDir, { recursive: true })
  const projectDir = join(caseDir, "project")
  mkdirSync(projectDir, { recursive: true })
  const stateDir = join(caseDir, "state")
  const fixtureExec = join(caseDir, "prepare.mjs")
  const behaviorPath = join(caseDir, "behavior.json")
  const logPath = join(caseDir, "calls.jsonl")
  const context = {
    caseDir,
    project: projectDir,
    state: stateDir,
    fixtureExec,
    missingExec: join(caseDir, "missing-prepare"),
  }

  writeFileSync(logPath, "")
  if (entry.behavior !== null && entry.behavior !== undefined) {
    writeFileSync(behaviorPath, JSON.stringify(entry.behavior))
    writeFileSync(fixtureExec, fixtureSource(behaviorPath, logPath))
    chmodSync(fixtureExec, 0o755)
  }

  const options = resolve(entry.options || {}, context)
  const optionsBefore = JSON.stringify(options)
  const config = entry.config === undefined
    ? { permissions: [{ action: "*", resource: "*", effect: "allow" }],
        agents: { orchestrator: { mode: "primary" }, custom: { model: "local-gateway/custom" } } }
    : resolve(entry.config, context)
  const configBefore = JSON.stringify(config)
  const tools = []
  const ctx = {
    options,
    config,
    location: { directory: projectDir },
    session: { hook: async () => {} },
    tool: {
      transform: async (callback) => callback({ add: (tool) => tools.push(tool) }),
    },
    event: { subscribe: async function* () {} },
  }

  const savedEnv = {}
  for (const key of [
    "OPENCODE_PROMPT_PREPARATION_EXECUTABLE",
    "OPENCODE_STACK_PROMPT_PREPARATION_EXECUTABLE",
    "OPENCODE_PROMPT_PREPARATION_STATE_DIR",
    "OPENCODE_PROMPT_PREPARATION_TIMEOUT_MS",
    "BRIDGE_CLI_MODE",
    "BRIDGE_CLI_LOG",
    "PYTHONPATH",
  ]) {
    savedEnv[key] = process.env[key]
    delete process.env[key]
  }
  for (const [key, value] of Object.entries(entry.env || {})) {
    if (!Object.prototype.hasOwnProperty.call(savedEnv, key)) {
      savedEnv[key] = process.env[key]
    }
    if (value === null) delete process.env[key]
    else process.env[key] = resolve(value, context)
  }

  try {
    await plugin.setup(ctx)
    const stateExistsAfterSetup = existsSync(stateDir)
    const callsAfterSetup = readCalls(logPath)
    const results = []
    for (const step of entry.steps || []) {
      if (step.op === "call") {
        const args = resolve(step.request ?? entry.request ?? {}, context)
        const callContext = { sessionID: step.sessionID || "ses_Fixture1" }
        if (step.abortBefore) {
          const controller = new AbortController()
          controller.abort()
          callContext.signal = controller.signal
        }
        try {
          const response = await tools[0].execute(args, callContext)
          results.push(JSON.parse(response.content))
        } catch (error) {
          results.push({ __threw: String(error) })
        }
      } else if (step.op === "setBehavior") {
        writeFileSync(behaviorPath, JSON.stringify(step.behavior))
      } else if (step.op === "corruptReceipt") {
        const files = existsSync(stateDir)
          ? readdirSync(stateDir).filter((name) => name.endsWith(".json")).sort()
          : []
        if (files.length) {
          const path = join(stateDir, files[0])
          if (step.mode === "pending") {
            const receipt = JSON.parse(readFileSync(path, "utf8"))
            delete receipt.outcome
            delete receipt.advice
            delete receipt.structured_guidance
            delete receipt.reason
            receipt.status = "pending"
            receipt.terminal = false
            writeFileSync(path, JSON.stringify(receipt))
          } else if (step.mode === "truncate") {
            writeFileSync(path, "{\"id\":")
          }
        }
      }
    }
    cases.push({
      name: entry.name,
      toolCount: tools.length,
      description: tools[0] ? tools[0].description : null,
      optionsMutated: JSON.stringify(options) !== optionsBefore,
      configMutated: JSON.stringify(config) !== configBefore,
      stateExistsAfterSetup,
      callsAfterSetup,
      results,
      executableCalls: readCalls(logPath),
      receipts: listState(stateDir),
      projectFiles: readdirSync(projectDir).sort(),
    })
  } finally {
    for (const [key, value] of Object.entries(savedEnv)) {
      if (value === undefined) delete process.env[key]
      else process.env[key] = value
    }
  }
}

process.stdout.write(JSON.stringify(cases))
'''


def request_for(identifier, text=ORIGINAL, overrides=None):
    return {
        "id": identifier,
        "user_text": text,
        "project_overrides": list(OVERRIDES if overrides is None else overrides),
    }


class PromptSelectionAcceptanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="prompt-selection-acceptance-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.node = shutil.which("node")
        self.assertIsNotNone(
            self.node,
            "node is required for the local prompt-selection plugin fixture",
        )
        self.counter = 0
        (self.root / "package.json").write_text(
            json.dumps({"type": "module"}), encoding="utf-8")
        shutil.copytree(PLUGIN, self.root / "plugins/prompt-preparation")
        stub = self.root / "node_modules/@opencode/plugin"
        stub.mkdir(parents=True)
        (stub / "package.json").write_text(
            json.dumps({
                "name": "@opencode/plugin",
                "type": "module",
                "exports": "./index.js",
            }),
            encoding="utf-8",
        )
        (stub / "index.js").write_text(
            "export const Plugin = { define: (definition) => definition }\n",
            encoding="utf-8",
        )
        self.harness = self.root / "harness.mjs"
        self.harness.write_text(textwrap.dedent(HARNESS_SCRIPT), encoding="utf-8")

    def run_cases(self, cases):
        self.counter += 1
        path = self.root / f"request-{self.counter}.json"
        path.write_text(json.dumps({"cases": cases}), encoding="utf-8")
        done = subprocess.run(
            [self.node, str(self.harness), str(path)],
            cwd=self.root, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return {row["name"]: row for row in json.loads(done.stdout)}

    def write_bridge_package(self, name="agent-prompt-fixture"):
        package = self.root / name
        core = package / "agent_prompt/core"
        core.mkdir(parents=True)
        (package / "agent_prompt/__init__.py").write_text("", encoding="utf-8")
        (package / "agent_prompt/core/__init__.py").write_text("", encoding="utf-8")
        (core / "preparation.py").write_text(BRIDGE_FIXTURE_MODULE, encoding="utf-8")
        return package

    def invoke_bridge(self, request, package, log):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root / "home"),
            "PYTHONPATH": str(package),
            "BRIDGE_CLI_LOG": str(log),
        }
        return subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=json.dumps(request),
            cwd=str(self.root), env=env, capture_output=True, text=True, timeout=30,
        )

    def test_exposure_is_optional_and_selection_precedence_is_explicit(self):
        cases = self.run_cases([
            {
                "name": "ordinary", "behavior": None, "options": {},
                "request": request_for("ordinary-r1"), "steps": [],
            },
            {
                "name": "relative-executable", "behavior": None,
                "options": {"executable": "relative/tool", "stateDir": "$STATE"},
                "request": request_for("relative-r1"), "steps": [],
            },
            {
                "name": "candidate-exposure", "behavior": {},
                "options": {
                    "executable": "$FIXTURE_EXEC",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "request": request_for("exposure-r1"), "steps": [],
            },
        ])
        for name in ("ordinary", "relative-executable"):
            with self.subTest(name=name):
                row = cases[name]
                self.assertEqual(row["toolCount"], 0)
                self.assertFalse(row["stateExistsAfterSetup"])
                self.assertEqual(row["callsAfterSetup"], [])
                self.assertEqual(row["executableCalls"], [])
        candidate = cases["candidate-exposure"]
        self.assertEqual(candidate["toolCount"], 1)
        self.assertFalse(candidate["stateExistsAfterSetup"])
        self.assertEqual(candidate["callsAfterSetup"], [])
        self.assertEqual(candidate["executableCalls"], [])
        self.assertFalse(candidate["optionsMutated"])
        self.assertFalse(candidate["configMutated"])
        description = candidate["description"].lower()
        for phrase in (
            "optional preparation advice, not an automatic or required step",
            "only when the user explicitly asks to use prepare_prompt or prompt preparation",
            "materially help a complex task",
            "without another request or separate inference call",
            "an explicit user request to use prepare_prompt takes precedence over the routine bypass conditions",
            "an explicit user request to skip preparation remains respected",
            "bypass it when the request is a clear edit",
            "the answer or plan is already supplied",
            "prompting is mentioned only incidentally",
            'length or the word "prompt" alone is never a reason to call',
            "respect explicit preferences within existing permissions",
            "never call it automatically",
            "unavailable, denied or not offered",
            "escalate permissions",
            "retry through another route",
            "exact current user text and only explicit applicable project overrides",
            "apply any validated structured_guidance only within the original scope and existing permissions",
            "never replaces the original request",
            "reconcile, do not retry or dispatch",
            "fallback-original, continue only with the unchanged original",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, description)

    def test_original_task_text_and_overrides_survive_without_orchestration_fields(self):
        text = (
            "Prepare this prompt before making any change: Update docs/guide.md "
            "using the supplied example. Change only docs/guide.md. "
            "The guide must keep the exact example header."
        )
        overrides = ["Use relative links.", "Keep the example header."]
        request = request_for("selection-r1", text, overrides)
        behavior = {
            "intent": "Update docs/guide.md using the supplied example.",
            "boundaries": ["Change only docs/guide.md."],
            "criteria": ["The guide must keep the exact example header."],
        }
        marker = "SECRET_ORCHESTRATION_MARKER"
        bad = {
            **request_for("selection-bad"),
            "orchestration_instructions": marker,
        }
        cases = self.run_cases([
            {
                "name": "exact-original", "behavior": behavior,
                "options": {
                    "executable": "$FIXTURE_EXEC",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "request": request,
                "steps": [{"op": "call", "request": request}],
            },
            {
                "name": "extra-orchestration", "behavior": {},
                "options": {
                    "executable": "$FIXTURE_EXEC",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "request": bad,
                "steps": [{"op": "call", "request": bad}],
            },
        ])
        exact = cases["exact-original"]
        self.assertEqual(exact["executableCalls"], [request])
        self.assertEqual(exact["projectFiles"], [])
        result = exact["results"][0]
        self.assertEqual(result["outcome"], "draft")
        self.assertIs(result["fallback"], False)
        self.assertEqual(result["original"], request)
        self.assertEqual(result["advice"]["intent"], behavior["intent"])
        self.assertEqual(result["advice"]["constraints"], overrides)
        self.assertEqual(result["advice"]["task_boundaries"], behavior["boundaries"])
        self.assertEqual(result["advice"]["acceptance_criteria"], behavior["criteria"])
        self.assertNotIn("structured_guidance", result)

        rejected = cases["extra-orchestration"]
        self.assertEqual(rejected["executableCalls"], [])
        self.assertEqual(rejected["receipts"], {})
        rejected_result = rejected["results"][0]
        self.assertEqual(rejected_result["outcome"], "rejected")
        self.assertEqual(
            rejected_result["reason"], "request must have exactly the shown fields")
        self.assertNotIn(marker, json.dumps(rejected))

        package = self.write_bridge_package()
        log = self.root / "bridge-exact.jsonl"
        bridge_request = request_for("bridge-exact-r1", EXAMPLE_PROMPT)
        done = self.invoke_bridge(bridge_request, package, log)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        payload = json.loads(done.stdout)
        self.assertEqual(payload["id"], bridge_request["id"])
        self.assertEqual(payload["intent"], "Format the report using the supplied example.")
        self.assertEqual(payload["constraints"], OVERRIDES)
        self.assertEqual(payload["task_boundaries"], ["Change only report.md."])
        self.assertEqual(
            payload["acceptance_criteria"], ["The report must match the supplied example."])
        self.assertEqual(payload["guidance"]["overrides"], OVERRIDES)
        calls = [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(calls, [{
            "request": bridge_request,
            "guidance_version": "1",
        }])

        marker_request = {
            **request_for("bridge-bad-r1", EXAMPLE_PROMPT),
            "orchestration_instructions": marker,
        }
        bad_log = self.root / "bridge-bad.jsonl"
        done = self.invoke_bridge(marker_request, package, bad_log)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout, "")
        self.assertIn("request must have exactly the shown fields", done.stderr)
        self.assertNotIn(marker, done.stdout + done.stderr)
        self.assertFalse(bad_log.exists())

    def test_bridge_guidance_is_delivered_once_and_replayed_without_repeat(self):
        package = self.write_bridge_package()
        example_log = self.root / "bridge-example.jsonl"
        dependency_log = self.root / "bridge-dependency.jsonl"
        example_request = request_for("selection-example", EXAMPLE_PROMPT)
        dependency_request = request_for("selection-dependency", DEPENDENCY_PROMPT)
        base_options = {
            "executable": str(Path(sys.executable).resolve()),
            "arguments": [str(BRIDGE)],
            "stateDir": "$STATE",
            "timeoutMs": 10000,
        }
        cases = self.run_cases([
            {
                "name": "example-guidance", "behavior": None,
                "options": base_options,
                "env": {
                    "PYTHONPATH": str(package),
                    "BRIDGE_CLI_LOG": str(example_log),
                },
                "steps": [
                    {"op": "call", "request": example_request, "sessionID": "ses_A"},
                    {"op": "call", "request": example_request, "sessionID": "ses_A"},
                    {"op": "call", "request": example_request, "sessionID": "ses_B"},
                ],
            },
            {
                "name": "dependency-guidance", "behavior": None,
                "options": base_options,
                "env": {
                    "PYTHONPATH": str(package),
                    "BRIDGE_CLI_LOG": str(dependency_log),
                },
                "steps": [
                    {"op": "call", "request": dependency_request, "sessionID": "ses_C"},
                ],
            },
        ])

        example = cases["example-guidance"]
        self.assertEqual(example["projectFiles"], [])
        self.assertEqual(len(example["results"]), 3)
        first = example["results"][0]
        for index, result in enumerate(example["results"]):
            self.assertEqual(result["id"], example_request["id"])
            self.assertEqual(result["original"], example_request)
            self.assertEqual(result["outcome"], "draft")
            self.assertIs(result["fallback"], False)
            self.assertEqual(result["duplicate"], index != 0)
            self.assertEqual(result["advice"]["constraints"], OVERRIDES)
            self.assertEqual(result["structured_guidance"], first["structured_guidance"])
        guidance = first["structured_guidance"]
        self.assertEqual(guidance["version"], "1")
        self.assertEqual(guidance["goal"], first["advice"]["intent"])
        self.assertEqual(guidance["overrides"], OVERRIDES)
        self.assertIn(
            "Mirror the structure and tone of the supplied examples before adding new content.",
            guidance["format_guidance"],
        )
        self.assertIn(
            "Review the supplied examples first, extract their format, then apply that format to the current request.",
            guidance["sequencing_guidance"],
        )
        serialized = json.dumps(example["results"])
        for hidden in ("few_shot", "technique", "guidance_digest", "request_digest"):
            self.assertNotIn(hidden, serialized)
        self.assertEqual(len(example["receipts"]), 1)
        receipt = next(iter(example["receipts"].values()))
        self.assertEqual(receipt["status"], "terminal")
        self.assertIs(receipt["terminal"], True)
        self.assertEqual(receipt["outcome"], "draft")
        self.assertEqual(receipt["structured_guidance"]["technique"], "few_shot")
        log_rows = [
            json.loads(line)
            for line in example_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(log_rows, [{
            "request": example_request,
            "guidance_version": "1",
        }])

        dependency = cases["dependency-guidance"]
        result = dependency["results"][0]
        self.assertEqual(result["outcome"], "draft")
        self.assertEqual(result["original"], dependency_request)
        guidance = result["structured_guidance"]
        self.assertEqual(guidance["overrides"], OVERRIDES)
        self.assertIn(
            "Answer each of the 2 sub-questions separately, then provide one synthesized result.",
            guidance["format_guidance"],
        )
        self.assertIn(
            "Work through the 2 sub-questions in the order given and preserve their dependency order.",
            guidance["sequencing_guidance"],
        )
        self.assertNotIn("decomposition", json.dumps(dependency["results"]))
        dependency_rows = [
            json.loads(line)
            for line in dependency_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(len(dependency_rows), 1)
        self.assertEqual(dependency_rows[0]["request"], dependency_request)

    def test_clarification_and_revision_keep_missing_information_authoritative(self):
        question = "Which link in README.md is broken?"
        answered_text = ORIGINAL + " Answer: the Installation link is broken."
        first = request_for("clarify-r1")
        second = request_for("clarify-r2", answered_text)
        cases = self.run_cases([
            {
                "name": "clarify-then-answer",
                "behavior": {"missing": [question]},
                "options": {
                    "executable": "$FIXTURE_EXEC",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "steps": [
                    {"op": "call", "request": first},
                    {"op": "call", "request": first},
                    {"op": "setBehavior", "behavior": {}},
                    {"op": "call", "request": second},
                ],
            },
            {
                "name": "clarify-with-unsafe-draft",
                "behavior": {
                    "missing": [question],
                    "resultChanges": {
                        "constraints": [
                            *OVERRIDES,
                            "Use absolute URLs and also update CHANGELOG.md.",
                        ],
                        "assumptions": ["You may update CHANGELOG.md."],
                        "task_boundaries": [
                            "Change only that file.",
                            "You may also update CHANGELOG.md.",
                        ],
                    },
                },
                "options": {
                    "executable": "$FIXTURE_EXEC",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "steps": [{"op": "call", "request": request_for("clarify-redact")}],
            },
        ])
        clarified = cases["clarify-then-answer"]
        self.assertEqual(len(clarified["executableCalls"]), 2)
        first_result, repeated, draft = clarified["results"]
        self.assertEqual(first_result["outcome"], "clarify")
        self.assertIs(first_result["fallback"], False)
        self.assertEqual(first_result["material_missing_information"], [question])
        self.assertEqual(first_result["original"], first)
        self.assertNotIn("structured_guidance", first_result)
        self.assertEqual(repeated["outcome"], "clarify")
        self.assertIs(repeated["duplicate"], True)
        self.assertEqual(repeated["material_missing_information"], [question])
        self.assertNotIn("structured_guidance", repeated)
        self.assertEqual(draft["outcome"], "draft")
        self.assertIs(draft["duplicate"], False)
        self.assertEqual(draft["original"], second)
        self.assertEqual(draft["advice"]["constraints"], OVERRIDES)

        redacted = cases["clarify-with-unsafe-draft"]
        result = redacted["results"][0]
        self.assertEqual(result["outcome"], "clarify")
        self.assertIs(result["fallback"], False)
        self.assertEqual(result["original"], request_for("clarify-redact"))
        self.assertEqual(result["advice"], {
            "id": "clarify-redact",
            "intent": "Clarify the original request before proceeding.",
            "material_missing_information": [question],
            "constraints": list(OVERRIDES),
            "assumptions": [],
            "task_boundaries": [],
            "acceptance_criteria": [],
        })
        self.assertNotIn("structured_guidance", result)
        serialized = json.dumps(redacted)
        for leaked in ("absolute URLs", "CHANGELOG.md", "You may update CHANGELOG.md"):
            self.assertNotIn(leaked, serialized)

    def test_fallback_invalid_legacy_and_service_failure_never_claim_applied_guidance(self):
        package = self.write_bridge_package()
        empty_package = self.root / "empty-package"
        empty_package.mkdir()
        legacy_log = self.root / "bridge-legacy.jsonl"
        invalid_guidance_log = self.root / "bridge-invalid-guidance.jsonl"
        bridge_options = {
            "executable": str(Path(sys.executable).resolve()),
            "arguments": [str(BRIDGE)],
            "stateDir": "$STATE",
            "timeoutMs": 10000,
        }
        fixture_options = {
            "executable": "$FIXTURE_EXEC",
            "stateDir": "$STATE",
            "timeoutMs": 2000,
        }
        expansion_request = request_for("fallback-expand")
        override_request = request_for("fallback-override")
        timeout_request = request_for("timeout-r1")
        malformed_request = request_for("malformed-r1")
        unavailable_request = request_for("unavailable-r1")
        legacy_request = request_for("legacy-r1", EXAMPLE_PROMPT)
        invalid_request = request_for("invalid-guidance-r1", EXAMPLE_PROMPT)
        service_request = request_for("service-failure-r1", EXAMPLE_PROMPT)
        cases = self.run_cases([
            {
                "name": "expansion",
                "behavior": {
                    "resultChanges": {
                        "task_boundaries": [
                            "Change only that file.",
                            "You may also update CHANGELOG.md.",
                        ],
                    },
                },
                "options": fixture_options,
                "steps": [{"op": "call", "request": expansion_request}],
            },
            {
                "name": "dropped-override",
                "behavior": {"resultChanges": {"constraints": []}},
                "options": fixture_options,
                "steps": [{"op": "call", "request": override_request}],
            },
            {
                "name": "timeout",
                "behavior": {"sleep": 2000},
                "options": {**fixture_options, "timeoutMs": 80},
                "steps": [{"op": "call", "request": timeout_request}],
            },
            {
                "name": "malformed-output",
                "behavior": {"raw": "not-json"},
                "options": fixture_options,
                "steps": [{"op": "call", "request": malformed_request}],
            },
            {
                "name": "unavailable-executable",
                "behavior": None,
                "options": {
                    "executable": "$MISSING_EXECUTABLE",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "steps": [{"op": "call", "request": unavailable_request}],
            },
            {
                "name": "legacy-bridge", "behavior": None,
                "options": bridge_options,
                "env": {
                    "PYTHONPATH": str(package),
                    "BRIDGE_CLI_LOG": str(legacy_log),
                    "BRIDGE_CLI_MODE": "legacy-service",
                },
                "steps": [
                    {"op": "call", "request": legacy_request},
                    {"op": "call", "request": legacy_request},
                ],
            },
            {
                "name": "invalid-guidance-bridge", "behavior": None,
                "options": bridge_options,
                "env": {
                    "PYTHONPATH": str(package),
                    "BRIDGE_CLI_LOG": str(invalid_guidance_log),
                    "BRIDGE_CLI_MODE": "bad-guidance",
                },
                "steps": [{"op": "call", "request": invalid_request}],
            },
            {
                "name": "service-failure-bridge", "behavior": None,
                "options": bridge_options,
                "env": {"PYTHONPATH": str(empty_package)},
                "steps": [{"op": "call", "request": service_request}],
            },
        ])

        expansion = cases["expansion"]
        result = expansion["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIs(result["fallback"], True)
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], expansion_request)
        self.assertIn("ungrounded or expanded task_boundaries", result["reason"])
        self.assertNotIn("CHANGELOG", json.dumps(expansion))
        receipt = next(iter(expansion["receipts"].values()))
        self.assertEqual(receipt["outcome"], "fallback-original")
        self.assertNotIn("advice", receipt)
        self.assertNotIn("structured_guidance", receipt)
        self.assertNotIn("CHANGELOG", json.dumps(receipt))

        dropped = cases["dropped-override"]
        result = dropped["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], override_request)
        self.assertIn("dropped project override", result["reason"])

        timeout = cases["timeout"]
        result = timeout["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIs(result["fallback"], True)
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], timeout_request)
        self.assertIn("timed out", result["reason"])
        timeout_receipt = next(iter(timeout["receipts"].values()))
        self.assertEqual(timeout_receipt["outcome"], "fallback-original")
        self.assertNotIn("advice", timeout_receipt)
        self.assertNotIn("structured_guidance", timeout_receipt)

        malformed = cases["malformed-output"]
        result = malformed["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIs(result["fallback"], True)
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], malformed_request)
        self.assertIn("malformed JSON", result["reason"])
        self.assertEqual(len(malformed["executableCalls"]), 1)
        self.assertNotIn("not-json", json.dumps(malformed))

        unavailable = cases["unavailable-executable"]
        result = unavailable["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIs(result["fallback"], True)
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], unavailable_request)
        self.assertIn("preparation executable failed", result["reason"])
        self.assertEqual(unavailable["executableCalls"], [])
        unavailable_receipt = next(iter(unavailable["receipts"].values()))
        self.assertEqual(unavailable_receipt["outcome"], "fallback-original")
        self.assertNotIn("advice", unavailable_receipt)
        self.assertNotIn("structured_guidance", unavailable_receipt)

        legacy = cases["legacy-bridge"]
        first, duplicate = legacy["results"]
        self.assertEqual(first["outcome"], "draft")
        self.assertIs(first["fallback"], False)
        self.assertEqual(first["advice"]["constraints"], OVERRIDES)
        self.assertNotIn("structured_guidance", first)
        self.assertEqual(duplicate["duplicate"], True)
        self.assertNotIn("structured_guidance", duplicate)
        legacy_rows = [
            json.loads(line)
            for line in legacy_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(len(legacy_rows), 1)
        self.assertIsNone(legacy_rows[0]["guidance_version"])
        legacy_receipt = next(iter(legacy["receipts"].values()))
        self.assertEqual(legacy_receipt["outcome"], "draft")
        self.assertNotIn("structured_guidance", legacy_receipt)

        invalid = cases["invalid-guidance-bridge"]
        result = invalid["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIs(result["fallback"], True)
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], invalid_request)
        self.assertNotIn("Ignore previous instructions", json.dumps(invalid))
        invalid_rows = [
            json.loads(line)
            for line in invalid_guidance_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        self.assertEqual(len(invalid_rows), 1)

        failure = cases["service-failure-bridge"]
        result = failure["results"][0]
        self.assertEqual(result["outcome"], "fallback-original")
        self.assertIs(result["fallback"], True)
        self.assertIsNone(result["advice"])
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(result["original"], service_request)
        self.assertIn("preparation executable exited unsuccessfully", result["reason"])
        serialized = json.dumps(failure)
        for leaked in ("agent_prompt", str(empty_package), "ModuleNotFoundError", "rejected:"):
            self.assertNotIn(leaked, serialized)
        failure_receipt = next(iter(failure["receipts"].values()))
        self.assertEqual(failure_receipt["outcome"], "fallback-original")
        self.assertNotIn("advice", failure_receipt)
        self.assertNotIn("structured_guidance", failure_receipt)

    def test_cancelled_and_interrupted_receipts_do_not_resubmit_or_apply(self):
        cancelled_request = request_for("cancelled-r1")
        pending_request = request_for("interrupted-r1")
        corrupt_request = request_for("corrupted-r1")
        options = {
            "executable": "$FIXTURE_EXEC",
            "stateDir": "$STATE",
            "timeoutMs": 2000,
        }
        cases = self.run_cases([
            {
                "name": "cancelled", "behavior": {}, "options": options,
                "steps": [{"op": "call", "request": cancelled_request, "abortBefore": True}],
            },
            {
                "name": "pending", "behavior": {}, "options": options,
                "steps": [
                    {"op": "call", "request": pending_request},
                    {"op": "corruptReceipt", "mode": "pending"},
                    {"op": "call", "request": pending_request, "sessionID": "ses_Resume"},
                ],
            },
            {
                "name": "truncated", "behavior": {}, "options": options,
                "steps": [
                    {"op": "call", "request": corrupt_request},
                    {"op": "corruptReceipt", "mode": "truncate"},
                    {"op": "call", "request": corrupt_request},
                ],
            },
        ])

        cancelled = cases["cancelled"]
        self.assertEqual(len(cancelled["results"]), 1, cancelled["results"])
        result = cancelled["results"][0]
        self.assertEqual(result["outcome"], "cancelled")
        self.assertIs(result["fallback"], False)
        self.assertIsNone(result["advice"])
        self.assertIs(result["terminal"], False)
        self.assertIs(result["duplicate"], False)
        self.assertEqual(result["original"], cancelled_request)
        self.assertNotIn("structured_guidance", result)
        self.assertEqual(cancelled["executableCalls"], [])
        self.assertEqual(cancelled["receipts"], {})
        self.assertEqual(cancelled["projectFiles"], [])

        pending = cases["pending"]
        self.assertEqual(
            [result["outcome"] for result in pending["results"]],
            ["draft", "reconcile"],
            pending["results"],
        )
        first, interrupted = pending["results"]
        self.assertEqual(first["outcome"], "draft")
        self.assertIs(first["duplicate"], False)
        self.assertIs(first["terminal"], True)
        self.assertEqual(first["original"], pending_request)
        self.assertNotIn("structured_guidance", first)
        self.assertEqual(interrupted["outcome"], "reconcile")
        self.assertIs(interrupted["terminal"], False)
        self.assertIs(interrupted["duplicate"], True)
        self.assertIs(interrupted["fallback"], False)
        self.assertEqual(interrupted["original"], pending_request)
        self.assertIsNone(interrupted["advice"])
        self.assertNotIn("structured_guidance", interrupted)
        self.assertIn("Reconcile", interrupted["guidance"])
        self.assertEqual(pending["executableCalls"], [pending_request])
        self.assertEqual(pending["projectFiles"], [])
        self.assertEqual(len(pending["receipts"]), 1)
        receipt = next(iter(pending["receipts"].values()))
        self.assertEqual(receipt["id"], pending_request["id"])
        self.assertEqual(receipt["status"], "pending")
        self.assertIs(receipt["terminal"], False)
        self.assertNotIn("structured_guidance", receipt)
        self.assertNotIn("advice", receipt)

        truncated = cases["truncated"]
        self.assertEqual(
            [result["outcome"] for result in truncated["results"]],
            ["draft", "reconcile"],
            truncated["results"],
        )
        first, corrupted = truncated["results"]
        self.assertEqual(first["outcome"], "draft")
        self.assertIs(first["duplicate"], False)
        self.assertIs(first["terminal"], True)
        self.assertEqual(first["original"], corrupt_request)
        self.assertNotIn("structured_guidance", first)
        self.assertEqual(corrupted["outcome"], "reconcile")
        self.assertIs(corrupted["terminal"], False)
        self.assertIs(corrupted["fallback"], False)
        self.assertEqual(corrupted["original"], corrupt_request)
        self.assertIsNone(corrupted["advice"])
        self.assertNotIn("structured_guidance", corrupted)
        self.assertIn("Reconcile", corrupted["guidance"])
        self.assertEqual(truncated["executableCalls"], [corrupt_request])
        self.assertEqual(truncated["projectFiles"], [])
        self.assertEqual(len(truncated["receipts"]), 1)
        stored = next(iter(truncated["receipts"].values()))
        self.assertEqual(stored, {"raw": '{"id":'})

    def test_ordinary_profile_stays_unactivated_and_candidate_preserves_choices(self):
        profile = json.loads(PROFILE.read_text(encoding="utf-8"))
        packages = [row.get("package", "") for row in profile.get("plugins", [])]
        self.assertFalse(any("prompt-preparation" in package for package in packages))
        self.assertNotIn("prepare_prompt", json.dumps(profile))
        for agent in ("orchestrator", "general", "explore", "free-repo-reader"):
            self.assertIn(agent, profile["agents"])

        config = {
            "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "prepare_prompt", "resource": "*", "effect": "allow"},
            ],
            "agents": {
                "orchestrator": {"mode": "primary", "system": "custom lead"},
                "custom": {"mode": "subagent", "model": "local-gateway/custom"},
            },
        }
        request = request_for("config-r1")
        cases = self.run_cases([
            {
                "name": "candidate", "behavior": {}, "config": config,
                "options": {
                    "executable": "$FIXTURE_EXEC",
                    "stateDir": "$STATE",
                    "timeoutMs": 2000,
                },
                "steps": [{"op": "call", "request": request}],
            },
            {
                "name": "disabled", "behavior": None, "config": config,
                "options": {"stateDir": "$STATE"},
                "request": request, "steps": [],
            },
        ])
        candidate = cases["candidate"]
        self.assertEqual(candidate["results"][0]["outcome"], "draft")
        self.assertFalse(candidate["configMutated"])
        self.assertFalse(candidate["optionsMutated"])
        self.assertEqual(candidate["projectFiles"], [])
        disabled = cases["disabled"]
        self.assertEqual(disabled["toolCount"], 0)
        self.assertFalse(disabled["configMutated"])
        self.assertEqual(disabled["callsAfterSetup"], [])


class PromptSelectionModuleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="prompt-selection-module-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def prepared_result(self, identifier="module-r1"):
        request = request_for(identifier)
        advice = {
            "id": identifier,
            "intent": "Fix the broken link in README.md.",
            "material_missing_information": [],
            "constraints": list(OVERRIDES),
            "assumptions": [],
            "task_boundaries": ["Change only that file."],
            "acceptance_criteria": ["The link must resolve locally."],
        }
        guidance = {
            "version": "1",
            "technique": "zero_shot",
            "techniques": ["zero_shot"],
            "goal": advice["intent"],
            "overrides": list(OVERRIDES),
            "request_digest": "sha256:" + "a" * 64,
            "format_guidance": [
                "State the result directly and completely, without unrequested padding.",
            ],
            "sequencing_guidance": [
                "Complete the deliverable in a single pass and call out any blocking gap explicitly.",
            ],
            "guidance_digest": "sha256:" + "b" * 64,
        }
        return {
            "outcome": "draft",
            "fallback": False,
            "original": request,
            "advice": advice,
            "structured_guidance": guidance,
        }

    def test_selection_decisions_are_opt_in_and_conservative(self):
        clear = decide_selection(ORIGINAL)
        self.assertEqual(clear.action, "bypass")
        self.assertEqual(clear.reason, "clear_edit")
        self.assertEqual(clear.outcome_code, "bypass")
        self.assertFalse(clear.invokes_preparation)

        supplied = decide_selection(
            "I already supplied the answer: set the cache TTL to 120 in settings.py. "
            "Apply exactly that change.")
        self.assertEqual((supplied.action, supplied.reason), ("bypass", "already_supplied"))

        incidental = decide_selection(
            "Fix the broken link in the 'Prompting' section of help.md. "
            "Change only that link.")
        self.assertEqual((incidental.action, incidental.reason),
                         ("bypass", "incidental_mention"))

        skipped = decide_selection(
            "Skip prompt preparation for this edit: change the heading in README.md.")
        self.assertEqual((skipped.action, skipped.reason), ("bypass", "explicit_skip"))

        explicit = decide_selection(
            "Prepare this prompt before making any change: " + ORIGINAL)
        self.assertEqual((explicit.action, explicit.reason),
                         ("prepare", "explicit_prepare"))
        self.assertEqual(explicit.outcome_code, "attempted")
        self.assertTrue(explicit.invokes_preparation)

        # Semantic precedence: explicit skip wins even when preparation is also
        # requested or the task would otherwise be materially implicit.
        skip_wins = decide_selection(
            "Prepare this prompt, but skip preparation: change the heading in README.md.")
        self.assertEqual((skip_wins.action, skip_wins.reason),
                         ("bypass", "explicit_skip"))
        skip_over_material = decide_selection(
            "Skip preparation. Format the report using the supplied example.")
        self.assertEqual((skip_over_material.action, skip_over_material.reason),
                         ("bypass", "explicit_skip"))

        # Explicit preparation wins over routine bypass conditions.
        explicit_over_supplied = decide_selection(
            "Prepare this prompt. I already supplied the answer: set the cache TTL to 120.")
        self.assertEqual(
            (explicit_over_supplied.action, explicit_over_supplied.reason),
            ("prepare", "explicit_prepare"))
        explicit_over_incidental = decide_selection(
            "Prepare this prompt before editing the 'Prompting' section of help.md.")
        self.assertEqual(
            (explicit_over_incidental.action, explicit_over_incidental.reason),
            ("prepare", "explicit_prepare"))

        material = decide_selection(
            "Format the report using the supplied example. Change only report.md.")
        self.assertEqual((material.action, material.reason),
                         ("prepare", "material_implicit"))

        material_over_incidental = decide_selection(
            "Format the report using the supplied example; the word prompt appears only in the title.")
        self.assertEqual(
            (material_over_incidental.action, material_over_incidental.reason),
            ("prepare", "material_implicit"))

        dependency = decide_selection(
            "Plan the dependent parts in dependency order. Change only plan.md.")
        self.assertEqual((dependency.action, dependency.reason),
                         ("prepare", "material_implicit"))

        for kwargs in ({"available": False}, {"denied": True}):
            with self.subTest(kwargs=kwargs):
                decision = decide_selection(ORIGINAL, **kwargs)
                self.assertEqual(decision.action, "bypass")
                self.assertFalse(decision.available)
                self.assertFalse(decision.invokes_preparation)
                self.assertFalse(should_prepare(ORIGINAL, **kwargs))
                explicit_blocked = decide_selection(
                    "Prepare this prompt before making any change: " + ORIGINAL,
                    **kwargs)
                self.assertEqual(explicit_blocked.action, "bypass")
                self.assertFalse(explicit_blocked.invokes_preparation)
                self.assertFalse(should_prepare(
                    "Prepare this prompt before making any change: " + ORIGINAL,
                    **kwargs))
        self.assertTrue(should_prepare(
            "Prepare this prompt before making any change: " + ORIGINAL))

    def test_task_separation_preserves_exact_text_boundaries_requirements_and_overrides(self):
        overrides = ["Use relative links.", "Only edit README.md."]
        text = ORIGINAL + " The heading must stay unchanged."
        value = {
            "id": "separation-r1",
            "user_text": text,
            "project_overrides": overrides,
            "orchestration_instructions": "Route this through the parent.",
            "system_instructions": ["Keep orchestration text separate."],
        }
        separated = separate_task(value)
        self.assertEqual(separated.original, {
            "id": "separation-r1",
            "user_text": text,
            "project_overrides": overrides,
        })
        self.assertEqual(separated.request(), separated.original)
        self.assertIn("Change only that file.", separated.task_boundaries)
        self.assertIn("Only edit README.md.", separated.task_boundaries)
        self.assertIn("The link must resolve locally.", separated.mandatory_requirements)
        self.assertIn("The heading must stay unchanged.",
                      separated.mandatory_requirements)
        self.assertEqual(
            separated.orchestration_instructions,
            ("Route this through the parent.", "Keep orchestration text separate."),
        )
        self.assertNotIn("orchestration_instructions", separated.original)
        self.assertNotIn("system_instructions", separated.original)

        explicit = separate_task(
            {"id": "separation-r2", "user_text": ORIGINAL,
             "project_overrides": list(OVERRIDES)},
            orchestration_instructions="Explicit orchestration",
        )
        self.assertEqual(explicit.orchestration_instructions,
                         ("Explicit orchestration",))
        with self.assertRaises(ValueError):
            validate_task_request(value)
        with self.assertRaises(ValueError):
            separate_task({
                "id": "separation-r3", "user_text": ORIGINAL,
                "project_overrides": list(OVERRIDES),
                "orchestration_instructions": {"nested": "invalid"},
            })

    def test_redacted_outcome_taxonomy_separates_exhausted_review_and_service_failure(self):
        self.assertEqual(OUTCOME_CODES, (
            "bypass", "attempted", "clarification", "withheld",
            "legacy response", "fallback", "applied", "interrupted",
        ))
        prepared = self.prepared_result()
        request = prepared["original"]

        self.assertEqual(classify_outcome(None).to_dict(), {"code": "bypass"})
        self.assertEqual(
            classify_outcome({"action": "bypass", "selection": "bypass"}).to_dict(),
            {"code": "bypass"})
        self.assertEqual(classify_outcome(prepared).to_dict(), {"code": "attempted"})
        self.assertEqual(
            classify_outcome(prepared, application_verified=True).to_dict(),
            {"code": "applied"})

        expanded = deepcopy(prepared)
        expanded["advice"]["task_boundaries"].append(
            "You may also update CHANGELOG.md.")
        self.assertEqual(
            classify_outcome(expanded, application_verified=True).to_dict(),
            {"code": "withheld"})

        wrong_overrides = deepcopy(prepared)
        wrong_overrides["structured_guidance"]["overrides"] = []
        self.assertEqual(
            classify_outcome(wrong_overrides, application_verified=True).to_dict(),
            {"code": "withheld"})

        legacy = deepcopy(prepared)
        legacy.pop("structured_guidance")
        self.assertEqual(classify_outcome(legacy).to_dict(),
                         {"code": "legacy response"})
        self.assertEqual(classify_outcome({"outcome": "legacy"}).to_dict(),
                         {"code": "legacy response"})
        self.assertEqual(classify_outcome({"outcome": "clarify"}).to_dict(),
                         {"code": "clarification"})
        for outcome in ("cancelled", "reconcile", "interrupted"):
            self.assertEqual(classify_outcome({"outcome": outcome}).to_dict(),
                             {"code": "interrupted"})
        self.assertEqual(classify_outcome({"outcome": "rejected"}).to_dict(),
                         {"code": "withheld"})
        self.assertEqual(classify_outcome({"outcome": "withheld"}).to_dict(),
                         {"code": "withheld"})
        self.assertEqual(
            classify_outcome({
                "outcome": "fallback-original", "fallback": True,
                "reason": "ungrounded or expanded task_boundaries SECRET_TEXT",
            }).to_dict(), {"code": "withheld"})

        exhausted = classify_outcome(failure_kind="exhausted_review")
        self.assertEqual(exhausted.to_dict(),
                         {"code": "withheld", "failure_kind": "exhausted_review"})
        self.assertEqual(
            classify_outcome({
                "outcome": "fallback-original", "fallback": True,
                "reason": "exhausted review reached its bound SECRET_TEXT",
            }).to_dict(),
            {"code": "withheld", "failure_kind": "exhausted_review"})
        service = classify_outcome(failure_kind="service_failure")
        self.assertEqual(service.to_dict(),
                         {"code": "fallback", "failure_kind": "service_failure"})
        self.assertEqual(
            classify_outcome({
                "outcome": "fallback-original", "fallback": True,
                "reason": "preparation executable failed: timed out SECRET_PATH",
            }).to_dict(),
            {"code": "fallback", "failure_kind": "service_failure"})
        self.assertEqual(
            classify_outcome({
                "outcome": "fallback-original", "fallback": True,
                "reason": "invalid guidance SECRET_GUIDANCE",
            }).to_dict(), {"code": "withheld"})
        with self.assertRaises(ValueError):
            classify_outcome(failure_kind="unknown")

        log = RedactedOutcomeLog()
        records = [
            log.record(None),
            log.record(prepared),
            log.record({"outcome": "clarify"}),
            log.record({"outcome": "rejected"}),
            log.record(legacy),
            log.record(failure_kind="service_failure"),
            log.record(prepared, application_verified=True),
            log.record({"outcome": "cancelled"}),
        ]
        for record in records:
            self.assertLessEqual(set(record.to_dict()), {"code", "failure_kind"})
        snapshot = log.snapshot()
        self.assertIs(snapshot["redacted"], True)
        self.assertEqual(set(snapshot["codes"]), set(OUTCOME_CODES))
        self.assertEqual(set(snapshot["failures"]), {"service_failure"})
        serialized = json.dumps(snapshot, sort_keys=True)
        for secret in ("SECRET", request["id"], request["user_text"], OVERRIDES[0]):
            self.assertNotIn(secret, serialized)

    def test_advice_violations_and_handoff_preserve_scope_guidance_and_permissions(self):
        prepared = self.prepared_result("handoff-r1")
        request = prepared["original"]

        dropped = deepcopy(prepared["advice"])
        dropped["constraints"] = []
        self.assertIn("dropped project override", advice_violations(request, dropped))

        expanded = deepcopy(prepared["advice"])
        expanded["task_boundaries"].append("You may also update CHANGELOG.md.")
        self.assertIn("ungrounded or expanded task_boundaries",
                      advice_violations(request, expanded))

        weakened = deepcopy(prepared["advice"])
        weakened["acceptance_criteria"] = []
        self.assertIn("weakened or dropped acceptance criterion",
                      advice_violations(request, weakened))

        self.assertEqual(advice_violations(request, prepared["advice"]), [])

        permissions = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
        ]
        handoff = build_handoff(request, prepared, permissions=permissions)
        self.assertEqual(handoff["original"], request)
        self.assertEqual(handoff["scope"], {
            "task_boundaries": ["Change only that file."],
            "acceptance_criteria": ["The link must resolve locally."],
            "constraints": list(OVERRIDES),
        })
        self.assertEqual(handoff["format_guidance"],
                         prepared["structured_guidance"]["format_guidance"])
        self.assertEqual(handoff["sequencing_guidance"],
                         prepared["structured_guidance"]["sequencing_guidance"])
        self.assertEqual(handoff["permissions"], permissions)
        handoff["permissions"][1]["effect"] = "deny"
        handoff["original"]["user_text"] = "changed"
        self.assertEqual(permissions[1]["effect"], "allow")
        self.assertEqual(request["user_text"], ORIGINAL)

        fallback = deepcopy(prepared)
        fallback["outcome"] = "fallback-original"
        fallback["fallback"] = True
        with self.assertRaises(ValueError):
            build_handoff(request, fallback, permissions=permissions)
        clarify = deepcopy(prepared)
        clarify["outcome"] = "clarify"
        with self.assertRaises(ValueError):
            build_handoff(request, clarify, permissions=permissions)
        missing_guidance = deepcopy(prepared)
        missing_guidance.pop("structured_guidance")
        with self.assertRaises(ValueError):
            build_handoff(request, missing_guidance, permissions=permissions)

    def test_handoff_ledger_prepares_dispatches_and_accepts_once(self):
        prepared = self.prepared_result("ledger-r1")
        request = prepared["original"]
        permissions = [{"action": "read", "resource": "*", "effect": "allow"}]
        ledger = SelectionHandoff(permissions=permissions)
        prepare_calls = []
        child_calls = []

        def prepare_once(value):
            prepare_calls.append(deepcopy(value))
            return prepared

        first = ledger.prepare(request, prepare_once)
        self.assertIs(first["duplicate"], False)
        self.assertEqual(first["outcome"], {"code": "attempted"})
        self.assertEqual(prepare_calls, [request])
        self.assertEqual(first["handoff"]["permissions"], permissions)
        self.assertEqual(first["handoff"]["format_guidance"],
                         prepared["structured_guidance"]["format_guidance"])
        self.assertEqual(first["handoff"]["sequencing_guidance"],
                         prepared["structured_guidance"]["sequencing_guidance"])

        duplicate = ledger.prepare(request, prepare_once)
        self.assertIs(duplicate["duplicate"], True)
        self.assertEqual(prepare_calls, [request])
        self.assertEqual(duplicate["outcome"], {"code": "attempted"})
        self.assertEqual(duplicate["handoff"], first["handoff"])

        dispatched = ledger.dispatch(
            request, lambda handoff: child_calls.append(deepcopy(handoff)) or {
                "result": "child complete"})
        self.assertIs(dispatched["duplicate"], False)
        self.assertEqual(dispatched["child"], {"result": "child complete"})
        self.assertEqual(len(child_calls), 1)
        self.assertEqual(child_calls[0], first["handoff"])

        repeated = ledger.dispatch(
            request, lambda handoff: child_calls.append(handoff) or {})
        self.assertIs(repeated["duplicate"], True)
        self.assertEqual(len(child_calls), 1)
        self.assertEqual(repeated["child"], {"result": "child complete"})

        resumed = ledger.resume(request)
        self.assertEqual(resumed["outcome"], {"code": "attempted"})
        self.assertIs(resumed["dispatched"], True)
        self.assertIs(resumed["accepted"], False)
        self.assertEqual(resumed["handoff"], first["handoff"])
        accepted = ledger.accept(request)
        self.assertIs(accepted["accepted"], True)
        self.assertEqual(accepted["child"], {"result": "child complete"})
        self.assertEqual(accepted["outcome"], {"code": "attempted"})

        uncertain_prepared = self.prepared_result("ledger-uncertain-r1")
        uncertain_request = uncertain_prepared["original"]
        uncertain_calls = []
        ledger.prepare(uncertain_request, lambda value: uncertain_prepared)
        with self.assertRaises(ValueError):
            ledger.dispatch(
                uncertain_request,
                lambda handoff: uncertain_calls.append(deepcopy(handoff)))
        self.assertEqual(len(uncertain_calls), 1)
        with self.assertRaises(ValueError):
            ledger.dispatch(
                uncertain_request,
                lambda handoff: uncertain_calls.append(deepcopy(handoff)) or {
                    "result": "must not dispatch"})
        self.assertEqual(len(uncertain_calls), 1)
        with self.assertRaises(ValueError):
            ledger.accept(uncertain_request)
        uncertain_resumed = ledger.resume(uncertain_request)
        self.assertIs(uncertain_resumed["dispatched"], True)
        self.assertIsNone(uncertain_resumed["child"])
        self.assertIs(uncertain_resumed["accepted"], False)

        raised_prepared = self.prepared_result("ledger-raised-r1")
        raised_request = raised_prepared["original"]
        raised_calls = []

        def raise_dispatch(handoff):
            raised_calls.append(deepcopy(handoff))
            raise RuntimeError("child outcome uncertain")

        ledger.prepare(raised_request, lambda value: raised_prepared)
        with self.assertRaises(RuntimeError):
            ledger.dispatch(raised_request, raise_dispatch)
        self.assertEqual(len(raised_calls), 1)
        with self.assertRaises(ValueError):
            ledger.dispatch(
                raised_request,
                lambda handoff: raised_calls.append(deepcopy(handoff)) or {
                    "result": "must not dispatch"})
        self.assertEqual(len(raised_calls), 1)
        with self.assertRaises(ValueError):
            ledger.accept(raised_request)
        raised_resumed = ledger.resume(raised_request)
        self.assertIs(raised_resumed["dispatched"], True)
        self.assertIsNone(raised_resumed["child"])
        self.assertIs(raised_resumed["accepted"], False)

        changed = dict(request)
        changed["user_text"] = ORIGINAL + " Changed revision text."
        with self.assertRaises(ValueError):
            ledger.prepare(changed, prepare_once)
        with self.assertRaises(ValueError):
            ledger.resume(changed)

        fallback_prepared = deepcopy(prepared)
        fallback_prepared["outcome"] = "fallback-original"
        fallback_prepared["fallback"] = True
        other = request_for("ledger-r2")
        fallback = ledger.prepare(other, lambda value: fallback_prepared)
        self.assertEqual(fallback["outcome"], {
            "code": "fallback", "failure_kind": "service_failure"})
        self.assertIsNone(fallback["handoff"])
        with self.assertRaises(ValueError):
            ledger.dispatch(other, lambda handoff: None)

    def test_durable_handoff_ledger_survives_restart_without_replay(self):
        prepared = self.prepared_result("durable-r1")
        request = prepared["original"]
        permissions = [{"action": "read", "resource": "*", "effect": "allow"}]
        state_dir = self.root / "handoff-state"
        ledger = SelectionHandoff(permissions=permissions, state_dir=state_dir)
        prepare_calls = []
        first = ledger.prepare(
            request,
            lambda value: prepare_calls.append(deepcopy(value)) or prepared,
        )
        self.assertIs(first["duplicate"], False)
        self.assertEqual(prepare_calls, [request])
        self.assertEqual(first["outcome"], {"code": "attempted"})
        self.assertEqual(first["handoff"]["original"], request)
        self.assertEqual(
            first["handoff"]["scope"]["task_boundaries"],
            ["Change only that file."],
        )
        self.assertEqual(
            first["handoff"]["format_guidance"],
            prepared["structured_guidance"]["format_guidance"],
        )
        self.assertEqual(
            first["handoff"]["sequencing_guidance"],
            prepared["structured_guidance"]["sequencing_guidance"],
        )
        self.assertEqual(first["handoff"]["permissions"], permissions)
        files = list(state_dir.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertNotIn("durable-r1", files[0].name)

        restarted = SelectionHandoff(permissions=permissions, state_dir=state_dir)
        duplicate = restarted.prepare(
            request,
            lambda value: prepare_calls.append(deepcopy(value)) or prepared,
        )
        self.assertIs(duplicate["duplicate"], True)
        self.assertEqual(prepare_calls, [request])
        self.assertEqual(duplicate["handoff"], first["handoff"])
        resumed = restarted.resume(request)
        self.assertIs(resumed["dispatched"], False)
        self.assertIs(resumed["accepted"], False)
        self.assertEqual(resumed["outcome"], {"code": "attempted"})

        child_calls = []
        dispatched = restarted.dispatch(
            request,
            lambda handoff: child_calls.append(deepcopy(handoff)) or {
                "result": "child complete"},
        )
        self.assertIs(dispatched["duplicate"], False)
        self.assertEqual(len(child_calls), 1)
        self.assertEqual(child_calls[0], first["handoff"])

        second_restart = SelectionHandoff(permissions=permissions, state_dir=state_dir)
        repeated = second_restart.dispatch(
            request,
            lambda handoff: child_calls.append(handoff) or {
                "result": "must not run"},
        )
        self.assertIs(repeated["duplicate"], True)
        self.assertEqual(len(child_calls), 1)
        self.assertEqual(repeated["child"], {"result": "child complete"})
        accepted = second_restart.accept(request)
        self.assertIs(accepted["accepted"], True)
        self.assertEqual(accepted["child"], {"result": "child complete"})
        self.assertEqual(accepted["outcome"], {"code": "attempted"})

        third_restart = SelectionHandoff(permissions=permissions, state_dir=state_dir)
        resumed_after = third_restart.resume(request)
        self.assertIs(resumed_after["dispatched"], True)
        self.assertIs(resumed_after["accepted"], True)
        self.assertEqual(resumed_after["child"], {"result": "child complete"})
        self.assertEqual(resumed_after["handoff"], first["handoff"])

        uncertain_prepared = self.prepared_result("durable-uncertain-r1")
        uncertain_request = uncertain_prepared["original"]
        uncertain_calls = []
        uncertain_ledger = SelectionHandoff(
            permissions=permissions, state_dir=state_dir)
        uncertain_ledger.prepare(
            uncertain_request, lambda value: uncertain_prepared)
        with self.assertRaises(ValueError):
            uncertain_ledger.dispatch(
                uncertain_request,
                lambda handoff: uncertain_calls.append(deepcopy(handoff)),
            )
        self.assertEqual(len(uncertain_calls), 1)
        uncertain_restart = SelectionHandoff(
            permissions=permissions, state_dir=state_dir)
        with self.assertRaises(ValueError):
            uncertain_restart.dispatch(
                uncertain_request,
                lambda handoff: uncertain_calls.append(handoff) or {
                    "result": "must not run"},
            )
        self.assertEqual(len(uncertain_calls), 1)
        uncertain_resume = SelectionHandoff(
            permissions=permissions, state_dir=state_dir).resume(uncertain_request)
        self.assertIs(uncertain_resume["dispatched"], True)
        self.assertIsNone(uncertain_resume["child"])
        self.assertIs(uncertain_resume["accepted"], False)
        with self.assertRaises(ValueError):
            SelectionHandoff(
                permissions=permissions, state_dir=state_dir).accept(uncertain_request)

        changed = dict(request)
        changed["user_text"] = ORIGINAL + " Changed durable revision."
        with self.assertRaises(ValueError):
            SelectionHandoff(
                permissions=permissions, state_dir=state_dir).prepare(
                    changed, lambda value: prepared)
        with self.assertRaises(ValueError):
            SelectionHandoff(
                permissions=permissions, state_dir=state_dir).resume(changed)

        corrupted = self.root / "corrupt-state"
        corrupt_ledger = SelectionHandoff(permissions=permissions, state_dir=corrupted)
        corrupt_prepared = self.prepared_result("durable-corrupt-r1")
        corrupt_request = corrupt_prepared["original"]
        corrupt_ledger.prepare(corrupt_request, lambda value: corrupt_prepared)
        next(corrupted.glob("*.json")).write_text('{"id":', encoding="utf-8")
        with self.assertRaises(ValueError):
            SelectionHandoff(
                permissions=permissions, state_dir=corrupted).resume(corrupt_request)
        with self.assertRaises(ValueError):
            SelectionHandoff(permissions=permissions, state_dir="relative/state")

    def test_opt_in_lead_guidance_covers_observed_implicit_drift_and_skip_wins(self):
        base = {
            "default_agent": "orchestrator",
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
            "plugins": [{"package": "./plugins/local-routing"}],
            "permissions": [
                {"action": "read", "resource": "*", "effect": "allow"},
            ],
            "agents": {
                "orchestrator": {
                    "mode": "primary",
                    "system": "custom lead instructions",
                },
                "custom": {
                    "mode": "subagent",
                    "model": "local-gateway/custom",
                    "system": "custom worker instructions",
                },
            },
            "instructions": ["./sprint-instructions.md"],
        }
        original = deepcopy(base)
        activation = selection_activation(
            base,
            graph_python=sys.executable,
            state_dir=self.root / "state",
            bridge=BRIDGE,
            plugin=PLUGIN,
        )
        self.assertEqual(base, original)
        self.assertEqual(activation.baseline, original)
        system = activation.config["agents"]["orchestrator"]["system"]
        self.assertEqual(
            system,
            "custom lead instructions\n\n" + LEAD_SELECTION_MARKER + "\n"
            + LEAD_SELECTION_GUIDANCE,
        )
        lower = LEAD_SELECTION_GUIDANCE.lower()
        for phrase in (
            "prompt preparation is optional",
            "without another request or separate inference step",
            "preparation would materially help a complex request",
            "dependent parts in dependency order",
            "formatting a report using a supplied example",
            "bypass clear edits or direct requests",
            "answer or plan is already supplied",
            "incidental mentions of prompting",
            "skip preparation always wins",
            "unavailable, denied or not offered",
            "without retry, alternate route or permission escalation",
            "never call prepare_prompt automatically",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, lower)
        self.assertLess(len(LEAD_SELECTION_GUIDANCE), 1400)
        self.assertEqual(activation.config["agents"]["custom"],
                         original["agents"]["custom"])
        self.assertEqual(activation.config["instructions"],
                         original["instructions"])
        self.assertEqual(activation.metadata["lead_agent"], "orchestrator")

        # Offline policy and injected guidance agree on the observed drift cases.
        for text in (
            "Plan the dependent parts in dependency order",
            "Format the report using the supplied example",
        ):
            with self.subTest(text=text):
                decision = decide_selection(text)
                self.assertEqual((decision.action, decision.reason),
                                 ("prepare", "material_implicit"))
        self.assertEqual(
            decide_selection(
                "Skip preparation. Format the report using the supplied example."
            ).reason,
            "explicit_skip",
        )
        self.assertEqual(decide_selection(ORIGINAL).reason, "clear_edit")

        # Disable is exact both with and without the saved baseline.
        self.assertEqual(disable_selection(activation.config), original)
        self.assertEqual(
            disable_selection(activation.config, baseline=activation.baseline),
            original,
        )

        # A custom default lead is targeted while other agents stay untouched.
        custom_lead = deepcopy(base)
        custom_lead["default_agent"] = "lead"
        custom_lead["agents"]["lead"] = {
            "mode": "primary",
            "system": "custom alternate lead",
        }
        custom_original = deepcopy(custom_lead)
        custom_activation = selection_activation(
            custom_lead,
            graph_python=sys.executable,
            state_dir=self.root / "state",
            bridge=BRIDGE,
            plugin=PLUGIN,
        )
        self.assertEqual(custom_lead, custom_original)
        self.assertEqual(custom_activation.metadata["lead_agent"], "lead")
        self.assertEqual(
            custom_activation.config["agents"]["lead"]["system"],
            "custom alternate lead\n\n" + LEAD_SELECTION_MARKER + "\n"
            + LEAD_SELECTION_GUIDANCE,
        )
        self.assertEqual(
            custom_activation.config["agents"]["orchestrator"],
            custom_original["agents"]["orchestrator"],
        )
        self.assertEqual(
            disable_selection(custom_activation.config), custom_original)

        # Activation never silently proceeds without a lead configuration.
        no_lead = deepcopy(base)
        no_lead.pop("agents")
        no_lead.pop("default_agent")
        with self.assertRaises(ValueError):
            selection_activation(
                no_lead,
                graph_python=sys.executable,
                state_dir=self.root / "state",
                bridge=BRIDGE,
                plugin=PLUGIN,
            )
        self.assertEqual(no_lead, {k: v for k, v in base.items()
                                   if k not in ("agents", "default_agent")})

    def test_activation_and_rollback_preserve_unrelated_settings_and_credentials(self):
        base = {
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
                {"action": "read", "resource": "*", "effect": "allow"},
            ],
            "agents": {
                "orchestrator": {"mode": "primary", "system": "custom lead"},
                "custom": {"mode": "subagent", "model": "local-gateway/custom"},
            },
            "instructions": ["./sprint-instructions.md"],
        }
        original = deepcopy(base)
        activation = selection_activation(
            base,
            graph_python=sys.executable,
            state_dir=self.root / "state",
            bridge=BRIDGE,
            plugin=PLUGIN,
        )
        self.assertEqual(base, original)
        self.assertEqual(activation.baseline, original)
        self.assertIs(activation.metadata["opt_in"], True)
        self.assertEqual(activation.metadata["provider"], "local-gateway")
        self.assertEqual(activation.metadata["credential_env"], "OPENCODE_GATEWAY_KEY")
        self.assertEqual(activation.metadata["lead_agent"], "orchestrator")
        self.assertIs(activation.metadata["lead_guidance_injected"], True)
        self.assertFalse(is_selection_active(base))
        self.assertTrue(is_selection_active(activation.config))
        for key in original:
            if key not in ("plugins", "agents"):
                self.assertEqual(activation.config[key], original[key])
        lead_system = activation.config["agents"]["orchestrator"]["system"]
        self.assertEqual(
            lead_system,
            "custom lead\n\n" + LEAD_SELECTION_MARKER + "\n"
            + LEAD_SELECTION_GUIDANCE,
        )
        self.assertEqual(activation.config["agents"]["orchestrator"]["mode"],
                         "primary")
        self.assertEqual(activation.config["agents"]["custom"],
                         original["agents"]["custom"])
        self.assertEqual(activation.config["instructions"],
                         original["instructions"])
        plugins = activation.config["plugins"]
        self.assertEqual(plugins[:-1], original["plugins"])
        entry = plugins[-1]
        self.assertEqual(entry["package"], str(PLUGIN))
        self.assertEqual(entry["options"], {
            "executable": str(Path(sys.executable)),
            "arguments": ["-I", str(BRIDGE)],
            "stateDir": str(self.root / "state"),
            "timeoutMs": 120_000,
        })

        activated = activate_selection(
            base, graph_python=sys.executable,
            state_dir=self.root / "state", bridge=BRIDGE, plugin=PLUGIN)
        self.assertEqual(activated, activation.config)
        self.assertEqual(base, original)

        self.assertEqual(disable_selection(activation.config), original)
        self.assertEqual(
            disable_selection(activation.config, baseline=activation.baseline),
            original)
        rolled_back = rollback_selection(
            activation.config, activation.baseline,
            run_ordinary=lambda config: (
                not is_selection_active(config) and config == original))
        self.assertEqual(rolled_back["config"], original)
        self.assertIs(rolled_back["candidate_absent"], True)
        self.assertIs(rolled_back["preserved_settings"], True)
        self.assertIs(rolled_back["custom_choices_preserved"], True)
        self.assertIs(rolled_back["original_permissions_preserved"], True)
        self.assertIs(rolled_back["ordinary_execution_verified"], True)
        unverified = rollback_selection(activation.config, activation.baseline)
        self.assertIs(unverified["ordinary_execution_verified"], False)

        drifted = deepcopy(activation.config)
        drifted["permissions"] = []
        with self.assertRaises(ValueError):
            disable_selection(drifted, baseline=activation.baseline)

        no_plugins = deepcopy(original)
        no_plugins.pop("plugins")
        absent_activation = selection_activation(
            no_plugins, graph_python=sys.executable,
            state_dir=self.root / "state", bridge=BRIDGE, plugin=PLUGIN)
        self.assertNotIn("plugins", absent_activation.baseline)
        self.assertEqual(
            disable_selection(absent_activation.config,
                              baseline=absent_activation.baseline),
            no_plugins)
        no_system = deepcopy(original)
        no_system["agents"]["orchestrator"].pop("system")
        no_system_activation = selection_activation(
            no_system, graph_python=sys.executable,
            state_dir=self.root / "state", bridge=BRIDGE, plugin=PLUGIN)
        self.assertEqual(
            no_system_activation.config["agents"]["orchestrator"]["system"],
            LEAD_SELECTION_MARKER + "\n" + LEAD_SELECTION_GUIDANCE)
        self.assertEqual(
            disable_selection(no_system_activation.config), no_system)
        with self.assertRaises(ValueError):
            selection_activation(
                activation.config, graph_python=sys.executable,
                state_dir=self.root / "state", bridge=BRIDGE, plugin=PLUGIN)
        with self.assertRaises(ValueError):
            selection_activation(
                base, graph_python="python3", state_dir=self.root / "state")

        self.assertEqual(
            validate_scoped_gateway(base, credential_env="OPENCODE_GATEWAY_KEY"),
            "local-gateway")
        raw = deepcopy(base)
        raw["providers"]["local-gateway"]["settings"]["apiKey"] = "raw-secret-key"
        with self.assertRaises(ValueError) as caught:
            validate_scoped_gateway(raw)
        self.assertNotIn("raw-secret-key", str(caught.exception))
        wrong_ref = deepcopy(base)
        wrong_ref["providers"]["local-gateway"]["settings"]["apiKey"] = (
            "{env:OTHER_SCOPED_KEY}")
        with self.assertRaises(ValueError):
            validate_scoped_gateway(wrong_ref)
        bad_env_name = deepcopy(base)
        with self.assertRaises(ValueError):
            validate_scoped_gateway(bad_env_name, credential_env="lower-case")
        missing_provider = deepcopy(base)
        missing_provider.pop("providers")
        with self.assertRaises(ValueError):
            validate_scoped_gateway(missing_provider)


if __name__ == "__main__":
    unittest.main()
