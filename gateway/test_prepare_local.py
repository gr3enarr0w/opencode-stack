"""Run the installer with disposable dependency commands and real plist staging."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parent


class PrepareLocalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / 'gateway & tools'
        self.root.mkdir()
        for name in ('prepare-local.sh', 'versions.json', 'stage_launchagents.py', 'install_inventory.py'):
            shutil.copy(SOURCE / name, self.root)
        for template in SOURCE.glob('local.opencodestack.*.plist'):
            shutil.copy(template, self.root)
        self.stage = self.root / 'runtime/launchagents-stage'
        self.sentinel = self.home / 'Library/LaunchAgents/local.opencodestack.postgres.plist'
        self.sentinel.parent.mkdir(parents=True)
        self.sentinel.write_bytes(b'previous job')
        (self.root / 'resolve-python.sh').write_text('echo "$TEST_PYTHON"\n')
        (self.root / 'resolve-postgres.sh').write_text('echo "$HOME"\n')
        (self.root / 'update_opencode.py').write_text(
            'import os\nfrom pathlib import Path\nassert os.environ.get("TEST_RUNTIME_PYTHON") == "litellm-venv"\nPath("updates").open("a").write("x")\n')
        for name, body in {
            'initdb': 'mkdir "$2" && touch "$2/PG_VERSION"',
            'uv': '''if [ "$1" = venv ]; then
    mkdir -p "$4/bin"
    cat > "$4/bin/python" <<'EOF'
#!/bin/sh
if [ "$1" = -I ]; then exit 0; fi
TEST_RUNTIME_PYTHON=$(basename "$(dirname "$(dirname "$0")")") exec "$TEST_PYTHON" "$@"
EOF
chmod +x "$4/bin/python"
fi
test -z "$FAIL_INSTALL"''',
        }.items():
            tool = self.home / name
            tool.write_text('#!/bin/sh\nset -e\n' + body + '\n')
            tool.chmod(0o700)

    def prepare(self, fail=''):
        return subprocess.run(['/bin/sh', 'prepare-local.sh'], cwd=self.root, capture_output=True,
                              env=dict(PATH=str(self.home) + ':/usr/bin:/bin', HOME=str(self.home),
                                       TEST_PYTHON=sys.executable, FAIL_INSTALL=fail),
                              text=True, timeout=30)

    def test_prepare_retries_and_refuses_stage_drift_before_update(self):
        self.assertNotEqual(self.prepare('yes').returncode, 0)
        self.assertFalse((self.root / 'updates').exists())
        self.assertFalse(self.stage.exists())
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        files = list(self.stage.iterdir())
        self.assertEqual({f.name for f in files}, {p.name for p in SOURCE.glob('local.opencodestack.*.plist')})
        before = {f: f.stat().st_mtime_ns for f in files}
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, {f: f.stat().st_mtime_ns for f in files})
        updates = (self.root / 'updates').read_bytes()
        files[0].write_bytes(b'local edits')
        self.assertNotEqual(self.prepare().returncode, 0)
        self.assertEqual(files[0].read_bytes(), b'local edits')
        self.assertEqual((self.root / 'updates').read_bytes(), updates)
        self.assertEqual(self.sentinel.read_bytes(), b'previous job')

    def test_existing_runtime_link_is_not_followed(self):
        (self.root / 'runtime').symlink_to(self.home)
        self.assertNotEqual(self.prepare().returncode, 0)
        self.assertFalse((self.root / 'updates').exists())
        self.assertFalse(self.stage.exists())
