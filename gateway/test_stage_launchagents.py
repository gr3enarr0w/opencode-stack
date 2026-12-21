from hashlib import sha256
import json
import os
import stat
import plistlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import stage_launchagents

SCRIPT = Path(__file__).with_name('stage_launchagents.py')

class StageTests(unittest.TestCase):
    def test_repository_templates_render_all_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / 'stage'
            result = subprocess.run([sys.executable, SCRIPT, '--gateway', SCRIPT.parent.resolve(),
                                     '--destination', destination], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            templates = list(SCRIPT.parent.glob('local.opencodestack.*.plist'))
            self.assertEqual(len(list(destination.iterdir())), len(templates))
            for output in destination.iterdir():
                self.assertNotIn(b'__OPENCODE_STACK_GATEWAY__', output.read_bytes())
                self.assertEqual(plistlib.loads(output.read_bytes())['Label'], output.stem)

    def test_record_ownership_writes_private_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'stage'
            result = subprocess.run([sys.executable, SCRIPT, '--gateway', SCRIPT.parent.resolve(),
                                     '--destination', target, '--record-ownership'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = target.with_name('stage.ownership.json')
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            expected = {p.name: sha256(p.read_bytes()).hexdigest() for p in target.iterdir()}
            self.assertTrue(expected)
            self.assertEqual(json.loads(record.read_text()), {'jobs': expected})

    def test_record_ownership_refuses_matching_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = SCRIPT.parent.resolve()
            target = Path(tmp) / 'stage'
            stage_launchagents.stage(gateway, target)
            before = {p.name: p.read_bytes() for p in target.iterdir()}
            with self.assertRaises(FileExistsError):
                stage_launchagents.stage(gateway, target, record_ownership=True)
            for mode in ('check', 'reuse_matching'):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'fresh'):
                    stage_launchagents.stage(gateway, target, record_ownership=True, **{mode: True})
            self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, before)
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_record_ownership_refuses_existing_file_or_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = SCRIPT.parent.resolve()
            target = Path(tmp) / 'stage'
            record = target.with_name('stage.ownership.json')
            record.write_text('keep')
            with self.assertRaises(FileExistsError):
                stage_launchagents.stage(gateway, target, record_ownership=True)
            self.assertEqual(record.read_text(), 'keep')
            self.assertFalse(target.exists())

            missing = target.with_name('missing')
            record.unlink()
            record.symlink_to(missing)
            with self.assertRaises(FileExistsError):
                stage_launchagents.stage(gateway, target, record_ownership=True)
            self.assertEqual(record.readlink(), missing)
            self.assertFalse(missing.exists())
            self.assertFalse(target.exists())

    def test_stage_and_refuse_existing_or_bad_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway = root / 'gateway & special'
            gateway.mkdir()
            template = gateway / 'local.opencodestack.test.plist'
            template.write_bytes(plistlib.dumps({'Label': template.stem, 'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run.sh']}))
            target = root / 'stage'
            def run():
                return subprocess.run([sys.executable, SCRIPT, '--gateway', gateway, '--destination', target], capture_output=True, text=True)
            self.assertEqual(run().returncode, 0)
            output = target / template.name
            self.assertEqual(plistlib.loads(output.read_bytes())['ProgramArguments'][1], str(gateway / 'run.sh'))
            before = output.read_bytes()
            self.assertNotEqual(run().returncode, 0)
            self.assertEqual(output.read_bytes(), before)
            template.write_bytes(b'bad plist')
            other = root / 'other'
            result = subprocess.run([sys.executable, SCRIPT, '--gateway', gateway, '--destination', other], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(other.exists())

    def test_linked_ancestors_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / 'real'
            (real / 'parent').mkdir(parents=True)
            link = root / 'link'
            link.symlink_to(real, target_is_directory=True)
            for gateway, target in ((SCRIPT.parent.resolve(), link / 'parent/stage'),
                                    (link / 'parent', root / 'stage')):
                result = subprocess.run([sys.executable, SCRIPT, '--gateway', gateway,
                                         '--destination', target], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
            self.assertFalse((real / 'parent/stage').exists())
            self.assertFalse((root / 'stage').exists())

    def test_write_failure_cleans_only_created_stage_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'stage'
            sentinel = root / 'unrelated'
            sentinel.write_text('keep')
            with patch.object(stage_launchagents.os, 'fdopen', side_effect=OSError('fixture failure')):
                with self.assertRaises(OSError):
                    stage_launchagents.stage(SCRIPT.parent.resolve(), target)
            self.assertFalse(target.exists())
            self.assertEqual(sentinel.read_text(), 'keep')
            self.assertGreater(stage_launchagents.stage(SCRIPT.parent.resolve(), target), 0)

    def test_linked_staging_parent_is_refused_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = root / 'live'
            live.mkdir()
            link = root / 'alias'
            link.symlink_to(live, target_is_directory=True)
            result = subprocess.run([sys.executable, SCRIPT, '--gateway', SCRIPT.parent.resolve(),
                                     '--destination', link / 'new'], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(live.iterdir()), [])

    def test_check_and_reuse_reject_extra_missing_or_linked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = SCRIPT.parent.resolve()
            target = Path(tmp) / 'stage'
            stage_launchagents.stage(gateway, target, check=True)
            self.assertFalse(target.exists())
            stage_launchagents.stage(gateway, target, reuse_matching=True)
            output = next(target.iterdir())
            moved = Path(tmp) / 'saved'
            extra = target / 'unmanaged'
            extra.write_text('keep')
            with self.assertRaises(ValueError):
                stage_launchagents.stage(gateway, target, reuse_matching=True)
            self.assertEqual(extra.read_text(), 'keep')
            extra.unlink()
            output.rename(moved)
            with self.assertRaises(ValueError):
                stage_launchagents.stage(gateway, target, check=True)
            output.symlink_to(moved)
            with self.assertRaises(ValueError):
                stage_launchagents.stage(gateway, target, reuse_matching=True)
            self.assertTrue(output.is_symlink())

    def test_check_and_reuse_reject_untrusted_ownership_or_write_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = SCRIPT.parent.resolve()
            target = Path(tmp) / 'stage'
            stage_launchagents.stage(gateway, target)
            output = next(target.iterdir())
            content = output.read_bytes()
            original_fstat = os.fstat
            for path in (target, output):
                original = path.stat()
                for bit in (stat.S_IWGRP, stat.S_IWOTH):
                    path.chmod(stat.S_IMODE(original.st_mode) | bit)
                    for mode in ('check', 'reuse_matching'):
                        with self.subTest(path=path.name, bit=bit, mode=mode):
                            with self.assertRaisesRegex(ValueError, 'unsafe'):
                                stage_launchagents.stage(gateway, target, **{mode: True})
                            self.assertTrue(path.stat().st_mode & bit)
                    path.chmod(stat.S_IMODE(original.st_mode))

                def foreign_owner(fd):
                    info = original_fstat(fd)
                    if os.path.samestat(info, original):
                        fields = list(info)
                        fields[stat.ST_UID] = os.geteuid() + 1
                        return os.stat_result(fields)
                    return info

                with patch.object(stage_launchagents.os, 'fstat', side_effect=foreign_owner):
                    with self.assertRaisesRegex(ValueError, 'unsafe'):
                        stage_launchagents.stage(gateway, target, reuse_matching=True)
            self.assertEqual(output.read_bytes(), content)
            stage_launchagents.stage(gateway, target, reuse_matching=True)
