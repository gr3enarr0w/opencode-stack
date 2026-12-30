"""Privacy-safe regressions for delegation and repeated-exploration diagnosis."""

import hashlib
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import delegation_progress


PARENT_ID = "ses_privacy_parent_7f3a"
CHILD_ID = "ses_privacy_child_9b2c"


def event(kind, *, session=PARENT_ID, part=None, timestamp=1000, parent=None):
    body = {
        "type": kind,
        "timestamp": timestamp,
        "sessionID": session,
        "part": {
            "id": "prt_private_1",
            "sessionID": session,
            "messageID": "msg_private_1",
            **(part or {}),
        },
    }
    if parent is not None:
        body["parentID"] = parent
    return body


def text(value, *, session=PARENT_ID, timestamp=1000, parent=None, **extra):
    return event(
        "text",
        session=session,
        timestamp=timestamp,
        parent=parent,
        part={"type": "text", "text": value, "time": {"start": 1000, "end": 1000}, **extra},
    )


def tool(name, tool_input=None, *, session=PARENT_ID, status="completed", error=None,
         timestamp=1100, parent=None, call_id="call_private_1", output=None):
    state = {"status": status, "time": {"start": 1100, "end": 1100}}
    if tool_input is not None:
        state["input"] = tool_input
    if error is not None:
        state["error"] = error
    if output is not None:
        state["output"] = output
    return event(
        "tool_use",
        session=session,
        timestamp=timestamp,
        parent=parent,
        part={"type": "tool", "callID": call_id, "tool": name, "state": state},
    )


