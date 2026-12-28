import copy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from context_usage import (
    aggregate_usage,
    audit_sampling,
    budget_status,
    capacity_status,
    dispatch_decision,
    latest_compaction,
    main,
    parse_model_ref,
    recap,
    reference,
    token_usage_from_events,
    token_usage_from_messages,
    usage_summary,
)

CONFIG = {
    "default_agent": "orchestrator",
    "model": "local-gateway/auto",
    "agents": {
        "orchestrator": {"mode": "primary"},
        "general": {"model": "local-gateway/auto#high"},
        "bounded": {"model": "local-gateway/bounded"},
    },
    "providers": {
        "local-gateway": {
            "models": {
                "auto": {
                    "name": "Auto",
                    "limit": {"context": 65536, "output": 8192},
                    "variants": [
                        {"id": "low", "body": {"reasoning_effort": "low"}},
                        {"id": "high", "body": {"reasoning_effort": "high"}},
                        {"id": "thinking", "body": {"thinking": {"type": "enabled"},
                                                    "allowed_openai_params": ["thinking"]}},
                    ],
                },
                "bounded": {
                    "name": "Bounded",
                    "limit": {"context": 100000, "input": 80000, "output": 12000},
                    "variants": [{"id": "off", "body": {"thinking": {"type": "disabled"}}}],
                },
                "missing": {"name": "Missing"},
            }
        }
    },
    "compaction": {"auto": True, "buffer": "20%", "keep": {"tokens": 12000}, "prune": False},
}


