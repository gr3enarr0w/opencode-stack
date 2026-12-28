import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from code_mode import (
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

ROOT = Path(__file__).resolve().parent


class CodeModeSurfaceTests(unittest.TestCase):
    def test_candidate_detection_is_conservative(self):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "codemode",
                    "description": "Run a program that calls tools.",
                    "parameters": {"properties": {"code": {"type": "string"}}},
                },
            },
            {
                "name": "run_script",
                "description": "Call tools from code in one request.",
                "parameters": {"properties": {"script": {"type": "string"}}},
            },
            {
                "name": "shell",
                "description": "Run code or commands in a shell.",
                "parameters": {"properties": {"command": {"type": "string"}}},
            },
            {
                "name": "read",
                "description": "Read a file.",
                "parameters": {"properties": {"path": {"type": "string"}}},
            },
        ]
        result = classify_code_mode_surface(tools)
        self.assertEqual(result["status"], "candidate")
        self.assertTrue(result["exposed"])
        self.assertEqual(
            [(item["name"], item["reason"]) for item in result["candidates"]],
            [("codemode", "tool-name"), ("run_script", "description-schema")],
        )
        self.assertEqual(result["tools"], ["codemode", "read", "run_script", "shell"])

    def test_shell_and_empty_surfaces_are_not_misclassified(self):
        for tools in ([], [
            {"name": "shell", "description": "Run code or commands.",
             "parameters": {"properties": {"command": {"type": "string"}}}},
            {"name": "execute", "description": "Execute a configured command.",
             "parameters": {"properties": {"command": {"type": "string"}}}},
        ]):
            with self.subTest(tools=tools):
                result = classify_code_mode_surface(tools)
                self.assertEqual(result["status"], "not_exposed")
                self.assertFalse(result["exposed"])
                self.assertEqual(result["candidates"], [])

    def test_execute_code_tool_is_a_candidate_but_command_execute_is_not(self):
        result = classify_code_mode_surface([
            {"name": "execute", "description": "Execute JavaScript code with access to tools.",
             "parameters": {"properties": {"code": {"type": "string"}}}},
        ])
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["candidates"], [{
            "name": "execute",
            "reason": "name-description-schema",
            "parameters": ["code"],
        }])
        command = classify_code_mode_surface([
            {"name": "execute", "description": "Execute a configured command.",
             "parameters": {"properties": {"command": {"type": "string"}}}},
        ])
        self.assertEqual(command["status"], "not_exposed")


class CandidateExecutionTests(unittest.TestCase):
    def test_code_call_arguments_use_schema_code_parameter_and_required_fields(self):
        spec = {
            "type": "object",
            "properties": {
                "script": {"type": "string"},
                "description": {"type": "string"},
                "language": {"type": "string", "enum": ["python", "typescript"]},
                "timeout": {"type": "integer"},
                "stream": {"type": "boolean"},
            },
            "required": ["script", "description", "language", "timeout", "stream"],
        }
        arguments = code_call_arguments(spec, "console.log('fixture')")
        self.assertEqual(arguments, {
            "script": "console.log('fixture')",
            "description": "",
            "language": "typescript",
            "timeout": 0,
            "stream": False,
        })
        self.assertEqual(
            code_call_arguments({"properties": {"code": {}}, "required": ["code"]}, "x"),
            {"code": "x"},
        )
        self.assertEqual(
            code_call_arguments({
                "properties": {"code": {}, "language": {"type": "string"}},
                "required": ["code", "language"],
            }, "x"),
            {"code": "x", "language": "javascript"},
        )
        for bad in ({}, {"properties": {"command": {}}}, {"properties": []}):
            with self.subTest(spec=bad):
                with self.assertRaises(ValueError):
                    code_call_arguments(bad, "x")
        with self.assertRaises(ValueError):
            code_call_arguments({"properties": {"code": {}}, "required": ["timeout"]}, "x")

    def test_parse_candidate_result_extracts_marker_payload_and_rejects_invalid(self):
        payload = {
            "outcomes": [{"key": "changed", "text": "src/example.py"}],
            "partial": "Completed: changed files: src/example.py. Skipped: none.",
        }
        text = "prefix\n" + CANDIDATE_RESULT_MARKER + json.dumps(payload) + "\nsuffix"
        self.assertEqual(parse_candidate_result(text), payload)
        self.assertEqual(parse_candidate_result([{"text": text}]), payload)
        self.assertEqual(parse_candidate_result(json.dumps({"output": text})), payload)
        for bad in ("no marker", CANDIDATE_RESULT_MARKER + "not-json",
                    CANDIDATE_RESULT_MARKER + "[1]"):
            with self.subTest(text=bad):
                with self.assertRaises(ValueError):
                    parse_candidate_result(bad)


