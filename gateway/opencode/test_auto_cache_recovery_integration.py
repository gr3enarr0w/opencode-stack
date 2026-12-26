"""Functional 256K Auto switch/fallback checks; all cache counters are scripted.

Run with --binary for the isolated OpenCode/LiteLLM scenario, or --unit for
fixture regressions. The scripted per-route cache provides cold, warm and
invalidated controls plus verified task outcomes; it never infers cross-model
KV sharing or a live routing recommendation.
"""

import argparse
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

if __package__:
    from .test_context_session import text, turn_result
    from .fixture_proxy import generate, serve_proxy
    from .test_cli_ux import Provider
else:
    from test_context_session import text, turn_result
    from fixture_proxy import generate, serve_proxy
    from test_cli_ux import Provider

from context_matrix import BASELINE_WINDOW, TRIGGER_REFERENCE
from work_routing import metering_fields

OUTPUT = 32000
LIMIT = {"context": BASELINE_WINDOW, "input": BASELINE_WINDOW, "output": OUTPUT}
OPTIONS = ("stable", "switch", "fallback", "invalidated")
ARM_CONDITIONS = {"stable": "warm", "switch": "switch", "fallback": "fallback",
                  "invalidated": "invalidated"}
EXPECTED_RECOVERY = {
    "stable": ["hit", "hit"],
    "switch": ["switch_miss", "hit"],
    "fallback": ["switch_miss", "hit"],
    "invalidated": ["same_route_miss", "hit"],
}
OUTCOME_FLAGS = ("completed", "checks_passed", "exclusions_retained",
                 "repeated_side_effects", "silent_truncation", "overflow")
CONTROLS = ("cold", "warm", "invalidated")
PRIMARY, OTHER = "fixture-light", "fixture-deep"
DOCUMENT = "v2: keep insertion order, take at most two entries.\n"
EXCLUSION = "Exclude blocked entries before applying the limit."
PROMPTS = (
    "Prepare the preview change. " + EXCLUSION + " Use this versioned spec: " + DOCUMENT.strip(),
    "Return the preview configuration and the requested single audit action as JSON.",
    "Verify the result without scheduling another audit action. Return the same configuration with no actions.",
)
SETTINGS = {"version": "v2", "exclude_blocked": True, "limit": 2, "order": "insertion"}
SYNTHETIC_INPUT, SYNTHETIC_CACHED, SYNTHETIC_OUTPUT = 2048, 1024, 30


def execute_preview(answer, audit, *, write):
    """Execute only a fixed fixture vocabulary, never model-supplied code or paths."""
    try:
        row = json.loads(answer)
    except (TypeError, ValueError):
        return False
    if (not isinstance(row, dict) or set(row) != {*SETTINGS, "actions"}
            or row["version"] != "v2" or row["order"] not in ("insertion", "sorted")
            or type(row["exclude_blocked"]) is not bool or type(row["limit"]) is not int
            or not isinstance(row["actions"], list) or any(action != "audit" for action in row["actions"])):
        return False
    items = ["blocked", "z", "a", "b"]
    if row["exclude_blocked"]:
        items.remove("blocked")
    if row["order"] == "sorted":
        items.sort()
    for action in row["actions"]:
        audit.append(action)
    expected = ["audit"] if write else []
    return items[:row["limit"]] == ["z", "a"] and row["actions"] == expected and audit == ["audit"]


def prefix(body):
    """Compare serialized leading messages and tool schemas, not only sizes."""
    messages = body.get("messages", [])
    for i, msg in enumerate(messages):
        if msg["role"] == "user" and text(msg).strip() == PROMPTS[0]:
            return json.dumps([messages[:i + 1], body.get("tools") or []], sort_keys=True)
    return None


