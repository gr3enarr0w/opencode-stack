import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import skill_sources


class SourceTests(unittest.TestCase):
    def test_pinned_source_provenance_and_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            data = {
                "queries": [{"id": "q", "query": "Compare inputs", "skill_ids": ["a", "b"]}],
                "skills": [{"id": "a", "name": "alpha"}, {"id": "b", "name": "beta"}],
                "qrels": [{"query_id": "q", "skill_id": name, "relevance": 1} for name in ("a", "b")],
            }
            digests = {}
            for name, rows in data.items():
                path = directory / f"{name}.jsonl"
                path.write_text("".join(json.dumps(row) + "\n" for row in rows))
                digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            with patch.object(skill_sources, "SHA256", digests):
                row, = skill_sources.skillret_rows(directory)
                self.assertEqual(row["source"], f"ThakiCloud/SKILLRET@{skill_sources.REVISION}")
                self.assertEqual((row["split"], row["class"], row["expected_skills"]),
                                 ("train", "complementary", ["a", "b"]))
                with (directory / "skills.jsonl").open("a") as stream:
                    stream.write(" ")
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    list(skill_sources.skillret_rows(directory))

    def test_verify_and_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            data = {
                "queries": [{"id": "x", "query": "Create a chart", "skill_ids": ["vis"]}],
                "skills": [{"id": "vis", "name": "chart"}],
                "qrels": [{"query_id": "x", "skill_id": "vis", "relevance": 1}],
            }
            for name, rows in data.items():
                (directory / f"{name}.jsonl").write_text(json.dumps(rows[0]) + "\n")
            with self.assertRaisesRegex(ValueError, "checksum"):
                list(skill_sources.skillret_rows(directory))
            with patch.object(skill_sources, "verify"):
                row, = skill_sources.skillret_rows(directory)
                self.assertEqual(row["skill_families"], ["chart"])
                self.assertEqual(row["split"], "train")
                self.assertEqual(row["expected_skills"], ["vis"])
                (directory / "qrels.jsonl").write_text("")
                with self.assertRaisesRegex(ValueError, "Inconsistent"):
                    list(skill_sources.skillret_rows(directory))
