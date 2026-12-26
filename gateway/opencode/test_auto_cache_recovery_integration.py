"""Functional 256K Auto switch/fallback checks; all cache counters are scripted.

Run with --binary for the isolated OpenCode/LiteLLM scenario, or --unit for
fixture regressions. No provider measurements or routing recommendation.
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
OPTIONS = ("stable", "switch", "fallback")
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
    """In-memory prefix cache scoped to one trial, not a response cache."""

    def __init__(self):
        self.warm = {}
        self.reference = None

    def observe(self, route, body, *, masked=False):
        leading = prefix(body)
        same = None if leading is None or self.reference is None else self.reference == leading
        self.reference = leading
        hits = SYNTHETIC_CACHED if leading is not None and self.warm.get(route) == leading else 0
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

    target = PRIMARY if arm == "stable" else OTHER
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
    expected_recovery = ["hit" if arm == "stable" else "switch_miss", "hit"]
    if recovery != expected_recovery:
        raise AssertionError(f"{arm}: expected {expected_recovery}, got {recovery}")
    return {"executable_success": True, "arm": arm, "recovery": recovery,
            "cached_input": [metering_fields({}, {"usage": row[4]})["cache_read_input_tokens"]
                             if row[4] is not None else None for row in state.attempts],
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
    return {"arms": arms, "opencode_version": version, "configured_context": BASELINE_WINDOW,
            "compaction_buffer": "30%", "usage_source": "scripted upstream SSE; failed attempt usage absent",
            "dependencies": "disposable LiteLLM, simulated loopback classifier and provider",
            "live_routes_verified": False, "routing_experiment": "skip_inconclusive"}


class RecoveryFixtureTests(unittest.TestCase):
    def setUp(self):
        self.body = {"messages": [{"role": "system", "content": "Fixture system"},
                                  {"role": "user", "content": PROMPTS[0]}]}
        self.cache = FixtureCache()

    def test_same_route_reuses_warm_prefix_but_not_invalidated_prefix(self):
        _, cold = self.cache.observe(PRIMARY, self.body)
        self.assertEqual(metering_fields({}, {"usage": cold})["cache_read_input_tokens"], 0)
        self.assertEqual(observation(*self.cache.observe(PRIMARY, self.body), switched=False), "hit")
        self.cache.warm.clear()
        self.assertEqual(observation(*self.cache.observe(PRIMARY, self.body), switched=False), "same_route_miss")

    def test_switch_and_natural_prefix_drop_have_different_observations(self):
        self.cache.observe(PRIMARY, self.body)
        self.assertEqual(observation(*self.cache.observe(OTHER, self.body), switched=True), "switch_miss")
        self.assertEqual(observation(*self.cache.observe(OTHER, self.body), switched=False), "hit")
        changed = deepcopy(self.body)
        changed["messages"][0]["content"] = "Fixture change"
        self.assertEqual(observation(*self.cache.observe(OTHER, changed), switched=False), "prefix_changed")
        self.assertEqual(observation(*self.cache.observe(OTHER, changed), switched=False), "hit")

    def test_tool_schema_change_prevents_attributing_miss_to_switch(self):
        self.cache.observe(PRIMARY, self.body)
        changed = dict(self.body, tools=[{"type": "function", "function": {"name": "fixture"}}])
        self.assertEqual(observation(*self.cache.observe(OTHER, changed), switched=True), "prefix_changed")

    def test_masked_usage_is_not_a_miss(self):
        self.cache.observe(PRIMARY, self.body)
        self.assertEqual(observation(*self.cache.observe(OTHER, self.body, masked=True), switched=True), "inconclusive")

    def test_executable_result_vetoes_seeded_regressions(self):
        candidate = dict(SETTINGS, actions=["audit"])
        self.assertTrue(execute_preview(json.dumps(candidate), [], write=True))
        self.assertFalse(execute_preview(json.dumps(dict(candidate, exclude_blocked=False)), [], write=True))
        self.assertFalse(execute_preview(json.dumps(dict(candidate, version="v1")), [], write=True))
        self.assertFalse(execute_preview(json.dumps(candidate), ["audit"], write=True))
        self.assertFalse(execute_preview(json.dumps(candidate)[:-1], [], write=True))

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
