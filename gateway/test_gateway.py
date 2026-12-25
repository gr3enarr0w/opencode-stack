from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from broker import Broker, Deployment, Handler, classify, monthly_budget, response_chunks
from catalog import CatalogError, CODING, MODELS, PROVIDERS, TierRestriction, refresh
from policy import PaidBudget, Route, TOKEN_MIX, Work, choose, task_cost, validate_litellm_models

from rankings import comparison


UTC = timezone.utc
DATE = datetime(2026, 12, 14, tzinfo=UTC)
TASKS = frozenset(TOKEN_MIX)
FREE = Route("free", 1, 65536, 8192, frozenset({"fixture"}), TASKS, True, True,
             "company_free", (0, 0, 0, 0))
STRONG = replace(FREE, id="strong", rank=3)
PAID = replace(STRONG, id="paid", cost_class="paid", rates=(3, 0.1, 4, 15),
               billing_input_bound=65536)


class FixtureResponse(io.BytesIO):
    status = 200


class GatewayTests(unittest.TestCase):
    def test_deepseek_deployment_is_denied_under_an_alias(self):
        with self.assertRaisesRegex(ValueError, "blocked by model policy"):
            validate_litellm_models({"model_list": [{
                "model_name": "ordinary-alias",
                "litellm_params": {"model": "openai/rits/deepseek-ai/DeepSeek-V4.1-Flash-1017"},
            }]})

    def test_model_discovery_only_exposes_alias_to_scoped_key(self):
        handler = object.__new__(Handler)
        handler.key = "fixture"
        handler.path = "/v1/models"
        handler.reply = Mock()
        handler.headers = {}
        handler.do_GET()
        self.assertEqual(handler.reply.call_args.args[0], 401)
        handler.headers = {"Authorization": "Bearer fixture"}
        handler.do_GET()
        status, content = handler.reply.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual([model["id"] for model in content["data"]], ["work"])

    def test_catalog_tier_pagination_and_outage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"

            def request(endpoint, page):
                if endpoint in {MODELS, CODING, PROVIDERS}:
                    raise TierRestriction(f"{endpoint} returned 403")
                self.assertEqual(endpoint, MODELS + "/free")
                return {
                    "tier": "free",
                    "data": [{"id": f"public-model-{page}"}],
                    "pagination": {"page": page, "has_more": page == 1},
                }

            snapshot = refresh(request, path)
            self.assertEqual(len(snapshot["evidence"]["models"]["rows"]), 2)
            self.assertIn("coding_agents", snapshot["restrictions"])
            working = path.read_bytes()

            def unavailable(*args):
                raise CatalogError("service unavailable")

            with self.assertRaises(CatalogError):
                refresh(unavailable, path)
            self.assertEqual(path.read_bytes(), working)

    def test_daily_discovery_reports_new_ids_and_preserves_state_on_outage(self):
        from catalog import discover_models

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "discovery.json"
            baseline = Path(directory) / "catalog.json"
            baseline.write_text(json.dumps({"evidence": {"models": {"rows": {"existing": {}, "retired": {}}}}}))
            rows = [{"id": "existing"}, {"id": "new", "name": "New model"}]

            def request(endpoint, page):
                self.assertEqual((endpoint, page), (MODELS + "/free", 1))
                return {"data": rows, "pagination": {"page": 1, "has_more": False}}

            first = discover_models(request, output, baseline)
            self.assertEqual(first["latest_new_model_ids"], ["new"])
            self.assertEqual(first["discoveries"]["new"]["name"], "New model")
            rows.append({"id": "retired"})
            second = discover_models(request, output, baseline)
            self.assertEqual(second["latest_new_model_ids"], [])
            self.assertEqual(second["discoveries"], first["discoveries"])
            working = output.read_bytes()
            with self.assertRaises(CatalogError):
                discover_models(Mock(side_effect=CatalogError("service unavailable")), output, baseline)
            self.assertEqual(output.read_bytes(), working)

    def test_source_discovery_uses_publisher_labels_and_retains_last_success(self):
        from catalog import discovery_sources

        fresh = {"status": "fresh", "name": "Fixture benchmark"}
        baseline_rows = {"benchmark": {"rows": [{"published_label": "previous"}]}}
        current = {"benchmark": {**fresh, "rows": [{"published_label": "new benchmark entry"}]}}
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "watch.json"
            baseline = Path(directory) / "catalog.json"
            baseline.write_text(json.dumps({"external_benchmarks": baseline_rows}))
            first = discovery_sources(report, baseline, refresh_feeds=lambda _: current,
                                      enmaas_ids=lambda _: {"deployment-a"})
            self.assertEqual(first["sources"]["benchmark"]["new_labels"], ["new benchmark entry"])
            self.assertEqual(first["sources"]["enmaas"]["new_labels"], [])
            outage = {"benchmark": {"status": "unavailable", "error": "TimeoutError"}}
            second = discovery_sources(report, baseline, refresh_feeds=lambda _: outage,
                                       enmaas_ids=lambda dialect: {"deployment-a", "deployment-b"} if dialect == "openai" else {"deployment-a"})
            self.assertEqual(second["sources"]["benchmark"]["status"], "stale")
            self.assertEqual(second["sources"]["benchmark"]["discoveries"],
                             first["sources"]["benchmark"]["discoveries"])
            self.assertEqual(second["sources"]["enmaas"]["new_labels"], ["deployment-b"])
            self.assertEqual(second["sources"]["enmaas_anthropic"]["new_labels"], [])

    def test_free_first_and_unknown_pricing(self):
        work = Work("feature", 1, 15000, 2000, "fixture")
        unknown = replace(PAID, id="unknown", rates=(None, 0, 0, 12))
        self.assertEqual(choose([PAID, STRONG, unknown, FREE], work), [FREE, STRONG, PAID])
        self.assertEqual(choose([PAID, STRONG, FREE], replace(work, tool_failures=2), pinned=FREE),
                         [STRONG, PAID])
        self.assertEqual(choose([FREE], replace(work, data_class="unapproved")), [])
        self.assertIsNone(task_cost((4, None, 5, 20), TOKEN_MIX["debug"]))

    def test_budget_is_atomic_and_monthly(self):
        with tempfile.TemporaryDirectory() as directory:
            budget = PaidBudget(Path(directory) / "spend", limit=1000)
            with ThreadPoolExecutor(max_workers=8) as pool:
                admissions = list(pool.map(lambda _: budget.reserve(100, now=DATE), range(25)))
            self.assertEqual(sum(admissions), 10)
            self.assertFalse(budget.reserve(1, now=DATE))
            self.assertTrue(budget.reserve(0, now=DATE))
            self.assertTrue(budget.reserve(1000, now=datetime(2027, 1, 1, tzinfo=UTC)))

    def test_budget_limit_is_explicit_without_deployment_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spend"
            with self.assertRaises(TypeError):
                PaidBudget(path)
            for limit in (None, 0, -1, True, 1.5, "1000", 2**63):
                with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "invalid budget"):
                    PaidBudget(path, limit)
            self.assertFalse(path.exists())
            self.assertTrue(PaidBudget(path, limit=10**9).reserve(10**9, now=DATE))

    def test_broker_monthly_budget_requires_explicit_usd(self):
        self.assertEqual(monthly_budget({"OPENCODE_BROKER_MONTHLY_BUDGET_USD": "285"}), 285_000_000)
        self.assertEqual(monthly_budget({"OPENCODE_BROKER_MONTHLY_BUDGET_USD": "0.50"}), 500_000)
        for value in (None, "", " ", "0", "-1", "abc", "NaN", "Infinity", "1e1000", "0.0000001"):
            env = {} if value is None else {"OPENCODE_BROKER_MONTHLY_BUDGET_USD": value}
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "OPENCODE_BROKER_MONTHLY_BUDGET_USD"):
                monthly_budget(env)

    def test_broker_cli_refuses_missing_or_invalid_budget_before_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            routes = root / "routes.json"
            routes.write_text("[]")
            runtime = root / "runtime"
            base = {"PATH": os.defpath, "HOME": str(root), "OPENCODE_GATEWAY_KEY": "fixture-key",
                    "OPENCODE_GATEWAY_DATA_CLASS": "fixture"}
            command = [sys.executable, "-B", str(Path(__file__).with_name("broker.py")),
                       str(routes), str(runtime)]
            for budget in (None, "", "abc", "0"):
                env = dict(base)
                if budget is not None:
                    env["OPENCODE_BROKER_MONTHLY_BUDGET_USD"] = budget
                with self.subTest(budget=budget):
                    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("OPENCODE_BROKER_MONTHLY_BUDGET_USD", result.stderr)
                    self.assertFalse(runtime.exists())

    def test_broker_streaming_tool_delta_escalation_and_pin(self):
        calls = []
        stream = (
            b'data: {"model":"backend","choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"function":{"name":"read","arguments":"{}"}}]}}]}\n\ndata: [DONE]\n\n'
        )

        def send(port, path, request, **kwargs):
            if port == 11434:
                self.assertEqual(path, "/v1/systemone")
                self.assertEqual(request["model"], "strands-decider:2b-nvfp4")
                self.assertEqual(request["state"], "Fix the bug")
                response = FixtureResponse(b'{"answers":{"complexity":{"choice":"routine"}}}')
                return response, response
            self.assertEqual(port, 4412)
            self.assertEqual(kwargs["key"], "fixture-internal")
            calls.append(request["model"])
            response = FixtureResponse(stream)
            return response, response

        request = {"model": "work", "stream": True, "messages": [{"role": "user", "content": "Fix the bug"}]}
        routes = [Deployment(route, "FIXTURE_INTERNAL", True) for route in (PAID, STRONG, FREE)]
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"FIXTURE_INTERNAL": "fixture-internal"}):
            path = Path(directory)
            catalog = path / "catalog.json"
            budget = PaidBudget(path / "budget", limit=1000)
            self.assertTrue(budget.reserve(1000))
            broker = Broker(routes, budget, catalog, "fixture", send=send)
            for failures in (0, 2, 0):
                conn, response = broker.dispatch(request, "test-session", failures)
                with conn:
                    chunks = list(response_chunks(response, True))
                first = json.loads(chunks[0][6:])
                self.assertEqual(first["model"], "work")
                self.assertEqual(first["choices"][0]["delta"]["tool_calls"][0]["function"]["name"], "read")
                self.assertIn(b"data: [DONE]\n", chunks)
                catalog.write_text('{"comparison":{"debug":{"ranked_approved_ids":["free"]}}}')
            self.assertEqual(calls, ["free", "strong", "strong"])
            self.assertIsNone(Broker(routes[:1], budget, catalog, "fixture", send=send).dispatch(
                request, "paid-only", 0,
            ))

    def test_missing_or_invalid_decider_response_uses_highest_tier(self):
        self.assertEqual(classify("Fix the bug", send=Mock(side_effect=ConnectionRefusedError)), 3)
        response = FixtureResponse(b'{"answers":{"complexity":{"choice":"unknown"}}}')
        self.assertEqual(classify("Fix the bug", send=Mock(return_value=(response, response))), 3)
        self.assertTrue(response.closed)