class DelegationProgressFeedbackTest(unittest.TestCase):
    def assert_private(self, report, *sentinels):
        raw = json.dumps(report, sort_keys=True)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, raw)

    def test_unavailable_requires_an_observed_signal(self):
        for value in ("Delegation unavailable.", "DECISION direct unavailable 0"):
            with self.subTest(value=value):
                report = delegation_progress.analyze([text(value)])
                delegation = report["delegation"]
                self.assertEqual(delegation["status"], "unavailable")
                self.assertTrue(delegation["unavailable_observed"])
                self.assertEqual(delegation["attempted"], 0)
                self.assertEqual(delegation["actor"], "none")
                self.assertEqual(delegation["children"], [])
                self.assertEqual(len(delegation["parent"]), 64)
                self.assert_private(report, PARENT_ID, value)
        report = delegation_progress.analyze([
            text("DECISION direct unavailable 0"),
            text("DECISION delegate single 1"),
        ])
        self.assertEqual(report["delegation"]["status"], "unused")
        self.assertFalse(report["delegation"]["unavailable_observed"])
        report = delegation_progress.analyze([text("DECISION direct unavailable 01")])
        self.assertEqual(report["delegation"]["status"], "unused")
        self.assertTrue(report["malformed"])

    def test_available_but_unused_delegation_is_distinct_from_unavailable(self):
        report = delegation_progress.analyze([
            tool("read", {"path": "SENTINEL_PATH"}, call_id="call_read"),
            tool("glob", {"pattern": "SENTINEL_GLOB"}, call_id="call_glob"),
        ])
        delegation = report["delegation"]
        self.assertEqual(delegation["status"], "unused")
        self.assertFalse(delegation["unavailable_observed"])
        self.assertEqual(delegation["attempted"], 0)
        self.assertEqual(delegation["actor"], "none")
        self.assertEqual(delegation["children"], [])
        self.assertEqual(report["progress"]["state"], "progress")
        self.assertEqual(report["progress"]["exploration_calls"], 2)
        self.assertEqual(report["progress"]["distinct_exploration"], 2)
        self.assertEqual(report["progress"]["repeated_exploration"], 0)
        self.assert_private(report, PARENT_ID, "SENTINEL_PATH", "SENTINEL_GLOB")

    def test_denied_attempt_is_not_completed_or_unused(self):
        cases = (
            ("error", "permission.rejected"),
            ("error", {"name": "PermissionDeniedError", "code": "permission.rejected",
                       "data": "SENTINEL_ERROR"}),
            ("denied", None),
            ("rejected", None),
        )
        for call_status, error in cases:
            with self.subTest(call_status=call_status, error=error):
                report = delegation_progress.analyze([
                    tool(
                        "subagent",
                        {
                            "agent": "SENTINEL_AGENT",
                            "description": "SENTINEL_DESCRIPTION",
                            "prompt": "SENTINEL_PROMPT",
                            "sessionID": CHILD_ID,
                        },
                        status=call_status,
                        error=error,
                        call_id="call_subagent",
                        output="SENTINEL_OUTPUT",
                    ),
                ])
                delegation = report["delegation"]
                self.assertEqual(delegation["status"], "denied")
                self.assertEqual(delegation["attempted"], 1)
                self.assertEqual(delegation["denied"], 1)
                self.assertEqual(delegation["completed"], 0)
                self.assertEqual(delegation["actor"], "parent")
                self.assertEqual(len(delegation["parent"]), 64)
                self.assertEqual(len(delegation["children"]), 1)
                self.assertNotEqual(delegation["parent"], delegation["children"][0])
                self.assert_not_authorized(report)
                self.assert_private(
                    report, PARENT_ID, CHILD_ID, "SENTINEL_AGENT",
                    "SENTINEL_DESCRIPTION", "SENTINEL_PROMPT", "SENTINEL_OUTPUT",
                    "SENTINEL_ERROR",
                )

    def assert_not_authorized(self, report):
        raw = json.dumps(report, sort_keys=True)
        self.assertNotIn("authorized", raw)
        self.assertNotIn("allow_execution", raw)

    def test_completed_dispatch_records_opaque_identities_checks_and_edits(self):
        events = [
            text("Pending", timestamp=900),
            tool("read", {"path": "SENTINEL_RESOURCE_PATH"}, call_id="call_parent_read"),
            tool(
                "subagent",
                {
                    "agent": "SENTINEL_AGENT",
                    "description": "SENTINEL_DESCRIPTION",
                    "prompt": "SENTINEL_PROMPT",
                    "sessionID": CHILD_ID,
                },
                call_id="call_subagent",
                output="SENTINEL_OUTPUT",
            ),
            tool(
                "edit",
                {
                    "path": "SENTINEL_RESOURCE_PATH",
                    "oldString": "SENTINEL_OLD",
                    "newString": "SENTINEL_NEW",
                },
                session=CHILD_ID,
                parent=PARENT_ID,
                call_id="call_child_edit",
            ),
            tool(
                "shell",
                {"command": "python3 -m unittest SENTINEL_TEST_PATH"},
                session=CHILD_ID,
                parent=PARENT_ID,
                call_id="call_child_check",
            ),
            tool(
                "read",
                {"path": "SENTINEL_CHILD_PATH"},
                session=CHILD_ID,
                parent=PARENT_ID,
                call_id="call_child_read",
            ),
        ]
        before = json.loads(json.dumps(events))
        report = delegation_progress.diagnose(events)
        self.assertEqual(events, before)
        delegation = report["delegation"]
        self.assertEqual(delegation["status"], "completed")
        self.assertEqual(delegation["attempted"], 1)
        self.assertEqual(delegation["completed"], 1)
        self.assertEqual(delegation["denied"], 0)
        self.assertEqual(delegation["actor"], "parent")
        self.assertEqual(len(delegation["parent"]), 64)
        self.assertEqual(len(delegation["children"]), 1)
        self.assertEqual(len(delegation["children"][0]), 64)
        self.assertEqual(report["progress"]["state"], "progress")
        self.assertIsNone(report["progress"]["blocker"])
        self.assertEqual(report["progress"]["exploration_calls"], 1)
        self.assertEqual(report["progress"]["distinct_exploration"], 1)
        self.assertEqual(report["progress"]["edits"], 0)
        self.assertEqual(report["progress"]["checks"], 0)
        self.assertEqual(report["progress"]["delegation_completed"], 1)
        roles = {row["role"]: row for row in report["sessions"]}
        self.assertEqual(set(roles), {"parent", "child"})
        self.assertEqual((roles["parent"]["edits"], roles["parent"]["checks"]), (0, 0))
        self.assertEqual((roles["child"]["edits"], roles["child"]["checks"]), (1, 1))
        self.assertEqual(roles["child"]["exploration_calls"], 1)
        self.assert_not_authorized(report)
        self.assert_private(
            report, PARENT_ID, CHILD_ID, "SENTINEL_AGENT", "SENTINEL_DESCRIPTION",
            "SENTINEL_PROMPT", "SENTINEL_OUTPUT", "SENTINEL_RESOURCE_PATH",
            "SENTINEL_CHILD_PATH", "SENTINEL_TEST_PATH", "SENTINEL_OLD",
            "SENTINEL_NEW", "Pending",
        )

    def test_nested_metadata_session_ids_are_hashed_completed_children(self):
        children = ("ses_live_child_one_4d19", "ses_live_child_two_8e27")
        events = []
        for index, child in enumerate(children):
            item = tool(
                "subagent",
                {
                    "agent": "SENTINEL_AGENT",
                    "description": "SENTINEL_DESCRIPTION",
                    "prompt": "SENTINEL_PROMPT",
                },
                call_id=f"call_subagent_{index}",
                output='{"sessionID":"SENTINEL_OUTPUT_SESSION"}',
            )
            item["part"]["state"]["metadata"] = {
                "metadata": {
                    "sessionID": child,
                    "otherSessionID": "SENTINEL_OTHER_SESSION",
                    "title": "SENTINEL_METADATA_TITLE",
                },
                "sessionID": "SENTINEL_OUTER_METADATA_SESSION",
            }
            events.append(item)
        report = delegation_progress.analyze_jsonl(
            "\n".join(json.dumps(item) for item in events) + "\n"
        )
        delegation = report["delegation"]
        self.assertEqual(delegation["status"], "completed")
        self.assertEqual(delegation["attempted"], 2)
        self.assertEqual(delegation["completed"], 2)
        self.assertEqual(delegation["actor"], "parent")
        self.assertEqual(
            delegation["children"],
            sorted(
                hashlib.sha256(f"session:{child}".encode("utf-8")).hexdigest()
                for child in children
            ),
        )
        self.assertNotIn(delegation["parent"], delegation["children"])
        self.assertEqual(report["progress"]["delegation_completed"], 2)
        self.assertFalse(report["malformed"])
        self.assert_private(
            report, PARENT_ID, *children, "SENTINEL_AGENT",
            "SENTINEL_DESCRIPTION", "SENTINEL_PROMPT",
            "SENTINEL_OUTPUT_SESSION", "SENTINEL_OUTER_METADATA_SESSION",
            "SENTINEL_OTHER_SESSION", "SENTINEL_METADATA_TITLE",
        )

    def test_recovery_does_not_hide_rejected_dispatches(self):
        errors = [
            tool("subagent", {"description": "Fix add"}, call_id=f"bad_{i}",
                 status="error", error="Worker scope: invalid description")
            for i in range(2)
        ]
        successes = [
            tool("subagent", {"description": f"EDIT file{i}.py"}, call_id=f"ok_{i}")
            for i in range(4)
        ]
        for events in (errors + successes, successes + errors):
            delegation = delegation_progress.analyze(events)["delegation"]
            self.assertEqual(delegation["attempted"], 6)
            self.assertEqual(delegation["failed"], 2)
            self.assertEqual(delegation["completed"], 4)
            self.assertEqual(delegation["status"], "failed")
        for status in ("denied", "pending", "unknown"):
            with self.subTest(status=status):
                other = tool("subagent", {}, call_id="other", status=status)
                result = delegation_progress.analyze([other, *successes])
                self.assertNotEqual(result["delegation"]["status"], "completed")

    def test_resume_distinguishes_same_request_from_additional_checks(self):
        tester = "ses_private_tester_5d4f"
        initial_check = "SENTINEL_RUN_EXISTING_CHECK"
        additional_check = "SENTINEL_RUN_ADDITIONAL_CHECK"

        def dispatch(agent, prompt, child, index, *, resume=False):
            args = {"agent": agent, "prompt": prompt, "description": "SENTINEL_DESCRIPTION"}
            if resume:
                args["sessionID"] = child
            item = tool("subagent", args, call_id=f"private_dispatch_{index}",
                        timestamp=1100 + index, output="SENTINEL_TOOL_RESULT")
            item["part"]["state"]["metadata"] = {"metadata": {"sessionID": child}}
            return item

        events = [
            dispatch("stack-developer", "SENTINEL_IMPLEMENTATION", CHILD_ID, 1),
            dispatch("stack-tester", initial_check, tester, 2),
            dispatch("stack-tester", initial_check, tester, 3, resume=True),
            dispatch("stack-tester", additional_check, tester, 4, resume=True),
            tool("shell", {"command": additional_check}, session=tester,
                 parent=PARENT_ID, call_id="private_check", timestamp=1105),
        ]
        report = delegation_progress.analyze(events)
        delegation = report["delegation"]
        tester_ref = hashlib.sha256(f"session:{tester}".encode()).hexdigest()
        self.assertEqual(len(delegation["children"]), 2)
        self.assertEqual(delegation["completed"], 4)
        self.assertEqual(delegation.get("resume_requests"), [
            {"child": tester_ref, "comparison": "same_request", "outcome": "completed"},
            {"child": tester_ref, "comparison": "changed_request", "outcome": "completed"},
        ])
        tester_report = next(row for row in report["sessions"] if row["identity"] == tester_ref)
        self.assertEqual(tester_report["checks"], 1)
        self.assertIsNone(report["progress"]["blocker"])
        self.assert_not_authorized(report)
        self.assert_private(
            report, PARENT_ID, CHILD_ID, tester, initial_check, additional_check,
            "SENTINEL_IMPLEMENTATION", "SENTINEL_DESCRIPTION", "SENTINEL_TOOL_RESULT",
            "private_dispatch_", "private_check",
        )

    def test_resume_without_prior_request_is_unknown_and_keeps_denial(self):
        report = delegation_progress.analyze([
            tool("subagent", {"agent": "stack-tester", "sessionID": CHILD_ID,
                              "prompt": "SENTINEL_CHECK"},
                 status="denied", error="SENTINEL_DENIAL"),
        ])
        delegation = report["delegation"]
        self.assertEqual(delegation["status"], "denied")
        self.assertEqual(delegation["completed"], 0)
        self.assertEqual(delegation.get("resume_requests"), [
            {"child": hashlib.sha256(f"session:{CHILD_ID}".encode()).hexdigest(),
             "comparison": "unknown", "outcome": "denied"},
        ])
        self.assert_private(report, PARENT_ID, CHILD_ID, "SENTINEL_CHECK", "SENTINEL_DENIAL")

    def test_metadata_lookup_ignores_root_and_unrelated_values(self):
        item = tool(
            "subagent",
            {"agent": "SENTINEL_AGENT", "prompt": "SENTINEL_PROMPT"},
            call_id="call_subagent_root",
            output='{"sessionID":"SENTINEL_OUTPUT_SESSION"}',
        )
        item["part"]["state"]["metadata"] = {
            "metadata": {
                "sessionID": PARENT_ID,
                "parentSessionID": PARENT_ID,
                "nested": {"sessionID": "SENTINEL_NESTED_SESSION"},
            },
            "output": "SENTINEL_METADATA_OUTPUT",
        }
        report = delegation_progress.analyze([item])
        self.assertEqual(report["delegation"]["status"], "completed")
        self.assertEqual(report["delegation"]["completed"], 1)
        self.assertEqual(report["delegation"]["actor"], "parent")
        self.assertEqual(report["delegation"]["children"], [])
        self.assert_private(
            report, PARENT_ID, "SENTINEL_AGENT", "SENTINEL_PROMPT",
            "SENTINEL_OUTPUT_SESSION", "SENTINEL_NESTED_SESSION",
            "SENTINEL_METADATA_OUTPUT",
        )

    def test_external_children_do_not_count_as_autonomous_delegation(self):
        report = delegation_progress.analyze([
            text("Working", session=PARENT_ID),
            tool(
                "edit",
                {"path": "SENTINEL_CHILD_EDIT", "oldString": "SENTINEL_OLD",
                 "newString": "SENTINEL_NEW"},
                session=CHILD_ID,
                parent=PARENT_ID,
                call_id="call_child_edit",
            ),
        ])
        delegation = report["delegation"]
        self.assertEqual(delegation["status"], "unused")
        self.assertEqual(delegation["actor"], "external")
        self.assertEqual(delegation["attempted"], 0)
        self.assertEqual(delegation["completed"], 0)
        self.assertEqual(len(delegation["children"]), 1)
        self.assertNotEqual(delegation["parent"], delegation["children"][0])
        roles = {row["role"]: row for row in report["sessions"]}
        self.assertEqual(roles["parent"]["edits"], 0)
        self.assertEqual(roles["child"]["edits"], 1)
        self.assertEqual(roles["child"]["state"], "progress")
        self.assert_private(
            report, PARENT_ID, CHILD_ID, "SENTINEL_CHILD_EDIT",
            "SENTINEL_OLD", "SENTINEL_NEW",
        )

    def test_repeated_exploration_without_progress_reports_blocker(self):
        for name, payload in (
            ("read", {"path": "SENTINEL_REPEAT_PATH"}),
            ("grep", {"pattern": "SENTINEL_REPEAT_GREP"}),
            ("glob", {"pattern": "SENTINEL_REPEAT_GLOB"}),
        ):
            with self.subTest(tool=name):
                report = delegation_progress.analyze([
                    tool(name, payload, call_id="call_one"),
                    tool(name, payload, call_id="call_two", timestamp=1200),
                ])
                progress = report["progress"]
                self.assertEqual(progress["state"], "repeated_exploration")
                self.assertEqual(progress["blocker"], "repeated_exploration")
                self.assertEqual(progress["exploration_calls"], 2)
                self.assertEqual(progress["distinct_exploration"], 1)
                self.assertEqual(progress["repeated_exploration"], 1)
                self.assertEqual(progress["edits"], 0)
                self.assertEqual(progress["checks"], 0)
                self.assertEqual(report["delegation"]["status"], "unused")
                self.assert_private(
                    report, PARENT_ID, "call_one", "call_two", *payload.values()
                )

    def test_distinct_exploration_and_real_progress_are_not_stuck(self):
        cases = (
            (
                "distinct",
                [
                    tool("read", {"path": "ONE"}, call_id="call_one"),
                    tool("glob", {"pattern": "TWO"}, call_id="call_two"),
                ],
                {"state": "progress", "repeated_exploration": 0, "edits": 0, "checks": 0},
            ),
            (
                "repeated_then_edit",
                [
                    tool("read", {"path": "ONE"}, call_id="call_one"),
                    tool("read", {"path": "ONE"}, call_id="call_two"),
                    tool("edit", {"path": "ONE", "oldString": "a", "newString": "b"},
                         call_id="call_edit"),
                ],
                {"state": "progress", "blocker": None, "repeated_exploration": 1,
                 "edits": 1, "checks": 0},
            ),
            (
                "edit_between_same_read",
                [
                    tool("read", {"path": "ONE"}, call_id="call_one"),
                    tool("edit", {"path": "ONE", "oldString": "a", "newString": "b"},
                         call_id="call_edit"),
                    tool("read", {"path": "ONE"}, call_id="call_two"),
                ],
                {"state": "progress", "blocker": None, "repeated_exploration": 0,
                 "edits": 1, "checks": 0},
            ),
            (
                "check_between_same_read",
                [
                    tool("read", {"path": "ONE"}, call_id="call_one"),
                    tool("shell", {"command": "python3 -m unittest test_one.py"},
                         call_id="call_check"),
                    tool("read", {"path": "ONE"}, call_id="call_two"),
                ],
                {"state": "progress", "blocker": None, "repeated_exploration": 0,
                 "edits": 0, "checks": 1},
            ),
            (
                "repeated_then_check",
                [
                    tool("read", {"path": "ONE"}, call_id="call_one"),
                    tool("read", {"path": "ONE"}, call_id="call_two"),
                    tool("shell", {"command": "python3 -m unittest test_one.py"},
                         call_id="call_check"),
                ],
                {"state": "progress", "blocker": None, "repeated_exploration": 1,
                 "edits": 0, "checks": 1},
            ),
        )
        for label, events, expected in cases:
            with self.subTest(case=label):
                report = delegation_progress.analyze(events)
                for key, value in expected.items():
                    self.assertEqual(report["progress"][key], value, (label, key))
                self.assert_private(report, "ONE", "TWO", "test_one.py")

    def test_other_subagent_outcomes_are_not_guessed(self):
        cases = (
            ("error", "SENTINEL_FAILURE", "failed", "failed"),
            ("running", None, "pending", "pending"),
            (None, None, "unknown", "unknown"),
        )
        for call_status, error, expected, count_key in cases:
            with self.subTest(call_status=call_status):
                report = delegation_progress.analyze([
                    tool(
                        "subagent",
                        {"agent": "SENTINEL_AGENT", "prompt": "SENTINEL_PROMPT"},
                        status=call_status,
                        error=error,
                        call_id="call_subagent",
                    ),
                ])
                delegation = report["delegation"]
                self.assertEqual(delegation["status"], expected)
                self.assertEqual(delegation[count_key], 1)
                self.assertEqual(delegation["completed"], 0)
                self.assert_private(
                    report, PARENT_ID, "SENTINEL_AGENT", "SENTINEL_PROMPT",
                    "SENTINEL_FAILURE",
                )

    def test_malformed_jsonl_and_private_fields_never_leak(self):
        lines = [
            json.dumps(tool("read", {"path": "SENTINEL_PATH"}, call_id="call_one")),
            '{"type":"text","text":"SENTINEL_MALFORMED',
            json.dumps(["SENTINEL_ARRAY"]),
            json.dumps(text("SENTINEL_FREE_TEXT plus details")),
            json.dumps(tool(
                "subagent",
                {
                    "agent": "SENTINEL_AGENT",
                    "description": "SENTINEL_DESCRIPTION",
                    "prompt": "SENTINEL_PROMPT",
                },
                call_id="call_subagent",
                output="SENTINEL_OUTPUT",
            )),
            json.dumps(tool(
                "edit",
                {"path": "SENTINEL_EDIT_PATH", "oldString": "SENTINEL_OLD",
                 "newString": "SENTINEL_NEW"},
                status="error",
                error="SENTINEL_ERROR",
                call_id="call_edit",
            )),
        ]
        payload = "\n".join(lines) + "\n"
        report = delegation_progress.analyze_jsonl(payload)
        self.assertTrue(report["redacted"])
        self.assertTrue(report["malformed"])
        self.assertEqual(report["delegation"]["status"], "completed")
        self.assertEqual(report["delegation"]["attempted"], 1)
        self.assertEqual(report["delegation"]["completed"], 1)
        self.assert_private(
            report, PARENT_ID, "SENTINEL_PATH", "SENTINEL_MALFORMED",
            "SENTINEL_ARRAY", "SENTINEL_FREE_TEXT", "SENTINEL_AGENT",
            "SENTINEL_DESCRIPTION", "SENTINEL_PROMPT", "SENTINEL_OUTPUT",
            "SENTINEL_EDIT_PATH", "SENTINEL_OLD", "SENTINEL_NEW",
            "SENTINEL_ERROR",
        )
        self.assertEqual(
            delegation_progress.diagnose_jsonl(("").encode())["delegation"]["status"],
            "unused",
        )

    def test_empty_trace_is_unused_idle_and_anonymous(self):
        report = delegation_progress.analyze([])
        self.assertEqual(report["version"], 1)
        self.assertTrue(report["redacted"])
        self.assertFalse(report["malformed"])
        self.assertEqual(report["delegation"]["status"], "unused")
        self.assertIsNone(report["delegation"]["parent"])
        self.assertEqual(report["delegation"]["children"], [])
        self.assertEqual(report["delegation"]["actor"], "none")
        self.assertEqual(report["progress"]["state"], "idle")
        self.assertIsNone(report["progress"]["blocker"])
        self.assertEqual(report["sessions"], [])


if __name__ == "__main__":
    unittest.main()