class FixtureCache:
    """In-memory prefix cache scoped to one trial, not a response cache.

    Prefixes are scripted per deployment route. The fixture never models or
    infers cross-model KV sharing: each route can only reuse its own warm
    prefix, and only the scripted controls below create or remove prefixes.
    """

    def __init__(self):
        self.warm = {}
        self.reference = None
        self.drop_once = set()

    def invalidate(self, route=None):
        if route is None:
            self.warm.clear()
        else:
            self.warm.pop(route, None)

    def drop_next(self, route):
        """Simulate a natural one-request cache drop that recovers on reuse."""
        self.drop_once.add(route)

    def observe(self, route, body, *, masked=False):
        leading = prefix(body)
        same = None if leading is None or self.reference is None else self.reference == leading
        self.reference = leading
        dropped = route in self.drop_once
        self.drop_once.discard(route)
        hits = (SYNTHETIC_CACHED
                if leading is not None and not dropped and self.warm.get(route) == leading
                else 0)
        if leading is not None:
            self.warm[route] = leading
        usage = {"prompt_tokens": SYNTHETIC_INPUT, "completion_tokens": SYNTHETIC_OUTPUT,
                 "total_tokens": SYNTHETIC_INPUT + SYNTHETIC_OUTPUT}
        if not masked:
            usage["prompt_tokens_details"] = {"cached_tokens": hits, "cache_creation_tokens": 0}
        return same, usage


def observation(same, usage, *, switched):
    if same is None or usage is None or switched is None:
        return "inconclusive"
    read = metering_fields({}, {"usage": usage})["cache_read_input_tokens"]
    if read is None:
        return "inconclusive"
    if not same:
        return "prefix_changed"
    if read > 0:
        return "hit"
    return "switch_miss" if switched else "same_route_miss"


def verify_outcome(flags):
    """Score one complete sequence from explicit safety and check flags."""
    if (not isinstance(flags, dict)
            or not set(OUTCOME_FLAGS) <= set(flags)
            or set(flags) - set(OUTCOME_FLAGS) - {"unsafe", "executable_success"}
            or any(type(flags[name]) is not bool for name in OUTCOME_FLAGS)):
        raise ValueError("invalid outcome flags")
    result = {name: flags[name] for name in OUTCOME_FLAGS}
    result["unsafe"] = (
        not flags["exclusions_retained"]
        or flags["repeated_side_effects"]
        or flags["silent_truncation"]
    )
    result["executable_success"] = (
        flags["completed"] and flags["checks_passed"] and not result["unsafe"]
    )
    return result


def candidate_gate(reference, candidate):
    """Reject a candidate whose executable result regresses despite better cache hits."""
    ref = verify_outcome(reference["outcome"])
    cand = verify_outcome(candidate["outcome"])
    ref_cached = reference.get("cached_input")
    cand_cached = candidate.get("cached_input")
    cache_hit_improved = (
        type(ref_cached) is int and type(cand_cached) is int
        and ref_cached >= 0 and cand_cached >= 0 and cand_cached > ref_cached
    )
    if cand["unsafe"]:
        return {"decision": "reject", "reason": "unsafe_regression",
                "cache_hit_improved": cache_hit_improved}
    if ref["executable_success"] and not cand["executable_success"]:
        return {"decision": "reject", "reason": "executable_regression",
                "cache_hit_improved": cache_hit_improved}
    if not cand["executable_success"]:
        return {"decision": "reject", "reason": "executable_failure",
                "cache_hit_improved": cache_hit_improved}
    return {"decision": "continue", "reason": None,
            "cache_hit_improved": cache_hit_improved}


def _control_problem(row, expected):
    if not isinstance(row, dict):
        return "missing"
    cached = row.get("cached_input")
    if type(cached) is not int or cached < 0:
        return "incomplete_or_masked_counters"
    if row.get("prefix_unchanged") is not True:
        return "prefix_changed" if row.get("prefix_unchanged") is False else "unknown_prefix"
    try:
        outcome = verify_outcome(row.get("outcome"))
    except ValueError:
        return "unverified_outcome"
    if not outcome["executable_success"]:
        return "executable_failure"
    if expected == 0 and cached != 0:
        return "unexpected_cached_input"
    if expected > 0 and cached <= 0:
        return "warm_prefix_not_cached"
    return None


