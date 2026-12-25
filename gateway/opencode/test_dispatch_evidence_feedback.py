import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatch_evidence
import dispatch


def review_json(criteria, status="passed", omit=None):
    checks = [
        {"index": i, "status": status if i == 0 else "passed",
         "observation": "verified actual result"}
        for i in range(len(criteria))
        if i != omit
    ]
    return json.dumps({"checks": checks})


def passing_review(item, criteria):
    return review_json(criteria)


def accepting_gate(item, raw):
    return "accepted"


class VerifyAssignmentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve()
        self.source = self.project / "input.txt"
        self.output = self.project / "output.txt"
        self.source.write_text("source input")
        self.output.write_text("ready result")
        self.raw = "task-1 completed: output.txt contains the verified ready result."
        self.item = {
            "id": "task-1", "objective": "update output.txt to the ready result",
            "decisions": ["use 7"], "depends_on": [],
            "reads": ["input.txt"],
            "writes": ["output.txt"],
            "prerequisites": [],
            "expected_result": "output.txt must contain the ready result",
            "evidence": ["output.txt previously contained LIMIT = 4"],
            "criteria": ["output.txt exists", "output.txt contains ready result",
                         "output.txt exists"],
        }
        self.criteria = ["output.txt must contain the ready result",
                         "output.txt exists", "output.txt contains ready result"]

    def verify(self, review, gate):
        return dispatch_evidence.verify_assignment(
            self.project, self.item, self.raw, review, gate
        )

    def test_all_checks_and_gate_accept(self):
        seen = []
        gate_calls = []

        def review(item, criteria):
            seen.append(list(criteria))
            return review_json(criteria)

        def gate(item, raw):
            gate_calls.append(raw)
            return "accepted"

        result = self.verify(review, gate)
        self.assertTrue(result.accepted)
        self.assertEqual(seen, [self.criteria])
        self.assertEqual(len(gate_calls), 1)
        rejected = self.verify(passing_review, lambda item, raw: "reject")
        self.assertFalse(rejected.accepted)

    def test_bad_checks_block_before_gate(self):
        for status, omit in (("failed", None), ("passed", 1), ("denied", None)):
            label = "missing" if omit is not None else status
            with self.subTest(check=label):
                gate_calls = []

                def review(item, criteria, status=status, omit=omit):
                    return review_json(criteria, status, omit)

                def gate(item, raw):
                    gate_calls.append(raw)
                    return "accepted"

                result = self.verify(review, gate)
                self.assertFalse(result.accepted)
                self.assertEqual(gate_calls, [])

    def test_stale_review_blocks_and_fresh_retry_succeeds(self):
        def review(item, criteria):
            self.output.write_text("changed during review")
            return review_json(criteria)

        self.assertFalse(self.verify(review, accepting_gate).accepted)
        self.output.write_text("ready result")
        self.assertTrue(self.verify(passing_review, accepting_gate).accepted)

    def test_changed_file_in_gate_blocks_acceptance(self):
        def gate(item, raw):
            self.output.write_text("changed in gate")
            return "accepted"

        self.assertFalse(self.verify(passing_review, gate).accepted)


    def test_repair_then_reverify_before_operator(self):
        with patch.object(dispatch, "_deliver", return_value="repaired") as worker, patch.object(
            dispatch, "_verify", side_effect=[review_json(self.criteria, "failed"), review_json(self.criteria)]
        ) as reviewer:
            dispatch._accept(self.project, self.item, self.raw, None,
                             {"input.txt","output.txt"}, accepting_gate, [self.item], set())
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(reviewer.call_count, 2)
            repair = worker.call_args.args[1]
            self.assertEqual(repair["decisions"], ["use 7"])
            self.assertEqual(repair["writes"], self.item["writes"])
            self.assertEqual(repair["repair_gaps"][0]["name"], "criterion:" + self.criteria[0])

    def test_incomplete_and_contradictory_reports(self):
        for report in ({"checks":[{"index":0,"status":"passed","observation":" "}]},
                       {"checks":[{"index":0,"status":"passed","observation":"observed"}]*2}):
            with self.assertRaises(ValueError):
                self.verify(lambda *_: json.dumps(report), accepting_gate)

if __name__ == "__main__":
    unittest.main()
