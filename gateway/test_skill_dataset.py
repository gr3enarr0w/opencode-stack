import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from skill_dataset import CLASSES, SPLITS, export, read_jsonl, validate


class DatasetTest(unittest.TestCase):
    def setUp(self):
        self.rows = read_jsonl(Path(__file__).parent / 'skill_dataset/reviewed.jsonl')

    def test_export_command_and_failure_status(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'examples.jsonl'
            command = [sys.executable, '-B', Path(__file__).with_name('skill_dataset.py'),
                       '--input', source, '--output']
            for name, rows in [('a', self.rows), ('b', reversed(self.rows))]:
                source.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                result = subprocess.run(command + [root / name], check=True, capture_output=True, timeout=10)
                self.assertEqual(set(json.loads(result.stdout)), SPLITS)
            for name in ['coverage.json', *(split + '.jsonl' for split in SPLITS)]:
                self.assertEqual((root / 'a' / name).read_bytes(), (root / 'b' / name).read_bytes())
            with source.open('a') as stream:
                stream.write(json.dumps(dict(self.rows[0], id='leak', split='validation')) + '\n')
            failure = subprocess.run(command + [root / 'bad'], capture_output=True, timeout=10)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn(b'Cross-split leakage', failure.stderr)
            self.assertFalse((root / 'bad').exists())

    def test_skill_id_cannot_cross_splits_under_a_new_family(self):
        row = dict(self.rows[0], id='other', split='held-out', task='Read.',
                   skill_families=['different'])
        with tempfile.TemporaryDirectory() as output, self.assertRaisesRegex(ValueError, 'overlapping_skills'):
            export([self.rows[0], row], output)

    def test_export_is_deterministic_and_reports_coverage(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            report = export(self.rows, first)
            export(list(reversed(self.rows)), second)
            self.assertEqual(set(report), SPLITS)
            for counts in report.values():
                self.assertEqual(set(counts), CLASSES)
                self.assertTrue(all(counts.values()))
            for name in ('train.jsonl', 'validation.jsonl', 'held-out.jsonl', 'coverage.json'):
                self.assertEqual((Path(first) / name).read_bytes(), (Path(second) / name).read_bytes())

    def test_stages_change_the_expected_skills(self):
        stages = {row['stage']: row for row in self.rows if row.get('scenario_id') == 'local-regression'}
        self.assertEqual(stages['diagnosis']['expected_skills'], ['debugging'])
        self.assertIn('coding', stages['implementation']['expected_skills'])
        moved = dict(stages['diagnosis'], split='held-out')
        with self.assertRaisesRegex(ValueError, 'Cross-split leakage: scenario'):
            validate([moved, stages['implementation']])

    def test_rejects_cross_split_near_duplicate_without_family_overlap(self):
        task = self.rows[0]['task']
        row = dict(self.rows[0], id='other', split='held-out', task=task.lower() + ' today',
                   skill_families=['other'], expected_skills=['other'])
        leak, = validate([self.rows[0], row])
        self.assertEqual(leak['overlapping_families'], [])
        self.assertGreaterEqual(leak['task_similarity'], 0.9)

    def test_rejects_cross_split_family_overlap_without_task_similarity(self):
        row = dict(self.rows[0], id='other', split='held-out', task='Read.', expected_skills=['other'])
        leak, = validate([self.rows[0], row])
        self.assertEqual(leak['overlapping_families'], self.rows[0]['skill_families'])
        self.assertLess(leak['task_similarity'], 0.9)
        with tempfile.TemporaryDirectory() as output, self.assertRaisesRegex(ValueError, 'leakage'):
            export(self.rows + [row], output)

    def test_rejects_invalid_schema_and_class_semantics(self):
        alternative = next(row for row in self.rows if row['class'] == 'alternative')
        invalid_rows = (
            dict(self.rows[0], expected_skills='bad'),
            dict(self.rows[0], stage=''),
            dict(self.rows[0], skill_families=[]),
            dict(alternative, expected_mode='all'),
            dict(alternative, expected_skills=['translation']),
            dict(alternative, expected_skills=['translation', 'translation']),
        )
        for row in invalid_rows:
            with self.subTest(row=row), self.assertRaises(ValueError):
                validate([row])


if __name__ == '__main__':
    unittest.main()
