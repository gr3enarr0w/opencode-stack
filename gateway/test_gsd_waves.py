"""Isolated regressions for the GSD phased-plan wave adapter."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

_GATEWAY = Path(__file__).resolve().parent
_OPENCODE = _GATEWAY / "opencode"
for _path in (_OPENCODE, _GATEWAY):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import development_agents
import dispatch
import dispatch_planning
import gsd_recovery
import gsd_waves
from plan_readiness import ready_assignments
from planning_decisions import ActionKind, EventKind
from planning_dispatch import TierHint

TIMEOUT = 5.0


def phased_plan():
    return {
        "requirements": [
            {"id": "R1", "text": "produce the alpha and beta outputs"},
            {"id": "R2", "text": "verify the joined outputs agree"},
        ],
        "phases": [
            {
                "id": "phase-1",
                "name": "independent producers",
                "tasks": [
                    {
                        "id": "alpha",
                        "objective": "write alpha output",
                        "requirements": ["R1"],
                        "reads": ["src/input.txt"],
                        "writes": ["src/alpha.py"],
                        "checks": ["src/alpha.py contains value 7"],
                        "decisions": ["keep the existing API"],
                        "evidence": ["input.txt has value 4"],
                        "prerequisites": ["approved source scope"],
                    },
                    {
                        "id": "beta",
                        "objective": "write beta output",
                        "requirements": ["R1"],
                        "reads": ["src/input.txt"],
                        "writes": ["src/beta.py"],
                        "checks": ["src/beta.py contains value 7"],
                    },
                ],
            },
            {
                "id": "phase-2",
                "tasks": [
                    {
                        "id": "join",
                        "objective": "verify both outputs together",
                        "requirements": ["R2"],
                        "reads": ["src/alpha.py", "src/beta.py"],
                        "writes": [],
                        "depends_on": ["alpha", "beta"],
                        "checks": ["alpha.py and beta.py report the same value"],
                    },
                ],
            },
        ],
    }


APPROVED = {"src/input.txt", "src/alpha.py", "src/beta.py"}


def translated():
    return gsd_waves.translate_plan(phased_plan(), APPROVED)


class TranslatePlanTests(unittest.TestCase):
    def test_translate_plan_preserves_requirements_scopes_dependencies_and_checks(self):
        tasks = translated()
        self.assertEqual([task["id"] for task in tasks], ["alpha", "beta", "join"])
        alpha, beta, join = tasks
        self.assertEqual(alpha["phase"], "phase-1")
        self.assertEqual(alpha["source_requirements"], ["produce the alpha and beta outputs"])
        self.assertEqual(alpha["requirement_ids"], ["R1"])
        self.assertEqual(alpha["reads"], ["src/input.txt"])
        self.assertEqual(alpha["writes"], ["src/alpha.py"])
        self.assertEqual(alpha["depends_on"], [])
        self.assertEqual(alpha["checks"], ["src/alpha.py contains value 7"])
        self.assertEqual(alpha["criteria"], alpha["checks"])
        self.assertEqual(alpha["expected_result"], alpha["checks"][0])
        self.assertEqual(alpha["worker"], "stack-developer")
        self.assertEqual(beta["writes"], ["src/beta.py"])
        self.assertEqual(join["depends_on"], ["alpha", "beta"])
        self.assertEqual(join["worker"], "stack-reviewer")
        self.assertEqual(join["source_requirements"], ["verify the joined outputs agree"])

        resources = gsd_waves.resource_plan(tasks)
        self.assertEqual(resources, [
            {"id": "alpha", "reads": ["src/input.txt"], "writes": ["src/alpha.py"], "depends_on": []},
            {"id": "beta", "reads": ["src/input.txt"], "writes": ["src/beta.py"], "depends_on": []},
            {"id": "join", "reads": ["src/alpha.py", "src/beta.py"], "writes": [], "depends_on": ["alpha", "beta"]},
        ])
        self.assertEqual(ready_assignments(resources, APPROVED), ("alpha", "beta"))
        self.assertEqual(
            ready_assignments(resources, APPROVED, accepted={"alpha", "beta"}),
            ("join",),
        )
        self.assertEqual(
            gsd_waves.waves(tasks, APPROVED),
            (("alpha", "beta"), ("join",)),
        )

    def test_translate_plan_supports_literal_source_requirements_and_checks_alias(self):
        plan = {
            "phases": [{
                "id": "p1",
                "tasks": [{
                    "id": "prepare",
                    "objective": "prepare a note",
                    "source_requirements": ["the note must exist"],
                    "reads": ["notes/input.md"],
                    "writes": ["notes/output.md"],
                    "criteria": ["notes/output.md lists the input"],
                }],
            }],
        }
        task = gsd_waves.translate_plan(plan, {"notes/input.md", "notes/output.md"})[0]
        self.assertEqual(task["source_requirements"], ["the note must exist"])
        self.assertEqual(task["requirement_ids"], [])
        self.assertEqual(task["checks"], ["notes/output.md lists the input"])
        self.assertEqual(task["criteria"], task["checks"])

    def test_translate_plan_rejects_malformed_scope_graph_and_roles(self):
        base = {
            "requirements": [{"id": "R1", "text": "source requirement"}],
            "phases": [{"id": "p1", "tasks": [{
                "id": "a", "objective": "do a", "requirements": ["R1"],
                "reads": [], "writes": ["src/a.py"], "checks": ["a is observable"],
            }]}],
        }
        base_approved = {"src/a.py"}
        cases = []
        missing_req = deepcopy(base)
        del missing_req["phases"][0]["tasks"][0]["requirements"]
        cases.append(("missing requirement", missing_req, base_approved))
        unknown_req = deepcopy(base)
        unknown_req["phases"][0]["tasks"][0]["requirements"] = ["R9"]
        cases.append(("unknown requirement", unknown_req, base_approved))
        out_of_scope = deepcopy(base)
        out_of_scope["phases"][0]["tasks"][0]["writes"] = ["src/secret.py"]
        cases.append(("out of scope", out_of_scope, base_approved))
        cycle = deepcopy(base)
        cycle["phases"][0]["tasks"].append({
            "id": "b", "objective": "do b", "requirements": ["R1"],
            "reads": [], "writes": ["src/b.py"], "depends_on": ["a"],
            "checks": ["b is observable"],
        })
        cycle["phases"][0]["tasks"][0]["depends_on"] = ["b"]
        cases.append(("cycle", cycle, {"src/a.py", "src/b.py"}))
        duplicate = deepcopy(base)
        duplicate["phases"][0]["tasks"].append(deepcopy(duplicate["phases"][0]["tasks"][0]))
        cases.append(("duplicate task", duplicate, base_approved))
        protected = deepcopy(base)
        protected["phases"][0]["tasks"][0]["writes"] = ["opencode.json"]
        cases.append(("protected path", protected, {"opencode.json"}))
        bad_worker = deepcopy(base)
        bad_worker["phases"][0]["tasks"][0]["worker"] = "stack-orchestrator"
        cases.append(("nested coordinator", bad_worker, base_approved))
        reviewer_write = deepcopy(base)
        reviewer_write["phases"][0]["tasks"][0]["worker"] = "stack-reviewer"
        cases.append(("reviewer write", reviewer_write, base_approved))
        developer_command = deepcopy(base)
        developer_command["phases"][0]["tasks"][0]["commands"] = ["git diff --check"]
        developer_command["phases"][0]["tasks"][0]["worker"] = "stack-developer"
        cases.append(("developer shell", developer_command, base_approved))
        unapproved_command = {
            "phases": [{"id": "p1", "tasks": [{
                "id": "a", "objective": "run the regression",
                "source_requirements": ["cover the change"],
                "reads": ["tests/check.py"], "writes": [],
                "checks": ["the regression passes"],
                "commands": ["python3 -I -B tests/other.py"],
            }]}],
        }
        cases.append(("unapproved command", unapproved_command, {"tests/check.py"}))
        for label, plan, approved in cases:
            with self.subTest(label), self.assertRaises(ValueError):
                gsd_waves.translate_plan(plan, approved)


class BriefAndPermissionTests(unittest.TestCase):
    def test_bounded_brief_uses_role_contracts_for_each_worker(self):
        tasks = translated()
        alpha, _beta, join = tasks
        developer = gsd_waves.bounded_brief(alpha, APPROVED)
        self.assertEqual(developer["paths"], ["src/alpha.py"])
        self.assertEqual(developer["objective"], alpha["objective"])
        reviewer = gsd_waves.bounded_brief(join, APPROVED)
        self.assertEqual(reviewer["paths"], ["src/alpha.py", "src/beta.py"])

        plan = {
            "phases": [{"id": "p", "tasks": [{
                "id": "test-alpha",
                "objective": "add the alpha regression",
                "source_requirements": ["cover alpha"],
                "reads": ["src/alpha.py"],
                "writes": ["tests/test_alpha.py"],
                "checks": ["the regression passes"],
                "commands": ["python3 -I -B tests/test_alpha.py"],
            }]}],
        }
        task = gsd_waves.translate_plan(
            plan, {"src/alpha.py", "tests/test_alpha.py"},
        )[0]
        self.assertEqual(task["worker"], "stack-tester")
        self.assertEqual(gsd_waves.worker_for(task), "stack-tester")
        tester = gsd_waves.bounded_brief(task, {"src/alpha.py", "tests/test_alpha.py"})
        self.assertEqual(tester["paths"], ["tests/test_alpha.py"])

        with self.assertRaisesRegex(ValueError, "outside approved scope"):
            gsd_waves.bounded_brief(alpha, {"src/input.txt"})
        bad_command = deepcopy(task)
        bad_command["commands"] = ["python3 -I -B tests/unapproved.py"]
        with self.assertRaisesRegex(ValueError, "checks must be distinct approved commands"):
            gsd_waves.bounded_brief(bad_command, {"src/alpha.py", "tests/test_alpha.py"})
        reviewer_with_write = deepcopy(join)
        reviewer_with_write["writes"] = ["src/alpha.py"]
        with self.assertRaisesRegex(ValueError, "read-only"):
            gsd_waves.bounded_brief(reviewer_with_write, APPROVED)

    def test_permission_roles_keep_auto_deny_first_boundaries_and_deny_unapproved_command(self):
        review_command = "git diff --no-ext-diff --no-textconv HEAD -- tests/test_alpha.py"
        roles = gsd_waves.permission_roles(
            ["src/alpha.py"], ["tests/test_alpha.py", "tests/check.py"],
            ["python3 -I -B tests/check.py", "git diff --check", review_command],
        )
        for name, agent in roles.items():
            with self.subTest(role=name):
                self.assertEqual(agent["model"], "local-gateway/auto")
                self.assertEqual(agent["permissions"][0],
                                 {"action": "*", "resource": "*", "effect": "deny"})
                if name != "stack-orchestrator":
                    self.assertFalse(any(
                        rule["action"] == "subagent" and rule["effect"] == "allow"
                        for rule in agent["permissions"]
                    ))
        orchestrator_grants = {
            rule["resource"] for rule in roles["stack-orchestrator"]["permissions"]
            if rule["action"] == "subagent" and rule["effect"] == "allow"
        }
        self.assertEqual(
            orchestrator_grants,
            {"stack-developer", "stack-reviewer", "stack-tester"},
        )
        self.assertFalse(any(
            rule["action"] in ("edit", "shell")
            for rule in roles["stack-orchestrator"]["permissions"]
            if rule["effect"] == "allow"
        ))
        tester_shell = [
            rule["resource"] for rule in roles["stack-tester"]["permissions"]
            if rule["action"] == "shell" and rule["effect"] == "allow"
        ]
        self.assertEqual(tester_shell, [
            development_agents.RUN_TEST_COMMAND + "tests/check.py",
            development_agents.DIFF_CHECK_COMMANDS["git diff --check"],
        ])
        self.assertFalse(any("tests/other.py" in command for command in tester_shell))
        reviewer_shell = [
            rule["resource"] for rule in roles["stack-reviewer"]["permissions"]
            if rule["action"] == "shell" and rule["effect"] == "allow"
        ]
        self.assertEqual(
            reviewer_shell,
            [development_agents.REVIEW_DIFF_COMMAND + "tests/test_alpha.py"],
        )
        self.assertNotIn(review_command, reviewer_shell)
        with self.assertRaisesRegex(ValueError, "checks must be distinct approved commands"):
            gsd_waves.permission_roles(
                ["src/alpha.py"], ["tests/check.py"],
                ["python3 -I -B tests/other.py"],
            )

        forged = deepcopy(roles)
        forged["stack-developer"]["permissions"].append(
            {"action": "subagent", "resource": "stack-developer", "effect": "allow"}
        )
        with self.assertRaisesRegex(ValueError, "cannot coordinate nested workers"):
            gsd_waves.assert_worker_boundaries(forged)
        bare_reviewer = deepcopy(roles)
        bare_reviewer["stack-reviewer"]["permissions"] = [
            rule for rule in bare_reviewer["stack-reviewer"]["permissions"]
            if not (rule["action"] == "shell" and rule["effect"] == "allow")
        ] + [{"action": "shell", "resource": review_command, "effect": "allow"}]
        with self.assertRaisesRegex(ValueError, "reviewer shell is limited"):
            gsd_waves.assert_worker_boundaries(bare_reviewer)
        widened_reviewer = deepcopy(roles)
        widened_reviewer["stack-reviewer"]["permissions"].append(
            {"action": "shell", "resource": "rm -rf src", "effect": "allow"}
        )
        with self.assertRaisesRegex(ValueError, "reviewer shell is limited"):
            gsd_waves.assert_worker_boundaries(widened_reviewer)
        unhardened_tester = deepcopy(roles)
        unhardened_tester["stack-tester"]["permissions"] = [
            rule for rule in unhardened_tester["stack-tester"]["permissions"]
            if not (rule["action"] == "shell" and rule["effect"] == "allow")
        ] + [{
            "action": "shell",
            "resource": "python3 -I -B tests/check.py",
            "effect": "allow",
        }]
        with self.assertRaisesRegex(ValueError, "tester shell is limited"):
            gsd_waves.assert_worker_boundaries(unhardened_tester)
        extra_coordinator = deepcopy(roles)
        extra_coordinator["stack-coordinator"] = deepcopy(roles["stack-orchestrator"])
        with self.assertRaisesRegex(ValueError, "unexpected development roles"):
            gsd_waves.assert_worker_boundaries(extra_coordinator)

    def test_permission_boundaries_reject_forged_grants_and_malformed_rules(self):
        roles = gsd_waves.permission_roles(
            ["src/alpha.py"], ["tests/check.py"], ["python3 -I -B tests/check.py"],
        )
        wildcard = deepcopy(roles)
        wildcard["stack-developer"]["permissions"].append(
            {"action": "edit", "resource": "*", "effect": "allow"}
        )
        with self.assertRaisesRegex(ValueError, "wildcard permission grant"):
            gsd_waves.assert_worker_boundaries(wildcard)
        orchestrator_shell = deepcopy(roles)
        orchestrator_shell["stack-orchestrator"]["permissions"].append(
            {"action": "shell", "resource": "git diff --check", "effect": "allow"}
        )
        with self.assertRaisesRegex(ValueError, "orchestrator cannot edit or run commands"):
            gsd_waves.assert_worker_boundaries(orchestrator_shell)
        orchestrator_ask = deepcopy(roles)
        orchestrator_ask["stack-orchestrator"]["permissions"].append(
            {"action": "read", "resource": "*", "effect": "ask"}
        )
        with self.assertRaisesRegex(ValueError, "wildcard permission grant"):
            gsd_waves.assert_worker_boundaries(orchestrator_ask)
        malformed = deepcopy(roles)
        malformed["stack-reviewer"]["permissions"].append("read everything")
        with self.assertRaisesRegex(ValueError, "invalid role permission"):
            gsd_waves.assert_worker_boundaries(malformed)
        unknown_action = deepcopy(roles)
        unknown_action["stack-developer"]["permissions"].append(
            {"action": "delete", "resource": "src/alpha.py", "effect": "allow"}
        )
        with self.assertRaisesRegex(ValueError, "invalid role permission action"):
            gsd_waves.assert_worker_boundaries(unknown_action)

    def test_planning_escalates_only_blocked_decisions_and_returns_scoped_execution(self):
        tasks = translated()
        approved = set(APPROVED)
        state = gsd_waves.planning_state(tasks)
        blocked = gsd_waves.planning_event(
            state, "alpha", EventKind.WORKER_BLOCKER,
            "interface behavior is unclear", "two incompatible examples", tasks, approved,
        )
        self.assertEqual(len(blocked.actions), 1)
        action = blocked.actions[0]
        self.assertEqual(
            (action.kind, action.assignment_id, action.tier_hint),
            (ActionKind.REASSESS, "alpha", TierHint.MEDIUM),
        )
        self.assertFalse(blocked.state.decisions["alpha"].settled)
        self.assertTrue(blocked.state.decisions["beta"].settled)
        self.assertIs(blocked.state.decisions["beta"], state.decisions["beta"])
        for field in ("model", "provider", "deployment"):
            self.assertFalse(hasattr(action, field))

        noise = gsd_waves.planning_event(
            state, "alpha", EventKind.UNRELATED,
            "routine tool output", "normal read", tasks, approved,
        )
        self.assertEqual(noise.actions, ())
        self.assertIs(noise.state, state)

        version = blocked.state.decisions["alpha"].version
        released = gsd_waves.planning_event(
            blocked.state, "alpha", EventKind.RESOLUTION,
            "use the documented interface", "approved spec", tasks, approved,
        )
        action = released.actions[0]
        self.assertEqual(
            (action.kind, action.assignment_id, action.tier_hint),
            (ActionKind.FRESH_ROUTING, "alpha", None),
        )
        self.assertTrue(released.state.decisions["alpha"].settled)
        self.assertIn(gsd_waves.worker_for(tasks[0]), gsd_waves.WORKER_ROLES)
        self.assertNotEqual(gsd_waves.worker_for(tasks[0]), gsd_waves.ROLE_ORCHESTRATOR)

    def test_existing_assignment_loop_keeps_tier_evidence_and_scoped_return(self):
        task = translated()[0]
        plan = gsd_waves.resource_plan([task])
        original = deepcopy(task)
        deliver = Mock(side_effect=[
            json.dumps({"planning_event": {
                "kind": "worker_blocker",
                "question": "which input format?",
                "evidence": "the consumer expects JSON",
            }}),
            "delivered",
        ])
        consult = Mock(return_value=json.dumps({
            "decision": "accept JSON input",
            "evidence": "consumer specification",
        }))
        result = dispatch_planning.run_assignment(
            task, plan, set(APPROVED), set(), deliver, consult,
        )
        self.assertEqual(result, "delivered")
        self.assertEqual((deliver.call_count, consult.call_count), (2, 1))
        self.assertEqual(consult.call_args.args[2], "MEDIUM")
        resumed = deliver.call_args_list[1].args[0]
        self.assertEqual(resumed["id"], task["id"])
        self.assertEqual(resumed["decisions"], [*task["decisions"], "accept JSON input"])
        self.assertEqual(
            resumed["evidence"],
            [*task["evidence"], "the consumer expects JSON", "consumer specification"],
        )
        self.assertEqual(task, original)

        normal_deliver, normal_consult = Mock(return_value="done"), Mock()
        self.assertEqual(
            dispatch_planning.run_assignment(
                task, plan, set(APPROVED), set(), normal_deliver, normal_consult,
            ),
            "done",
        )
        normal_consult.assert_not_called()


class WaveDispatchTests(unittest.TestCase):
    def test_dispatch_waves_fans_out_independent_tasks_and_joins_after_acceptance(self):
        tasks = translated()
        accepted = set()
        accepted_ids = []
        delivered = []
        lock = threading.Lock()
        producers_started = threading.Barrier(2)
        producers_accepted = threading.Event()

        def deliver(project, item, gateway_alias, approved_paths):
            if item["id"] in ("alpha", "beta"):
                producers_started.wait(timeout=TIMEOUT)
            elif item["id"] == "join":
                self.assertTrue(
                    producers_accepted.wait(timeout=TIMEOUT),
                    "join ran before both producers had verified acceptance",
                )
            with lock:
                delivered.append(item["id"])
            return item["id"] + " done"

        def accept(project, item, raw, gateway_alias, approved_paths, gate, plan, accepted_arg):
            with lock:
                accepted_ids.append(item["id"])
                if {"alpha", "beta"} <= set(accepted_ids):
                    producers_accepted.set()

        with patch.object(dispatch, "_deliver", new=deliver), \
                patch.object(dispatch, "_accept", new=accept), \
                patch.object(dispatch, "_startup_preflight") as preflight:
            accepted = gsd_waves.dispatch_waves(
                Path("."), tasks, APPROVED, None, None,
            )
        self.assertEqual(accepted, {"alpha", "beta", "join"})
        self.assertEqual(sorted(delivered[:2]), ["alpha", "beta"])
        self.assertEqual(delivered[-1], "join")
        self.assertEqual(accepted_ids[-1], "join")
        self.assertEqual(sorted(accepted_ids[:2]), ["alpha", "beta"])
        preflight.assert_called_once_with(Path("."))

    def test_conflicting_writes_serialize_and_reader_waits(self):
        plan = {
            "phases": [{"id": "p", "tasks": [
                {"id": "first", "objective": "first", "source_requirements": ["share"],
                 "writes": ["src/shared.py"], "checks": ["first complete"]},
                {"id": "second", "objective": "second", "source_requirements": ["share"],
                 "writes": ["src/shared.py"], "checks": ["second complete"]},
                {"id": "reader", "objective": "read", "source_requirements": ["share"],
                 "reads": ["src/shared.py"], "checks": ["reader complete"]},
            ]}],
        }
        approved = {"src/shared.py"}
        tasks = gsd_waves.translate_plan(plan, approved)
        self.assertEqual(
            gsd_waves.waves(tasks, approved),
            (("first",), ("second",), ("reader",)),
        )
        delivered = []
        with patch.object(dispatch, "_deliver",
                          side_effect=lambda project, item, *args: delivered.append(item["id"]) or "done"), \
                patch.object(dispatch, "_accept", return_value=None), \
                patch.object(dispatch, "_startup_preflight") as preflight:
            accepted = gsd_waves.dispatch_waves(Path("."), tasks, approved, None, None)
        self.assertEqual(accepted, {"first", "second", "reader"})
        self.assertEqual(delivered, ["first", "second", "reader"])
        preflight.assert_not_called()

    def test_dispatch_waves_routes_tester_commands_and_stops_on_denial(self):
        plan = {
            "phases": [{"id": "p", "tasks": [{
                "id": "test-alpha", "objective": "run alpha regression",
                "source_requirements": ["cover alpha"],
                "reads": ["tests/test_alpha.py"], "writes": [],
                "checks": ["regression passes"],
                "commands": ["python3 -I -B tests/test_alpha.py"],
            }]}],
        }
        approved = {"tests/test_alpha.py"}
        tasks = gsd_waves.translate_plan(plan, approved)
        self.assertEqual([task["worker"] for task in tasks], ["stack-tester"])
        with patch.object(dispatch, "_deliver", side_effect=dispatch.CommandDenied("denied")) as worker, \
                patch.object(dispatch, "_accept") as accept:
            with self.assertRaises(dispatch.CommandDenied):
                gsd_waves.dispatch_waves(Path("."), tasks, approved, None, None)
        self.assertEqual(worker.call_count, 1)
        accept.assert_not_called()


def check_json(status):
    return json.dumps({"checks": [{
        "index": 0, "status": status, "observation": "observed current file contents",
    }]})


class OutcomeAndRepairTests(unittest.TestCase):
    def test_partial_success_preserves_accepted_work_and_blocks_dependents(self):
        tasks = translated()
        report = gsd_waves.summarize_outcomes(tasks, {
            "alpha": {"status": "accepted"},
            "beta": {
                "status": "failed",
                "checks": {
                    "src/beta.py contains value 7": "failed",
                    "src/beta.py compiles": "passed",
                },
            },
            "join": {"status": "pending"},
        })
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["accepted"], ["alpha"])
        self.assertEqual(report["preserved"], ["alpha"])
        self.assertEqual(report["failed"], ["beta"])
        self.assertEqual(report["blocked"], ["join"])
        self.assertEqual(report["repair_candidates"], ["beta"])
        self.assertEqual(report["tasks"]["join"]["reason"], "dependency:beta")
        self.assertEqual(report["counts"]["accepted"], 1)
        self.assertEqual(report["counts"]["blocked"], 1)

        denied_report = gsd_waves.summarize_outcomes(tasks, {
            "alpha": {"status": "accepted"},
            "beta": {"status": "denied", "reason": "command permission denied"},
            "join": {"status": "pending"},
        })
        self.assertEqual(denied_report["status"], "partial")
        self.assertEqual(denied_report["denied"], ["beta"])
        self.assertEqual(denied_report["blocked"], ["join"])
        self.assertEqual(denied_report["repair_candidates"], [])
        self.assertEqual(denied_report["preserved"], ["alpha"])

        with self.assertRaisesRegex(ValueError, "requires accepted prerequisites"):
            gsd_waves.summarize_outcomes(tasks, {
                "alpha": {"status": "failed"},
                "beta": {"status": "accepted"},
                "join": {"status": "accepted"},
            })

    def test_targeted_repair_focuses_failed_check_and_never_retries_denial(self):
        task = translated()[1]
        task["checks"] = ["src/beta.py contains value 7", "src/beta.py compiles"]
        task["criteria"] = list(task["checks"])
        task["expected_result"] = task["checks"][0]
        outcome = {
            "status": "failed",
            "checks": {
                "src/beta.py contains value 7": "failed",
                "src/beta.py compiles": "passed",
            },
        }
        repaired = gsd_waves.repair_from_outcome(task, outcome)
        self.assertEqual(repaired["id"], task["id"])
        for field in ("reads", "writes", "depends_on", "commands", "worker", "decisions"):
            self.assertEqual(repaired[field], task[field])
        self.assertEqual(
            repaired["repair_gaps"],
            [{"name": "criterion:src/beta.py contains value 7", "reason": "failed"}],
        )
        self.assertEqual(repaired["repair_attempt"], 1)
        with self.assertRaisesRegex(ValueError, "only one targeted repair is allowed"):
            gsd_waves.repair_from_outcome(task, dict(outcome, repair_attempt=1))
        with self.assertRaisesRegex(ValueError, "denied command is not repaired"):
            gsd_waves.repair_from_outcome(task, {"status": "denied"})

    def test_existing_dispatcher_retries_failed_check_once_and_stops_denial(self):
        plan = {
            "phases": [{"id": "p", "tasks": [{
                "id": "patch", "objective": "write value 7", "source_requirements": ["value 7"],
                "reads": ["input.txt"], "writes": ["output.txt"],
                "checks": ["output.txt contains value 7"],
            }]}],
        }
        approved = {"input.txt", "output.txt"}
        task = gsd_waves.translate_plan(plan, approved)[0]
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            (project / "input.txt").write_text("value = 7\n", encoding="utf-8")
            (project / "output.txt").write_text("value = 4\n", encoding="utf-8")
            with patch.object(dispatch, "_deliver", return_value="repaired") as worker, \
                    patch.object(dispatch, "_verify", side_effect=[
                        check_json("failed"), check_json("passed"),
                    ]) as reviewer:
                dispatch._accept(
                    project, task, "initial delivery", None, approved,
                    lambda item, raw: "accepted", [task], set(),
                )
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(reviewer.call_count, 2)
            repair = worker.call_args.args[1]
            self.assertEqual(repair["id"], "patch")
            self.assertEqual(repair["writes"], ["output.txt"])
            self.assertEqual(repair["decisions"], task["decisions"])
            self.assertEqual(
                repair["repair_gaps"][0]["name"],
                "criterion:output.txt contains value 7",
            )

            with patch.object(dispatch, "_deliver") as worker, \
                    patch.object(dispatch, "_verify",
                                 return_value=check_json("denied")) as reviewer:
                with self.assertRaisesRegex(ValueError, "patch"):
                    dispatch._accept(
                        project, task, "initial delivery", None, approved,
                        lambda item, raw: "accepted", [task], set(),
                    )
            self.assertEqual(worker.call_count, 0)
            self.assertEqual(reviewer.call_count, 1)


class GSDRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name).resolve()
        self.plan_path = self.project / "plan.json"
        self.plan_path.write_text(json.dumps(phased_plan()), encoding="utf-8")

    def run_main(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = dispatch.main([
                "--project", str(self.project),
                *extra,
                "--approved", *sorted(APPROVED),
            ])
        return code, out.getvalue(), err.getvalue()

    def test_gsd_plan_translates_and_uses_existing_dispatcher_not_planner(self):
        calls = []

        def native(project, plan, approved, alias, gate, **options):
            calls.append((project, plan, approved, alias, gate, options))
            return {"alpha", "beta", "join"}

        with patch.object(dispatch, "_plan") as planner, \
                patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_dispatch", side_effect=native) as run:
            code, out, err = self.run_main(
                "--gsd-plan", str(self.plan_path), "--gateway-alias", "local",
            )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("accepted: alpha, beta, join", out)
        planner.assert_not_called()
        preflight.assert_called_once_with("local")
        run.assert_called_once()
        project, tasks, approved, alias, gate, options = calls[0]
        self.assertEqual(project, self.project)
        self.assertEqual([task["id"] for task in tasks], ["alpha", "beta", "join"])
        self.assertEqual(approved, APPROVED)
        self.assertEqual(alias, "local")
        self.assertIs(gate, dispatch._gate)
        self.assertEqual(options, {"journal": None, "owner": None})

    def test_gsd_plan_rejects_ambiguous_objective_recovery_and_unsigned_scope(self):
        invalid = [
            ["plan objective", "also plan", "--gsd-plan", str(self.plan_path)],
            ["plan with recover", "--gsd-plan", str(self.plan_path),
             "--recover", str(self.project / "j"), "--assignment", "id", "--owner", "me"],
            ["plan with retry verification", "--gsd-plan", str(self.plan_path),
             "--recover", str(self.project / "j"), "--retry-verification",
             "--assignment", "id", "--owner", "me", "--criterion", "c"],
            ["plan with retry consultation", "--gsd-plan", str(self.plan_path),
             "--recover", str(self.project / "j"), "--retry-consultation",
             "--assignment", "id", "--owner", "me"],
            ["unsigned journal", "--gsd-plan", str(self.plan_path),
             "--journal", str(self.project / "journal")],
        ]
        for label, *extra in invalid:
            with self.subTest(label), patch.object(dispatch, "_dispatch") as run:
                with self.assertRaises(SystemExit) as raised:
                    self.run_main(*extra)
                self.assertEqual(raised.exception.code, 2)
                run.assert_not_called()

        bad_plan = self.project / "bad-plan.json"
        plan = phased_plan()
        plan["phases"][0]["tasks"][0]["writes"] = ["src/unapproved.py"]
        bad_plan.write_text(json.dumps(plan), encoding="utf-8")
        with patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_dispatch") as run:
            code, _out, err = self.run_main("--gsd-plan", str(bad_plan))
        self.assertEqual(code, 2)
        self.assertIn("outside approved scope", err)
        preflight.assert_not_called()
        run.assert_not_called()

    def test_gsd_plan_without_objective_and_missing_plan_never_dispatch(self):
        with patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_dispatch") as run:
            code, out, err = self.run_main("--gsd-plan", str(self.project / "missing.json"))
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err, "dispatch: invalid GSD plan\n")
        preflight.assert_not_called()
        run.assert_not_called()

        with patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_plan") as planner, \
                patch.object(dispatch, "_dispatch") as run:
            code, out, err = self.run_main("   ")
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err, "dispatch: objective must be nonempty\n")
        preflight.assert_not_called()
        planner.assert_not_called()
        run.assert_not_called()

    def test_normal_dispatch_and_unapproved_gsd_paths_stay_explicit(self):
        with patch.object(dispatch, "_plan", return_value=["plan"]) as planner, \
                patch.object(dispatch, "_dispatch", return_value={"done"}) as run, \
                patch.object(dispatch, "_preflight"):
            code, out, _err = self.run_main("normal objective")
        self.assertEqual(code, 0)
        self.assertIn("accepted: done", out)
        planner.assert_called_once()
        self.assertEqual(run.call_args.args[1], ["plan"])

        with patch.object(dispatch, "_dispatch") as run:
            code, _out, err = self.run_main(
                "--gsd-plan", str(self.project / "missing.json"),
            )
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("dispatch:"))
        run.assert_not_called()

    def test_approved_in_memory_phased_plan_uses_normal_dispatch_and_supplied_scope(self):
        calls = []

        def native(project, plan, approved, alias, gate, **options):
            calls.append((project, plan, approved, alias, gate, options))
            return {"alpha", "beta", "join"}

        self.plan_path.unlink()
        approved_plan = {"objective": "normal objective", "plan": phased_plan()}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(dispatch, "_plan") as planner, \
                patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_dispatch") as run, \
                patch.object(gsd_waves, "dispatch_waves", side_effect=native) as wave_run, \
                redirect_stdout(out), redirect_stderr(err):
            code = dispatch.main([
                "normal objective", "--project", str(self.project),
                "--approved", *sorted(APPROVED), "--gateway-alias", "local",
            ], approved_phased_plan=approved_plan)
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertIn("accepted: alpha, beta, join", out.getvalue())
        planner.assert_not_called()
        preflight.assert_called_once_with("local")
        run.assert_not_called()
        wave_run.assert_called_once()
        project, tasks, approved, alias, gate, options = calls[0]
        self.assertEqual(project, self.project)
        self.assertEqual([task["id"] for task in tasks], ["alpha", "beta", "join"])
        self.assertEqual(approved, APPROVED)
        self.assertEqual(alias, "local")
        self.assertIs(gate, dispatch._gate)
        self.assertEqual(options, {})

    def test_approved_in_memory_phased_plan_denies_out_of_scope_and_ambiguity(self):
        denied = {"objective": "normal objective", "plan": phased_plan()}
        denied["plan"]["phases"][0]["tasks"][0]["writes"] = ["src/unapproved.py"]
        with patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_plan") as planner, \
                patch.object(dispatch, "_dispatch") as run:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = dispatch.main([
                    "normal objective", "--project", str(self.project),
                    "--approved", *sorted(APPROVED),
                ], approved_phased_plan=denied)
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertIn("outside approved scope", err.getvalue())
        planner.assert_not_called()
        preflight.assert_not_called()
        run.assert_not_called()

        approved_plan = {"objective": "normal objective", "plan": phased_plan()}
        with patch.object(dispatch, "_dispatch") as run:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    dispatch.main([
                        "--project", str(self.project),
                        "--approved", *sorted(APPROVED),
                        "--gsd-plan", str(self.plan_path),
                    ], approved_phased_plan=approved_plan)
            self.assertEqual(raised.exception.code, 2)
            run.assert_not_called()
        with patch.object(dispatch, "_dispatch") as run:
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = dispatch.main([
                    "different objective", "--project", str(self.project),
                    "--approved", *sorted(APPROVED),
                ], approved_phased_plan=approved_plan)
            self.assertEqual(code, 2)
            self.assertIn("objective does not match", err.getvalue())
            run.assert_not_called()


    def test_orchestrator_entry_validates_approved_objective_and_scope_before_dispatch(self):
        calls = []

        def native(project, tasks, approved, alias, gate, **options):
            calls.append((project, tasks, approved, alias, gate, options))
            return {"alpha", "beta", "join"}

        out, err = io.StringIO(), io.StringIO()
        with patch.object(dispatch, "_plan") as planner, \
                patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_dispatch") as run, \
                patch.object(gsd_waves, "dispatch_waves", side_effect=native) as wave_run, \
                redirect_stdout(out), redirect_stderr(err):
            code = dispatch.orchestrate_approved_plan(
                "normal objective", set(APPROVED), phased_plan(),
                project=self.project, gateway_alias="local",
            )
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertIn("accepted: alpha, beta, join", out.getvalue())
        planner.assert_not_called()
        preflight.assert_called_once_with("local")
        run.assert_not_called()
        wave_run.assert_called_once()
        project, tasks, approved, alias, gate, options = calls[0]
        self.assertEqual(project, self.project)
        self.assertEqual([task["id"] for task in tasks], ["alpha", "beta", "join"])
        self.assertEqual(approved, APPROVED)
        self.assertEqual(alias, "local")
        self.assertIs(gate, dispatch._gate)
        self.assertEqual(options, {})

        widened = phased_plan()
        widened["phases"][0]["tasks"][0]["writes"] = ["src/unapproved.py"]
        mismatched = dict(phased_plan(), objective="a different objective")
        for label, objective, plan, message in (
            ("scope widening", "normal objective", widened, "outside approved scope"),
            ("objective mismatch", "normal objective", mismatched, "objective does not match"),
        ):
            with self.subTest(label), patch.object(dispatch, "_preflight") as preflight, \
                    patch.object(dispatch, "_plan") as planner, \
                    patch.object(dispatch, "_dispatch") as run, \
                    patch.object(gsd_waves, "dispatch_waves") as wave_run:
                with self.assertRaisesRegex(ValueError, message):
                    dispatch.orchestrate_approved_plan(
                        objective, set(APPROVED), plan,
                        project=self.project, gateway_alias="local",
                    )
                planner.assert_not_called()
                preflight.assert_not_called()
                run.assert_not_called()
                wave_run.assert_not_called()


    def test_orchestrator_entry_denies_scope_before_launch_and_repairs_only_failed_sibling(self):
        project = self.project
        (project / "src").mkdir()
        (project / "src/input.txt").write_text("value = 4\n", encoding="utf-8")
        denied_plan = phased_plan()
        denied_plan["phases"][0]["tasks"][0]["writes"] = ["src/unapproved.py"]
        with patch.object(dispatch, "_dispatch") as native, \
                patch.object(gsd_waves, "dispatch_waves") as waves:
            with self.assertRaisesRegex(ValueError, "outside approved scope"):
                dispatch.orchestrate_approved_plan(
                    "normal objective", set(APPROVED), denied_plan,
                    project=project, gateway_alias="local",
                )
        native.assert_not_called()
        waves.assert_not_called()

        verifications = {}

        def verify(_project, item, _criteria, _alias):
            count = verifications.get(item["id"], 0) + 1
            verifications[item["id"]] = count
            if item["id"] == "beta" and count == 1:
                return check_json("failed")
            return check_json("passed")

        delivered = []
        replies = io.StringIO("accepted\naccepted\naccepted\n")
        out = io.StringIO()
        with patch.object(dispatch, "_preflight"), \
                patch.object(dispatch, "_startup_preflight"), \
                patch.dict(os.environ, {"OPENCODE_GSD_SESSION_APPROVAL": "1"}), \
                patch.object(dispatch, "_deliver", side_effect=lambda project, item, alias, approved: delivered.append(item["id"]) or item["id"] + " delivered"), \
                patch.object(dispatch, "_verify", side_effect=verify), \
                patch.object(sys, "stdin", replies), \
                patch.object(sys, "stdout", out):
            accepted = dispatch.orchestrate_approved_plan(
                "normal objective", set(APPROVED), phased_plan(),
                project=project, gateway_alias="local",
            )
        self.assertEqual(accepted, 0)
        self.assertEqual(out.getvalue().count('"type": "gsd_gate"'), 3)
        self.assertEqual(delivered.count("alpha"), 1)
        self.assertEqual(delivered.count("beta"), 2)
        self.assertEqual(delivered[-1], "join")
        self.assertEqual(verifications, {"alpha": 1, "beta": 2, "join": 1})

        failure_verifications = {}
        def fail_beta(_project, item, _criteria, _alias):
            failure_verifications[item["id"]] = failure_verifications.get(item["id"], 0) + 1
            if item["id"] == "beta":
                return check_json("failed")
            return check_json("passed")
        failure_delivered = []
        reply = io.StringIO("accepted\n")
        out2 = io.StringIO()
        with patch.object(dispatch, "_preflight"), \
                patch.object(dispatch, "_startup_preflight"), \
                patch.dict(os.environ, {"OPENCODE_GSD_SESSION_APPROVAL": "1"}), \
                patch.object(dispatch, "_deliver", side_effect=lambda project, item, alias, approved: failure_delivered.append(item["id"]) or item["id"] + " delivered"), \
                patch.object(dispatch, "_verify", side_effect=fail_beta), \
                patch.object(sys, "stdin", reply), \
                patch.object(sys, "stdout", out2):
            code = dispatch.orchestrate_approved_plan(
                "normal objective", set(APPROVED), phased_plan(),
                project=project, gateway_alias="local",
            )
        self.assertEqual(code, 2)
        self.assertEqual(failure_delivered.count("alpha"), 1)
        self.assertEqual(failure_delivered.count("beta"), 2)
        self.assertNotIn("join", failure_delivered)
        self.assertNotIn("join", failure_verifications)
        self.assertEqual(failure_verifications, {"alpha": 1, "beta": 2})

    def test_resume_preserves_delivery_and_rejects_changed_head(self):
        state = self.project / "recovery-state"
        (self.project / "src").mkdir()
        (self.project / "src/input.txt").write_text("fixture")
        settings = dict(project=self.project, state_dir=state, owner="operator",
                        branch="feature/gsd", head="a1b2c3d4e5f6", authorized=True)
        def enter(*args, **kwargs):
            ctx = dispatch._GSD_RECOVERY.get()
            self.assertEqual(dispatch._dispatch_recovery_state(
                ctx, APPROVED, gsd_waves.translate_plan(phased_plan(), APPROVED)), set())
            return ctx["delivery_id"]
        with patch.object(dispatch, "main", side_effect=enter) as runner:
            delivery = dispatch.orchestrate_approved_plan(
                "normal objective", APPROVED, phased_plan(), **settings)
            self.assertIsNone(dispatch._GSD_RECOVERY.get())
            settings["delivery_id"] = delivery
            self.assertEqual(dispatch.orchestrate_approved_plan(
                "normal objective", APPROVED, phased_plan(), **settings), delivery)
            settings["head"] = "0123456789ab"
            with self.assertRaises(dispatch.gsd_recovery.RecoveryConflict):
                dispatch.orchestrate_approved_plan(
                    "normal objective", APPROVED, phased_plan(), **settings)
            self.assertEqual(runner.call_count, 2)

    def test_orchestrator_recovery_requires_explicit_current_authorization(self):
        state = self.project / "recovery-state"
        state.mkdir(mode=0o700)
        with patch.object(dispatch, "_preflight") as preflight, \
                patch.object(dispatch, "_dispatch") as run, \
                patch.object(gsd_waves, "dispatch_waves") as waves:
            with self.assertRaises(PermissionError):
                dispatch.orchestrate_approved_plan(
                    "normal objective", set(APPROVED), phased_plan(),
                    project=self.project, state_dir=state, owner="operator",
                    branch="feature/gsd", head="a1b2c3d4e5f6", authorized=False,
                )
            preflight.assert_not_called()
            run.assert_not_called()
            waves.assert_not_called()

    def test_resume_rejects_changed_plan_before_revalidation(self):
        state = self.project / "recovery-state"
        state.mkdir(mode=0o700)
        store = gsd_recovery.open_project_store(state, self.project, profile="work")
        delivery = store.create_delivery(
            phased_plan(), sorted(APPROVED), owner="operator", authorized=True,
            branch="feature/gsd", head="a1b2c3d4e5f6",
        )
        changed = deepcopy(phased_plan())
        changed["phases"][0]["tasks"][0]["objective"] = "different approved work"
        with patch.object(gsd_recovery.RecoveryStore, "revalidate") as revalidate, \
                patch.object(dispatch, "main") as runner:
            with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "does not match"):
                dispatch.orchestrate_approved_plan(
                    "normal objective", APPROVED, changed, project=self.project,
                    state_dir=state, owner="operator", branch="feature/gsd",
                    head="a1b2c3d4e5f6", authorized=True,
                    delivery_id=delivery["delivery_id"],
                )
            revalidate.assert_not_called()
            runner.assert_not_called()

    def test_resume_rejects_reordered_tasks_before_revalidation(self):
        state = self.project / "recovery-state"
        state.mkdir(mode=0o700)
        store = gsd_recovery.open_project_store(state, self.project, profile="work")
        delivery = store.create_delivery(
            phased_plan(), sorted(APPROVED), owner="operator", authorized=True,
            branch="feature/gsd", head="a1b2c3d4e5f6",
        )
        changed = deepcopy(phased_plan())
        changed["phases"][0]["tasks"].reverse()
        with patch.object(gsd_recovery.RecoveryStore, "revalidate") as revalidate, \
                patch.object(dispatch, "main") as runner:
            with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "tasks do not match"):
                dispatch.orchestrate_approved_plan(
                    "normal objective", APPROVED, changed, project=self.project,
                    state_dir=state, owner="operator", branch="feature/gsd",
                    head="a1b2c3d4e5f6", authorized=True,
                    delivery_id=delivery["delivery_id"],
                )
            revalidate.assert_not_called()
            runner.assert_not_called()

    def test_orchestrator_recovery_rejects_claim_race_after_preflight(self):
        state = self.project / "recovery-state"
        state.mkdir(mode=0o700)
        store = gsd_recovery.open_project_store(state, self.project, profile="work")
        delivery = store.create_delivery(
            phased_plan(), sorted(APPROVED), owner="operator", authorized=True,
            branch="feature/gsd", head="a1b2c3d4e5f6", requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        store.claim_task(delivery_id, "alpha", owner="operator", authorized=True)
        token = dispatch._GSD_RECOVERY.set(dict(
            store=store, owner="operator", delivery_id=delivery_id,
            branch="feature/gsd", head="a1b2c3d4e5f6", profile="work"))
        self.addCleanup(dispatch._GSD_RECOVERY.reset, token)
        plan = gsd_waves.translate_plan(phased_plan(), APPROVED)
        # The initial scan finished before another worker claimed alpha.
        with patch.object(dispatch, "_dispatch_recovery_state", return_value=set()), \
                patch.object(dispatch, "_startup_preflight"), \
                patch.object(dispatch, "_execute", side_effect=AssertionError("duplicate dispatch")):
            with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "already active"):
                dispatch._dispatch(self.project, plan, APPROVED, "local", dispatch._gate)
        saved = store.get_delivery(delivery_id, owner="operator", authorized=True)
        self.assertEqual(next(t["attempt"] for t in saved["tasks"] if t["id"]=="alpha"), 1)

    def test_orchestrator_recovery_refuses_saved_active_task_without_reconciliation(self):
        state = self.project / "recovery-state"
        state.mkdir(mode=0o700)
        store = gsd_recovery.open_project_store(state, self.project, profile="work")
        delivery = store.create_delivery(
            phased_plan(), sorted(APPROVED), owner="operator", authorized=True,
            branch="feature/gsd", head="a1b2c3d4e5f6", requires_review=False,
        )
        delivery_id = delivery["delivery_id"]
        store.claim_task(delivery_id, "alpha", owner="operator", authorized=True)
        with patch.object(dispatch, "_preflight"), \
                patch.object(dispatch, "_deliver") as deliver, \
                patch.object(dispatch, "_accept") as accept:
            with self.assertRaisesRegex(
                gsd_recovery.RecoveryConflict,
                "active task requires explicit reconciliation before resume: alpha",
            ):
                dispatch.orchestrate_approved_plan(
                    "normal objective", set(APPROVED), phased_plan(),
                    project=self.project, state_dir=state, owner="operator",
                    branch="feature/gsd", head="a1b2c3d4e5f6", authorized=True,
                )
        deliver.assert_not_called()
        accept.assert_not_called()
        saved = store.get_delivery(delivery_id, owner="operator", authorized=True)
        alpha = next(row for row in saved["tasks"] if row["id"] == "alpha")
        self.assertEqual((alpha["status"], alpha["attempt"]), ("active", 1))
        self.assertEqual(saved["counts"].duplicate_attempts, 0)

    def test_orchestrator_revalidation_refuses_claim_after_binding_check(self):
        state = self.project / "recovery-state"
        state.mkdir(mode=0o700)
        store = gsd_recovery.open_project_store(state, self.project, profile="work")
        delivery = store.create_delivery(
            phased_plan(), sorted(APPROVED), owner="operator", authorized=True,
            branch="feature/gsd", head="a1b2c3d4e5f6", requires_review=False,
        )
        ident = delivery["delivery_id"]
        original = dispatch._validate_recovery_binding
        claims = []
        def claim_after_binding(*args):
            original(*args)
            claims.append(store.claim_task(ident, "alpha", owner="operator", authorized=True))
        with patch.object(dispatch, "_validate_recovery_binding", side_effect=claim_after_binding), \
                patch.object(dispatch, "main") as runner:
            with self.assertRaisesRegex(gsd_recovery.RecoveryConflict, "active task requires explicit reconciliation"):
                dispatch.orchestrate_approved_plan(
                    "normal objective", APPROVED, phased_plan(), project=self.project,
                    state_dir=state, owner="operator", branch="feature/gsd",
                    head="a1b2c3d4e5f6", authorized=True, delivery_id=ident,
                )
        runner.assert_not_called()
        saved = store.get_delivery(ident, owner="operator", authorized=True)
        alpha = next(task for task in saved["tasks"] if task["id"] == "alpha")
        self.assertEqual((alpha["status"], alpha["claim_token"]), ("active", claims[0]))


class ToolingRegistrationTests(unittest.TestCase):
    def test_tooling_changes_registers_gsd_wave_adapter_and_tests(self):
        from tooling_changes import affects_cli
        for path in (
            "gateway/gsd_waves.py",
            "gateway/test_gsd_waves.py",
            "gateway/opencode/test_gsd_waves_integration.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))
        self.assertFalse(affects_cli("docs/gsd-waves.md"))

    def test_cli_regressions_select_dedicated_native_gsd_wave_scenario(self):
        from contextlib import nullcontext
        import cli_regressions
        binary = Path("/fixture/opencode")
        commands = []
        with patch.object(cli_regressions, "gateway_session",
                          return_value=nullcontext({})), \
                patch.object(cli_regressions.subprocess, "run",
                             side_effect=lambda command, **kwargs: commands.append(command)):
            cli_regressions.run(binary)
        scenario = [
            command for command in commands
            if command[2].name == "test_gsd_waves_integration.py"
        ]
        self.assertEqual(len(scenario), 1)
        command = scenario[0]
        self.assertIn("--binary", command)
        self.assertEqual(command[command.index("--binary") + 1], binary)


if __name__ == "__main__":
    unittest.main()
