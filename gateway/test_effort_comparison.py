"""Offline and loopback regressions for the bounded effort comparison runner."""

from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from effort_comparison import (
    ARMS,
    FIXTURES,
    MAX_OUTPUT_TOKENS,
    MAX_PROMPT_BYTES,
    MAX_REQUESTS,
    MAX_REPEATS,
    build_request,
    comparison,
    fixture_digest,
    http_json,
    main,
    plan,
    run_live,
    score_response,
    summarize,
    usage_from_response,
    validate_endpoint,
    validate_output_path,
    write_private,
)


def fake_response(payload):
    """Return a strict JSON answer matching the fixture prompt and arm."""
    content = payload["messages"][0]["content"]
    expected = None
    for fixture in FIXTURES:
        for turn in fixture.turns:
            if content.startswith(turn.prompt):
                expected = turn.expected
                break
        if expected is not None:
            break
    if expected is None:
        raise AssertionError("Unexpected prompt in fake request")
    automatic = "metadata" in payload
    return {
        "model": "reported/auto",
        "reasoning_effort": payload.get("reasoning_effort"),
        "choices": [{
            "message": {"content": json.dumps({"answer": expected})},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": 8,
            "completion_tokens": 10 if automatic else 20,
            "prompt_tokens_details": {"cached_tokens": 1 if automatic else 2},
            "cache_creation_tokens": 0,
            "completion_tokens_details": {"reasoning_tokens": 2 if automatic else 4},
        },
    }


def successful_request(calls):
    def request(endpoint, path, key, payload=None, headers=None, timeout=60):
        calls.append({
            "endpoint": endpoint,
            "path": path,
            "key": key,
            "payload": payload,
            "headers": headers,
            "timeout": timeout,
        })
        if path == "/models":
            return {"data": [{"id": "auto"}]}, {}
        if path == "/chat/completions":
            return fake_response(payload), {"x-litellm-model-id": "deployment.fixture"}
        raise AssertionError(path)
    return request


class PlanAndRequestTests(unittest.TestCase):
    def test_plan_is_offline_bounded_and_reproducible(self):
        first = plan(repeats=2, max_output_tokens=MAX_OUTPUT_TOKENS, timeout=120)
        second = plan(repeats=2, max_output_tokens=MAX_OUTPUT_TOKENS, timeout=120)
        self.assertEqual(first, second)
        self.assertEqual(first["scope"], "effort-comparison")
        self.assertEqual(first["arms"], list(ARMS))
        self.assertEqual(first["request_count"], 24)
        self.assertEqual(first["max_requests"], MAX_REQUESTS)
        self.assertEqual(first["max_prompt_bytes"] <= MAX_PROMPT_BYTES, True)
        self.assertEqual(first["fixture_sha256"], fixture_digest())
        self.assertEqual(len(first["fixtures"]), len(FIXTURES))
        self.assertEqual(sum(row["turns"] for row in first["fixtures"]), 6)
        self.assertIn("--levels", first["note"])
        self.assertEqual(first["baseline_mode"], "explicit_request")
        self.assertEqual(first["levels"], None)
        self.assertEqual(first["mode"], "gateway_callback_unverified")
        self.assertEqual(first["automatic_mode"], "gateway_callback_unverified")
        self.assertTrue(any("--levels low,medium,high" in line
                            for line in first["directions"]))

    def test_plan_with_declared_levels_selects_locally_before_activation(self):
        first = plan(levels="low,medium,high")
        second = plan(levels=("low", "medium", "high"))
        self.assertEqual(first, second)
        self.assertEqual(first["levels"], ["low", "medium", "high"])
        self.assertEqual(first["deployment_mode"], "effort")
        self.assertEqual(first["mode"], "local_decide")
        self.assertEqual(first["automatic_mode"], "local_decide")
        self.assertEqual(first["request_count"], 12)
        self.assertTrue(any("no gateway callback is required" in line
                            for line in first["directions"]))

    def test_plan_rejects_out_of_bounds_values(self):
        for kwargs in (
            {"repeats": 0},
            {"repeats": MAX_REPEATS + 1},
            {"max_output_tokens": 15},
            {"max_output_tokens": MAX_OUTPUT_TOKENS + 1},
            {"timeout": 0},
            {"timeout": 121},
            {"baseline_effort": "unsupported"},
            {"levels": ""},
            {"levels": "low,unsupported"},
            {"levels": "low,low"},
            {"levels": 3},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    plan(**kwargs)

    def test_build_request_isolates_arms_and_keeps_evidence_explicit(self):
        fixture = FIXTURES[4]
        turn = fixture.turns[0]
        common = {
            "fixture": fixture,
            "turn": turn,
            "model": "auto",
            "baseline_effort": "high",
            "max_output_tokens": 96,
            "repeat": 0,
            "assignment_index": 1,
            "nonce": "run-nonce",
        }
        baseline, baseline_headers, baseline_session, baseline_task = build_request(
            arm="baseline", **common)
        automatic, automatic_headers, automatic_session, automatic_task = build_request(
            arm="automatic", **common)
        self.assertEqual(baseline["reasoning_effort"], "high")
        self.assertNotIn("metadata", baseline)
        self.assertNotIn("reasoning_effort", automatic)
        self.assertEqual(
            automatic["metadata"]["effort_evidence"],
            {"uncertainty": 0.9, "risk": 0.9, "constraints": 0.9, "failures": 0},
        )
        self.assertEqual(baseline["max_tokens"], 96)
        self.assertRegex(baseline_session, r"^ses_[a-f0-9]{24}$")
        self.assertRegex(baseline_task, r"^[a-f0-9]{32}$")
        self.assertEqual(baseline_headers["x-local-session"], baseline_session)
        self.assertNotIn("x-litellm-session-id", baseline_headers)
        self.assertNotIn("x-litellm-session-id", automatic_headers)
        self.assertEqual(baseline_headers["x-local-assignment"], baseline_task)
        self.assertNotEqual(baseline_session, automatic_session)
        self.assertNotEqual(baseline_task, automatic_task)
        self.assertEqual(automatic_headers["x-local-task"], automatic_task)
        changed = build_request(arm="automatic", **{**common, "assignment_index": 2})
        self.assertNotEqual(automatic_task, changed[3])
        with self.assertRaises(ValueError):
            build_request(arm="unknown", **common)

    def test_build_request_marks_failure_signal(self):
        fixture = FIXTURES[3]
        payload, headers, _, _ = build_request(
            fixture=fixture,
            turn=fixture.turns[0],
            arm="automatic",
            model="auto",
            baseline_effort="high",
            max_output_tokens=128,
            repeat=0,
            assignment_index=1,
        )
        self.assertEqual(payload["metadata"]["effort_evidence"]["failures"], 2)
        self.assertEqual(headers["x-local-tool-failures"], "2")

    def test_build_request_uses_local_decide_for_declared_levels(self):
        expected = {
            "routine_edit": "low",
            "ambiguous_request": "medium",
            "architecture_decision": "high",
            "failed_verification": "medium",
        }
        for fixture in FIXTURES:
            if fixture.id not in expected:
                continue
            with self.subTest(fixture=fixture.id):
                payload, _headers, _session, _task = build_request(
                    fixture=fixture,
                    turn=fixture.turns[0],
                    arm="automatic",
                    model="known-capable",
                    baseline_effort="high",
                    max_output_tokens=128,
                    repeat=0,
                    assignment_index=1,
                    levels="low,medium,high",
                )
                self.assertEqual(payload["reasoning_effort"], expected[fixture.id])
                self.assertIn("metadata", payload)
                self.assertEqual(payload["metadata"]["effort_evidence"],
                                 {"uncertainty": fixture.turns[0].evidence.uncertainty,
                                  "risk": fixture.turns[0].evidence.risk,
                                  "constraints": fixture.turns[0].evidence.constraints,
                                  "failures": fixture.turns[0].evidence.failures})
        with self.assertRaises(ValueError):
            build_request(
                fixture=FIXTURES[0],
                turn=FIXTURES[0].turns[0],
                arm="automatic",
                model="auto",
                baseline_effort="high",
                max_output_tokens=128,
                repeat=0,
                assignment_index=1,
                levels="low,unknown",
            )

    def test_build_request_scopes_go_allowlist_when_sending_declared_reasoning_effort(self):
        for model in ("opencode-go-minimax-m4", "opencode_go/minimax-m4"):
            for arm in ARMS:
                with self.subTest(model=model, arm=arm):
                    payload, headers, session, _task = build_request(
                        fixture=FIXTURES[0],
                        turn=FIXTURES[0].turns[0],
                        arm=arm,
                        model=model,
                        baseline_effort="high",
                        max_output_tokens=128,
                        repeat=0,
                        assignment_index=1,
                        levels="low,medium,high",
                    )
                    self.assertIn("reasoning_effort", payload)
                    self.assertEqual(payload["allowed_openai_params"],
                                     ["reasoning_effort"])
                    self.assertEqual(headers["x-local-session"], session)
                    self.assertEqual(headers["x-litellm-session-id"], session)

    def test_build_request_does_not_globally_allowlist_or_drop_reasoning_effort(self):
        for model in ("auto", "openai/shared"):
            for arm in ARMS:
                with self.subTest(model=model, arm=arm):
                    payload, headers, _session, _task = build_request(
                        fixture=FIXTURES[0],
                        turn=FIXTURES[0].turns[0],
                        arm=arm,
                        model=model,
                        baseline_effort="high",
                        max_output_tokens=128,
                        repeat=0,
                        assignment_index=1,
                        levels="low,medium,high",
                    )
                    self.assertIn("reasoning_effort", payload)
                    self.assertNotIn("allowed_openai_params", payload)
                    self.assertNotIn("x-litellm-session-id", headers)

        automatic, headers, _session, _task = build_request(
            fixture=FIXTURES[0],
            turn=FIXTURES[0].turns[0],
            arm="automatic",
            model="opencode-go-minimax-m4",
            baseline_effort="high",
            max_output_tokens=128,
            repeat=0,
            assignment_index=1,
        )
        self.assertNotIn("reasoning_effort", automatic)
        self.assertNotIn("allowed_openai_params", automatic)
        self.assertNotIn("x-litellm-session-id", headers)

        baseline, _headers, _session, _task = build_request(
            fixture=FIXTURES[0],
            turn=FIXTURES[0].turns[0],
            arm="baseline",
            model="opencode-go-minimax-m4",
            baseline_effort="high",
            max_output_tokens=128,
            repeat=0,
            assignment_index=1,
        )
        self.assertEqual(baseline["reasoning_effort"], "high")
        self.assertNotIn("allowed_openai_params", baseline)
        self.assertNotIn("x-litellm-session-id", _headers)


class ScoringAndSummaryTests(unittest.TestCase):
    def test_score_response_reuses_strict_json_outcomes(self):
        expected = "B"
        good = {"choices": [{"message": {"content": '{"answer": "B"}'}, "finish_reason": "stop"}]}
        self.assertEqual(score_response(good, expected), ("pass", True))
        wrong = {"choices": [{"message": {"content": '{"answer": "A"}'}, "finish_reason": "stop"}]}
        self.assertEqual(score_response(wrong, expected), ("wrong_answer", False))
        invalid = {"choices": [{"message": {"content": "B"}, "finish_reason": "stop"}]}
        self.assertEqual(score_response(invalid, expected), ("invalid_json", False))
        truncated = {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
        self.assertEqual(score_response(truncated, expected), ("output_limit", False))
        for malformed in (None, {}, {"choices": []}, {"choices": [None]},
                          {"choices": [{"message": None}]}):
            with self.subTest(malformed=malformed):
                self.assertEqual(score_response(malformed, expected), ("invalid_response", False))

    def test_usage_projection_keeps_reported_tokens_and_latency(self):
        payload = {
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 7,
                "prompt_tokens_details": {"cached_tokens": 3, "cache_creation_tokens": 2},
                "completion_tokens_details": {"reasoning_tokens": 4},
            }
        }
        self.assertEqual(usage_from_response(payload, 1.5), {
            "prompt_tokens": 12,
            "cache_read_input_tokens": 3,
            "cache_write_input_tokens": 2,
            "output_tokens": 7,
            "reasoning_tokens": 4,
            "response_time_seconds": 1.5,
        })
        bad = {"usage": {"prompt_tokens": -1, "completion_tokens": float("nan")}}
        self.assertEqual(usage_from_response(bad, 0.5), {"response_time_seconds": 0.5})

    def test_summary_distinguishes_quality_latency_and_missing_usage(self):
        rows = [
            {"arm": "baseline", "status": 200, "pass": True,
             "usage": {"output_tokens": 20, "reasoning_tokens": 4, "response_time_seconds": 1.0}},
            {"arm": "automatic", "status": 200, "pass": False,
             "usage": {"output_tokens": 10, "reasoning_tokens": 2, "response_time_seconds": 2.0}},
        ]
        arms = summarize(rows)
        self.assertEqual(arms["baseline"]["quality_rate"], 1.0)
        self.assertEqual(arms["automatic"]["quality_rate"], 0.0)
        self.assertEqual(arms["baseline"]["latency_seconds"]["mean"], 1.0)
        self.assertEqual(arms["automatic"]["latency_seconds"]["mean"], 2.0)
        deltas = comparison(arms)
        self.assertEqual(deltas["quality_rate_delta"], -1.0)
        self.assertEqual(deltas["mean_latency_seconds_delta"], 1.0)
        self.assertEqual(deltas["output_tokens_delta"], -10)
        self.assertEqual(deltas["reasoning_tokens_delta"], -2)

        missing = [
            {"arm": "baseline", "status": 200, "pass": True, "usage": {}},
            {"arm": "automatic", "status": 200, "pass": True,
             "usage": {"output_tokens": 5, "response_time_seconds": 1.0}},
        ]
        partial = summarize(missing)
        self.assertEqual(partial["baseline"]["usage"]["output_tokens"]["sum"], None)
        self.assertEqual(partial["baseline"]["usage"]["output_tokens"]["known_count"], 0)
        self.assertEqual(partial["baseline"]["quality_rate"], 1.0)
        self.assertEqual(comparison(partial)["output_tokens_delta"], None)


class ValidationAndTransportTests(unittest.TestCase):
    def test_endpoint_validation(self):
        self.assertEqual(validate_endpoint("http://127.0.0.1:4412/v1"),
                         "http://127.0.0.1:4412/v1")
        self.assertEqual(validate_endpoint("https://gateway.example/v1"),
                         "https://gateway.example/v1")
        for endpoint in (
            "",
            "http://gateway.example/v1",
            "http://127.0.0.1:4412/v1?x=1",
            "http://127.0.0.1:4412/v1#fragment",
            "http://user:pass@127.0.0.1:4412/v1",
            "ftp://127.0.0.1:4412/v1",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    validate_endpoint(endpoint)

    def test_private_output_is_exclusive_and_private(self):
        with TemporaryDirectory(prefix="effort-comparison-") as tmp:
            root = Path(tmp)
            target = root / "report.json"
            write_private(target, '{"ok":true}\n')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(target.read_text(), '{"ok":true}\n')
            with self.assertRaises(ValueError):
                write_private(target, "replacement")
            with self.assertRaises(ValueError):
                validate_output_path(root / "missing" / "report.json")
            with self.assertRaises(ValueError):
                validate_output_path(root)

    def test_http_json_uses_bearer_and_rejects_redirect(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.server.seen.append((self.command, self.path,
                                         self.headers.get("Authorization")))
                if self.server.redirect:
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.end_headers()
                    return
                body = json.dumps({"data": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                size = int(self.headers["Content-Length"])
                body = json.loads(self.rfile.read(size))
                self.server.seen.append((self.command, self.path, body,
                                         self.headers["Content-Type"]))
                payload = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.seen = []
            server.redirect = False
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}/v1"
                data, headers = http_json(endpoint, "/models", "secret")
                self.assertEqual(data, {"data": []})
                self.assertIn("Content-Type", headers)
                self.assertEqual(server.seen[-1][2], "Bearer secret")
                data, _ = http_json(endpoint, "/chat/completions", "secret",
                                    payload={"model": "auto"}, headers={"x-local-kind": "primary"})
                self.assertEqual(data, {"ok": True})
                self.assertEqual(server.seen[-1][2], {"model": "auto"})
                server.redirect = True
                with self.assertRaises(HTTPError) as raised:
                    http_json(endpoint, "/models", "secret")
                self.assertEqual(raised.exception.code, 302)
            finally:
                server.shutdown()
                server.server_close()


class LiveRunnerTests(unittest.TestCase):
    def test_live_run_collects_local_decide_comparison_before_activation(self):
        calls = []
        report = run_live(
            endpoint="http://127.0.0.1:4412/v1",
            model="auto",
            key="secret-key",
            baseline_effort="high",
            levels="low,medium,high",
            repeats=1,
            max_output_tokens=64,
            timeout=30,
            request=successful_request(calls),
        )
        self.assertEqual(len(calls), 13)
        self.assertEqual(sum(call["path"] == "/chat/completions" for call in calls), 12)
        self.assertEqual(sum(call["path"] == "/models" for call in calls), 1)
        self.assertTrue(all(call["key"] == "secret-key" for call in calls))
        self.assertTrue(all(call["payload"]["max_tokens"] == 64
                            for call in calls if call["path"] == "/chat/completions"))
        self.assertTrue(all(call["payload"]["num_retries"] == 0
                            for call in calls if call["path"] == "/chat/completions"))
        self.assertEqual(report["request_count"], 12)
        self.assertEqual(report["attempted_requests"], 12)
        self.assertEqual(report["completed_requests"], 12)
        self.assertIsNone(report["stopped_early"])
        self.assertEqual(report["levels"], ["low", "medium", "high"])
        self.assertEqual(report["mode"], "local_decide")
        self.assertEqual(report["automatic_mode"], "local_decide")
        self.assertEqual(report["baseline_mode"], "explicit_request")
        self.assertEqual(report["deployment_mode"], "effort")
        self.assertTrue(report["conclusive"])
        self.assertEqual(report["status"], "conclusive")
        self.assertEqual(report["inconclusive_reasons"], [])
        self.assertEqual(report["arms"]["baseline"]["quality_rate"], 1.0)
        self.assertEqual(report["arms"]["automatic"]["quality_rate"], 1.0)
        self.assertEqual(report["comparison"]["quality_rate_delta"], 0.0)
        self.assertEqual(report["comparison"]["output_tokens_delta"], -60)
        self.assertEqual(report["comparison"]["reasoning_tokens_delta"], -12)
        self.assertEqual(report["arms"]["baseline"]["usage"]["output_tokens"]["sum"], 120)
        self.assertEqual(report["arms"]["automatic"]["usage"]["output_tokens"]["sum"], 60)
        self.assertEqual(report["arms"]["baseline"]["selection_proven_count"], 6)
        self.assertEqual(report["arms"]["automatic"]["selection_proven_count"], 6)
        rows = report["rows"]
        self.assertEqual(len(rows), 12)
        self.assertEqual({row["arm"] for row in rows}, set(ARMS))
        self.assertTrue(all(row["confirmed_effort"] is None for row in rows))
        self.assertTrue(all(row["selection_proven"] is True for row in rows))
        self.assertTrue(all(row["deployment_id"] == "deployment.fixture" for row in rows))
        self.assertTrue(all(row["reported_model"] == "reported/auto" for row in rows))
        baseline = [row for row in rows if row["arm"] == "baseline"]
        automatic = [row for row in rows if row["arm"] == "automatic"]
        self.assertTrue(all(row["requested_effort"] == "high" for row in baseline))
        self.assertTrue(all(row["selected_effort"] is None for row in baseline))
        self.assertTrue(all(row["expected_effort"] == "high" for row in baseline))
        self.assertTrue(all(row["observed_effort"] == "high" for row in baseline))
        self.assertTrue(all(row["mode"] == "explicit_request" for row in baseline))
        expected_automatic = {
            ("routine_edit", 1): "low",
            ("ambiguous_request", 1): "medium",
            ("architecture_decision", 1): "high",
            ("failed_verification", 1): "medium",
            ("planning_handoff", 1): "high",
            ("planning_handoff", 2): "low",
        }
        for row in automatic:
            chosen = expected_automatic[(row["fixture"], row["turn"])]
            self.assertEqual(row["selected_effort"], chosen)
            self.assertEqual(row["requested_effort"], chosen)
            self.assertEqual(row["expected_effort"], chosen)
            self.assertEqual(row["observed_effort"], chosen)
            self.assertEqual(row["mode"], "local_decide")
        auto_calls = [call for call in calls
                      if call["path"] == "/chat/completions"
                      and "metadata" in call["payload"]]
        self.assertTrue(any("x-local-tool-failures" in headers for headers in
                            (call["headers"] for call in auto_calls)))
        self.assertTrue(all("reasoning_effort" in call["payload"] for call in auto_calls))
        chat_calls = [call for call in calls if call["path"] == "/chat/completions"]
        self.assertTrue(all("x-litellm-session-id" not in call["headers"]
                            for call in chat_calls))
        self.assertTrue(all("allowed_openai_params" not in call["payload"]
                            for call in chat_calls))
        serialized = json.dumps(report, sort_keys=True)
        self.assertNotIn("secret-key", serialized)
        self.assertNotIn("A user says 'make the report faster'", serialized)
        self.assertNotIn("Change `limit = 1`", serialized)

    def test_live_run_adds_scoped_go_allowlist_with_declared_levels(self):
        calls = []

        def go_request(endpoint, path, key, payload=None, headers=None, timeout=60):
            calls.append({"path": path, "payload": payload, "headers": headers})
            if path == "/models":
                return {"data": [{"id": "opencode-go-minimax-m4"}]}, {}
            return fake_response(payload), {"x-litellm-model-id": "deployment.fixture"}

        report = run_live(
            endpoint="http://127.0.0.1:4412/v1",
            model="opencode-go-minimax-m4",
            key="secret-key",
            baseline_effort="high",
            levels="low,medium,high",
            request=go_request,
        )
        self.assertTrue(report["conclusive"])
        chat_calls = [call for call in calls if call["path"] == "/chat/completions"]
        self.assertEqual(len(chat_calls), 12)
        self.assertTrue(all(call["payload"]["allowed_openai_params"]
                            == ["reasoning_effort"] for call in chat_calls))
        self.assertTrue(all(call["headers"]["x-litellm-session-id"]
                            == call["headers"]["x-local-session"]
                            for call in chat_calls))

    def test_live_run_without_levels_is_honest_and_inconclusive(self):
        calls = []
        report = run_live(
            endpoint="http://127.0.0.1:4412/v1",
            model="auto",
            key="secret-key",
            baseline_effort="high",
            request=successful_request(calls),
        )
        self.assertEqual(report["mode"], "gateway_callback_unverified")
        self.assertEqual(report["automatic_mode"], "gateway_callback_unverified")
        self.assertEqual(report["levels"], None)
        self.assertEqual(report["deployment_mode"], "unknown")
        self.assertFalse(report["conclusive"])
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("automatic_selection_not_declared",
                      report["inconclusive_reasons"])
        self.assertIn("selection_not_proven", report["inconclusive_reasons"])
        automatic = [row for row in report["rows"] if row["arm"] == "automatic"]
        self.assertTrue(all(row["selected_effort"] is None for row in automatic))
        self.assertTrue(all(row["requested_effort"] is None for row in automatic))
        self.assertTrue(all(row["mode"] == "gateway_callback_unverified"
                            for row in automatic))
        self.assertTrue(all(row["selection_proven"] is False for row in automatic))
        self.assertTrue(all(row["confirmed_effort"] is None for row in report["rows"]))
        auto_calls = [call for call in calls
                      if call["path"] == "/chat/completions"
                      and "metadata" in call["payload"]]
        self.assertTrue(all("reasoning_effort" not in call["payload"]
                            for call in auto_calls))

    def test_live_run_inconclusive_when_provider_does_not_report_effort(self):
        def missing_effort(endpoint, path, key, payload=None, headers=None, timeout=60):
            if path == "/models":
                return {"data": [{"id": "auto"}]}, {}
            response = fake_response(payload)
            response.pop("reasoning_effort", None)
            return response, {"x-litellm-model-id": "deployment.fixture"}

        report = run_live(
            endpoint="http://127.0.0.1:4412/v1",
            model="auto",
            key="secret-key",
            baseline_effort="high",
            levels="low,medium,high",
            request=missing_effort,
        )
        self.assertFalse(report["conclusive"])
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("provider_effort_not_reported", report["inconclusive_reasons"])
        self.assertIn("selection_not_proven", report["inconclusive_reasons"])
        self.assertTrue(all(row["observed_effort"] is None for row in report["rows"]))
        self.assertTrue(all(row["selection_issue"] == "provider_effort_not_reported"
                            for row in report["rows"]))
        self.assertTrue(all(row["selection_proven"] is False for row in report["rows"]))

    def test_live_run_inconclusive_when_provider_reports_different_effort(self):
        def wrong_effort(endpoint, path, key, payload=None, headers=None, timeout=60):
            if path == "/models":
                return {"data": [{"id": "auto"}]}, {}
            response = fake_response(payload)
            response["reasoning_effort"] = "max"
            return response, {"x-litellm-model-id": "deployment.fixture"}

        report = run_live(
            endpoint="http://127.0.0.1:4412/v1",
            model="auto",
            key="secret-key",
            baseline_effort="high",
            levels="low,medium,high",
            request=wrong_effort,
        )
        self.assertFalse(report["conclusive"])
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("provider_effort_mismatch", report["inconclusive_reasons"])
        self.assertTrue(all(row["observed_effort"] == "max" for row in report["rows"]))
        self.assertTrue(all(row["selection_issue"] == "provider_effort_mismatch"
                            for row in report["rows"]))
        self.assertTrue(all(row["confirmed_effort"] is None for row in report["rows"]))

    def test_live_run_preflight_and_bounds_never_call_chat(self):
        with self.assertRaises(ValueError):
            run_live(endpoint="http://gateway.example/v1", model="auto", key="key",
                     baseline_effort="high")
        with self.assertRaises(ValueError):
            run_live(endpoint="http://127.0.0.1:4412/v1", model="auto extra", key="key",
                     baseline_effort="high")
        with self.assertRaises(ValueError):
            run_live(endpoint="http://127.0.0.1:4412/v1", model="auto", key=" ",
                     baseline_effort="high")
        with self.assertRaises(ValueError):
            run_live(endpoint="http://127.0.0.1:4412/v1", model="auto", key="key",
                     baseline_effort="high", repeats=99)

        calls = []

        def models_only(endpoint, path, key, payload=None, headers=None, timeout=60):
            calls.append(path)
            return {"data": [{"id": "other"}]}, {}

        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            run_live(endpoint="http://127.0.0.1:4412/v1", model="auto", key="key",
                     baseline_effort="high", request=models_only)
        self.assertEqual(calls, ["/models"])

        def failing_models(endpoint, path, key, payload=None, headers=None, timeout=60):
            raise OSError("offline")

        with self.assertRaisesRegex(RuntimeError, "model list"):
            run_live(endpoint="http://127.0.0.1:4412/v1", model="auto", key="key",
                     baseline_effort="high", request=failing_models)

    def test_live_run_stops_on_http_error_with_partial_safe_report(self):
        calls = []

        def failing_chat(endpoint, path, key, payload=None, headers=None, timeout=60):
            calls.append(path)
            if path == "/models":
                return {"data": [{"id": "auto"}]}, {}
            raise HTTPError(endpoint, 503, "unavailable", None, None)

        report = run_live(
            endpoint="http://127.0.0.1:4412/v1",
            model="auto",
            key="secret-key",
            baseline_effort="high",
            request=failing_chat,
        )
        self.assertEqual(calls, ["/models", "/chat/completions"])
        self.assertEqual(report["attempted_requests"], 1)
        self.assertEqual(report["completed_requests"], 0)
        self.assertEqual(report["stopped_early"], "request_failed")
        self.assertEqual(report["rows"][0]["status"], 503)
        self.assertEqual(report["rows"][0]["error"], "http_error")
        self.assertNotIn("secret-key", json.dumps(report))


class CommandLineTests(unittest.TestCase):
    def invoke(self, argv, env=None):
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True):
            with redirect_stdout(output), redirect_stderr(errors):
                try:
                    code = main(argv)
                except SystemExit as error:
                    code = error.code
        return code, output.getvalue(), errors.getvalue()

    def test_plan_command_needs_no_gateway_or_key(self):
        with patch("effort_comparison.run_live", side_effect=AssertionError("network")):
            code, output, errors = self.invoke(["--plan"])
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        result = json.loads(output)
        self.assertEqual(result["scope"], "effort-comparison")
        self.assertEqual(result["arms"], list(ARMS))
        self.assertEqual(result["mode"], "gateway_callback_unverified")
        self.assertTrue(any("--levels" in direction
                            for direction in result["directions"]))

    def test_plan_command_accepts_declared_levels(self):
        with patch("effort_comparison.run_live", side_effect=AssertionError("network")):
            code, output, errors = self.invoke(
                ["--plan", "--levels", "low,medium,high"])
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        result = json.loads(output)
        self.assertEqual(result["levels"], ["low", "medium", "high"])
        self.assertEqual(result["mode"], "local_decide")

    def test_live_command_requires_explicit_inputs_and_safe_output(self):
        base = ["--live", "--endpoint", "http://127.0.0.1:4412/v1",
                "--model", "auto", "--key-env", "TEST_KEY", "--baseline-effort", "high"]
        with patch("effort_comparison.run_live", side_effect=AssertionError("network")):
            for argv, env in (
                ([], {}),
                (["--plan", "--live"], {}),
                (base, {}),
                (base, {"TEST_KEY": "   "}),
                ([*base, "--endpoint", "http://gateway.example/v1"], {"TEST_KEY": "key"}),
                ([*base, "--model", "auto extra"], {"TEST_KEY": "key"}),
                ([*base, "--key-env", "bad-name"], {"TEST_KEY": "key"}),
                ([*base, "--repeats", "9"], {"TEST_KEY": "key"}),
                ([*base, "--levels", "low,unknown"], {"TEST_KEY": "key"}),
                ([*base, "--levels", "low,low"], {"TEST_KEY": "key"}),
            ):
                with self.subTest(argv=argv, env=env):
                    code, _output, _errors = self.invoke(argv, env)
                    self.assertEqual(code, 2)
            with TemporaryDirectory(prefix="effort-output-") as tmp:
                existing = Path(tmp) / "report.json"
                existing.write_text("keep")
                code, _output, _errors = self.invoke(
                    [*base, "--output", str(existing)], {"TEST_KEY": "key"})
                self.assertEqual(code, 2)
                self.assertEqual(existing.read_text(), "keep")

    def test_plan_command_rejects_invalid_levels(self):
        code, _output, errors = self.invoke(["--plan", "--levels", "low,unknown"])
        self.assertEqual(code, 2)
        self.assertIn("supported effort levels", errors)

    def test_live_command_writes_private_report_and_exit_status(self):
        result = {
            "scope": "effort-comparison",
            "request_count": 12,
            "attempted_requests": 12,
            "completed_requests": 12,
            "stopped_early": None,
            "rows": [],
        }
        with TemporaryDirectory(prefix="effort-output-") as tmp:
            output = Path(tmp) / "report.json"
            with patch("effort_comparison.run_live", return_value=result) as run:
                code, stdout, stderr = self.invoke([
                    "--live", "--endpoint", "http://127.0.0.1:4412/v1",
                    "--model", "auto", "--key-env", "TEST_KEY",
                    "--baseline-effort", "high",
                    "--levels", "low,medium,high", "--repeats", "2",
                    "--max-output-tokens", "32", "--timeout", "20",
                    "--output", str(output),
                ], {"TEST_KEY": "secret"})
            self.assertEqual(code, 0)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "")
            self.assertEqual(json.loads(output.read_text()), result)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            run.assert_called_once_with(
                endpoint="http://127.0.0.1:4412/v1", model="auto", key="secret",
                baseline_effort="high", levels=("low", "medium", "high"),
                repeats=2, max_output_tokens=32, timeout=20,
            )

            incomplete = {**result, "stopped_early": "request_failed",
                          "attempted_requests": 1, "completed_requests": 0}
            second = Path(tmp) / "partial.json"
            with patch("effort_comparison.run_live", return_value=incomplete):
                code, stdout, _stderr = self.invoke([
                    "--live", "--endpoint", "http://127.0.0.1:4412/v1",
                    "--model", "auto", "--key-env", "TEST_KEY",
                    "--baseline-effort", "high", "--output", str(second),
                ], {"TEST_KEY": "secret"})
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(json.loads(second.read_text())["stopped_early"],
                             "request_failed")

    def test_live_command_stdout_contains_report_only(self):
        result = {"scope": "effort-comparison", "request_count": 0,
                  "attempted_requests": 0, "completed_requests": 0,
                  "stopped_early": None, "rows": []}
        with patch("effort_comparison.run_live", return_value=result):
            code, stdout, stderr = self.invoke([
                "--live", "--endpoint", "http://127.0.0.1:4412/v1",
                "--model", "auto", "--key-env", "TEST_KEY",
                "--baseline-effort", "high",
            ], {"TEST_KEY": "secret"})
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout), result)


if __name__ == "__main__":
    unittest.main()