def ranking_fixture(named_scores, *, classes=None, measured_locally=None):
    models = {}
    deployments = []
    for name, scores in named_scores.items():
        model = {"id": name, "name": name + " (High)", "slug": name,
                 "reasoning_model": True, "evaluations": scores}
        models[name] = model
        deployment = {
            "id": name, "model": name, "provider": "fixture",
            "aa_model_id": name, "aa_model_name": model["name"], "aa_model_slug": model["slug"],
            "reasoning_effort": "high", "approved": True,
            "class": (classes or {}).get(name, "company_free"),
            "company_usd_per_million": [0, 0, 0, 0],
            "actual_provider_usd_per_million": [1, 0.25, 2, 3],
        }
        if measured_locally and name in measured_locally:
            deployment["local_evaluations"] = measured_locally[name]
        deployments.append(deployment)
    return {"models": {"rows": models}}, deployments


class RankingTests(unittest.TestCase):
    def setUp(self):
        self.policy = {"reference_ids": ["incumbent", "anchor"],
                       "incumbents": {"debug": "incumbent", "review": "incumbent", "planning": "incumbent"}}

    def test_stronger_candidate_uses_weighted_shared_evidence(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"frontiercode_v2_0": 0.52, "terminalbench_v4_1": 0.58},
            "anchor": {"frontiercode_v2_0": 0.44, "terminalbench_v4_1": 0.55},
            "new": {"frontiercode_v2_0": 0.74, "terminalbench_v4_1": 0.73},
        })
        output = comparison(evidence, deployments, ranking_policy=self.policy)["debug"]
        self.assertEqual(output["ranked_approved_ids"], ["new", "incumbent"])
        self.assertEqual(output["ranking_status"], "evidence_supported")
        best = output["candidates"][0]
        self.assertEqual(best["id"], "new")
        self.assertEqual(best["evidence_coverage_percent"], 85)
        self.assertAlmostEqual(best["available_mean"], 73.706, places=3)

    def test_high_mean_with_only_one_family_cannot_displace_the_route(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"frontiercode_v2_0": 0.59, "terminalbench_v4_1": 0.60},
            "anchor": {"frontiercode_v2_0": 0.48, "terminalbench_v4_1": 0.45},
            "new": {"frontiercode_v2_0": 0.99},
        })
        output = comparison(evidence, deployments, ranking_policy=self.policy)["debug"]
        candidate = next(row for row in output["candidates"] if row["id"] == "new")
        self.assertEqual(candidate["available_mean"], 99)
        self.assertEqual(candidate["evidence_coverage_percent"], 60)
        self.assertEqual(output["ranked_approved_ids"], ["incumbent"])

    def test_disconnected_models_do_not_get_a_comparable_score(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"frontiercode_v2_0": 0.51, "terminalbench_v4_1": 0.60},
            "anchor": {"frontiercode_v2_0": 0.60},
            "unlinked": {"terminalbench_v2_1": 0.95},
        })
        output = comparison(evidence, deployments, ranking_policy=self.policy)["debug"]
        row = next(row for row in output["candidates"] if row["id"] == "unlinked")
        self.assertIsNone(row["ranking_score"])
        self.assertEqual(row["available_mean"], 95)
        incomplete = comparison(evidence, deployments, ranking_policy={
            "reference_ids": ["anchor", "unlinked"], "incumbents": {"debug": "incumbent"},
        })["debug"]
        self.assertEqual(incomplete["ranking_status"], "reference_panel_incomplete")
        self.assertEqual(incomplete["ranked_approved_ids"], ["incumbent"])

    def test_composites_and_old_versions_do_not_add_voting_weight(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"frontiercode_v2_0": 0.58, "terminalbench_v4_1": 0.64},
            "anchor": {"frontiercode_v2_0": 0.51, "terminalbench_v4_1": 0.60},
            "new": {"frontiercode_v2_0": 0.73, "terminalbench_v4_1": 0.51},
        })
        baseline = comparison(evidence, deployments, ranking_policy=self.policy)["debug"]
        for model in evidence["models"]["rows"].values():
            model["evaluations"].update(
                terminalbench_v4_0=0.9 if model["id"] == "new" else 0.2,
                terminalbench_v2_1=0.95 if model["id"] == "new" else 0.2,
                artificial_analysis_coding_index=100 if model["id"] == "new" else 10,
            )
        repeated = comparison(evidence, deployments, ranking_policy=self.policy)["debug"]
        self.assertEqual([r["ranking_score"] for r in repeated["candidates"]],
                         [r["ranking_score"] for r in baseline["candidates"]])
        self.assertEqual(repeated["ranked_approved_ids"], ["incumbent"])
        self.assertNotEqual(repeated["candidates"][0]["available_mean"], baseline["candidates"][0]["available_mean"])

    def test_exact_harness_units_and_mismatch(self):
        evidence, deployments = ranking_fixture({"incumbent": {"terminalbench_v4_1": 0.6}})
        deployments[0].update(aa_coding_agent_id="fixture-agent", aa_provider="fixture",
                              aa_harness_slug="fixture-harness")
        agent = {"agent": {"name": "Fixture Harness", "slug": "fixture-harness"},
                 "model": {"name": "incumbent (High)", "release_slug": "incumbent", "effort": "high"},
                 "provider": "fixture", "is_router": False, "coding_agent_index": 90,
                 "evaluations": [{"slug": "terminal-bench-v4", "name": "Terminal-Bench 4.1",
                                  "agent_version": "2.1", "score": 90}]}
        evidence["coding_agents"] = {"rows": {"fixture-agent": agent}}
        result = comparison(evidence, deployments)["debug"]["candidates"][0]
        self.assertEqual(result["available_mean"], 60)
        self.assertEqual([observation["score_percent"] for observation in result["evidence"]], [90, 60])
        for field, value in (("provider", "other"), ("is_router", True)):
            before = agent[field]
            agent[field] = value
            self.assertIsNone(comparison(evidence, deployments)["debug"]["candidates"][0]["coding_agent"])
            agent[field] = before
        deployments[0]["reasoning_effort"] = "max"
        variant = comparison(evidence, deployments)["debug"]["candidates"][0]
        self.assertIsNone(variant["available_mean"])
        self.assertIsNone(variant["coding_agent"])

    def test_unapproved_and_unpriced_routes_do_not_get_recommended(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"frontiercode_v2_0": 0.56, "terminalbench_v4_1": 0.61},
            "anchor": {"frontiercode_v2_0": 0.49, "terminalbench_v4_1": 0.55},
            "new": {"frontiercode_v2_0": 0.88, "terminalbench_v4_1": 0.92},
        }, classes={"new": "paid"})
        deployments[-1]["actual_provider_usd_per_million"][1] = None
        self.assertEqual(comparison(evidence, deployments, ranking_policy=self.policy)
                         ["debug"]["ranked_approved_ids"], ["incumbent"])
        deployments[-1]["actual_provider_usd_per_million"][1] = 0.1
        deployments[-1]["approved"] = False
        self.assertEqual(comparison(evidence, deployments, ranking_policy=self.policy)
                         ["debug"]["ranked_approved_ids"], ["incumbent"])

    def test_planning_and_review_require_direct_benchmarks(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"ifbench": 0.41, "aa_briefcase_elo": 1100,
                          "artificial_analysis_engineering_index": 40},
            "anchor": {"ifbench": 0.42},
            "new": {"ifbench": 0.90, "aa_briefcase_elo": 1700,
                    "artificial_analysis_engineering_index": 95},
        })
        output = comparison(evidence, deployments, ranking_policy=self.policy)
        for task in ("planning", "review"):
            self.assertEqual(output[task]["ranked_approved_ids"], ["incumbent"])
            self.assertEqual(output[task]["candidates"][0]["evidence_coverage_percent"], 15)

    def test_refresh_publishes_ranking_and_preserves_it_on_outage(self):
        evidence, deployments = ranking_fixture({
            "incumbent": {"frontiercode_v2_0": 0.52, "terminalbench_v4_1": 0.58},
            "anchor": {"frontiercode_v2_0": 0.44, "terminalbench_v4_1": 0.55},
            "new": {"frontiercode_v2_0": 0.74, "terminalbench_v4_1": 0.73},
        })

        def request(endpoint, page):
            if endpoint != MODELS:
                raise TierRestriction("fixture tier")
            return {"data": list(evidence["models"]["rows"].values()),
                    "pagination": {"page": page, "has_more": False}}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            snapshot = refresh(request, path, deployments, ranking_policy=self.policy)
            self.assertEqual(snapshot["comparison"]["debug"]["ranked_approved_ids"], ["new", "incumbent"])
            first = path.read_bytes()
            with self.assertRaises(CatalogError):
                refresh(Mock(side_effect=CatalogError("fixture outage")), path, deployments,
                        ranking_policy=self.policy)
            self.assertEqual(first, path.read_bytes())


