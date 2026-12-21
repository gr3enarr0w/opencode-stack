import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from model_identity import resolve
from score_personal_usage import compare


class ModelIdentityTests(unittest.TestCase):
    def test_offline_report_command(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            roster, evidence, output = root / 'roster', root / 'evidence', root / 'report'
            roster.write_text(json.dumps({'data': ['model-1', 'renamed', 'OTHER_2',
                                                   {'id': 'model-2', 'observed_model': 'model-3'}]}))
            evidence.write_text(json.dumps({
                'intelligence': {name: {'index': 42} for name in ('model-1', 'model-2', 'other-2', 'other.2')},
                'intelligence_aliases': {'renamed': {'target': 'model-1', 'source': 'fixture publisher'}},
            }))
            command = [sys.executable, '-B', Path(__file__).with_name('score_personal_usage.py'),
                       '--roster', roster, '--evidence', evidence, '--output', output]
            subprocess.run(command, check=True, capture_output=True, timeout=10)
            report = json.loads(output.read_text())
            self.assertEqual(report['quality_coverage'], {'total': 4, 'before_resolution': 2,
                                                         'after_resolution': 2, 'ambiguous': 1})
            scored = {row['alias'] for row in report['models'] if row['quality']}
            self.assertEqual(scored, {'model-1', 'renamed'})
            self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=10).returncode, 0)
            self.assertEqual(json.loads(output.read_text()), report)

    def test_configured_operator_offline_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roster, evidence, output = [root / name for name in ('roster', 'evidence', 'report')]
            release = 'deepseek-v4-20261201'
            route = 'Cloud-' + release
            roster.write_text(json.dumps([{'id': route, 'observed_model': release},
                                          'cloud-deepseek-v4-20261202', 'cloud-' + release + '-high']))
            data = {'intelligence': {release: {'index': 61}},
                    'operator_prefixes': {'cloud-': 'fixture operator catalog'}}
            evidence.write_text(json.dumps(data))
            command = [sys.executable, '-B', Path(__file__).with_name('score_personal_usage.py'),
                       '--roster', roster, '--evidence', evidence, '--output', output]
            subprocess.run(command, check=True, capture_output=True, timeout=10)
            report = json.loads(output.read_text())
            self.assertEqual(report['quality_coverage']['after_resolution'], 1)
            self.assertEqual(report['quality_coverage']['before_resolution'], 0)
            first = report['models'][0]
            self.assertEqual(first['alias'], route)
            self.assertEqual(first['identity_match']['target'], release)
            self.assertEqual(first['identity_match']['source'], 'fixture operator catalog')
            self.assertEqual(first['identity_match']['prefix'], 'cloud-')
            self.assertIsNone(compare([{'id': route, 'observed_model': 'deepseek-v4-20261202'}],
                                      data)['models'][0]['quality'])

    def test_configured_prefix_conflicts_and_validation(self):
        prefixes = {'vendor-': 'review A', 'vendor-east-': 'review B'}
        rows = {'east-luna-6.1': {}, 'luna-6.1': {}}
        def match(name, evidence=rows, **kwargs):
            return resolve(name, evidence, operator_prefixes=prefixes, **kwargs)
        self.assertEqual(match('vendor-east-luna-6.1')['status'], 'ambiguous')
        self.assertEqual(match('vendor-east-luna-6.1', observed_model='luna-6.1')['status'], 'ambiguous')
        self.assertEqual(match('VENDOR-LUNA_6_1', {'vendor-luna-6.1': {}, 'luna-6.1': {}})['status'],
                         'ambiguous')
        self.assertEqual(match('vendor-vendor-luna-6.1')['status'], 'unmatched')
        self.assertEqual(match('luna-6.1', {'vendor-luna-6.1': {}})['status'], 'unmatched')
        self.assertEqual(match('vendor-luna-latest')['status'], 'rolling_alias_unverified')
        self.assertEqual(match('vendor-luna-6.1', {'vendor-luna-6.1': {}, **rows})['status'], 'exact')
        self.assertEqual(match('vendor-east-luna-6.1', aliases={'vendor-east-luna-6.1':
                         {'target': 'luna-6.1', 'source': 'reviewed'}})['status'], 'evidence_alias')
        for bad in ({'vendor': 'test'}, {'vendor-': ' '}, {'*-': 'test'}, [], {'A-': 'a', 'a-': 'b'}):
            with self.assertRaises(ValueError):
                resolve('vendor-luna-6.1', rows, operator_prefixes=bad)

    def test_observed_release_overrides_an_apparent_match(self):
        evidence = {'intelligence': {'luna-6.1': {'index': 42}},
                    'intelligence_aliases': {'luna': {'target': 'luna-6.1', 'source': 'publisher'}}}
        for alias in ('luna-6.1', 'LUNA_6.1', 'luna'):
            with self.subTest(alias=alias):
                result = compare([{'id': alias, 'observed_model': 'luna-6.2'}], evidence)
                self.assertIsNone(result['models'][0]['quality'])
                self.assertEqual(result['models'][0]['identity_match']['status'], 'observation_mismatch')
                self.assertEqual(result['quality_coverage']['after_resolution'], 0)
        self.assertEqual(resolve('luna', evidence['intelligence'], evidence['intelligence_aliases'],
                                 observed_model='LUNA_6.1')['target'], 'luna-6.1')

    def test_normalization_and_distinct_releases(self):
        rows = {'gpt-6-luna': {'index': 1}, 'gpt-5.6-luna': {'index': 2},
                'deepseek-v3-20250324': {'index': 3}}
        self.assertEqual(resolve('GPT_6_LUNA', rows)['target'], 'gpt-6-luna')
        for name in ('gpt-6.1-luna', 'deepseek-v3', 'deepseek-v3-20250325', 'gpt-6-luna-high'):
            self.assertIsNone(resolve(name, rows)['target'])

    def test_ambiguity_and_reviewed_alias(self):
        rows = {'foo-bar': {'index': 1}, 'foo_bar': {'index': 2}}
        self.assertEqual(resolve('FOO.BAR', rows)['status'], 'ambiguous')
        alias = {'FOO.BAR': {'target': 'foo-bar', 'source': 'https://example.org/evidence'}}
        self.assertEqual(resolve('FOO.BAR', rows, alias)['status'], 'evidence_alias')
        with self.assertRaises(ValueError):
            resolve('FOO.BAR', rows, {'FOO.BAR': {'target': 'foo-bar'}})

    def test_coverage_and_unmatched(self):
        report = compare(['foo', 'FOO', 'absent'], {'intelligence': {'foo': {'index': 5}}})
        self.assertEqual(report['quality_coverage'], {'total': 3, 'before_resolution': 1,
                         'after_resolution': 2, 'ambiguous': 0})

    def test_rolling_alias_requires_current_release_confirmation(self):
        alias = 'working-latest'
        evidence = {
            'intelligence': {'deepseek-v3-20250324': {'index': 5}, 'unscored': {'index': None}},
            'intelligence_aliases': {
                alias: {'target': 'deepseek-v3-20250324', 'source': 'https://example.org/releases',
                        'observed_model': 'deepseek-v3-20250324'},
            },
        }
        for observation in ('deepseek-v3-20250324', 'deepseek-v3-20250325', None):
            report = compare([{'id': alias, 'observed_model': observation}, 'unscored'], evidence)
            route = next(row for row in report['models'] if row['alias'] == alias)
            if observation == 'deepseek-v3-20250324':
                self.assertEqual(route['identity_match']['status'], 'evidence_alias')
                self.assertEqual(route['quality']['index'], 5)
            else:
                self.assertEqual(route['identity_match']['status'], 'rolling_alias_unverified')
                self.assertIsNone(route['quality'])
            self.assertEqual(report['quality_coverage']['before_resolution'], 0)

    def test_known_operator_prefix_preserves_release_and_size(self):
        rows = {'deepseek-v3.2-671b': {'index': 5}}
        self.assertEqual(resolve('OPENCODE-GO-DEEPSEEK_V3.2_671B', rows)['target'],
                         'deepseek-v3.2-671b')
        for name in ('deepseek-v3.1-671b', 'deepseek-v3.2-70b', 'deepseek-v3.2-671b-base'):
            self.assertEqual(resolve(name, rows)['status'], 'unmatched')


if __name__ == '__main__':
    unittest.main()
