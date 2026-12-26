"""Dedicated tier regressions for default medium, bounded input and over-escalation."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import unittest

from assignment_cases import MATCHED
from assignment_classifier import assignment
from assignment_rubric import CRITERIA, INSTRUCTIONS, RESUME, question
from auto_holdout import CASES, EDIT, TRACE
from replay_assignments import evaluate
from replay_auto import grade, replay


class AssignmentTierRegressionTests(unittest.TestCase):
    def test_rubric_keeps_default_medium_and_bounded_scope_guidance(self):
        self.assertIn("Prefer MEDIUM when unsure", INSTRUCTIONS)
        self.assertIn("Default if unclear", CRITERIA["MEDIUM"])
        for phrase in ("Long prompts", "tool use", "file count", "first failure",
                       "parent design difficulty"):
            self.assertIn(phrase, INSTRUCTIONS)

        four = question(False)
        five = question(True)
        self.assertEqual(four["type"], "choice")
        self.assertEqual(four["instructions"], INSTRUCTIONS)
        self.assertEqual(four["criteria"], CRITERIA)
        self.assertEqual(set(four["criteria"]),
                         {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"})
        self.assertEqual(five["criteria"], dict(CRITERIA, RESUME=RESUME))

    def test_assignment_bounds_only_above_limit_and_keeps_both_instruction_edges(self):
        exact = "x" * 2400
        self.assertEqual(assignment({"content": exact}), exact)

        over = "a" * 1198 + "b" * 10 + "c" * 1198
        self.assertEqual(len(over), 2406)
        self.assertEqual(assignment({"content": over}),
                         over[:1198] + "\n…\n" + over[-1198:])

        first = "Fix only the CSV header spelling."
        last = "Leave the traceback unchanged."
        pasted = "Traceback (most recent call last):\n" + "frame\n" * 1000
        content = first + "\n" + pasted + last
        bounded = assignment({"content": content})
        self.assertLessEqual(len(bounded), 2400)
        self.assertTrue(bounded.startswith(first))
        self.assertTrue(bounded.endswith(last))
        self.assertIn("\n…\n", bounded)

    def test_long_diagnostic_payload_collapses_repeated_frames_before_bounding(self):
        content = EDIT + "\nTraceback (most recent call last):\n" + TRACE
        state = assignment({"content": content})
        self.assertTrue(state.startswith(EDIT))
        self.assertTrue(state.endswith("AssertionError: utc_date != date"))
        self.assertIn("\n…\n", state)
        self.assertEqual(state.count('File "exports.py"'), 1)
        self.assertLess(len(state), 1000)

    def test_grade_marks_any_higher_tier_as_over_and_complex_shortfall_as_missed(self):
        for expected, tier in (
            ("SIMPLE", "MEDIUM"),
            ("SIMPLE", "COMPLEX"),
            ("SIMPLE", "REASONING"),
            ("MEDIUM", "COMPLEX"),
            ("MEDIUM", "REASONING"),
            ("COMPLEX", "REASONING"),
        ):
            with self.subTest(expected=expected, tier=tier):
                self.assertEqual(grade(expected, tier), "over")
        self.assertEqual(grade("COMPLEX", "SIMPLE"), "missed_escalation")
        self.assertEqual(grade("REASONING", "COMPLEX"), "missed_escalation")

    def test_matched_panel_blanket_medium_over_routes_routine_and_misses_hard(self):
        report = evaluate(MATCHED, lambda prompt, resume: "MEDIUM", False)
        self.assertEqual((report["matches"], report["total"]), (1, 4))
        self.assertEqual(
            [(row["id"], row["expected"], row["raw"], row["grade"]) for row in report["rows"]],
            [
                ("header", "SIMPLE", "MEDIUM", "over"),
                ("trace", "SIMPLE", "MEDIUM", "over"),
                ("column", "MEDIUM", "MEDIUM", "match"),
                ("review", "COMPLEX", "MEDIUM", "missed_escalation"),
            ],
        )

    def test_replay_default_medium_policy_for_abstain_and_low_confidence(self):
        by_prompt = {case.prompt: case.id for case in CASES}
        criteria = dict.fromkeys(("SIMPLE", "MEDIUM", "COMPLEX", "REASONING"), "fixture")
        native = {"state": "", "questions": {"tier": {
            "type": "choice", "instructions": "fixture", "criteria": criteria}}}
        requests = {case.id: dict(native, state=case.prompt) for case in CASES}

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case_id = by_prompt[body["state"]]
                if case_id == "check":
                    self.send_error(503)
                    return
                if case_id in ("header", "trace"):
                    answer = {"choice": "COMPLEX", "low_confidence": True}
                elif case_id == "repair":
                    answer = {"abstain": True}
                else:
                    answer = {"choice": "MEDIUM"}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"answers": {"tier": answer}}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                result = replay(
                    f"http://127.0.0.1:{server.server_port}", "fixture", requests, "native")
            finally:
                server.shutdown()
        rows = {row["id"]: row for row in result["rows"]}
        for case_id in ("header", "trace"):
            row = rows[case_id]
            self.assertEqual(
                (row["expected"], row["raw"], row["low_confidence"], row["effective"],
                 row["cause"], row["raw_grade"], row["effective_grade"]),
                ("SIMPLE", "COMPLEX", True, "MEDIUM", "uncertain", "over", "over"),
            )
        self.assertEqual(
            tuple(rows["repair"].get(key) for key in (
                "expected", "raw", "low_confidence", "effective",
                "cause", "raw_grade", "effective_grade")),
            ("MEDIUM", None, None, "MEDIUM", "abstain", "unknown", "match"),
        )
        self.assertEqual(
            tuple(rows["check"].get(key) for key in (
                "error", "effective", "cause", "effective_grade")),
            ("HTTPError", None, "default_model_fallback", "unknown"),
        )
        self.assertEqual(result["summary"]["raw"]["repeated_over"], ["deliver"])
        self.assertEqual(result["summary"]["effective"]["outage_ids"], ["check"])
        self.assertEqual(result["summary"]["raw"]["causes"]["uncertain"], 2)
        self.assertEqual(result["summary"]["effective"]["causes"]["abstain"], 1)
        self.assertEqual(
            (rows["review"]["raw"], rows["review"]["raw_grade"],
             rows["review"]["effective_grade"]),
            ("MEDIUM", "missed_escalation", "missed_escalation"),
        )
