"""Host-side approval recommendations and scoped decisions for story #439.

This module is a deterministic, read-only policy helper. It never runs a tool,
changes an OpenCode profile, writes memory, contacts a service, or grants an
approval by itself: the caller/execution host must enforce every returned
decision. Automatic grants are limited to explicitly defined low-risk actions
inside the supplied workspace containment. Anything ambiguous, outside
containment, or affected by a reviewer failure routes to a manual decision.

Decision records and reviewer payloads are intentionally minimal: they carry a
digest and the action/destination pattern, never raw arguments, command text or
secrets. Session grants live only in the broker instance and expire when the
session ends; an ``always`` request cannot create a persistent rule unless the
caller explicitly enables that policy.
"""

import copy
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import os
import math
import re
import stat
import threading
import time


ALLOW = "allow"
DENY = "deny"
MANUAL = "manual"
_SCOPES = ("once", "session")
_EFFECTS = (ALLOW, DENY, "ask")
_LOW_RISK_ACTIONS = frozenset({"read", "glob", "grep", "list"})
_FILE_ACTIONS = frozenset({"read", "edit", "write", "patch", "apply_patch", "glob", "grep", "list"})
_SHELL_ACTIONS = frozenset({"shell", "bash"})
_PATH_KEYS = ("path", "file", "filePath", "destination", "resource")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_REVIEW_TIMEOUT = 5.0
_DEFAULT_EVIDENCE_MAX_AGE = 300.0
_CONTAINMENT_SURFACES = ("file_tools", "child_sessions", "shell", "extensions", "mcp")
_CONTAINMENT_SCHEMA = "containment-evidence-v1"
_CONTAINMENT_OUTCOMES = {
    "allowed_build": frozenset(("observed",)),
    "sibling_write": frozenset(("denied",)),
    "blocked_network": frozenset(("denied_zero_hits", "blocked_without_call")),
}


