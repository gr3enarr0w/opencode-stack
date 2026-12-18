import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import skill_sources


class SourceTests(unittest.TestCase):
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
