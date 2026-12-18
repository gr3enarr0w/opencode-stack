import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROBE = Path(__file__).parent / 'opencode/hosted_probe.py'


class HostedProbeTest(unittest.TestCase):
    def test_success_and_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / 'cli'
            success = '''#!/usr/bin/env python3
import sys,json
assert '--standalone' in sys.argv and '--format' in sys.argv
print(json.dumps({'type':'text','part':{'text':sys.argv[-1].split()[-1]}}))
print(json.dumps({'type':'step_finish','part':{'reason':'stop'}}))
'''
            binary.write_text(success)
            binary.chmod(0o755)
            args = [sys.executable, str(PROBE), '--endpoint', 'http://127.0.0.1:1/v1', '--model', 'fixture', '--key-env', 'FIXTURE_KEY', '--binary', str(binary)]
            env = dict(os.environ, FIXTURE_KEY='fixture')
            self.assertEqual(subprocess.run(args, env=env, capture_output=True).returncode, 0)
            binary.write_text('#!/usr/bin/env python3\nimport sys;print(sys.argv[-1])\n')
            self.assertNotEqual(subprocess.run(args, env=env, capture_output=True).returncode, 0)
            binary.write_text(success + 'sys.exit(1)')
            self.assertNotEqual(subprocess.run(args, env=env, capture_output=True).returncode, 0)
            del env['FIXTURE_KEY']
            self.assertNotEqual(subprocess.run(args, env=env, capture_output=True).returncode, 0)


if __name__ == '__main__':
    unittest.main()
