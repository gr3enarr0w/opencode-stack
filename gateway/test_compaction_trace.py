"""Replay redacted compaction receipts against private TaskMeter usage."""
import copy
import io
import json
import unittest
from contextlib import redirect_stdout
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from compaction_trace import main, trace


def attempt_id(value):
    return sha256(f"attempt:{value}".encode()).hexdigest()


def dispatch(value):
    return sha256(f"dispatch-seed:{value}".encode()).hexdigest()[:32]


def deployment_ref(value):
    return sha256(f"deployment-ref:{value}".encode()).hexdigest()


def request_row(session, request_id, raw_dispatch, *, kind="primary", alias="auto",
                messages=None, tools=None, shared=None, reference=None,
                tools_match=None, stage=None, background=None, **extra):
    row = {
        "event": "request",
        "session": session,
        "id": request_id,
        "dispatch": raw_dispatch,
        "alias": alias,
        "kind": kind,
        "messages": messages,
        "tools": tools,
        "shared_messages": shared,
        "reference_messages": reference,
        "tools_match": tools_match,
    }
    if stage is not None:
        row["stage"] = stage
    if background is not None:
        row["background"] = background
    row.update(extra)
    return row


def response_row(session, request_id, *, status=200, latency_ms=100.0, **extra):
    row = {
        "event": "response",
        "session": session,
        "id": request_id,
        "status": status,
        "latency_ms": latency_ms,
    }
    row.update(extra)
    return row


def usage_row(raw_dispatch, attempt, *, kind="primary", status="succeeded",
              deployment="model-alpha", deployment_id="deploy-alpha", **fields):
    row = {
        "attempt_id": attempt,
        "dispatch": raw_dispatch,
        "kind": kind,
        "status": status,
        "deployment": deployment,
        "deployment_id": deployment_id,
    }
    for name in ("prompt_tokens", "cache_read_input_tokens", "cache_write_input_tokens",
                 "output_tokens", "response_time_seconds", "retry_index", "fallback_depth"):
        if name in fields:
            row[name] = fields.pop(name)
    row.update(fields)
    return row


def standard_cycle(session="ses_fixture", prefix="fixture"):
    receipts, usage = [], []
    raw_dispatches = []

    def add(number, kind, structure, *, deployment, deployment_id, latency_ms=100.0,
            stage=None, **usage_fields):
        raw_dispatch = dispatch(f"{prefix}-{number}")
        request_id = f"req-{prefix}-{number}"
        raw_dispatches.append(raw_dispatch)
        receipts.append(request_row(session, request_id, raw_dispatch, kind=kind,
                                   stage=stage, **structure))
        receipts.append(response_row(session, request_id, latency_ms=latency_ms))
        usage.append(usage_row(raw_dispatch, attempt_id(f"{prefix}-{number}"),
                               deployment=deployment, deployment_id=deployment_id, **usage_fields))
        return raw_dispatch, request_id

    add(1, "primary",
        {"messages": 6, "tools": 2, "shared": None, "reference": None, "tools_match": None},
        deployment="model-alpha", deployment_id="deploy-alpha",
        prompt_tokens=100, cache_read_input_tokens=0, cache_write_input_tokens=0,
        output_tokens=5, response_time_seconds=0.5, retry_index=0, fallback_depth=0)
    add(2, "compaction",
        {"messages": 6, "tools": 2, "shared": 6, "reference": 6, "tools_match": True},
        deployment="model-alpha", deployment_id="deploy-alpha",
        prompt_tokens=100, cache_write_input_tokens=0,
        output_tokens=20, response_time_seconds=0.75, retry_index=0, fallback_depth=0)
    add(3, "compaction",
        {"messages": 6, "tools": 2, "shared": 6, "reference": 6, "tools_match": True},
        deployment="model-alpha", deployment_id="deploy-alpha", latency_ms=300.0,
        prompt_tokens=100, cache_read_input_tokens=40, cache_write_input_tokens=0,
        output_tokens=25, retry_index=0, fallback_depth=0)
    add(4, "primary",
        {"messages": 3, "tools": 2, "shared": 1, "reference": 6, "tools_match": True},
        deployment="model-beta", deployment_id="deploy-beta", stage="first_resumed",
        prompt_tokens=180, cache_read_input_tokens=60, cache_write_input_tokens=0,
        output_tokens=10, response_time_seconds=0.4, retry_index=0, fallback_depth=0)
    add(5, "primary",
        {"messages": 4, "tools": 2, "shared": 3, "reference": 3, "tools_match": True},
        deployment="model-beta", deployment_id="deploy-beta", stage="next_ordinary",
        prompt_tokens=200, cache_read_input_tokens=180, cache_write_input_tokens=0,
        output_tokens=12, response_time_seconds=0.45, retry_index=0, fallback_depth=0)
    return receipts, usage, raw_dispatches


def without_response(receipts, request_id, session="ses_fixture"):
    return [row for row in receipts
            if not (row.get("event") == "response" and row.get("session") == session
                    and row.get("id") == request_id)]


def resumed_retry_cycle(session="ses_resumed_retry", prefix="resumed-retry",
                        include_next=True):
    receipts, usage = [], []

    def add(number, kind, structure, *, status="succeeded",
            deployment="model-alpha", deployment_id="deploy-alpha",
            stage=None, response_status=200, **fields):
        raw_dispatch = dispatch(f"{prefix}-{number}")
        request_id = f"req-{prefix}-{number}"
        receipts.append(request_row(session, request_id, raw_dispatch, kind=kind,
                                   stage=stage, **structure))
        receipts.append(response_row(session, request_id, status=response_status,
                                     latency_ms=100.0))
        usage.append(usage_row(
            raw_dispatch, attempt_id(f"{prefix}-{number}"), kind=kind,
            status=status, deployment=deployment, deployment_id=deployment_id,
            prompt_tokens=fields.pop("prompt_tokens", 100),
            cache_read_input_tokens=fields.pop("cache_read_input_tokens", 0),
            cache_write_input_tokens=fields.pop("cache_write_input_tokens", 0),
            output_tokens=fields.pop("output_tokens", 10),
            response_time_seconds=fields.pop("response_time_seconds", 0.1),
            retry_index=fields.pop("retry_index", 0),
            fallback_depth=fields.pop("fallback_depth", 0),
            **fields,
        ))

    add(1, "primary",
        {"messages": 6, "tools": 2, "shared": None, "reference": None, "tools_match": None},
        output_tokens=5)
    add(2, "compaction",
        {"messages": 6, "tools": 2, "shared": 6, "reference": 6, "tools_match": True},
        output_tokens=20)
    # Both the failed resumed request and its retry carry the explicit
    # first_resumed stage, as emitted by the local-routing receipt fixture.
    add(3, "primary",
        {"messages": 3, "tools": 2, "shared": 1, "reference": 6, "tools_match": True},
        status="attempt_failed", response_status=503, stage="first_resumed",
        deployment="model-beta", deployment_id="deploy-beta",
        prompt_tokens=180, cache_read_input_tokens=60, output_tokens=0)
    add(4, "primary",
        {"messages": 3, "tools": 2, "shared": 1, "reference": 6, "tools_match": True},
        stage="first_resumed", deployment="model-beta", deployment_id="deploy-beta",
        prompt_tokens=180, cache_read_input_tokens=60, output_tokens=10, retry_index=1)
    if include_next:
        add(5, "primary",
            {"messages": 4, "tools": 2, "shared": 3, "reference": 3, "tools_match": True},
            stage="next_ordinary", deployment="model-beta", deployment_id="deploy-beta",
            prompt_tokens=200, cache_read_input_tokens=180, output_tokens=12)
    return receipts, usage