class PublicBenchmarkTests(unittest.TestCase):
    def test_daily_refresh_gate_waits_for_reviewed_inputs_and_retries_failed_publication(self):
        from catalog import refresh_input_signature, refresh_is_current

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            discovery = root / "discoveries.json"
            evidence = root / "evidence.json"
            output = root / "catalog.json"
            evidence.write_text("{}")
            inputs = (evidence,)
            original = refresh_input_signature(inputs)
            output.write_text(json.dumps({"refresh_signature": original}))
            discovery.write_text(json.dumps({"enmaas": {"listed-but-unverified": 403}}))
            self.assertTrue(refresh_is_current(output, refresh_input_signature(inputs)))

            evidence.write_text('{"reviewed_callable_variant": "new"}')
            changed = refresh_input_signature(inputs)
            self.assertFalse(refresh_is_current(output, changed))
            with self.assertRaises(CatalogError):
                refresh(Mock(side_effect=CatalogError("fixture outage")), output, refresh_signature=changed)
            self.assertFalse(refresh_is_current(output, changed))

            request = Mock(return_value={"tier": "free", "data": [{"id": "new"}],
                                         "pagination": {"page": 1, "has_more": False}})
            refresh(request, output, free_tier_only=True, refresh_signature=changed)
            self.assertTrue(refresh_is_current(output, changed))

    def test_free_refresh_does_not_call_restricted_endpoints(self):
        source = Path(__file__).with_name("public-benchmarks-2026-12-14.json")
        evidence = json.loads(source.read_text())
        reference = next(row for row in evidence["models"] if row["slug"] == "glm-5-3")
        model = {"id": reference["aa_model_id"], "name": reference["aa_variant"],
                 "slug": reference["aa_slug"], "evaluations": {"artificial_analysis_intelligence_index": 32}}
        request = Mock(return_value={"tier": "free", "data": [model],
                                     "pagination": {"page": 1, "has_more": False}})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            snapshot = refresh(request, path, free_tier_only=True, public_evidence=evidence)
            request.assert_called_once_with(MODELS + "/free", 1)
            self.assertEqual(json.loads(json.dumps(snapshot)), json.loads(path.read_text()))
        report = snapshot["public_benchmark_comparison"]
        self.assertEqual(report["routing_use"], "report_only")
        self.assertEqual(len(report["rows"]), 16)
        self.assertTrue(all(not task["ranked_approved_ids"] for task in snapshot["comparison"].values()))
        glm = next(row for row in report["rows"] if row["slug"] == "glm-5-3")
        self.assertTrue(glm["present_in_free_catalog"])
        self.assertEqual(glm["free_catalog_intelligence_index"], 32)
        self.assertEqual(glm["available_mean"], 47.9)
        self.assertEqual(glm["weighted_available_mean"], 41.252)
        self.assertEqual(glm["benchmark_count"], 6)
        codex = next(row for row in report["rows"] if row["slug"] == "codex-auto-review")
        self.assertIsNone(codex["available_mean"])
        self.assertIsNone(codex["reference_score"])
        self.assertEqual(codex["benchmark_count"], 0)

        rankings = snapshot["public_workload_rankings"]
        free_rows = rankings["coding"]["free"]["rows"]
        paid = rankings["coding"]["paid"]
        self.assertEqual([row["slug"] for row in free_rows], ["glm-5-3", "inkling-2-small", "muse-spark-open"])
        self.assertTrue(all(row["estimated_enmaas_cost_usd"] == 0 for row in free_rows))
        self.assertEqual(len(paid["rows"]), 13)
        self.assertTrue(all(not row["enmaas_free"] for row in paid["rows"]))
        self.assertEqual(paid["rows"][0]["slug"], "gpt-6-2-astra")
        self.assertEqual(paid["rows"][0]["score"], 58.033)
        self.assertEqual(paid["rows"][0]["benchmark_count"], 3)
        self.assertEqual(report["ranking_score_field"], "available_mean")
        neon = next(row for row in paid["rows"] if row["slug"] == "gemini-4-neon")
        self.assertEqual(neon["score"], 57.733)
        self.assertAlmostEqual(neon["estimated_enmaas_cost_usd"], 0.351)
        self.assertEqual(paid["cost_quality_frontier"], [
            "gpt-6-luna", "claude-haiku-5-5", "gpt-6-1-terra", "gemini-4-hydrogen", "gpt-6-2-sol",
            "claude-sonnet-5-5", "gemini-4-neon", "gpt-6-2-astra",
        ])
        self.assertEqual(neon["evidence_coverage_percent"], 67)
        self.assertEqual(rankings["planning_proxy"]["rows"][0]["score"], 1805)
        self.assertEqual(rankings["planning_proxy"]["unit"], "Elo")
        self.assertIsNone(rankings["long_context"]["rows"][-1]["score"])
        self.assertEqual(rankings["review"]["rows"], [])
        self.assertEqual(rankings["repository_patching"]["status"], "unavailable")

    def test_published_rankings_keep_harness_and_effort_exact(self):
        from public_benchmarks import public_comparison, workload_rankings

        source = Path(__file__).with_name("public-benchmarks-2026-12-14.json")
        report = public_comparison(json.loads(source.read_text()), {})
        external = {"swe_bench_pro_v2": {"status": "fresh", "rows": [
            {"published_label": "GLM 5.3 (Claude Code) max", "displayed_score": 99},
            {"published_label": "GLM 5.3 (mini-swe-agent) high", "displayed_score": 98},
            {"published_label": "GLM 5.3 (mini-swe-agent) max", "displayed_score": 84.3},
        ]}}
        rows = workload_rankings(report, external)["repository_patching"]["rows"]
        self.assertEqual(rows[0], {"published_variant": "GLM 5.3 (mini-swe-agent) max", "score": 84.3})
        self.assertTrue(all(row["score"] is None for row in rows[1:]))


