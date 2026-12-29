"""Pure GSD intake and routing contracts.

This module contains no filesystem, network, subprocess, Forge or OpenSpec
access. Callers pass explicit structured input for approved local source
content and conflicts. Imported text is preserved verbatim as inert data: it is
never interpreted as commands, permissions or routing keywords. Routing uses
only explicit structured request fields and hands the chosen path to existing
routing without selecting a model, provider or deployment.

BMAD Deep Recon is a separate, explicitly on-demand contract. Normal routing
and intake never schedule research, create a second backlog or require Forge
or OpenSpec.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

SCHEMA_VERSION = 1
SOURCE_TYPES = ("local_file", "team", "forge")
SOURCE_KINDS = ("requirement", "adr", "issue")
SOURCE_NATURES = ("existing_behavior", "proposed_rule")
REQUEST_KINDS = ("advice", "bounded_fix", "dependent_change", "unclear")
DELIVERY_MODES = ("direct", "gsd_quick")

SOURCE_FIELDS = frozenset((
    "source", "locator", "id", "kind", "nature", "title", "content",
    "acceptance_criteria", "unresolved_questions", "approved",
))
REQUIRED_SOURCE_FIELDS = frozenset((
    "source", "locator", "id", "kind", "nature", "title", "content",
))
CONFLICT_FIELDS = frozenset(("id", "material", "question", "sources", "resolution"))
REQUIRED_CONFLICT_FIELDS = frozenset(("id", "material", "question", "sources"))
ROUTING_FIELDS = frozenset(("kind", "dependencies", "delivery", "question"))
DEEP_RECON_FIELDS = frozenset(("topic", "question", "on_demand"))
PLAN_FIELDS = frozenset((
    "schema_version", "sources", "acceptance_criteria",
    "unresolved_questions", "conflicts",
))
PLAN_SOURCE_FIELDS = SOURCE_FIELDS | frozenset(("key",))
PLAN_CRITERION_FIELDS = frozenset(("source", "text"))
PLAN_QUESTION_FIELDS = frozenset(("key", "origin", "text"))
PLAN_CONFLICT_FIELDS = frozenset((
    "id", "material", "question", "sources", "resolved", "decision", "evidence",
))


class IntakeError(ValueError):
    """A closed contract validation error that never echoes untrusted text."""


class UntrustedSourceError(IntakeError):
    """Raised when source content is not explicitly approved for intake."""


class ConflictingEvidenceError(IntakeError):
    """Raised when duplicate evidence conflicts or references unknown sources."""


class IntakePath(StrEnum):
    ADVICE = "advice"
    DIRECT = "direct"
    GSD_QUICK = "gsd_quick"
    GSD_PHASED = "gsd_phased"
    CLARIFY = "clarify"


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Chosen work path and concise reason; no model or tool selection."""

    path: IntakePath
    reason: str
    summary: str
    dependencies: tuple[str, ...] = ()
    clarification: str | None = None
    deep_recon: bool = False


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """One approved structured requirement, ADR or issue."""

    source: str
    locator: str
    id: str
    kind: str
    nature: str
    title: str
    content: str
    acceptance_criteria: tuple[str, ...]
    unresolved_questions: tuple[str, ...]
    approved: bool

    @property
    def key(self) -> str:
        return source_key(self.source, self.locator, self.id)


@dataclass(frozen=True, slots=True)
class ConflictRecord:
    """An explicitly declared conflict and optional evidence-backed resolution."""

    id: str
    material: bool
    question: str
    sources: tuple[str, ...]
    decision: str | None = None
    evidence: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return self.decision is not None


@dataclass(frozen=True, slots=True)
class PlanCriterion:
    source_key: str
    text: str


@dataclass(frozen=True, slots=True)
class PlanQuestion:
    key: str
    origin: str
    text: str


