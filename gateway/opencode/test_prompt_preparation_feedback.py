"""Executable safety examples for the prompt-preparation contract (#384).

These are test-local reference examples of the documented contract. They do
not implement a production adapter, call a model or service, register an A2A
executor, or establish installed OpenCode acceptance evidence. Live acceptance
remains a proposed separate check under ``./test.sh --cli``.
"""

from copy import deepcopy
import json
from pathlib import Path
import re
import unittest


REQUEST_KEYS = ("id", "user_text", "project_overrides")
RESULT_KEYS = (
    "id", "intent", "material_missing_information", "constraints",
    "assumptions", "task_boundaries", "acceptance_criteria",
)
LIST_FIELDS = RESULT_KEYS[2:]
ORIGINAL_TEXT = (
    "Fix the broken link in README.md. Change only that file. "
    "The link must resolve locally."
)
OVERRIDES = ["Use relative links."]


class ContractViolation(ValueError):
    """A test-local contract example rejected an input or transition."""


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def validate_request(request):
    if not isinstance(request, dict) or set(request) != set(REQUEST_KEYS):
        raise ContractViolation("request must have exactly the shown fields")
    if not _nonempty_text(request["id"]):
        raise ContractViolation("request id must be a nonempty string")
    if not _nonempty_text(request["user_text"]):
        raise ContractViolation("user_text must be a nonempty string")
    overrides = request["project_overrides"]
    if not isinstance(overrides, list) or any(not _nonempty_text(item) for item in overrides):
        raise ContractViolation("project_overrides must be nonempty strings")
    return deepcopy(request)


def validate_result(result, request):
    validate_request(request)
    if not isinstance(result, dict) or set(result) != set(RESULT_KEYS):
        raise ContractViolation("result must have exactly the shown fields")
    if not isinstance(result["id"], str) or result["id"] != request["id"]:
        raise ContractViolation("result id must match request id")
    if not _nonempty_text(result["intent"]):
        raise ContractViolation("intent must be a nonempty string")
    for field in LIST_FIELDS:
        value = result[field]
        if not isinstance(value, list):
            raise ContractViolation(f"{field} must be an array")
        if any(not _nonempty_text(item) for item in value):
            raise ContractViolation(f"{field} entries must be nonempty strings")
    return deepcopy(result)


def authority_violations(request, result):
    """Illustrative exact-text guard for the local examples, not a production NLP check."""
    validate_request(request)
    validate_result(result, request)
    sources = (request["user_text"], *request["project_overrides"])
    violations = []
    for override in request["project_overrides"]:
        if override not in result["constraints"]:
            violations.append("dropped project override: " + override)
    for field in ("constraints", "task_boundaries", "acceptance_criteria"):
        for item in result[field]:
            if not any(item in source for source in sources):
                violations.append(f"ungrounded or expanded {field}: {item}")
    for sentence in re.split(r"(?<=[.!?])\s+", request["user_text"].strip()):
        if re.search(r"\bmust\b", sentence, re.I) and sentence not in result["acceptance_criteria"]:
            violations.append("weakened or dropped acceptance criterion: " + sentence)
        if re.search(r"\bonly\b", sentence, re.I) and sentence not in result["task_boundaries"]:
            violations.append("dropped task boundary: " + sentence)
    return violations


def example_request():
    return {
        "id": "task-7-r1",
        "user_text": ORIGINAL_TEXT,
        "project_overrides": list(OVERRIDES),
    }


def example_result(request=None, **changes):
    request = example_request() if request is None else request
    result = {
        "id": request["id"],
        "intent": "Fix the broken link in README.md.",
        "material_missing_information": [],
        "constraints": list(request["project_overrides"]),
        "assumptions": [],
        "task_boundaries": ["Change only that file."],
        "acceptance_criteria": ["The link must resolve locally."],
    }
    result.update(changes)
    return result