class ProfileDiagnosticsTests(unittest.TestCase):
    def test_summarizes_native_controls_without_claiming_effective_permissions(self):
        config = {
            "permissions": [
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "shell", "resource": "*", "effect": "deny"},
            ],
            "agents": {"explore": {"permissions": [
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "read", "resource": "*.key", "effect": "deny"},
            ]}},
            "mcp": {"servers": {"docs": {
                "type": "remote", "url": "https://tools.example.org/mcp",
                "codemode": False,
            }}},
        }
        result = profile_diagnostics(config)
        self.assertTrue(result["read_only"])
        self.assertEqual(result["code_mode_status"], "declared_disabled")
        self.assertEqual(result["mcp_codemode"], {"docs": False})
        self.assertEqual(result["permissions"]["root_rule_count"], 2)
        self.assertEqual(result["permissions"]["root_actions"], ["read", "shell"])
        self.assertEqual(result["permissions"]["root_effects"], ["allow", "deny"])
        self.assertEqual(result["permissions"]["agent_rule_counts"], {"explore": 2})
        self.assertEqual(result["code_mode_declarations"], [{
            "path": "mcp.servers.docs.codemode",
            "value": False,
            "value_type": "bool",
        }])
        self.assertEqual(len(result["native_controls"]), 4)
        self.assertTrue(any("not a complete effective permission" in item
                            for item in result["unknowns"]))

    def test_enabled_disabled_and_undeclared_declarations_differ(self):
        enabled = profile_diagnostics({"mcp": {"servers": {"x": {"codemode": True}}}})
        self.assertEqual(enabled["code_mode_status"], "declared_enabled")
        undeclared = profile_diagnostics({"permissions": []})
        self.assertEqual(undeclared["code_mode_status"], "not_declared")
        self.assertEqual(undeclared["code_mode_declarations"], [])
        mixed = profile_diagnostics({"servers": [
            {"codemode": False}, {"codemode": "configured"},
        ]})
        self.assertEqual(mixed["code_mode_status"], "not_declared")
        self.assertEqual(mixed["code_mode_declarations"][1]["value"], "configured")
        with self.assertRaises(ValueError):
            profile_diagnostics([])

    def test_availability_combines_static_and_runtime_surfaces(self):
        static = profile_diagnostics({"permissions": []})
        candidate = classify_code_mode_surface([{
            "name": "codemode",
            "parameters": {"properties": {"code": {"type": "string"}}},
        }])
        absent = classify_code_mode_surface([
            {"name": "read", "parameters": {"properties": {"path": {"type": "string"}}}},
        ])
        result = availability_report(static, [candidate, absent])
        self.assertEqual(result["status"], "candidate_exposed")
        self.assertTrue(result["exposed"])
        self.assertEqual(result["observed_tools"], ["codemode", "read"])
        self.assertEqual(result["static_profile_status"], "not_declared")
        self.assertEqual(result["candidates"], [{
            "name": "codemode", "reason": "tool-name", "parameters": ["code"],
        }])
        self.assertTrue(any("not proof" in item for item in result["limits"]))
        none = availability_report(static, [absent])
        self.assertEqual(none["status"], "not_exposed")
        self.assertFalse(none["exposed"])


