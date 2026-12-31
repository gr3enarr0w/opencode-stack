"""Fixture regressions for the narrow SSH staging adapter."""

import json
import os
import socket
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ssh_stage
from tooling_changes import affects_cli

SCRIPT = Path(__file__).with_name("ssh_stage.py")


def local_plan():
    return {
        "schema_version": 1,
        "profile": "local",
        "name": "fixture-local",
        "hosts": [{"id": "mac", "kind": "local"}],
        "services": {
            "client": {
                "host": "mac",
                "ownership": "managed",
                "version": "@opencode/cli@latest",
                "endpoint": "http://127.0.0.1:4412/v1",
                "provider": "local-gateway",
                "model": "local-gateway/auto",
                "gateway_key_ref": "env:OPENCODE_GATEWAY_KEY",
                "data_paths": [".config/opencode", ".local/state/opencode"],
            },
            "litellm": {
                "host": "mac",
                "ownership": "managed",
                "version": "litellm[proxy]==1.113.4",
                "endpoint": "http://127.0.0.1:4412/v1",
                "data_paths": [".config/rex/gateway/runtime"],
            },
            "classification": {
                "host": "mac",
                "ownership": "managed",
                "version": "strands-decider:2b-nvfp4",
                "endpoint": "http://127.0.0.1:11434/v1/systemone",
                "model": "strands-decider:2b-nvfp4",
                "data_paths": [".config/rex/gateway/runtime/classifier"],
            },
            "storage": {
                "host": "mac",
                "ownership": "managed",
                "version": "18.3",
                "data_paths": [".config/rex/gateway/runtime/postgres"],
            },
            "secrets": {
                "host": "mac",
                "ownership": "managed",
                "version": "service-references-v1",
                "backend": "keychain",
                "references": [
                    "env:OPENCODE_GATEWAY_KEY",
                    "keychain:opencode-stack/database-url",
                    "keychain:opencode-stack/litellm-master-key",
                ],
            },
            "accounting": {
                "host": "mac",
                "ownership": "managed",
                "version": "ledger-v1",
                "data_paths": [".config/rex/gateway/runtime/work-task-usage.jsonl"],
            },
        },
        "providers": [
            {
                "id": "local-ollama",
                "endpoint": "http://127.0.0.1:11434/v1",
                "paid": False,
                "credential_ref": None,
            }
        ],
    }


def split_plan():
    plan = local_plan()
    plan["profile"] = "split"
    plan["name"] = "fixture-split-forge"
    plan["hosts"] = [
        {"id": "mac", "kind": "local"},
        {"id": "forge", "kind": "remote", "address": "forge.internal"},
    ]
    plan["services"]["client"]["endpoint"] = "https://forge.internal:4412/v1"
    plan["services"]["litellm"].update(
        host="forge",
        endpoint="https://forge.internal:4412/v1",
        data_paths=["/srv/opencode/gateway/runtime"],
    )
    plan["services"]["classification"].update(
        host="forge",
        data_paths=["/srv/opencode/gateway/runtime/classifier"],
    )
    plan["services"]["storage"].update(
        host="forge",
        data_paths=["/srv/opencode/postgres"],
    )
    plan["services"]["secrets"].update(
        host="forge",
        references=[
            "env:EMPLOYER_KEY",
            "env:OPENCODE_GATEWAY_KEY",
            "keychain:opencode-stack/database-url",
            "keychain:opencode-stack/litellm-master-key",
        ],
    )
    plan["services"]["accounting"].update(
        host="forge",
        data_paths=["/srv/opencode/gateway/runtime/work-task-usage.jsonl"],
    )
    plan["providers"] = [
        {
            "id": "employer-models",
            "endpoint": "https://models.employer.internal/v1",
            "paid": True,
            "credential_ref": "env:EMPLOYER_KEY",
        }
    ]
    return plan