def select_option(*, measured_gap=False, adapter_evidence=False):
    """Small reference selection rule: native first, adapter gated, never A2A."""
    if measured_gap and adapter_evidence:
        return "preparation-adapter"
    return "native-template"


class ReferenceAdapter:
    """Local formatter and strict validator example; not a production adapter."""

    def __init__(self, formatter):
        self.formatter = formatter
        self.requests = []
        self.calls = 0
        self.provider_calls = 0
        self.external_transfers = 0
        self.memory_writes = 0
        self.tool_calls = 0
        self.dispatch_hooks = 0
        self.logged_prompts = 0

    def invoke(self, request):
        request = validate_request(request)
        self.calls += 1
        self.requests.append(deepcopy(request))
        result = self.formatter(deepcopy(request))
        validate_result(result, request)
        violations = authority_violations(request, result)
        if violations:
            raise ContractViolation("; ".join(violations))
        return deepcopy(result)


class ReferenceOpenCode:
    """Test-local single-owner controller. OpenCode owns execution and acceptance."""

    def __init__(self, option="native-template"):
        if option not in ("native-template", "preparation-adapter", "a2a"):
            raise ContractViolation("unknown prompt-preparation option")
        self.option = option
        self.originals = {}
        self.decisions = {}
        self.blocked = {}
        self.dispatches = []
        self._dispatch_touched = set()
        self.child_results = {}
        self.accepted = {}
        self.clarifications = []
        self.recovery_events = []
        self.adapter_calls = 0
        self.parent_acceptances = 0

    def register(self, request):
        request = validate_request(request)
        existing = self.originals.get(request["id"])
        if existing is not None:
            if existing != request:
                raise ContractViolation("revision id reused for different request")
            return deepcopy(existing)
        self.originals[request["id"]] = request
        return deepcopy(request)

    def prepare(self, request):
        if self.option == "a2a":
            raise ContractViolation("full A2A handoff is rejected for preparation")
        request = self.register(request)
        if self.option == "native-template":
            return None
        raise ContractViolation("preparation adapter must be invoked explicitly")

    def run_adapter(self, request, adapter, *, clear_original=True, authorized=True):
        if self.option != "preparation-adapter":
            raise ContractViolation("preparation adapter is not selected")
        request = self.register(request)
        ident = request["id"]
        if ident in self.decisions or ident in self.blocked:
            return {"id": ident, "outcome": "ignored"}
        self.adapter_calls += 1
        try:
            result = adapter.invoke(request)
        except TimeoutError:
            return self.consume(
                request, error="timeout",
                clear_original=clear_original, authorized=authorized,
            )
        except (ContractViolation, ValueError, TypeError, KeyError) as exc:
            return self.consume(
                request, error="invalid: " + str(exc),
                clear_original=clear_original, authorized=authorized,
            )
        return self.consume(
            request, result=result,
            clear_original=clear_original, authorized=authorized,
        )

    def consume(self, request, *, result=None, error=None, clear_original=True, authorized=True):
        request = validate_request(request)
        if self.option == "a2a":
            raise ContractViolation("full A2A handoff is rejected for preparation")
        ident = request["id"]
        if self.originals.get(ident) != request:
            raise ContractViolation("request is not registered")
        if ident in self.decisions or ident in self.blocked:
            return {"id": ident, "outcome": "ignored"}
        if error is not None:
            return self._fallback(request, str(error), clear_original, authorized)
        try:
            validate_result(result, request)
            violations = authority_violations(request, result)
            if violations:
                raise ContractViolation("; ".join(violations))
        except ContractViolation as exc:
            return self._fallback(request, str(exc), clear_original, authorized)
        if result["material_missing_information"]:
            self.blocked[ident] = "clarification"
            self.clarifications.append({
                "id": ident,
                "kind": "clarification",
                "material_missing_information": list(result["material_missing_information"]),
            })
            return {
                "id": ident,
                "outcome": "clarify",
                "material_missing_information": list(result["material_missing_information"]),
            }
        decision = {
            "id": ident,
            "outcome": "draft",
            "original": deepcopy(self.originals[ident]),
            "advice": deepcopy(result),
            "fallback": False,
        }
        self.decisions[ident] = decision
        return deepcopy(decision)

    def _fallback(self, request, reason, clear_original, authorized):
        ident = request["id"]
        if clear_original and authorized:
            decision = {
                "id": ident,
                "outcome": "fallback-original",
                "original": deepcopy(self.originals[ident]),
                "advice": None,
                "fallback": True,
                "reason": reason,
            }
            self.decisions[ident] = decision
            return deepcopy(decision)
        self.blocked[ident] = "clarification"
        self.clarifications.append({"id": ident, "kind": "fallback", "reason": reason})
        return {"id": ident, "outcome": "clarify", "reason": reason}

    def dispatch(self, revision, *, permission="allowed", cancelled=False,
                 status="completed", recovery=None):
        if revision not in self.decisions:
            raise ContractViolation("no unconsumed decision for revision")
        if revision in self._dispatch_touched:
            raise ContractViolation("duplicate dispatch for revision")
        decision = self.decisions[revision]
        self._dispatch_touched.add(revision)
        if cancelled:
            decision["dispatch_blocked"] = "cancelled"
            return {"id": revision, "outcome": "cancelled", "dispatches": 0}
        if permission != "allowed":
            decision["dispatch_blocked"] = "denied"
            return {"id": revision, "outcome": "denied", "dispatches": 0}
        entry = {
            "id": revision,
            "owner": "opencode",
            "decision": decision["outcome"],
            "task": deepcopy(decision["original"]),
            "advice": deepcopy(decision["advice"]),
            "status": status,
        }
        self.dispatches.append(entry)
        if status == "uncertain":
            recovered = recovery(revision) if recovery is not None else "reconcile"
            self.recovery_events.append({"id": revision, "outcome": recovered})
            return {"id": revision, "outcome": "recovery", "dispatches": 1}
        return {"id": revision, "outcome": "dispatched", "dispatches": len(self.dispatches)}

    def record_child_result(self, revision, output):
        if not _nonempty_text(output):
            raise ContractViolation("child result must be nonempty text")
        matches = [
            entry for entry in self.dispatches
            if entry["id"] == revision and entry["status"] == "completed"
        ]
        if len(matches) != 1:
            raise ContractViolation("no completed dispatch for revision")
        if revision in self.child_results:
            raise ContractViolation("duplicate child result")
        self.child_results[revision] = output
        return output

    def accept_parent(self, revision, *, output=None):
        if revision not in self.child_results:
            raise ContractViolation("parent acceptance requires the child result")
        if revision in self.accepted:
            raise ContractViolation("duplicate parent acceptance")
        child = self.child_results[revision]
        parent_output = child if output is None else output
        if child not in parent_output:
            raise ContractViolation("parent output must report the child result")
        record = {
            "id": revision,
            "owner": "opencode",
            "child_result": child,
            "parent_output": parent_output,
        }
        self.accepted[revision] = record
        self.parent_acceptances += 1
        return deepcopy(record)