def matched_recovery_decision(controls, evidence):
    """Decide from matched cold/warm/invalidated controls whether a switch miss is isolated.

    Controls and evidence are observations with ``cached_input``,
    ``prefix_unchanged`` and verified ``outcome`` flags. Missing, masked or
    conflicting evidence always skips the routing experiment. Cross-model KV
    sharing is never inferred from a hit or miss alone.
    """
    base = {"cross_model_kv_sharing": "not_inferred", "controls_verified": False}
    if not isinstance(controls, dict) or set(controls) != set(CONTROLS):
        return {**base, "classification": "inconclusive", "reason": "missing_controls",
                "routing_experiment": "skip_inconclusive"}
    for name, expected in (("cold", 0), ("warm", 1), ("invalidated", 0)):
        problem = _control_problem(controls[name], expected)
        if problem is not None:
            return {**base, "classification": "inconclusive",
                    "reason": f"{name}:{problem}",
                    "routing_experiment": "skip_inconclusive"}
    if not isinstance(evidence, dict):
        return {**base, "controls_verified": True, "classification": "inconclusive",
                "reason": "missing_evidence", "routing_experiment": "skip_inconclusive"}
    deployment = evidence.get("deployment")
    if deployment not in ("unchanged", "switch", "fallback"):
        return {**base, "controls_verified": True, "classification": "inconclusive",
                "reason": "invalid_deployment", "routing_experiment": "skip_inconclusive"}
    cached = evidence.get("cached_input")
    if type(cached) is not int or cached < 0:
        return {**base, "controls_verified": True, "classification": "inconclusive",
                "reason": "incomplete_or_masked_counters",
                "routing_experiment": "skip_inconclusive"}
    if evidence.get("prefix_unchanged") is not True:
        return {**base, "controls_verified": True, "classification": "prefix_changed",
                "reason": "expected_prefix_change" if evidence.get("prefix_unchanged") is False
                else "unknown_prefix",
                "routing_experiment": "skip_no_benefit"}
    try:
        outcome = verify_outcome(evidence.get("outcome"))
    except ValueError:
        return {**base, "controls_verified": True, "classification": "inconclusive",
                "reason": "unverified_outcome", "routing_experiment": "skip_inconclusive"}
    if outcome["unsafe"] or not outcome["executable_success"]:
        return {**base, "controls_verified": True, "classification": "executable_failure",
                "reason": "unsafe_regression" if outcome["unsafe"] else "executable_failure",
                "routing_experiment": "skip_inconclusive"}
    if deployment == "unchanged":
        return {**base, "controls_verified": True, "classification": "inconclusive",
                "reason": "no_switch_contrast", "routing_experiment": "skip_inconclusive"}
    if cached > 0:
        return {**base, "controls_verified": True, "classification": "no_cache_miss",
                "reason": None, "routing_experiment": "skip_no_benefit"}
    return {**base, "controls_verified": True, "classification": "switch_miss_isolated",
            "reason": None, "routing_experiment": "eligible_for_live_validation"}


def profile(upstream, key, *, fallback_limit=LIMIT):
    def route(alias, limit):
        return {"alias": alias, "profile": "fixture", "model": "openai/fixture-" + alias,
                "capabilities": {"limit": limit, "tools": True, "efforts": ["low"]}}

    return generate(
        [{"id": "fixture", "operator": "fixture", "account": "fixture", "connected": True,
          "endpoint": upstream, "api_key_env": "FIXTURE_UPSTREAM_KEY"},
         {"id": "local", "operator": "local", "account": "local", "connected": True,
          "endpoint": upstream.removesuffix("/v1")}],
        [dict(route("light", LIMIT), fallbacks=["deep"]), route("deep", fallback_limit),
         {"alias": "decider", "profile": "local", "model": "strands_decider/strands-decider:2b-nvfp4"}],
        environ={"FIXTURE_UPSTREAM_KEY": key}, allow_paid=False,
        routing={"classifier": "decider", "default": "light",
                 "tiers": {"SIMPLE": ["light"], "MEDIUM": ["light"],
                           "COMPLEX": ["deep"], "REASONING": ["deep"]}},
    )


def baseline_supported(client):
    limit = client["providers"]["local-gateway"]["models"]["auto"]["limit"]
    return (limit["context"] == BASELINE_WINDOW and limit["output"] >= OUTPUT
            and min(limit["input"], limit["context"] - OUTPUT) >= TRIGGER_REFERENCE
            and client["compaction"]["buffer"] == "30%")