@dataclass(frozen=True, slots=True)
class GsdPlan:
    """Immutable GSD plan state with preserved sources and open questions."""

    schema_version: int = SCHEMA_VERSION
    sources: tuple[SourceRecord, ...] = ()
    acceptance_criteria: tuple[PlanCriterion, ...] = ()
    unresolved_questions: tuple[PlanQuestion, ...] = ()
    conflicts: tuple[ConflictRecord, ...] = ()

    def as_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "sources": [
                {
                    "key": source.key,
                    "source": source.source,
                    "locator": source.locator,
                    "id": source.id,
                    "kind": source.kind,
                    "nature": source.nature,
                    "title": source.title,
                    "content": source.content,
                    "acceptance_criteria": list(source.acceptance_criteria),
                    "unresolved_questions": list(source.unresolved_questions),
                    "approved": source.approved,
                }
                for source in self.sources
            ],
            "acceptance_criteria": [
                {"source": item.source_key, "text": item.text}
                for item in self.acceptance_criteria
            ],
            "unresolved_questions": [
                {"key": item.key, "origin": item.origin, "text": item.text}
                for item in self.unresolved_questions
            ],
            "conflicts": [
                {
                    "id": item.id,
                    "material": item.material,
                    "question": item.question,
                    "sources": list(item.sources),
                    "resolved": item.resolved,
                    "decision": item.decision,
                    "evidence": list(item.evidence),
                }
                for item in self.conflicts
            ],
        }


@dataclass(frozen=True, slots=True)
class IntakeResult:
    plan: GsdPlan
    imported: tuple[str, ...] = ()
    duplicates: tuple[str, ...] = ()
    conflicts_added: tuple[str, ...] = ()
    conflicts_duplicate: tuple[str, ...] = ()
    questions_added: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DeepRecon:
    """Separate on-demand research request; never a backlog or automatic step."""

    topic: str
    question: str
    trigger: str = "on_demand"
    automatic: bool = False
    creates_backlog: bool = False
    requires_openspec: bool = False
    requires_forge: bool = False


def _key_part(value: str) -> str:
    return value.replace("%", "%25").replace(":", "%3A").replace("#", "%23")


def source_key(source: str, locator: str, ident: str) -> str:
    """Return an unambiguous identity even when locators contain delimiters."""
    return f"{_key_part(source)}:{_key_part(locator)}#{_key_part(ident)}"


def _mapping(value, label: str) -> dict:
    if not isinstance(value, Mapping):
        raise IntakeError("invalid " + label)
    result = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise IntakeError("invalid " + label + " field")
        result[key] = item
    return result


def _fields(data: dict, allowed: frozenset[str], required: frozenset[str], label: str):
    keys = set(data)
    if keys - allowed or not required <= keys:
        raise IntakeError("invalid " + label + " fields")


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise IntakeError("invalid " + label)
    return value


def _boolean(value, label: str) -> bool:
    if type(value) is not bool:
        raise IntakeError("invalid " + label)
    return value