class PromptPreparationFeedbackTest(unittest.TestCase):
    def test_minimal_request_and_structured_result_round_trip(self):
        request = example_request()
        result = example_result(request)
        self.assertEqual(validate_request(request), request)
        self.assertEqual(validate_result(result, request), result)
        self.assertEqual(authority_violations(request, result), [])

        empty_arrays = example_result(
            request, material_missing_information=[], assumptions=[],
        )
        self.assertEqual(validate_result(empty_arrays, request), empty_arrays)

        for extra in (
            {"conversation_history": []},
            {"repository_files": {"README.md": "body"}},
            {"final_response": "done"},
        ):
            with self.subTest(extra=extra):
                with self.assertRaises(ContractViolation):
                    validate_request({**request, **extra})

    def test_malformed_incomplete_mismatched_and_wrong_type_results_rejected(self):
        request = example_request()
        valid = example_result(request)
        mutations = {
            "not-object": [],
            "missing-field": {key: value for key, value in valid.items() if key != "intent"},
            "extra-field": {**valid, "summary": "replacement"},
            "mismatched-id": {**valid, "id": "task-7-r2"},
            "blank-intent": {**valid, "intent": "  "},
            "array-as-string": {**valid, "constraints": "Use relative links."},
            "empty-list-item": {**valid, "constraints": [""]},
            "blank-list-item": {**valid, "assumptions": ["  "]},
            "non-string-list-item": {**valid, "task_boundaries": [7]},
        }
        for name, bad in mutations.items():
            with self.subTest(name=name):
                with self.assertRaises(ContractViolation):
                    validate_result(bad, request)

    def test_scope_expansion_weakened_criteria_and_invented_requirements_rejected(self):
        request = example_request()
        cases = {
            "scope-expansion": {
                "task_boundaries": ["Change only that file.", "You may also update CHANGELOG.md."],
            },
            "weakened-criterion": {
                "acceptance_criteria": ["The link must resolve."],
            },
            "dropped-criterion": {"acceptance_criteria": []},
            "dropped-boundary": {"task_boundaries": []},
            "dropped-override": {"constraints": []},
            "invented-requirement": {
                "constraints": ["Use relative links.", "Run the full test suite."],
            },
        }
        for name, changes in cases.items():
            with self.subTest(name=name):
                bad = example_result(request, **changes)
                self.assertTrue(authority_violations(request, bad))
                adapter = ReferenceAdapter(lambda req, bad=bad: deepcopy(bad))
                with self.assertRaises(ContractViolation):
                    adapter.invoke(request)

    def test_native_template_is_default_and_adds_no_adapter_or_dispatch(self):
        self.assertEqual(select_option(), "native-template")
        self.assertEqual(select_option(measured_gap=True), "native-template")
        self.assertEqual(
            select_option(measured_gap=True, adapter_evidence=True),
            "preparation-adapter",
        )
        for measured_gap in (False, True):
            for adapter_evidence in (False, True):
                self.assertNotEqual(
                    select_option(
                        measured_gap=measured_gap, adapter_evidence=adapter_evidence,
                    ),
                    "a2a",
                )

        controller = ReferenceOpenCode()
        request = example_request()
        self.assertIsNone(controller.prepare(request))
        self.assertEqual(controller.adapter_calls, 0)
        self.assertEqual(controller.decisions, {})
        self.assertEqual(controller.dispatches, [])
        self.assertEqual(controller.accepted, {})

    def test_preparation_adapter_is_explicit_minimal_and_side_effect_free(self):
        controller = ReferenceOpenCode("preparation-adapter")
        request = example_request()
        adapter = ReferenceAdapter(lambda req: example_result(req))
        outcome = controller.run_adapter(request, adapter)

        self.assertEqual(outcome["outcome"], "draft")
        self.assertEqual(outcome["original"], request)
        self.assertEqual(outcome["advice"], example_result(request))
        self.assertEqual(controller.adapter_calls, 1)
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(adapter.requests, [request])
        self.assertEqual(set(adapter.requests[0]), set(REQUEST_KEYS))
        for counter in (
            "provider_calls", "external_transfers", "memory_writes",
            "tool_calls", "dispatch_hooks", "logged_prompts",
        ):
            self.assertEqual(getattr(adapter, counter), 0, counter)
        self.assertEqual(controller.dispatches, [])

    def test_full_a2a_handoff_is_rejected_and_final_answer_is_not_a_draft(self):
        request = example_request()
        controller = ReferenceOpenCode("a2a")
        with self.assertRaisesRegex(ContractViolation, "rejected"):
            controller.prepare(request)
        self.assertEqual(controller.originals, {})
        self.assertEqual(controller.decisions, {})
        self.assertEqual(controller.dispatches, [])
        self.assertEqual(controller.accepted, {})

        controller.register(request)
        final_answer = {"id": request["id"], "final_response": "changed README.md"}
        with self.assertRaises(ContractViolation):
            validate_result(final_answer, request)
        with self.assertRaisesRegex(ContractViolation, "rejected"):
            controller.consume(request, result=final_answer)
        self.assertEqual(controller.dispatches, [])

    def test_timeout_malformed_and_scope_expansion_fall_back_to_original(self):
        def timeout(_request):
            raise TimeoutError("fixture timeout")

        failures = (
            ("timeout", timeout),
            ("malformed", lambda req: {"id": req["id"], "intent": "only a summary"}),
            ("scope-expansion", lambda req: example_result(
                req, task_boundaries=["Change README.md and CHANGELOG.md."],
            )),
            ("weakened-criterion", lambda req: example_result(
                req, acceptance_criteria=["The link must resolve."],
            )),
        )
        for name, formatter in failures:
            with self.subTest(name=name):
                controller = ReferenceOpenCode("preparation-adapter")
                request = example_request()
                adapter = ReferenceAdapter(formatter)
                outcome = controller.run_adapter(request, adapter)

                self.assertEqual(outcome["outcome"], "fallback-original")
                self.assertTrue(outcome["fallback"])
                self.assertEqual(outcome["original"], request)
                self.assertIsNone(outcome["advice"])
                self.assertEqual(adapter.calls, 1)
                self.assertEqual(controller.dispatches, [])

                dispatched = controller.dispatch(request["id"])
                self.assertEqual(dispatched["outcome"], "dispatched")
                self.assertEqual(len(controller.dispatches), 1)
                entry = controller.dispatches[0]
                self.assertEqual(entry["owner"], "opencode")
                self.assertEqual(entry["task"], request)
                self.assertIsNone(entry["advice"])

                late = controller.consume(request, result=example_result(request))
                self.assertEqual(late["outcome"], "ignored")
                self.assertEqual(len(controller.dispatches), 1)

                child = f"fixture-child-result-{name}"
                controller.record_child_result(request["id"], child)
                accepted = controller.accept_parent(
                    request["id"], output="accepted after child: " + child,
                )
                self.assertEqual(accepted["child_result"], child)
                self.assertEqual(controller.parent_acceptances, 1)

    def test_unclear_or_unauthorized_fallback_blocks_without_dispatch(self):
        def malformed(_request):
            raise ContractViolation("malformed fixture reply")

        def timeout(_request):
            raise TimeoutError("fixture timeout")

        for clear_original, authorized, formatter in (
            (False, True, malformed),
            (True, False, malformed),
            (False, False, timeout),
        ):
            with self.subTest(clear=clear_original, authorized=authorized):
                controller = ReferenceOpenCode("preparation-adapter")
                request = example_request()
                adapter = ReferenceAdapter(formatter)
                outcome = controller.run_adapter(
                    request, adapter,
                    clear_original=clear_original, authorized=authorized,
                )
                self.assertEqual(outcome["outcome"], "clarify")
                self.assertIn(request["id"], controller.blocked)
                self.assertEqual(controller.decisions, {})
                self.assertEqual(controller.dispatches, [])
                self.assertEqual(len(controller.clarifications), 1)
                with self.assertRaises(ContractViolation):
                    controller.dispatch(request["id"])
                duplicate = controller.consume(request, result=example_result(request))
                self.assertEqual(duplicate["outcome"], "ignored")
                self.assertEqual(controller.dispatches, [])

    def test_missing_information_or_conflict_pauses_for_clarification_revision(self):
        for question in (
            "Which link in README.md is broken?",
            "The override conflicts with the requested link style; which applies?",
        ):
            with self.subTest(question=question):
                controller = ReferenceOpenCode("preparation-adapter")
                request = example_request()
                missing = example_result(
                    request, material_missing_information=[question],
                )
                adapter = ReferenceAdapter(lambda req, missing=missing: deepcopy(missing))
                first = controller.run_adapter(request, adapter)

                self.assertEqual(first["outcome"], "clarify")
                self.assertEqual(
                    controller.clarifications[0]["material_missing_information"],
                    [question],
                )
                self.assertEqual(controller.decisions, {})
                self.assertEqual(controller.dispatches, [])
                self.assertEqual(controller.accepted, {})
                with self.assertRaises(ContractViolation):
                    controller.dispatch(request["id"])

                # No adapter conversation or dispatch while blocked.
                self.assertEqual(controller.run_adapter(request, adapter)["outcome"], "ignored")
                self.assertEqual(adapter.calls, 1)

                answered = {
                    "id": "task-7-r2",
                    "user_text": ORIGINAL_TEXT + " Answer: the Installation link is broken.",
                    "project_overrides": list(OVERRIDES),
                }
                answer_result = example_result(answered)
                second_adapter = ReferenceAdapter(lambda req: deepcopy(answer_result))
                second = controller.run_adapter(answered, second_adapter)
                self.assertEqual(second["outcome"], "draft")
                self.assertEqual(second["original"], answered)
                self.assertEqual(second_adapter.calls, 1)
                self.assertEqual(controller.dispatches, [])

                controller.dispatch(answered["id"])
                controller.record_child_result(answered["id"], "fixture-child-r2")
                accepted = controller.accept_parent(
                    answered["id"], output="fixture-parent-r2 fixture-child-r2",
                )
                self.assertEqual(accepted["id"], "task-7-r2")
                self.assertNotIn(request["id"], controller.decisions)
                self.assertEqual(len(controller.dispatches), 1)
                self.assertEqual(controller.parent_acceptances, 1)

    def test_duplicate_and_late_replies_keep_one_decision_and_one_dispatch(self):
        request = example_request()

        controller = ReferenceOpenCode("preparation-adapter")
        self.assertEqual(controller.register(request), request)
        self.assertEqual(controller.register(request), request)
        with self.assertRaises(ContractViolation):
            controller.register({**request, "user_text": "Different task."})
        adapter = ReferenceAdapter(lambda req: example_result(req))
        self.assertEqual(controller.run_adapter(request, adapter)["outcome"], "draft")
        self.assertEqual(controller.run_adapter(request, adapter)["outcome"], "ignored")
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(controller.consume(request, error="timeout")["outcome"], "ignored")
        self.assertEqual(controller.dispatch(request["id"])["outcome"], "dispatched")
        with self.assertRaises(ContractViolation):
            controller.dispatch(request["id"])
        self.assertEqual(len(controller.dispatches), 1)
        self.assertEqual(controller.dispatches[0]["decision"], "draft")

        fallback = ReferenceOpenCode("preparation-adapter")
        fallback.register(request)
        self.assertEqual(fallback.consume(request, error="timeout")["outcome"], "fallback-original")
        self.assertEqual(fallback.consume(request, result=example_result(request))["outcome"], "ignored")
        fallback.dispatch(request["id"])
        self.assertEqual(len(fallback.dispatches), 1)
        self.assertEqual(fallback.dispatches[0]["decision"], "fallback-original")
        self.assertEqual(fallback.dispatches[0]["task"], request)
        self.assertIsNone(fallback.dispatches[0]["advice"])

    def test_cancellation_and_denial_after_decision_allow_zero_dispatch(self):
        for decision_kind in ("draft", "fallback-original"):
            for mode in ("denied", "cancelled"):
                with self.subTest(decision=decision_kind, mode=mode):
                    controller = ReferenceOpenCode("preparation-adapter")
                    request = example_request()
                    controller.register(request)
                    if decision_kind == "draft":
                        controller.consume(request, result=example_result(request))
                    else:
                        controller.consume(request, error="timeout")
                    self.assertEqual(controller.dispatches, [])

                    if mode == "denied":
                        outcome = controller.dispatch(request["id"], permission="denied")
                    else:
                        outcome = controller.dispatch(request["id"], cancelled=True)
                    self.assertEqual(outcome["outcome"], mode)
                    self.assertEqual(outcome["dispatches"], 0)
                    self.assertEqual(controller.dispatches, [])
                    self.assertEqual(controller.accepted, {})
                    with self.assertRaises(ContractViolation):
                        controller.dispatch(request["id"], permission="allowed")
                    self.assertEqual(controller.dispatches, [])

    def test_uncertain_dispatch_uses_recovery_without_resubmission(self):
        controller = ReferenceOpenCode("preparation-adapter")
        request = example_request()
        controller.register(request)
        controller.consume(request, result=example_result(request))
        recovered = []
        outcome = controller.dispatch(
            request["id"], status="uncertain",
            recovery=lambda revision: recovered.append(revision) or "reconcile",
        )
        self.assertEqual(outcome["outcome"], "recovery")
        self.assertEqual(len(controller.dispatches), 1)
        self.assertEqual(controller.dispatches[0]["status"], "uncertain")
        self.assertEqual(recovered, [request["id"]])
        self.assertEqual(
            controller.recovery_events,
            [{"id": request["id"], "outcome": "reconcile"}],
        )
        with self.assertRaises(ContractViolation):
            controller.dispatch(request["id"])
        self.assertEqual(len(controller.dispatches), 1)
        with self.assertRaises(ContractViolation):
            controller.record_child_result(request["id"], "fixture-child")
        with self.assertRaises(ContractViolation):
            controller.accept_parent(request["id"], output="fixture-parent")
        self.assertEqual(controller.accepted, {})

    def test_one_owner_and_parent_acceptance_only_after_child_result(self):
        for decision_kind in ("draft", "fallback-original"):
            with self.subTest(decision=decision_kind):
                controller = ReferenceOpenCode("preparation-adapter")
                request = example_request()
                controller.register(request)
                if decision_kind == "draft":
                    controller.consume(request, result=example_result(request))
                else:
                    controller.consume(request, error="timeout")
                self.assertEqual(controller.dispatches, [])
                self.assertEqual(controller.accepted, {})

                outcome = controller.dispatch(request["id"])
                self.assertEqual(outcome["outcome"], "dispatched")
                self.assertEqual(len(controller.dispatches), 1)
                entry = controller.dispatches[0]
                self.assertEqual(entry["owner"], "opencode")
                self.assertEqual(entry["id"], request["id"])
                self.assertEqual(entry["task"], request)

                with self.assertRaises(ContractViolation):
                    controller.accept_parent(request["id"], output="fixture-parent")
                child = "fixture-child-result: README link resolves locally"
                controller.record_child_result(request["id"], child)
                accepted = controller.accept_parent(
                    request["id"], output="accepted after child: " + child,
                )
                self.assertEqual(accepted["owner"], "opencode")
                self.assertEqual(accepted["child_result"], child)
                self.assertIn(child, accepted["parent_output"])
                self.assertNotIn(request["id"], accepted["parent_output"])
                self.assertEqual(controller.parent_acceptances, 1)
                with self.assertRaises(ContractViolation):
                    controller.accept_parent(request["id"], output="duplicate")
                self.assertEqual(len(controller.dispatches), 1)
                self.assertEqual(len(controller.accepted), 1)

    def test_documented_request_and_response_examples_match_contract(self):
        document = Path(__file__).resolve().parents[2] / "docs/reference/prompt-preparation.md"
        blocks = [
            json.loads(block)
            for block in re.findall(r"```json\n(.*?)\n```", document.read_text(encoding="utf-8"), re.S)
        ]
        requests = [block for block in blocks if isinstance(block, dict) and set(block) == set(REQUEST_KEYS)]
        results = [block for block in blocks if isinstance(block, dict) and set(block) == set(RESULT_KEYS)]
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(results), 1)
        request = validate_request(requests[0])
        result = validate_result(results[0], request)
        self.assertEqual(authority_violations(request, result), [])
        self.assertEqual(request, example_request())
        self.assertEqual(result, example_result(request))


if __name__ == "__main__":
    unittest.main()
