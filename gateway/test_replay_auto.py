from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest

from auto_holdout import CASES
from replay_auto import CRITERIA, grade, paired, summarize


class ReplayTest(unittest.TestCase):
    def test_command(self):
        sent = []

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model = data.pop("model")
                sent.append(data)
                if model == "down":
                    self.send_error(503)
                    return
                answer = {"choice": "COMPLEX", "low_confidence": True}
                if "round-trip" in data["state"]:
                    answer = {"abstain": True}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"answers": {"tier": answer}}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                cmd = [sys.executable, "-B", str(Path(__file__).with_name("replay_auto.py")),
                       "--endpoint", f"http://127.0.0.1:{server.server_port}/v1/systemone", "--model", "ok"]
                run = subprocess.run(cmd + ["--model", "down", "--unavailable", "absent"],
                                     capture_output=True, text=True, timeout=30)
                clean = subprocess.run(cmd + ["--omit-parent"], capture_output=True, text=True, timeout=30)
            finally:
                server.shutdown()
        self.assertEqual(run.returncode, 1, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["unavailable"], ["absent"])
        self.assertIsNone(result["verified_model_completions"])
        self.assertEqual(result["scripted_fixture"], dict(
            id="header", executor="scripted", before_exit=1, after_exit=0))
        n = len(CASES)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertFalse(json.loads(clean.stdout)["parent_context"])
        self.assertEqual(len(sent), 12*n)
        self.assertEqual(sent[:4*n], sent[4*n:8*n])
        self.assertIn(CASES[0].prompt, sent[1]["state"])
        self.assertNotIn(CASES[0].prompt, sent[8*n+1]["state"])
        for i, case in enumerate(CASES):
            self.assertEqual(set(sent[i]), {"questions", "state"})
            self.assertIn(case.prompt, sent[i]["state"])
            self.assertEqual(len({request["state"] for request in sent[i:4*n:n]}), 1)
        baseline, instructions, criteria, revised = [r["questions"]["tier"] for r in sent[:4*n:n]]
        self.assertIn("multi-step", baseline["criteria"]["COMPLEX"])
        self.assertEqual(instructions["criteria"], baseline["criteria"])
        self.assertNotEqual(instructions["instructions"], baseline["instructions"])
        self.assertEqual(criteria, dict(baseline, criteria=CRITERIA))
        self.assertEqual(revised, dict(instructions, criteria=CRITERIA))
        first, *_, last = result["results"]
        self.assertIn("deliver", first["summary"]["raw"]["repeated_over"])
        self.assertEqual(first["rows"][0]["effective_grade"], "missed_escalation")
        self.assertEqual(first["rows"][0]["raw"], "COMPLEX")
        abstention = next(row for row in first["rows"] if row["id"] == "repair")
        self.assertEqual(abstention["cause"], "abstain")
        self.assertIsNone(abstention["raw"])
        self.assertIsNone(abstention["low_confidence"])
        self.assertEqual(first["simulated_reuse"]["effective"], "MEDIUM")
        self.assertIsNone(first["simulated_reuse"]["raw"])
        self.assertIsNone(last["simulated_reuse"])
        self.assertTrue(all(r["error"] and r["effective"] is None for r in last["rows"]))

    def test_grades(self):
        self.assertEqual(grade("COMPLEX", "MEDIUM"), "missed_escalation")
        self.assertEqual(grade("MEDIUM", "SIMPLE"), "under")
        self.assertEqual(grade("REASONING", "REASONING"), "match")
        self.assertEqual(grade("SIMPLE", None), "unknown")

    def test_summary_flags_repeated_over_routing_and_missed_escalations_by_responsibility(self):
        def row(case_id, role, expected, raw, effective, cause="classifier"):
            return {
                "id": case_id, "role": role, "expected": expected, "raw": raw,
                "effective": effective, "cause": cause, "input_sha256": "input",
                "raw_grade": grade(expected, raw),
                "effective_grade": grade(expected, effective),
            }

        rows = [
            row("d1", "deliver", "COMPLEX", "SIMPLE", "SIMPLE"),
            row("d2", "deliver", "COMPLEX", "SIMPLE", "SIMPLE"),
            row("p1", "plan", "SIMPLE", "COMPLEX", "COMPLEX"),
            row("p2", "plan", "SIMPLE", "COMPLEX", "COMPLEX"),
            row("o1", "deliver", "MEDIUM", None, None, "default_model_fallback"),
        ]
        summary = summarize(rows)
        for stage in ("raw", "effective"):
            self.assertEqual(summary[stage]["repeated_over"], ["plan"])
            self.assertEqual(summary[stage]["repeated_missed_escalation"], ["deliver"])
            self.assertEqual(summary[stage]["missed_escalation_ids"], ["d1", "d2"])
            self.assertEqual(summary[stage]["by_expected_tier"]["COMPLEX"]["missed_escalation"], 2)
            self.assertEqual(summary[stage]["by_expected_tier"]["SIMPLE"]["over"], 2)
            self.assertEqual(summary[stage]["role_tiers"]["plan"]["COMPLEX"], 2)
            self.assertEqual(summary[stage]["outage_ids"], ["o1"])
            self.assertEqual(summary[stage]["causes"]["default_model_fallback"], 1)
        self.assertEqual(summary["effective"]["by_role"]["deliver"]["unknown"], 1)

    def test_paired_comparison_requires_identical_inputs_and_keeps_failures_visible(self):
        def result(model, variant, digest, raw, error=None):
            rows = [{
                "id": "case", "role": "deliver", "expected": "MEDIUM", "raw": raw,
                "effective": raw if raw else None, "error": error, "cause": "classifier",
                "input_sha256": digest,
                "raw_grade": grade("MEDIUM", raw),
                "effective_grade": grade("MEDIUM", raw if raw else None),
            }]
            return {"model": model, "variant": variant, "rows": rows,
                    "summary": summarize(rows)}

        report = paired([
            result("a", "native", "same", "SIMPLE"),
            result("b", "native", "same", "MEDIUM"),
            result("a", "revised", "same-revised", "MEDIUM"),
            result("b", "revised", "different-revised", None, error="HTTPError"),
        ], ["absent"])
        self.assertFalse(report["inputs_identical"])
        self.assertEqual(report["input_mismatches"], [{"variant": "revised", "id": "case"}])
        self.assertEqual(report["unavailable_models"], ["absent"])
        native = report["by_variant"]["native"]
        self.assertTrue(native["inputs_identical"])
        self.assertEqual(native["input_mismatches"], [])
        self.assertEqual(native["failures"], {"a": [], "b": []})
        self.assertEqual(len(native["model_disagreements"]), 1)
        self.assertEqual(native["model_disagreements"][0]["raw"], {"a": "SIMPLE", "b": "MEDIUM"})
        revised = report["by_variant"]["revised"]
        self.assertFalse(revised["inputs_identical"])
        self.assertEqual(revised["input_mismatches"], ["case"])
        self.assertEqual(revised["failures"], {"a": [], "b": ["case"]})
        self.assertEqual(revised["model_disagreements"][0]["error"],
                         {"a": None, "b": "HTTPError"})
        self.assertEqual(revised["model_disagreements"][0]["effective"],
                         {"a": "MEDIUM", "b": None})
        self.assertEqual(report["failed_models"], {"a": [], "b": ["revised:case"]})
        self.assertEqual(report["variant_effects"]["a"]["revised"]["raw_disagreement_ids"], ["case"])

    def test_paired_keeps_variants_distinct_when_hashes_match(self):
        def result(model, variant, raw):
            rows = [{
                "id": "case", "role": "deliver", "expected": "MEDIUM", "raw": raw,
                "effective": raw, "error": None, "cause": "classifier",
                "input_sha256": "identical",
                "raw_grade": grade("MEDIUM", raw),
                "effective_grade": grade("MEDIUM", raw),
            }]
            return {"model": model, "variant": variant, "rows": rows,
                    "summary": summarize(rows)}

        report = paired([
            result("a", "native", "SIMPLE"),
            result("b", "native", "SIMPLE"),
            result("a", "instructions_only", "SIMPLE"),
            result("b", "instructions_only", "SIMPLE"),
            result("a", "revised", "MEDIUM"),
            result("b", "revised", "MEDIUM"),
        ], [])
        self.assertEqual(report["available_models"], ["a", "b"])
        self.assertTrue(report["inputs_identical"])
        self.assertEqual(list(report["by_variant"]),
                         ["native", "instructions_only", "revised"])
        self.assertEqual(set(report["variant_effects"]["a"]),
                         {"instructions_only", "revised"})
        self.assertEqual(report["variant_effects"]["a"]["instructions_only"]
                         ["raw_disagreement_ids"], [])
        self.assertEqual(report["variant_effects"]["a"]["revised"]
                         ["raw_disagreement_ids"], ["case"])

    def test_paired_keeps_input_contexts_separate(self):
        def result(model, variant, context, digest, raw):
            rows = [{
                "id": "case", "role": "deliver", "expected": "MEDIUM", "raw": raw,
                "effective": raw, "error": None, "cause": "classifier",
                "input_sha256": digest,
                "raw_grade": grade("MEDIUM", raw),
                "effective_grade": grade("MEDIUM", raw),
            }]
            return {"model": model, "variant": variant, "context": context,
                    "rows": rows, "summary": summarize(rows)}

        report = paired([
            result("a", "native", "parent", "parent-native", "SIMPLE"),
            result("b", "native", "parent", "parent-native", "MEDIUM"),
            result("a", "revised", "parent", "parent-revised", "MEDIUM"),
            result("b", "revised", "parent", "parent-revised", "SIMPLE"),
            result("a", "native", "root_only", "root-native", "SIMPLE"),
            result("b", "native", "root_only", "root-native", "MEDIUM"),
        ], [])
        self.assertEqual(report["available_models"], ["a", "b"])
        self.assertEqual(report["contexts"], ["parent", "root_only"])
        self.assertTrue(report["inputs_identical"])
        self.assertEqual(set(report["by_variant"]),
                         {"native:parent", "native:root_only", "revised"})
        parent_native = report["by_variant"]["native:parent"]
        self.assertEqual(parent_native["context"], "parent")
        self.assertEqual(parent_native["models"], ["a", "b"])
        self.assertEqual(parent_native["model_disagreements"][0]["raw"],
                         {"a": "SIMPLE", "b": "MEDIUM"})
        root_native = report["by_variant"]["native:root_only"]
        self.assertEqual(root_native["context"], "root_only")
        self.assertEqual(root_native["input_mismatches"], [])
        self.assertEqual(report["by_variant"]["revised"]["context"], "parent")
        self.assertEqual(set(report["variant_effects"]["a"]), {"parent:revised"})
        self.assertEqual(
            report["variant_effects"]["a"]["parent:revised"]["raw_disagreement_ids"],
            ["case"],
        )
        self.assertNotIn("root_only:revised", report["variant_effects"]["a"])

    def test_cli_separates_tier_variant_from_model_and_flags_missed_escalations(self):
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model = data.pop("model")
                if model == "down":
                    self.send_error(503)
                    return
                criteria = data["questions"]["tier"]["criteria"]
                revised = "Diagnose a difficult interaction" in criteria["COMPLEX"]
                choice = "MEDIUM" if model == "a" and revised else "SIMPLE"
                answer = {"choice": choice}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"answers": {"tier": answer}}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                cmd = [
                    sys.executable, "-B", str(Path(__file__).with_name("replay_auto.py")),
                    "--endpoint", f"http://127.0.0.1:{server.server_port}/v1/systemone",
                    "--model", "a", "--model", "b", "--model", "down",
                    "--unavailable", "absent",
                ]
                run = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            finally:
                server.shutdown()
        self.assertEqual(run.returncode, 1, run.stderr)
        report = json.loads(run.stdout)
        pair = report["paired"]
        self.assertEqual(pair["available_models"], ["a", "b", "down"])
        self.assertEqual(pair["unavailable_models"], ["absent"])
        self.assertTrue(pair["inputs_identical"])
        self.assertEqual(pair["failed_models"]["down"],
                         sorted(f"{variant}:{case.id}"
                                for variant in ("native", "instructions_only",
                                                "criteria_only", "revised")
                                for case in CASES))
        native_disagreements = pair["by_variant"]["native"]["model_disagreements"]
        self.assertEqual(len(native_disagreements), len(CASES))
        self.assertTrue(all(row["raw"]["a"] == row["raw"]["b"] == "SIMPLE"
                            for row in native_disagreements))
        self.assertTrue(all(row["error"]["down"] == "HTTPError"
                            for row in native_disagreements))
        self.assertEqual(len(pair["by_variant"]["revised"]["model_disagreements"]), len(CASES))
        first = pair["by_variant"]["revised"]["model_disagreements"][0]
        self.assertEqual((first["raw"]["a"], first["raw"]["b"]), ("MEDIUM", "SIMPLE"))
        self.assertEqual(pair["variant_effects"]["a"]["revised"]["raw_disagreement_ids"],
                         [case.id for case in CASES])
        self.assertEqual(pair["variant_effects"]["b"]["revised"]["raw_disagreement_ids"], [])
        first_result = report["results"][0]
        self.assertEqual(first_result["summary"]["raw"]["missed_escalation_ids"],
                         ["race", "review", "storage"])
        self.assertEqual(first_result["summary"]["raw"]["repeated_under"], ["deliver"])
        self.assertEqual(first_result["summary"]["raw"]["role_tiers"]["deliver"]["SIMPLE"], 4)
        self.assertIn("missed_escalation", first_result["summary"]["raw"]["by_expected_tier"]["REASONING"])
        self.assertEqual(pair["by_variant"]["native"]["missed_escalations"]["a"]["effective"],
                         ["race", "review", "storage"])