class PartialResultTests(unittest.TestCase):
    def test_partial_result_names_completed_work_and_skipped_checks(self):
        completed = ["changed files: src/example.py", "tests: FIXTURE_CHECK_PASSED"]
        skipped = [("denied.txt read", "permission denied"),
                   ("blocked shell check", "permission denied")]
        text = partial_result_text(completed, skipped)
        self.assertIn("Completed: changed files: src/example.py, tests: FIXTURE_CHECK_PASSED.", text)
        self.assertIn("Skipped: denied.txt read (permission denied), blocked shell check (permission denied).", text)
        self.assertTrue(validate_partial_result(text, completed, skipped))
        self.assertFalse(validate_partial_result(text, completed + ["missing work"], skipped))
        self.assertFalse(validate_partial_result(text, completed, skipped + [("another check", "denied")]))
        self.assertFalse(validate_partial_result("Done without sections", completed, skipped))

    def test_empty_completed_and_skipped_lists_are_explicit(self):
        text = partial_result_text([], [])
        self.assertEqual(text, "Completed: none. Skipped: none.")
        self.assertTrue(validate_partial_result(text, [], []))
        text = partial_result_text(["read changed.txt"], [("denied check", "not allowed")])
        self.assertTrue(validate_partial_result(text, ["read changed.txt"],
                                                [("denied check", "not allowed")]))
        with self.assertRaises(ValueError):
            partial_result_text(["done"], [("", "denied")])

    def test_partial_result_requires_each_skip_reason_and_exact_completed_item(self):
        skipped = [("first check", "permission denied"),
                   ("second check", "permission denied")]
        text = "Completed: changed files: a.py. Skipped: first check (permission denied), second check."
        self.assertFalse(validate_partial_result(text, ["changed files: a.py"], skipped))
        self.assertFalse(validate_partial_result(
            "Completed: changed files: a.py. Skipped: denied.txt read (unavailable).",
            ["changed files: a.py"],
            [("denied.txt read", "denied")],
        ))
        self.assertFalse(validate_partial_result(
            "Completed: changed files: a.py. Skipped: none.",
            ["changed"],
            [],
        ))
        generated = partial_result_text(["done"], iter(skipped))
        self.assertTrue(validate_partial_result(generated, ["done"], iter(skipped)))

    def test_denial_detection_matches_native_and_plain_messages(self):
        for value in ("permission.rejected", "Permission denied for shell",
                      "The action is not permitted", "access denied", ["permission.rejected"]):
            with self.subTest(value=value):
                self.assertTrue(is_denied(value))
        for value in ("completed successfully", "read changed.txt",
                      "read denied.txt content", None):
            with self.subTest(value=value):
                self.assertFalse(is_denied(value))


