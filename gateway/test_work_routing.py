import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest

import litellm
from litellm.types.router import RouterRateLimitError, RoutingContext
from work_routing import (
    COMPLEX_GLM, GLM_MAX, HAIKU, INKLING, MUSE, NEON, OPUS, SIMPLE_MUSE, SOL,
    SIMPLE_FREE, SIMPLE_LUNA, SimpleLunaGuard, TaskMeter, UpgradeLedger, WorkRouting,
)


class MeteringFieldsTests(unittest.TestCase):
    def test_native_cache_counts(self):
        from work_routing import metering_fields
        go = {"tokens": {"input": 150, "cache_read": 800, "cache_write_5m": 30, "cache_write_1h": 20,
                         "output": 50, "reasoning": 15}, "allowance": 0.1, "billing_source": "go"}
        for usage in (
            {"opencode": go, "cost": 0},
            {"opencode": go, "prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 800}},
            {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 800}},
            {"input_tokens": 150, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 800},
            {"prompt_cache_hit_tokens": 800, "prompt_cache_miss_tokens": 200},
        ):
            with self.subTest(usage=usage):
                row = metering_fields({}, {"usage": usage})
                self.assertEqual((row["prompt_tokens"], row["cache_read_input_tokens"]), (1000, 800))
        row = metering_fields({}, {"usage": {"opencode": go, "cost": 0}})
        self.assertEqual((row["cache_write_input_tokens"], row["output_tokens"], row["reasoning_tokens"]), (50, 50, 15))
        self.assertEqual((row["allowance_usd"], row["billed_usd"]), (0.1, 0))

    def test_opencode_disjoint_input_and_estimated_cost(self):
        from work_routing import metering_fields
        native = {"billing_source": "go-plus", "allowance": 0.12,
                  "tokens": {"input": 1200, "cache_read": 8000, "cache_write_5m": 0, "cache_write_1h": 0}}
        response = {"usage": {"prompt_tokens": 1200, "cost": 0, "opencode": native}}
        row = metering_fields({}, response)
        self.assertEqual((row["prompt_tokens"], row["cache_read_input_tokens"]), (9200, 8000))
        self.assertEqual((row["allowance_usd"], row["billed_usd"]), (0.12, 0))
        native.update(billing_source="byok", estimated=True)
        row = metering_fields({}, response)
        self.assertIsNone(row["billed_usd"])
        self.assertIsNone(row["allowance_usd"])

    def test_provider_confirmed_cost_and_list_cost_are_separate(self):
        from work_routing import metering_fields
        usage = {
            "cost": 0.2,
            "opencode": {
                "billing_source": "go-plus", "allowance": 0.12, "list_cost": 0.6,
                "tokens": {"input": 10, "cache_read": 0,
                           "cache_write_5m": 0, "cache_write_1h": 0},
            },
        }
        row = metering_fields({"response_cost": 0.5}, {"usage": usage})
        self.assertEqual((row["recorded_cost_usd"], row["billed_usd"],
                          row["list_cost_usd"], row["allowance_usd"]),
                         (0.5, 0.2, 0.6, 0.12))
        for source in ("go", "balance", "free"):
            usage["opencode"]["billing_source"] = source
            row = metering_fields({}, {"usage": usage})
            self.assertEqual((row["billed_usd"], row["list_cost_usd"]), (0.2, 0.6))

        # A confirmed zero remains distinct from an absent amount.
        usage["cost"] = 0
        usage["opencode"].update(billing_source="go", list_cost=0)
        row = metering_fields({"response_cost": 0.5}, {"usage": usage})
        self.assertEqual((row["recorded_cost_usd"], row["billed_usd"], row["list_cost_usd"]),
                         (0.5, 0, 0))

        for cost, listed in ((None, None), (-1, -1), (True, "0.6"),
                             (float("nan"), float("inf"))):
            usage["cost"] = cost
            usage["opencode"]["list_cost"] = listed
            row = metering_fields({"response_cost": 0.5}, {"usage": usage})
            self.assertEqual((row["recorded_cost_usd"], row["billed_usd"], row["list_cost_usd"]),
                             (0.5, None, None))

        usage["cost"] = 0.2
        usage["opencode"]["list_cost"] = 0.6
        for source, estimated in (("byok", False), ("go", True),
                                  (None, False), ("other", False)):
            usage["opencode"].update(billing_source=source, estimated=estimated)
            row = metering_fields({"response_cost": 0.5}, {"usage": usage})
            self.assertEqual((row["recorded_cost_usd"], row["billed_usd"],
                              row["list_cost_usd"], row["allowance_usd"]),
                             (0.5, None, None, None))
        row = metering_fields({"response_cost": 0.5}, {"usage": {"cost": 0.2}})
        self.assertEqual((row["recorded_cost_usd"], row["billed_usd"], row["list_cost_usd"]),
                         (0.5, None, None))

    def test_unknown_cost_and_partial_cache(self):
        from work_routing import metering_fields
        for read in (True, -2, None, 0):
            row = metering_fields({"response_cost": 0.5}, {"usage": {"opencode": {"tokens": {"cache_read": read}}}})
            self.assertIsNone(row["prompt_tokens"])
            self.assertIsNone(row["fresh_input_tokens"])
            self.assertIsNone(row["billed_usd"])
            self.assertEqual(row["cache_read_input_tokens"], 0 if type(read) is int and read == 0 else None)

    def test_explicit_fresh_input_survives_incomplete_writes_and_unknown_total(self):
        from work_routing import metering_fields
        for fresh in (37, 0):
            with self.subTest(fresh=fresh):
                row = metering_fields({}, {"usage": {"opencode": {"tokens": {
                    "input": fresh, "cache_read": 120, "cache_write_5m": 0}}}})
                self.assertEqual(row["fresh_input_tokens"], fresh)
                self.assertEqual(row["cache_read_input_tokens"], 120)
                self.assertIsNone(row["cache_write_input_tokens"])
                self.assertIsNone(row["prompt_tokens"])
        row = metering_fields({}, {"usage": {"input_tokens": 37, "cache_read_input_tokens": 120}})
        self.assertEqual(row["fresh_input_tokens"], 37)
        self.assertEqual(row["cache_read_input_tokens"], 120)
        self.assertIsNone(row["cache_write_input_tokens"])
        self.assertIsNone(row["prompt_tokens"])

    def test_fresh_input_only_from_explicit_native_fields(self):
        from work_routing import metering_fields
        cases = (
            ({"opencode": {"tokens": {"input": 150, "cache_read": 800,
                                      "cache_write_5m": 30, "cache_write_1h": 20}}}, 150),
            ({"input_tokens": 150, "cache_read_input_tokens": 800,
              "cache_creation_input_tokens": 50}, 150),
            ({"input_tokens": 37, "cache_read_input_tokens": 120}, 37),
            ({"input_tokens": 0, "cache_creation_input_tokens": 0}, 0),
            ({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 800}}, None),
            ({"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 800}}, None),
            ({"prompt_cache_hit_tokens": 800, "prompt_cache_miss_tokens": 200}, None),
            ({"opencode": {"tokens": {"input": True, "cache_read": 3}}}, None),
        )
        for usage, expected in cases:
            with self.subTest(usage=usage):
                self.assertEqual(metering_fields({}, {"usage": usage})["fresh_input_tokens"], expected)


def context(models, *, outcome=None, kind="primary", endpoint="/v1/chat/completions",
            owner="fixture-key", task="b6bf82b1-5d18-43ed-a60f-f26118b645ed"):
    headers = {"x-local-session": "ses_fixture", "x-local-task": task, "x-local-kind": kind}
    if outcome is not None:
        headers["x-local-outcome"] = outcome
    metadata = {"user_api_key_hash": owner, "user_api_key_alias": "fixture-alias",
                "endpoint": "http://127.0.0.1:4412" + endpoint, "headers": headers}
    return RoutingContext(raw_messages=[], structured_messages=[], candidate_models=models, metadata=metadata)


class WorkRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.ledger = UpgradeLedger(self.path / "claims.sqlite3")
        self.enabled = {HAIKU, SOL, NEON, OPUS}
        self.router = WorkRouting(self.ledger, lambda model, _alias: model in self.enabled)

    async def choose(self, models, **options):
        return (await self.router.run(context(models, **options))).candidate_models

    async def test_simple_never_quality_escalates_and_medium_starts_free(self):
        self.assertEqual(await self.choose([MUSE], outcome="repeated_tool_failure"), [MUSE])
        self.assertEqual(await self.choose([SIMPLE_MUSE], outcome="repeated_tool_failure"), [SIMPLE_MUSE])
        self.assertEqual(await self.choose([INKLING, HAIKU]), [INKLING])
        self.assertEqual(await self.choose([HAIKU]), [])

    async def test_one_durable_quality_escalation_across_reclassification_and_owners(self):
        outcome = "check_failed_after_repair"
        self.assertEqual(await self.choose([INKLING, HAIKU], outcome=outcome), [HAIKU])
        self.router.ledger = UpgradeLedger(self.ledger.path)
        self.assertEqual(await self.choose([INKLING, HAIKU]), [HAIKU])
        self.assertEqual(await self.choose([COMPLEX_GLM, SOL], outcome=outcome), [COMPLEX_GLM])
        self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS]), [NEON])
        self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS], outcome=outcome), [NEON])
        self.enabled.remove(NEON)
        self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS], outcome=outcome), [GLM_MAX])
        self.assertEqual(await self.choose([COMPLEX_GLM, SOL], outcome=outcome, owner="other"), [SOL])
        self.enabled.remove(HAIKU)
        self.assertEqual(await self.choose([INKLING, HAIKU]), [INKLING])

    async def test_simultaneous_signals_can_only_claim_one_different_model(self):
        # Initialize the database before racing two independent requests.
        first, second = await asyncio.gather(
            self.choose([INKLING, HAIKU], outcome="repeated_tool_failure"),
            self.choose([COMPLEX_GLM, SOL], outcome="check_failed_after_repair"),
        )
        self.assertEqual(sum((first == [HAIKU], second == [SOL])), 1)

    async def test_paid_first_reasoning_and_degraded_free_if_ineligible(self):
        self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS]), [NEON])
        self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS], outcome="repeated_tool_failure"), [OPUS])
        self.enabled.clear()
        self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS]), [GLM_MAX])

    async def test_auto_matches_work_configuration_and_guard_scope(self):
        config = json.loads(Path(__file__).with_name("litellm.json").read_text())
        rows = {row["model_name"]: row for row in config["model_list"]}
        work, auto = rows["work"], rows["auto"]
        self.assertEqual({k: v for k, v in work.items() if k != "model_name"},
                         {k: v for k, v in auto.items() if k != "model_name"})
        fallbacks = {k: v for row in config["router_settings"]["fallbacks"] for k, v in row.items()}
        self.assertEqual(fallbacks["work"], fallbacks["auto"])
        guard = SimpleLunaGuard()
        for model in ("work", "auto"):
            for key, allowed in (("opencode-native-auto", True), ("other", False)):
                data = {"model": model, "metadata": {"rex_simple_request_nonce": "forged"}}
                await guard.async_pre_call_hook(SimpleNamespace(key_alias=key), None, data, "completion")
                nonce = data["metadata"].get("rex_simple_request_nonce")
                self.assertEqual(nonce in guard.requests, allowed)
                self.assertNotEqual(nonce, "forged")

    async def test_config_loader_shares_guard_and_outcome_acknowledgments(self):
        from litellm.proxy.types_utils.utils import get_instance_fn

        config_path = str(Path(__file__).with_name("litellm.json"))
        config = json.loads(Path(config_path).read_text())
        callbacks = {
            path.rsplit(".", 1)[-1]: get_instance_fn(path, config_path)
            for path in config["litellm_settings"]["callbacks"]
        }
        model = next(row for row in config["model_list"] if row["model_name"] == "work")
        plugin_path, = model["litellm_params"]["complexity_router_config"]["plugins"]
        plugin = get_instance_fn(plugin_path, config_path)
        self.assertIs(plugin.simple_guard, callbacks["simple_luna_guard"])

        fixture = context([SIMPLE_MUSE], outcome="repeated_tool_failure")
        fixture.metadata["user_api_key_alias"] = "opencode-native-auto"
        auth = SimpleNamespace(key_alias="opencode-native-auto", api_key="fixture-key", is_session_token=False)
        headers = fixture.metadata["headers"]
        signal = "aa071d39-3892-4286-9d8a-5afe46765247"
        headers["x-local-outcome-id"] = signal
        respond = callbacks["task_meter"].async_post_call_response_headers_hook
        self.assertIsNone(await respond({}, auth, object(), headers))
        await plugin.run(fixture)
        self.assertEqual(await respond({}, auth, object(), headers), {"x-local-outcome-ack": signal})
        self.assertIsNone(await respond({}, auth, None, headers))
        wrong_auth = SimpleNamespace(key_alias=auth.key_alias, api_key="other-key", is_session_token=False)
        self.assertIsNone(await respond({}, wrong_auth, object(), headers))
        self.assertIsNone(await respond({}, auth, object(), {**headers, "x-local-outcome-id": "forged"}))

    async def test_previews_and_auxiliary_calls_stay_free_without_consuming_state(self):
        for options in ({"endpoint": "/auto_router/test_routing"}, {"kind": "compaction"},
                        {"kind": "helper"}, {"task": "invalid"}, {"owner": None}):
            self.assertEqual(await self.choose([GLM_MAX, NEON, OPUS],
                                               outcome="repeated_tool_failure", **options), [GLM_MAX])
        self.assertFalse(self.ledger.path.exists())
        self.assertEqual(await self.choose([NEON, SOL]), [])

    async def test_classifier_capture(self):
        from provider_profiles import configure_auto

        observed = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/v1/systemone":
                    observed.append(body)
                    data = {"answers": {"tier": {"type": "choice", "choice": "SIMPLE",
                                                 "probabilities": {"SIMPLE": 1.0}, "confidence": 1.0}}}
                else:
                    data = {"id": "chatcmpl-test", "object": "chat.completion", "model": body["model"],
                            "choices": [{"index": 0, "finish_reason": "stop",
                                         "message": {"role": "assistant", "content": "private response"}}]}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        models = [{"model_name": name, "litellm_params": {"model": f"openai/{name}", "api_base": base + "/v1",
                                                           "api_key": "fixture-key"}} for name in ("light", "deep")]
        models.append({"model_name": "decider", "litellm_params": {
            "model": "strands_decider/strands-decider:2b-nvfp4", "api_base": base}})
        configure_auto({"model_list": models}, {"SIMPLE": ["light"], "MEDIUM": ["light"],
                                                "COMPLEX": ["deep"], "REASONING": ["deep"]}, "decider", "light")
        router = litellm.Router(model_list=models, num_retries=0)
        usage = self.path / "usage.jsonl"
        capture = self.path / "classifier.jsonl"
        meter = TaskMeter(usage, router.registry().deployment_dict, capture_dir=self.path)
        self.addCleanup(setattr, litellm, "callbacks", litellm.callbacks)
        litellm.callbacks = [meter]
        small = {"role": "user", "content": "Fix typo in private README"}
        multi = {"role": "user", "content": "Change private parser, CLI and tests together"}
        cases = [[small], [multi], [multi, {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t", "content": "private result"}],
            [small, {"role": "assistant", "content": "Traceback\n" + "error line\n" * 5000},
             {"role": "user", "content": "Fix that typo too"}]]
        for index, messages in enumerate(cases):
            metadata = context([]).metadata
            metadata["user_api_key_alias"] = "opencode-native-auto"
            metadata["headers"]["authorization"] = "Bearer private-credential"
            metadata["headers"].update({"x-local-dispatch": f"{index+1:032x}", "x-local-parent": "f"*32,
                                        "x-local-assignment": "a"*32, "x-local-responsibility": "worker"})
            await router.acompletion(model="auto", messages=[{"role": "system", "content": "private system"},
                                                           *messages], metadata=metadata,
                                     litellm_trace_id=f"{index+1:032x}")
            for _ in range(100):
                if capture.exists() and len(capture.read_text().splitlines()) >= 2 * (index + 1):
                    break
                await asyncio.sleep(.02)
        self.assertEqual(len(observed), 4)
        self.assertNotIn("private", usage.read_text())
        self.assertEqual(capture.stat().st_mode & 0o777, 0o600)
        for secret in ("fixture-key", "authorization", "private-credential", "private response"):
            self.assertNotIn(secret, capture.read_text())
        events = [json.loads(line) for line in capture.read_text().splitlines()]
        self.assertEqual(len(events), 8)
        rows = [json.loads(line) for line in usage.read_text().splitlines()]
        for i, received in enumerate(observed, 1):
            trace = f"{i:032x}"
            sent, result = sorted((event for event in events if event["trace_id"] == trace),
                                  key=lambda event: event["event"])
            self.assertEqual(sent["task"], result["task"])
            self.assertEqual(sent["request_id"], result["request_id"])
            self.assertEqual(sent["state"], received["state"])
            self.assertEqual(sent["questions"], received["questions"])
            self.assertEqual((result["tier"], result["deployment"]), ("SIMPLE", "light"))
            source, outcome = sorted((row for row in rows if row["trace_id"] == trace),
                                     key=lambda row: row["kind"])
            self.assertEqual(source["state_bytes"], len(received["state"].encode()))
            self.assertIn("ask", source["section_bytes"])
            self.assertEqual(outcome["conversation_continuing"], i > 2)
            self.assertEqual((source["dispatch"], outcome["dispatch"]), (trace, trace))
            self.assertEqual((source["responsibility"], outcome["responsibility"]), ("classifier", "worker"))
            self.assertEqual(outcome["decision_reason"], "continuation" if i > 2 else "complexity")
            self.assertTrue(source["attempt_id"] and outcome["attempt_id"])
            self.assertNotEqual(source["attempt_id"], outcome["attempt_id"])
            self.assertEqual((outcome["classified_tier"], outcome["deployment"]), ("SIMPLE", "light"))

    def test_resume_action_is_preserved_in_opt_in_question(self):
        from assignment_rubric import question
        from work_routing import classifier_input
        payload = {"state": "OK", "questions": {"tier": question(True)}}
        self.assertEqual(classifier_input({"input": payload}, {})["questions"], payload["questions"])
        payload["questions"]["tier"]["criteria"]["other"] = "unknown"
        self.assertIsNone(classifier_input({"input": payload}, {}))

    async def test_failed_classifier_uses_original_request_id(self):
        usage = self.path / "usage.jsonl"
        metadata = dict(context([]).metadata, auto_call_id="b" * 32)
        kwargs = {"litellm_params": {"metadata": metadata},
                  "standard_logging_object": {"model_group": "auto", "trace_id": "a" * 32,
                                              "call_type": "adecisions"}}
        await TaskMeter(usage).async_post_call_failure_deployment_hook(kwargs, Exception(), "adecisions")
        self.assertEqual(json.loads(usage.read_text())["request_id"], "b" * 32)

    async def test_effort_selection_is_recorded_as_redacted_usage_evidence(self):
        from effort_decision import EffortSelector

        path = self.path / "effort-usage.jsonl"
        deployment = {
            "model_name": "fixture-model",
            "model_info": {"id": "dep-effort", "effort_decision": {
                "mode": "effort", "levels": ["low", "medium", "high"],
                "controls": [], "default": None, "default_body": {},
                "bodies": {level: {"reasoning_effort": level}
                           for level in ("low", "medium", "high")},
            }},
            "litellm_params": {"model": "openai/fixture"},
        }
        selector = EffortSelector(lambda ident: deployment if ident == "dep-effort" else None)
        headers = {"x-local-session": "ses_effortledger",
                   "x-local-task": "a" * 32,
                   "x-local-kind": "primary",
                   "x-local-assignment": "a" * 32}
        kwargs = {
            "model_info": {"id": "dep-effort"},
            "litellm_call_id": "b" * 32,
            "metadata": dict(context(["fixture-model"],
                                      owner="fixture-owner").metadata,
                             headers=headers,
                             user_api_key_alias="opencode-native-auto",
                             effort_evidence={"uncertainty": 0.7, "risk": 0.7,
                                              "constraints": 0.7},
                             private_prompt="DO_NOT_LOG_PROMPT"),
            "standard_logging_object": {
                "model_group": "auto", "model_id": "dep-effort",
                "model": "openai/fixture",
                "model_parameters": {"reasoning_effort": "medium"},
            },
        }
        await selector.async_pre_call_deployment_hook(kwargs, "acompletion")
        meter = TaskMeter(path, lambda _ident: deployment,
                          selection_lookup=selector.selection)
        response = {"reasoning_effort": "medium", "usage": {
            "prompt_tokens": 100, "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 7}}}
        await meter.async_log_success_event(kwargs, response, None, None)
        row = json.loads(path.read_text())
        self.assertEqual(row["reasoning_effort"], "medium")
        self.assertEqual(row["effort_selection"], {
            "deployment": "fixture-model", "requested_effort": "medium",
            "confirmed_effort": "medium", "observed_effort": "medium",
            "reason": "evidence_selection", "explicit": False,
            "fallback": False, "previous_effort": None,
            "usage": {"prompt_tokens": 100, "output_tokens": 20,
                      "reasoning_tokens": 7},
        })
        self.assertNotIn("DO_NOT_LOG_PROMPT", path.read_text())
        self.assertNotIn("effort_evidence", path.read_text())

        forged = dict(kwargs)
        forged["metadata"] = dict(kwargs["metadata"],
                                  effort_selection={"confirmed_effort": "ultra"})
        forged["litellm_call_id"] = "c" * 32
        await meter.async_log_success_event(forged, response, None, None)
        second = json.loads(path.read_text().splitlines()[1])
        self.assertNotIn("effort_selection", second)

        # A fixed-capability deployment still records why no change was made.
        fixed = {"model_name": "fixed-model",
                 "model_info": {"id": "dep-fixed", "effort_decision": {
                     "mode": "fixed", "levels": [], "controls": [],
                     "default": None, "default_body": {}, "bodies": {}}},
                 "litellm_params": {"model": "openai/fixed"}}
        fixed_selector = EffortSelector(lambda ident: fixed if ident == "dep-fixed" else None)
        gated = dict(kwargs)
        gated["model_info"] = {"id": "dep-fixed"}
        gated["standard_logging_object"] = dict(
            kwargs["standard_logging_object"], model_id="dep-fixed")
        gated["litellm_call_id"] = "d" * 32
        await fixed_selector.async_pre_call_deployment_hook(gated, "acompletion")
        await TaskMeter(path, lambda _ident: fixed,
                        selection_lookup=fixed_selector.selection).async_log_success_event(
                            gated, response, None, None)
        third = json.loads(path.read_text().splitlines()[2])
        self.assertEqual(third["effort_selection"]["reason"], "fixed_capability")
        self.assertIsNone(third["effort_selection"]["confirmed_effort"])

    async def test_classifier_capture_is_private_and_opt_in(self):
        usage = self.path / "usage.jsonl"
        capture = self.path / "classifier.jsonl"
        metadata = context([]).metadata
        metadata["user_api_key_alias"] = "opencode-native-auto"
        tier = {"type": "choice", "instructions": "private rubric",
                "criteria": dict.fromkeys(("SIMPLE", "MEDIUM", "COMPLEX", "REASONING"), "private")}
        payload = {"state": "private", "questions": {"tier": tier}}
        kwargs = {"litellm_params": {"metadata": metadata}, "input": payload,
                  "standard_logging_object": {"model_group": "auto", "trace_id": "a" * 32,
                                              "call_type": "adecisions"}}
        await TaskMeter(usage).async_log_success_event(kwargs, {}, None, None)
        self.assertFalse(capture.exists())
        meter = TaskMeter(usage, capture_dir=self.path)
        for invalid in ({"prompt": "private"}, "private\ud800"):
            kwargs["input"] = dict(payload, state=invalid)
            await meter.async_log_success_event(kwargs, {}, None, None)
        self.assertFalse(capture.exists())
        kwargs["input"] = payload
        capture.symlink_to(usage)
        await meter.async_log_success_event(kwargs, {}, None, None)
        self.assertEqual(len(usage.read_text().splitlines()), 4)
        self.assertNotIn("private", usage.read_text())

    async def test_stream_usage_is_attempt_local_and_cannot_be_supplied_by_caller(self):
        path = self.path / "stream.jsonl"
        meter = TaskMeter(path)
        kwargs = {"litellm_params": {"metadata": context([MUSE]).metadata},
                  "standard_logging_object": {"model_group": "auto", "response_cost": 0.5}}
        native = {"tokens": {"input": 1200, "cache_read": 8000, "cache_write_5m": 0, "cache_write_1h": 0},
                  "billing_source": "go", "allowance": 0.12, "list_cost": 0.4}
        sentinel = object()

        class Stream:
            logging_obj = SimpleNamespace(model_call_details=kwargs)
            chunks = []

            async def __aiter__(self):
                yield sentinel
                self.chunks.append(SimpleNamespace(usage={"opencode": native, "cost": 0, "secret": "private"}))
                yield sentinel

        stream = meter.async_post_call_streaming_iterator_hook(None, Stream(), {})
        self.assertEqual([item async for item in stream], [sentinel, sentinel])
        response = {"usage": {"prompt_tokens": 1200, "completion_tokens": 300}}
        await meter.async_log_success_event(kwargs, response, None, None)
        other = dict(kwargs, _auto_stream_usage={"billed_usd": 42, "list_cost_usd": 42,
                                                 "secret": "private"})
        await meter.async_log_success_event(other, response, None, None)
        one, two = map(json.loads, path.read_text().splitlines())
        self.assertEqual((one["prompt_tokens"], one["cache_read_input_tokens"]), (9200, 8000))
        self.assertEqual(one["fresh_input_tokens"], 1200)
        self.assertEqual((one["recorded_cost_usd"], one["allowance_usd"], one["billed_usd"],
                          one["list_cost_usd"]), (0.5, 0.12, 0, 0.4))
        self.assertIsNone(two["billed_usd"])
        self.assertIsNone(two["list_cost_usd"])
        self.assertIsNone(two["cache_read_input_tokens"])
        self.assertIsNone(two["fresh_input_tokens"])
        self.assertNotIn("private", path.read_text())

    async def assert_stream_usage(self, filename, *, tail):
        path = self.path / filename
        meter = TaskMeter(path)
        kwargs = {"litellm_params": {"metadata": context([MUSE]).metadata},
                  "standard_logging_object": {"model_group": "auto", "response_cost": 0.5}}
        native = {"tokens": {"input": 14, "cache_read": 192, "cache_write_5m": 0,
                             "cache_write_1h": 0, "output": 30, "reasoning": 5},
                  "billing_source": "go", "allowance": 0.1, "list_cost": 0.25}
        sentinel = object()

        class Stream:
            logging_obj = SimpleNamespace(model_call_details=kwargs)
            chunks = []

            async def __aiter__(self):
                yield sentinel
                # LiteLLM 1.113.4 retains the native usage-only chunk and may
                # append a non-usage end chunk before yielding or exhausting.
                self.chunks.append(SimpleNamespace(
                    usage={"opencode": native, "cost": 0, "secret": "private"}))
                if tail:
                    self.chunks.append(SimpleNamespace(
                        usage=None,
                        choices=[SimpleNamespace(delta=SimpleNamespace(content="private tail"))]))
                    yield sentinel

        stream = meter.async_post_call_streaming_iterator_hook(None, Stream(), {})
        self.assertEqual([item async for item in stream],
                         [sentinel, sentinel] if tail else [sentinel])
        response = {"usage": {"prompt_tokens": 206, "completion_tokens": 30,
                              "prompt_tokens_details": {"cached_tokens": 192}}}
        await meter.async_log_success_event(kwargs, response, None, None)

        other = {"litellm_params": {"metadata": context([MUSE]).metadata},
                 "standard_logging_object": {"model_group": "auto"}}

        class PlainStream:
            logging_obj = SimpleNamespace(model_call_details=other)
            chunks = []

            async def __aiter__(self):
                yield sentinel

        plain = meter.async_post_call_streaming_iterator_hook(None, PlainStream(), {})
        self.assertEqual([item async for item in plain], [sentinel])
        await meter.async_log_success_event(other, response, None, None)

        first, second = map(json.loads, path.read_text().splitlines())
        self.assertEqual((first["prompt_tokens"], first["cache_read_input_tokens"]), (206, 192))
        self.assertEqual((first["fresh_input_tokens"], first["cache_write_input_tokens"]), (14, 0))
        self.assertEqual((first["output_tokens"], first["reasoning_tokens"]), (30, 5))
        self.assertEqual((first["allowance_usd"], first["billed_usd"],
                          first["list_cost_usd"], first["recorded_cost_usd"]),
                         (0.1, 0, 0.25, 0.5))
        self.assertIsNone(second["fresh_input_tokens"])
        self.assertIsNone(second["cache_write_input_tokens"])
        self.assertIsNone(second["reasoning_tokens"])
        self.assertIsNone(second["allowance_usd"])
        self.assertIsNone(second["list_cost_usd"])
        self.assertEqual(second["cache_read_input_tokens"], 192)
        self.assertNotIn("private", path.read_text())

    async def test_stream_usage_survives_non_usage_tail_between_yields(self):
        await self.assert_stream_usage("stream-tail.jsonl", tail=True)

    async def test_stream_usage_is_captured_when_iteration_ends_without_yield(self):
        await self.assert_stream_usage("stream-end.jsonl", tail=False)

    async def test_stream_usage_drops_estimated_provider_costs(self):
        path = self.path / "stream-estimated.jsonl"
        meter = TaskMeter(path)
        kwargs = {"litellm_params": {"metadata": context([MUSE]).metadata},
                  "standard_logging_object": {"model_group": "auto", "response_cost": 0.5}}
        native = {"billing_source": "go", "estimated": True, "allowance": 0.2,
                  "list_cost": 0.6,
                  "tokens": {"input": 1, "cache_read": 0,
                             "cache_write_5m": 0, "cache_write_1h": 0}}
        sentinel = object()

        class Stream:
            logging_obj = SimpleNamespace(model_call_details=kwargs)
            chunks = []

            async def __aiter__(self):
                yield sentinel
                self.chunks.append(SimpleNamespace(
                    usage={"opencode": native, "cost": 0.3}))

        stream = meter.async_post_call_streaming_iterator_hook(None, Stream(), {})
        self.assertEqual([item async for item in stream], [sentinel])
        await meter.async_log_success_event(kwargs, {"usage": {}}, None, None)
        row = json.loads(path.read_text())
        self.assertEqual(row["recorded_cost_usd"], 0.5)
        self.assertIsNone(row["billed_usd"])
        self.assertIsNone(row["list_cost_usd"])
        self.assertIsNone(row["allowance_usd"])

    async def test_meter_explicit_fresh_input_reaches_compaction_trace(self):
        from compaction_trace import trace
        path = self.path / "fresh.jsonl"
        meter = TaskMeter(path)
        metadata = context([MUSE], kind="compaction").metadata
        task = metadata["headers"]["x-local-task"]
        metadata["headers"]["x-local-dispatch"] = task
        kwargs = {"litellm_params": {"metadata": metadata}, "litellm_call_id": task,
                  "standard_logging_object": {"model_group": "auto", "trace_id": task}}
        response = {"usage": {"opencode": {"tokens": {
            "input": 37, "cache_read": 120, "cache_write_5m": 0}}}}
        await meter.async_log_success_event(kwargs, response, None, None)
        row = json.loads(path.read_text())
        self.assertEqual(row["fresh_input_tokens"], 37)
        receipts = [
            {"event": "request", "session": "ses_fixture", "id": "req-compaction",
             "dispatch": task, "alias": "auto", "kind": "compaction"},
            {"event": "response", "session": "ses_fixture", "id": "req-compaction",
             "status": 200, "latency_ms": 100.0},
        ]
        report = trace(receipts, [row])
        attempt = report["sessions"][0]["cycles"][0]["attempts"][0]
        self.assertEqual(attempt["stage"], "summary")
        self.assertEqual(attempt["usage"]["fresh_input_tokens"], 37)
        self.assertEqual(attempt["usage"]["cache_read_input_tokens"], 120)
        self.assertIsNone(attempt["usage"]["prompt_tokens"])
        self.assertIsNone(attempt["usage"]["cache_write_input_tokens"])
        self.assertIsNone(attempt["usage"]["cache_consistent"])

    async def test_dispatch_attribution_and_replay(self):
        path = self.path / "meter"
        meter = TaskMeter(path)
        meta = context([MUSE]).metadata
        task = meta["headers"]["x-local-task"]
        meta["headers"].update({"x-local-dispatch": task, "x-local-assignment": task,
                                "x-local-parent": task, "x-local-responsibility": "worker"})
        meta["routing_decision"] = {"router_type": "complexity", "tier": "medium", "reason": "private"}
        kwargs = {"metadata": meta, "litellm_call_id": task, "model": "fixture",
                  "standard_logging_object": {"model_group": "auto"}}
        for _ in range(2):
            await meter.async_log_success_event(kwargs, {}, None, None)
        await meter.async_post_call_failure_deployment_hook(kwargs, Exception(), "acompletion", 1)
        meta["headers"].update({"x-local-assignment": "private", "x-local-responsibility": "private"})
        await meter.async_log_success_event(kwargs, {}, None, None)
        first, replay, failure, invalid = map(json.loads, path.read_text().splitlines())
        self.assertEqual(first["dispatch"], task)
        self.assertEqual(first["assignment"], task)
        self.assertEqual(first["parent"], task)
        self.assertEqual(first["responsibility"], "worker")
        self.assertEqual(first["decision_reason"], "complexity")
        self.assertTrue(first["attempt_id"])
        self.assertEqual(first["attempt_id"], replay["attempt_id"])
        self.assertNotEqual(first["attempt_id"], failure["attempt_id"])
        self.assertIsNone(invalid.get("assignment"))
        self.assertNotIn("private", path.read_text())

    async def test_meter_emits_only_usage_and_route_metadata(self):
        meter_path = self.path / "events.jsonl"
        meter = TaskMeter(meter_path, lambda deployment_id: {
            "model_name": MUSE, "litellm_params": {"model": "openai/test-muse", "reasoning_effort": "xhigh"}
        } if deployment_id == "fixture-deployment" else None)
        metadata = context([MUSE], kind="compaction").metadata
        kwargs = {"litellm_params": {"metadata": metadata},
                  "standard_logging_object": {"model_group": "work", "model_id": "fixture-deployment",
                                              "response_cost": 0.0, "response_time": 1.2,
                                              "messages": "private prompt"}}
        response = {"usage": {"prompt_tokens": 10, "completion_tokens": 3,
                              "prompt_tokens_details": {"cached_tokens": 4},
                              "completion_tokens_details": {"reasoning_tokens": 1}},
                    "choices": ["private answer"]}
        await meter.async_log_success_event(kwargs, response, None, None)
        metadata["headers"]["x-local-session"] = "ses_child"
        metadata["headers"]["x-local-kind"] = "helper"
        response = {"usage": {"opencode": {"billing_source": "go", "allowance": 0.2,
                                           "list_cost": 0.45,
                                           "tokens": {"cache_read": 6, "input": 2, "cache_write_5m": 1,
                                                      "cache_write_1h": 0, "output": 0, "reasoning": 0},
                                           "other": "private"}, "cost": 0}}
        await meter.async_log_success_event(kwargs, response, None, None)
        text = meter_path.read_text()
        row, helper = map(json.loads, text.splitlines())
        self.assertEqual((helper["prompt_tokens"], helper["cache_read_input_tokens"]), (9, 6))
        self.assertEqual(helper["fresh_input_tokens"], 2)
        self.assertIsNone(row["fresh_input_tokens"])
        self.assertEqual((helper["output_tokens"], helper["reasoning_tokens"]), (0, 0))
        self.assertEqual((helper["allowance_usd"], helper["billed_usd"],
                          helper["list_cost_usd"]), (0.2, 0, 0.45))
        self.assertIsNone(row["billed_usd"])
        self.assertIsNone(row["list_cost_usd"])
        self.assertEqual(row["task"], helper["task"])
        self.assertEqual(row["task_hash"], helper["task_hash"])
        self.assertEqual(row["task"], metadata["headers"]["x-local-task"])
        self.assertEqual(helper["kind"], "helper")
        self.assertEqual(row["model"], "work")
        self.assertEqual(row["deployment_id"], "fixture-deployment")
        self.assertEqual(row["deployment"], MUSE)
        self.assertEqual(row["backend"], "openai/test-muse")
        self.assertEqual(row["reasoning_effort"], "xhigh")
        self.assertEqual(row["cache_read_input_tokens"], 4)
        self.assertEqual(row["reasoning_tokens"], 1)
        self.assertIsNone(row["cache_write_input_tokens"])
        self.assertEqual(row["kind"], "compaction")
        self.assertNotIn("private", text)
        self.assertNotIn("fixture-key", text)

    async def test_meter_records_lead_adviser_fixed_primaries_and_worker_auto_delivery(self):
        path = self.path / "roles.jsonl"
        deployments = {
            "lead-deploy": {"model_name": "sol",
                            "litellm_params": {"model": "openai/gpt-6.2-sol",
                                               "reasoning_effort": "medium"}},
            "adviser-deploy": {"model_name": "astra",
                               "litellm_params": {"model": "openai/gpt-6.3-astra"}},
            "worker-deploy": {"model_name": "light",
                              "litellm_params": {"model": "openai/fixture-light",
                                                 "reasoning_effort": "low"}},
        }
        meter = TaskMeter(path, deployments.get)
        response = {"usage": {"prompt_tokens": 12, "completion_tokens": 4,
                              "prompt_tokens_details": {"cached_tokens": 2},
                              "completion_tokens_details": {"reasoning_tokens": 1}},
                    "choices": ["private answer"]}
        for index, (role, alias, deployment) in enumerate((
            ("lead", "sol", "lead-deploy"), ("adviser", "astra", "adviser-deploy"),
        ), 1):
            task = f"{index:032x}"
            meta = context([alias], task=task).metadata
            meta["headers"].update({"x-local-dispatch": task, "x-local-assignment": task,
                                    "x-local-parent": "f" * 32,
                                    "x-local-responsibility": role,
                                    "authorization": "Bearer private-credential"})
            standard = {"model_group": alias, "model_id": deployment,
                        "response_cost": 0.05, "response_time": 0.2,
                        "messages": "private prompt"}
            if role == "lead":
                standard["model_parameters"] = {"reasoning_effort": "medium"}
            kwargs = {"litellm_params": {"metadata": meta}, "litellm_call_id": task,
                      "standard_logging_object": standard}
            await meter.async_log_success_event(kwargs, response, None, None)
        task = f"{3:032x}"
        meta = context(["auto"], task=task).metadata
        meta["headers"].update({"x-local-dispatch": task, "x-local-assignment": task,
                                "x-local-parent": "f" * 32,
                                "x-local-responsibility": "worker",
                                "authorization": "Bearer private-credential"})
        standard = {"model_group": "auto", "model_id": "worker-deploy",
                    "model_parameters": {"reasoning_effort": "high"},
                    "response_cost": 0.5, "response_time": 1.25,
                    "metadata": {"routing_decision": {
                        "router_type": "complexity", "tier": "MEDIUM",
                        "routed_model": "light", "conversation_continuing": False}},
                    "messages": "private prompt"}
        kwargs = {"litellm_params": {"metadata": meta}, "litellm_call_id": task,
                  "standard_logging_object": standard}
        native = {"usage": {"opencode": {
                    "billing_source": "go", "allowance": 0.12, "list_cost": 0.4,
                    "tokens": {"input": 10, "cache_read": 5, "cache_write_5m": 1,
                               "cache_write_1h": 0, "output": 6, "reasoning": 2}},
                    "cost": 0},
                  "reasoning_effort": "high", "choices": ["private answer"]}
        await meter.async_log_success_event(kwargs, native, None, None)
        await meter.async_post_call_failure_deployment_hook(
            kwargs, Exception("private failure"), "acompletion", 1)
        text = path.read_text()
        lead, adviser, worker, failed = map(json.loads, text.splitlines())
        self.assertEqual((lead["responsibility"], lead["kind"], lead["model"]),
                         ("lead", "primary", "sol"))
        self.assertEqual((lead["deployment"], lead["deployment_id"], lead["backend"]),
                         ("sol", "lead-deploy", "openai/gpt-6.2-sol"))
        self.assertEqual(lead["reasoning_effort"], "medium")
        self.assertIsNone(lead["classified_tier"])
        self.assertIsNone(lead["decision_reason"])
        self.assertEqual((adviser["responsibility"], adviser["kind"], adviser["model"]),
                         ("adviser", "primary", "astra"))
        self.assertEqual((adviser["deployment"], adviser["deployment_id"], adviser["backend"]),
                         ("astra", "adviser-deploy", "openai/gpt-6.3-astra"))
        self.assertIsNone(adviser["reasoning_effort"])
        self.assertIsNone(adviser["classified_tier"])
        self.assertIsNone(adviser["decision_reason"])
        self.assertEqual((worker["responsibility"], worker["kind"], worker["model"]),
                         ("worker", "primary", "auto"))
        self.assertEqual((worker["deployment"], worker["deployment_id"], worker["backend"]),
                         ("light", "worker-deploy", "openai/fixture-light"))
        self.assertEqual(worker["reasoning_effort"], "high")
        self.assertEqual((worker["classified_tier"], worker["decision_reason"]),
                         ("MEDIUM", "complexity"))
        self.assertEqual((worker["prompt_tokens"], worker["fresh_input_tokens"],
                          worker["cache_read_input_tokens"], worker["cache_write_input_tokens"]),
                         (16, 10, 5, 1))
        self.assertEqual((worker["output_tokens"], worker["reasoning_tokens"]), (6, 2))
        self.assertEqual((worker["recorded_cost_usd"], worker["allowance_usd"],
                          worker["billed_usd"], worker["list_cost_usd"]),
                         (0.5, 0.12, 0, 0.4))
        self.assertEqual((failed["status"], failed["fallback_depth"]), ("attempt_failed", 1))
        self.assertNotEqual(worker["attempt_id"], failed["attempt_id"])
        for private in ("private prompt", "private answer", "private failure",
                        "private-credential", "fixture-key"):
            self.assertNotIn(private, text)

    async def test_responsibility_label_never_grants_routing_authority(self):
        router = WorkRouting(self.ledger, lambda _model, _alias: False)
        for role in ("lead", "adviser", "worker", "private-role"):
            with self.subTest(role=role):
                meta = context([COMPLEX_GLM, SOL], outcome="check_failed_after_repair").metadata
                meta["headers"]["x-local-responsibility"] = role
                route = await router.run(RoutingContext(
                    raw_messages=[], structured_messages=[],
                    candidate_models=[COMPLEX_GLM, SOL], metadata=meta))
                self.assertEqual(route.candidate_models, [COMPLEX_GLM])

    async def test_meter_records_only_validated_endpoint_path(self):
        path = self.path / "events.jsonl"
        meter = TaskMeter(path)
        host = "https://gateway.invalid:4412"
        metadata = context([MUSE]).metadata
        metadata["endpoint"] = host + "/v1/chat/completions?credential=private#private"
        kwargs = {"litellm_params": {"metadata": metadata},
                  "standard_logging_object": {"model_group": "auto"}}
        await meter.async_log_success_event(kwargs, {}, None, None)
        for endpoint in (host + "/auto_router/test_routing?credential=private",
                         host + "/v1/chat/completions/../private#private"):
            metadata["endpoint"] = endpoint
            await meter.async_log_success_event(kwargs, {}, None, None)
        lines = path.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["endpoint"], "/v1/chat/completions")
        text = path.read_text()
        for private in ("gateway.invalid", "credential", "private"):
            self.assertNotIn(private, text)


from work_routing import simple_provider_cooldowns


class SimpleLunaFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_fallback_uses_luna_only_after_confirmed_outages(self):
        seen = []
        failures = dict.fromkeys(SIMPLE_FREE, 503)

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model = body["model"]
                seen.append(model)
                status = failures.get(model, 200)
                data = ({"id": "fixture", "object": "chat.completion", "model": model,
                         "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                                      "finish_reason": "stop"}]}
                        if status == 200 else {"error": {"message": "fixture provider failure"}})
                payload = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        models = (*SIMPLE_FREE, SIMPLE_LUNA)
        deployments = [
            {"model_name": model, "model_info": {"id": model},
             "litellm_params": {"model": f"openai/{model}", "api_key": "fixture-key",
                                "api_base": f"http://127.0.0.1:{server.server_port}/v1"}}
            for model in models
        ]
        router = litellm.Router(model_list=deployments, num_retries=0, disable_cooldowns=True,
                                max_fallbacks=3, fallbacks=[{SIMPLE_MUSE: list(models[1:])}])
        async def provider_cooldowns(aliases, kwargs, call_type):
            return await simple_provider_cooldowns(router, aliases, kwargs, call_type)

        guard = SimpleLunaGuard(router.registry().deployment_dict, provider_cooldowns)
        self.addCleanup(setattr, litellm, "callbacks", litellm.callbacks)
        litellm.callbacks = [guard]
        messages = [{"role": "user", "content": "Synthetic local check"}]

        async def prepare_work(model=SIMPLE_MUSE):
            data = {"model": "work", "metadata": {"rex_simple_request_nonce": "forged"}}
            await guard.async_pre_call_hook(SimpleNamespace(key_alias="opencode-native-auto"), None, data, "completion")
            route = RoutingContext(raw_messages=[], structured_messages=[], candidate_models=[model],
                                   metadata=data["metadata"])
            await WorkRouting(None, simple_guard=guard).run(route)
            return data["metadata"]

        result = await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work())
        self.assertEqual(result.choices[0].message.content, "OK")
        self.assertEqual(seen, list(models))

        # A provider refusing credentials must never unlock paid fallback.
        for status, provider_error in (
            (400, litellm.BadRequestError),
            (401, litellm.AuthenticationError),
            (403, litellm.PermissionDeniedError),
        ):
            with self.subTest(status=status):
                seen.clear()
                failures[SIMPLE_MUSE] = status
                with self.assertRaises((provider_error, litellm.ServiceUnavailableError)):
                    await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work())
                self.assertIn(SIMPLE_MUSE, seen)
                self.assertNotIn(SIMPLE_LUNA, seen)

        seen.clear()
        failures[SIMPLE_MUSE] = 503
        with self.assertRaises(litellm.ServiceUnavailableError):
            await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work(INKLING))
        self.assertEqual(seen, list(SIMPLE_FREE))

        seen.clear()
        with self.assertRaises(litellm.ServiceUnavailableError):
            await router.acompletion(model=SIMPLE_LUNA, messages=messages,
                                     metadata={"rex_simple_request_nonce": "forged"})
        self.assertEqual(seen, [])

        seen.clear()
        cooldown_cache = router.health().cooldowns
        for alias in SIMPLE_FREE:
            cooldown_cache.add_deployment_to_cooldown(alias, RuntimeError("fixture outage"), 503, 30)
        result = await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work())
        self.assertEqual(result.choices[0].message.content, "OK")
        self.assertEqual(seen, [SIMPLE_LUNA])

        seen.clear()
        cooldown_cache.add_deployment_to_cooldown(SIMPLE_MUSE, RuntimeError("fixture bad request"), 400, 30)
        with self.assertRaises((litellm.ServiceUnavailableError, RouterRateLimitError)):
            await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work())
        self.assertNotIn(SIMPLE_LUNA, seen)

        seen.clear()
        cooldown_cache.add_deployment_to_cooldown(SIMPLE_MUSE, RuntimeError("fixture outage"), 503, 30)
        with self.assertRaises((litellm.ServiceUnavailableError, RouterRateLimitError)):
            await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work(),
                                     response_format={"type": "json_object"})
        self.assertNotIn(SIMPLE_LUNA, seen)

        seen.clear()
        cooldown_cache.cooldown_store.evict_local(SIMPLE_FREE[-1])
        result = await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work())
        self.assertEqual(result.choices[0].message.content, "OK")
        self.assertEqual(seen, [SIMPLE_FREE[-1], SIMPLE_LUNA])

        seen.clear()
        failures[SIMPLE_FREE[-1]] = 200
        result = await router.acompletion(model=SIMPLE_MUSE, messages=messages, metadata=await prepare_work())
        self.assertEqual(result.choices[0].message.content, "OK")
        self.assertEqual(seen, [SIMPLE_FREE[-1]])
