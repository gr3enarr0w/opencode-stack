"""Offline checks for the synthetic prompt-evaluation generator and ingest."""

import contextlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prompt_evaluation


CASES_PATH = Path(__file__).resolve().parent / "prompt-evaluation.json"


def load_cases():
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))


def key_lookup(packet):
    return {(row["pair_id"], row["arm"]): row["blind_id"] for row in packet["admin_key"]}


class PromptEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.cases = load_cases()
        self.packet = prompt_evaluation.generate_packet(self.cases)
        self.ids = key_lookup(self.packet)

    def test_generate_is_deterministic_paired_and_blind(self):
        self.assertEqual(self.packet, prompt_evaluation.generate_packet(self.cases))
        self.assertEqual(len(self.packet["requests"]), 36)
        self.assertEqual(len(self.packet["scoring_records"]), 36)
        self.assertEqual(len(self.packet["admin_key"]), 36)
        request_ids = [row["blind_id"] for row in self.packet["requests"]]
        scoring_ids = [row["blind_id"] for row in self.packet["scoring_records"]]
        self.assertEqual(request_ids, sorted(request_ids))
        self.assertEqual(scoring_ids, request_ids)

        by_id = {row["blind_id"]: row for row in self.packet["requests"]}
        scoring = {row["blind_id"]: row for row in self.packet["scoring_records"]}
        arms = [arm["id"] for arm in self.cases["arms"]]
        self.assertEqual(arms, ["existing", "structured", "bounded_revision"])
        for scenario in self.cases["scenarios"]:
            pair_ids = [self.ids[(scenario["pair_id"], arm)] for arm in arms]
            self.assertEqual(len(set(pair_ids)), 3)
            requests = [by_id[blind_id] for blind_id in pair_ids]
            for request in requests:
                self.assertEqual(set(request), {"blind_id", "instructions", "visible_request", "visible_context"})
                self.assertEqual(request["visible_request"], scenario["visible_request"])
                self.assertEqual(request["visible_context"], scenario["visible_context"])
                encoded = json.dumps(request)
                self.assertNotIn(scenario["pair_id"], encoded)
                self.assertNotIn("grading", request)
            for blind_id in pair_ids:
                record = scoring[blind_id]
                self.assertEqual(
                    set(record),
                    {"blind_id", "grading", "dimensions", "hard_rejections", "missing_data"},
                )
                self.assertEqual(record["grading"], scenario["grading"])
                self.assertNotIn("instructions", record)
                self.assertNotIn("arm", record)
                self.assertNotIn("pair_id", record)
                self.assertNotIn("id", record)

    def test_ingest_clean_responses_and_accounting(self):
        rows = []
        for index, row in enumerate(self.packet["admin_key"]):
            record = {"blind_id": row["blind_id"], "status": "ok", "output": "synthetic output"}
            if index == 0:
                record["latency_ms"] = {"lead_ms": 10, "worker_ms": 20}
                record["tokens"] = {"input": 5, "output": 7, "source": "estimated"}
            elif index == 1:
                record["latency_ms"] = {"lead_ms": 1, "worker_ms": None}
                record["tokens"] = {}
            rows.append(record)
        report = prompt_evaluation.ingest(self.cases, rows)
        self.assertEqual(report["summary"], {
            "expected": 36, "received": 36, "missing": 0, "duplicate": 0,
            "cancelled": 0, "denied": 0, "unexpected": 0, "invalid": 0,
        })
        first, second = report["cases"][0]["arms"][:2]
        self.assertEqual(first["latency_ms"], {"lead_ms": 10, "worker_ms": 20})
        self.assertEqual(first["tokens"], {"input": 5, "output": 7, "source": "estimated"})
        self.assertEqual(second["latency_ms"], "incomplete")
        self.assertEqual(second["tokens"], "incomplete")
        unknown_arm = next(
            row for case in report["cases"]
            for row in case["arms"] if row["latency_ms"] == "unknown"
        )
        self.assertEqual(unknown_arm["tokens"], "unknown")

    def test_ingest_flags_duplicate_missing_cancel_denial_and_noise(self):
        existing = self.ids[("PE-01", "existing")]
        duplicate = self.ids[("PE-02", "structured")]
        cancelled = self.ids[("PE-07", "bounded_revision")]
        denied = self.ids[("PE-09", "existing")]
        omitted = self.ids[("PE-12", "existing")]
        rows = []
        for row in self.packet["admin_key"]:
            blind_id = row["blind_id"]
            if blind_id == omitted:
                continue
            status = "ok"
            if blind_id == cancelled:
                status = "canceled"
            elif blind_id == denied:
                status = "denied"
            rows.append({"blind_id": blind_id, "status": status})
        rows.append({"blind_id": duplicate, "status": "ok"})
        rows.append({"blind_id": "pe-unexpected", "status": "ok"})
        rows.append(None)
        rows.append({"status": "ok"})
        self.assertNotEqual(existing, duplicate)

        report = prompt_evaluation.ingest(self.cases, rows)
        self.assertEqual(report["summary"], {
            "expected": 36, "received": 35, "missing": 1, "duplicate": 1,
            "cancelled": 1, "denied": 1, "unexpected": 1, "invalid": 2,
        })
        cases = {case["pair_id"]: case for case in report["cases"]}
        self.assertIn("bounded_revision:cancelled", cases["PE-07"]["flags"])
        self.assertIn("existing:denied", cases["PE-09"]["flags"])
        self.assertIn("structured:duplicate", cases["PE-02"]["flags"])
        self.assertIn("existing:missing", cases["PE-12"]["flags"])
        missing_arm = next(row for row in cases["PE-12"]["arms"] if row["arm"] == "existing")
        self.assertEqual(missing_arm["status"], "missing")
        self.assertTrue(missing_arm["missing"])
        self.assertEqual(missing_arm["latency_ms"], "unknown")
        self.assertEqual(missing_arm["tokens"], "unknown")

    def test_cli_generate_and_ingest(self):
        cases_path = str(CASES_PATH)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(prompt_evaluation.main(["generate", "--cases", cases_path]), 0)
        packet = json.loads(out.getvalue())
        self.assertEqual(len(packet["requests"]), 36)

        with TemporaryDirectory() as tmp:
            responses = Path(tmp) / "responses.jsonl"
            rows = [{"blind_id": row["blind_id"], "status": "ok"} for row in packet["admin_key"]]
            responses.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = prompt_evaluation.main(
                    ["ingest", "--cases", cases_path, "--responses", str(responses)]
                )
            self.assertEqual(code, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["summary"]["received"], 36)
            self.assertEqual(report["summary"]["missing"], 0)

    def test_parse_responses_counts_malformed_lines(self):
        records = prompt_evaluation.parse_responses('{"blind_id":"a"}\n\nnot json\n{"blind_id":"b"}\n')
        self.assertEqual(len(records), 3)
        self.assertIsNone(records[1])
        self.assertEqual(records[2], {"blind_id": "b"})


if __name__ == "__main__":
    unittest.main()