class LocalHelperRunner:
    """Execute the real remote helper locally against temporary directories."""

    def __init__(self):
        self.calls = []
        self.fail_after_puts = None
        self.put_count = 0
        self.corrupt_paths = set()

    def call(self, operation, arguments, input_bytes=b""):
        self.calls.append((operation, json.loads(json.dumps(arguments)), len(input_bytes)))
        if operation == "put":
            self.put_count += 1
            if self.fail_after_puts is not None and self.put_count > self.fail_after_puts:
                raise ssh_stage.StageError("ssh_failed", "Simulated SSH interruption.")
            if arguments.get("path") in self.corrupt_paths and input_bytes:
                input_bytes = bytes([input_bytes[0] ^ 0xFF]) + input_bytes[1:]
        command = [
            sys.executable,
            "-I",
            "-B",
            "-c",
            ssh_stage.REMOTE_HELPER,
            operation,
            json.dumps(arguments, sort_keys=True, separators=(",", ":")),
        ]
        result = subprocess.run(
            command,
            input=input_bytes,
            capture_output=True,
            timeout=30,
            check=False,
        )
        try:
            response = json.loads(result.stdout.decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            raise AssertionError(result.stderr.decode("utf-8", "replace")) from None
        if response.get("ok") is True and result.returncode == 0:
            return response["result"]
        raise ssh_stage.StageError(
            response.get("code", "remote_error"),
            response.get("message", "Remote staging operation failed."),
        )

    def operations(self):
        return [call[0] for call in self.calls]


class ScriptedRunner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def call(self, operation, arguments, input_bytes=b""):
        self.calls.append((operation, arguments, len(input_bytes)))
        response = self.responses[operation]
        if isinstance(response, Exception):
            raise response
        return response


class SSHStageTests(unittest.TestCase):
    def test_remote_rollback_accepts_only_the_stock_fedora_timeout_dropin(self):
        module = {"__name__": "ssh_stage_fixture"}
        exec(ssh_stage.REMOTE_HELPER, module)
        relative = "usr/lib/systemd/user/service.d/10-timeout-abort.conf"
        fixture = self.root / relative
        fixture.parent.mkdir(parents=True)
        fixture.write_bytes(b"# Fedora systemd default\n[Service]\nTimeoutStopFailureMode=abort\n")
        fixture.chmod(0o644)
        open_file = os.open
        file_status = os.fstat

        def open_under_fixture(path, flags, *, dir_fd=None):
            return open_file(self.root if path == "/" else path, flags, dir_fd=dir_fd)

        def simulated_package_owner(fd):
            values = list(file_status(fd))
            values[stat.ST_UID] = 0
            return os.stat_result(values)

        snapshot = {"linux_units": {"opencode-stack-litellm.service": {}}}
        stock = b"/" + relative.encode("ascii")
        reply = subprocess.CompletedProcess([], 0, stdout=stock)
        with patch.object(os, "open", side_effect=open_under_fixture), \
                patch.object(os, "fstat", side_effect=simulated_package_owner), \
                patch.object(subprocess, "run", return_value=reply):
            module["verify_no_dropins"](snapshot)
            fixture.chmod(0o666)
            with self.assertRaises(module["Fail"]):
                module["verify_no_dropins"](snapshot)
            fixture.chmod(0o644)
            reply.stdout += b" /etc/systemd/user/opencode-stack-litellm.service.d/override.conf"
            with self.assertRaises(module["Fail"]):
                module["verify_no_dropins"](snapshot)
            reply.stdout = stock
            fixture.write_bytes(b"[Service]\nTimeoutStopFailureMode=abort\nExecStartPre=/usr/bin/false\n")
            with self.assertRaises(module["Fail"]):
                module["verify_no_dropins"](snapshot)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.source = self.root / "source"
        self.source.mkdir(mode=0o700)
        self.remote_root = self.root / "remote stage with spaces"
        self.files = ["gateway/alpha.py", "scripts/run tool.sh"]
        self.write_source("gateway/alpha.py", b"print('alpha')\n", 0o600)
        self.write_source("scripts/run tool.sh", b"#!/bin/sh\necho hi\n", 0o755)

    def write_source(self, rel, data, mode=0o600):
        target = self.source / rel
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
        return target

    def preview(self, runner, **overrides):
        values = {
            "destination": "deploy@forge.internal",
            "source": self.source,
            "approved_files": list(self.files),
            "remote_root": str(self.remote_root),
            "runner": runner,
        }
        values.update(overrides)
        return ssh_stage.preview(split_plan(), self.home, **values)

    def apply(self, runner, digest, **overrides):
        values = {
            "expected_preview_digest": digest,
            "destination": "deploy@forge.internal",
            "source": self.source,
            "approved_files": list(self.files),
            "remote_root": str(self.remote_root),
            "runner": runner,
        }
        values.update(overrides)
        return ssh_stage.apply(split_plan(), self.home, **values)

    def test_local_only_preview_and_apply_never_invoke_ssh(self):
        with patch("subprocess.run", side_effect=AssertionError("local-only path used SSH")):
            report = ssh_stage.preview(
                local_plan(),
                self.home,
                destination="deploy@forge.internal",
                remote_root=str(self.remote_root),
            )
            self.assertEqual(report["status"], "local-only")
            self.assertFalse(report["blocked"])
            self.assertFalse(report["ssh_used"])
            self.assertIsNone(report["target"])
            self.assertEqual(report["planned_changes"]["action"], "none")
            self.assertEqual(len(report["preview_digest"]), 64)
            applied = ssh_stage.apply(
                local_plan(),
                self.home,
                expected_preview_digest=report["preview_digest"],
                destination="deploy@forge.internal",
                remote_root=str(self.remote_root),
            )
        self.assertEqual(applied["status"], "local-only")
        self.assertFalse(applied["blocked"])
        self.assertFalse(applied["ssh_used"])
        self.assertEqual(applied["result"]["action"], "none")
        self.assertFalse(self.remote_root.exists())

    def test_remote_observation_binds_host_root_and_generation(self):
        runner = LocalHelperRunner()
        runner.destination = "deploy@forge.internal"
        runner.port = 22
        preview = self.preview(runner, release_revision="revision-a")
        self.assertEqual(self.apply(runner, preview["preview_digest"],
                                    release_revision="revision-a")["status"], "staged")
        files = runner.calls[0][1]["files"]
        values = dict(runner=runner, destination=runner.destination, port=22,
                      remote_root=str(self.remote_root), expected_hostname=socket.gethostname(),
                      files=files, release_revision="revision-a")
        observed = ssh_stage.observe_release(**values)
        self.assertEqual(observed["revision"], preview["payload"]["revision"])
        self.assertEqual(len(observed["manifest_sha256"]), 64)
        before = len(runner.calls)
        with self.assertRaises(ssh_stage.StageError):
            ssh_stage.observe_release(**dict(values, destination="other@forge.internal"))
        self.assertEqual(len(runner.calls), before)
        for change in ({"expected_hostname": "wrong-host"}, {"release_revision": "revision-b"},
                       {"remote_root": str(self.root / "other-root")}):
            with self.subTest(change=change), self.assertRaises(ssh_stage.StageError):
                ssh_stage.observe_release(**dict(values, **change))
        release = self.remote_root / "releases" / observed["revision"]
        (release / self.files[0]).write_bytes(b"tampered")
        with self.assertRaises(ssh_stage.StageError):
            ssh_stage.observe_release(**values)

    def test_remote_service_observation_checks_identity_manifest_and_stopped_state(self):
        unit = "opencode-stack-litellm.service"
        self.files.append("units/" + unit)
        self.write_source("units/" + unit, b"[Service]\n")
        runner = LocalHelperRunner()
        runner.destination, runner.port = "deploy@forge.internal", 22
        preview = self.preview(runner, release_revision="revision-a")
        self.assertEqual(self.apply(runner, preview["preview_digest"],
                                    release_revision="revision-a")["status"], "staged")
        files = runner.calls[0][1]["files"]
        marker = self.root / "called"
        fake = self.root / "systemctl"
        fake.write_text("#!/bin/sh\nprintf called >> " + str(marker) + "\necho inactive\n")
        fake.chmod(0o700)
        helper = ssh_stage.REMOTE_HELPER.replace('"/usr/bin/systemctl"', repr(str(fake)))
        values = dict(runner=runner, destination=runner.destination, port=22,
                      remote_root=str(self.remote_root), expected_hostname=socket.gethostname(),
                      files=files, release_revision="revision-a", services=[unit])
        with patch.object(ssh_stage, "REMOTE_HELPER", helper):
            with self.assertRaises(ssh_stage.StageError):
                ssh_stage.observe_services(**dict(values, expected_hostname="wrong-host"))
            self.assertFalse(marker.exists())
            observed = ssh_stage.observe_services(**values)
            self.assertEqual(observed["services"], {unit: "inactive"})
            before = marker.read_bytes()
            with self.assertRaises(ssh_stage.StageError):
                ssh_stage.observe_services(**dict(values, services=["other.service"]))
            self.assertEqual(marker.read_bytes(), before)
            release = self.remote_root / "releases" / observed["revision"]
            (release / "units" / unit).write_text("tampered")
            with self.assertRaises(ssh_stage.StageError):
                ssh_stage.observe_services(**values)
            self.assertEqual(marker.read_bytes(), before)

    def test_release_revision_binds_preview_apply_and_remote_validation(self):
        runner = LocalHelperRunner()
        first = self.preview(runner, release_revision="release-a")
        other = self.preview(LocalHelperRunner(), release_revision="release-b")
        legacy = self.preview(LocalHelperRunner())
        self.assertEqual(first["status"], "ready")
        self.assertNotEqual(first["payload"]["revision"], other["payload"]["revision"])
        self.assertNotEqual(first["payload"]["revision"], legacy["payload"]["revision"])
        request = dict(runner.calls[0][1], release_revision="release-b")
        with self.assertRaises(ssh_stage.StageError) as error:
            runner.call("inspect", request)
        self.assertEqual(error.exception.code, "revision_mismatch")
        refused = self.apply(LocalHelperRunner(), first["preview_digest"],
                             release_revision="release-b")
        self.assertTrue(refused["blocked"])
        self.assertFalse(self.remote_root.exists())
        applied = self.apply(LocalHelperRunner(), first["preview_digest"],
                             release_revision="release-a")
        self.assertFalse(applied["blocked"], applied["conflicts"])
        self.assertEqual(applied["status"], "staged")
        repeated = self.preview(LocalHelperRunner(), release_revision="release-a")
        self.assertEqual(repeated["planned_changes"]["action"], "already-staged")

    def test_split_preview_is_read_only_deterministic_and_shows_plan(self):
        runner = LocalHelperRunner()
        first = self.preview(runner)
        second = self.preview(LocalHelperRunner())
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "ready", first["conflicts"])
        self.assertFalse(first["blocked"])
        self.assertTrue(first["ssh_used"])
        self.assertEqual(runner.operations(), ["inspect"])
        self.assertEqual(first["target"]["id"], "forge")
        self.assertEqual(first["target"]["address"], "forge.internal")
        self.assertEqual(first["planned_changes"]["action"], "stage")
        self.assertEqual(first["planned_changes"]["upload"], sorted(self.files))
        self.assertEqual(first["planned_changes"]["skip"], [])
        self.assertTrue(first["planned_changes"]["preserves_running_release"])
        self.assertTrue(first["remote"]["free_space_sufficient"])
        self.assertFalse(first["remote"]["root_exists"])
        self.assertEqual(first["payload"]["count"], 2)
        self.assertEqual(len(first["payload"]["revision"]), 64)
        modes = {item["path"]: item["mode"] for item in first["payload"]["files"]}
        self.assertEqual(modes["scripts/run tool.sh"], 0o700)
        self.assertEqual(modes["gateway/alpha.py"], 0o600)
        self.assertFalse(self.remote_root.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_spaces_in_source_and_remote_paths_stage_cleanly(self):
        spaced_source = self.root / "source tree with spaces"
        spaced_source.mkdir(mode=0o700)
        rel = "nested dir/file with spaces.txt"
        target = spaced_source / rel
        target.parent.mkdir(mode=0o700)
        target.write_bytes(b"spaced payload\n")
        target.chmod(0o600)
        spaced_remote = self.root / "remote root with spaces"
        runner = LocalHelperRunner()
        preview = self.preview(
            runner,
            source=spaced_source,
            approved_files=[rel],
            remote_root=str(spaced_remote),
        )
        self.assertEqual(preview["status"], "ready", preview["conflicts"])
        self.assertEqual(preview["planned_changes"]["upload"], [rel])
        applied = self.apply(
            runner,
            preview["preview_digest"],
            source=spaced_source,
            approved_files=[rel],
            remote_root=str(spaced_remote),
        )
        self.assertEqual(applied["status"], "staged", applied["conflicts"])
        release = spaced_remote / "releases" / preview["payload"]["revision"]
        self.assertEqual((release / rel).read_bytes(), b"spaced payload\n")

    def test_apply_requires_current_preview_digest_before_any_write(self):
        runner = LocalHelperRunner()
        preview = self.preview(runner)
        wrong = self.apply(runner, "0" * 64)
        self.assertTrue(wrong["blocked"])
        self.assertEqual(wrong["status"], "blocked")
        self.assertIn("preview_mismatch", wrong["conflict_codes"])
        self.assertEqual(runner.operations(), ["inspect", "inspect"])
        self.assertFalse(self.remote_root.exists())
        with self.assertRaises(ssh_stage.StageError) as caught:
            self.apply(runner, "not-a-digest")
        self.assertEqual(caught.exception.code, "preview_required")
        self.assertTrue(preview["preview_digest"])

    def test_apply_stages_verifies_and_repeat_is_idempotent(self):
        self.remote_root.mkdir(mode=0o700)
        releases = self.remote_root / "releases"
        releases.mkdir(mode=0o700)
        old_revision = "a" * 64
        old_release = releases / old_revision
        old_release.mkdir(mode=0o700)
        (old_release / "keep.txt").write_bytes(b"keep\n")
        (old_release / "keep.txt").chmod(0o600)
        current = self.remote_root / "current"
        os.symlink("releases/" + old_revision, current)

        runner = LocalHelperRunner()
        preview = self.preview(runner)
        self.assertEqual(preview["status"], "ready", preview["conflicts"])
        self.assertEqual(preview["planned_changes"]["action"], "stage")
        applied = self.apply(runner, preview["preview_digest"])
        self.assertEqual(applied["status"], "staged", applied["conflicts"])
        self.assertFalse(applied["blocked"])
        self.assertTrue(applied["result"]["uploaded"])
        self.assertFalse(applied["result"]["resumed"])
        self.assertEqual(
            runner.operations(), ["inspect", "inspect", "prepare", "put", "put", "commit"]
        )
        revision = preview["payload"]["revision"]
        release = releases / revision
        self.assertTrue(release.is_dir())
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o700)
        self.assertEqual((release / "gateway/alpha.py").read_bytes(), b"print('alpha')\n")
        self.assertEqual(stat.S_IMODE((release / "gateway/alpha.py").stat().st_mode), 0o600)
        self.assertEqual(
            (release / "scripts/run tool.sh").read_bytes(), b"#!/bin/sh\necho hi\n"
        )
        self.assertEqual(stat.S_IMODE((release / "scripts/run tool.sh").stat().st_mode), 0o700)
        manifest = json.loads((release / ssh_stage.MANIFEST_NAME).read_text(encoding="ascii"))
        self.assertEqual(manifest["revision"], revision)
        self.assertEqual(sorted(manifest["files"]), sorted(self.files))
        self.assertTrue(current.is_symlink())
        self.assertEqual(os.readlink(current), "releases/" + old_revision)
        self.assertEqual((old_release / "keep.txt").read_bytes(), b"keep\n")

        runner2 = LocalHelperRunner()
        again = self.preview(runner2)
        self.assertEqual(again["status"], "ready", again["conflicts"])
        self.assertEqual(again["planned_changes"]["action"], "already-staged")
        self.assertEqual(again["planned_changes"]["upload"], [])
        self.assertEqual(again["planned_changes"]["skip"], sorted(self.files))
        second = self.apply(runner2, again["preview_digest"])
        self.assertEqual(second["status"], "already-staged", second["conflicts"])
        self.assertEqual(second["result"]["uploaded"], [])
        self.assertEqual(runner2.operations(), ["inspect", "inspect"])
        self.assertEqual(os.readlink(current), "releases/" + old_revision)
        self.assertEqual((old_release / "keep.txt").read_bytes(), b"keep\n")

    def test_resume_after_interruption_skips_matching_incoming_file(self):
        runner = LocalHelperRunner()
        runner.fail_after_puts = 1
        preview = self.preview(runner)
        first = self.apply(runner, preview["preview_digest"])
        self.assertTrue(first["blocked"])
        self.assertEqual(first["status"], "blocked")
        self.assertEqual(first["result"]["action"], "interrupted")
        self.assertEqual(len(first["result"]["uploaded"]), 1)
        self.assertTrue(first["result"]["retained_incoming"])
        self.assertIn("ssh_failed", first["conflict_codes"])
        revision = preview["payload"]["revision"]
        self.assertFalse((self.remote_root / "releases" / revision).exists())
        incoming_revision = self.remote_root / ".incoming" / revision
        self.assertTrue(incoming_revision.is_dir())

        runner.fail_after_puts = None
        resumed_preview = self.preview(runner)
        self.assertEqual(resumed_preview["status"], "ready", resumed_preview["conflicts"])
        self.assertEqual(resumed_preview["planned_changes"]["action"], "resume")
        self.assertEqual(len(resumed_preview["planned_changes"]["skip"]), 1)
        self.assertEqual(len(resumed_preview["planned_changes"]["upload"]), 1)
        resumed = self.apply(runner, resumed_preview["preview_digest"])
        self.assertEqual(resumed["status"], "staged", resumed["conflicts"])
        self.assertTrue(resumed["result"]["resumed"])
        self.assertEqual(len(resumed["result"]["skipped"]), 1)
        self.assertEqual(len(resumed["result"]["uploaded"]), 1)
        self.assertTrue((self.remote_root / "releases" / revision / "gateway/alpha.py").is_file())

    def test_checksum_mismatch_is_rejected_before_commit(self):
        runner = LocalHelperRunner()
        runner.corrupt_paths = {"gateway/alpha.py"}
        preview = self.preview(runner)
        applied = self.apply(runner, preview["preview_digest"])
        self.assertTrue(applied["blocked"])
        self.assertIn("checksum_mismatch", applied["conflict_codes"])
        self.assertEqual(applied["result"]["action"], "interrupted")
        revision = preview["payload"]["revision"]
        self.assertFalse((self.remote_root / "releases" / revision).exists())
        self.assertNotIn("commit", runner.operations())

    def test_payload_excludes_local_state_and_rejects_unsafe_files(self):
        excluded = [
            ".config/opencode/opencode.json",
            ".config/rex/gateway-private/key.json",
            ".local/state/opencode/sessions/session.json",
            ".git/config",
            "repos/project/file.txt",
            ".ssh/id_ed25519",
            ".netrc",
            ".npmrc",
            ".pypirc",
            ".git-credentials",
            ".env",
            ".env.local",
            ".envrc",
            ".docker/config.json",
            ".kube/config",
            "Library/Keychains/login.keychain-db",
            "Library/LaunchAgents/local.opencodestack.test.plist",
            "gateway/known_hosts",
            "gateway/private.key",
            "gateway/cert.pem",
            "gateway/login.keychain-db",
            "credentials.json",
        ]
        for rel in excluded:
            self.write_source(rel, b"fixture-secret-value-420")
        for rel in excluded:
            with self.subTest(rel=rel):
                runner = LocalHelperRunner()
                report = self.preview(runner, approved_files=[rel])
                self.assertTrue(report["blocked"])
                self.assertIn("excluded_path", report["conflict_codes"])
                self.assertFalse(report["ssh_used"])
                self.assertEqual(runner.calls, [])
                self.assertNotIn("fixture-secret-value-420", json.dumps(report))

        link = self.source / "gateway/link.py"
        os.symlink("alpha.py", link)
        target = self.source / "gateway/alpha.py"
        hard = self.source / "gateway/hard.py"
        os.link(target, hard)
        self.write_source("gateway/group-writable.py", b"unsafe mode\n", 0o620)
        for rel, code in (("gateway/link.py", "unsafe_file"), ("gateway/hard.py", "unsafe_file"),
                          ("gateway/group-writable.py", "unsafe_file"),
                          ("gateway/missing.py", "missing_file")):
            with self.subTest(rel=rel):
                runner = LocalHelperRunner()
                report = self.preview(runner, approved_files=[rel])
                self.assertTrue(report["blocked"])
                self.assertIn(code, report["conflict_codes"])
                self.assertEqual(runner.calls, [])
        for bad in ("../escape.py", "/absolute.py", "gateway/../x.py", "gateway\\x.py", ""):
            with self.subTest(bad=bad):
                runner = LocalHelperRunner()
                report = self.preview(runner, approved_files=[bad])
                self.assertTrue(report["blocked"])
                self.assertIn("invalid_path", report["conflict_codes"])
                self.assertEqual(runner.calls, [])
        for bad_source in (None, "relative/source", self.source / ".."):
            with self.subTest(source=bad_source):
                runner = LocalHelperRunner()
                report = self.preview(runner, source=bad_source)
                self.assertTrue(report["blocked"])
                self.assertIn("invalid_source", report["conflict_codes"])
                self.assertEqual(runner.calls, [])

    def test_remote_drift_and_incoming_drift_block_apply(self):
        runner = LocalHelperRunner()
        preview = self.preview(runner)
        revision = preview["payload"]["revision"]
        self.remote_root.mkdir(mode=0o700)
        releases = self.remote_root / "releases"
        releases.mkdir(mode=0o700)
        release = releases / revision
        release.mkdir(mode=0o700)
        (release / "unexpected.txt").write_bytes(b"wrong")
        (release / "unexpected.txt").chmod(0o600)
        drift = self.preview(LocalHelperRunner())
        self.assertTrue(drift["blocked"])
        self.assertIn("release_drift", drift["conflict_codes"])
        self.assertEqual(drift["planned_changes"]["action"], "none")

        release.rename(self.root / "moved-release")
        (self.remote_root / ".incoming").mkdir(mode=0o700)
        incoming = self.remote_root / ".incoming" / revision
        incoming.mkdir(mode=0o700)
        (incoming / "gateway").mkdir(mode=0o700)
        bad = incoming / "gateway/alpha.py"
        bad.write_bytes(b"tampered")
        bad.chmod(0o600)
        incoming_drift = self.preview(LocalHelperRunner())
        self.assertTrue(incoming_drift["blocked"])
        self.assertIn("incoming_drift", incoming_drift["conflict_codes"])
        self.assertEqual(incoming_drift["planned_changes"]["action"], "none")

    def test_remote_symlinks_and_unsafe_root_are_blocked(self):
        self.remote_root.mkdir(mode=0o700)
        releases = self.remote_root / "releases"
        releases.mkdir(mode=0o700)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        revision = self.preview(LocalHelperRunner())["payload"]["revision"]
        os.symlink(str(elsewhere), releases / revision)
        report = self.preview(LocalHelperRunner())
        self.assertTrue(report["blocked"])
        self.assertIn("release_drift", report["conflict_codes"])
        os.unlink(releases / revision)
        incoming_root = self.remote_root / ".incoming"
        incoming_root.mkdir(mode=0o700)
        os.symlink(str(elsewhere), incoming_root / revision)
        incoming = self.preview(LocalHelperRunner())
        self.assertTrue(incoming["blocked"])
        self.assertIn("incoming_drift", incoming["conflict_codes"])
        self.remote_root.chmod(0o777)
        unsafe = self.preview(LocalHelperRunner())
        self.assertTrue(unsafe["blocked"])
        self.assertIn("unsafe_root", unsafe["conflict_codes"])

    def test_preflight_blocks_missing_privileges_space_and_platform(self):
        base_identity = {
            "hostname": "forge",
            "user": "deploy",
            "uid": os.geteuid(),
            "platform": "darwin",
            "python": "3.12",
        }
        base_remote = {
            "identity": base_identity,
            "root_exists": False,
            "root_creatable": True,
            "free_bytes": 1024 * 1024 * 1024,
            "release": {"exists": False, "matches": False, "issues": []},
            "incoming": {"exists": False, "present": [], "missing": sorted(self.files),
                         "drift": []},
            "current": {"present": False, "kind": None, "target": None},
            "other_releases": [],
        }
        cases = [
            ({"root_creatable": False}, "root_unwritable"),
            ({"free_bytes": 0}, "insufficient_space"),
            ({"identity": {**base_identity, "platform": "plan9"}}, "unsupported_platform"),
            ({"identity": {**base_identity, "python": "2.7"}}, "python_unsupported"),
        ]
        for update, code in cases:
            with self.subTest(code=code):
                remote = json.loads(json.dumps(base_remote))
                remote.update(update)
                scripted = ScriptedRunner({"inspect": remote})
                report = self.preview(scripted)
                self.assertTrue(report["blocked"])
                self.assertIn(code, report["conflict_codes"])
                self.assertTrue(report["ssh_used"])
                self.assertEqual(scripted.calls[0][0], "inspect")
        blocked = self.apply(
            ScriptedRunner({"inspect": {**base_remote, "free_bytes": 0}}),
            "0" * 64,
        )
        self.assertIn("preview_mismatch", blocked["conflict_codes"])

    def test_remote_unwritable_parent_blocks_preview_without_writes(self):
        parent = self.root / "locked parent"
        parent.mkdir(mode=0o700)
        self.addCleanup(parent.chmod, 0o700)
        parent.chmod(0o500)
        remote_root = parent / "stage"
        runner = LocalHelperRunner()
        report = self.preview(runner, remote_root=str(remote_root))
        self.assertTrue(report["blocked"])
        self.assertIn("root_unwritable", report["conflict_codes"])
        self.assertEqual(runner.operations(), ["inspect"])
        self.assertFalse(remote_root.exists())

    def test_preview_stops_on_changed_host_identity_and_denied_access(self):
        changed_identity = (
            b"@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
            b"@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
            b"@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
            b"Host key verification failed.\n"
        )
        cases = (
            (changed_identity, "host_key_unverified"),
            (b"Permission denied (publickey).\n", "ssh_denied"),
        )
        for stderr, code in cases:
            with self.subTest(code=code):
                completed = subprocess.CompletedProcess([], 255, b"", stderr)
                with patch.object(subprocess, "run", return_value=completed):
                    report = ssh_stage.preview(
                        split_plan(),
                        self.home,
                        destination="deploy@forge.internal",
                        source=self.source,
                        approved_files=list(self.files),
                        remote_root=str(self.remote_root),
                    )
                self.assertTrue(report["blocked"])
                self.assertEqual(report["status"], "blocked")
                self.assertTrue(report["ssh_used"])
                self.assertIn(code, report["conflict_codes"])
                self.assertIsNone(report["planned_changes"])
                self.assertFalse(self.remote_root.exists())

    def test_invalid_remote_incoming_response_blocks_without_crashing(self):
        base_identity = {
            "hostname": "forge",
            "user": "deploy",
            "uid": os.geteuid(),
            "platform": "darwin",
            "python": "3.12",
        }
        remote = {
            "identity": base_identity,
            "root_exists": False,
            "root_creatable": True,
            "free_bytes": 1024 * 1024 * 1024,
            "release": {"exists": False, "matches": False, "issues": []},
            "incoming": {"exists": False, "present": [], "missing": [],
                         "drift": [], "unexpected": None},
            "current": {"present": False, "kind": None, "target": None},
            "other_releases": [],
        }
        report = self.preview(ScriptedRunner({"inspect": remote}))
        self.assertTrue(report["blocked"])
        self.assertIn("invalid_remote_response", report["conflict_codes"])
        self.assertFalse(self.remote_root.exists())

    def test_destination_host_binding_and_usage_validation(self):
        runner = ScriptedRunner({})
        with self.assertRaises(ssh_stage.StageError) as caught:
            self.preview(runner, destination=None)
        self.assertEqual(caught.exception.code, "destination_required")
        with self.assertRaises(ssh_stage.StageError) as caught:
            self.preview(runner, destination="deploy@other.internal")
        self.assertEqual(caught.exception.code, "destination_mismatch")
        with self.assertRaises(ssh_stage.StageError) as caught:
            self.preview(runner, host="missing")
        self.assertEqual(caught.exception.code, "unknown_host")
        for bad_destination in (
            "-oProxyCommand=bad",
            "deploy@forge.internal -oProxyCommand=bad",
            "deploy@@forge.internal",
            "deploy@forge.internal\n",
            "",
        ):
            with self.subTest(destination=bad_destination):
                with self.assertRaises(ssh_stage.StageError) as caught:
                    ssh_stage.preview(
                        split_plan(),
                        self.home,
                        destination=bad_destination,
                        source=self.source,
                        approved_files=list(self.files),
                        remote_root=str(self.remote_root),
                        runner=runner,
                    )
                self.assertIn(caught.exception.code, ("destination_required", "invalid_destination"))
        for bad_root in ("/", "relative/root", "/srv/../root", "/srv/root/", "/srv/a\\b"):
            with self.subTest(remote_root=bad_root):
                with self.assertRaises(ssh_stage.StageError) as caught:
                    self.preview(runner, remote_root=bad_root)
                self.assertIn(caught.exception.code, ("invalid_remote_root",))
        self.assertEqual(runner.calls, [])

    def test_ssh_runner_uses_strict_options_agent_and_maps_failures(self):
        runner = ssh_stage.SSHRunner(
            "deploy@forge.internal",
            port=2222,
            known_hosts="/private/fixture/known_hosts",
        )
        argv = runner.command("inspect", {"root": "/srv/opencode"})
        self.assertEqual(argv[0], "ssh")
        joined = " ".join(argv)
        for option in (
            "BatchMode=yes",
            "PasswordAuthentication=no",
            "KbdInteractiveAuthentication=no",
            "PreferredAuthentications=publickey",
            "IdentitiesOnly=no",
            "StrictHostKeyChecking=yes",
            "UpdateHostKeys=no",
            "ForwardAgent=no",
            "ForwardX11=no",
            "PermitLocalCommand=no",
            "ClearAllForwardings=yes",
            "UserKnownHostsFile=/private/fixture/known_hosts",
        ):
            self.assertIn(option, joined)
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        separator = argv.index("--")
        self.assertEqual(argv[separator + 1], "deploy@forge.internal")
        self.assertIn("python3 -I -B -c", argv[separator + 2])
        self.assertNotIn("ssh-askpass", joined.lower())
        self.assertTrue(argv[separator + 2].count("StrictHostKeyChecking") == 0)

        ok = subprocess.CompletedProcess(argv, 0, b'{"ok":true,"result":{"ok":1}}\n', b"")
        with patch.object(subprocess, "run", return_value=ok) as run:
            result = runner.call("inspect", {"root": "/srv/opencode"})
            self.assertEqual(result, {"ok": 1})
            self.assertNotIn("shell", run.call_args.kwargs)
            self.assertEqual(run.call_args.kwargs["input"], b"")
        failures = (
            (subprocess.CompletedProcess(argv, 255, b"", b"Host key verification failed.\n"),
             "host_key_unverified"),
            (subprocess.CompletedProcess(
                argv, 255, b"",
                b"@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
                b"@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
                b"@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
                b"Host key verification failed.\n",
             ),
             "host_key_unverified"),
            (subprocess.CompletedProcess(argv, 255, b"", b"Permission denied (publickey).\n"),
             "ssh_denied"),
            (subprocess.CompletedProcess(argv, 255, b"", b"Connection refused\n"),
             "ssh_unreachable"),
            (subprocess.CompletedProcess(argv, 3, b'{"ok":false,"code":"checksum_mismatch",'
                                                b'"message":"bad checksum"}\n', b""),
             "checksum_mismatch"),
        )
        for completed, code in failures:
            with self.subTest(code=code):
                with patch.object(subprocess, "run", return_value=completed):
                    with self.assertRaises(ssh_stage.StageError) as caught:
                        runner.call("inspect", {"root": "/srv/opencode"})
                    self.assertEqual(caught.exception.code, code)
        with self.assertRaises(ssh_stage.StageError) as caught:
            ssh_stage.SSHRunner("forge.internal", known_hosts="relative")
        self.assertEqual(caught.exception.code, "invalid_known_hosts")
        with self.assertRaises(ssh_stage.StageError) as caught:
            ssh_stage.SSHRunner("forge.internal", port=0)
        self.assertEqual(caught.exception.code, "invalid_port")

    def _fake_transport(self, *, fail=False, stderr=None):
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir(mode=0o700, exist_ok=True)
        python_link = bin_dir / "python3"
        if not python_link.exists():
            os.symlink(sys.executable, python_link)
        log = self.root / "ssh.log"
        script = bin_dir / "ssh"
        if stderr is not None:
            body = (
                f"#!{sys.executable}\n"
                "import sys\n"
                f"with open({str(log)!r}, 'a', encoding='utf-8') as stream:\n"
                "    stream.write(' '.join(sys.argv[1:]) + '\\n')\n"
                f"sys.stderr.write({stderr!r})\n"
                "sys.exit(255)\n"
            )
        elif fail:
            body = (
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"Path({str(log)!r}).write_text('invoked\\n', encoding='utf-8')\n"
                "sys.stderr.write('SSH must not be invoked\\n')\n"
                "sys.exit(97)\n"
            )
        else:
            body = (
                f"#!{sys.executable}\n"
                "import subprocess\n"
                "import sys\n"
                "args = sys.argv[1:]\n"
                f"with open({str(log)!r}, 'a', encoding='utf-8') as stream:\n"
                "    stream.write(' '.join(args) + '\\n')\n"
                "if '--' not in args or len(args) < args.index('--') + 3:\n"
                "    sys.stderr.write('malformed ssh invocation\\n')\n"
                "    sys.exit(95)\n"
                "index = args.index('--')\n"
                "command = args[index + 2]\n"
                "payload = sys.stdin.buffer.read()\n"
                "result = subprocess.run(command, shell=True, input=payload, capture_output=True)\n"
                "sys.stdout.buffer.write(result.stdout)\n"
                "sys.stderr.buffer.write(result.stderr)\n"
                "sys.exit(result.returncode)\n"
            )
        script.write_text(body, encoding="utf-8")
        script.chmod(0o700)
        env = {
            "HOME": str(self.home),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        }
        return bin_dir, log, env

    def write_plan(self, plan, name="plan.json"):
        path = self.root / name
        path.write_text(json.dumps(plan), encoding="utf-8")
        path.chmod(0o600)
        return path

    def run_cli(self, args, env):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_cli_local_only_never_invokes_ssh_and_apply_round_trip(self):
        _, log, env = self._fake_transport(fail=True)
        plan_path = self.write_plan(local_plan())
        base = ["--plan", str(plan_path), "--home", str(self.home)]
        preview = self.run_cli(base, env)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        report = json.loads(preview.stdout)
        self.assertEqual(report["status"], "local-only")
        self.assertFalse(report["ssh_used"])
        self.assertFalse(log.exists())
        applied = self.run_cli(
            base + ["--apply", "--preview-digest", report["preview_digest"]], env
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = json.loads(applied.stdout)
        self.assertEqual(result["status"], "local-only")
        self.assertEqual(result["result"]["action"], "none")
        self.assertFalse(log.exists())

    def test_cli_blocked_plan_exits_one_without_ssh(self):
        _, log, env = self._fake_transport(fail=True)
        plan = local_plan()
        plan["services"]["client"]["version"] = "0.0.0"
        plan_path = self.write_plan(plan, "blocked.json")
        result = self.run_cli(["--plan", str(plan_path), "--home", str(self.home)], env)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["blocked"])
        self.assertEqual(report["status"], "blocked")
        self.assertIn("version_conflict", report["conflict_codes"])
        self.assertFalse(log.exists())

    def test_cli_remote_preview_apply_and_stale_digest_with_fake_ssh_transport(self):
        _, log, env = self._fake_transport()
        plan_path = self.write_plan(split_plan())
        base = [
            "--plan", str(plan_path),
            "--home", str(self.home),
            "--destination", "deploy@forge.internal",
            "--source", str(self.source),
            "--remote-root", str(self.remote_root),
            "--file", "gateway/alpha.py",
            "--file", "scripts/run tool.sh",
        ]
        preview = self.run_cli(base, env)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        report = json.loads(preview.stdout)
        self.assertEqual(report["status"], "ready", report["conflicts"])
        self.assertTrue(report["ssh_used"])
        self.assertEqual(report["target"]["id"], "forge")
        self.assertEqual(report["planned_changes"]["action"], "stage")
        self.assertFalse(self.remote_root.exists())
        log_text = log.read_text(encoding="utf-8")
        self.assertIn("StrictHostKeyChecking=yes", log_text)
        self.assertIn("BatchMode=yes", log_text)
        self.assertIn("PasswordAuthentication=no", log_text)
        self.assertEqual(log_text.count("deploy@forge.internal"), 1)

        applied = self.run_cli(
            base + ["--apply", "--preview-digest", report["preview_digest"]], env
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = json.loads(applied.stdout)
        self.assertEqual(result["status"], "staged", result["conflicts"])
        self.assertEqual(result["result"]["uploaded"], sorted(self.files))
        revision = report["payload"]["revision"]
        release = self.remote_root / "releases" / revision
        self.assertTrue((release / "scripts/run tool.sh").is_file())
        manifest = json.loads(
            (release / ssh_stage.MANIFEST_NAME).read_text(encoding="ascii")
        )
        self.assertEqual(manifest["revision"], revision)

        again = self.run_cli(base, env)
        self.assertEqual(again.returncode, 0, again.stderr)
        second = json.loads(again.stdout)
        self.assertEqual(second["planned_changes"]["action"], "already-staged")
        self.assertNotEqual(second["preview_digest"], report["preview_digest"])
        stale = self.run_cli(
            base + ["--apply", "--preview-digest", report["preview_digest"]], env
        )
        self.assertEqual(stale.returncode, 1, stale.stderr)
        stale_report = json.loads(stale.stdout)
        self.assertTrue(stale_report["blocked"])
        self.assertIn("preview_mismatch", stale_report["conflict_codes"])

        missing_digest = self.run_cli(base + ["--apply"], env)
        self.assertEqual(missing_digest.returncode, 2)
        self.assertIn("--preview-digest", missing_digest.stderr)

    def test_new_paths_are_registered_for_cli_regressions(self):
        self.assertTrue(affects_cli("gateway/ssh_stage.py"))
        self.assertTrue(affects_cli("gateway/test_ssh_stage.py"))

    def test_cli_changed_host_identity_and_denied_access_stop_without_writing(self):
        plan_path = self.write_plan(split_plan(), "failure-plan.json")
        base = [
            "--plan", str(plan_path),
            "--home", str(self.home),
            "--destination", "deploy@forge.internal",
            "--source", str(self.source),
            "--remote-root", str(self.remote_root),
            "--file", "gateway/alpha.py",
        ]
        changed_identity = (
            "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
            "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
            "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
            "Host key verification failed.\n"
        )
        cases = (
            (changed_identity, "host_key_unverified"),
            ("Permission denied (publickey).\n", "ssh_denied"),
        )
        for message, code in cases:
            with self.subTest(code=code):
                _, log, env = self._fake_transport(stderr=message)
                if log.exists():
                    log.unlink()
                result = self.run_cli(base, env)
                self.assertEqual(result.returncode, 1, result.stderr)
                report = json.loads(result.stdout)
                self.assertTrue(report["blocked"])
                self.assertEqual(report["status"], "blocked")
                self.assertTrue(report["ssh_used"])
                self.assertIn(code, report["conflict_codes"])
                self.assertIsNone(report["planned_changes"])
                self.assertFalse(self.remote_root.exists())
                log_text = log.read_text(encoding="utf-8")
                self.assertIn("StrictHostKeyChecking=yes", log_text)
                self.assertIn("BatchMode=yes", log_text)