def _enum(value, allowed: tuple[str, ...], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise IntakeError("invalid " + label)
    return value


def _string_list(value, label: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise IntakeError("invalid " + label + " list")
    result, seen = [], set()
    for item in value:
        text = _text(item, label)
        if text in seen:
            raise IntakeError("duplicate " + label)
        seen.add(text)
        result.append(text)
    if nonempty and not result:
        raise IntakeError("empty " + label + " list")
    return tuple(result)


def route_request(request) -> RouteDecision:
    """Route only on explicit structured fields, never on message keywords."""
    data = _mapping(request, "routing request")
    _fields(data, ROUTING_FIELDS, frozenset(("kind",)), "routing request")
    kind = _enum(data["kind"], REQUEST_KINDS, "request kind")
    dependencies = _string_list(data.get("dependencies", []), "dependency")
    has_delivery = "delivery" in data
    delivery = data.get("delivery")

    if kind == "advice":
        if dependencies:
            raise IntakeError("advice cannot declare dependencies")
        if has_delivery:
            raise IntakeError("advice does not use a delivery mode")
        if "question" in data:
            raise IntakeError("advice does not take a clarification question")
        path, reason = IntakePath.ADVICE, "advice is answered directly"
        clarification = None
    elif kind == "bounded_fix":
        if dependencies:
            raise IntakeError("bounded fix cannot declare dependencies")
        if "question" in data:
            raise IntakeError("bounded fix does not take a clarification question")
        mode = "direct" if not has_delivery else _enum(delivery, DELIVERY_MODES, "delivery mode")
        if mode == "gsd_quick":
            path, reason = IntakePath.GSD_QUICK, "bounded fix uses GSD Quick"
        else:
            path, reason = IntakePath.DIRECT, "bounded fix is handled directly"
        clarification = None
    elif kind == "dependent_change":
        if not dependencies:
            raise IntakeError("dependent change requires explicit dependencies")
        if "question" in data:
            raise IntakeError("dependent change does not take a clarification question")
        if has_delivery and delivery != IntakePath.GSD_PHASED.value:
            raise IntakeError("dependent change requires phased planning")
        path, reason = IntakePath.GSD_PHASED, "dependent change uses phased GSD planning"
        clarification = None
    else:
        if dependencies:
            raise IntakeError("unclear request cannot declare dependencies")
        if has_delivery:
            raise IntakeError("unclear request does not use a delivery mode")
        if "question" not in data:
            raise IntakeError("unclear request requires a clarification question")
        clarification = _text(data["question"], "clarification question")
        path, reason = IntakePath.CLARIFY, "request kind is explicitly unclear"

    return RouteDecision(
        path=path,
        reason=reason,
        summary=f"{path.value}: {reason}",
        dependencies=dependencies,
        clarification=clarification,
        deep_recon=False,
    )


def _parse_source(raw) -> SourceRecord:
    data = _mapping(raw, "source record")
    _fields(data, SOURCE_FIELDS, REQUIRED_SOURCE_FIELDS, "source")
    if data.get("approved") is not True:
        raise UntrustedSourceError("source is not approved")
    return SourceRecord(
        source=_enum(data["source"], SOURCE_TYPES, "source type"),
        locator=_text(data["locator"], "source locator"),
        id=_text(data["id"], "source id"),
        kind=_enum(data["kind"], SOURCE_KINDS, "source kind"),
        nature=_enum(data["nature"], SOURCE_NATURES, "source nature"),
        title=_text(data["title"], "source title"),
        content=_text(data["content"], "source content"),
        acceptance_criteria=_string_list(
            data.get("acceptance_criteria", []), "acceptance criterion"
        ),
        unresolved_questions=_string_list(
            data.get("unresolved_questions", []), "unresolved question"
        ),
        approved=True,
    )


def _parse_conflict(raw) -> ConflictRecord:
    data = _mapping(raw, "conflict record")
    _fields(data, CONFLICT_FIELDS, REQUIRED_CONFLICT_FIELDS, "conflict")
    ident = _text(data["id"], "conflict id")
    material = _boolean(data["material"], "conflict material flag")
    question = _text(data["question"], "conflict question")
    sources = _string_list(data["sources"], "conflict source", nonempty=True)
    if "resolution" not in data:
        return ConflictRecord(ident, material, question, sources)
    resolution = _mapping(data["resolution"], "conflict resolution")
    _fields(
        resolution,
        frozenset(("decision", "evidence")),
        frozenset(("decision", "evidence")),
        "conflict resolution",
    )
    decision = _text(resolution["decision"], "conflict decision")
    evidence = _string_list(resolution["evidence"], "conflict evidence", nonempty=True)
    return ConflictRecord(ident, material, question, sources, decision, evidence)


def _parse_plan_source(raw) -> SourceRecord:
    data = _mapping(raw, "plan source record")
    _fields(data, PLAN_SOURCE_FIELDS, REQUIRED_SOURCE_FIELDS, "plan source")
    record = _parse_source({
        key: value for key, value in data.items() if key != "key"
    })
    if "key" in data and data["key"] != record.key:
        raise IntakeError("invalid existing plan")
    return record


def _parse_plan_conflict(raw) -> ConflictRecord:
    data = _mapping(raw, "plan conflict record")
    _fields(data, PLAN_CONFLICT_FIELDS, PLAN_CONFLICT_FIELDS, "plan conflict")
    ident = _text(data["id"], "conflict id")
    material = _boolean(data["material"], "conflict material flag")
    question = _text(data["question"], "conflict question")
    sources = _string_list(data["sources"], "conflict source", nonempty=True)
    resolved = _boolean(data["resolved"], "conflict resolved flag")
    if resolved:
        decision = _text(data["decision"], "conflict decision")
        evidence = _string_list(data["evidence"], "conflict evidence", nonempty=True)
    else:
        if data["decision"] is not None:
            raise IntakeError("invalid existing plan")
        evidence = _string_list(data["evidence"], "conflict evidence")
        if evidence:
            raise IntakeError("invalid existing plan")
        decision = None
    return ConflictRecord(ident, material, question, sources, decision, evidence)


def _parse_plan_criterion(raw) -> PlanCriterion:
    data = _mapping(raw, "plan acceptance criterion")
    _fields(
        data,
        PLAN_CRITERION_FIELDS,
        PLAN_CRITERION_FIELDS,
        "plan acceptance criterion",
    )
    return PlanCriterion(
        _text(data["source"], "criterion source"),
        _text(data["text"], "criterion text"),
    )


def _parse_plan_question(raw) -> PlanQuestion:
    data = _mapping(raw, "plan question")
    _fields(data, PLAN_QUESTION_FIELDS, PLAN_QUESTION_FIELDS, "plan question")
    return PlanQuestion(
        _text(data["key"], "question key"),
        _text(data["origin"], "question origin"),
        _text(data["text"], "question text"),
    )


def plan_from_dict(raw) -> GsdPlan:
    """Reconstruct and validate a serialized plan for repeat imports.

    Only the exact plan shape emitted by GsdPlan.as_dict() is accepted.
    Derived criteria and questions are checked against their sources and
    conflicts so a caller cannot inject policy or unreviewed criteria by
    editing an existing plan.
    """
    data = _mapping(raw, "existing plan")
    _fields(data, PLAN_FIELDS, PLAN_FIELDS, "existing plan")
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise IntakeError("unsupported schema version")
    raw_sources = data["sources"]
    raw_criteria = data["acceptance_criteria"]
    raw_questions = data["unresolved_questions"]
    raw_conflicts = data["conflicts"]
    for value, label in (
        (raw_sources, "plan sources"),
        (raw_criteria, "plan acceptance criteria"),
        (raw_questions, "plan questions"),
        (raw_conflicts, "plan conflicts"),
    ):
        if not isinstance(value, list):
            raise IntakeError("invalid " + label)

    sources, known_sources = [], set()
    for raw_source in raw_sources:
        source = _parse_plan_source(raw_source)
        if source.key in known_sources:
            raise IntakeError("invalid existing plan")
        known_sources.add(source.key)
        sources.append(source)

    conflicts, known_conflicts = [], set()
    for raw_conflict in raw_conflicts:
        conflict = _parse_plan_conflict(raw_conflict)
        if conflict.id in known_conflicts:
            raise IntakeError("invalid existing plan")
        if any(ref not in known_sources for ref in conflict.sources):
            raise IntakeError("invalid existing plan")
        if any(ref not in known_sources for ref in conflict.evidence):
            raise IntakeError("invalid existing plan")
        known_conflicts.add(conflict.id)
        conflicts.append(conflict)

    criteria = [_parse_plan_criterion(item) for item in raw_criteria]
    expected_criteria = [
        PlanCriterion(source.key, text)
        for source in sources
        for text in source.acceptance_criteria
    ]
    if criteria != expected_criteria:
        raise IntakeError("invalid existing plan")

    expected_questions = {}
    for source in sources:
        for index, text in enumerate(source.unresolved_questions):
            key = f"source:{source.key}:{index}"
            expected_questions[key] = PlanQuestion(
                key, f"source:{source.key}", text
            )
    for conflict in conflicts:
        if conflict.material and not conflict.resolved:
            key = f"conflict:{conflict.id}"
            expected_questions[key] = PlanQuestion(
                key, key, conflict.question
            )
    questions = [_parse_plan_question(item) for item in raw_questions]
    if (
        len({item.key for item in questions}) != len(questions)
        or len(questions) != len(expected_questions)
        or any(expected_questions.get(item.key) != item for item in questions)
    ):
        raise IntakeError("invalid existing plan")

    return GsdPlan(
        schema_version=SCHEMA_VERSION,
        sources=tuple(sources),
        acceptance_criteria=tuple(criteria),
        unresolved_questions=tuple(questions),
        conflicts=tuple(conflicts),
    )


def intake(document, existing: GsdPlan | None = None) -> IntakeResult:
    """Merge one structured intake document into an immutable GSD plan."""
    if existing is None:
        existing = GsdPlan()
    if not isinstance(existing, GsdPlan):
        raise IntakeError("existing plan must be a GsdPlan")
    # Validate directly constructed plans with the same closed shape required
    # for serialized plans so callers cannot bypass approval or plan integrity
    # checks by building a GsdPlan dataclass themselves.
    try:
        restored = plan_from_dict(existing.as_dict())
    except IntakeError:
        raise
    except (AttributeError, TypeError):
        raise IntakeError("invalid existing plan") from None
    if restored != existing:
        raise IntakeError("invalid existing plan")
    existing = restored
    data = _mapping(document, "intake document")
    _fields(
        data,
        frozenset(("schema_version", "sources", "conflicts")),
        frozenset(("schema_version", "sources")),
        "intake document",
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise IntakeError("unsupported schema version")
    raw_sources = data["sources"]
    raw_conflicts = data.get("conflicts", [])
    if not isinstance(raw_sources, list):
        raise IntakeError("invalid sources list")
    if not isinstance(raw_conflicts, list):
        raise IntakeError("invalid conflicts list")

    known_sources = {item.key: item for item in existing.sources}
    new_sources, imported, duplicates = [], [], []
    for raw in raw_sources:
        record = _parse_source(raw)
        key = record.key
        if key in known_sources:
            if known_sources[key] != record:
                raise ConflictingEvidenceError("conflicting duplicate source")
            duplicates.append(key)
            continue
        known_sources[key] = record
        new_sources.append(record)
        imported.append(key)

    known_conflicts = {item.id: item for item in existing.conflicts}
    new_conflicts = []
    conflicts_added, conflicts_duplicate = [], []
    for raw in raw_conflicts:
        conflict = _parse_conflict(raw)
        if any(ref not in known_sources for ref in conflict.sources):
            raise ConflictingEvidenceError("conflict references unknown source")
        if any(ref not in known_sources for ref in conflict.evidence):
            raise ConflictingEvidenceError("conflict evidence references unknown source")
        if conflict.id in known_conflicts:
            if known_conflicts[conflict.id] != conflict:
                raise ConflictingEvidenceError("conflicting duplicate conflict")
            conflicts_duplicate.append(conflict.id)
            continue
        known_conflicts[conflict.id] = conflict
        new_conflicts.append(conflict)
        conflicts_added.append(conflict.id)

    new_criteria = [
        PlanCriterion(source.key, text)
        for source in new_sources
        for text in source.acceptance_criteria
    ]
    new_questions = [
        PlanQuestion(
            f"source:{source.key}:{index}",
            f"source:{source.key}",
            text,
        )
        for source in new_sources
        for index, text in enumerate(source.unresolved_questions)
    ]
    questions_added = [item.key for item in new_questions]
    for conflict in new_conflicts:
        if conflict.material and not conflict.resolved:
            key = f"conflict:{conflict.id}"
            new_questions.append(PlanQuestion(key, key, conflict.question))
            questions_added.append(key)

    plan = GsdPlan(
        schema_version=SCHEMA_VERSION,
        sources=existing.sources + tuple(new_sources),
        acceptance_criteria=existing.acceptance_criteria + tuple(new_criteria),
        unresolved_questions=existing.unresolved_questions + tuple(new_questions),
        conflicts=existing.conflicts + tuple(new_conflicts),
    )
    return IntakeResult(
        plan=plan,
        imported=tuple(imported),
        duplicates=tuple(duplicates),
        conflicts_added=tuple(conflicts_added),
        conflicts_duplicate=tuple(conflicts_duplicate),
        questions_added=tuple(questions_added),
    )


def request_deep_recon(request) -> DeepRecon:
    """Create an explicitly requested BMAD Deep Recon call, never automatically."""
    data = _mapping(request, "deep recon request")
    _fields(data, DEEP_RECON_FIELDS, DEEP_RECON_FIELDS, "deep recon request")
    topic = _text(data["topic"], "deep recon topic")
    question = _text(data["question"], "deep recon question")
    if data["on_demand"] is not True:
        raise IntakeError("deep recon requires an explicit on-demand request")
    return DeepRecon(topic=topic, question=question)