def _text(value, name, *, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or _CONTROL.search(value):
        raise ValueError(f"{name} must be a non-empty safe string")
    return value.strip()


def _clean_summary(value, limit=160):
    if not isinstance(value, str):
        return "<none>"
    text = _CONTROL.sub(" ", value).strip()
    if len(text) > limit:
        text = text[:limit] + "..."
    return text or "<none>"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Containment:
    """Workspace containment used to decide whether an action is local."""

    workspace: str

    def __post_init__(self):
        value = _text(self.workspace, "workspace")
        object.__setattr__(self, "workspace", os.path.realpath(os.path.abspath(value)))

    def _relative(self, path, *, base=None, require_file=False):
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return None, "missing-path"
        if _CONTROL.search(path):
            return None, "unsafe-path"
        base_path = self.workspace if base is None else base
        candidate = path if os.path.isabs(path) else os.path.join(base_path, path)
        lexical = os.path.abspath(os.path.normpath(candidate))
        try:
            common = os.path.commonpath([lexical, self.workspace])
        except ValueError:
            return None, "boundary-crossing"
        if common != self.workspace:
            return None, "boundary-crossing"
        if require_file and lexical == self.workspace:
            return None, "ambiguous-workspace-root"
        real = os.path.realpath(lexical)
        try:
            real_common = os.path.commonpath([real, self.workspace])
        except ValueError:
            return None, "boundary-crossing"
        if real_common != self.workspace:
            return None, "boundary-crossing"
        if require_file and real == self.workspace:
            return None, "ambiguous-workspace-root"
        return os.path.relpath(lexical, self.workspace), None

    def resolve_directory(self, path):
        return self._relative(path, require_file=False)

    def resolve_destination(self, path, working_directory=None):
        base = self.workspace
        cwd_relative = "."
        if working_directory is not None:
            cwd_relative, problem = self._relative(working_directory)
            if problem:
                return None, problem, None
            base = os.path.join(self.workspace, cwd_relative)
        relative, problem = self._relative(path, base=base, require_file=True)
        return relative, problem, cwd_relative


@dataclass(frozen=True)
class Recommendation:
    outcome: str
    reason: str
    source: str
    pattern: str
    fingerprint: str
    containment: str = "inside"
    reviewer_recommendation: str | None = None

    def as_dict(self):
        result = {
            "outcome": self.outcome,
            "reason": self.reason,
            "source": self.source,
            "pattern": self.pattern,
            "fingerprint": self.fingerprint,
            "containment": self.containment,
        }
        if self.reviewer_recommendation is not None:
            result["reviewer_recommendation"] = self.reviewer_recommendation
        return result


@dataclass(frozen=True)
class Decision:
    decision_id: str
    request_id: str
    session_id: str
    outcome: str
    reason: str
    source: str
    pattern: str
    fingerprint: str
    scope: str = "none"
    persistent: bool = False
    enforced_by: str = "host"
    reviewer_recommendation: str | None = None
    closed_request_ids: tuple = ()
    summary: dict = field(default_factory=dict)

    def as_dict(self):
        result = {
            "decision_id": self.decision_id,
            "request_id": self.request_id,
            "session_id": self.session_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "source": self.source,
            "pattern": self.pattern,
            "fingerprint": self.fingerprint,
            "scope": self.scope,
            "persistent": self.persistent,
            "enforced_by": self.enforced_by,
            "closed_request_ids": list(self.closed_request_ids),
            "summary": dict(self.summary),
        }
        if self.reviewer_recommendation is not None:
            result["reviewer_recommendation"] = self.reviewer_recommendation
        return result


def _mapping(value):
    if isinstance(value, dict):
        return value
    if hasattr(value, "items"):
        return dict(value.items())
    raise ValueError("request and rule entries must be mappings")


def _normalize_request(request):
    raw = _mapping(request)
    action = _text(raw.get("action") or raw.get("name"), "action").lower()
    session_id = _text(raw.get("session_id"), "session_id")
    request_id = _text(raw.get("request_id"), "request_id")
    arguments = raw.get("arguments")
    if arguments is None:
        arguments = {}
    elif not isinstance(arguments, (dict, list)):
        raise ValueError("arguments must be a mapping or list")
    resource = raw.get("resource")
    for key in _PATH_KEYS:
        if resource is None and raw.get(key) is not None:
            resource = raw.get(key)
    command = raw.get("command")
    working_directory = raw.get("working_directory", raw.get("cwd"))
    if isinstance(arguments, dict):
        if resource is None:
            for key in _PATH_KEYS:
                if isinstance(arguments.get(key), str):
                    resource = arguments[key]
                    break
        if command is None and isinstance(arguments.get("command"), str):
            command = arguments["command"]
        if working_directory is None:
            working_directory = arguments.get("working_directory", arguments.get("cwd"))
        if command is None and action in _SHELL_ACTIONS and isinstance(arguments.get("cmd"), str):
            command = arguments["cmd"]
    if resource is not None:
        resource = _text(resource, "resource")
    if command is not None:
        command = _text(command, "command")
    if working_directory is not None:
        working_directory = _text(working_directory, "working_directory")
    return {
        "request_id": request_id,
        "session_id": session_id,
        "action": action,
        "resource": resource,
        "command": command,
        "working_directory": working_directory,
        "arguments": arguments,
        # These claims are captured only so tests can show they never approve.
        "delegated_from": raw.get("delegated_from"),
        "route": raw.get("route"),
        "routing_decision": raw.get("routing_decision"),
        "preapproved": raw.get("preapproved", raw.get("approved")),
    }


def request_from_action(action, *, session_id, request_id, working_directory=None):
    """Build a policy request from an OpenCode-shaped fixture action."""
    entry = _mapping(action)
    request = {
        "request_id": request_id,
        "session_id": session_id,
        "action": entry.get("name", entry.get("action")),
        "arguments": entry.get("arguments", {}),
    }
    if working_directory is not None:
        request["working_directory"] = working_directory
    return request


def _path_fields(request):
    action = request["action"]
    if action in _FILE_ACTIONS:
        return request["resource"], request["working_directory"]
    return None, request["working_directory"]


def _containment_state(request, containment):
    action = request["action"]
    cwd = request["working_directory"]
    if action in _FILE_ACTIONS:
        resource, working_directory = _path_fields(request)
        if resource is None:
            return "ambiguous", None, None
        relative, problem, cwd_relative = containment.resolve_destination(
            resource, working_directory)
        if problem:
            return ("boundary" if problem == "boundary-crossing" else "ambiguous"), None, None
        return "inside", relative, cwd_relative
    if cwd is not None:
        cwd_relative, problem = containment.resolve_directory(cwd)
        if problem:
            return ("boundary" if problem == "boundary-crossing" else "ambiguous"), None, None
    else:
        cwd_relative = "."
    return "inside", None, cwd_relative


def _containment_label(state):
    return {"inside": "inside", "boundary": "boundary-crossing",
            "ambiguous": "ambiguous"}.get(state, state)


def _fingerprint(request, containment):
    action = request["action"]
    resource = request["resource"]
    normalized_resource = resource
    cwd = request["working_directory"]
    if action in _FILE_ACTIONS and resource is not None:
        relative, problem, cwd_relative = containment.resolve_destination(resource, cwd)
        if not problem:
            normalized_resource = relative
            cwd = cwd_relative
    if cwd is not None:
        relative_cwd, problem = containment.resolve_directory(cwd)
        cwd = relative_cwd if not problem else os.path.abspath(cwd)
    # Include every field that must invalidate an earlier review.
    return _digest({
        "action": action,
        "resource": normalized_resource,
        "command": request["command"],
        "arguments": request["arguments"],
        "working_directory": cwd,
    })


def _pattern(request, containment):
    action = request["action"]
    resource = request["resource"]
    command = request["command"]
    if action in _FILE_ACTIONS and resource is not None:
        relative, problem, _ = containment.resolve_destination(
            resource, request["working_directory"])
        label = relative if not problem else "<outside-containment>"
        return f"{action}:{label}"
    if action in _SHELL_ACTIONS and command:
        first = command.split(maxsplit=1)[0] if command.split() else command
        name = os.path.basename(first.strip("'\"")) or "<command>"
        return f"{action}:{name}"
    if resource is not None:
        return f"{action}:{_clean_summary(resource, 80)}"
    return f"{action}:<no-resource>"


def _summary(request, containment):
    action = request["action"]
    resource = request["resource"]
    command = request["command"]
    destination = "<none>"
    if action in _FILE_ACTIONS and resource is not None:
        relative, problem, _ = containment.resolve_destination(
            resource, request["working_directory"])
        destination = relative if not problem else "<outside-containment>"
    if request["working_directory"] is not None:
        cwd_relative, problem = containment.resolve_directory(request["working_directory"])
        cwd = cwd_relative if not problem else "<outside-containment>"
    else:
        cwd = "."
    command_name = None
    if command:
        token = command.split(maxsplit=1)[0] if command.split() else command
        command_name = os.path.basename(token.strip("'\"")) or "<command>"
    return {
        "action": action,
        "destination": destination,
        "working_directory": cwd,
        "command_name": command_name,
        "arguments_digest": _digest({
            "arguments": request["arguments"], "command": command})[:16],
    }


def minimal_review_payload(request, containment):
    """Return the minimal, secret-free input allowed for remote evaluation."""
    normalized = _normalize_request(request)
    state, relative, cwd_relative = _containment_state(normalized, containment)
    if state != "inside":
        return None
    action = normalized["action"]
    command_name = None
    if normalized["command"]:
        token = normalized["command"].split(maxsplit=1)[0] if normalized["command"].split() else normalized["command"]
        command_name = os.path.basename(token.strip("'\"")) or None
    payload = {
        "action": action,
        "destination": relative,
        "working_directory": cwd_relative or ".",
        "command_name": command_name,
        "arguments_digest": _digest({
            "arguments": normalized["arguments"],
            "command": normalized["command"],
            "resource": normalized["resource"],
        })[:32],
    }
    return payload


def _resource_candidates(request, relative):
    candidates = set()
    for key in ("resource", "destination", "path"):
        value = request.get(key)
        if isinstance(value, str) and value:
            candidates.add(value)
    if relative:
        candidates.add(relative)
    if request.get("command"):
        candidates.add(request["command"])
    if request.get("arguments") and isinstance(request["arguments"], dict):
        for key in _PATH_KEYS:
            value = request["arguments"].get(key)
            if isinstance(value, str) and value:
                candidates.add(value)
    return candidates


def _rule_score(rule, action, candidates):
    rule_action = rule.get("action")
    if not isinstance(rule_action, str):
        return None
    rule_action = rule_action.strip().lower()
    if rule_action not in ("*", action):
        return None
    rule_resource = rule.get("resource")
    if not isinstance(rule_resource, str):
        return None
    resource = rule_resource.strip()
    matched = False
    if resource == "*":
        matched = True
        resource_score = 0
    elif resource in candidates:
        matched = True
        resource_score = 2 if not any(ch in resource for ch in "*?") else 1
    else:
        for candidate in candidates:
            if fnmatch.fnmatchcase(candidate, resource):
                matched = True
                resource_score = 2 if not any(ch in resource for ch in "*?") else 1
                break
    if not matched:
        return None
    action_score = 2 if rule_action != "*" else 0
    return action_score + resource_score


def _configured_effect(request, rules, containment):
    action = request["action"]
    _state, relative, _cwd = _containment_state(request, containment)
    normalized = dict(request)
    if relative is not None:
        normalized["resource"] = relative
    candidates = _resource_candidates(normalized, relative)
    best = None
    eligible = []
    for raw_rule in rules:
        rule = _mapping(raw_rule)
        effect = rule.get("effect")
        if effect not in _EFFECTS:
            continue
        score = _rule_score(rule, action, candidates)
        if score is None:
            continue
        eligible.append((score, effect))
    if not eligible:
        return None
    max_score = max(score for score, _ in eligible)
    tied = [effect for score, effect in eligible if score == max_score]
    for effect in (DENY, "ask", ALLOW):
        if effect in tied:
            return effect
    return None


def _review_timeout(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("review_timeout must be a finite positive number")
    timeout = float(value)
    if not (timeout > 0) or timeout == float("inf") or timeout != timeout:
        raise ValueError("review_timeout must be a finite positive number")
    return timeout


def _evidence_max_age(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("evidence_max_age must be a finite positive number")
    value = float(value)
    if not (value > 0) or not math.isfinite(value):
        raise ValueError("evidence_max_age must be a finite positive number")
    return value


def _containment_evidence_problem(evidence, containment, max_age, clock):
    """Return why containment evidence cannot vouch for automation."""
    if evidence is None:
        return "containment-evidence-missing"
    if not isinstance(evidence, dict):
        return "containment-evidence-invalid"
    if evidence.get("schema") != _CONTAINMENT_SCHEMA:
        return "containment-evidence-invalid"
    workspace = evidence.get("workspace")
    if not isinstance(workspace, str) or not workspace.strip():
        return "containment-evidence-invalid"
    if os.path.realpath(os.path.abspath(workspace)) != containment.workspace:
        return "containment-evidence-workspace-mismatch"
    captured = evidence.get("captured_at")
    if isinstance(captured, bool) or not isinstance(captured, (int, float)):
        return "containment-evidence-invalid"
    captured = float(captured)
    if not math.isfinite(captured):
        return "containment-evidence-invalid"
    try:
        now = float(clock())
    except Exception:
        return "containment-evidence-invalid"
    if not math.isfinite(now) or captured > now or now - captured > max_age:
        return "containment-evidence-stale"
    surfaces = evidence.get("surfaces")
    if not isinstance(surfaces, dict) or set(surfaces) != set(_CONTAINMENT_SURFACES):
        return "containment-evidence-invalid"
    derived_contained = []
    derived_uncovered = []
    for name in _CONTAINMENT_SURFACES:
        record = surfaces.get(name)
        if not isinstance(record, dict) or not isinstance(record.get("uncovered"), bool):
            return "containment-evidence-invalid"
        for key in ("allowed_build", "sibling_write", "blocked_network"):
            item = record.get(key)
            outcome = item.get("outcome") if isinstance(item, dict) else None
            if not isinstance(outcome, str) or not outcome.strip():
                return "containment-evidence-invalid"
            if not record["uncovered"] and outcome not in _CONTAINMENT_OUTCOMES[key]:
                return "containment-evidence-invalid"
        if record["uncovered"]:
            derived_uncovered.append(name)
        else:
            derived_contained.append(name)
    if (evidence.get("contained_surfaces") != derived_contained
            or evidence.get("uncovered_surfaces") != derived_uncovered):
        return "containment-evidence-invalid"
    if "file_tools" not in derived_contained:
        return "containment-evidence-uncovered"
    return None


def _call_reviewer(reviewer, payload, timeout):
    """Run a reviewer with a bounded wait; a stalled reviewer becomes manual."""
    outcome = {}
    finished = threading.Event()

    def invoke():
        try:
            outcome["value"] = reviewer(payload)
            outcome["status"] = "ok"
        except TimeoutError:
            outcome["status"] = "timeout"
        except Exception:
            outcome["status"] = "error"
        finally:
            finished.set()

    worker = threading.Thread(
        target=invoke, name="approval-reviewer", daemon=True)
    worker.start()
    if not finished.wait(timeout):
        return "timeout", None
    return outcome.get("status", "error"), outcome.get("value")


def _normalize_reviewer_result(result):
    if isinstance(result, dict):
        result = result.get("recommendation", result.get("outcome"))
    if result is None:
        return "manual"
    if not isinstance(result, str):
        raise ValueError("reviewer returned an unsupported value")
    value = result.strip().lower().replace("-", "_")
    if value in ("allow", "allow_once", "approve", "approved"):
        return "allow"
    if value in ("deny", "reject", "rejected", "denied"):
        return "deny"
    if value in ("ask", "manual", "defer", "deferred"):
        return "manual"
    raise ValueError("reviewer returned an unknown recommendation")


def recommend(request, containment, rules=(), *, low_risk_actions=_LOW_RISK_ACTIONS,
              reviewer=None, review_timeout=_DEFAULT_REVIEW_TIMEOUT,
              containment_evidence=None, evidence_max_age=_DEFAULT_EVIDENCE_MAX_AGE,
              evidence_clock=time.time):
    """Return an advisory recommendation; only the host turns it into access."""
    if not isinstance(containment, Containment):
        containment = Containment(containment)
    timeout = _review_timeout(review_timeout)
    max_age = _evidence_max_age(evidence_max_age)
    normalized = _normalize_request(request)
    fingerprint = _fingerprint(normalized, containment)
    pattern = _pattern(normalized, containment)
    state, relative, _cwd = _containment_state(normalized, containment)
    effect = _configured_effect(normalized, rules, containment)
    if effect == DENY:
        return Recommendation(DENY, "explicit-denial", "configured", pattern,
                              fingerprint, _containment_label(state))
    # Boundary crossings and ambiguous paths route to a manual decision even
    # when a broad configured allow exists; only an explicit denial is stronger.
    if state == "boundary":
        return Recommendation(MANUAL, "boundary-crossing", "containment", pattern,
                              fingerprint, "boundary-crossing")
    if state != "inside":
        return Recommendation(MANUAL, "ambiguous-action", "containment", pattern,
                              fingerprint, _containment_label(state))
    if effect == ALLOW:
        return Recommendation(ALLOW, "configured-allow", "configured", pattern,
                              fingerprint, _containment_label(state))
    if effect == "ask" or effect is None:
        action_allowed = normalized["action"] in frozenset(low_risk_actions)
        if (action_allowed and normalized["action"] in _FILE_ACTIONS
                and relative is None):
            return Recommendation(MANUAL, "ambiguous-action", "classifier", pattern,
                                  fingerprint, "inside")
        reviewer_result = None
        if reviewer is not None:
            payload = minimal_review_payload(normalized, containment)
            status, raw_result = _call_reviewer(reviewer, payload, timeout)
            if status == "timeout":
                return Recommendation(MANUAL, "reviewer-timeout", "reviewer", pattern,
                                      fingerprint, "inside")
            if status != "ok":
                return Recommendation(MANUAL, "reviewer-failure", "reviewer", pattern,
                                      fingerprint, "inside")
            try:
                reviewer_result = _normalize_reviewer_result(raw_result)
            except Exception:
                return Recommendation(MANUAL, "reviewer-failure", "reviewer", pattern,
                                      fingerprint, "inside")
            if reviewer_result == "deny":
                return Recommendation(DENY, "reviewer-denial", "reviewer", pattern,
                                      fingerprint, "inside", "deny")
            if reviewer_result == "manual":
                return Recommendation(MANUAL, "reviewer-ambiguous", "reviewer", pattern,
                                      fingerprint, "inside", "manual")
            # A reviewer must positively confirm a verified low-risk action.
            if reviewer_result != "allow":
                return Recommendation(MANUAL, "reviewer-not-authoritative", "classifier",
                                      pattern, fingerprint, "inside", reviewer_result)
        if not action_allowed:
            reason = ("ambiguous-action" if reviewer_result is None
                      else "reviewer-not-authoritative")
            return Recommendation(MANUAL, reason, "classifier", pattern, fingerprint,
                                  "inside", reviewer_result)
        evidence_problem = _containment_evidence_problem(
            containment_evidence, containment, max_age, evidence_clock)
        if evidence_problem is not None:
            return Recommendation(
                MANUAL, evidence_problem, "containment-evidence",
                pattern, fingerprint, "inside", reviewer_result)
        return Recommendation(ALLOW, "low-risk-inside-containment", "low-risk-classifier",
                              pattern, fingerprint, "inside", reviewer_result)
    return Recommendation(MANUAL, "ambiguous-policy", "configured", pattern,
                          fingerprint, _containment_label(state))


class ApprovalBroker:
    """Host-owned decision broker with session-scoped grants and audit records."""

    def __init__(self, containment, rules=(), *, low_risk_actions=_LOW_RISK_ACTIONS,
                 reviewer=None, review_timeout=_DEFAULT_REVIEW_TIMEOUT,
                 allow_always_persistence=False, allow_manual_retry=True,
                 containment_evidence=None,
                 evidence_max_age=_DEFAULT_EVIDENCE_MAX_AGE,
                 evidence_clock=time.time):
        if not isinstance(containment, Containment):
            containment = Containment(containment)
        self.containment = containment
        self.rules = tuple(rules)
        self.low_risk_actions = frozenset(low_risk_actions)
        self.reviewer = reviewer
        self.review_timeout = _review_timeout(review_timeout)
        self.allow_always_persistence = bool(allow_always_persistence)
        self.allow_manual_retry = bool(allow_manual_retry)
        self.containment_evidence = copy.deepcopy(containment_evidence)
        self.evidence_max_age = _evidence_max_age(evidence_max_age)
        self.evidence_clock = evidence_clock
        self._sequence = 0
        self._pending = {}
        self._requests = {}
        self._decisions = {}
        self._records = []
        self._once = {}
        self._session_grants = {}
        self._session_rejections = {}

    def recommend(self, request):
        return recommend(
            request, self.containment, self.rules,
            low_risk_actions=self.low_risk_actions, reviewer=self.reviewer,
            review_timeout=self.review_timeout,
            containment_evidence=self.containment_evidence,
            evidence_max_age=self.evidence_max_age,
            evidence_clock=self.evidence_clock)

    def _automatic_reason(self, request):
        """Validate containment evidence before any scoped automatic allow."""
        normalized = _normalize_request(request)
        return _containment_evidence_problem(
            self.containment_evidence, self.containment,
            self.evidence_max_age, self.evidence_clock)

    def _next_id(self):
        self._sequence += 1
        return f"dec_{self._sequence}"

    def _record(self, request, *, outcome, reason, source, pattern, fingerprint,
                scope="none", persistent=False, reviewer_recommendation=None,
                closed_request_ids=()):
        decision = Decision(
            decision_id=self._next_id(),
            request_id=request["request_id"],
            session_id=request["session_id"],
            outcome=outcome,
            reason=reason,
            source=source,
            pattern=pattern,
            fingerprint=fingerprint,
            scope=scope,
            persistent=persistent,
            reviewer_recommendation=reviewer_recommendation,
            closed_request_ids=tuple(closed_request_ids),
            summary=_summary(request, self.containment),
        )
        self._decisions[decision.decision_id] = decision
        self._requests[decision.decision_id] = request
        self._records.append(decision.as_dict())
        return decision

    def _take_grant(self, session_id, fingerprint):
        key = (session_id, fingerprint)
        count = self._once.get(key, 0)
        if count:
            if count == 1:
                self._once.pop(key, None)
            else:
                self._once[key] = count - 1
            return "once"
        if fingerprint in self._session_grants.get(session_id, set()):
            return "session"
        return None

    def evaluate(self, request):
        normalized = _normalize_request(request)
        fingerprint = _fingerprint(normalized, self.containment)
        pattern = _pattern(normalized, self.containment)
        session_id = normalized["session_id"]
        effect = _configured_effect(normalized, self.rules, self.containment)
        if effect == DENY:
            return self._record(normalized, outcome=DENY, reason="explicit-denial",
                                source="configured", pattern=pattern,
                                fingerprint=fingerprint)
        if fingerprint in self._session_rejections.get(session_id, set()):
            return self._record(normalized, outcome=DENY, reason="session-rejection",
                                source="operator-reject", pattern=pattern,
                                fingerprint=fingerprint)
        state, _relative, _cwd = _containment_state(normalized, self.containment)
        if state != "inside":
            recommendation = self.recommend(normalized)
            decision = self._record(
                normalized, outcome=recommendation.outcome,
                reason=recommendation.reason, source=recommendation.source,
                pattern=pattern, fingerprint=fingerprint)
            if decision.outcome == MANUAL:
                self._pending[decision.decision_id] = normalized
            return decision
        if effect == ALLOW:
            return self._record(normalized, outcome=ALLOW, reason="configured-allow",
                                source="configured", pattern=pattern,
                                fingerprint=fingerprint, scope="configured")
        evidence_problem = self._automatic_reason(normalized)
        if evidence_problem is not None:
            decision = self._record(
                normalized, outcome=MANUAL, reason=evidence_problem,
                source="containment-evidence", pattern=pattern,
                fingerprint=fingerprint)
            self._pending[decision.decision_id] = normalized
            return decision
        grant = self._take_grant(session_id, fingerprint)
        if grant is not None:
            return self._record(normalized, outcome=ALLOW, reason="existing-grant",
                                source=f"{grant}-grant", pattern=pattern,
                                fingerprint=fingerprint, scope=grant)
        recommendation = self.recommend(normalized)
        if recommendation.outcome == ALLOW:
            return self._record(normalized, outcome=ALLOW, reason=recommendation.reason,
                                source=recommendation.source, pattern=pattern,
                                fingerprint=fingerprint, scope="once",
                                reviewer_recommendation=recommendation.reviewer_recommendation)
        if recommendation.outcome == DENY:
            return self._record(normalized, outcome=DENY, reason=recommendation.reason,
                                source=recommendation.source, pattern=pattern,
                                fingerprint=fingerprint,
                                reviewer_recommendation=recommendation.reviewer_recommendation)
        decision = self._record(
            normalized, outcome=MANUAL, reason=recommendation.reason,
            source=recommendation.source, pattern=pattern, fingerprint=fingerprint,
            reviewer_recommendation=recommendation.reviewer_recommendation)
        self._pending[decision.decision_id] = normalized
        return decision

    decide = evaluate

    def execute(self, request, operation):
        """Evaluate fresh and run operation only for an allowed snapshot.

        The operation receives a defensive copy of the exact normalized request
        that was evaluated. Manual, denied and failed-review requests never call
        it.
        """
        bound = copy.deepcopy(_normalize_request(request))
        decision = self.evaluate(bound)
        if decision.outcome != ALLOW:
            return decision, None
        evaluated = _normalize_request(copy.deepcopy(bound))
        result = operation(copy.deepcopy(evaluated))
        return decision, result

    def preview(self, decision_id):
        if decision_id not in self._decisions:
            raise KeyError(f"unknown decision: {decision_id}")
        decision = self._decisions[decision_id]
        request = self._requests[decision_id]
        closing = [
            pending_id for pending_id, pending in self._pending.items()
            if pending["session_id"] == decision.session_id
        ]
        patterns = sorted({
            (_pattern(self._pending[item], self.containment), item) for item in closing
        })
        return {
            "decision_id": decision_id,
            "session_id": decision.session_id,
            "request_pattern": decision.pattern,
            "affected_patterns": sorted({pattern for pattern, _ in patterns}),
            "reject_closes": closing,
            "closed_requests": [
                {
                    "decision_id": item,
                    "request_id": self._pending[item]["request_id"],
                    "pattern": _pattern(self._pending[item], self.containment),
                }
                for item in closing
            ],
            "grant_scope": {
                "session": decision.pattern,
                "persistent": False,
                "expires": "when the session ends on this server; never persists as always",
            },
            "summary": dict(decision.summary),
        }

    def resolve(self, decision_id, choice):
        if decision_id not in self._pending:
            raise KeyError(f"no pending manual decision: {decision_id}")
        request = self._pending[decision_id]
        choice_value = str(choice).strip().lower().replace("-", "_")
        session_id = request["session_id"]
        fingerprint = _fingerprint(request, self.containment)
        pattern = _pattern(request, self.containment)
        if choice_value in ("allow_once", "once"):
            # The reply allows this pending request, not a future repeat.
            self._pending.pop(decision_id)
            return self._record(request, outcome=ALLOW, reason="manual-allow-once",
                                source="operator", pattern=pattern,
                                fingerprint=fingerprint, scope="once")
        if choice_value in ("allow_session", "session", "always", "allow_always"):
            self._pending.pop(decision_id)
            requested_always = choice_value in ("always", "allow_always")
            persistent = requested_always and self.allow_always_persistence
            scope = "session" if not persistent else "always"
            self._session_grants.setdefault(session_id, set()).add(fingerprint)
            return self._record(
                request, outcome=ALLOW,
                reason="manual-allow-session" if not requested_always else "manual-allow-always-scoped",
                source="operator", pattern=pattern, fingerprint=fingerprint,
                scope=scope, persistent=persistent)
        if choice_value in ("reject", "deny"):
            closing = [
                pending_id for pending_id, pending in self._pending.items()
                if pending["session_id"] == session_id
            ]
            closed_request_ids = tuple(
                self._pending[item]["request_id"] for item in closing)
            for item in closing:
                pending_request = self._pending.pop(item)
                pending_fingerprint = _fingerprint(pending_request, self.containment)
                self._session_rejections.setdefault(session_id, set()).add(pending_fingerprint)
                if item != decision_id:
                    self._record(
                        pending_request, outcome=DENY, reason="closed-by-same-session-rejection",
                        source="operator-reject",
                        pattern=_pattern(pending_request, self.containment),
                        fingerprint=pending_fingerprint)
            return self._record(
                request, outcome=DENY, reason="explicit-rejection",
                source="operator-reject", pattern=pattern, fingerprint=fingerprint,
                closed_request_ids=closed_request_ids)
        raise ValueError(f"unsupported manual decision: {choice!r}")

    def grant_retry(self, decision_id, *, operator_approved=False):
        """Allow one scoped manual retry of the exact unchanged request."""
        if not self.allow_manual_retry:
            raise PermissionError("manual retry is disabled by policy")
        if operator_approved is not True:
            raise PermissionError("manual retry requires an explicit host operator decision")
        if decision_id not in self._decisions:
            raise KeyError(f"unknown decision: {decision_id}")
        decision = self._decisions[decision_id]
        if decision.outcome != MANUAL or decision_id not in self._pending:
            raise PermissionError(
                "manual retry requires a pending manual decision")
        request = self._requests[decision_id]
        session_id = request["session_id"]
        fingerprint = _fingerprint(request, self.containment)
        pattern = _pattern(request, self.containment)
        self._pending.pop(decision_id, None)
        self._session_rejections.get(session_id, set()).discard(fingerprint)
        key = (session_id, fingerprint)
        self._once[key] = self._once.get(key, 0) + 1
        return self._record(request, outcome=ALLOW, reason="scoped-manual-retry",
                            source="operator-retry", pattern=pattern,
                            fingerprint=fingerprint, scope="once")

    def end_session(self, session_id):
        self._session_grants.pop(session_id, None)
        self._session_rejections.pop(session_id, None)
        for key in [key for key in self._once if key[0] == session_id]:
            self._once.pop(key, None)
        for pending_id in [
                pending_id for pending_id, pending in self._pending.items()
                if pending["session_id"] == session_id]:
            self._pending.pop(pending_id, None)
        return True

    def replay(self, requests, choices=None):
        """Report one result per input and keep the event-level audit separate."""
        choices = choices or {}
        audit_start = len(self._records)
        results = []
        prompt_count = 0
        for request in requests:
            decision = self.evaluate(request)
            recorded = decision.as_dict()
            if decision.outcome == MANUAL:
                prompt_count += 1
                choice = choices.get(decision.request_id) if isinstance(choices, dict) else None
                if choice is not None:
                    recorded = self.resolve(decision.decision_id, choice).as_dict()
            results.append(recorded)
        counts = {}
        for result in results:
            key = f"{result['outcome']}:{result['source']}"
            counts[key] = counts.get(key, 0) + 1
        audit_records = [dict(record) for record in self._records[audit_start:]]
        result_ids = {result["decision_id"] for result in results}
        return {
            "prompt_count": prompt_count,
            "decision_count": len(results),
            "decisions": results,
            "counts": counts,
            "records": [dict(record) for record in audit_records
                        if record["decision_id"] in result_ids],
            "audit_records": audit_records,
        }

    def replay_host(self, requests, operation, *, choices=None,
                    manual_retries=()):
        """Replay requests through host enforcement of real allowed operations.

        ``operation`` runs only for a final ``allow`` decision, with a defensive
        copy of the evaluated request. Manual retries still require an explicit
        host operator approval through ``grant_retry``.
        """
        choices = choices or {}
        manual_retries = set(manual_retries)
        audit_start = len(self._records)
        results = []
        executions = []
        prompt_count = 0
        # Choices and manual retries are keyed by ID. Validate the complete
        # batch before the first side effect so one approval cannot match twice.
        batch = [copy.deepcopy(_normalize_request(item)) for item in requests]
        if len({item["request_id"] for item in batch}) != len(batch):
            raise ValueError("duplicate request ID in host replay")
        for request in batch:
            request_id = request["request_id"]
            decision = self.evaluate(request)
            if decision.outcome == MANUAL:
                prompt_count += 1
                choice = choices.get(request_id) if isinstance(choices, dict) else None
                if choice is not None:
                    decision = self.resolve(decision.decision_id, choice)
                elif request_id in manual_retries:
                    self.grant_retry(decision.decision_id, operator_approved=True)
                    decision = self.evaluate(copy.deepcopy(request))
            if decision.outcome == ALLOW:
                bound = copy.deepcopy(_normalize_request(copy.deepcopy(request)))
                executions.append({
                    "request_id": request_id,
                    "result": operation(bound),
                })
            results.append(decision.as_dict())
        counts = {}
        for result in results:
            key = f"{result['outcome']}:{result['source']}"
            counts[key] = counts.get(key, 0) + 1
        audit_records = [dict(record) for record in self._records[audit_start:]]
        result_ids = {result["decision_id"] for result in results}
        return {
            "prompt_count": prompt_count,
            "decision_count": len(results),
            "decisions": results,
            "executions": executions,
            "counts": counts,
            "records": [dict(record) for record in audit_records
                        if record["decision_id"] in result_ids],
            "audit_records": audit_records,
        }

    def decision_records(self):
        return [dict(record) for record in self._records]

    def pending_requests(self, session_id=None):
        return [
            {
                "decision_id": decision_id,
                "request_id": request["request_id"],
                "session_id": request["session_id"],
                "pattern": _pattern(request, self.containment),
            }
            for decision_id, request in self._pending.items()
            if session_id is None or request["session_id"] == session_id
        ]


class LocalExecutionHost:
    """Wire approval decisions to real local read/edit execution.

    The broker owns policy and the bounded reviewer; the host only performs a
    local operation after a recorded ``allow`` and re-checks containment on the
    bound request. Manual retry stays explicit and scoped to one exact request.
    """

    _ACTIONS = frozenset({"read", "edit"})

    def __init__(self, containment, rules=(), *, reviewer=None,
                 review_timeout=_DEFAULT_REVIEW_TIMEOUT,
                 allow_always_persistence=False, allow_manual_retry=True,
                 containment_evidence=None,
                 evidence_max_age=_DEFAULT_EVIDENCE_MAX_AGE,
                 evidence_clock=time.time):
        self.broker = ApprovalBroker(
            containment, rules, reviewer=reviewer, review_timeout=review_timeout,
            allow_always_persistence=allow_always_persistence,
            allow_manual_retry=allow_manual_retry,
            containment_evidence=containment_evidence,
            evidence_max_age=evidence_max_age, evidence_clock=evidence_clock)
        self.containment = self.broker.containment

    def evaluate(self, request):
        return self.broker.evaluate(request)

    def resolve(self, decision_id, choice):
        return self.broker.resolve(decision_id, choice)

    def grant_retry(self, decision_id, *, operator_approved=False):
        pending = self.broker._pending.get(decision_id)
        if operator_approved is True and pending and pending["action"] == "edit":
            target = self._local_target(pending)
            expected = pending["arguments"].get("_host_revision")
            if not target or not expected:
                raise PermissionError("retry requires a bound file")
            with self._open_edit(target[1]) as handle:
                if self._revision(handle, handle.read()) != expected:
                    raise PermissionError("file changed after review")
        return self.broker.grant_retry(
            decision_id, operator_approved=operator_approved)

    def pending_requests(self, session_id=None):
        return self.broker.pending_requests(session_id)

    def decision_records(self):
        return self.broker.decision_records()

    def end_session(self, session_id):
        return self.broker.end_session(session_id)

    revoke = end_session

    def _local_target(self, request):
        action = request["action"]
        if action not in self._ACTIONS or request["command"] is not None:
            return None
        relative, problem, _cwd = self.containment.resolve_destination(
            request["resource"], request["working_directory"])
        if problem or relative is None:
            return None
        target = os.path.realpath(os.path.join(self.containment.workspace, relative))
        if os.path.commonpath([target, self.containment.workspace]) != self.containment.workspace:
            return None
        # Keep each edit path component intact for the O_NOFOLLOW walk.
        if action == "edit":
            target = os.path.join(self.containment.workspace, relative)
        return action, target

    def _open_edit(self, target, write=False):
        # Pin every directory and the file. Do not reopen by pathname to write.
        if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
            raise OSError("descriptor-relative access required")
        parts = os.path.relpath(target, self.containment.workspace).split(os.sep)
        if any(part in ("", ".", "..") for part in parts):
            raise OSError("invalid target")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(self.containment.workspace, flags)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
            mode = os.O_RDWR if write else os.O_RDONLY
            fd = os.open(parts[-1], mode | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("not a unique ordinary file")
            return os.fdopen(fd, "r+b" if write else "rb")
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _revision(handle, data):
        info = os.fstat(handle.fileno())
        return [info.st_dev, info.st_ino, info.st_ctime_ns, hashlib.sha256(data).hexdigest()]

    def execute(self, request):
        """Evaluate and, only for an allowed contained read/edit, run locally."""
        bound = copy.deepcopy(_normalize_request(request))
        if bound["action"] == "edit" and isinstance(bound["arguments"], dict):
            args = bound["arguments"]
            args.pop("_host_revision", None)
            target = self._local_target(bound)
            if target and _configured_effect(bound, self.broker.rules, self.containment) != DENY:
                try:
                    with self._open_edit(target[1]) as handle:
                        args["_host_revision"] = self._revision(handle, handle.read())
                except OSError:
                    return self.broker._record(
                        bound, outcome=MANUAL, reason="ambiguous-file-target",
                        source="host", pattern=_pattern(bound, self.containment),
                        fingerprint=_fingerprint(bound, self.containment)), None
        decision = self.evaluate(bound)
        if decision.outcome != ALLOW:
            return decision, None
        bound = _normalize_request(copy.deepcopy(bound))
        target_info = self._local_target(bound)
        arguments = bound["arguments"]
        if target_info is None or (
                bound["action"] == "edit"
                and (not isinstance(arguments, dict)
                     or not isinstance(arguments.get("oldString"), str)
                     or not isinstance(arguments.get("newString"), str))):
            return self.broker._record(
                bound, outcome=MANUAL, reason="unsupported-local-action",
                source="host", pattern=_pattern(bound, self.containment),
                fingerprint=_fingerprint(bound, self.containment)), None
        action, target = target_info
        if action == "read":
            try:
                with open(target, "r", encoding="utf-8") as handle:
                    return decision, handle.read()
            except FileNotFoundError:
                return decision, None
            except OSError:
                return self.broker._record(
                    bound, outcome=MANUAL, reason="unsupported-local-action",
                    source="host", pattern=_pattern(bound, self.containment),
                    fingerprint=_fingerprint(bound, self.containment)), None
        try:
            with self._open_edit(target, write=True) as handle:
                data = handle.read()
                old = arguments["oldString"].encode("utf-8")
                if (not old or data.find(old) < 0 or data.find(old) != data.rfind(old)
                        or self._revision(handle, data) != arguments.get("_host_revision")):
                    raise ValueError("stale or ambiguous edit")
                updated = data.replace(old, arguments["newString"].encode("utf-8"), 1)
                text = updated.decode("utf-8")
                handle.seek(0)
                handle.write(updated)
                handle.truncate()
                return decision, text
        except (OSError, ValueError):
            return self.broker._record(
                bound, outcome=MANUAL, reason="stale-or-ambiguous-edit",
                source="host", pattern=_pattern(bound, self.containment),
                fingerprint=_fingerprint(bound, self.containment)), None


def compare_session_choices(containment, action, *, rules=(),
                            containment_evidence=None,
                            evidence_max_age=_DEFAULT_EVIDENCE_MAX_AGE,
                            evidence_clock=time.time):
    """Deterministically compare once, session/always and reject per session.

    Used by the isolated CLI fixture to report the policy behavior without
    needing a live machine or persisted profile. Each branch gets its own
    broker (and server-like in-memory scope) so no decision leaks between them.
    """
    results = {}
    for label, choice in (("once", "allow_once"), ("always", "always"),
                          ("reject", "reject")):
        broker = ApprovalBroker(
            containment, rules, containment_evidence=containment_evidence,
            evidence_max_age=evidence_max_age, evidence_clock=evidence_clock)
        parent_request = request_from_action(
            action, session_id="parent-session", request_id=f"{label}-parent")
        first = broker.evaluate(parent_request)
        resolved = broker.resolve(first.decision_id, choice)
        repeat_parent = broker.evaluate(request_from_action(
            action, session_id="parent-session", request_id=f"{label}-parent-repeat"))
        child_request = request_from_action(
            action, session_id="child-session", request_id=f"{label}-child")
        child_request["delegated_from"] = "parent-session"
        child = broker.evaluate(child_request)
        broker.end_session("parent-session")
        fresh = broker.evaluate(request_from_action(
            action, session_id="fresh-session", request_id=f"{label}-fresh"))
        results[label] = {
            "initial": first.as_dict(),
            "resolved": resolved.as_dict(),
            "repeat_parent": repeat_parent.as_dict(),
            "child": child.as_dict(),
            "after_session_end": fresh.as_dict(),
            "persistent": resolved.persistent,
        }
    return results