class RunComparisonTests(unittest.TestCase):
    def records(self):
        return [
            {
                "started_ns": 0,
                "ended_ns": 2_000_000,
                "output_text": "call",
                "output_args_text": '{"path":"a"}',
                "tool_results": [],
            },
            {
                "started_ns": 3_000_000,
                "ended_ns": 6_000_000,
                "output_text": "done",
                "output_args_text": "",
                "tool_results": ["read content", "permission.rejected denied.txt"],
            },
        ]

    def test_summarize_run_records_turns_latency_and_output_sizes(self):
        summary = summarize_run(
            "separate",
            self.records(),
            wall_latency_ms=12.5,
            final_output="Final answer",
            transcript_bytes=400,
            input_digest=digest_json({"prompt": "same", "files": {"a": "1"}}),
            policy_digest=digest_json({"permissions": ["read allow"]}),
        )
        self.assertEqual(summary["model_turns"], 2)
        self.assertEqual(summary["model_latency_ms"], 5.0)
        self.assertEqual(summary["wall_latency_ms"], 12.5)
        self.assertEqual(summary["final_output_bytes"], len(b"Final answer"))
        self.assertEqual(summary["model_output_bytes"],
                         len(b"call") + len(b'{"path":"a"}') + len(b"done"))
        self.assertEqual(summary["tool_output_bytes"],
                         len(b"read content") + len(b"permission.rejected denied.txt"))
        self.assertEqual(summary["observed_tool_results"], 2)
        self.assertEqual(summary["denied_tool_results"], 1)
        self.assertEqual(summary["transcript_bytes"], 400)
        with_invalid = summarize_run(
            "separate", self.records() + ["not a record"], wall_latency_ms=1,
            final_output="Final answer",
        )
        self.assertEqual(with_invalid["model_turns"], 2)

    def test_compare_requires_matching_inputs_and_policies(self):
        reference = summarize_run(
            "separate", self.records(), wall_latency_ms=25,
            final_output="Final answer", input_digest="input-a", policy_digest="policy-a",
        )
        candidate = summarize_run(
            "grouped", self.records()[:1], wall_latency_ms=10,
            final_output="Final answer", input_digest="input-a", policy_digest="policy-a",
        )
        result = compare_runs(reference, candidate)
        self.assertEqual(result["status"], "comparable")
        self.assertEqual(result["deltas"]["model_turns"], -1)
        self.assertEqual(result["deltas"]["wall_latency_ms"], -15.0)
        self.assertEqual(result["deltas"]["final_output_bytes"], 0)
        self.assertIn("model turns", result["summary"])
        self.assertIn("wall latency", result["summary"])
        self.assertIn("tool output", result["summary"])
        self.assertIn("Fixture timings", result["tradeoff"])
        for field, bad_value in (("input_digest", "input-b"), ("policy_digest", "policy-b")):
            changed = dict(candidate, **{field: bad_value})
            rejected = compare_runs(reference, changed)
            self.assertEqual(rejected["status"], "not_comparable")
            self.assertIn(field, rejected["reason"])
        missing = compare_runs(reference, {key: value for key, value in candidate.items()
                                          if key != "policy_digest"})
        self.assertEqual(missing["status"], "not_comparable")
        missing_metric = compare_runs(reference, {key: value for key, value in candidate.items()
                                                  if key != "model_turns"})
        self.assertEqual(missing_metric["status"], "not_comparable")
        self.assertIn("model_turns", missing_metric["reason"])
        invalid_metric = compare_runs(reference, dict(candidate, model_turns="2"))
        self.assertEqual(invalid_metric["status"], "not_comparable")
        self.assertIn("model_turns", invalid_metric["reason"])

    def test_candidate_script_payload_and_grouped_turns_compare_with_output_tradeoff(self):
        grouped = summarize_run(
            "grouped_native", self.records(), wall_latency_ms=20,
            final_output="Final answer", input_digest="input-a", policy_digest="policy-a",
        )
        candidate_records = [
            {
                "started_ns": 0,
                "ended_ns": 3_000_000,
                "output_text": "call",
                "output_args_text": '{"code":"' + ("x" * 300) + '"}',
                "tool_results": [],
            },
            {
                "started_ns": 4_000_000,
                "ended_ns": 6_000_000,
                "output_text": "done",
                "output_args_text": "",
                "tool_results": ["Completed: changed files: src/example.py. Skipped: denied.txt read (permission denied)."],
            },
        ]
        candidate = summarize_run(
            "code_mode_candidate", candidate_records, wall_latency_ms=14,
            final_output="Final answer", input_digest="input-a", policy_digest="policy-a",
        )
        result = compare_runs(grouped, candidate)
        self.assertEqual(result["status"], "comparable")
        self.assertEqual(result["deltas"]["model_turns"], 0)
        self.assertGreater(result["deltas"]["model_output_bytes"], 0)
        self.assertGreater(result["deltas"]["tool_output_bytes"], 0)
        self.assertIn("model output", result["summary"])

    def test_cli_profile_and_compare_exit_statuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            config.write_text(json.dumps({
                "permissions": [{"action": "read", "resource": "*", "effect": "allow"}],
                "mcp": {"servers": {"docs": {"codemode": False}}},
            }))
            command = [sys.executable, "-B", str(ROOT / "code_mode.py")]
            profile = subprocess.run(command + ["profile", str(config)],
                                     capture_output=True, text=True, timeout=15)
            self.assertEqual(profile.returncode, 0, profile.stderr)
            summary = json.loads(profile.stdout)
            self.assertEqual(summary["code_mode_status"], "declared_disabled")
            self.assertTrue(summary["read_only"])
            reference = summarize_run(
                "separate", self.records(), wall_latency_ms=20, final_output="done",
                input_digest="i", policy_digest="p",
            )
            candidate = summarize_run(
                "grouped", self.records()[:1], wall_latency_ms=10, final_output="done",
                input_digest="i", policy_digest="p",
            )
            left, right, mismatch = root / "left.json", root / "right.json", root / "bad.json"
            left.write_text(json.dumps(reference))
            right.write_text(json.dumps(candidate))
            mismatch.write_text(json.dumps(dict(candidate, input_digest="other")))
            matched = subprocess.run(command + ["compare", str(left), str(right)],
                                     capture_output=True, text=True, timeout=15)
            self.assertEqual(matched.returncode, 0, matched.stderr)
            self.assertEqual(json.loads(matched.stdout)["status"], "comparable")
            rejected = subprocess.run(command + ["compare", str(left), str(mismatch)],
                                      capture_output=True, text=True, timeout=15)
            self.assertEqual(rejected.returncode, 1)
            self.assertEqual(json.loads(rejected.stdout)["status"], "not_comparable")
            invalid = root / "invalid.json"
            invalid.write_text("{")
            error = subprocess.run(command + ["profile", str(invalid)],
                                   capture_output=True, text=True, timeout=15)
            self.assertEqual(error.returncode, 2)
            self.assertIn("code_mode:", error.stderr)


if __name__ == "__main__":
    unittest.main()
