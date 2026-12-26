from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
import unittest

from assignment_cases import ORIGINAL, FRESH, CONFIRMATIONS, MATCHED
from assignment_rubric import question
from replay_auto import grade, input_sha256
from replay_assignments import evaluate, paired, summarize


class AssignmentReplayTests(unittest.TestCase):
    def test_replay(self):
        requests = []

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                options = body["questions"]["tier"]["criteria"]
                prompt = body["state"]
                choice = "MEDIUM"
                if prompt == CONFIRMATIONS[0].prompt and "RESUME" in options:
                    choice = "RESUME"
                if prompt == FRESH[0].prompt:
                    self.send_error(503)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"answers": {"tier": {"choice": choice}}}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                run = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("replay_assignments.py")),
                                      "--model", "fixture", "--endpoint", f"http://127.0.0.1:{server.server_port}"],
                                     capture_output=True, text=True, timeout=30)
            finally:
                server.shutdown()
        self.assertEqual(run.returncode, 1, run.stderr)
        result = json.loads(run.stdout)
        original, fresh = (result["results"][key] for key in ("original", "fresh"))
        self.assertEqual((original["four"]["total"], fresh["four"]["total"]), (52, 12))
        self.assertEqual(fresh["resume"]["rows"][0]["error"], "HTTPError")
        self.assertEqual(original["resume"]["rows"][36]["raw"], "RESUME")
        self.assertEqual(original["resume"]["rows"][36]["resolved"], "MEDIUM")
        self.assertEqual(original["four"]["rows"][36]["raw"], "MEDIUM")
        self.assertEqual(sum(r["state"] == CONFIRMATIONS[0].prompt for r in requests), 2)
        expected = {c.prompt for c in ORIGINAL + FRESH}
        for body in requests:
            self.assertEqual(set(body), {"model", "questions", "state"})
            self.assertIn(body["state"], expected)
            self.assertIn(body["questions"], [{"tier": question(True)}, {"tier": question(False)}])

    def test_summary_flags_repeated_over_and_missed_escalations_by_responsibility_and_tier(self):
        def row(case_id, role, expected, raw, resolved, error=None):
            return {
                "id": case_id, "parent": None, "role": role, "expected": expected,
                "raw": raw, "action": "classify", "resolved": resolved,
                "grade": grade(expected, resolved), "error": error,
                "input_sha256": "input",
            }

        rows = [
            row("d1", "deliver", "COMPLEX", "SIMPLE", "SIMPLE"),
            row("d2", "deliver", "COMPLEX", "SIMPLE", "SIMPLE"),
            row("p1", "plan", "SIMPLE", "COMPLEX", "COMPLEX"),
            row("p2", "plan", "SIMPLE", "COMPLEX", "COMPLEX"),
            row("o1", "deliver", "MEDIUM", None, None, "HTTPError"),
        ]
        summary = summarize(rows)
        self.assertEqual(summary["repeated_over"], ["plan"])
        self.assertEqual(summary["repeated_under"], ["deliver"])
        self.assertEqual(summary["repeated_missed_escalation"], ["deliver"])
        self.assertEqual(summary["missed_escalation_ids"], ["d1", "d2"])
        self.assertEqual(summary["by_expected_tier"]["COMPLEX"]["missed_escalation"], 2)
        self.assertEqual(summary["by_expected_tier"]["SIMPLE"]["over"], 2)
        self.assertEqual(summary["role_tiers"]["plan"]["COMPLEX"], 2)
        self.assertEqual(summary["role_tiers"]["deliver"]["unknown"], 1)
        self.assertEqual(summary["tiers"]["SIMPLE"], 2)
        self.assertEqual(summary["tiers"]["unknown"], 1)
        self.assertEqual(summary["raw_actions"]["SIMPLE"], 2)
        self.assertEqual(summary["raw_actions"]["unknown"], 1)
        self.assertEqual(summary["errors"], ["o1"])

    def test_evaluate_records_role_and_model_independent_input_fingerprint(self):
        expected = {case.prompt: case.expected for case in MATCHED}
        result = evaluate(MATCHED, lambda prompt, resume: expected[prompt], False)
        for case, row in zip(MATCHED, result["rows"]):
            self.assertEqual(row["role"], case.role)
            self.assertEqual(
                row["input_sha256"],
                input_sha256(dict(state=case.prompt,
                                  questions={"tier": question(False)})),
            )
        resumed = evaluate(MATCHED, lambda prompt, resume: expected[prompt], True)
        self.assertTrue(all(
            four["input_sha256"] != resume["input_sha256"]
            for four, resume in zip(result["rows"], resumed["rows"])
        ))

    def test_paired_separates_model_disagreement_from_mode_effect_and_keeps_failures_visible(self):
        def run(model, classify):
            return {
                "model": model,
                "results": {
                    "original": {
                        mode: evaluate(MATCHED, classify, resume)
                        for mode, resume in (("resume", True), ("four", False))
                    },
                },
                "cache_hits": 0,
            }

        expected = {case.prompt: case.expected for case in MATCHED}
        header = next(case for case in MATCHED if case.id == "header")
        parent = next(case for case in ORIGINAL if case.id == header.parent)

        def classify_a(prompt, resume):
            if prompt == header.prompt:
                return "RESUME" if resume else "SIMPLE"
            if prompt == parent.prompt:
                return "REASONING"
            return expected.get(prompt, "SIMPLE")

        def classify_b(prompt, resume):
            if prompt == header.prompt:
                return "MEDIUM"
            if prompt == parent.prompt:
                return "REASONING"
            return expected.get(prompt, "SIMPLE")

        def down(prompt, resume):
            raise OSError("down")

        report = paired([
            run("a", classify_a),
            run("b", classify_b),
            run("down", down),
        ], ["absent"])
        self.assertEqual(report["available_models"], ["a", "b", "down"])
        self.assertEqual(report["unavailable_models"], ["absent"])
        self.assertTrue(report["inputs_identical"])
        self.assertEqual(report["input_mismatches"], [])
        self.assertEqual(
            report["failed_models"]["down"],
            sorted(f"original:{mode}:{case.id}"
                   for mode in ("resume", "four") for case in MATCHED),
        )
        four = report["by_panel_mode"]["original:four"]
        header_row = next(row for row in four["model_disagreements"]
                          if row["id"] == "header")
        self.assertEqual(header_row["raw"],
                         {"a": "SIMPLE", "b": "MEDIUM", "down": None})
        self.assertEqual(header_row["resolved"],
                         {"a": "SIMPLE", "b": "MEDIUM", "down": None})
        self.assertEqual(header_row["grade"],
                         {"a": "match", "b": "over", "down": "unknown"})
        self.assertEqual(header_row["error"],
                         {"a": None, "b": None, "down": "OSError"})
        self.assertEqual(four["repeated_over"], {"a": [], "b": [], "down": []})
        self.assertEqual(four["repeated_missed_escalation"],
                         {"a": [], "b": [], "down": []})
        self.assertEqual(
            report["mode_effects"]["a"]["original"]["raw_action_disagreement_ids"],
            ["header"],
        )
        self.assertEqual(
            report["mode_effects"]["a"]["original"]["resolved_disagreement_ids"],
            ["header"],
        )
        self.assertEqual(
            report["mode_effects"]["b"]["original"]["raw_action_disagreement_ids"],
            [],
        )
        self.assertEqual(
            report["mode_effects"]["b"]["original"]["resolved_disagreement_ids"],
            [],
        )

        mismatch = run("b", classify_b)
        mismatch["results"]["original"]["four"]["rows"][0]["input_sha256"] = "changed"
        bad = paired([run("a", classify_a), mismatch], [])
        self.assertFalse(bad["inputs_identical"])
        self.assertEqual(bad["input_mismatches"],
                         [{"panel": "original", "mode": "four", "id": MATCHED[0].id}])
        self.assertFalse(bad["by_panel_mode"]["original:four"]["inputs_identical"])

    def test_cli_compares_models_on_identical_inputs_and_separates_mode_effects(self):
        header = next(case for case in MATCHED if case.id == "header")
        parent = next(case for case in ORIGINAL if case.id == header.parent)

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model = body["model"]
                if model == "down":
                    self.send_error(503)
                    return
                options = body["questions"]["tier"]["criteria"]
                resume = "RESUME" in options
                prompt = body["state"]
                choice = "MEDIUM"
                if prompt == parent.prompt:
                    choice = "REASONING"
                elif prompt == header.prompt:
                    if resume:
                        choice = "RESUME" if model == "a" else "MEDIUM"
                    else:
                        choice = "SIMPLE" if model == "a" else "MEDIUM"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(
                    {"answers": {"tier": {"choice": choice}}}
                ).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                run = subprocess.run(
                    [sys.executable, "-B",
                     str(Path(__file__).with_name("replay_assignments.py")),
                     "--model", "a", "--model", "b", "--model", "down",
                     "--unavailable", "absent",
                     "--endpoint", f"http://127.0.0.1:{server.server_port}"],
                    capture_output=True, text=True, timeout=60,
                )
            finally:
                server.shutdown()
        self.assertEqual(run.returncode, 1, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["models"], ["a", "b", "down"])
        self.assertEqual(report["unavailable"], ["absent"])
        pair = report["paired"]
        self.assertEqual(pair["available_models"], ["a", "b", "down"])
        self.assertEqual(pair["unavailable_models"], ["absent"])
        self.assertTrue(pair["inputs_identical"])
        self.assertEqual(pair["input_mismatches"], [])
        self.assertTrue(pair["failed_models"]["down"])
        four = pair["by_panel_mode"]["original:four"]
        header_row = next(row for row in four["model_disagreements"]
                          if row["id"] == "header")
        self.assertEqual(header_row["raw"],
                         {"a": "SIMPLE", "b": "MEDIUM", "down": None})
        self.assertEqual(header_row["resolved"],
                         {"a": "SIMPLE", "b": "MEDIUM", "down": None})
        self.assertEqual(header_row["grade"],
                         {"a": "match", "b": "over", "down": "unknown"})
        self.assertEqual(header_row["error"],
                         {"a": None, "b": None, "down": "HTTPError"})
        resume = pair["by_panel_mode"]["original:resume"]
        resume_header = next(row for row in resume["model_disagreements"]
                             if row["id"] == "header")
        self.assertEqual(resume_header["raw"],
                         {"a": "RESUME", "b": "MEDIUM", "down": None})
        self.assertEqual(resume_header["resolved"],
                         {"a": "REASONING", "b": "MEDIUM", "down": None})
        self.assertEqual(
            pair["mode_effects"]["a"]["original"]["raw_action_disagreement_ids"],
            ["header"],
        )
        self.assertEqual(
            pair["mode_effects"]["a"]["original"]["resolved_disagreement_ids"],
            ["header"],
        )
        self.assertEqual(
            pair["mode_effects"]["b"]["original"]["raw_action_disagreement_ids"],
            [],
        )
        self.assertEqual(
            pair["mode_effects"]["b"]["original"]["resolved_disagreement_ids"],
            [],
        )
        self.assertIn("work", four["repeated_over"]["a"])
        self.assertIn("work", four["repeated_missed_escalation"]["a"])

    def test_fresh_scope_change_can_reference_original_assignment(self):
        parent = next(case for case in ORIGINAL if case.id == FRESH[0].parent)

        def classify(prompt, resume):
            if resume:
                return "RESUME"
            self.assertEqual(prompt, parent.prompt)
            return parent.expected

        row = evaluate(FRESH[:1], classify, True)["rows"][0]
        self.assertEqual(row["action"], "resumed")
        self.assertEqual(row["grade"], "over")

    def test_resume_needs_a_known_assignment(self):
        def classify(prompt, resume):
            self.assertTrue(resume)
            return "RESUME"

        for parent in (None, "missing"):
            case = ORIGINAL[0]._replace(parent=parent)
            row = evaluate([case], classify, True)["rows"][0]
            self.assertEqual(row["action"], "unresolved")
            self.assertEqual(row["grade"], "unknown")
            self.assertIsNone(row["resolved"])

    def test_matched_routine_traceback_and_hard_case_grading(self):
        routine, trace, multi_file, hard = MATCHED
        self.assertEqual((routine.id, trace.id, multi_file.id, hard.id),
                         ("header", "trace", "column", "review"))
        self.assertEqual((routine.parent, trace.parent, multi_file.parent, hard.parent),
                         ("storage",) * 4)
        self.assertEqual((routine.expected, trace.expected, multi_file.expected, hard.expected),
                         ("SIMPLE", "SIMPLE", "MEDIUM", "COMPLEX"))
        self.assertTrue(trace.prompt.startswith(routine.prompt + "\nTraceback (most recent call last):\n"))
        self.assertTrue(trace.prompt.endswith("AssertionError: utc_date != date"))
        self.assertGreater(len(trace.prompt), 2400)
        self.assertNotIn("Traceback", routine.prompt)
        self.assertNotIn("Traceback", multi_file.prompt)
        self.assertNotIn("Traceback", hard.prompt)

        over_routed = evaluate(MATCHED, lambda prompt, resume: "COMPLEX", False)
        self.assertEqual((over_routed["matches"], over_routed["total"]), (1, 4))
        self.assertEqual([row["grade"] for row in over_routed["rows"]],
                         ["over", "over", "over", "match"])

        expected = {case.prompt: case.expected for case in MATCHED}
        selected = evaluate(MATCHED, lambda prompt, resume: expected[prompt], False)
        self.assertEqual((selected["matches"], selected["total"]), (4, 4))
        self.assertEqual([row["grade"] for row in selected["rows"]], ["match"] * 4)
