from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest

from auto_holdout import CASES
from replay_auto import CRITERIA, grade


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
