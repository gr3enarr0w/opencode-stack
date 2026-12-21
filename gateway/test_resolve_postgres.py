import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('resolve-postgres.sh')

class ResolvePostgresTests(unittest.TestCase):
    def test_override_requires_all_exact_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('postgres', 'psql', 'initdb'):
                path = root / name
                path.write_text(f'#!/bin/sh\necho "{name} (PostgreSQL) 18.3"\n')
                path.chmod(0o755)
            env = dict(os.environ, OPENCODE_STACK_POSTGRES_BIN=directory)
            def run(version):
                return subprocess.run(['/bin/sh', SCRIPT, version], env=env, capture_output=True, text=True)
            self.assertEqual(run('18.3').stdout.strip(), directory)
            self.assertNotEqual(run('18.4').returncode, 0)
            (root / 'initdb').unlink()
            self.assertNotEqual(run('18.3').returncode, 0)

    def test_service_launch_and_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = SCRIPT.parent
            for name in ('run-service.sh', 'resolve-python.sh', 'resolve-postgres.sh', 'versions.json'):
                shutil.copy(source / name, root / name)
            (root / 'runtime/postgres').mkdir(parents=True)
            (root / 'runtime/postgres/PG_VERSION').write_text('18')
            python = root / 'python'
            python.write_text('#!/bin/sh\ncase "$*" in *sys.implementation*) echo "cpython 3 12";; *) echo 18.3;; esac\n')
            python.chmod(0o755)
            pg = root / 'pg'
            pg.mkdir()
            for name in ('postgres', 'psql', 'initdb'):
                binary = pg / name
                binary.write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo "{name} (PostgreSQL) 18.3"; else echo launched-{name}; fi\n')
                binary.chmod(0o755)
            env = dict(os.environ, OPENCODE_STACK_PYTHON=str(python), OPENCODE_STACK_POSTGRES_BIN=str(pg))
            def run():
                return subprocess.run(['/bin/sh', root / 'run-service.sh', 'postgres'], env=env, capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('launched-postgres', result.stdout)
            (pg / 'initdb').unlink()
            self.assertNotEqual(run().returncode, 0)
            (pg / 'initdb').write_text('#!/bin/sh\necho "initdb (PostgreSQL) 17.0"\n')
            (pg / 'initdb').chmod(0o755)
            self.assertNotEqual(run().returncode, 0)

    def test_relative_override_rejected(self):
        env = dict(os.environ, OPENCODE_STACK_POSTGRES_BIN='relative')
        result = subprocess.run(['/bin/sh', SCRIPT, '18.3'], env=env, capture_output=True)
        self.assertNotEqual(result.returncode, 0)

if __name__ == '__main__':
    unittest.main()