class CapacityTests(unittest.TestCase):
    def test_default_agent_capacity_and_explicit_unknown(self):
        report = capacity_status(CONFIG, used_tokens=1000)
        self.assertEqual(report["active_agent"], "orchestrator")
        self.assertTrue(report["agent_configured"])
        self.assertEqual(report["model_ref"], "local-gateway/auto")
        self.assertEqual(report["limits"], {"context": 65536, "input": None, "output": 8192})
        self.assertEqual(report["used_tokens"], 1000)
        self.assertEqual(report["remaining_tokens"], 64536)
        self.assertEqual(report["over_limit_tokens"], 0)
        self.assertAlmostEqual(report["usage_percent"], 1000 * 100 / 65536)
        self.assertIn("input_limit", report["missing"])
        self.assertEqual(report["compaction_config"], {
            "auto": True, "buffer": "20%", "keep_tokens": 12000, "prune": False,
        })

    def test_agent_model_override_and_variant_resolution(self):
        report = capacity_status(CONFIG, agent="general", used_tokens=70000)
        self.assertEqual(report["active_agent"], "general")
        self.assertEqual(report["model_ref"], "local-gateway/auto#high")
        self.assertEqual(report["variant"], "high")
        self.assertTrue(report["variant_supported"])
        self.assertEqual(report["variant_body"], {"reasoning_effort": "high"})
        self.assertTrue(report["agent_model_override"])
        self.assertEqual(report["remaining_tokens"], 0)
        self.assertEqual(report["over_limit_tokens"], 4464)
        self.assertGreater(report["usage_percent"], 100)

    def test_explicit_model_overrides_agent_and_unknown_stays_null(self):
        report = capacity_status(CONFIG, agent="general", model="local-gateway/bounded",
                                 used_tokens=None)
        self.assertEqual(report["model_ref"], "local-gateway/bounded")
        self.assertFalse(report["agent_model_override"])
        self.assertEqual(report["limits"], {"context": 100000, "input": 80000, "output": 12000})
        self.assertIsNone(report["used_tokens"])
        self.assertIsNone(report["remaining_tokens"])
        self.assertIsNone(report["usage_percent"])
        self.assertIn("used_tokens", report["missing"])
        self.assertEqual(report["variant"], None)
        self.assertIsNone(report["variant_supported"])

    def test_missing_model_and_unsupported_variant(self):
        missing = capacity_status(CONFIG, model="local-gateway/nope")
        self.assertFalse(missing["model_configured"])
        self.assertEqual(missing["limits"], {"context": None, "input": None, "output": None})
        self.assertIsNone(missing["remaining_tokens"])
        self.assertIn("model_config", missing["missing"])

        unsupported = capacity_status(CONFIG, model="local-gateway/auto#max")
        self.assertFalse(unsupported["variant_supported"])
        self.assertIsNone(unsupported["variant_body"])
        self.assertIn("variant", unsupported["missing"])

        invalid_used = capacity_status(CONFIG, model="local-gateway/missing", used_tokens=-5)
        self.assertIsNone(invalid_used["used_tokens"])
        self.assertIsNone(invalid_used["limits"]["context"])

    def test_parse_model_ref(self):
        self.assertEqual(parse_model_ref("local-gateway/auto#low"), {
            "reference": "local-gateway/auto#low", "provider": "local-gateway",
            "model": "auto", "variant": "low",
        })
        self.assertEqual(parse_model_ref("auto")["provider"], None)
        self.assertEqual(parse_model_ref(None)["reference"], None)

    def test_native_token_extraction_keeps_absent_fields_null(self):
        events = [
            {"type": "text", "part": {"text": "ignore"}},
            {"type": "step_finish", "part": {"tokens": {
                "input": 120, "output": 10, "cache": {"read": 30, "write": 5},
                "reasoning": 4,
            }}},
        ]
        usage = token_usage_from_events(events)
        self.assertEqual(usage, {
            "prompt_tokens": 120, "fresh_input_tokens": None,
            "cache_read_input_tokens": 30, "cache_write_input_tokens": 5,
            "output_tokens": 10, "reasoning_tokens": 4,
        })
        messages = [{"info": {"role": "assistant"}, "parts": [
            {"type": "step-finish", "tokens": {"input": 7, "output": 2}},
        ]}]
        self.assertEqual(token_usage_from_messages(messages)["prompt_tokens"], 7)
        self.assertIsNone(token_usage_from_events([{"type": "text"}]))

    def test_latest_compaction_matches_hashed_session_and_response(self):
        session_hash = reference("session", "ses_fixture")
        receipts = [
            {"event": "request", "session": session_hash, "id": "r1", "kind": "primary"},
            {"event": "request", "session": session_hash, "id": "r2", "kind": "summary",
             "stage": "summary", "messages": 9, "tools": 12, "at": "2026-01-01T00:00:00Z"},
            {"event": "response", "session": session_hash, "id": "r2", "status": 200,
             "latency_ms": 123.4},
        ]
        report = latest_compaction(receipts, session="ses_fixture")
        self.assertTrue(report["observed"])
        self.assertEqual(report["summary_request_count"], 1)
        latest = report["latest"]
        self.assertEqual(latest["kind"], "summary")
        self.assertEqual(latest["stage"], "summary")
        self.assertEqual(latest["messages"], 9)
        self.assertEqual(latest["status"], 200)
        self.assertEqual(latest["latency_ms"], 123.4)
        self.assertEqual(latest["session_ref"], reference("session-ref", session_hash))
        self.assertFalse(latest_compaction(receipts, session="ses_other")["observed"])


