"""Regression tests for isolated gateway provisioning staging."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import provision_mac


class ProvisionStagingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / 'home'
        self.home.mkdir(mode=0o700)
        self.rex = self.home / '.config/rex'
        self.rex.mkdir(parents=True, mode=0o700)
        self.rex.parent.chmod(0o700)
        self.staging = self.rex / provision_mac.COPY_STAGING
        self.staging.mkdir(mode=0o700)
        self.sentinel = self.staging / 'keep'
        self.sentinel.write_text('keep', encoding='utf-8')
        self.sentinel.chmod(0o600)
        self.source = Path(provision_mac.__file__).resolve().parent

    def assert_existing_staging_preserved(self, expected_directories=()):
        self.assertTrue(self.staging.is_dir())
        self.assertFalse(self.staging.is_symlink())
        self.assertEqual(self.sentinel.read_text(encoding='utf-8'), 'keep')
        self.assertCountEqual(list(self.rex.iterdir()), [self.staging, *expected_directories])

    def test_copy_keeps_unrelated_existing_staging_directory(self):
        self.assertEqual(provision_mac.copy_installed_source(self.source, self.home), 'copied')
        destination = self.home / provision_mac.GATEWAY_REL
        self.assert_existing_staging_preserved([destination])
        self.assertTrue((destination / provision_mac.SOURCE_MANIFEST).is_file())

    def test_failure_cleans_only_own_staging_and_keeps_unrelated_data(self):
        with patch('provision_mac.os.rename', side_effect=OSError('blocked')):
            with self.assertRaises(provision_mac.ProvisionError):
                provision_mac.copy_installed_source(self.source, self.home)
        self.assert_existing_staging_preserved()
        self.assertFalse((self.home / provision_mac.GATEWAY_REL).exists())
