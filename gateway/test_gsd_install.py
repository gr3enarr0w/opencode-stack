"""Offline tests for isolated, opt-in GSD Core payload provisioning."""

import base64
from contextlib import redirect_stderr, redirect_stdout
import copy
from hashlib import sha512
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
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


def company_client():
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": "local-gateway/auto",
        "default_agent": "orchestrator",
        "providers": {
            "local-gateway": {
                "name": "Local Gateway",
                "env": ["OPENCODE_GATEWAY_KEY"],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {
                    "baseURL": "http://127.0.0.1:4412/v1",
                    "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
                },
                "models": {
                    "auto": {"name": "Auto"},
                    "work": {"name": "Work"},
                    "company": {"name": "Company Model"},
                },
            }
        },
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
        ],
        "agents": {
            "orchestrator": {"mode": "primary"},
            "general": {"model": "local-gateway/auto"},
            "explore": {"model": "local-gateway/auto"},
        },
        "mcp": {"servers": {}},
        "enabled_providers": ["local-gateway"],
    }


def company_gateway():
    params = {
        "model": "openai/company-model",
        "api_base": "https://company.example/v1",
        "api_key": "os.environ/COMPANY_KEY",
    }
    return {
        "model_list": [
            {"model_name": "company", "litellm_params": dict(params)},
            {"model_name": "work", "litellm_params": dict(params)},
            {"model_name": "auto", "litellm_params": dict(params)},
        ],
        "router_settings": {"model_group_alias": {"work": "auto"}},
        "general_settings": {
            "master_key": "os.environ/LITELLM_MASTER_KEY",
            "database_url": "os.environ/DATABASE_URL",
        },
        "mcp_servers": {},
    }


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def session_message(mid, sid, created, role, *, agent=None, provider=None, model=None):
    data = {
        "id": mid,
        "sessionID": sid,
        "role": role,
        "time": {"created": created},
        "text": "PRIVATE-PROMPT-" + mid,
    }
    if agent is not None:
        data["agent"] = agent
    if role == "user":
        if provider is not None or model is not None:
            data["model"] = {"providerID": provider, "modelID": model}
    else:
        if provider is not None:
            data["providerID"] = provider
        if model is not None:
            data["modelID"] = model
    return (mid, sid, created, json.dumps(data))


def nested_session_message(mid, sid, created, role, *, agent=None, provider=None,
                           model=None):
    data = {
        "id": mid,
        "sessionID": sid,
        "role": role,
        "time": {"created": created},
        "content": [{"type": "text", "text": "PRIVATE-PROMPT-" + mid}],
        "metadata": {},
    }
    if agent is not None:
        data["metadata"]["agent"] = {"id": agent, "name": agent}
    if provider is not None or model is not None:
        data["metadata"]["model"] = {"providerID": provider, "id": model}
    return (mid, sid, created, json.dumps(data))


def write_session_db(path, *, sessions=(), messages=(), parts=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE session "
            "(id TEXT PRIMARY KEY, parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
        )
        connection.execute(
            "CREATE TABLE session_message "
            "(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
        )
        connection.execute(
            "CREATE TABLE session_part "
            "(id TEXT PRIMARY KEY, session_id TEXT, data TEXT)"
        )
        connection.executemany(
            "INSERT INTO session VALUES (?, ?, ?, ?)", list(sessions)
        )
        connection.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?)", list(messages)
        )
        connection.executemany(
            "INSERT INTO session_part VALUES (?, ?, ?)",
            [
                (pid, sid, json.dumps(data) if isinstance(data, dict) else data)
                for pid, sid, data in parts
            ],
        )
    path.chmod(0o600)


def tree_snapshot(root):
    entries = {}
    for path in sorted(Path(root).rglob("*")):
        relative = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(path.lstat().st_mode)
        if path.is_dir():
            entries[relative] = ("dir", mode)
        elif path.is_file():
            entries[relative] = ("file", mode, path.read_bytes())
        else:
            entries[relative] = ("other", mode)
    return entries


class CompanyConfigCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.client_path = self.root / "opencode.json"
        self.gateway_path = self.root / "litellm.json"

    def write_company_files(self, client=None, gateway=None):
        write_json(self.client_path, company_client() if client is None else client)
        write_json(self.gateway_path, company_gateway() if gateway is None else gateway)

    def test_validate_company_config_accepts_company_only_shape_without_leaking_secrets(self):
        client = company_client()
        gateway = company_gateway()
        client["providers"]["local-gateway"]["settings"]["unusedSecret"] = "CLIENT-SECRET-VALUE"
        gateway["general_settings"]["master_key"] = "MASTER-SECRET-VALUE"
        gateway["model_list"][0]["litellm_params"]["api_key"] = "os.environ/COMPANY_KEY"
        gateway["model_list"][0]["extra"] = "GATEWAY-SECRET-VALUE"
        report = gsd_install.validate_company_config(
            client, gateway, expected_models={"auto", "work", "company"}
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["mode"], "company-only-config-check")
        self.assertTrue(report["read_only"])
        self.assertEqual(report["failures"], [])
        self.assertTrue(all(report["checks"].values()))
        self.assertEqual(report["observed"], {
            "default_agent": "orchestrator",
            "model": "local-gateway/auto",
            "providers": ["local-gateway"],
            "models": ["auto", "company", "work"],
            "gateway_models": ["auto", "company", "work"],
        })
        serialized = json.dumps(report)
        for secret in ("CLIENT-SECRET-VALUE", "MASTER-SECRET-VALUE", "GATEWAY-SECRET-VALUE"):
            self.assertNotIn(secret, serialized)

    def test_validate_company_config_reports_precise_failures(self):
        cases = (
            ("default agent", lambda c, g: c.update(default_agent="build"),
             "client_default", "client_default_agent"),
            ("default model", lambda c, g: c.update(model="local-gateway/work"),
             "client_model", "client_model"),
            ("orchestrator mode",
             lambda c, g: c["agents"]["orchestrator"].update(mode="subagent"),
             "orchestrator_primary", "orchestrator_primary"),
            ("orchestrator model",
             lambda c, g: c["agents"]["orchestrator"].update(model="local-orchestrator/lead"),
             "orchestrator_primary", "orchestrator_model"),
            ("worker model",
             lambda c, g: c["agents"]["general"].update(model="local-gateway/work"),
             "worker_models", "worker_model"),
            ("missing worker", lambda c, g: c["agents"].pop("explore"),
             "worker_models", "worker_model"),
            ("extra provider",
             lambda c, g: c["providers"].update(anthropic={"name": "Other"}),
             "company_provider", "client_providers"),
            ("forge provider",
             lambda c, g: c["providers"].update(forge={"name": "Forge"}),
             "no_forge", "forge_reference"),
            ("agent other provider",
             lambda c, g: c["agents"].update(helper={"model": "local-orchestrator/lead"}),
             "company_provider", "agent_model"),
            ("agent unknown alias",
             lambda c, g: c["agents"].update(helper={"model": "local-gateway/missing"}),
             "company_provider", "agent_model"),
            ("extra enabled provider",
             lambda c, g: c.update(enabled_providers=["local-gateway", "other"]),
             "company_provider", "client_enabled_providers"),
            ("missing policy allow",
             lambda c, g: c["policies"].pop(),
             "provider_policies", "provider_policies"),
            ("wrong policy resource",
             lambda c, g: c["policies"][1].update(resource="*"),
             "provider_policies", "provider_policies"),
            ("client mcp server",
             lambda c, g: c["mcp"]["servers"].update(company_tool={"type": "remote"}),
             "mcp_empty", "client_mcp"),
            ("gateway mcp server",
             lambda c, g: g.update(mcp_servers={"company": {"url": "https://company.example"}}),
             "gateway_mcp", "gateway_mcp"),
            ("gateway insecure endpoint",
             lambda c, g: g["model_list"][0]["litellm_params"].update(
                 api_base="http://company.example/v1"),
             "gateway_deployments", "gateway_deployments"),
            ("gateway missing auto",
             lambda c, g: g["model_list"].pop(2),
             "gateway_deployments", "gateway_deployments"),
            ("gateway duplicate alias",
             lambda c, g: g["model_list"].append(copy.deepcopy(g["model_list"][0])),
             "gateway_deployments", "gateway_deployments"),
            ("gateway invalid model",
             lambda c, g: g["model_list"][0]["litellm_params"].update(model=""),
             "gateway_deployments", "gateway_deployments"),
            ("gateway forge reference",
             lambda c, g: g["model_list"][0].update(model_name="forge-model"),
             "no_forge", "forge_reference"),
        )
        for name, mutate, failed_check, failure in cases:
            with self.subTest(name=name):
                client, gateway = company_client(), company_gateway()
                mutate(client, gateway)
                report = gsd_install.validate_company_config(client, gateway)
                self.assertFalse(report["ok"], report)
                self.assertFalse(report["checks"][failed_check], report)
                self.assertIn(failure, report["failures"])
                self.assertTrue(report["read_only"])

    def test_validate_company_config_checks_exact_roster_and_inputs(self):
        report = gsd_install.validate_company_config(
            company_client(), company_gateway(), expected_models=("auto", "work")
        )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["company_roster"])
        self.assertIn("gateway_model_roster", report["failures"])

        for expected in ("auto", ["auto", "bad alias"], [], [1]):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                gsd_install.validate_company_config(
                    company_client(), company_gateway(), expected_models=expected
                )

    def test_check_company_config_uses_safe_defaults_and_fallback(self):
        home = self.root / "home"
        client_file = home / ".config" / "opencode" / "opencode.json"
        gateway_dir = home / ".config" / "rex" / "gateway"
        runtime = gateway_dir / "runtime" / "profile-litellm.json"
        legacy = gateway_dir / "litellm.json"
        write_json(client_file, company_client())
        write_json(runtime, company_gateway())
        wrong_gateway = company_gateway()
        wrong_gateway["model_list"][0]["litellm_params"]["api_base"] = "http://bad.example/v1"
        write_json(legacy, wrong_gateway)
        before = tree_snapshot(self.root)
        report = gsd_install.check_company_config(
            home=home, environ={"HOME": str(home)}
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(tree_snapshot(self.root), before)

        runtime.unlink()
        fallback = gsd_install.check_company_config(
            home=home, environ={"HOME": str(home)}
        )
        self.assertFalse(fallback["ok"])
        self.assertIn("gateway_deployments", fallback["failures"])
        self.assertNotIn("missing_gateway_config", fallback["failures"])

        override = self.root / "override" / "opencode.json"
        override_gateway = self.root / "other-litellm.json"
        write_json(override, company_client())
        write_json(override_gateway, company_gateway())
        write_json(client_file, {"default_agent": "wrong"})
        overridden = gsd_install.check_company_config(
            gateway_path=override_gateway,
            home=home,
            environ={"HOME": str(home), "OPENCODE_CONFIG": str(override)},
        )
        self.assertTrue(overridden["ok"], overridden)

        xdg = self.root / "xdg"
        write_json(xdg / "opencode" / "opencode.json", company_client())
        xdg_report = gsd_install.check_company_config(
            gateway_path=self.gateway_path,
            home=home,
            environ={"HOME": str(home), "XDG_CONFIG_HOME": str(xdg)},
        )
        self.assertFalse(xdg_report["ok"])
        self.assertIn("missing_gateway_config", xdg_report["failures"])

        write_json(runtime, company_gateway())
        xdg_report = gsd_install.check_company_config(
            home=home,
            environ={"HOME": str(home), "XDG_CONFIG_HOME": str(xdg)},
        )
        self.assertTrue(xdg_report["ok"], xdg_report)

    def test_check_company_config_handles_missing_malformed_unsafe_and_large_files(self):
        missing = gsd_install.check_company_config(self.client_path, self.gateway_path)
        self.assertFalse(missing["ok"])
        self.assertEqual(
            missing["failures"],
            ["missing_client_config", "missing_gateway_config"],
        )
        self.assertTrue(all(not value for value in missing["checks"].values()))

        self.client_path.write_text("{bad", encoding="utf-8")
        write_json(self.gateway_path, company_gateway())
        malformed = gsd_install.check_company_config(self.client_path, self.gateway_path)
        self.assertIn("invalid_client_config", malformed["failures"])

        self.client_path.write_text('{"model":"a","model":"b"}', encoding="utf-8")
        duplicate = gsd_install.check_company_config(self.client_path, self.gateway_path)
        self.assertIn("invalid_client_config", duplicate["failures"])

        victim = self.root / "victim.json"
        write_json(victim, company_client())
        self.client_path.unlink()
        self.client_path.symlink_to(victim)
        symlink = gsd_install.check_company_config(self.client_path, self.gateway_path)
        self.assertIn("unsafe_client_config", symlink["failures"])

        self.client_path.unlink()
        self.client_path.mkdir()
        directory = gsd_install.check_company_config(self.client_path, self.gateway_path)
        self.assertIn("unsafe_client_config", directory["failures"])

        self.client_path.rmdir()
        write_json(self.client_path, company_client())
        gateway_list = self.root / "gateway-list.json"
        gateway_list.write_text("[]\n", encoding="utf-8")
        non_object = gsd_install.check_company_config(self.client_path, gateway_list)
        self.assertFalse(non_object["ok"])
        self.assertIn("invalid_gateway_config", non_object["failures"])

        with mock.patch.object(gsd_install, "_MAX_CONFIG", 64):
            oversized = gsd_install.check_company_config(
                self.client_path, self.gateway_path
            )
        self.assertIn("invalid_client_config", oversized["failures"])
        self.assertTrue(victim.exists())

    def test_cli_company_check_reports_json_and_validates_usage(self):
        self.write_company_files()
        gateway = company_gateway()
        gateway["general_settings"]["master_key"] = "MASTER-SECRET-VALUE"
        write_json(self.gateway_path, gateway)
        output = io.StringIO()
        with redirect_stdout(output):
            code = gsd_install.main([
                "check-company",
                "--config", str(self.client_path),
                "--gateway", str(self.gateway_path),
                "--model-alias", "auto",
                "--model-alias", "work",
                "--model-alias", "company",
            ])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ok"])
        self.assertTrue(report["read_only"])
        self.assertNotIn("MASTER-SECRET-VALUE", output.getvalue())

        bad_client = company_client()
        bad_client["default_agent"] = "build"
        write_json(self.client_path, bad_client)
        output = io.StringIO()
        with redirect_stdout(output):
            code = gsd_install.main([
                "check-company",
                "--config", str(self.client_path),
                "--gateway", str(self.gateway_path),
            ])
        self.assertEqual(code, 1)
        report = json.loads(output.getvalue())
        self.assertFalse(report["ok"])
        self.assertIn("client_default_agent", report["failures"])

        invalid = (
            ["check"],
            ["install"],
            ["check-company", "--target", str(self.root)],
            ["check-company", "--config", str(self.client_path), "--target", str(self.root)],
            ["check-company", "--database", str(self.root / "opencode.db")],
            ["check-desktop", "--target", str(self.root)],
            ["check", "--target", str(self.root / "target"), "--config", str(self.client_path)],
            ["check", "--target", str(self.root / "target"), "--tarball", str(self.root)],
        )
        for argv in invalid:
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised:
                with redirect_stderr(io.StringIO()):
                    gsd_install.main(argv)
            self.assertEqual(raised.exception.code, 2)


class DesktopSessionCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.client_path = self.root / "opencode.json"
        self.gateway_path = self.root / "litellm.json"
        write_json(self.client_path, company_client())
        write_json(self.gateway_path, company_gateway())
        self.database = self.root / "data" / "opencode" / "opencode.db"

    def check(self, **kwargs):
        arguments = {
            "config_path": self.client_path,
            "gateway_path": self.gateway_path,
            "database_path": self.database,
        }
        arguments.update(kwargs)
        return gsd_install.check_desktop_session(**arguments)

    def test_check_desktop_session_verifies_latest_root_and_is_read_only(self):
        write_session_db(
            self.database,
            sessions=(
                ("ses_old", None, 100, 100),
                ("ses_new", None, 200, 300),
                ("ses_child", "ses_new", 400, 450),
            ),
            messages=(
                session_message(
                    "msg_old_user", "ses_old", 110, "user",
                    agent="general", provider="local-gateway", model="work",
                ),
                session_message(
                    "msg_old_assistant", "ses_old", 120, "assistant",
                    provider="local-gateway", model="work",
                ),
                session_message(
                    "msg_new_user", "ses_new", 210, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_new_assistant_1", "ses_new", 220, "assistant",
                    provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_new_assistant_2", "ses_new", 230, "assistant",
                    provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_child_user", "ses_child", 410, "user",
                    agent="general", provider="local-gateway", model="work",
                ),
                session_message(
                    "msg_child_assistant", "ses_child", 420, "assistant",
                    provider="local-gateway", model="work",
                ),
            ),
            parts=(
                ("prt_1", "ses_new", {
                    "type": "text",
                    "sessionID": "ses_new",
                    "text": "PRIVATE-PART-TEXT",
                }),
            ),
        )
        before = tree_snapshot(self.root)
        report = self.check(expected_models={"auto", "work", "company"})
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["mode"], "desktop-session-check")
        self.assertTrue(report["read_only"])
        self.assertTrue(all(report["checks"].values()))
        self.assertEqual(report["failures"], [])
        self.assertTrue(report["company"]["ok"])
        self.assertEqual(report["session"], {
            "store_present": True,
            "session_found": True,
            "user_messages": 1,
            "assistant_messages": 2,
            "agent": "orchestrator",
            "provider": "local-gateway",
            "model": "auto",
        })
        serialized = json.dumps(report)
        for private in ("PRIVATE-PROMPT-", "PRIVATE-PART-TEXT"):
            self.assertNotIn(private, serialized)
        self.assertEqual(tree_snapshot(self.root), before)

    def test_check_desktop_session_uses_safe_default_paths(self):
        home = self.root / "home"
        write_json(home / ".config" / "opencode" / "opencode.json", company_client())
        write_json(
            home / ".config" / "rex" / "gateway" / "litellm.json", company_gateway()
        )
        database = home / ".local" / "share" / "opencode" / "opencode.db"
        write_session_db(
            database,
            sessions=(("ses_default", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_default", 120, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_assistant", "ses_default", 130, "assistant",
                    provider="local-gateway", model="auto",
                ),
            ),
        )
        before = tree_snapshot(home)
        report = gsd_install.check_desktop_session(
            home=home, environ={"HOME": str(home)}
        )
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["session"]["session_found"])
        self.assertEqual(tree_snapshot(home), before)

        xdg_home = self.root / "xdg-home"
        xdg_data = self.root / "xdg-data"
        write_json(xdg_home / ".config" / "opencode" / "opencode.json", company_client())
        write_json(
            xdg_home / ".config" / "rex" / "gateway" / "runtime" / "profile-litellm.json",
            company_gateway(),
        )
        xdg_database = xdg_data / "opencode" / "opencode.db"
        write_session_db(
            xdg_database,
            sessions=(("ses_xdg", None, 100, 200),),
            messages=(
                session_message(
                    "msg_xdg_user", "ses_xdg", 120, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_xdg_assistant", "ses_xdg", 130, "assistant",
                    provider="local-gateway", model="auto",
                ),
            ),
        )
        xdg_report = gsd_install.check_desktop_session(
            home=xdg_home,
            environ={
                "HOME": str(xdg_home),
                "XDG_DATA_HOME": str(xdg_data),
            },
        )
        self.assertTrue(xdg_report["ok"], xdg_report)

    def test_check_desktop_session_rejects_wrong_agent_or_model(self):
        write_session_db(
            self.database,
            sessions=(("ses_bad", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_bad", 110, "user",
                    agent="general", provider="local-gateway", model="work",
                ),
                session_message(
                    "msg_assistant", "ses_bad", 120, "assistant",
                    provider="local-gateway", model="work",
                ),
            ),
        )
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["session_agent"])
        self.assertFalse(report["checks"]["session_model"])
        self.assertFalse(report["checks"]["session_assistant_model"])
        self.assertIn("session_agent", report["failures"])
        self.assertIn("session_model", report["failures"])
        self.assertIn("session_assistant_model", report["failures"])
        self.assertEqual(report["session"]["agent"], "general")
        self.assertEqual(report["session"]["model"], "work")

        selected = self.check(session_id="ses_bad")
        self.assertFalse(selected["ok"])
        self.assertIn("session_agent", selected["failures"])

    def test_check_desktop_session_requires_matching_assistant_after_user(self):
        write_session_db(
            self.database,
            sessions=(("ses_model", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_model", 110, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_assistant", "ses_model", 120, "assistant",
                    provider="local-gateway", model="work",
                ),
            ),
        )
        wrong_assistant = self.check()
        self.assertFalse(wrong_assistant["ok"])
        self.assertTrue(wrong_assistant["checks"]["session_agent"])
        self.assertTrue(wrong_assistant["checks"]["session_model"])
        self.assertFalse(wrong_assistant["checks"]["session_assistant_model"])
        self.assertIn("session_assistant_model", wrong_assistant["failures"])

        write_session_db(
            self.database,
            sessions=(("ses_model", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_model", 110, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
            ),
        )
        pending = self.check()
        self.assertFalse(pending["ok"])
        self.assertFalse(pending["checks"]["session_assistant_model"])
        self.assertIn("session_assistant_model", pending["failures"])

    def test_check_desktop_session_missing_malformed_symlink_and_selection_failures(self):
        missing = self.check()
        self.assertFalse(missing["ok"])
        self.assertIn("missing_session_store", missing["failures"])
        self.assertFalse(missing["checks"]["session_store"])
        self.assertFalse(missing["session"]["store_present"])

        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.database.write_text("not a sqlite database", encoding="utf-8")
        malformed = self.check()
        self.assertFalse(malformed["ok"])
        self.assertIn("unreadable_session_store", malformed["failures"])
        self.assertFalse(malformed["checks"]["session_store"])

        victim = self.root / "victim.db"
        write_session_db(
            victim,
            sessions=(("ses_victim", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_victim", 110, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_assistant", "ses_victim", 120, "assistant",
                    provider="local-gateway", model="auto",
                ),
            ),
        )
        self.database.unlink()
        self.database.symlink_to(victim)
        symlink = self.check()
        self.assertFalse(symlink["ok"])
        self.assertIn("unsafe_session_store", symlink["failures"])
        self.assertFalse(symlink["checks"]["session_store"])

        self.database.unlink()
        write_session_db(self.database)
        empty = self.check()
        self.assertFalse(empty["ok"])
        self.assertTrue(empty["checks"]["session_store"])
        self.assertIn("missing_session", empty["failures"])

        unknown = self.check(session_id="ses_unknown")
        self.assertFalse(unknown["ok"])
        self.assertIn("missing_session", unknown["failures"])

        write_session_db(
            self.database,
            sessions=(("ses_empty", None, 100, 200),),
            messages=(),
            parts=(
                ("prt_only", "ses_empty", {
                    "type": "tool",
                    "sessionID": "ses_empty",
                    "tool": "read",
                    "state": {"status": "completed"},
                }),
            ),
        )
        no_messages = self.check(session_id="ses_empty")
        self.assertFalse(no_messages["ok"])
        self.assertIn("missing_session_messages", no_messages["failures"])

        for invalid in ("", "bad session", "x" * 257, 5):
            with self.subTest(session_id=invalid), self.assertRaises(ValueError):
                self.check(session_id=invalid)

    def test_check_desktop_session_supports_columnar_message_rows(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "CREATE TABLE message ("
                "id TEXT PRIMARY KEY, session_id TEXT, role TEXT, agent TEXT, "
                "model TEXT, time_created INTEGER)"
            )
            connection.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?)",
                ("msg_col_user", "ses_col", "user", "orchestrator",
                 "local-gateway/auto", 110),
            )
            connection.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?)",
                ("msg_col_assistant", "ses_col", "assistant", "orchestrator",
                 "local-gateway/auto", 120),
            )
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["session"]["provider"], "local-gateway")
        self.assertEqual(report["session"]["model"], "auto")
        self.assertEqual(report["session"]["agent"], "orchestrator")

    def test_check_desktop_session_reads_nested_user_metadata_and_model_id(self):
        write_session_db(
            self.database,
            sessions=(("ses_nested", None, 100, 200),),
            messages=(
                nested_session_message(
                    "msg_user", "ses_nested", 110, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_assistant", "ses_nested", 120, "assistant",
                    provider="local-gateway", model="auto",
                ),
            ),
        )
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["session"]["agent"], "orchestrator")
        self.assertEqual(report["session"]["provider"], "local-gateway")
        self.assertEqual(report["session"]["model"], "auto")
        self.assertNotIn("PRIVATE-PROMPT-", json.dumps(report))

        write_session_db(
            self.database,
            sessions=(("ses_nested", None, 100, 200),),
            messages=(
                nested_session_message(
                    "msg_user", "ses_nested", 110, "user",
                    agent="general", provider="local-gateway", model="work",
                ),
                session_message(
                    "msg_assistant", "ses_nested", 120, "assistant",
                    provider="local-gateway", model="work",
                ),
            ),
        )
        denied = self.check()
        self.assertFalse(denied["ok"])
        self.assertFalse(denied["checks"]["session_agent"])
        self.assertFalse(denied["checks"]["session_model"])
        self.assertIn("session_agent", denied["failures"])
        self.assertIn("session_model", denied["failures"])
        self.assertEqual(denied["session"]["agent"], "general")
        self.assertEqual(denied["session"]["model"], "work")

    def test_check_desktop_session_reads_separate_role_and_metadata_columns(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "CREATE TABLE session "
                "(id TEXT PRIMARY KEY, parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
            )
            connection.execute(
                "CREATE TABLE session_message ("
                "id TEXT PRIMARY KEY, session_id TEXT, role TEXT, time_created INTEGER, "
                "metadata TEXT)"
            )
            connection.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?)",
                ("ses_columns", None, 100, 200),
            )
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                (
                    "msg_user", "ses_columns", "user", 110,
                    json.dumps({
                        "agent": {"id": "orchestrator"},
                        "model": {"providerID": "local-gateway", "id": "auto"},
                    }),
                ),
            )
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                (
                    "msg_assistant", "ses_columns", "assistant", 120,
                    json.dumps({
                        "providerID": "local-gateway",
                        "modelID": "auto",
                    }),
                ),
            )
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["session"]["agent"], "orchestrator")
        self.assertEqual(report["session"]["provider"], "local-gateway")
        self.assertEqual(report["session"]["model"], "auto")

    def test_check_desktop_session_reads_json_content_column_and_wal(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        writer = sqlite3.connect(self.database)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "CREATE TABLE session "
            "(id TEXT PRIMARY KEY, parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
        )
        writer.execute(
            "CREATE TABLE session_message "
            "(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, content TEXT)"
        )
        writer.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?)",
            ("ses_wal", None, 100, 200),
        )
        writer.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?)",
            (
                "msg_user", "ses_wal", 110,
                json.dumps({
                    "role": "user",
                    "time": {"created": 110},
                    "content": [
                        {"type": "text", "text": '{"role":"assistant","agent":"general"}'},
                    ],
                    "metadata": {
                        "agent": {"id": "orchestrator", "name": "Orchestrator"},
                        "model": {"providerID": "local-gateway", "modelID": "auto"},
                    },
                }),
            ),
        )
        writer.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?)",
            (
                "msg_assistant", "ses_wal", 120,
                json.dumps({
                    "role": "assistant",
                    "time": {"created": 120},
                    "providerID": "local-gateway",
                    "modelID": "auto",
                }),
            ),
        )
        writer.commit()
        self.assertTrue((self.root / "data" / "opencode" / "opencode.db-wal").exists())
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["session"]["user_messages"], 1)
        self.assertEqual(report["session"]["assistant_messages"], 1)
        self.assertEqual(report["session"]["agent"], "orchestrator")
        self.assertEqual(report["session"]["provider"], "local-gateway")
        self.assertEqual(report["session"]["model"], "auto")
        self.assertNotIn('{"role":"assistant"', json.dumps(report))

    def test_check_desktop_session_reads_v2_selection_and_sql_message_type(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        writer = sqlite3.connect(self.database)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, "
            "agent TEXT, model TEXT, time_created INTEGER, time_updated INTEGER)"
        )
        writer.execute(
            "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, "
            "type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT)"
        )
        auto = json.dumps({"providerid": "local-gateway", "id": "auto"})
        work = json.dumps({"providerid": "local-gateway", "id": "work"})
        writer.executemany(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)", (
                ("root", None, "orchestrator", auto, 100, 200),
                ("child", "root", "general", work, 200, 300),
            ),
        )
        user = {
            "content": [{"type": "text", "text": "PRIVATE-PROMPT-v2"}],
            "time": {"created": 110},
        }
        assistant = {"model": "auto", "providerid": "local-gateway", "time": {"created": 120}}
        writer.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)", (
                ("a", "root", "assistant", 2, 120, 120, json.dumps(assistant)),
                ("u", "root", "user", 1, 110, 125, json.dumps(user)),
                ("tool", "root", "tool", 3, 130, 130, json.dumps({"role": "user"})),
                ("child-u", "child", "user", 1, 250, 250, json.dumps(user)),
            ),
        )
        writer.commit()
        self.assertGreater(Path(str(self.database) + "-wal").stat().st_size, 0)
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["session"]["user_messages"], 1)
        self.assertEqual(report["session"]["assistant_messages"], 1)
        self.assertEqual(report["session"]["agent"], "orchestrator")
        self.assertEqual(report["session"]["provider"], "local-gateway")
        self.assertEqual(report["session"]["model"], "auto")
        self.assertNotIn("PRIVATE-PROMPT-v2", json.dumps(report))

        def update_user(payload):
            writer.execute("UPDATE session_message SET data=? WHERE id='u'", (payload,))
            writer.commit()
            return self.check(session_id="root")

        # Nested persisted overrides cannot be replaced by a passing session default.
        denied = update_user(json.dumps({**user, "metadata": json.dumps({
            "agent": "general", "model": {"providerid": "external", "id": "work"},
        })}))
        self.assertFalse(denied["ok"])
        self.assertIn("session_agent", denied["failures"])
        self.assertIn("session_model", denied["failures"])
        self.assertEqual(denied["session"]["agent"], "general")
        self.assertEqual(denied["session"]["provider"], "external")
        self.assertEqual(denied["session"]["model"], "work")

        partial = update_user(json.dumps({**user, "model": {"providerid": "local-gateway"}}))
        self.assertFalse(partial["ok"])
        self.assertEqual(partial["failures"], ["session_model"])

        null_selection = update_user(json.dumps({**user, "agent": None, "model": None}))
        self.assertFalse(null_selection["ok"])
        self.assertEqual(null_selection["failures"], ["session_agent", "session_model"])

        malformed = update_user("not JSON")
        self.assertFalse(malformed["ok"])
        self.assertIn("session_agent", malformed["failures"])
        self.assertIn("session_model", malformed["failures"])

        writer.execute("UPDATE session_v2 SET agent='general', model=? WHERE id='root'", (work,))
        drifted = update_user(json.dumps(user))
        self.assertFalse(drifted["ok"])
        self.assertEqual(drifted["session"]["agent"], "general")
        self.assertEqual(drifted["session"]["model"], "work")
        self.assertTrue(drifted["checks"]["session_assistant_model"])

        writer.execute("UPDATE session_v2 SET agent='orchestrator', model=? WHERE id='root'", (auto,))
        writer.execute(
            "UPDATE session_message SET data=? WHERE id='a'",
            (json.dumps({"time": {"created": 120}}),),
        )
        no_assistant_model = update_user(json.dumps(user))
        self.assertFalse(no_assistant_model["ok"])
        self.assertEqual(no_assistant_model["failures"], ["session_assistant_model"])

        writer.execute("UPDATE session_message SET data=? WHERE id='a'", (json.dumps(assistant),))
        writer.execute("UPDATE session_v2 SET agent=NULL, model=? WHERE id='root'", (
            json.dumps({"providerid": "local-gateway"}),
        ))
        missing = update_user(json.dumps(user))
        self.assertFalse(missing["ok"])
        self.assertIn("session_agent", missing["failures"])
        self.assertIn("session_model", missing["failures"])
        self.assertTrue(missing["checks"]["session_assistant_model"])
        self.assertIsNone(missing["session"]["model"])

        writer.execute("DELETE FROM session_message WHERE id='u'")
        writer.commit()
        no_user = self.check()
        self.assertFalse(no_user["ok"])
        self.assertFalse(no_user["checks"]["session_found"])
        self.assertIn("missing_session_messages", no_user["failures"])

    def test_check_desktop_session_reads_varied_role_metadata_keys(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "CREATE TABLE Session "
                "(ID TEXT PRIMARY KEY, Parent_ID TEXT, Time_Created INTEGER, Time_Updated INTEGER)"
            )
            connection.execute(
                "CREATE TABLE session_message ("
                "Message_ID TEXT PRIMARY KEY, Session_ID TEXT, Created_At INTEGER, Content TEXT)"
            )
            connection.execute(
                "INSERT INTO Session VALUES (?, ?, ?, ?)",
                ("ses_variants", None, 100, 200),
            )
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?)",
                (
                    "msg_user", "ses_variants", 110,
                    json.dumps({
                        "Role": "user",
                        "Metadata": {
                            "Agent_Name": "orchestrator",
                            "Model_ID": "local-gateway/auto",
                        },
                        "Text": '{"Role":"assistant","Agent_Name":"general"}',
                    }),
                ),
            )
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?)",
                (
                    "msg_assistant", "ses_variants", 120,
                    json.dumps({
                        "Role": "assistant",
                        "Provider_ID": "local-gateway",
                        "Model_ID": "auto",
                    }),
                ),
            )
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["session"]["agent"], "orchestrator")
        self.assertEqual(report["session"]["provider"], "local-gateway")
        self.assertEqual(report["session"]["model"], "auto")

    def test_check_desktop_session_still_denies_wrong_nested_content_metadata(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "CREATE TABLE session "
                "(id TEXT PRIMARY KEY, parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
            )
            connection.execute(
                "CREATE TABLE session_message "
                "(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, content TEXT)"
            )
            connection.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?)",
                ("ses_deny", None, 100, 200),
            )
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?)",
                (
                    "msg_user", "ses_deny", 110,
                    json.dumps({
                        "role": "user",
                        "metadata": {
                            "agent": {"id": "general"},
                            "model": {"providerID": "local-gateway", "modelID": "work"},
                        },
                    }),
                ),
            )
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?)",
                (
                    "msg_assistant", "ses_deny", 120,
                    json.dumps({
                        "role": "assistant",
                        "providerID": "local-gateway",
                        "modelID": "work",
                    }),
                ),
            )
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["session_agent"])
        self.assertFalse(report["checks"]["session_model"])
        self.assertFalse(report["checks"]["session_assistant_model"])
        self.assertIn("session_agent", report["failures"])
        self.assertIn("session_model", report["failures"])
        self.assertEqual(report["session"]["agent"], "general")
        self.assertEqual(report["session"]["model"], "work")

    def test_check_desktop_session_reports_company_failure_without_session_leak(self):
        bad_client = company_client()
        bad_client["model"] = "local-gateway/work"
        write_json(self.client_path, bad_client)
        write_session_db(
            self.database,
            sessions=(("ses_ok", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_ok", 110, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_assistant", "ses_ok", 120, "assistant",
                    provider="local-gateway", model="auto",
                ),
            ),
        )
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["company_config"])
        self.assertTrue(report["checks"]["session_found"])
        self.assertIn("client_model", report["failures"])
        self.assertNotIn("PRIVATE-PROMPT-", json.dumps(report))

    def test_cli_desktop_check_supports_explicit_paths_and_session(self):
        write_session_db(
            self.database,
            sessions=(("ses_cli", None, 100, 200),),
            messages=(
                session_message(
                    "msg_user", "ses_cli", 110, "user",
                    agent="orchestrator", provider="local-gateway", model="auto",
                ),
                session_message(
                    "msg_assistant", "ses_cli", 120, "assistant",
                    provider="local-gateway", model="auto",
                ),
            ),
        )
        output = io.StringIO()
        with redirect_stdout(output):
            code = gsd_install.main([
                "check-desktop",
                "--config", str(self.client_path),
                "--gateway", str(self.gateway_path),
                "--database", str(self.database),
                "--session", "ses_cli",
            ])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ok"])
        self.assertTrue(report["session"]["session_found"])

        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = gsd_install.main([
                "check-desktop",
                "--config", str(self.client_path),
                "--gateway", str(self.gateway_path),
                "--database", str(self.database),
                "--session", "bad session",
            ])
        self.assertEqual(code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("Expected a non-empty session identifier", errors.getvalue())