class UsageTests(unittest.TestCase):
    def test_summary_keeps_missing_values_null_and_cost_bases_separate(self):
        rows = [
            {"prompt_tokens": 100, "output_tokens": 10, "billed_usd": 0.2,
             "recorded_cost_usd": 0.25, "list_cost_usd": 0.3},
            {"prompt_tokens": None, "output_tokens": 5, "billed_usd": None,
             "recorded_cost_usd": 0.5},
        ]
        summary = usage_summary(rows)
        self.assertEqual(summary["tokens"]["prompt_tokens"]["total"], 100)
        self.assertEqual(summary["tokens"]["prompt_tokens"]["status"], "partial")
        self.assertFalse(summary["tokens"]["prompt_tokens"]["complete"])
        self.assertEqual(summary["tokens"]["prompt_tokens"]["missing_count"], 1)
        self.assertEqual(summary["tokens"]["output_tokens"]["total"], 15)
        self.assertTrue(summary["tokens"]["output_tokens"]["complete"])
        self.assertIsNone(summary["tokens"]["reasoning_tokens"]["total"])
        self.assertEqual(summary["tokens"]["reasoning_tokens"]["status"], "unknown")
        self.assertAlmostEqual(summary["costs"]["billed_usd"]["total"], 0.2)
        self.assertEqual(summary["costs"]["billed_usd"]["status"], "partial")
        self.assertAlmostEqual(summary["costs"]["recorded_cost_usd"]["total"], 0.75)
        self.assertTrue(summary["costs"]["recorded_cost_usd"]["complete"])
        self.assertIsNone(summary["costs"]["estimated_cost_usd"]["total"])
        self.assertFalse(summary["estimated_vs_billed"]["combined"])
        self.assertAlmostEqual(summary["estimated_vs_billed"]["recorded_cost_usd"], 0.75)

        empty = usage_summary([])
        self.assertIsNone(empty["tokens"]["prompt_tokens"]["total"])
        self.assertEqual(empty["tokens"]["prompt_tokens"]["status"], "unknown")
        self.assertEqual(empty["problems"], {})

        invalid = usage_summary([None])
        self.assertEqual(invalid["invalid_rows"], 1)
        self.assertIn("invalid_row", invalid["problems"])
        self.assertIsNone(invalid["tokens"]["prompt_tokens"]["total"])

        estimated = usage_summary([{"estimate_usd": 0.4}])
        self.assertAlmostEqual(estimated["costs"]["estimated_cost_usd"]["total"], 0.4)

    def test_aggregate_parent_child_and_task_shared_rows(self):
        rows = [
            {"session": "parent", "prompt_tokens": 100, "output_tokens": 10,
             "billed_usd": 0.2, "recorded_cost_usd": 0.25},
            {"session": "child", "parent_session": "parent", "prompt_tokens": 50,
             "output_tokens": 5, "billed_usd": 0.4, "recorded_cost_usd": 0.5},
            {"session": "grandchild", "parent_session": "child", "prompt_tokens": 25,
             "output_tokens": 2},
            {"session": "other", "prompt_tokens": 7},
        ]
        report = aggregate_usage(rows, root="parent", group_by="session",
                                 limit_usd=0.7, next_dispatch_usd=0.1)
        self.assertTrue(report["root_known"])
        self.assertEqual(report["scope"], "root")
        self.assertEqual(report["group_by"], "session")
        self.assertEqual(report["total"]["row_count"], 3)
        self.assertEqual(report["total"]["tokens"]["prompt_tokens"]["total"], 175)
        self.assertEqual(report["total"]["tokens"]["output_tokens"]["total"], 17)
        self.assertAlmostEqual(report["total"]["costs"]["billed_usd"]["total"], 0.6)
        self.assertEqual(report["total"]["costs"]["billed_usd"]["status"], "partial")
        self.assertEqual(len(report["units"]), 4)
        parent_ref = reference("unit", "parent")
        self.assertEqual(report["root"], parent_ref)
        self.assertEqual(report["units"][parent_ref]["direct_rows"], 1)
        self.assertEqual(len(report["units"][parent_ref]["children"]), 1)
        self.assertEqual(report["dispatch"]["decision"], "stop")
        self.assertEqual(report["dispatch"]["cost_basis"], "billed_usd")
        self.assertTrue(report["dispatch"]["confirmed_billed"])
        self.assertFalse(report["dispatch"]["enforced"])
        self.assertAlmostEqual(report["dispatch"]["projected_usd"], 0.7)
        self.assertAlmostEqual(report["dispatch"]["overshoot_usd"], 0.0)

        below = aggregate_usage(rows, root="parent", group_by="session",
                                limit_usd=2.0, next_dispatch_usd=0.1)
        self.assertEqual(below["dispatch"]["decision"], "continue")
        self.assertFalse(below["dispatch"]["overshoot_risk"])

        forest = aggregate_usage(rows, group_by="session")
        self.assertEqual(forest["scope"], "forest")
        self.assertEqual(forest["total"]["tokens"]["prompt_tokens"]["total"], 182)

        task_rows = [
            {"task": "task-a", "session": "p", "prompt_tokens": 10, "parent": "task-a"},
            {"task": "task-a", "session": "c", "prompt_tokens": 20, "parent": "task-a"},
        ]
        task_report = aggregate_usage(task_rows, root="task-a", group_by="task")
        self.assertEqual(task_report["group_by"], "task")
        self.assertEqual(task_report["total"]["tokens"]["prompt_tokens"]["total"], 30)
        self.assertEqual(task_report["problems"], {})

        unknown_root = aggregate_usage(rows, root="missing", group_by="session")
        self.assertFalse(unknown_root["root_known"])
        self.assertEqual(unknown_root["scope"], "unknown_root")
        self.assertIsNone(unknown_root["total"]["tokens"]["prompt_tokens"]["total"])

    def test_dispatch_decisions_unknown_and_fallbacks(self):
        from context_usage import _field_summary

        summary = usage_summary([{"recorded_cost_usd": 0.5}])
        decision = dispatch_decision(summary, limit_usd=0.75, next_dispatch_usd=0.25)
        self.assertEqual(decision["decision"], "stop")
        self.assertEqual(decision["cost_basis"], "recorded_cost_usd")
        self.assertFalse(decision["confirmed_billed"])
        self.assertAlmostEqual(decision["used_usd"], 0.5)

        no_cost = usage_summary([{"prompt_tokens": 10}])
        unknown = dispatch_decision(no_cost, limit_usd=1.0)
        self.assertEqual(unknown["decision"], "unknown")
        self.assertEqual(unknown["reason"], "spend_unknown")
        self.assertIsNone(unknown["allow_dispatch"])
        conservative = dispatch_decision(no_cost, limit_usd=1.0, stop_on_unknown=True)
        self.assertEqual(conservative["decision"], "stop")
        self.assertEqual(conservative["reason"], "spend_unknown_conservative_stop")

        no_limit = dispatch_decision(usage_summary([{"billed_usd": 0.1}]))
        self.assertEqual(no_limit["decision"], "unknown")
        self.assertEqual(no_limit["reason"], "limit_unknown")

        invalid = dispatch_decision(summary, limit_usd=-1)
        self.assertEqual(invalid["decision"], "unknown")
        self.assertEqual(invalid["reason"], "invalid_input")
        self.assertEqual(invalid["invalid"], ["limit_usd"])

        estimated = usage_summary([{"estimated_cost_usd": 0.4}])
        self.assertEqual(dispatch_decision(estimated, limit_usd=0.4)["cost_basis"],
                         "estimated_cost_usd")

    def test_budget_status_combines_capacity_compaction_and_task_usage(self):
        session = "ses_budget"
        session_hash = reference("session", session)
        receipts = [
            {"event": "request", "session": session_hash, "id": "r", "kind": "compaction",
             "stage": "summary", "messages": 4, "tools": 2},
        ]
        usage = [
            {"session": session, "task": "task-1", "prompt_tokens": 100, "billed_usd": 0.2,
             "recorded_cost_usd": 0.25},
            {"session": "ses_child", "parent_session": session, "task": "task-2",
             "prompt_tokens": 50, "billed_usd": 0.4, "recorded_cost_usd": 0.5},
        ]
        report = budget_status(CONFIG, receipts=receipts, usage=usage, session=session,
                               used_tokens=1024, limit_usd=0.7, next_dispatch_usd=0.1)
        self.assertEqual(report["capacity"]["remaining_tokens"], 65536 - 1024)
        self.assertTrue(report["compaction"]["observed"])
        self.assertEqual(report["compaction"]["latest"]["kind"], "compaction")
        self.assertEqual(report["usage"]["tokens"]["prompt_tokens"]["total"], 150)
        self.assertAlmostEqual(report["usage"]["costs"]["billed_usd"]["total"], 0.6)
        self.assertEqual(report["task_budget"]["dispatch"]["decision"], "stop")
        self.assertEqual(report["filters"]["selected_rows"], 2)
        self.assertEqual(report["filters"]["session_ref"], reference("session", session))

        task_rows = [
            {"task": "task-a", "parent": "task-a", "prompt_tokens": 10, "billed_usd": 0.1},
            {"task": "task-a", "parent": "task-a", "prompt_tokens": 20, "billed_usd": 0.2},
        ]
        task_report = budget_status(CONFIG, usage=task_rows, task="task-a", limit_usd=0.3)
        self.assertEqual(task_report["usage"]["tokens"]["prompt_tokens"]["total"], 30)
        self.assertEqual(task_report["aggregate"]["group_by"], "task")
        self.assertEqual(task_report["task_budget"]["dispatch"]["decision"], "stop")


