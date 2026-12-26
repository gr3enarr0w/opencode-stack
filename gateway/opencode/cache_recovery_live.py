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
server failover. Provider-reported usage from the rejected response is kept out
of accepted results and followup fractions, and is reported separately as
rejected and total billed counters. Every repetition has its own warmup turn,
and every warmup turn is excluded from the followup cached fraction. Reports
contain only static labels, counters, status flags and SHA-256 digests of
exact model output; prompts, keys, paths and raw session identifiers are never
emitted.

Each accepted request is reported with its provider counters, and each arm
reports a descriptive followup cached fraction excluding warmup turns. Total
input tokens differ by model and provider prefixes can already be warm across
arms, so this fraction is not attributed to routing or described as an
avoidable switch miss. Routing classification remains inconclusive and the
routing experiment is skipped unless matched executable evidence can later
isolate a switch effect.

A separate explicit ``--gateway-fallback`` mode sends one ordinary request to
an explicitly named isolated test alias matching ``test-cache-[a-z0-9-]{1,64}``
that an operator preconfigured with a
controlled failing primary upstream and a successful fallback. That request
does not send ``disable_fallbacks`` or other artificial parameters, never
changes configuration, and never creates or targets a real failing provider.
Because the gateway response alone is not trusted attempt evidence, this mode
always reports server failover as unverified; independent upstream logs are
required to establish that the gateway actually failed over.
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


def _turn_record(turn, repetition, phase, deployment, counters):
    return {
        "turn": turn,
        "repetition": repetition,
        "phase": phase,
        "deployment": deployment,
        "input_tokens": counters.get("input_tokens"),
        "cached_input_tokens": counters.get("cached_input_tokens"),
        "output_tokens": counters.get("output_tokens"),
        "fresh_input_tokens": _fresh_input(counters),
        "cached_fraction": _cached_fraction(
            counters.get("cached_input_tokens"),
            counters.get("input_tokens"),
        ),
    }


def _run_arm(arm, request_fn, key, primary_model, fallback_model, task,
             session_key, repetitions, timeout):
    outputs = []
    counter_entries = []
    followup_counter_entries = []
    rejected_counter_entries = []
    accepted_turns = []
    rejected_turns = []
    errors = []
    requests = 0
    synthetic_rejected = 0
    truncated = False

    def send(model):
        nonlocal requests
        requests += 1
        return _send(request_fn, key, _payload(model, task), session_key, timeout)

    def reject(result, repetition, phase):
        counters = result["counters"]
        rejected_counter_entries.append(counters)
        record = _turn_record(
            len(rejected_turns) + 1, repetition, phase, "primary", counters
        )
        record["output_sha256"] = _sha256(result["output"])
        rejected_turns.append(record)

    def accept(model, deployment, phase, repetition):
        nonlocal truncated
        result = send(model)
        if not result["ok"]:
            errors.append(result["error"])
            return False
        outputs.append(result["output"])
        counters = result["counters"]
        counter_entries.append(counters)
        if phase == "followup":
            followup_counter_entries.append(counters)
        accepted_turns.append(
            _turn_record(len(accepted_turns) + 1, repetition, phase,
                         deployment, counters)
        )
        truncated = truncated or result["truncated"]
        return True

    for repetition in range(1, repetitions + 1):
        if not accept(primary_model, "primary", "warmup", repetition):
            break
        if arm.name == "warm_stable":
            if not accept(primary_model, "primary", "followup", repetition):
                break
        elif arm.name == "deliberate_switch":
            if not accept(fallback_model, "fallback", "followup", repetition):
                break
        else:
            rejected = send(primary_model)
            if not rejected["ok"] or rejected["truncated"]:
                if rejected["ok"]:
                    reject(rejected, repetition, "primary_not_complete")
                # A real error or truncated primary response must not be
                # relabelled as the synthetic client rejection.
                errors.append(rejected.get("error") or "primary_not_complete")
                break
            synthetic_rejected += 1
            reject(rejected, repetition, "synthetic_rejection")
            if not accept(fallback_model, "fallback", "followup", repetition):
                break

    totals, counter_complete = _sum_counters(counter_entries)
    followup_totals, followup_complete = _sum_counters(followup_counter_entries)
    rejected_totals, rejected_complete = _sum_counters(rejected_counter_entries)
    billed_totals, billed_complete = _sum_counters(
        counter_entries + rejected_counter_entries
    )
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
        "rejected_provider_counters": rejected_totals,
        "rejected_counters_complete": rejected_complete,
        "billed_provider_counters": billed_totals,
        "billed_counters_complete": billed_complete,
        "accepted_turns": accepted_turns,
        "rejected_turns": rejected_turns,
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


