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
    palette_budget_actions,
    palette_evidence,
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

    def test_effective_sampling_resolves_agent_body_and_variant(self):
        config = copy.deepcopy(CONFIG)
        config["agents"]["general"]["body"] = {"temperature": 0.25}
        report = capacity_status(config, agent="general", used_tokens=10)
        self.assertEqual(report["effective_sampling"], {
            "reasoning_effort": "high", "temperature": 0.25,
        })
        config["providers"]["local-gateway"]["models"]["auto"]["variants"].append({
            "id": "thinking", "body": {
                "thinking": {"type": "enabled"},
                "allowed_openai_params": ["thinking"],
            },
        })
        report = capacity_status(config, agent="general",
                                 model="local-gateway/auto#thinking", used_tokens=10)
        self.assertEqual(report["effective_sampling"], {
            "thinking": {"type": "enabled"}, "temperature": 0.25,
        })
        self.assertNotIn("allowed_openai_params", report["effective_sampling"])

    def test_agent_variant_is_used_when_model_has_no_variant_suffix(self):
        config = copy.deepcopy(CONFIG)
        config["agents"]["orchestrator"]["variant"] = "low"
        report = capacity_status(config, used_tokens=10)
        self.assertEqual(report["model_ref"], "local-gateway/auto")
        self.assertEqual(report["variant"], "low")
        self.assertTrue(report["variant_supported"])
        self.assertEqual(report["variant_body"], {"reasoning_effort": "low"})

        explicit = capacity_status(config, model="local-gateway/auto#high", used_tokens=10)
        self.assertEqual(explicit["variant"], "high")
        self.assertEqual(explicit["variant_body"], {"reasoning_effort": "high"})

        missing_variant = capacity_status(
            config, model="local-gateway/auto#missing", used_tokens=10)
        self.assertFalse(missing_variant["variant_supported"])
        self.assertIn("variant", missing_variant["missing"])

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

    def test_latest_compaction_selects_latest_summary_request(self):
        session_hash = reference("session", "ses_fixture")
        receipts = [
            {"event": "request", "session": session_hash, "id": "r1", "kind": "summary",
             "stage": "summary", "messages": 4, "tools": 3},
            {"event": "response", "session": session_hash, "id": "r1", "status": 200,
             "latency_ms": 10.0},
            {"event": "request", "session": session_hash, "id": "r2", "kind": "compaction",
             "stage": "compaction", "messages": 6, "tools": 3},
            {"event": "response", "session": session_hash, "id": "r2", "status": 500,
             "latency_ms": 20.0},
            {"event": "request", "session": session_hash, "id": "r3", "kind": "summary",
             "stage": "summary", "messages": 8, "tools": 4, "alias": "auto",
             "at": "2026-01-02T00:00:00Z"},
            {"event": "response", "session": session_hash, "id": "r3", "status": 201,
             "latency_ms": 30.0},
            {"event": "request", "session": session_hash, "id": "r4", "kind": "primary"},
            {"event": "request", "session": reference("session", "ses_other"),
             "id": "x", "kind": "summary"},
            None,
        ]
        report = latest_compaction(receipts, session="ses_fixture")
        self.assertTrue(report["observed"])
        self.assertEqual(report["summary_request_count"], 3)
        latest = report["latest"]
        self.assertEqual(latest["kind"], "summary")
        self.assertEqual(latest["stage"], "summary")
        self.assertEqual(latest["alias"], "auto")
        self.assertEqual(latest["messages"], 8)
        self.assertEqual(latest["tools"], 4)
        self.assertEqual(latest["status"], 201)
        self.assertEqual(latest["latency_ms"], 30.0)
        self.assertEqual(latest["at"], "2026-01-02T00:00:00Z")

        unfiltered = latest_compaction(receipts)
        self.assertEqual(unfiltered["summary_request_count"], 4)
        self.assertFalse(unfiltered["session_filtered"])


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

    def test_aggregate_parent_link_from_any_unit_row_and_parent_conflict(self):
        rows = [
            {"session": "parent", "prompt_tokens": 100, "billed_usd": 0.2},
            {"session": "child", "prompt_tokens": 10, "billed_usd": 0.1},
            {"session": "child", "parent_session": "parent",
             "prompt_tokens": 20, "billed_usd": 0.2},
            {"session": "other_parent", "prompt_tokens": 5, "billed_usd": 0.05},
            {"session": "conflicted", "parent_session": "parent",
             "prompt_tokens": 7, "billed_usd": 0.07},
            {"session": "conflicted", "parent_session": "other_parent",
             "prompt_tokens": 3, "billed_usd": 0.03},
        ]
        report = aggregate_usage(rows, root="parent", group_by="session")
        parent_ref = reference("unit", "parent")
        child_ref = reference("unit", "child")
        self.assertTrue(report["root_known"])
        self.assertEqual(report["scope"], "root")
        self.assertEqual(report["total"]["row_count"], 3)
        self.assertEqual(report["total"]["tokens"]["prompt_tokens"]["total"], 130)
        self.assertAlmostEqual(report["total"]["costs"]["billed_usd"]["total"], 0.5)
        self.assertEqual(report["units"][parent_ref]["children"], [child_ref])
        self.assertEqual(report["units"][child_ref]["parent"], parent_ref)
        self.assertEqual(report["units"][child_ref]["direct_rows"], 2)
        self.assertEqual(report["problems"]["ambiguous_parent"], 1)
        conflicted_ref = reference("unit", "conflicted")
        self.assertIsNone(report["units"][conflicted_ref]["parent"])
        self.assertNotIn(conflicted_ref, report["units"][parent_ref]["children"])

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

    def test_palette_budget_actions_detects_only_visible_controls(self):
        captured = (
            "\x1b[2J\x1b]0;hidden-budget-title\x07"
            "Search commands...\r\n"
            "\x1b[1mBudget limit\x1b[0m\r\n"
            "  \x1b[36mCost report\x1b[0m  \r\n"
            "Compact session\r\n"
        )
        report = palette_budget_actions(captured)
        self.assertEqual(report["status"], "supported")
        self.assertEqual(report["visible_actions"], ["Budget limit", "Cost report"])
        self.assertNotIn("hidden-budget-title", json.dumps(report))
        self.assertNotIn("Compact session", json.dumps(report))

        absent = palette_budget_actions(
            "\x1b[32mCompact session\x1b[0m\r\nModel switch\r\n")
        self.assertEqual(absent["status"], "not_observed")
        self.assertEqual(absent["visible_actions"], [])

        hidden_only = palette_budget_actions("\x1b]0;cost budget\x07\nCompact session\n")
        self.assertEqual(hidden_only["status"], "not_observed")

    def test_palette_budget_actions_not_observed_without_post_palette_evidence(self):
        # Blank or truncated/slow PTY output, unrelated text, an opened palette
        # whose search is empty, and raw session/title text are not evidence
        # that budget controls are unsupported.
        for capture in (
            "", None, b"", b"\x1b[2J\x1b[H",
            "Working on the budget limit and cost report.\r\n",
            "Search commands...\r\n",
            "Search commands...\r\nNo matching commands\r\n",
            "Search commands...\r\nCompact session\r\nModel switch\r\n",
            "Search commands...\r\n",
        ):
            report = palette_budget_actions(capture)
            self.assertEqual(report, {"status": "not_observed", "visible_actions": []})

        # Controls drawn before Ctrl+P (session content) are not palette actions.
        raw_session = (
            "Assistant: check the budget limit and cost report\r\n"
            "\x1b]0;cost budget title\x07"
            "Search commands...\r\n"
            "No matching commands\r\n"
        )
        report = palette_budget_actions(raw_session)
        self.assertEqual(report, {"status": "not_observed", "visible_actions": []})

        # Only output after the palette search prompt counts.
        post_palette = (
            "Assistant: budget limit cost report\r\n"
            "Search commands...\r\n"
            "Token usage report\r\n"
        )
        report = palette_budget_actions(post_palette)
        self.assertEqual(report["status"], "supported")
        self.assertEqual(report["visible_actions"], ["Token usage report"])

    def test_palette_budget_actions_ignores_echoed_search_term(self):
        for capture in (
            "Search commands...\r\nbudget\r\n",
            "Search commands...\r\n> budget\r\n",
            "Search commands...\r\n❯ Budget\r\n",
            "Search commands... budget\r\n",
            "Search commands...\r\nNo matching commands\r\nbudget\r\n",
        ):
            report = palette_budget_actions(capture)
            self.assertEqual(report, {"status": "not_observed", "visible_actions": []})

        report = palette_budget_actions(
            "Search commands...\r\n> budget\r\nBudget limit\r\nCost report\r\n")
        self.assertEqual(report["status"], "supported")
        self.assertEqual(report["visible_actions"], ["Budget limit", "Cost report"])

    def test_palette_budget_actions_unsupported_only_after_actual_results(self):
        # Echo alone, a palette with no results yet, or an unevaluated capture
        # cannot prove absence of native budget controls.
        for capture in (
            "Search commands...\r\n> budget\r\n",
            "Search commands...\r\n❯ budget\r\n",
            "Search commands...\r\nbudget\r\n",
            "Search commands...\r\nBudget\r\n",
            "Assistant: budget limit\r\nSearch commands...\r\n> budget\r\n",
        ):
            report = palette_budget_actions(capture, searched=True)
            self.assertEqual(report, {"status": "not_observed", "visible_actions": []})
        opened_only = palette_budget_actions(
            "Search commands...\r\nCompact session\r\nModel switch\r\n", searched=True)
        self.assertEqual(opened_only["status"], "not_observed")

        # Real non-budget result rows drawn after the search, or an explicit
        # no-match result, report unsupported with no inferred visible actions.
        for capture in (
            "Search commands...\r\n> budget\r\nCompact session\r\nModel switch\r\n",
            "Search commands...\r\n> budget\r\nNo matching commands\r\n",
        ):
            report = palette_budget_actions(capture, searched=True)
            self.assertEqual(report, {"status": "unsupported", "visible_actions": []})

    def test_palette_evidence_records_only_drawn_palette_rows(self):
        capture = (
            "Assistant: budget limit cost report\r\n"
            "\x1b]0;hidden-cost\x07"
            "Search commands...\r\n"
            "❯ budget\r\n"
            "Compact session\r\n"
            "Cost report\r\n"
        )
        evidence = palette_evidence(capture, searched=True)
        self.assertTrue(evidence["palette_observed"])
        self.assertTrue(evidence["query_seen"])
        self.assertFalse(evidence["no_match"])
        self.assertEqual(evidence["status"], "supported")
        self.assertEqual(evidence["visible_actions"], ["Cost report"])
        self.assertEqual(evidence["observed_rows"], ["Compact session", "Cost report"])
        self.assertNotIn("hidden-cost", json.dumps(evidence))

        no_match = palette_evidence(
            "Search commands...\r\n> budget\r\nNo matching commands\r\n", searched=True)
        self.assertEqual(no_match, {
            "status": "unsupported", "visible_actions": [],
            "palette_observed": True, "query_seen": True, "no_match": True,
            "observed_rows": [],
        })
        closed = palette_evidence("Assistant: Cost report\r\n")
        self.assertEqual(closed, {
            "status": "not_observed", "visible_actions": [],
            "palette_observed": False, "query_seen": False, "no_match": False,
            "observed_rows": [],
        })
        # Without evidence that a search was evaluated, stay not_observed.
        results = "Search commands...\r\n> budget\r\nCompact session\r\nModel switch\r\n"
        self.assertEqual(palette_budget_actions(results)["status"], "not_observed")

    def test_partial_spend_conservative_stop_and_invalid_rows(self):
        partial = usage_summary([
            {"session": "parent", "billed_usd": 0.2},
            {"session": "child", "parent_session": "parent", "prompt_tokens": 5},
        ])
        self.assertEqual(partial["costs"]["billed_usd"]["status"], "partial")
        decision = dispatch_decision(partial, limit_usd=1.0, stop_on_unknown=True)
        self.assertEqual(decision["decision"], "stop")
        self.assertEqual(decision["reason"], "spend_unknown_conservative_stop")
        self.assertAlmostEqual(decision["used_usd"], 0.2)
        self.assertEqual(dispatch_decision(partial, limit_usd=1.0)["decision"], "continue")

        rows = [
            {"session": "parent", "billed_usd": 0.2},
            {"session": "child", "parent_session": "parent", "prompt_tokens": 5},
        ]
        aggregate = aggregate_usage(
            rows, root="parent", group_by="session", limit_usd=1.0, stop_on_unknown=True)
        self.assertEqual(aggregate["dispatch"]["decision"], "stop")
        self.assertEqual(aggregate["total"]["costs"]["billed_usd"]["status"], "partial")

        invalid_rows = [None, {"session": "s", "billed_usd": 0.2}]
        invalid_aggregate = aggregate_usage(invalid_rows, group_by="session")
        self.assertEqual(invalid_aggregate["problems"]["invalid_row"], 1)
        self.assertEqual(invalid_aggregate["total"]["invalid_rows"], 1)
        self.assertFalse(invalid_aggregate["total"]["costs"]["billed_usd"]["complete"])
        self.assertEqual(invalid_aggregate["total"]["costs"]["billed_usd"]["status"], "partial")
        report = budget_status(CONFIG, usage=invalid_rows, session="s")
        self.assertEqual(report["aggregate"]["problems"]["invalid_row"], 1)
        self.assertFalse(report["usage"]["costs"]["billed_usd"]["complete"])
        self.assertEqual(report["usage"]["costs"]["billed_usd"]["status"], "partial")

    def test_task_and_session_filters_intersect(self):
        rows = [
            {"task": "task-a", "session": "ses_a", "billed_usd": 0.1},
            {"task": "task-a", "session": "ses_b", "billed_usd": 0.2},
            {"task": "task-b", "session": "ses_a", "billed_usd": 0.3},
        ]
        report = budget_status(CONFIG, usage=rows, task="task-a", session="ses_a")
        self.assertEqual(report["filters"]["task_ref"], reference("task", "task-a"))
        self.assertEqual(report["filters"]["session_ref"], reference("session", "ses_a"))
        self.assertEqual(report["filters"]["selected_rows"], 1)
        self.assertAlmostEqual(report["usage"]["costs"]["billed_usd"]["total"], 0.1)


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

    def test_recap_ignores_markers_inside_code_fences(self):
        sprint = """# Handoff
```text
Pending decision: documented example only.
# Fake heading
Blocked: quoted example.
```
## Decisions
- [ ] Real choice.
"""
        report = recap(sprint, messages=[
            "```\nPending decision: quoted example.\n```\nPending decision: actual.",
        ])
        self.assertEqual(report["pending_decisions"], ["Real choice.", "Pending decision: actual."])
        self.assertEqual(report["blocked"], [])
        self.assertNotIn("Pending decision: documented example only.",
                         report["pending_decisions"])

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
             "body": {"thinking": {"type": "enabled"}}},
        ]
        report = audit_sampling(CONFIG, requests)
        self.assertTrue(report["complete"])
        self.assertEqual(report["samples"], 4)
        self.assertEqual(report["matched"], 4)
        self.assertEqual(report["mismatched"], 0)
        self.assertEqual(report["unverified"], 0)
        self.assertEqual(report["unexpected_sampling_fields"], 0)
        self.assertEqual(report["agents"]["general"]["matched"], 2)
        self.assertEqual(report["agents"]["general"]["observed_efforts"], ["low"])
        self.assertEqual(report["agents"]["orchestrator"]["observed_efforts"], ["high"])
        self.assertEqual(report["requests"][0]["observed_sampling"],
                         {"reasoning_effort": "low"})
        dumped = json.dumps(report)
        self.assertNotIn("secret prompt", dumped)
        self.assertNotIn("messages", dumped)

        unexpected = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#thinking",
             "body": {"thinking": {"type": "enabled"}, "temperature": 0.2}},
        ])
        self.assertFalse(unexpected["complete"])
        self.assertEqual(unexpected["mismatched"], 1)
        self.assertEqual(unexpected["unexpected_sampling_fields"], 1)
        self.assertEqual(unexpected["requests"][0]["unexpected_sampling_fields"],
                         ["temperature"])
        self.assertEqual(unexpected["requests"][0]["status"], "mismatch")

        config_only = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#thinking",
             "body": {"thinking": {"type": "enabled"},
                      "allowed_openai_params": ["thinking"]}},
        ])
        self.assertFalse(config_only["complete"])
        self.assertEqual(config_only["mismatched"], 1)
        self.assertEqual(config_only["requests"][0]["unexpected_sampling_fields"],
                         ["allowed_openai_params"])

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
        self.assertEqual(missing_field["requests"][0]["omitted_fields"], ["reasoning_effort"])

        omitted_config = copy.deepcopy(CONFIG)
        omitted_config["agents"]["general"]["body"] = {"temperature": 0.25}
        omitted = audit_sampling(omitted_config, [
            {"agent": "general", "body": {"reasoning_effort": "high"}},
        ])
        self.assertFalse(omitted["complete"])
        self.assertEqual(omitted["mismatched"], 1)
        detail = omitted["requests"][0]
        self.assertEqual(detail["effective_sampling"], {
            "reasoning_effort": "high", "temperature": 0.25,
        })
        self.assertEqual(detail["omitted_fields"], ["temperature"])
        self.assertEqual(detail["observed_sampling"], {"reasoning_effort": "high"})
        matched = audit_sampling(omitted_config, [
            {"agent": "general",
             "body": {"reasoning_effort": "high", "temperature": 0.25}},
        ])
        self.assertTrue(matched["complete"])
        self.assertEqual(matched["requests"][0]["omitted_fields"], [])

        empty = audit_sampling(CONFIG, [None, "bad"])
        self.assertFalse(empty["complete"])
        self.assertEqual(empty["invalid_samples"], 2)
        self.assertIn("no_requests", empty["problems"])

    def test_model_ref_variant_takes_precedence_over_agent_variant(self):
        config = copy.deepcopy(CONFIG)
        config["agents"]["general"]["variant"] = "low"
        explicit = audit_sampling(config, [
            {"agent": "general", "model_ref": "local-gateway/auto#high",
             "body": {"reasoning_effort": "high"}},
        ])
        self.assertTrue(explicit["complete"], explicit)
        self.assertEqual(explicit["requests"][0]["variant"], "high")
        self.assertEqual(explicit["requests"][0]["expected_wire_body"], {
            "reasoning_effort": "high"})

        from_agent = audit_sampling(config, [
            {"agent": "general", "model_ref": "local-gateway/auto",
             "body": {"reasoning_effort": "low"}},
        ])
        self.assertTrue(from_agent["complete"], from_agent)
        self.assertEqual(from_agent["requests"][0]["variant"], "low")

        recorded = audit_sampling(config, [
            {"agent": "general", "model_ref": "local-gateway/auto#high",
             "variant": "low", "body": {"reasoning_effort": "low"}},
        ])
        self.assertTrue(recorded["complete"], recorded)
        self.assertEqual(recorded["requests"][0]["variant"], "low")

    def test_implicit_output_cap_requires_exact_configured_limit(self):
        accepted = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 8192}},
        ])
        self.assertTrue(accepted["complete"])
        self.assertEqual(accepted["matched"], 1)
        self.assertEqual(accepted["unexpected_sampling_fields"], 0)
        detail = accepted["requests"][0]
        self.assertEqual(detail["configured_output_limit"], 8192)
        self.assertEqual(detail["implicit_output_cap"],
                         {"field": "max_completion_tokens", "value": 8192})
        self.assertEqual(detail["expected_wire_body"], {"reasoning_effort": "low"})
        self.assertEqual(detail["observed_sampling"], {
            "reasoning_effort": "low", "max_completion_tokens": 8192,
        })

        # max_tokens is also an output cap when it matches the configured limit.
        alternate = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "max_tokens": 8192}},
        ])
        self.assertTrue(alternate["complete"])
        self.assertEqual(alternate["requests"][0]["implicit_output_cap"],
                         {"field": "max_tokens", "value": 8192})

        wrong = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 4096}},
        ])
        self.assertFalse(wrong["complete"])
        self.assertEqual(wrong["mismatched"], 1)
        self.assertEqual(wrong["unexpected_sampling_fields"], 1)
        self.assertIsNone(wrong["requests"][0]["implicit_output_cap"])
        self.assertEqual(wrong["requests"][0]["unexpected_sampling_fields"],
                         ["max_completion_tokens"])

        unconfigured_config = copy.deepcopy(CONFIG)
        unconfigured_config["providers"]["local-gateway"]["models"]["auto"]["limit"].pop("output")
        unconfigured = audit_sampling(unconfigured_config, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 8192}},
        ])
        self.assertFalse(unconfigured["complete"])
        self.assertEqual(unconfigured["mismatched"], 1)
        self.assertIsNone(unconfigured["requests"][0]["configured_output_limit"])
        self.assertEqual(unconfigured["requests"][0]["unexpected_sampling_fields"],
                         ["max_completion_tokens"])

        both_caps = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 8192,
                      "max_tokens": 8192}},
        ])
        self.assertFalse(both_caps["complete"])
        self.assertEqual(both_caps["unexpected_sampling_fields"], 2)
        self.assertIsNone(both_caps["requests"][0]["implicit_output_cap"])

    def test_implicit_output_cap_with_agent_variants_and_overrides(self):
        agent_variant_config = copy.deepcopy(CONFIG)
        agent_variant_config["agents"]["orchestrator"].update({
            "variant": "low",
            "body": {"temperature": 0.5},
        })
        agent_variant = audit_sampling(agent_variant_config, [
            {"agent": "orchestrator",
             "body": {"reasoning_effort": "low", "temperature": 0.5,
                      "max_completion_tokens": 8192}},
        ])
        self.assertTrue(agent_variant["complete"])
        self.assertEqual(agent_variant["matched"], 1)
        self.assertEqual(agent_variant["requests"][0]["variant"], "low")
        self.assertEqual(agent_variant["requests"][0]["expected_wire_body"], {
            "reasoning_effort": "low", "temperature": 0.5,
        })
        self.assertEqual(agent_variant["requests"][0]["implicit_output_cap"],
                         {"field": "max_completion_tokens", "value": 8192})

        agent_body_config = copy.deepcopy(CONFIG)
        agent_body_config["agents"]["general"]["body"] = {"temperature": 0.25}
        agent_body = audit_sampling(agent_body_config, [
            {"agent": "general",
             "body": {"reasoning_effort": "high", "temperature": 0.25,
                      "max_completion_tokens": 8192}},
        ])
        self.assertTrue(agent_body["complete"])
        self.assertEqual(agent_body["requests"][0]["expected_wire_body"], {
            "reasoning_effort": "high", "temperature": 0.25,
        })
        self.assertEqual(agent_body["requests"][0]["implicit_output_cap"],
                         {"field": "max_completion_tokens", "value": 8192})

        explicit_variant_config = copy.deepcopy(CONFIG)
        explicit_variant_config["providers"]["local-gateway"]["models"]["auto"]["variants"].append(
            {"id": "capped", "body": {
                "reasoning_effort": "low", "max_completion_tokens": 4096,
            }})
        explicit_override = audit_sampling(explicit_variant_config, [
            {"agent": "general", "model_ref": "local-gateway/auto#capped",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 8192}},
        ])
        self.assertFalse(explicit_override["complete"])
        self.assertEqual(explicit_override["mismatched"], 1)
        self.assertIsNone(explicit_override["requests"][0]["implicit_output_cap"])
        self.assertEqual(explicit_override["requests"][0]["mismatches"], [{
            "field": "max_completion_tokens", "expected": 4096, "observed": 8192,
        }])

        explicit_match = audit_sampling(explicit_variant_config, [
            {"agent": "general", "model_ref": "local-gateway/auto#capped",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 4096}},
        ])
        self.assertTrue(explicit_match["complete"])
        self.assertIsNone(explicit_match["requests"][0]["implicit_output_cap"])

        # An explicit agent max_tokens override suppresses the implicit cap.
        explicit_agent_config = copy.deepcopy(CONFIG)
        explicit_agent_config["agents"]["general"]["body"] = {"max_tokens": 4096}
        explicit_agent = audit_sampling(explicit_agent_config, [
            {"agent": "general",
             "body": {"reasoning_effort": "high", "max_tokens": 4096,
                      "max_completion_tokens": 8192}},
        ])
        self.assertFalse(explicit_agent["complete"])
        self.assertEqual(explicit_agent["mismatched"], 1)
        self.assertIsNone(explicit_agent["requests"][0]["implicit_output_cap"])
        self.assertEqual(explicit_agent["requests"][0]["unexpected_sampling_fields"],
                         ["max_completion_tokens"])

    def test_implicit_output_cap_keeps_extra_and_config_only_mismatches(self):
        extra = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#low",
             "body": {"reasoning_effort": "low", "max_completion_tokens": 8192,
                      "temperature": 0.2}},
        ])
        self.assertFalse(extra["complete"])
        self.assertEqual(extra["mismatched"], 1)
        self.assertEqual(extra["unexpected_sampling_fields"], 1)
        self.assertEqual(extra["requests"][0]["unexpected_sampling_fields"],
                         ["temperature"])
        self.assertEqual(extra["requests"][0]["implicit_output_cap"],
                         {"field": "max_completion_tokens", "value": 8192})

        config_only = audit_sampling(CONFIG, [
            {"agent": "general", "model_ref": "local-gateway/auto#thinking",
             "body": {"thinking": {"type": "enabled"},
                      "allowed_openai_params": ["thinking"],
                      "max_completion_tokens": 8192}},
        ])
        self.assertFalse(config_only["complete"])
        self.assertEqual(config_only["mismatched"], 1)
        self.assertEqual(config_only["unexpected_sampling_fields"], 1)
        self.assertEqual(config_only["requests"][0]["unexpected_sampling_fields"],
                         ["allowed_openai_params"])
        self.assertEqual(config_only["requests"][0]["implicit_output_cap"],
                         {"field": "max_completion_tokens", "value": 8192})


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
            session_hash = reference("session", session)
            receipts = root / "receipts.jsonl"
            receipts.write_text("\n".join(json.dumps(row) for row in [
                {"event": "request", "session": session_hash, "id": "r1",
                 "kind": "compaction", "stage": "summary", "messages": 4,
                 "tools": 2, "alias": "auto"},
                {"event": "response", "session": session_hash, "id": "r1",
                 "status": 200, "latency_ms": 12.5},
            ]) + "\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main([
                    "status", "--config", str(config), "--usage", str(usage),
                    "--receipts", str(receipts),
                    "--session", session, "--limit-usd", "0.7",
                    "--next-dispatch-usd", "0.1", "--stop-on-limit",
                ])
            self.assertEqual(code, 3)
            report = json.loads(output.getvalue())
            self.assertEqual(report["dispatch"]["decision"], "stop")
            self.assertEqual(report["usage"]["tokens"]["prompt_tokens"]["total"], 120)
            self.assertTrue(report["compaction"]["observed"])
            self.assertEqual(report["compaction"]["summary_request_count"], 1)
            self.assertEqual(report["compaction"]["latest"]["kind"], "compaction")
            self.assertEqual(report["compaction"]["latest"]["stage"], "summary")
            self.assertEqual(report["compaction"]["latest"]["status"], 200)
            self.assertEqual(report["compaction"]["latest"]["latency_ms"], 12.5)
            self.assertAlmostEqual(report["task_budget"]["limit_usd"], 0.7)
            self.assertEqual(report["task_budget"]["dispatch"]["decision"], "stop")
            self.assertEqual(
                report["task_budget"]["usage"]["tokens"]["prompt_tokens"]["total"], 120)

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

            requests.write_text(json.dumps({
                "agent": "general", "model_ref": "local-gateway/auto#low",
                "body": {"reasoning_effort": "low", "temperature": 0.2},
            }) + "\n")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["audit-sampling", "--config", str(config),
                             "--requests", str(requests)])
            self.assertEqual(code, 1)
            report = json.loads(output.getvalue())
            self.assertFalse(report["complete"])
            self.assertEqual(report["unexpected_sampling_fields"], 1)


if __name__ == "__main__":
    unittest.main()
