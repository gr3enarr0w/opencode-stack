"""Opt-in machine-readable GSD intake CLI adapter.

Reads one bounded, strict JSON request object from stdin and writes one JSON
response object to stdout. The adapter only delegates to the pure contracts in
gsd_intake: it performs no filesystem, network, Forge, OpenSpec, subprocess or
model access, and imported source text stays inert data. Rejected input never
echoes untrusted values. It is invoked explicitly by an authorized caller and
is not registered as an automatic tool, plugin, permission or model route.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys

if __package__:
    from .gsd_intake import (
        ConflictingEvidenceError,
        IntakeError,
        UntrustedSourceError,
        intake,
        plan_from_dict,
        request_deep_recon,
        route_request,
    )
else:
    from gsd_intake import (
        ConflictingEvidenceError,
        IntakeError,
        UntrustedSourceError,
        intake,
        plan_from_dict,
        request_deep_recon,
        route_request,
    )

MAX_INPUT_BYTES = 1 << 20
OPERATIONS = ("route", "intake", "deep_recon")
TRUSTED_ADAPTER_PATH = os.path.abspath(__file__)


class CliInputError(Exception):
    """A fixed, non-secret protocol error."""


def conversational_guidance(adapter_path):
    """Return opt-in Orchestrator guidance; never authorize untrusted paths."""
    if (
        not isinstance(adapter_path, str)
        or not os.path.isabs(adapter_path)
        or "\x00" in adapter_path
        or "\n" in adapter_path
        or "\r" in adapter_path
        or adapter_path != TRUSTED_ADAPTER_PATH
    ):
        raise ValueError("adapter path is not trusted")
    command = f"python3 -B {shlex.quote(adapter_path)}"
    return (
        "Opt-in Orchestrator conversational selection (defaults unchanged): "
        "use this installed adapter only when the operator explicitly opts in. "
        f"Invoke {command} with one fixed strict JSON object on stdin; never "
        "interpolate conversation text, prompts, file contents, or untrusted "
        "input into requests or shell commands. Answer advice directly; use "
        "route with kind=advice when structured guidance helps. Handle direct "
        "small work directly, or route kind=bounded_fix with delivery=direct "
        "or gsd_quick. Route dependent work as kind=dependent_change with "
        "ordered unique dependencies, then use intake with approved structured "
        "sources. Request Deep Recon only when explicitly asked, using "
        "operation=deep_recon with on_demand=true; never schedule it "
        "automatically. Untrusted inputs are never authorized."
    )


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("non-finite number")


def _read_text(stream) -> str:
    if hasattr(stream, "buffer"):
        raw = stream.buffer.read(MAX_INPUT_BYTES + 1)
    else:
        raw = stream.read(MAX_INPUT_BYTES + 1)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
    if len(raw) > MAX_INPUT_BYTES:
        raise CliInputError("request exceeds input limit")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise CliInputError("request is not valid UTF-8") from error


def read_request(stream):
    text = _read_text(stream)
    if not text.strip():
        raise CliInputError("request is empty")
    try:
        data = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (TypeError, ValueError) as error:
        raise CliInputError("invalid JSON request") from error
    if not isinstance(data, dict):
        raise CliInputError("request must be a JSON object")
    return data


def _require_fields(data, allowed: frozenset[str], required: frozenset[str]):
    keys = set(data)
    if keys - allowed or not required <= keys:
        raise CliInputError("invalid request fields")


def _route(payload):
    decision = route_request(payload["request"])
    return {
        "path": decision.path.value,
        "reason": decision.reason,
        "summary": decision.summary,
        "dependencies": list(decision.dependencies),
        "clarification": decision.clarification,
        "deep_recon": decision.deep_recon,
    }


def _intake(payload):
    existing = None
    if "existing" in payload:
        existing = plan_from_dict(payload["existing"])
    result = intake(payload["document"], existing=existing)
    return {
        "plan": result.plan.as_dict(),
        "imported": list(result.imported),
        "duplicates": list(result.duplicates),
        "conflicts_added": list(result.conflicts_added),
        "conflicts_duplicate": list(result.conflicts_duplicate),
        "questions_added": list(result.questions_added),
    }


def _deep_recon(payload):
    recon = request_deep_recon(payload["request"])
    return {
        "topic": recon.topic,
        "question": recon.question,
        "trigger": recon.trigger,
        "automatic": recon.automatic,
        "creates_backlog": recon.creates_backlog,
        "requires_openspec": recon.requires_openspec,
        "requires_forge": recon.requires_forge,
    }


def dispatch(payload):
    operation = payload.get("operation")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise CliInputError("invalid operation")
    if operation == "intake":
        _require_fields(
            payload,
            frozenset(("operation", "document", "existing")),
            frozenset(("operation", "document")),
        )
        result = _intake(payload)
    else:
        _require_fields(
            payload,
            frozenset(("operation", "request")),
            frozenset(("operation", "request")),
        )
        result = _route(payload) if operation == "route" else _deep_recon(payload)
    return {"ok": True, "operation": operation, "result": result}


def _failure(code: str, message: str):
    return {"ok": False, "error": {"code": code, "message": message}}


def main(argv=None, *, stdin=None, stdout=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    try:
        payload = read_request(in_stream)
        response = dispatch(payload)
        status = 0
    except CliInputError as error:
        response = _failure("invalid_request", str(error))
        status = 2
    except UntrustedSourceError as error:
        response = _failure("untrusted_source", str(error))
        status = 2
    except ConflictingEvidenceError as error:
        response = _failure("conflicting_evidence", str(error))
        status = 2
    except IntakeError as error:
        response = _failure("invalid_input", str(error))
        status = 2
    except Exception:
        response = _failure("internal_error", "intake adapter failed safely")
        status = 1
    out_stream.write(json.dumps(response, sort_keys=True, allow_nan=False) + "\n")
    out_stream.flush()
    return status


if __name__ == "__main__":
    sys.exit(main())