class RecapTests(unittest.TestCase):
    def test_recap_parses_sprint_summary_and_messages_without_model_call(self):
        sprint = """# Sprint handoff
## Objective
Verify native context usage.
## Decisions
- [x] Keep native compaction enabled.
- [ ] Pending decision: choose recap wording.
## Work State
### Completed
- [x] Read the sprint note.
### Active
- Audit parent and child usage.
### Blocked
- None.
## Next Move
- Run the regression probe.
<!-- OpenCode native checkpoint -->
"""
        summary = """## Decisions
- Unresolved decision: whether to change buffer percent.
## Work State
### Active
- Check native compaction receipts.
"""
        messages = [
            {"info": {"role": "assistant"}, "parts": [
                {"type": "text", "text": "Pending decision: keep recap local.\n"
                                          "TODO: summarize child costs.\n"
                                          "Blocked: waiting for fixture data."},
            ]},
            {"role": "user", "content": "- [ ] Recheck capacity after compaction."},
        ]
        report = recap(sprint, summary, messages, session="ses_recap")
        self.assertEqual(report["objective"], "Verify native context usage.")
        self.assertIn("Pending decision: choose recap wording.", report["pending_decisions"])
        self.assertIn("Unresolved decision: whether to change buffer percent.",
                      report["pending_decisions"])
        self.assertIn("Pending decision: keep recap local.", report["pending_decisions"])
        self.assertIn("Audit parent and child usage.", report["active_work"])
        self.assertIn("Check native compaction receipts.", report["active_work"])
        self.assertIn("summarize child costs.", report["active_work"])
        self.assertIn("Recheck capacity after compaction.", report["active_work"])
        self.assertIn("waiting for fixture data.", report["blocked"])
        self.assertEqual(report["next_move"], "Run the regression probe.")
        self.assertEqual(report["provider_calls"], 0)
        self.assertFalse(report["compaction_performed"])
        self.assertTrue(report["read_only"])
        self.assertEqual(report["sources"], {"sprint": True, "summary": True, "messages": 2})
        self.assertEqual(report["session"], reference("session", "ses_recap"))
        # Checked completed items are not active or pending.
        self.assertNotIn("Keep native compaction enabled.", report["active_work"])
        self.assertNotIn("Keep native compaction enabled.", report["pending_decisions"])
        self.assertNotIn("Read the sprint note.", report["active_work"])

    def test_recap_empty_and_placeholder_values(self):
        report = recap("## Decisions\n- None\n## Work State\n### Blocked\n- N/A\n")
        self.assertEqual(report["pending_decisions"], [])
        self.assertEqual(report["active_work"], [])
        self.assertEqual(report["blocked"], [])
        self.assertIsNone(report["objective"])
        self.assertIsNone(report["next_move"])
        self.assertIn("No sprint note, summary, or session messages supplied.",
                      recap()["notes"])