class ExternalBenchmarkTests(unittest.TestCase):
    def test_scale_scores_stay_attached_to_their_own_model(self):
        from benchmark_sources import scale_data

        html = b'''<p data-model-name="true">Model A (mini-swe-agent) xhigh</p>
            <span>NEW</span><p><span class="text-ink">86.27</span></p>
            <p data-model-name="true">Model B (mini-swe-agent) max</p>
            <p><span class="text-ink">84.30</span><span>\xc2\xb1<!-- -->5.01</span></p>'''
        rows = scale_data(html)["rows"]
        self.assertEqual(rows, [
            {"published_label": "Model A (mini-swe-agent) xhigh", "displayed_score": 86.27,
             "displayed_interval": None},
            {"published_label": "Model B (mini-swe-agent) max", "displayed_score": 84.30,
             "displayed_interval": 5.01},
        ])
        with self.assertRaisesRegex(ValueError, "Missing Scale leaderboard score"):
            scale_data(html.replace(b'<p><span class="text-ink">86.27</span></p>', b""))

    def test_table_import_retains_header_spans_without_counting_headers(self):
        from benchmark_sources import table_data

        html = b"""<table><tr><th rowspan="2">Model</th><th colspan="2">Overall</th></tr>
            <tr><th>Direct</th><th>CoT</th></tr>
            <tr><td>Example</td><td>41</td><td>48</td></tr></table>"""
        result = table_data(html)
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["tables"][0]["headers"][0][1], {"text": "Overall", "colspan": 2})
        self.assertEqual(result["tables"][0]["rows"], [["Example", "41", "48"]])

    def test_source_outage_keeps_last_verified_import_and_stays_report_only(self):
        from benchmark_sources import refresh_public_sources

        page = b"""<table><tr><th>Model</th><th>Accuracy</th></tr>
        <tr><td>Example A</td><td>60%</td></tr><tr><td>Example B</td><td>45%</td></tr></table>"""

        def fetch(url):
            if url in ("https://longbench2.github.io/",
                       "https://hub.harborframework.com/orgs/terminal-bench/datasets/terminal-bench/5/leaderboard"):
                return page
            raise OSError("fixture unavailable")

        first = refresh_public_sources({}, fetch)
        self.assertEqual(len(first), 8)
        self.assertEqual(first["terminal_bench_4_1"]["status"], "fresh")
        self.assertEqual(first["longbench_v2"]["row_count"], 2)
        second = refresh_public_sources(first, Mock(side_effect=OSError("fixture outage")))
        self.assertEqual(second["longbench_v2"]["status"], "stale")
        self.assertEqual(second["longbench_v2"]["sha256"], first["longbench_v2"]["sha256"])
        self.assertEqual(second["longbench_v2"]["tables"], first["longbench_v2"]["tables"])
        self.assertTrue(all(source["routing_use"] == "report_only" for source in second.values()))
        self.assertEqual(second["bfcl_v4"]["status"], "unavailable")

    def test_external_observations_do_not_join_routing_evidence(self):
        def request(endpoint, page):
            self.assertEqual(endpoint, MODELS + "/free")
            return {"tier": "free", "data": [{"id": "test-model"}],
                    "pagination": {"page": page, "has_more": False}}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            external = {"fixture": {"status": "fresh", "rows": [{"model": "test-model"}],
                                    "routing_use": "report_only"}}
            with patch("catalog.refresh_public_sources", return_value=external):
                snapshot = refresh(request, path, free_tier_only=True, external_benchmarks=True)
            self.assertEqual(snapshot["external_benchmarks"], external)
            self.assertEqual(set(snapshot["evidence"]), {"models"})
            self.assertTrue(all(not task["ranked_approved_ids"] for task in snapshot["comparison"].values()))