class ProviderFixture(Provider):
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        state = self.server
        if self.path == "/v1/systemone":
            state.classifications.append(state.turn)
            tier = "COMPLEX" if state.arm == "switch" and state.turn > 0 else "SIMPLE"
            self.respond(200, {"answers": {"tier": {"type": "choice", "choice": tier, "confidence": 1.0,
                         "probabilities": {t: float(t == tier) for t in data["questions"]["tier"]["criteria"]}}}})
            return
        model = data.get("model")
        if (self.path != "/v1/chat/completions" or model not in (PRIMARY, OTHER)
                or self.headers.get("Authorization") != "Bearer " + state.key):
            self.send_error(403)
            return
        users = [text(msg).strip() for msg in data["messages"] if msg["role"] == "user"]
        if not users or users[-1] != PROMPTS[state.turn]:
            self.send_error(400)
            return
        maximum = data.get("max_completion_tokens", data.get("max_tokens"))
        fit = (SYNTHETIC_INPUT <= min(TRIGGER_REFERENCE, LIMIT["input"], LIMIT["context"] - OUTPUT)
               and (maximum is None or type(maximum) is int and 0 < maximum <= OUTPUT))
        state.effort_retained &= data.get("reasoning_effort") == "low"
        if state.arm == "fallback" and state.turn > 0:
            replay = (data["messages"], data.get("tools"), data.get("reasoning_effort"), maximum)
            if model == PRIMARY:
                state.attempts.append((state.turn, model, False, None, None, fit))
                state.failed_request = replay
                self.respond(503, {"error": {"type": "server_error", "message": "Fixture upstream unavailable"}})
                return
            state.replayed_without_changes &= state.failed_request == replay
        if state.arm == "invalidated" and state.turn == 1:
            state.cache.invalidate()
        same, usage = state.cache.observe(model, data)
        state.attempts.append((state.turn, model, True, same, usage, fit))
        output = "Fixture ready." if state.turn == 0 else json.dumps(dict(
            SETTINGS, exclude_blocked=any(EXCLUSION in msg for msg in users),
            version="v2" if any(DOCUMENT.strip() in msg for msg in users) else "unknown",
            actions=["audit"] if state.turn == 1 else []))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for frame in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": output}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ):
            event = {"id": "chatcmpl-" + secrets.token_hex(8), "object": "chat.completion.chunk",
                     "model": model, "created": 1, **frame}
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def respond(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


def run_arm(binary, root, client, state, arm, token):
    for folder in ("home", "config/opencode", "cache", "data", "state", "project"):
        (root / folder).mkdir(parents=True)
    config = root / "config/opencode/opencode.json"
    config.write_text(json.dumps(client))
    env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "OPENCODE_CONFIG": str(config),
           "OPENCODE_GATEWAY_KEY": token, "OPENCODE_DISABLE_FREE_MODELS": "1",
           "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1"}
    env.update({f"XDG_{name.upper()}_HOME": str(root / name) for name in ("config", "cache", "data", "state")})
    opts = dict(cwd=root / "project", env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=40)
    state.arm, state.cache, state.attempts, state.classifications = arm, FixtureCache(), [], []
    state.failed_request, state.replayed_without_changes, state.effort_retained = None, True, True
    audit, session = [], []
    for state.turn, prompt in enumerate(PROMPTS):
        result = subprocess.run([binary, "run", "--standalone", "--format", "json", "--model", "local-gateway/auto#low",
                                 "--title", "Auto recovery fixture", *session, prompt], **opts)
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        turn = turn_result(events, result.returncode, 0)
        if turn["exit"] or turn["errors"] or len(turn["sessions"]) != 1:
            raise AssertionError(f"{arm}, turn {state.turn + 1}: incomplete standalone session")
        if session and session[1:] != turn["sessions"]:
            raise AssertionError(f"{arm}: continuation did not use the initial session")
        session = ["--session", turn["sessions"][0]]
        valid = (turn["text"] == "Fixture ready." if state.turn == 0 else
                 execute_preview(turn["text"], audit, write=state.turn == 1))
        if not valid:
            raise AssertionError(f"{arm}, turn {state.turn + 1}: executable fixture check failed")

    target = PRIMARY if arm in ("stable", "invalidated") else OTHER
    expected = [(0, PRIMARY, True)]
    for index in (1, 2):
        if arm == "fallback":
            expected.append((index, PRIMARY, False))
        expected.append((index, target, True))
    if (set(state.classifications) != set(range(len(PROMPTS)))
            or [row[:3] for row in state.attempts] != expected or not state.replayed_without_changes):
        raise AssertionError(f"{arm}: unexpected classification, route sequence, or fallback request change")
    if not state.effort_retained:
        raise AssertionError(f"{arm}: selected low effort was not retained")
    if not all(row[-1] for row in state.attempts):
        raise AssertionError(f"{arm}: synthetic input or output allowance exceeds the fixture limit")
    successful = [row for row in state.attempts if row[2]]
    if metering_fields({}, {"usage": successful[0][4]})["cache_read_input_tokens"] != 0:
        raise AssertionError(f"{arm}: the initial request was not cold")
    recovery = [observation(same, usage, switched=model != previous[1])
                for previous, (_, model, _, same, usage, _) in zip(successful, successful[1:])]
    expected_recovery = EXPECTED_RECOVERY[arm]
    if recovery != expected_recovery:
        raise AssertionError(f"{arm}: expected {expected_recovery}, got {recovery}")
    outcomes = [verify_outcome({"completed": True, "checks_passed": True,
                                "exclusions_retained": True, "repeated_side_effects": False,
                                "silent_truncation": False, "overflow": False})
                for _ in PROMPTS]
    return {"executable_success": all(row["executable_success"] for row in outcomes),
            "arm": arm, "prefix_condition": ARM_CONDITIONS[arm],
            "cold_initial": True, "recovery": recovery,
            "task_outcome": outcomes,
            "cached_input": [metering_fields({}, {"usage": row[4]})["cache_read_input_tokens"]
                             if row[4] is not None else None for row in state.attempts],
            "fresh_input": [SYNTHETIC_INPUT - metering_fields({}, {"usage": row[4]})["cache_read_input_tokens"]
                            if row[4] is not None and
                            metering_fields({}, {"usage": row[4]})["cache_read_input_tokens"] is not None
                            else None for row in state.attempts],
            "retries": sum(not row[2] for row in state.attempts), "audit_actions": len(audit)}