class SamplingAuditTests(unittest.TestCase):
    def test_agent_variant_match_mismatch_and_unverified(self):
        requests = [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "messages": ["secret prompt"]}},
            {"agent": "orchestrator", "model_ref": "local-gateway/auto#high",
             "body": {"reasoning_effort": "high"}},
            {"agent": "bounded", "model_ref": "local-gateway/bounded#off",
             "body": {"thinking": {"type": "disabled"}}},
            {"agent": "general", "model_ref": "local-gateway/auto#thinking",
             "body": {"thinking": {"type": "enabled"}, "temperature": 0.2}},
        ]
        report = audit_sampling(CONFIG, requests)
        self.assertTrue(report["complete"])
        self.assertEqual(report["samples"], 4)
        self.assertEqual(report["matched"], 4)
        self.assertEqual(report["mismatched"], 0)
        self.assertEqual(report["unverified"], 0)
        self.assertEqual(report["unexpected_sampling_fields"], 1)
        self.assertEqual(report["agents"]["general"]["matched"], 2)
        self.assertEqual(report["agents"]["general"]["observed_efforts"], ["low"])
        self.assertEqual(report["agents"]["orchestrator"]["observed_efforts"], ["high"])
        self.assertEqual(report["requests"][0]["observed_sampling"],
                         {"reasoning_effort": "low"})
        dumped = json.dumps(report)
        self.assertNotIn("secret prompt", dumped)
        self.assertNotIn("messages", dumped)

        # The configured general agent expected auto#high; no model_ref needed.
        agent_level = audit_sampling(CONFIG, [
            {"agent": "general", "body": {"reasoning_effort": "high"}},
        ])
        self.assertTrue(agent_level["complete"])
        self.assertEqual(agent_level["requests"][0]["variant"], "high")

        mismatch = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "high"}},
        ])
        self.assertFalse(mismatch["complete"])
        self.assertEqual(mismatch["mismatched"], 1)
        self.assertEqual(mismatch["requests"][0]["mismatches"], [
            {"field": "reasoning_effort", "expected": "low", "observed": "high"},
        ])

        unsupported = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#max",
             "body": {"reasoning_effort": "max"}},
        ])
        self.assertEqual(unsupported["mismatched"], 1)
        self.assertIn("unsupported_variant", unsupported["requests"][0]["reasons"])

        unverified = audit_sampling(CONFIG, [
            {"agent": "orchestrator", "model_ref": "local-gateway/auto",
             "body": {"reasoning_effort": "low"}},
        ])
        self.assertEqual(unverified["unverified"], 1)
        self.assertIn("no_expected_variant_or_body", unverified["requests"][0]["reasons"])

        missing_field = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low", "body": {}},
        ])
        self.assertEqual(missing_field["mismatched"], 1)
        self.assertEqual(missing_field["requests"][0]["missing_fields"], ["reasoning_effort"])

        empty = audit_sampling(CONFIG, [None, "bad"])
        self.assertFalse(empty["complete"])
        self.assertEqual(empty["invalid_samples"], 2)
        self.assertIn("no_requests", empty["problems"])