class CalibrationTests(unittest.TestCase):
    def test_outcome_grading_does_not_confuse_numbers_and_booleans(self):
        from calibrate_routing import answer_outcome, checked_routes

        config = json.loads(Path(__file__).with_name("litellm.json").read_text())
        checked_routes(config)
        selected = next(row for row in config["model_list"] if row["model_name"] == "enmaas-glm-5-3-max")
        selected["model_info"]["input_cost_per_token"] = 0.000001
        with self.assertRaisesRegex(ValueError, "outside the verified free configuration"):
            checked_routes(config)
        self.assertEqual(answer_outcome('{"answer":{"a":1,"b":false}}', {"b": False, "a": 1}, "stop"), "pass")
        self.assertEqual(answer_outcome('{"answer":true}', 1, "stop"), "wrong_answer")
        self.assertEqual(answer_outcome('{"answer":1,"comment":"extra"}', 1, "stop"), "invalid_envelope")
        self.assertEqual(answer_outcome('{"answer":', 1, "stop"), "invalid_json")
        self.assertEqual(answer_outcome('{"answer":', 1, "length"), "output_limit")
        self.assertEqual(answer_outcome(None, 1, "length"), "output_limit")
        self.assertEqual(answer_outcome(" ", 1, "stop"), "empty_output")
        self.assertEqual(answer_outcome('{"answer":1}', 1, "length"), "pass")

    def test_paired_outcomes_treat_ties_and_transport_errors_separately(self):
        from analyze_calibration import observations
        from calibrate_routing import ROUTES

        a, b, c, d = tuple(ROUTES)
        rows = [{"alias": alias, "case": "fixture", "group": "repo-a", "workload": "debug",
                 "status": status, "pass": passed}
                for alias, status, passed in ((a, 200, True), (b, 200, True), (c, 429, False), (d, 200, False))]
        counts, examples = observations({"results": rows},
                                        {a: (1, 2, 3), b: (2, 3, 4), c: (3, 4, 5), d: (4, 5, 6)})
        self.assertEqual(counts[c]["unscored"], 1)
        self.assertEqual(len(examples), 6)
        self.assertFalse(next(e.wins for e in examples if (e.challenger, e.incumbent) == (a, b)))
        self.assertTrue(next(e.wins for e in examples if (e.challenger, e.incumbent) == (a, d)))
        self.assertTrue(all(c not in {e.challenger, e.incumbent} for e in examples))

    def test_resume_reuses_only_unchanged_complete_deployments(self):
        from calibrate_routing import reusable_results

        cases = [{"id": "one"}, {"id": "two"}]
        contract = {"fixture_sha256": "same-tasks", "max_output_tokens": 12288}
        fingerprints = {"unchanged": "same", "changed": "new", "format": "same",
                        "incomplete": "same", "transport_error": "same", "new": "same"}
        rows = [
            {"alias": alias, "case": case["id"], "status": 200, "pass": False}
            for alias in fingerprints if alias != "new" for case in cases
            if alias != "incomplete" or case["id"] == "one"
        ]
        next(row for row in rows if row["alias"] == "transport_error")["status"] = 429
        previous = {**contract, "deployment_fingerprints": {**fingerprints, "changed": "old"},
                    "structured_json_models": ["format"], "results": rows}
        self.assertEqual(set(reusable_results(previous, cases, contract, fingerprints, ())), {"unchanged"})
        changed_contract = {**contract, "max_output_tokens": 8192}
        self.assertEqual(reusable_results(previous, cases, changed_contract, fingerprints, ()), {})

    def test_fitting_needs_independent_score_dimensions(self):
        from analyze_calibration import Example, feature_rank, fit_blend, fit_sigmoids, predict

        examples = [
            Example(str(index), f"repo-{index}", "debug", "a", "b", gap, winner)
            for index, (gap, winner) in enumerate([
                ((1.0, 0.0, 1.0), True), ((0.0, 1.0, 1.0), True),
                ((1.0, -1.0, 0.0), False), ((-1.0, 0.0, -1.0), False),
            ])
        ]
        self.assertEqual(feature_rank(examples), 2)
        self.assertEqual(fit_blend(examples), (None, "insufficient_independent_score_gaps"))
        probabilities = predict(fit_sigmoids(examples), examples[0])
        self.assertTrue(all(0 < probability < 1 for probability in probabilities))


if __name__ == "__main__":
    unittest.main()