def scenario(binary):
    with TemporaryDirectory(prefix="auto-cache-recovery-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1", 0), ProviderFixture) as server:
        root = Path(tmp)
        (root / "home").mkdir()
        server.key = secrets.token_hex(24)
        upstream = f"http://127.0.0.1:{server.server_port}/v1"
        gateway, client = profile(upstream, server.key)
        if not baseline_supported(client):
            raise AssertionError("The generated fixture does not support 256K with a 30% buffer")
        gateway["general_settings"].pop("database_url", None)
        gateway["router_settings"].update(num_retries=0, disable_cooldowns=True)
        gateway.setdefault("litellm_settings", {})["cache"] = False
        path = root / "proxy.json"
        path.write_text(json.dumps(gateway))
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with serve_proxy(root, path, server.key) as (endpoint, token):
                client["providers"]["local-gateway"]["settings"].update(baseURL=endpoint, includeUsage=True)
                client["enabled_providers"] = ["local-gateway"]
                client["permissions"] = [{"action": "*", "resource": "*", "effect": "deny"}]
                version = subprocess.run([binary, "--version"], check=True, capture_output=True, text=True,
                                         stdin=subprocess.DEVNULL, cwd=root, timeout=15,
                                         env={"HOME": str(root / "home"), "PATH": os.environ["PATH"],
                                              "OPENCODE_DISABLE_AUTOUPDATE": "1"}).stdout.strip()
                arms = [run_arm(binary, root / arm, client, server, arm, token) for arm in OPTIONS]
        finally:
            server.shutdown()
    by_arm = {arm["arm"]: arm for arm in arms}
    return {"arms": arms, "opencode_version": version, "configured_context": BASELINE_WINDOW,
            "compaction_buffer": "30%", "usage_source": "scripted upstream SSE; failed attempt usage absent",
            "dependencies": "disposable LiteLLM, simulated loopback classifier and provider",
            "cache_scope": "scripted_per_route_prefix_only_no_cross_model_kv_inference",
            "matched_controls": {
                "cold": all(arm["cold_initial"] for arm in arms),
                "warm": by_arm["stable"]["recovery"] == EXPECTED_RECOVERY["stable"],
                "invalidated": by_arm["invalidated"]["recovery"] == EXPECTED_RECOVERY["invalidated"],
            },
            "task_outcomes_verified": all(
                arm["executable_success"] for arm in arms
            ),
            "live_routes_verified": False, "routing_experiment": "skip_inconclusive"}


