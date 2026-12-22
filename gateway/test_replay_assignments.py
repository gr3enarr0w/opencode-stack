from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
import unittest

from assignment_cases import ORIGINAL, FRESH, CONFIRMATIONS
from assignment_rubric import question
from replay_assignments import evaluate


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