class CompactionTraceTests(unittest.TestCase):
    def test_two_summary_fixture_correlates_five_attempts_and_structural_matches(self):
        receipts, usage, raw_dispatches = standard_cycle()
        report = trace(receipts, usage)
        self.assertTrue(report["complete"])
        self.assertTrue(report["redacted"])
        self.assertEqual((report["session_count"], report["cycle_count"],
                          report["request_count"], report["attempt_count"]), (1, 1, 5, 5))
        self.assertEqual((report["usage_record_count"], report["missing_usage_count"]), (5, 0))
        self.assertEqual((report["duplicates"], report["problems"]), (0, {}))

        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(cycle["attempt_count"], 5)
        self.assertEqual(cycle["request_count"], 5)
        self.assertEqual(cycle["aliases"], ["auto"])
        self.assertEqual(
            cycle["deployments"],
            sorted([deployment_ref("model-alpha"), deployment_ref("model-beta")]),
        )
        self.assertEqual(
            cycle["deployment_ids"],
            sorted([deployment_ref("deploy-alpha"), deployment_ref("deploy-beta")]),
        )
        self.assertTrue(cycle["model_switch_detected"])
        self.assertEqual(cycle["missing_stages"], [])
        self.assertTrue(cycle["complete"])
        self.assertEqual(cycle["incomplete_reasons"], [])
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "summary", "first_resumed", "next_ordinary"],
        )
        self.assertEqual(
            [attempt["usage"]["model_changed"] for attempt in cycle["attempts"]],
            [None, False, False, True, False],
        )
        self.assertEqual(
            [attempt["usage"]["output_tokens"] for attempt in cycle["attempts"]],
            [5, 20, 25, 10, 12],
        )
        self.assertEqual(
            cycle["markers"],
            {
                "background": None,
                "background_attempts": [],
                "unused_summary": None,
                "unused_summaries": [],
                "summary_attempts": 2,
                "failed": False,
                "failed_attempts": [],
                "retried": False,
                "retried_attempts": [],
                "missing_stages": [],
                "missing_usage": False,
                "missing_response": False,
            },
        )

        attempts = cycle["attempts"]
        last_ordinary = attempts[0]
        self.assertIsNone(last_ordinary["structure"]["structure_match"])
        self.assertIs(last_ordinary["measured_cache_hit"], False)
        self.assertEqual(last_ordinary["usage"]["cache_read_input_tokens"], 0)
        self.assertEqual(last_ordinary["usage"]["cache_write_input_tokens"], 0)
        self.assertEqual(last_ordinary["usage"]["fresh_input_tokens"], 100)
        self.assertIs(last_ordinary["usage"]["cache_consistent"], True)
        self.assertEqual(last_ordinary["usage"]["latency_seconds"], 0.5)
        self.assertEqual(last_ordinary["usage"]["latency_source"], "task_meter")

        unknown_summary = attempts[1]
        self.assertEqual(unknown_summary["stage"], "summary")
        self.assertTrue(unknown_summary["structure"]["structure_match"])
        self.assertIsNone(unknown_summary["measured_cache_hit"])
        self.assertIsNone(unknown_summary["usage"]["cache_read_input_tokens"])
        self.assertEqual(unknown_summary["usage"]["cache_write_input_tokens"], 0)
        self.assertIsNone(unknown_summary["usage"]["fresh_input_tokens"])
        self.assertIsNone(unknown_summary["usage"]["cache_consistent"])
        self.assertIsNone(unknown_summary["unused"])
        self.assertIsNone(unknown_summary["background"])

        measured_summary = attempts[2]
        self.assertTrue(measured_summary["structure"]["structure_match"])
        self.assertIs(measured_summary["measured_cache_hit"], True)
        self.assertEqual(measured_summary["usage"]["cache_read_input_tokens"], 40)
        self.assertEqual(measured_summary["usage"]["fresh_input_tokens"], 60)
        self.assertEqual(measured_summary["usage"]["latency_seconds"], 0.3)
        self.assertEqual(measured_summary["usage"]["latency_source"], "http_hook")
        self.assertIsNone(measured_summary["unused"])

        first_resumed = attempts[3]
        self.assertFalse(first_resumed["structure"]["prefix_match"])
        self.assertFalse(first_resumed["structural_match"])
        self.assertIs(first_resumed["measured_cache_hit"], True)
        self.assertEqual(first_resumed["usage"]["cache_read_input_tokens"], 60)
        self.assertEqual(first_resumed["usage"]["fresh_input_tokens"], 120)
        self.assertIsNone(first_resumed["background"])
        self.assertEqual(first_resumed["usage"]["latency_seconds"], 0.4)

        next_ordinary = attempts[4]
        self.assertTrue(next_ordinary["structural_match"])
        self.assertEqual(next_ordinary["usage"]["fresh_input_tokens"], 20)
        self.assertEqual(next_ordinary["usage"]["latency_seconds"], 0.45)
        self.assertIs(next_ordinary["measured_cache_hit"], True)

        text = json.dumps(report, sort_keys=True)
        self.assertNotIn("ses_fixture", text)
        self.assertNotIn("req-fixture-", text)
        self.assertNotIn(attempt_id("fixture-1"), text)
        for raw_dispatch in raw_dispatches:
            self.assertNotIn(raw_dispatch, text)

    def test_planted_secrets_stay_out_of_redacted_trace(self):
        receipts, usage, _ = standard_cycle("PLANTED_SESSION_SECRET", "secret")
        for row in receipts:
            if "id" in row:
                row["id"] = f"PLANTED_ID_{row['id']}"
            row.update({
                "prompt": "PLANTED_PROMPT",
                "authorization": "Bearer PLANTED_BEARER",
                "path": "/Users/PLANTED_PATH",
                "cache_key": "PLANTED_CACHE",
            })
            if row.get("event") == "request":
                row["structure"] = {"messages": 6, "prompt": "PLANTED_STRUCTURE"}
        for row in usage:
            row.update({
                "prompt": "PLANTED_PROMPT",
                "messages": "PLANTED_MESSAGES",
                "cache_key": "PLANTED_CACHE",
                "authorization": "Bearer PLANTED_BEARER",
            })
        usage[0]["deployment"] = "sk-live-PLANTED_SECRET"
        usage[0]["deployment_id"] = "Bearer PLANTED_SECRET"
        report = trace(receipts, usage)
        text = json.dumps(report, sort_keys=True)
        for secret in ("PLANTED", "Bearer", "sk-live"):
            self.assertNotIn(secret, text)
        # Extra fields are ignored and the cycle remains structurally complete.
        self.assertTrue(report["complete"])
        self.assertEqual(report["sessions"][0]["cycles"][0]["attempt_count"], 5)

    def test_deployment_names_ids_and_relative_paths_emit_only_single_opaque_digests(self):
        receipts, usage, _ = standard_cycle("ses_opaque", "opaque")
        usage[0]["deployment"] = "project/file"
        usage[0]["deployment_id"] = "raw-alpha"
        report = trace(receipts, usage)
        text = json.dumps(report, sort_keys=True)
        for raw in ("project/file", "raw-alpha", "model-alpha", "deploy-alpha",
                    "model-beta", "deploy-beta"):
            self.assertNotIn(raw, text)
        cycle = report["sessions"][0]["cycles"][0]
        first = cycle["attempts"][0]["usage"]
        self.assertEqual(first["deployment"], deployment_ref("project/file"))
        self.assertEqual(first["deployment_id"], deployment_ref("raw-alpha"))
        # Each untrusted label is hashed exactly once.
        self.assertNotEqual(first["deployment_id"], deployment_ref(deployment_ref("raw-alpha")))
        self.assertIn(deployment_ref("project/file"), cycle["deployments"])
        self.assertIn(deployment_ref("raw-alpha"), cycle["deployment_ids"])

        receipts, usage, _ = standard_cycle("ses_nulls", "nulls")
        usage[0]["deployment"] = None
        usage[0]["deployment_id"] = None
        report = trace(receipts, usage)
        first = report["sessions"][0]["cycles"][0]["attempts"][0]["usage"]
        self.assertIsNone(first["deployment"])
        self.assertIsNone(first["deployment_id"])

    def test_insufficient_deployment_evidence_never_claims_no_switch(self):
        receipts, usage, _ = standard_cycle()
        for row in usage:
            row["deployment"] = "model-alpha"
        for row in usage[1:]:
            row["deployment_id"] = None
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(cycle["deployments"], [deployment_ref("model-alpha")])
        self.assertEqual(cycle["deployment_ids"], [deployment_ref("deploy-alpha")])
        self.assertIsNone(cycle["model_switch_detected"])
        self.assertTrue(all(attempt["usage"]["model_changed"] is not False
                            for attempt in cycle["attempts"]))

        receipts, usage, _ = standard_cycle()
        for row in usage[1:]:
            row["deployment"] = None
            row["deployment_id"] = None
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIsNone(cycle["model_switch_detected"])

        receipts, usage, _ = standard_cycle()
        for row in usage:
            row["deployment"] = "model-alpha"
            row["deployment_id"] = "deploy-alpha"
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIs(cycle["model_switch_detected"], False)
        self.assertEqual(
            [attempt["usage"]["model_changed"] for attempt in cycle["attempts"]],
            [None, False, False, False, False],
        )

    def test_differing_deployment_evidence_stays_detectable(self):
        receipts, usage, _ = standard_cycle()
        for row in usage:
            row["deployment"] = "raw-alpha"
        usage[3]["deployment_id"] = "raw-beta"
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIs(cycle["model_switch_detected"], True)
        self.assertIs(cycle["attempts"][3]["usage"]["model_changed"], True)
        self.assertNotIn("raw-alpha", json.dumps(report))
        self.assertNotIn("raw-beta", json.dumps(report))

        # A differing name still proves a switch when IDs are absent.
        receipts, usage, _ = standard_cycle()
        for row in usage:
            row["deployment_id"] = None
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIs(cycle["model_switch_detected"], True)
        self.assertIs(cycle["attempts"][3]["usage"]["model_changed"], True)

    def test_shared_http_latency_is_not_copied_to_multiple_attempts(self):
        session = "ses_shared_latency"
        raw_dispatch = dispatch("shared-latency")
        request_id = "shared-latency"
        receipts = [
            request_row(session, request_id, raw_dispatch, kind="compaction",
                        messages=6, tools=2, shared=6, reference=6, tools_match=True),
            response_row(session, request_id, latency_ms=900.0),
        ]
        usage = [
            usage_row(raw_dispatch, attempt_id("shared-1"), kind="compaction",
                      status="attempt_failed", prompt_tokens=10,
                      retry_index=0, fallback_depth=0),
            usage_row(raw_dispatch, attempt_id("shared-2"), kind="compaction",
                      status="succeeded", prompt_tokens=10,
                      retry_index=1, fallback_depth=0),
        ]
        report = trace(receipts, usage)
        attempts = report["sessions"][0]["cycles"][0]["attempts"]
        self.assertEqual(len(attempts), 2)
        for attempt in attempts:
            self.assertIsNone(attempt["usage"]["latency_seconds"])
            self.assertEqual(attempt["usage"]["latency_source"], "missing")
            self.assertTrue(attempt["response_recorded"])
            self.assertEqual(attempt["http_status"], 200)

        usage[0]["response_time_seconds"] = 0.2
        report = trace(receipts, usage)
        attempts = report["sessions"][0]["cycles"][0]["attempts"]
        self.assertEqual(attempts[0]["usage"]["latency_seconds"], 0.2)
        self.assertEqual(attempts[0]["usage"]["latency_source"], "task_meter")
        self.assertIsNone(attempts[1]["usage"]["latency_seconds"])
        self.assertEqual(attempts[1]["usage"]["latency_source"], "missing")

    def test_retry_marks_failed_retried_and_recovered(self):
        receipts, usage = [], []
        session = "ses_retry"

        def add(number, kind, structure, *, deployment, deployment_id, latency_ms=100.0,
                stage=None):
            raw_dispatch = dispatch(f"retry-{number}")
            request_id = f"retry-{number}"
            receipts.append(request_row(session, request_id, raw_dispatch, kind=kind,
                                       stage=stage, **structure))
            receipts.append(response_row(session, request_id, latency_ms=latency_ms))
            return raw_dispatch

        add(1, "primary",
            {"messages": 6, "tools": 2, "shared": None, "reference": None, "tools_match": None},
            deployment="model-alpha", deployment_id="deploy-alpha")
        usage.append(usage_row(
            dispatch("retry-1"), attempt_id("retry-1"), deployment="model-alpha",
            deployment_id="deploy-alpha", prompt_tokens=100, cache_read_input_tokens=0,
            cache_write_input_tokens=0, output_tokens=5, response_time_seconds=0.5,
            retry_index=0, fallback_depth=0,
        ))

        summary_dispatch = add(
            2, "compaction",
            {"messages": 6, "tools": 2, "shared": 6, "reference": 6, "tools_match": True},
            deployment="model-alpha", deployment_id="deploy-alpha",
        )
        usage.append(usage_row(
            summary_dispatch, attempt_id("retry-2-failed"), kind="compaction",
            status="attempt_failed", deployment="model-alpha", deployment_id="deploy-alpha",
            prompt_tokens=100, cache_read_input_tokens=0, cache_write_input_tokens=0,
            output_tokens=3, response_time_seconds=0.2, retry_index=0, fallback_depth=0,
        ))
        usage.append(usage_row(
            summary_dispatch, attempt_id("retry-2-succeeded"), kind="compaction",
            deployment="model-beta", deployment_id="deploy-beta",
            prompt_tokens=100, cache_read_input_tokens=40, cache_write_input_tokens=0,
            output_tokens=20, response_time_seconds=0.5, retry_index=1, fallback_depth=0,
        ))

        resumed_dispatch = add(
            3, "primary",
            {"messages": 3, "tools": 2, "shared": 1, "reference": 6, "tools_match": True},
            deployment="model-beta", deployment_id="deploy-beta", stage="first_resumed",
        )
        usage.append(usage_row(
            resumed_dispatch, attempt_id("retry-3"), deployment="model-beta",
            deployment_id="deploy-beta", prompt_tokens=180, cache_read_input_tokens=60,
            cache_write_input_tokens=0, output_tokens=10, response_time_seconds=0.4,
            retry_index=0, fallback_depth=0,
        ))
        next_dispatch = add(
            4, "primary",
            {"messages": 4, "tools": 2, "shared": 3, "reference": 3, "tools_match": True},
            deployment="model-beta", deployment_id="deploy-beta", stage="next_ordinary",
        )
        usage.append(usage_row(
            next_dispatch, attempt_id("retry-4"), deployment="model-beta",
            deployment_id="deploy-beta", prompt_tokens=200, cache_read_input_tokens=180,
            cache_write_input_tokens=0, output_tokens=12, response_time_seconds=0.45,
            retry_index=0, fallback_depth=0,
        ))

        report = trace(receipts, usage)
        self.assertTrue(report["complete"])
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(cycle["attempt_count"], 5)
        self.assertEqual(cycle["request_count"], 4)
        self.assertTrue(cycle["complete"])
        self.assertTrue(cycle["model_switch_detected"])
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "summary", "first_resumed", "next_ordinary"],
        )
        failed, succeeded = cycle["attempts"][1], cycle["attempts"][2]
        self.assertTrue(failed["failed"])
        self.assertTrue(failed["retried"])
        self.assertTrue(failed["unused"])
        self.assertEqual(failed["usage"]["status"], "failed")
        self.assertFalse(succeeded["failed"])
        self.assertTrue(succeeded["retried"])
        self.assertIsNone(succeeded["unused"])
        self.assertEqual(succeeded["usage"]["status"], "succeeded")
        self.assertEqual(cycle["markers"]["failed_attempts"], [1])
        self.assertEqual(cycle["markers"]["retried_attempts"], [1, 2])
        self.assertIs(cycle["markers"]["unused_summary"], True)
        self.assertEqual(cycle["markers"]["unused_summaries"], [1])

    def test_gateway_fallback_summary_attempt_reports_actual_deployment_once(self):
        receipts, usage, dispatches = standard_cycle()
        for row in usage:
            row.update(deployment="model-alpha", deployment_id="deploy-alpha")
        # TaskMeter's failed deployment hook can report fallback depth; its
        # success callback need not. All attempts retain the same Auto alias.
        failed = usage_row(
            dispatches[2], attempt_id("failed-fallback"), kind="compaction",
            status="attempt_failed", deployment="model-alpha", deployment_id="fallback-id",
            fallback_depth=1, cache_read_input_tokens=0, response_time_seconds=0.0,
        )
        usage.insert(2, failed)
        usage.append(dict(failed))
        usage[3].update(deployment="model-gamma", deployment_id="recovery-id")
        usage[3].pop("fallback_depth")
        for row in usage[4:6]:
            row.update(deployment="model-gamma", deployment_id="recovery-id")
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertTrue(report["complete"])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual((cycle["request_count"], cycle["attempt_count"]), (5, 6))
        self.assertEqual(cycle["aliases"], ["auto"])
        self.assertIs(cycle["model_switch_detected"], True)
        self.assertEqual(cycle["markers"]["unused_summaries"], [2])
        self.assertEqual(cycle["markers"]["retried_attempts"], [2, 3])
        rejected, recovered = cycle["attempts"][2:4]
        self.assertEqual(rejected["request"], recovered["request"])
        self.assertNotEqual(rejected["attempt"], recovered["attempt"])
        self.assertEqual(rejected["usage"]["deployment_id"], deployment_ref("fallback-id"))
        self.assertEqual(recovered["usage"]["deployment_id"], deployment_ref("recovery-id"))
        self.assertIs(rejected["usage"]["model_changed"], True)
        self.assertIs(recovered["usage"]["model_changed"], True)
        self.assertEqual(rejected["usage"]["fallback_depth"], 1)
        self.assertIsNone(recovered["usage"]["fallback_depth"])
        self.assertIs(rejected["structural_match"], True)
        self.assertIs(rejected["measured_cache_hit"], False)
        self.assertEqual(rejected["usage"]["latency_seconds"], 0.0)
        self.assertIsNone(rejected["usage"]["prompt_tokens"])
        self.assertIsNone(recovered["usage"]["latency_seconds"])
        self.assertNotIn("fallback-id", json.dumps(report))

    def test_unused_summary_and_missing_events_are_marked(self):
        receipts, usage, raw_dispatches = standard_cycle()
        mutated = without_response(copy.deepcopy(receipts), "req-fixture-3")
        mutated_usage = [row for row in copy.deepcopy(usage)
                         if row["dispatch"] != raw_dispatches[4]]
        report = trace(mutated, mutated_usage)
        self.assertFalse(report["complete"])
        cycle = report["sessions"][0]["cycles"][0]
        self.assertFalse(cycle["complete"])
        self.assertIn("missing_response", cycle["incomplete_reasons"])
        self.assertIn("missing_usage", cycle["incomplete_reasons"])
        self.assertIs(cycle["markers"]["missing_response"], True)
        self.assertIs(cycle["markers"]["missing_usage"], True)
        summary2 = cycle["attempts"][2]
        self.assertFalse(summary2["response_recorded"])
        self.assertIsNone(summary2["http_status"])
        self.assertIsNone(cycle["attempts"][1]["unused"])
        self.assertIsNone(summary2["unused"])
        next_ordinary = cycle["attempts"][4]
        self.assertTrue(next_ordinary["missing_usage"])
        self.assertEqual(next_ordinary["usage"]["status"], "missing")
        self.assertIsNone(next_ordinary["usage"]["prompt_tokens"])
        self.assertIsNone(next_ordinary["usage"]["output_tokens"])
        self.assertEqual(next_ordinary["usage"]["latency_source"], "http_hook")
        self.assertEqual(report["missing_usage_count"], 1)

    def test_rejected_summary_is_failed_even_without_a_task_meter_attempt(self):
        receipts, usage, dispatches = standard_cycle()
        receipts[3]["status"] = 422
        usage = [row for row in usage if row["dispatch"] != dispatches[1]]

        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        rejected = cycle["attempts"][1]
        self.assertFalse(report["complete"])
        self.assertEqual(rejected["http_status"], 422)
        self.assertIs(rejected["missing_usage"], True)
        self.assertIsNone(rejected["attempt"])
        self.assertIsNone(rejected["usage"]["deployment_id"])
        self.assertIsNone(rejected["measured_cache_hit"])
        self.assertIs(rejected["failed"], True)
        self.assertIs(rejected["unused"], True)
        self.assertEqual(cycle["markers"]["failed_attempts"], [1])
        self.assertEqual(cycle["markers"]["unused_summaries"], [1])

    def test_missing_summary_requests_do_not_prove_no_unused_summary(self):
        receipts, usage, _ = standard_cycle()
        receipts = receipts[:2] + receipts[6:]
        usage = usage[:1] + usage[3:]

        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertFalse(report["complete"])
        self.assertEqual(cycle["missing_stages"], ["summary"])
        self.assertEqual(cycle["markers"]["summary_attempts"], 0)
        self.assertIsNone(cycle["markers"]["unused_summary"])

    def test_missing_stage_metadata_is_unknown_and_incomplete(self):
        receipts, usage, _ = standard_cycle()
        session = "ses_fixture"
        unknown_dispatch = dispatch("unknown-stage")
        unknown_id = "req-unknown"
        # Insert the unknown-stage call after the two summaries and before the
        # first resumed call.
        insertion = next(index for index, row in enumerate(receipts)
                         if row.get("event") == "request" and row.get("id") == "req-fixture-4")
        receipts[insertion:insertion] = [
            request_row(session, unknown_id, unknown_dispatch, kind=None,
                        messages=2, tools=2, shared=1, reference=6, tools_match=True),
            response_row(session, unknown_id, latency_ms=50.0),
        ]
        usage.append(usage_row(unknown_dispatch, attempt_id("unknown-stage"),
                               kind=None, deployment="model-beta", deployment_id="deploy-beta",
                               prompt_tokens=50, cache_read_input_tokens=0,
                               cache_write_input_tokens=0, output_tokens=1,
                               response_time_seconds=0.1, retry_index=0, fallback_depth=0))

        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertFalse(report["complete"])
        self.assertEqual(cycle["missing_stages"], ["stage_metadata"])
        self.assertEqual(cycle["markers"]["missing_stages"], ["stage_metadata"])
        unknown = cycle["attempts"][3]
        self.assertEqual(unknown["stage"], "unknown")
        self.assertFalse(unknown["stage_known"])
        self.assertFalse(cycle["complete"])

    def test_ambiguous_post_compaction_continuation_is_not_guessed_from_position(self):
        session = "ses_post_compaction_ambiguity"
        receipts, usage = [], []

        def add(number, kind, structure, *, stage=None, prompt_tokens,
                cache_read=None, cache_write=None, output_tokens):
            raw_dispatch = dispatch(f"post-compaction-{number}")
            request_id = f"post-compaction-{number}"
            receipts.append(request_row(
                session, request_id, raw_dispatch, kind=kind, stage=stage, **structure,
            ))
            receipts.append(response_row(session, request_id, latency_ms=100.0))
            usage.append(usage_row(
                raw_dispatch, attempt_id(f"post-compaction-{number}"),
                kind=kind, deployment="model-alpha", deployment_id="deploy-alpha",
                prompt_tokens=prompt_tokens,
                cache_read_input_tokens=cache_read,
                cache_write_input_tokens=cache_write,
                output_tokens=output_tokens,
                response_time_seconds=0.1, retry_index=0, fallback_depth=0,
            ))

        add(1, "primary",
            {"messages": 6, "tools": 2, "shared": None, "reference": None, "tools_match": None},
            prompt_tokens=100, cache_read=0, cache_write=0, output_tokens=5)
        add(2, "compaction",
            {"messages": 6, "tools": 2, "shared": 6, "reference": 6, "tools_match": True},
            prompt_tokens=100, cache_write=0, output_tokens=20)
        # Without a stage marker this request could be either the first resumed
        # continuation of the compacted turn or a new user turn. Its structure
        # (only the system message shared with the pre-compaction reference) does
        # not distinguish them, so position alone must not choose a stage.
        add(3, "primary",
            {"messages": 3, "tools": 2, "shared": 1, "reference": 6, "tools_match": True},
            prompt_tokens=180, cache_read=60, cache_write=0, output_tokens=10)

        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        ambiguous = cycle["attempts"][-1]
        self.assertEqual(ambiguous["stage"], "unknown")
        self.assertIs(ambiguous["stage_known"], False)
        self.assertIn("stage_metadata", cycle["missing_stages"])
        self.assertIn("stage_metadata", cycle["markers"]["missing_stages"])
        self.assertFalse(cycle["complete"])
        self.assertFalse(report["complete"])
        self.assertIsNone(ambiguous["background"])
        self.assertIsNone(cycle["markers"]["unused_summary"])
        # Measured reuse stays separate from the structural comparison and is
        # still reported even when the stage is ambiguous.
        self.assertFalse(ambiguous["structural_match"])
        self.assertIs(ambiguous["measured_cache_hit"], True)
        self.assertEqual(ambiguous["usage"]["cache_read_input_tokens"], 60)

    def test_explicit_post_compaction_stages_distinguish_continuation_from_new_user_turn(self):
        session = "ses_explicit_post_compaction"
        base_receipts, base_usage = [], []

        def base(number, kind, structure):
            raw_dispatch = dispatch(f"explicit-{number}")
            request_id = f"explicit-{number}"
            base_receipts.append(request_row(
                session, request_id, raw_dispatch, kind=kind, **structure,
            ))
            base_receipts.append(response_row(session, request_id, latency_ms=100.0))
            base_usage.append(usage_row(
                raw_dispatch, attempt_id(f"explicit-{number}"), kind=kind,
                deployment="model-alpha", deployment_id="deploy-alpha",
                prompt_tokens=100, cache_read_input_tokens=0,
                cache_write_input_tokens=0, output_tokens=10,
                response_time_seconds=0.1, retry_index=0, fallback_depth=0,
            ))
            return raw_dispatch, request_id

        base(1, "primary",
             {"messages": 6, "tools": 2, "shared": None, "reference": None, "tools_match": None})
        base(2, "compaction",
             {"messages": 6, "tools": 2, "shared": 6, "reference": 6, "tools_match": True})
        _, resumed_id = base(
            3, "primary",
            {"messages": 3, "tools": 2, "shared": 1, "reference": 6, "tools_match": True},
        )
        _, next_id = base(
            4, "primary",
            {"messages": 4, "tools": 2, "shared": 3, "reference": 3, "tools_match": True},
        )

        receipts = copy.deepcopy(base_receipts)
        usage = copy.deepcopy(base_usage)
        for row in receipts:
            if row.get("event") != "request":
                continue
            if row["id"] == resumed_id:
                row["stage"] = "first_resumed"
            elif row["id"] == next_id:
                row["stage"] = "next_ordinary"
        report = trace(receipts, usage)
        self.assertTrue(report["complete"])
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "first_resumed", "next_ordinary"],
        )

        # An explicit next_ordinary call directly after the summary is a new
        # user turn: the compacted continuation stage stays missing rather than
        # being borrowed from position.
        new_turn_receipts = copy.deepcopy(base_receipts[:-2])
        new_turn_usage = copy.deepcopy(base_usage[:-1])
        for row in new_turn_receipts:
            if row.get("event") == "request" and row["id"] == resumed_id:
                row["stage"] = "next_ordinary"
        report = trace(new_turn_receipts, new_turn_usage)
        self.assertFalse(report["complete"])
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(cycle["missing_stages"], ["first_resumed"])
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "next_ordinary"],
        )

    def test_missing_next_ordinary_and_unknown_stage_status_are_reported(self):
        receipts, usage, raw_dispatches = standard_cycle()
        # Removing the whole final request yields an open cycle with a missing
        # next ordinary stage; absent background metadata remains unknown.
        truncated_receipts = copy.deepcopy(receipts[:-2])
        truncated_usage = copy.deepcopy(usage[:-1])
        report = trace(truncated_receipts, truncated_usage)
        self.assertFalse(report["complete"])
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(cycle["missing_stages"], ["next_ordinary"])
        self.assertEqual(cycle["markers"]["missing_stages"], ["next_ordinary"])
        self.assertIsNone(cycle["attempts"][3]["background"])
        self.assertIsNone(cycle["markers"]["background"])
        self.assertFalse(cycle["complete"])

        # Unknown usage status and absent deployment metadata stay unknown
        # rather than becoming a false zero or a reported model switch.
        receipts, usage, _ = standard_cycle()
        for row in usage:
            row["status"] = "unexpected"
            row["deployment"] = None
            row["deployment_id"] = None
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertFalse(report["complete"])
        self.assertIn("unknown_usage", cycle["incomplete_reasons"])
        self.assertTrue(all(attempt["usage"]["status"] == "unknown"
                            for attempt in cycle["attempts"]))
        self.assertIsNone(cycle["model_switch_detected"])
        self.assertEqual(cycle["deployments"], [])
        self.assertEqual(cycle["deployment_ids"], [])

    def test_resumed_retry_keeps_stage_and_closes_on_actual_next_turn(self):
        receipts, usage = resumed_retry_cycle()
        report = trace(receipts, usage)
        self.assertTrue(report["complete"])
        self.assertEqual(report["cycle_count"], 1)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "first_resumed", "first_resumed", "next_ordinary"],
        )
        self.assertEqual(cycle["missing_stages"], [])
        self.assertEqual(cycle["attempt_count"], 5)
        self.assertTrue(cycle["model_switch_detected"])
        self.assertEqual(
            [attempt["usage"]["model_changed"] for attempt in cycle["attempts"]],
            [None, False, True, False, False],
        )
        failed, retried = cycle["attempts"][2], cycle["attempts"][3]
        self.assertEqual(failed["http_status"], 503)
        self.assertTrue(failed["failed"])
        self.assertTrue(failed["retried"])
        self.assertEqual(failed["usage"]["status"], "failed")
        self.assertFalse(retried["failed"])
        self.assertTrue(retried["retried"])
        self.assertIsNone(retried["unused"])
        self.assertEqual(retried["usage"]["status"], "succeeded")
        self.assertEqual(cycle["markers"]["failed_attempts"], [2])
        self.assertEqual(cycle["markers"]["retried_attempts"], [2, 3])
        # A successful summary is not marked unused without explicit evidence.
        self.assertIsNone(cycle["markers"]["unused_summary"])
        self.assertIsNone(cycle["attempts"][1]["unused"])

    def test_repeated_first_resumed_without_next_turn_stays_incomplete(self):
        receipts, usage = resumed_retry_cycle(include_next=False)
        report = trace(receipts, usage)
        self.assertFalse(report["complete"])
        self.assertEqual(report["cycle_count"], 1)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "first_resumed", "first_resumed"],
        )
        self.assertEqual(cycle["missing_stages"], ["next_ordinary"])
        self.assertEqual(cycle["markers"]["missing_stages"], ["next_ordinary"])
        self.assertIn("missing_stages", cycle["incomplete_reasons"])
        self.assertFalse(cycle["complete"])
        self.assertTrue(cycle["markers"]["failed"])
        self.assertEqual(cycle["markers"]["failed_attempts"], [2])
        self.assertEqual(cycle["markers"]["retried_attempts"], [2, 3])
        self.assertIsNone(cycle["attempts"][2]["background"])
        self.assertIsNone(cycle["attempts"][3]["background"])
        self.assertIsNone(cycle["markers"]["background"])
        self.assertIsNone(cycle["markers"]["unused_summary"])

    def test_invalid_cache_fresh_input_is_unknown_and_inconsistent(self):
        receipts, usage, _ = standard_cycle()
        usage[0]["cache_read_input_tokens"] = 90
        usage[0]["cache_write_input_tokens"] = 20
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        attempt = cycle["attempts"][0]
        self.assertIsNone(attempt["usage"]["fresh_input_tokens"])
        self.assertIs(attempt["usage"]["cache_consistent"], False)
        self.assertIn("inconsistent_cache", cycle["incomplete_reasons"])
        self.assertFalse(report["complete"])

    def test_explicit_fresh_input_with_unknown_total_and_incomplete_writes(self):
        for fresh in (37, 0):
            with self.subTest(fresh=fresh):
                receipts, usage, _ = standard_cycle()
                row = usage[1]
                row.pop("prompt_tokens")
                row.pop("cache_write_input_tokens")
                row["cache_read_input_tokens"] = 120
                row["fresh_input_tokens"] = fresh
                report = trace(receipts, usage)
                attempt = report["sessions"][0]["cycles"][0]["attempts"][1]
                self.assertEqual(attempt["stage"], "summary")
                self.assertEqual(attempt["usage"]["fresh_input_tokens"], fresh)
                self.assertEqual(attempt["usage"]["cache_read_input_tokens"], 120)
                self.assertIsNone(attempt["usage"]["prompt_tokens"])
                self.assertIsNone(attempt["usage"]["cache_write_input_tokens"])
                self.assertIsNone(attempt["usage"]["cache_consistent"])

        receipts, usage, _ = standard_cycle()
        row = usage[1]
        row.pop("cache_write_input_tokens")
        row["cache_read_input_tokens"] = 40
        report = trace(receipts, usage)
        attempt = report["sessions"][0]["cycles"][0]["attempts"][1]
        self.assertIsNone(attempt["usage"]["fresh_input_tokens"])
        self.assertIsNone(attempt["usage"]["cache_consistent"])

    def test_explicit_fresh_input_rejects_inconsistent_combinations(self):
        receipts, usage, _ = standard_cycle()
        usage[0]["fresh_input_tokens"] = 50
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        attempt = cycle["attempts"][0]
        self.assertIsNone(attempt["usage"]["fresh_input_tokens"])
        self.assertIs(attempt["usage"]["cache_consistent"], False)
        self.assertIn("inconsistent_cache", cycle["incomplete_reasons"])
        self.assertFalse(report["complete"])

        receipts, usage, _ = standard_cycle()
        row = usage[1]
        row["cache_read_input_tokens"] = 80
        row.pop("cache_write_input_tokens")
        row["fresh_input_tokens"] = 37
        report = trace(receipts, usage)
        attempt = report["sessions"][0]["cycles"][0]["attempts"][1]
        self.assertIsNone(attempt["usage"]["fresh_input_tokens"])
        self.assertIs(attempt["usage"]["cache_consistent"], False)

    def test_matching_explicit_fresh_input_agrees_with_derived(self):
        receipts, usage, _ = standard_cycle()
        usage[0]["fresh_input_tokens"] = 100
        report = trace(receipts, usage)
        attempt = report["sessions"][0]["cycles"][0]["attempts"][0]
        self.assertEqual(attempt["usage"]["fresh_input_tokens"], 100)
        self.assertIs(attempt["usage"]["cache_consistent"], True)

    def test_zero_and_absent_usage_stay_distinct(self):
        session = "ses_zero"
        receipts, usage = [], []

        def add(number, kind, structure, *, deployment, deployment_id,
                request_latency=500.0, stage=None, **usage_fields):
            raw_dispatch = dispatch(f"zero-{number}")
            request_id = f"zero-{number}"
            receipts.append(request_row(session, request_id, raw_dispatch, kind=kind,
                                       stage=stage, **structure))
            receipts.append(response_row(session, request_id, latency_ms=request_latency))
            usage.append(usage_row(raw_dispatch, attempt_id(f"zero-{number}"),
                                   deployment=deployment, deployment_id=deployment_id,
                                   **usage_fields))

        add(1, "primary",
            {"messages": 1, "tools": 1, "shared": None, "reference": None, "tools_match": None},
            deployment="model-zero", deployment_id="deploy-zero",
            prompt_tokens=0, cache_read_input_tokens=0, cache_write_input_tokens=0,
            output_tokens=0, response_time_seconds=0.0, retry_index=0, fallback_depth=0)
        add(2, "compaction",
            {"messages": 1, "tools": 1, "shared": 1, "reference": 1, "tools_match": True},
            deployment="model-zero", deployment_id="deploy-zero", request_latency=0.0,
            prompt_tokens=50)
        add(3, "primary",
            {"messages": 2, "tools": 1, "shared": 0, "reference": 1, "tools_match": True},
            deployment="model-next", deployment_id="deploy-next", stage="first_resumed",
            prompt_tokens=0, cache_read_input_tokens=0, cache_write_input_tokens=0,
            output_tokens=0, response_time_seconds=0.0, retry_index=0, fallback_depth=0)
        add(4, "primary",
            {"messages": 2, "tools": 1, "shared": 1, "reference": 1, "tools_match": True},
            deployment="model-next", deployment_id="deploy-next", stage="next_ordinary",
            prompt_tokens=10, cache_write_input_tokens=0, output_tokens=1,
            response_time_seconds=0.1, retry_index=0, fallback_depth=0)

        report = trace(receipts, usage)
        self.assertTrue(report["complete"])
        cycle = report["sessions"][0]["cycles"][0]
        self.assertEqual(
            [attempt["stage"] for attempt in cycle["attempts"]],
            ["last_ordinary", "summary", "first_resumed", "next_ordinary"],
        )
        zero = cycle["attempts"][0]
        self.assertEqual(zero["usage"]["prompt_tokens"], 0)
        self.assertEqual(zero["usage"]["cache_read_input_tokens"], 0)
        self.assertEqual(zero["usage"]["cache_write_input_tokens"], 0)
        self.assertEqual(zero["usage"]["output_tokens"], 0)
        self.assertEqual(zero["usage"]["fresh_input_tokens"], 0)
        self.assertIs(zero["usage"]["cache_consistent"], True)
        self.assertIs(zero["measured_cache_hit"], False)
        self.assertEqual(zero["usage"]["latency_seconds"], 0.0)
        self.assertIsNotNone(zero["usage"]["latency_seconds"])
        self.assertEqual(zero["usage"]["latency_source"], "task_meter")

        absent = cycle["attempts"][1]
        self.assertIsNone(absent["usage"]["cache_read_input_tokens"])
        self.assertIsNone(absent["usage"]["cache_write_input_tokens"])
        self.assertIsNone(absent["usage"]["output_tokens"])
        self.assertIsNone(absent["usage"]["fresh_input_tokens"])
        self.assertIsNone(absent["usage"]["cache_consistent"])
        self.assertIsNone(absent["measured_cache_hit"])
        self.assertIsNone(absent["usage"]["retry_index"])
        self.assertIsNone(absent["usage"]["fallback_depth"])
        self.assertEqual(absent["usage"]["latency_seconds"], 0.0)
        self.assertIsNotNone(absent["usage"]["latency_seconds"])
        self.assertEqual(absent["usage"]["latency_source"], "http_hook")

        resumed_zero = cycle["attempts"][2]
        self.assertEqual(resumed_zero["usage"]["fresh_input_tokens"], 0)
        self.assertIs(resumed_zero["usage"]["cache_consistent"], True)
        self.assertIs(resumed_zero["measured_cache_hit"], False)
        self.assertEqual(resumed_zero["usage"]["latency_seconds"], 0.0)
        self.assertIsNotNone(resumed_zero["usage"]["latency_seconds"])
        self.assertEqual(resumed_zero["usage"]["latency_source"], "task_meter")

    def test_interleaved_sessions_correlate_without_cross_talk(self):
        alpha_receipts, alpha_usage, _ = standard_cycle("ses_alpha", "alpha")
        beta_receipts, beta_usage, _ = standard_cycle("ses_beta", "beta")
        # Reuse request-local IDs across sessions: only the session-local pair
        # may join a response to its request.
        for row in alpha_receipts + beta_receipts:
            if "id" in row:
                row["id"] = row["id"].rsplit("-", 1)[-1]
        receipts, usage = [], []
        for left, right in zip(alpha_receipts, beta_receipts):
            receipts.extend([left, right])
        for left, right in zip(alpha_usage, beta_usage):
            usage.extend([left, right])

        report = trace(receipts, usage)
        self.assertTrue(report["complete"])
        self.assertEqual((report["session_count"], report["cycle_count"],
                          report["request_count"], report["attempt_count"]), (2, 2, 10, 10))
        sessions = report["sessions"]
        self.assertNotEqual(sessions[0]["session"], sessions[1]["session"])
        self.assertNotIn("ses_alpha", json.dumps(report))
        self.assertNotIn("ses_beta", json.dumps(report))
        for session in sessions:
            self.assertEqual(session["attempt_count"], 5)
            cycle = session["cycles"][0]
            self.assertTrue(cycle["complete"])
            self.assertEqual(
                [attempt["stage"] for attempt in cycle["attempts"]],
                ["last_ordinary", "summary", "summary", "first_resumed", "next_ordinary"],
            )
            self.assertEqual(cycle["markers"]["background_attempts"], [])
            self.assertEqual(cycle["markers"]["unused_summaries"], [])
            self.assertIsNone(cycle["markers"]["background"])
            self.assertIsNone(cycle["markers"]["unused_summary"])
            self.assertEqual(
                cycle["deployments"],
                sorted([deployment_ref("model-alpha"), deployment_ref("model-beta")]),
            )

    def test_explicit_unused_and_background_evidence_are_preserved(self):
        receipts, usage, _ = standard_cycle()
        for row in receipts:
            if row.get("event") != "request":
                continue
            if row["id"] == "req-fixture-2":
                row["unused"] = True
            elif row["id"] == "req-fixture-4":
                row["background"] = True
            elif row["id"] == "req-fixture-5":
                row["background"] = False
        usage[2]["unused"] = False
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIs(cycle["markers"]["background"], True)
        self.assertEqual(cycle["markers"]["background_attempts"], [3])
        self.assertIs(cycle["markers"]["unused_summary"], True)
        self.assertEqual(cycle["markers"]["unused_summaries"], [1])
        self.assertIs(cycle["attempts"][1]["unused"], True)
        self.assertIs(cycle["attempts"][2]["unused"], False)
        self.assertIs(cycle["attempts"][3]["background"], True)
        self.assertIs(cycle["attempts"][4]["background"], False)
        self.assertIsNone(cycle["attempts"][0]["background"])

        known_receipts, known_usage, _ = standard_cycle()
        for row in known_receipts:
            if row.get("event") == "request":
                row["background"] = False
        for row in known_usage:
            row["unused"] = False
        report = trace(known_receipts, known_usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIs(cycle["markers"]["background"], False)
        self.assertEqual(cycle["markers"]["background_attempts"], [])
        self.assertIs(cycle["markers"]["unused_summary"], False)
        self.assertEqual(cycle["markers"]["unused_summaries"], [])
        self.assertTrue(all(attempt["background"] is False
                            for attempt in cycle["attempts"]))
        self.assertTrue(all(attempt["unused"] is False
                            for attempt in cycle["attempts"]))

    def test_partial_evidence_never_guesses_markers(self):
        receipts, usage, _ = standard_cycle()
        for row in receipts:
            if row.get("event") == "request" and row["id"] == "req-fixture-1":
                row["background"] = False
        usage[1]["unused"] = False
        report = trace(receipts, usage)
        cycle = report["sessions"][0]["cycles"][0]
        self.assertIsNone(cycle["markers"]["background"])
        self.assertEqual(cycle["markers"]["background_attempts"], [])
        self.assertIsNone(cycle["markers"]["unused_summary"])
        self.assertEqual(cycle["markers"]["unused_summaries"], [])
        self.assertIs(cycle["attempts"][0]["background"], False)
        self.assertIsNone(cycle["attempts"][1]["background"])
        self.assertIs(cycle["attempts"][1]["unused"], False)
        self.assertIsNone(cycle["attempts"][2]["unused"])

    def test_duplicates_problems_orphans_and_unmatched_attempts(self):
        receipts, usage, _ = standard_cycle()
        duplicated_receipts = copy.deepcopy(receipts) + [copy.deepcopy(receipts[0])]
        duplicated_usage = copy.deepcopy(usage) + [copy.deepcopy(usage[0])]
        report = trace(duplicated_receipts, duplicated_usage)
        self.assertTrue(report["complete"])
        self.assertEqual(report["duplicates"], 2)
        self.assertEqual(report["problems"], {})

        conflicting_receipts = copy.deepcopy(receipts)
        conflicting_receipts.append(dict(conflicting_receipts[0], messages=99))
        conflicting_usage = copy.deepcopy(usage)
        conflicting_usage.append(dict(conflicting_usage[0], output_tokens=999))
        report = trace(conflicting_receipts, conflicting_usage)
        self.assertFalse(report["complete"])
        self.assertEqual(report["problems"]["conflicting_receipt"], 1)
        self.assertEqual(report["problems"]["conflicting_attempt"], 1)

        orphan_receipts = copy.deepcopy(receipts) + [
            response_row("ses_fixture", "unknown-request", status=200)
        ]
        unmatched_dispatch = dispatch("unmatched")
        unmatched_usage = copy.deepcopy(usage) + [
            usage_row(unmatched_dispatch, attempt_id("unmatched"))
        ]
        report = trace(orphan_receipts, unmatched_usage)
        self.assertFalse(report["complete"])
        self.assertEqual(report["problems"]["orphan_response"], 1)
        self.assertEqual(report["problems"]["unmatched_attempt"], 1)

    def test_cli_reports_complete_and_incomplete_exit_status(self):
        receipts, usage, _ = standard_cycle()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            receipt_path = root / "compaction.jsonl"
            usage_path = root / "usage.jsonl"
            receipt_path.write_text("".join(json.dumps(row) + "\n" for row in receipts),
                                    encoding="utf-8")
            usage_path.write_text("".join(json.dumps(row) + "\n" for row in usage),
                                  encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                status = main([str(receipt_path), str(usage_path)])
            self.assertEqual(status, 0)
            report = json.loads(output.getvalue())
            self.assertTrue(report["complete"])
            self.assertTrue(report["redacted"])

            usage_path.write_text("".join(json.dumps(row) + "\n" for row in usage[:-1]),
                                  encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                status = main([str(receipt_path), str(usage_path)])
            self.assertEqual(status, 1)
            report = json.loads(output.getvalue())
            self.assertFalse(report["complete"])

    def test_cli_reports_ambiguous_post_compaction_stages_as_incomplete(self):
        receipts, usage, _ = standard_cycle("ses_cli_ambiguous", "cli-ambiguous")
        for row in receipts:
            if (row.get("event") == "request"
                    and row["id"] in ("req-cli-ambiguous-4", "req-cli-ambiguous-5")):
                row.pop("stage", None)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            receipt_path = root / "compaction.jsonl"
            usage_path = root / "usage.jsonl"
            receipt_path.write_text("".join(json.dumps(row) + "\n" for row in receipts),
                                    encoding="utf-8")
            usage_path.write_text("".join(json.dumps(row) + "\n" for row in usage),
                                  encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                status = main([str(receipt_path), str(usage_path)])
            self.assertEqual(status, 1)
            text = output.getvalue()
            report = json.loads(text)
            self.assertFalse(report["complete"])
            self.assertTrue(report["redacted"])
            cycle = report["sessions"][0]["cycles"][0]
            self.assertIn("stage_metadata", cycle["missing_stages"])
            self.assertEqual(
                [attempt["stage"] for attempt in cycle["attempts"]],
                ["last_ordinary", "summary", "summary", "unknown", "unknown"],
            )
            self.assertNotIn("ses_cli_ambiguous", text)
            self.assertNotIn("req-cli-ambiguous-", text)


if __name__ == "__main__":
    unittest.main()