class CliTests(unittest.TestCase):
    def test_cli_status_stop_exit_and_json_report(self):
        with tempfile.TemporaryDirectory(prefix="context-usage-test-") as tmp:
            root = Path(tmp)
            config = root / "opencode.json"
            config.write_text(json.dumps(CONFIG))
            usage = root / "usage.jsonl"
            session = "ses_cli"
            rows = [
                {"session": session, "prompt_tokens": 100, "billed_usd": 0.4},
                {"session": "child", "parent_session": session, "prompt_tokens": 20,
                 "billed_usd": 0.3},
            ]
            usage.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main([
                    "status", "--config", str(config), "--usage", str(usage),
                    "--session", session, "--limit-usd", "0.7",
                    "--next-dispatch-usd", "0.1", "--stop-on-limit",
                ])
            self.assertEqual(code, 3)
            report = json.loads(output.getvalue())
            self.assertEqual(report["dispatch"]["decision"], "stop")
            self.assertEqual(report["usage"]["tokens"]["prompt_tokens"]["total"], 120)

    def test_cli_recap_and_aggregate_do_not_need_model(self):
        with tempfile.TemporaryDirectory(prefix="context-usage-test-") as tmp:
            root = Path(tmp)
            sprint = root / "handoff.md"
            sprint.write_text("## Decisions\n- [ ] Pending decision: pick one.\n"
                              "## Work State\n### Active\n- Write tests.\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["recap", "--sprint", str(sprint), "--session", "ses_x"])
            self.assertEqual(code, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["pending_decisions"], ["Pending decision: pick one."])
            self.assertEqual(report["active_work"], ["Write tests."])
            self.assertEqual(report["provider_calls"], 0)

            usage = root / "usage.jsonl"
            usage.write_text(json.dumps({"task": "t", "prompt_tokens": 12}) + "\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["aggregate", "--usage", str(usage), "--root", "t",
                             "--group-by", "task"])
            self.assertEqual(code, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["total"]["tokens"]["prompt_tokens"]["total"], 12)

    def test_cli_audit_exit_status(self):
        with tempfile.TemporaryDirectory(prefix="context-usage-test-") as tmp:
            root = Path(tmp)
            config = root / "opencode.json"
            config.write_text(json.dumps(CONFIG))
            requests = root / "requests.jsonl"
            requests.write_text(json.dumps({
                "agent": "general", "model_ref": "local-gateway/auto#low",
                "body": {"reasoning_effort": "low"},
            }) + "\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["audit-sampling", "--config", str(config),
                             "--requests", str(requests)])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(output.getvalue())["complete"])

            requests.write_text(json.dumps({
                "agent": "general", "model_ref": "local-gateway/auto#low",
                "body": {"reasoning_effort": "high"},
            }) + "\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["audit-sampling", "--config", str(config),
                             "--requests", str(requests)])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(output.getvalue())["complete"])


if __name__ == "__main__":
    unittest.main()