def _validate_isolated_test_alias(name):
    if (
        not isinstance(name, str)
        or re.fullmatch("test-cache-[a-z0-9-]{1,64}", name) is None
    ):
        raise ValueError(
            "gateway_fallback_alias must match the isolated test alias pattern "
            "test-cache-[a-z0-9-]{1,64}"
        )


def _gateway_fallback_payload(model, task):
    # One ordinary chat request: no disable_fallbacks flag and no artificial
    # test parameters. The isolated alias configuration supplies the failover.
    return {
        "model": model,
        "messages": [{"role": "user", "content": task}],
        "max_tokens": OUTPUT_TOKENS,
    }


def run_gateway_fallback_control(task, *, request_fn=None, key=None, alias=None,
                                 opt_in=False, timeout=REQUEST_TIMEOUT):
    """Send one request to an isolated alias and report failover as unverified."""
    if opt_in is not True:
        raise ValueError("Live trial is disabled unless opt_in=True")
    if not isinstance(task, str) or not task.strip() or len(task) > MAX_TASK_CHARS:
        raise ValueError("Task must be a short non-empty string")
    _validate_isolated_test_alias(alias)
    if not isinstance(key, str) or not key:
        raise ValueError("A scoped gateway key is required")
    if request_fn is None:
        request_fn = personal_calibration.local_request

    result = _send(
        request_fn,
        key,
        _gateway_fallback_payload(alias, task),
        str(uuid4()),
        timeout,
    )
    accepted = bool(result["ok"])
    counters = (
        result["counters"]
        if accepted
        else {name: None for name in COUNTER_NAMES}
    )
    accepted_turns = []
    if accepted:
        accepted_turns.append(
            _turn_record(1, 1, "single_request", "gateway_alias", counters)
        )
    truncated = bool(result.get("truncated")) if accepted else False
    executable_success = accepted and not truncated
    errors = [] if accepted else [result["error"]]
    return {
        "mode": "manual_opt_in_gateway_fallback_control",
        "manual_opt_in": True,
        "control": "gateway_fallback",
        "alias_source": "explicit_isolated_test_alias",
        "requests": 1,
        "request_budget": 1,
        "accepted_requests": 1 if accepted else 0,
        "disable_fallbacks_sent": False,
        "num_retries_sent": False,
        "client_rejection": False,
        "fallback_injection": "none_gateway_preconfigured_alias",
        "server_failover": "unverified",
        "server_failover_verified": False,
        "trusted_attempt_evidence": None,
        "failover_evidence": "unavailable_response_not_sufficient",
        "config_changed": False,
        "outage_induced": False,
        "provider_counters": counters,
        "counter_complete": _counter_complete(counters) if accepted else False,
        "accepted_turns": accepted_turns,
        "truncated": truncated,
        "errors": errors,
        "executable_success": executable_success,
        "classification": "inconclusive" if executable_success else "executable_failure",
        "routing_experiment": "skip_inconclusive",
        "cache_attribution": "none",
        "output_sha256": [_sha256(result["output"])] if accepted else [],
        "output_comparison": "exact_sha256",
        "output_allowance_tokens": OUTPUT_TOKENS,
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
    parser.add_argument(
        "--gateway-fallback",
        action="store_true",
        help="Run only the separate single-request gateway-internal fallback control.",
    )
    parser.add_argument(
        "--gateway-fallback-alias",
        "--gateway-fallback-model",
        dest="gateway_fallback_alias",
        help="Explicit isolated test alias (test-cache-[a-z0-9-]{1,64}) "
             "preconfigured with a controlled failing primary and successful "
             "fallback.",
    )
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
    if args.gateway_fallback:
        if args.repetitions != 1:
            print("--gateway-fallback sends exactly one request; --repetitions must be 1.",
                  file=sys.stderr)
            return 2
        alias = args.gateway_fallback_alias or args.primary_model
        if not alias:
            print("--gateway-fallback requires --gateway-fallback-alias "
                  "(or an explicit --primary-model alias).", file=sys.stderr)
            return 2
        if (args.gateway_fallback_alias and args.primary_model
                and args.gateway_fallback_alias != args.primary_model):
            print("--gateway-fallback-alias and --primary-model must match.",
                  file=sys.stderr)
            return 2
        try:
            if key is None:
                key = personal_calibration.private_file(
                    personal_calibration.ROOT / "gateway-private/opencode-key"
                )
            report = run_gateway_fallback_control(
                args.task,
                request_fn=request_fn,
                key=key,
                alias=alias,
                opt_in=True,
            )
        except (OSError, ValueError) as exc:
            print("Live probe refused: " + str(exc), file=sys.stderr)
            return 2
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["executable_success"] else 1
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
