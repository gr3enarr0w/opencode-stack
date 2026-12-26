"""Manually opt-in bounded live switch/fallback cache probe.

This command is never run by automated checks. It sends a small fixed-budget
chat completion through the scoped local key and the main gateway only. The
three arms share one session id per arm and differ by one deployment factor:

* ``warm_stable``: two requests to the primary deployment.
* ``deliberate_switch``: warm primary, then a request to the fallback alias.
* ``client_fallback_after_rejection``: warm primary, a normal primary response
  that the client deliberately rejects without causing an outage, then the
  same request to the fallback alias.

The injected client rejection is local and explicitly distinct from a real
server failover. Provider-reported usage from the rejected response is
excluded. Reports contain only static labels, counters, status flags and
SHA-256 digests of exact model output; prompts, keys, paths and raw session
identifiers are never emitted.

Each accepted request is reported with its provider counters, and each arm
reports a descriptive followup cached fraction excluding the first warmup
turn. Total input tokens differ by model and provider prefixes can already be
warm across arms, so this fraction is not attributed to routing or described
as an avoidable switch miss. Routing classification remains inconclusive and
the routing experiment is skipped unless matched executable evidence can later
isolate a switch effect.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from uuid import uuid4

_GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

import personal_calibration


MAX_REQUESTS_PER_ARM = 3
MAX_REPETITIONS = 2
MAX_TASK_CHARS = 2000
OUTPUT_TOKENS = 128
REQUEST_TIMEOUT = 45
DEFAULT_TASK = "Return exactly OK."
SAFE_MODEL = re.compile(r"[A-Za-z0-9_.:/-]{1,160}")
COUNTER_NAMES = ("input_tokens", "cached_input_tokens", "output_tokens")


@dataclass(frozen=True)
class Arm:
    name: str
    deployment_action: str
    fallback_kind: str
    server_failover: bool
    synthetic_exclusion: bool
    max_requests: int


def build_arms():
    """Return the frozen, bounded one-factor arm plan."""
    return (
        Arm("warm_stable", "unchanged", "none", False, False, 2),
        Arm("deliberate_switch", "switch", "none", False, False, 2),
        Arm(
            "client_fallback_after_rejection",
            "switch",
            "client_synthetic_rejection",
            False,
            True,
            MAX_REQUESTS_PER_ARM,
        ),
    )


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _first(*values):
    for value in values:
        if _count(value) is not None:
            return value
    return None


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def provider_counters(response):
    """Extract only provider-reported token counters, never estimates."""
    usage = _mapping(response).get("usage")
    usage = _mapping(usage)
    prompt_details = _mapping(usage.get("prompt_tokens_details"))
    input_details = _mapping(usage.get("input_tokens_details"))
    opencode = _mapping(usage.get("opencode"))
    tokens = _mapping(opencode.get("tokens"))
    counters = {
        "input_tokens": _first(
            usage.get("prompt_tokens"),
            usage.get("input_tokens"),
            tokens.get("input"),
        ),
        "cached_input_tokens": _first(
            prompt_details.get("cached_tokens"),
            input_details.get("cached_tokens"),
            usage.get("cache_read_input_tokens"),
            usage.get("prompt_cache_hit_tokens"),
            tokens.get("cache_read"),
        ),
        "output_tokens": _first(
            usage.get("completion_tokens"),
            usage.get("output_tokens"),
            tokens.get("output"),
        ),
    }
    return counters


def _counter_complete(counters):
    return all(counters.get(name) is not None for name in COUNTER_NAMES)


def _cached_fraction(cached, total):
    if _count(cached) is None or _count(total) is None:
        return None
    if total <= 0 or cached > total:
        return None
    return cached / total


def _fresh_input(counters):
    total = counters.get("input_tokens")
    cached = counters.get("cached_input_tokens")
    if _count(total) is None or _count(cached) is None or cached > total:
        return None
    return total - cached


def _sum_counters(entries):
    totals = {name: None for name in COUNTER_NAMES}
    if not entries:
        return totals, False
    complete = True
    for name in COUNTER_NAMES:
        values = [entry.get(name) for entry in entries]
        if all(_count(value) is not None for value in values):
            totals[name] = sum(values)
        else:
            complete = False
    return totals, complete


def _payload(model, task):
    # Per-request retries and gateway fallbacks are disabled so any fallback in
    # this probe is visibly client-controlled, not induced or hidden server-side.
    return {
        "model": model,
        "messages": [{"role": "user", "content": task}],
        "max_tokens": OUTPUT_TOKENS,
        "num_retries": 0,
        "disable_fallbacks": True,
    }


def _parse_response(response):
    if not isinstance(response, Mapping):
        return {"ok": False, "error": "invalid_response"}
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        return {"ok": False, "error": "missing_output"}
    choice = choices[0]
    message = choice.get("message")
    output = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(output, str) or not output:
        return {"ok": False, "error": "missing_output"}
    counters = provider_counters(response)
    return {
        "ok": True,
        "error": None,
        "output": output,
        "truncated": choice.get("finish_reason") == "length",
        "counters": counters,
        "counters_complete": _counter_complete(counters),
    }


def _send(request_fn, key, payload, session_key, timeout):
    try:
        response = request_fn(
            "/v1/chat/completions",
            key,
            payload,
            session=False,
            timeout=timeout,
            session_key=session_key,
        )
    except HTTPError as exc:
        return {"ok": False, "error": personal_calibration.gateway_failure_outcome(exc.code)}
    except (URLError, TimeoutError):
        return {"ok": False, "error": "service_outage"}
    except Exception:
        return {"ok": False, "error": "request_error"}
    return _parse_response(response)


def _sha256(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _validate_model(name, label):
    if not isinstance(name, str) or not SAFE_MODEL.fullmatch(name):
        raise ValueError(f"{label} must be a safe model alias")


def _run_arm(arm, request_fn, key, primary_model, fallback_model, task,
             session_key, repetitions, timeout):
    outputs = []
    counter_entries = []
    accepted_turns = []
    errors = []
    requests = 0
    synthetic_rejected = 0
    truncated = False

    def send(model):
        nonlocal requests
        requests += 1
        return _send(request_fn, key, _payload(model, task), session_key, timeout)

    def accept(model, deployment):
        nonlocal truncated
        result = send(model)
        if not result["ok"]:
            errors.append(result["error"])
            return False
        outputs.append(result["output"])
        counter_entries.append(result["counters"])
        counters = result["counters"]
        accepted_turns.append({
            "turn": len(accepted_turns) + 1,
            "phase": "warmup" if not accepted_turns else "followup",
            "deployment": deployment,
            "input_tokens": counters.get("input_tokens"),
            "cached_input_tokens": counters.get("cached_input_tokens"),
            "output_tokens": counters.get("output_tokens"),
            "fresh_input_tokens": _fresh_input(counters),
            "cached_fraction": _cached_fraction(
                counters.get("cached_input_tokens"),
                counters.get("input_tokens"),
            ),
        })
        truncated = truncated or result["truncated"]
        return True

    for _ in range(repetitions):
        if not accept(primary_model, "primary"):
            break
        if arm.name == "warm_stable":
            if not accept(primary_model, "primary"):
                break
        elif arm.name == "deliberate_switch":
            if not accept(fallback_model, "fallback"):
                break
        else:
            rejected = send(primary_model)
            if not rejected["ok"] or rejected["truncated"]:
                # A real error or truncated primary response must not be
                # relabelled as the synthetic client rejection.
                errors.append(rejected.get("error") or "primary_not_complete")
                break
            synthetic_rejected += 1
            if not accept(fallback_model, "fallback"):
                break

    totals, counter_complete = _sum_counters(counter_entries)
    followup_totals, followup_complete = _sum_counters(counter_entries[1:])
    followup_fraction = (
        _cached_fraction(
            followup_totals["cached_input_tokens"],
            followup_totals["input_tokens"],
        )
        if followup_complete
        else None
    )
    expected_outputs = 2 * repetitions
    executable_success = (
        not errors
        and not truncated
        and len(outputs) == expected_outputs
        and all(isinstance(output, str) and output for output in outputs)
    )
    return {
        "outputs": outputs,
        "provider_counters": totals,
        "counter_complete": counter_complete,
        "accepted_turns": accepted_turns,
        "followup_cached_fraction": followup_fraction,
        "followup_counters_complete": followup_complete,
        "followup_excludes_warmup": True,
        "requests": requests,
        "accepted_requests": len(outputs),
        "synthetic_rejected_requests": synthetic_rejected,
        "synthetic_excluded": arm.synthetic_exclusion,
        "fallback_kind": arm.fallback_kind,
        "server_failover": arm.server_failover,
        "deployment_action": arm.deployment_action,
        "truncated": truncated,
        "errors": errors,
        "executable_success": executable_success,
        "output_sha256": [_sha256(output) for output in outputs],
    }


def run_live_trial(task, *, request_fn=None, key=None, primary_model=None,
                   fallback_model=None, repetitions=1, opt_in=False,
                   timeout=REQUEST_TIMEOUT):
    """Run the bounded three-arm live probe and return a redacted report."""
    if opt_in is not True:
        raise ValueError("Live trial is disabled unless opt_in=True")
    if not isinstance(task, str) or not task.strip() or len(task) > MAX_TASK_CHARS:
        raise ValueError("Task must be a short non-empty string")
    _validate_model(primary_model, "primary_model")
    _validate_model(fallback_model, "fallback_model")
    if type(repetitions) is not int or not 1 <= repetitions <= MAX_REPETITIONS:
        raise ValueError("Repetitions are bounded to 1.." + str(MAX_REPETITIONS))
    if not isinstance(key, str) or not key:
        raise ValueError("A scoped gateway key is required")
    if request_fn is None:
        request_fn = personal_calibration.local_request

    arms = build_arms()
    results = {}
    for arm in arms:
        # One in-memory session identifier is shared by every request in this
        # arm and is never placed in the report.
        results[arm.name] = _run_arm(
            arm,
            request_fn,
            key,
            primary_model,
            fallback_model,
            task,
            str(uuid4()),
            repetitions,
            timeout,
        )

    baseline = results["warm_stable"]["outputs"]
    for value in results.values():
        value["exact_output_match"] = bool(baseline) and value["outputs"] == baseline
        value.pop("outputs")

    all_executable = all(value["executable_success"] for value in results.values())
    exact_output = all(value["exact_output_match"] for value in results.values())
    classification = "executable_failure" if not all_executable else "inconclusive"

    return {
        "mode": "manual_opt_in_live_probe",
        "manual_opt_in": True,
        "arms": results,
        "executable_success": all_executable,
        "exact_output": exact_output,
        "classification": classification,
        "routing_experiment": "skip_inconclusive",
        "cache_attribution": "none",
        "cache_observation_limits": [
            "total_input_tokens_differ_by_model",
            "provider_prefixes_may_be_warm_across_arms",
        ],
        "provider_reported_counters": True,
        "synthetic_exclusion": True,
        "fallback_injection": {
            "kind": "client_synthetic_rejection",
            "distinct_from_server_failover": True,
        },
        "server_failover": False,
        "outage_induced": False,
        "config_changed": False,
        "session_scope": "one_shared_session_per_arm",
        "output_comparison": "exact_sha256",
        "repetitions": repetitions,
        "output_allowance_tokens": OUTPUT_TOKENS,
        "max_requests_per_arm": MAX_REQUESTS_PER_ARM,
        "request_budget": sum(arm.max_requests for arm in arms) * repetitions,
    }


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--opt-in-live",
        action="store_true",
        help="Explicitly allow bounded live requests to the fixed main gateway.",
    )
    parser.add_argument("--primary-model", help="Scoped model alias for the stable arm.")
    parser.add_argument("--fallback-model", help="Scoped model alias for switch/fallback.")
    parser.add_argument("--task", default=DEFAULT_TASK, help="Small replay task text.")
    parser.add_argument("--repetitions", type=int, default=1,
                        help="Repetitions, bounded to 1..%d." % MAX_REPETITIONS)
    return parser


def main(argv=None, *, request_fn=None, key=None):
    args = _parser().parse_args(argv)
    if not args.opt_in_live:
        print("Refusing live probe: pass --opt-in-live explicitly. "
              "Automated suites never run this command.", file=sys.stderr)
        return 2
    if not args.primary_model or not args.fallback_model:
        print("--opt-in-live requires --primary-model and --fallback-model.", file=sys.stderr)
        return 2
    try:
        if key is None:
            key = personal_calibration.private_file(
                personal_calibration.ROOT / "gateway-private/opencode-key"
            )
        report = run_live_trial(
            args.task,
            request_fn=request_fn,
            key=key,
            primary_model=args.primary_model,
            fallback_model=args.fallback_model,
            repetitions=args.repetitions,
            opt_in=True,
        )
    except (OSError, ValueError) as exc:
        print("Live probe refused: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["executable_success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
