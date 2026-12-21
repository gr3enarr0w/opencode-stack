import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('preview_install.py')

class PreviewTest(unittest.TestCase):
    def test_managed_and_drift_are_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = home / '.config/opencode'
            config.mkdir(parents=True)
            target = config / 'opencode.json'
            target.write_bytes(b'{"phase":"after"}')
            backup = config / '.opencode-stack-migration.json'
            backup.write_text(json.dumps({'existed': True, 'profile': 'a' * 64,
                'before': base64.b64encode(b'{"phase":"before"}').decode(), 'after': base64.b64encode(b'{"phase":"after"}').decode()}))
            def run():
                return subprocess.run([sys.executable, SCRIPT, '--home', tmp], capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)['managed_candidates'], ['.config/opencode/opencode.json'])
            self.assertEqual(target.read_bytes(), b'{"phase":"after"}')
            target.write_bytes(b'changed')
            result = run()
            self.assertEqual(result.returncode, 1)
            self.assertTrue(json.loads(result.stdout)['blocked'])
            self.assertEqual(target.read_bytes(), b'changed')
