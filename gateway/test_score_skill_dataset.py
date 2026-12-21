import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from skill_dataset import export, read_jsonl
from score_skill_dataset import score

ROOT = Path(__file__).resolve().parent


class ScoreCLITest(unittest.TestCase):
    def test_stage_transition_and_leaked_rejection(self):
        rows = read_jsonl(ROOT / "skill_dataset/reviewed.jsonl")
        cases = [dict(r, split="validation") for r in rows if r.get("scenario_id") == "local-regression"]
        guesses = [dict(id=r["id"], predicted_skills=["debugging"]) for r in cases]
        (change,) = score(cases, guesses, [])["stage_changes"]
        self.assertTrue(change["expected_changed"])
        self.assertFalse(change["predicted_changed"])
        with self.assertRaisesRegex(ValueError, "contamination"):
            score(cases, guesses, [dict(rows[0], rejected_skills=["debugging"])])

    def test_cli_metrics_and_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            rows = read_jsonl(ROOT / "skill_dataset/reviewed.jsonl")
            export(rows, path)
            evaluation = [r for r in rows if r["split"] == "validation"]
            predictions = [
                {
                    "id": r["id"],
                    "predicted_skills": r["expected_skills"][:1]
                    if r["expected_mode"] == "any"
                    else r["expected_skills"],
                }
                for r in evaluation
            ]

            def run():
                return subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "score_skill_dataset.py"),
                        "--evaluation",
                        str(path / "validation.jsonl"),
                        "--train",
                        str(path / "train.jsonl"),
                        "--other-evaluation",
                        str(path / "held-out.jsonl"),
                        "--predictions",
                        str(path / "predictions.jsonl"),
                    ],
                    capture_output=True,
                    text=True,
                )

            def write():
                (path / "predictions.jsonl").write_text(
                    "".join(json.dumps(p) + "\n" for p in predictions)
                )

            write()
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, run().stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report["exact_set_accuracy"], 1)
            self.assertEqual(report["precision"], 1)
            self.assertEqual(report["recall"], 1)
            self.assertEqual(report["class_coverage"]["incompatible"], 1)
            self.assertEqual(report["abstentions"], 1)
            self.assertEqual(report["explicit_rejected_predictions"], 0)
            next(p for p in predictions if p["id"] == "validation-4")["predicted_skills"].append(
                "in-place-image-conversion"
            )
            write()
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["explicit_rejected_predictions"], 1)
            predictions.pop()
            write()
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Missing IDs", result.stderr)
            predictions.append({"id": "extra", "predicted_skills": []})
            write()
            self.assertIn("extra", run().stderr)
            (path / "train.jsonl").write_text((path / "validation.jsonl").read_text())
            self.assertIn("unexpected split", run().stderr)
            predictions = [{"id": r["id"], "predicted_skills": r["expected_skills"]} for r in evaluation]
            write()
            (path / "train.jsonl").write_text("")
            self.assertIn("nonempty", run().stderr)
            contaminated = dict(evaluation[0], id="contaminated", split="train")
            (path / "train.jsonl").write_text(json.dumps(contaminated) + "\n")
            self.assertIn("contamination", run().stderr)


if __name__ == "__main__":
    unittest.main()
