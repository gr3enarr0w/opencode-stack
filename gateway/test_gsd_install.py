"""Offline tests for isolated, opt-in GSD Core payload provisioning."""

import base64
from hashlib import sha512
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile
import unittest
from unittest import mock

import gsd_install

PINNED_INTEGRITY = (
    "sha512-de8Ou9DbGFVUjfL2Jq6wA9RYPeD1DhthDyLUH8EgftJmcCPpmSKGkmxHv6bAqn5k4v/"
    "9rHijbd4xdvPz8Li7Yg=="
)


def integrity_for(data):
    return "sha512-" + base64.b64encode(sha512(data).digest()).decode("ascii")


def make_tar(files=None, *, version="1.26.0", package_name=gsd_install.PACKAGE, extra=()):
    if files is None:
        files = {
            "package.json": json.dumps({
                "name": package_name,
                "version": version,
                "scripts": {"postinstall": "node bin/install.js"},
            }),
            "bin/install.js": "#!/usr/bin/env node\n// must never run\n",
            "commands/plan.md": "# Plan workflow\n",
            "workflows/execute.md": "# Execute workflow\n",
            "skills/gsd/SKILL.md": "# GSD skill\n",
        }
    elif "package.json" not in files:
        files = dict(files)
        files["package.json"] = json.dumps({"name": package_name, "version": version})

    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        root = tarfile.TarInfo("package/")
        root.type = tarfile.DIRTYPE
        root.mode = 0o755
        archive.addfile(root)
        for name, content in sorted(files.items()):
            data = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo("package/" + name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".js") else 0o644
            archive.addfile(info, io.BytesIO(data))
        for info, content in extra:
            archive.addfile(info, io.BytesIO(content) if content is not None else None)
    return stream.getvalue()


def tar_info(name, *, kind=tarfile.REGTYPE, linkname="", content=b"x"):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    info.mode = 0o644
    info.size = len(content) if kind in (tarfile.REGTYPE, tarfile.AREGTYPE) else 0
    return info, content if kind in (tarfile.REGTYPE, tarfile.AREGTYPE) else None


class GsdInstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir(mode=0o700)
        self.open_config = self.project / "opencode.json"
        self.open_config.write_text('{"model":"local-gateway/auto"}\n', encoding="utf-8")
        self.open_config.chmod(0o600)
        self.third_party = self.project / "skills" / "third-party"
        self.third_party.mkdir(parents=True, mode=0o700)
        (self.third_party / "SKILL.md").write_text("# third party\n", encoding="utf-8")
        self.parent = self.project / ".opencode"
        self.parent.mkdir(mode=0o700)
        self.target = self.parent / "gsd-core"
        self.state = gsd_install.state_path(self.target)
        self.backup = gsd_install.backup_path(self.target)

    def install_fixture(self, version="1.26.0", *, integrity=None, files=None, **kwargs):
        data = make_tar(files=files, version=version)
        expected = integrity or integrity_for(data)
        report = gsd_install.install(
            self.target, data, version=version, integrity=expected, **kwargs
        )
        return report, data, expected

    def test_pinned_constants_match_verified_npm_release(self):
        self.assertEqual(gsd_install.PACKAGE, "@opengsd/gsd-core")
        self.assertEqual(gsd_install.VERSION, "1.26.0")
        self.assertEqual(gsd_install.INTEGRITY, PINNED_INTEGRITY)
        self.assertEqual(
            gsd_install.REGISTRY_URL,
            "https://registry.npmjs.org/@opengsd/gsd-core/-/gsd-core-1.26.0.tgz",
        )

    def test_tooling_changes_registers_gsd_integration_paths(self):
        import tooling_changes
        for path in (
            "gateway/gsd_install.py",
            "gateway/test_gsd_install.py",
            "gateway/provision_mac.py",
            "gateway/test_provision_mac.py",
            "gateway/opencode/test_gsd_install_integration.py",
            "docs/gsd-install.md",
        ):
            self.assertTrue(tooling_changes.affects_cli(path), path)

    def test_clean_install_is_isolated_private_and_repeatable(self):
        before_config = self.open_config.read_bytes()
        before_skill = (self.third_party / "SKILL.md").read_bytes()
        report, data, integrity = self.install_fixture()
        self.assertTrue(report["ok"])
        self.assertEqual((report["status"], report["changed"]), ("installed", True))
        self.assertTrue((self.target / "package.json").is_file())
        self.assertEqual(
            (self.target / "commands" / "plan.md").read_text(encoding="utf-8"),
            "# Plan workflow\n",
        )
        self.assertEqual(self.open_config.read_bytes(), before_config)
        self.assertEqual((self.third_party / "SKILL.md").read_bytes(), before_skill)
        installed = sorted(p.relative_to(self.parent).as_posix() for p in self.parent.rglob("*"))
        self.assertEqual(
            installed,
            sorted([
                ".gsd-core.gsd-core.json",
                "gsd-core",
                "gsd-core/bin",
                "gsd-core/bin/install.js",
                "gsd-core/commands",
                "gsd-core/commands/plan.md",
                "gsd-core/package.json",
                "gsd-core/skills",
                "gsd-core/skills/gsd",
                "gsd-core/skills/gsd/SKILL.md",
                "gsd-core/workflows",
                "gsd-core/workflows/execute.md",
            ]),
        )
        for path in self.target.rglob("*"):
            mode = stat.S_IMODE(path.stat().st_mode)
            if path.is_dir():
                self.assertEqual(mode, 0o700, path)
            else:
                self.assertEqual(mode, 0o600, path)
                self.assertFalse(mode & 0o111, path)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        checked = gsd_install.check(self.target, version="1.26.0", integrity=integrity)
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["status"], "current")
        before_state = self.state.read_bytes()
        repeated = gsd_install.install(
            self.target, data, version="1.26.0", integrity=integrity
        )
        self.assertEqual((repeated["status"], repeated["changed"]), ("current", False))
        self.assertEqual(self.state.read_bytes(), before_state)
        self.assertFalse(self.backup.exists())

    def test_tarball_path_and_downloader_without_running_npm(self):
        data = make_tar()
        integrity = integrity_for(data)
        archive = self.root / "gsd-core-1.26.0.tgz"
        archive.write_bytes(data)
        archive.chmod(0o600)
        report = gsd_install.install(
            self.target, archive, version="1.26.0", integrity=integrity
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "installed")
        with mock.patch.object(gsd_install, "fetch_tarball", return_value=data) as fetch:
            other = self.parent / "downloaded"
            report = gsd_install.install(
                other, version="1.26.0", integrity=integrity
            )
        fetch.assert_called_once_with()
        self.assertTrue(report["ok"])
        self.assertTrue((other / "package.json").is_file())

    def test_default_pin_rejects_unverified_bytes_before_extraction(self):
        data = make_tar()
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "integrity"):
            gsd_install.install(self.target, data)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.backup.exists())

    def test_repairs_drifted_and_missing_payloads(self):
        report, data, integrity = self.install_fixture()
        self.assertEqual(report["status"], "installed")
        planned = self.target / "commands" / "plan.md"
        planned.write_text("# locally edited\n", encoding="utf-8")
        checked = gsd_install.check(self.target, version="1.26.0", integrity=integrity)
        self.assertEqual(checked["status"], "drift")
        self.assertTrue(checked["repairable"])
        repaired = gsd_install.install(
            self.target, data, version="1.26.0", integrity=integrity
        )
        self.assertEqual((repaired["status"], repaired["changed"]), ("repaired", True))
        self.assertEqual(planned.read_text(encoding="utf-8"), "# Plan workflow\n")
        self.assertTrue(self.backup.is_dir())

        shutil.rmtree(self.target)
        missing = gsd_install.check(self.target, version="1.26.0", integrity=integrity)
        self.assertEqual(missing["status"], "missing")
        self.assertFalse(missing["ok"])
        self.assertTrue(missing["repairable"])
        restored = gsd_install.install(
            self.target, data, version="1.26.0", integrity=integrity
        )
        self.assertEqual(restored["status"], "repaired")
        self.assertTrue(
            gsd_install.check(self.target, version="1.26.0", integrity=integrity)["ok"]
        )

    def test_rollback_after_drift_repair_does_not_report_drift_as_pinned(self):
        _, data, integrity = self.install_fixture()
        planned = self.target / "commands" / "plan.md"
        planned.write_text("# locally edited\n", encoding="utf-8")
        repaired = gsd_install.install(
            self.target, data, version="1.26.0", integrity=integrity
        )
        self.assertEqual(repaired["status"], "repaired")
        rolled = gsd_install.rollback(self.target)
        self.assertTrue(rolled["ok"])
        self.assertEqual(planned.read_text(encoding="utf-8"), "# locally edited\n")
        checked = gsd_install.check(
            self.target, version="1.26.0", integrity=integrity
        )
        self.assertFalse(checked["ok"])
        self.assertEqual(checked["status"], "incompatible")
        self.assertTrue(checked["repairable"])
        restored = gsd_install.rollback(self.target)
        self.assertTrue(restored["ok"])
        self.assertTrue(
            gsd_install.check(self.target, version="1.26.0", integrity=integrity)["ok"]
        )
        self.assertEqual(planned.read_text(encoding="utf-8"), "# Plan workflow\n")

    def test_rollback_state_write_failure_restores_generations(self):
        self.install_fixture(version="1.26.0")
        newer_files = {
            "package.json": json.dumps({
                "name": gsd_install.PACKAGE,
                "version": "1.26.1",
            }),
            "commands/plan.md": "# New plan\n",
        }
        report, _, second_integrity = self.install_fixture(
            version="1.26.1", files=newer_files
        )
        self.assertEqual(report["status"], "repaired")
        before_state = self.state.read_bytes()
        with mock.patch.object(
            gsd_install,
            "_write_state",
            side_effect=gsd_install.GsdInstallError(
                "Cannot write managed GSD Core state."
            ),
        ):
            with self.assertRaisesRegex(gsd_install.GsdInstallError, "state"):
                gsd_install.rollback(self.target)
        self.assertEqual(self.state.read_bytes(), before_state)
        self.assertTrue(
            gsd_install.check(
                self.target, version="1.26.1", integrity=second_integrity
            )["ok"]
        )
        self.assertTrue(self.backup.is_dir())
        rolled = gsd_install.rollback(self.target)
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["version"], "1.26.0")

    def test_incompatible_version_upgrade_rollback_and_uninstall_preserve_stack(self):
        before_config = self.open_config.read_bytes()
        before_skill = (self.third_party / "SKILL.md").read_bytes()
        first, first_data, first_integrity = self.install_fixture(version="1.26.0")
        self.assertTrue(first["ok"])
        second_files = {
            "package.json": json.dumps({
                "name": gsd_install.PACKAGE,
                "version": "1.26.1",
            }),
            "commands/plan.md": "# New plan\n",
            "commands/extra.md": "# Extra\n",
        }
        second_report, second_data, second_integrity = self.install_fixture(
            version="1.26.1", files=second_files
        )
        self.assertEqual(second_report["status"], "repaired")
        self.assertEqual(second_report["version"], "1.26.1")
        incompatible = gsd_install.check(
            self.target, version="1.26.0", integrity=first_integrity
        )
        self.assertEqual(incompatible["status"], "incompatible")
        self.assertTrue(incompatible["repairable"])
        downgraded = gsd_install.install(
            self.target, first_data, version="1.26.0", integrity=first_integrity
        )
        self.assertEqual(downgraded["status"], "repaired")
        metadata = json.loads(
            (self.target / "package.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["version"], "1.26.0")
        self.assertFalse((self.target / "commands" / "extra.md").exists())
        rolled = gsd_install.rollback(self.target)
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(rolled["version"], "1.26.1")
        self.assertTrue((self.target / "commands" / "extra.md").is_file())
        self.assertTrue(
            gsd_install.check(
                self.target, version="1.26.1", integrity=second_integrity
            )["ok"]
        )
        again = gsd_install.rollback(self.target)
        self.assertEqual(again["version"], "1.26.0")
        self.assertTrue(
            gsd_install.check(
                self.target, version="1.26.0", integrity=first_integrity
            )["ok"]
        )
        removed = gsd_install.uninstall(self.target)
        self.assertTrue(removed["ok"])
        self.assertEqual((removed["status"], removed["changed"]), ("uninstalled", True))
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.open_config.read_bytes(), before_config)
        self.assertEqual((self.third_party / "SKILL.md").read_bytes(), before_skill)
        repeated = gsd_install.uninstall(self.target)
        self.assertEqual((repeated["status"], repeated["changed"]), ("absent", False))
        self.assertTrue(repeated["ok"])

    def test_project_artifacts_survive_upgrade_rollback_and_uninstall(self):
        artifacts = {
            ".git/HEAD": "ref: refs/heads/main\n",
            ".planning/PROJECT.md": "# Project\n",
            ".planning/ROADMAP.md": "# Roadmap\n",
            ".planning/phases/01/PLAN.md": "# Phase one\n",
            "docs/adr/0001.md": "# Decision\n",
            "research/notes.md": "# Research notes\n",
            "src/app.py": "print('keep')\n",
            ".opencode/agents/reviewer.md": "# Reviewer\n",
            ".opencode/settings.json": '{"keep":true}\n',
        }
        for relative, content in artifacts.items():
            path = self.project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            path.chmod(0o600)
        for directory in (
            self.project / ".git",
            self.project / ".planning",
            self.project / ".planning" / "phases",
            self.project / ".opencode",
            self.project / ".opencode" / "agents",
        ):
            directory.chmod(0o700)
        managed = (
            ".opencode/gsd-core",
            ".opencode/.gsd-core.gsd-core.json",
            ".opencode/.gsd-core.gsd-core.previous",
        )

        def snapshot(excluded=()):
            entries = {}
            for path in sorted(self.project.rglob("*")):
                relative = path.relative_to(self.project).as_posix()
                if any(
                    relative == item or relative.startswith(item + "/")
                    for item in excluded
                ):
                    continue
                mode = stat.S_IMODE(path.lstat().st_mode)
                if path.is_dir():
                    entries[relative] = ("dir", mode)
                else:
                    entries[relative] = ("file", mode, path.read_bytes())
            return entries

        before = snapshot()
        first, _, _ = self.install_fixture(version="1.26.0")
        self.assertEqual((first["status"], first["changed"]), ("installed", True))
        self.assertTrue(first["ok"])
        self.assertEqual(snapshot(managed), before)
        second_report, _, _ = self.install_fixture(version="1.26.1")
        self.assertEqual(second_report["status"], "repaired")
        self.assertEqual(snapshot(managed), before)
        rolled = gsd_install.rollback(self.target)
        self.assertEqual((rolled["status"], rolled["version"]), ("rolled_back", "1.26.0"))
        self.assertEqual(snapshot(managed), before)
        removed = gsd_install.uninstall(self.target)
        self.assertTrue(removed["ok"])
        self.assertEqual(snapshot(), before)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.backup.exists())

    def test_unmanaged_incompatible_package_is_adopted_and_foreign_dir_refused(self):
        self.target.mkdir(mode=0o700)
        (self.target / "package.json").write_text(
            json.dumps({"name": gsd_install.PACKAGE, "version": "1.25.0"}),
            encoding="utf-8",
        )
        (self.target / "old.txt").write_text("old payload\n", encoding="utf-8")
        checked = gsd_install.check(self.target)
        self.assertEqual(checked["status"], "incompatible")
        self.assertEqual(checked["version"], "1.25.0")
        self.assertTrue(checked["repairable"])
        report, data, integrity = self.install_fixture()
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "repaired")
        rolled = gsd_install.rollback(self.target)
        self.assertEqual(rolled["version"], "1.25.0")
        self.assertEqual(
            (self.target / "old.txt").read_text(encoding="utf-8"), "old payload\n"
        )

        foreign = self.parent / "foreign"
        foreign.mkdir(mode=0o700)
        (foreign / "notes.txt").write_text("keep me\n", encoding="utf-8")
        foreign_check = gsd_install.check(foreign)
        self.assertEqual(foreign_check["status"], "unmanaged")
        self.assertFalse(foreign_check["repairable"])
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "unmanaged"):
            gsd_install.install(
                foreign, data, version="1.26.0", integrity=integrity
            )
        self.assertEqual(
            (foreign / "notes.txt").read_text(encoding="utf-8"), "keep me\n"
        )

    def test_uninstall_refuses_drifted_payload_and_preserves_state(self):
        install_report, data, integrity = self.install_fixture()
        self.assertTrue(install_report["ok"])
        manual = self.target / "commands" / "plan.md"
        manual.write_text("# local work\n", encoding="utf-8")
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "differs"):
            gsd_install.uninstall(self.target)
        self.assertTrue(self.target.is_dir())
        self.assertTrue(self.state.is_file())
        self.assertEqual(manual.read_text(encoding="utf-8"), "# local work\n")

    def test_rejects_identity_mismatch_and_bad_integrity_pins(self):
        wrong_version = make_tar(version="1.26.1")
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "identity or version"):
            gsd_install.parse_payload(
                wrong_version,
                version="1.26.0",
                integrity=integrity_for(wrong_version),
            )
        wrong_name = make_tar(package_name="@example/not-gsd")
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "identity or version"):
            gsd_install.parse_payload(
                wrong_name,
                version="1.26.0",
                integrity=integrity_for(wrong_name),
            )
        valid = make_tar()
        for bad in ("sha1-abc", "sha512-not-base64!", "", None):
            with self.assertRaises(gsd_install.GsdInstallError):
                gsd_install.parse_payload(
                    valid, version="1.26.0", integrity=bad
                )
        self.assertFalse(self.target.exists())

    def test_rejects_unsafe_archive_entries_without_writing_outside_target(self):
        cases = [
            ("traversal", [tar_info("package/../evil", content=b"evil")]),
            ("absolute", [tar_info("/tmp/evil", content=b"evil")]),
            ("unexpected root", [tar_info("other/evil", content=b"evil")]),
            (
                "symlink",
                [tar_info(
                    "package/link", kind=tarfile.SYMTYPE, linkname="/etc/passwd"
                )],
            ),
            (
                "hardlink",
                [tar_info(
                    "package/hard",
                    kind=tarfile.LNKTYPE,
                    linkname="package/package.json",
                )],
            ),
            ("duplicate", [tar_info("package/package.json", content=b"{}")]),
            (
                "case collision",
                [
                    tar_info("package/Readme.md", content=b"a"),
                    tar_info("package/readme.md", content=b"b"),
                ],
            ),
        ]
        for label, extra in cases:
            with self.subTest(label=label):
                data = make_tar(extra=extra)
                target = self.parent / ("case-" + label.replace(" ", "-"))
                with self.assertRaises(gsd_install.GsdInstallError):
                    gsd_install.install(
                        target,
                        data,
                        version="1.26.0",
                        integrity=integrity_for(data),
                    )
                self.assertFalse(target.exists())
                self.assertFalse(gsd_install.state_path(target).exists())
        self.assertFalse((self.parent / "evil").exists())
        self.assertFalse((self.parent / "tmp").exists())

    def test_rejects_missing_package_metadata(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            info = tarfile.TarInfo("package/readme.md")
            data = b"# readme\n"
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
        raw = stream.getvalue()
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "package.json"):
            gsd_install.parse_payload(
                raw, version="1.26.0", integrity=integrity_for(raw)
            )

    def test_refuses_symlinked_target_state_and_parent(self):
        victim = self.parent / "victim"
        victim.mkdir(mode=0o700)
        marker = victim / "notes.txt"
        marker.write_text("untouched\n", encoding="utf-8")
        self.target.symlink_to(victim, target_is_directory=True)
        data = make_tar()
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "safe directory"):
            gsd_install.install(
                self.target,
                data,
                version="1.26.0",
                integrity=integrity_for(data),
            )
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(marker.read_text(encoding="utf-8"), "untouched\n")
        self.target.unlink()

        state_victim = self.parent / "state-victim.json"
        state_victim.write_text("untouched state\n", encoding="utf-8")
        state_victim.chmod(0o600)
        self.state.symlink_to(state_victim)
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "state file is unsafe"):
            gsd_install.install(
                self.target,
                data,
                version="1.26.0",
                integrity=integrity_for(data),
            )
        self.assertEqual(state_victim.read_text(encoding="utf-8"), "untouched state\n")
        self.assertFalse(self.target.exists())
        self.state.unlink()

        real_parent = self.project / "real-parent"
        real_parent.mkdir(mode=0o700)
        alias = self.project / "linked-parent"
        alias.symlink_to(real_parent, target_is_directory=True)
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "parent directory"):
            gsd_install.install(
                alias / "gsd-core",
                data,
                version="1.26.0",
                integrity=integrity_for(data),
            )
        self.assertEqual(list(real_parent.iterdir()), [])

    def test_rejects_symlink_and_hardlink_archive_files_at_path(self):
        data = make_tar()
        integrity = integrity_for(data)
        archive = self.root / "linked.tgz"
        archive.write_bytes(data)
        archive.chmod(0o600)
        alias = self.root / "alias.tgz"
        alias.symlink_to(archive)
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "regular package archive"):
            gsd_install.install(
                self.target, alias, version="1.26.0", integrity=integrity
            )
        hard = self.root / "hard.tgz"
        os.link(archive, hard)
        with self.assertRaisesRegex(gsd_install.GsdInstallError, "regular package archive"):
            gsd_install.install(
                self.target, hard, version="1.26.0", integrity=integrity
            )
        self.assertFalse(self.target.exists())