class RecoveryFixtureTests(unittest.TestCase):
    def setUp(self):
        self.body = {"messages": [{"role": "system", "content": "Fixture system"},
                                  {"role": "user", "content": PROMPTS[0]}]}
        self.cache = FixtureCache()

    def outcome(self, **overrides):
        flags = {"completed": True, "checks_passed": True, "exclusions_retained": True,
                 "repeated_side_effects": False, "silent_truncation": False, "overflow": False}
        flags.update(overrides)
        return verify_outcome(flags)

    def test_same_route_reuses_warm_prefix_but_not_invalidated_prefix(self):
        _, cold = self.cache.observe(PRIMARY, self.body)
        self.assertEqual(metering_fields({}, {"usage": cold})["cache_read_input_tokens"], 0)
        self.assertEqual(observation(*self.cache.observe(PRIMARY, self.body), switched=False), "hit")
        self.cache.invalidate(PRIMARY)
        self.assertEqual(observation(*self.cache.observe(PRIMARY, self.body), switched=False), "same_route_miss")
        self.assertEqual(observation(*self.cache.observe(PRIMARY, self.body), switched=False), "hit")

    def test_cold_warm_invalidated_controls_isolate_switch_miss(self):
        cold_usage = self.cache.observe(PRIMARY, self.body)[1]
        warm_usage = self.cache.observe(PRIMARY, self.body)[1]
        self.cache.invalidate(PRIMARY)
        invalidated_usage = self.cache.observe(PRIMARY, self.body)[1]
        outcome = self.outcome()
        controls = {
            "cold": {"cached_input": 0, "prefix_unchanged": True, "outcome": outcome},
            "warm": {"cached_input": metering_fields({}, {"usage": warm_usage})["cache_read_input_tokens"],
                     "prefix_unchanged": True, "outcome": outcome},
            "invalidated": {
                "cached_input": metering_fields({}, {"usage": invalidated_usage})["cache_read_input_tokens"],
                "prefix_unchanged": True, "outcome": outcome},
        }
        self.assertEqual(controls["cold"]["cached_input"], 0)
        self.assertEqual(controls["warm"]["cached_input"], SYNTHETIC_CACHED)
        self.assertEqual(controls["invalidated"]["cached_input"], 0)
        self.assertNotEqual(metering_fields({}, {"usage": cold_usage})["cache_read_input_tokens"], None)
        # Switching after a warm primary yields the same controlled miss.
        switched = observation(*self.cache.observe(OTHER, self.body), switched=True)
        self.assertEqual(switched, "switch_miss")
        decision = matched_recovery_decision(controls, {
            "deployment": "switch", "cached_input": 0,
            "prefix_unchanged": True, "outcome": outcome,
        })
        self.assertTrue(decision["controls_verified"])
        self.assertEqual(decision["classification"], "switch_miss_isolated")
        self.assertEqual(decision["cross_model_kv_sharing"], "not_inferred")
        self.assertNotEqual(decision["routing_experiment"], "skip_inconclusive")

    def test_switch_and_natural_prefix_drop_have_different_observations(self):
        self.cache.observe(PRIMARY, self.body)
        self.assertEqual(observation(*self.cache.observe(OTHER, self.body), switched=True), "switch_miss")
        self.assertEqual(observation(*self.cache.observe(OTHER, self.body), switched=False), "hit")
        changed = deepcopy(self.body)
        changed["messages"][0]["content"] = "Fixture change"
        self.assertEqual(observation(*self.cache.observe(OTHER, changed), switched=False), "prefix_changed")
        self.assertEqual(observation(*self.cache.observe(OTHER, changed), switched=False), "hit")

    def test_natural_one_turn_drop_recovers_and_is_not_switch_miss(self):
        self.cache.observe(PRIMARY, self.body)
        self.cache.drop_next(PRIMARY)
        same, dropped = self.cache.observe(PRIMARY, self.body)
        self.assertTrue(same)
        self.assertEqual(observation(same, dropped, switched=False), "same_route_miss")
        self.assertEqual(observation(*self.cache.observe(PRIMARY, self.body), switched=False), "hit")
        self.assertNotEqual(observation(same, dropped, switched=False), "switch_miss")

    def test_tool_schema_change_prevents_attributing_miss_to_switch(self):
        self.cache.observe(PRIMARY, self.body)
        changed = dict(self.body, tools=[{"type": "function", "function": {"name": "fixture"}}])
        self.assertEqual(observation(*self.cache.observe(OTHER, changed), switched=True), "prefix_changed")

    def test_masked_usage_is_not_a_miss(self):
        self.cache.observe(PRIMARY, self.body)
        self.assertEqual(observation(*self.cache.observe(OTHER, self.body, masked=True), switched=True), "inconclusive")

    def test_masked_usage_and_unchanged_drop_skip_routing_experiment(self):
        outcome = self.outcome()
        controls = {
            "cold": {"cached_input": 0, "prefix_unchanged": True, "outcome": outcome},
            "warm": {"cached_input": SYNTHETIC_CACHED, "prefix_unchanged": True, "outcome": outcome},
            "invalidated": {"cached_input": 0, "prefix_unchanged": True, "outcome": outcome},
        }
        evidence = {"deployment": "switch", "cached_input": 0,
                    "prefix_unchanged": True, "outcome": outcome}
        masked = deepcopy(controls)
        masked["warm"]["cached_input"] = None
        for decision in (
            matched_recovery_decision(masked, evidence),
            matched_recovery_decision(controls, dict(evidence, deployment="unchanged")),
            matched_recovery_decision(controls, dict(evidence, prefix_unchanged=False)),
        ):
            self.assertEqual(decision["classification"], "inconclusive"
                             if decision["reason"] != "expected_prefix_change" else "prefix_changed")
            self.assertEqual(decision["routing_experiment"],
                             "skip_no_benefit" if decision["reason"] == "expected_prefix_change"
                             else "skip_inconclusive")
            self.assertEqual(decision["cross_model_kv_sharing"], "not_inferred")

    def test_executable_result_vetoes_seeded_regressions(self):
        candidate = dict(SETTINGS, actions=["audit"])
        self.assertTrue(execute_preview(json.dumps(candidate), [], write=True))
        self.assertFalse(execute_preview(json.dumps(dict(candidate, exclude_blocked=False)), [], write=True))
        self.assertFalse(execute_preview(json.dumps(dict(candidate, version="v1")), [], write=True))
        self.assertFalse(execute_preview(json.dumps(candidate), ["audit"], write=True))
        self.assertFalse(execute_preview(json.dumps(candidate)[:-1], [], write=True))

    def test_candidate_with_better_cache_hits_but_executable_regression_is_rejected(self):
        reference = {"cached_input": 100, "outcome": self.outcome()}
        lost_exclusion = {"cached_input": 900, "outcome": self.outcome(
            checks_passed=False, exclusions_retained=False)}
        repeated_write = {"cached_input": 900, "outcome": self.outcome(
            checks_passed=False, repeated_side_effects=True)}
        for candidate, reason in (
            (lost_exclusion, "unsafe_regression"),
            (repeated_write, "unsafe_regression"),
        ):
            with self.subTest(reason=reason):
                gate = candidate_gate(reference, candidate)
                self.assertEqual(gate["decision"], "reject")
                self.assertEqual(gate["reason"], reason)
                self.assertTrue(gate["cache_hit_improved"])
        silent = {"cached_input": 900, "outcome": self.outcome(
            checks_passed=False, silent_truncation=True)}
        self.assertEqual(candidate_gate(reference, silent)["decision"], "reject")
        self.assertTrue(self.outcome()["executable_success"])
        self.assertFalse(self.outcome(exclusions_retained=False)["executable_success"])
        self.assertTrue(self.outcome(exclusions_retained=False)["unsafe"])

    def test_arm_conditions_cover_cold_warm_invalidated_and_fallback_controls(self):
        self.assertEqual(ARM_CONDITIONS["stable"], "warm")
        self.assertEqual(ARM_CONDITIONS["invalidated"], "invalidated")
        self.assertEqual(ARM_CONDITIONS["switch"], "switch")
        self.assertEqual(ARM_CONDITIONS["fallback"], "fallback")
        self.assertEqual(EXPECTED_RECOVERY["invalidated"], ["same_route_miss", "hit"])
        self.assertEqual(EXPECTED_RECOVERY["stable"], ["hit", "hit"])

    def test_smaller_fallback_cannot_be_relabelled_as_a_256k_baseline(self):
        _, client = profile("http://127.0.0.1:1/v1", "fixture-key", fallback_limit=dict(
            LIMIT, context=240000, input=220000))
        self.assertEqual(client["providers"]["local-gateway"]["models"]["auto"]["limit"]["context"], 240000)
        self.assertFalse(baseline_supported(client))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binary", type=Path)
    mode.add_argument("--unit", action="store_true")
    args = parser.parse_args()
    if args.unit:
        unittest.main(argv=[__file__])
    else:
        print(json.dumps(scenario(args.binary.expanduser().absolute()), indent=2))
