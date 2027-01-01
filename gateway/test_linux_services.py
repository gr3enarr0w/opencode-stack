"""Isolated fixture tests for the narrow Linux service adapter."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import linux_services
from tooling_changes import affects_cli


class FakeManager:
    """In-memory service-manager fixture; no host units are ever touched."""

    def __init__(self):
        self.states = {}
        self.calls = []
        self.fail_start = set()
        self.fail_stop = set()
        self.fail_restart = set()

    def state(self, unit):
        self.calls.append(("state", unit))
        return self.states.get(unit, "inactive")

    def enable(self, unit):
        self.calls.append(("enable", unit))

    def disable(self, unit):
        self.calls.append(("disable", unit))

    def reset_failed(self, unit):
        self.calls.append(("reset-failed", unit))
        if self.states.get(unit) == "failed":
            self.states[unit] = "inactive"

    def start(self, unit):
        self.calls.append(("start", unit))
        if unit in self.fail_start:
            self.states[unit] = "failed"
            raise linux_services.ServiceManagerError(f"failed to start {unit}")
        self.states[unit] = "active"

    def stop(self, unit):
        self.calls.append(("stop", unit))
        if unit in self.fail_stop:
            raise linux_services.ServiceManagerError(f"failed to stop {unit}")
        self.states[unit] = "inactive"

    def restart(self, unit):
        self.calls.append(("restart", unit))
        if unit in self.fail_restart:
            self.states[unit] = "failed"
            raise linux_services.ServiceManagerError(f"failed to restart {unit}")
        self.states[unit] = "active"

    def actions(self, *names):
        return [call for call in self.calls if call[0] in names]

    def mutations(self):
        return [call for call in self.calls if call[0] != "state"]


def local_plan():
    return {
        "schema_version": 1,
        "profile": "local",
        "name": "fixture-linux-single-machine",
        "hosts": [{"id": "linux", "kind": "local"}],
        "services": {
            "client": {
                "host": "linux",
                "ownership": "managed",
                "version": "@opencode/cli@latest",
                "endpoint": "http://127.0.0.1:4412/v1",
                "provider": "local-gateway",
                "model": "local-gateway/auto",
                "gateway_key_ref": "env:OPENCODE_GATEWAY_KEY",
                "data_paths": [".config/opencode", ".local/state/opencode"],
            },
            "litellm": {
                "host": "linux",
                "ownership": "managed",
                "version": "litellm[proxy]==1.113.4",
                "endpoint": "http://127.0.0.1:4412/v1",
                "data_paths": [".config/rex/gateway/runtime"],
            },
            "classification": {
                "host": "linux",
                "ownership": "managed",
                "version": "strands-decider:2b-nvfp4",
                "endpoint": "http://127.0.0.1:11434/v1/systemone",
                "model": "strands-decider:2b-nvfp4",
                "data_paths": [".config/rex/gateway/runtime/classifier"],
            },
            "storage": {
                "host": "linux",
                "ownership": "managed",
                "version": "18.3",
                "data_paths": [".config/rex/gateway/runtime/postgres"],
            },
            "secrets": {
                "host": "linux",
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
                "host": "linux",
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
    plan["hosts"] = [
        {"id": "linux", "kind": "local"},
        {"id": "forge", "kind": "remote", "address": "forge.internal"},
    ]
    plan["services"]["client"]["endpoint"] = "https://forge.internal:4412/v1"
    for component, suffix in (
        ("litellm", "gateway/runtime"),
        ("classification", "gateway/runtime/classifier"),
        ("storage", "postgres"),
        ("secrets", None),
        ("accounting", "gateway/runtime/work-task-usage.jsonl"),
    ):
        service = plan["services"][component]
        service["host"] = "forge"
        if suffix is not None:
            service["data_paths"] = ["/srv/opencode/" + suffix]
    plan["services"]["litellm"]["endpoint"] = "https://forge.internal:4412/v1"
    plan["services"]["secrets"]["references"] = [
        "env:EMPLOYER_KEY",
        "env:OPENCODE_GATEWAY_KEY",
        "keychain:opencode-stack/database-url",
        "keychain:opencode-stack/litellm-master-key",
    ]
    plan["providers"] = [
        {
            "id": "employer-models",
            "endpoint": "https://models.employer.internal/v1",
            "paid": True,
            "credential_ref": "env:EMPLOYER_KEY",
        }
    ]
    return plan


def snapshot(root):
    result = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if path.is_dir():
            result[relative] = ("dir", mode)
        else:
            result[relative] = ("file", mode, path.read_bytes())
    return result


class LinuxServicesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.stage = self.root / "stage"
        self.manager = FakeManager()
        self.credentials = lambda reference: True

    def stage_plan(self, plan=None):
        result = linux_services.stage(
            plan or local_plan(), self.home, self.stage,
            credential_check=self.credentials,
        )
        self.assertEqual(result["status"], "staged", result["conflicts"])
        return result

    def test_revision_bound_stage_manifest_is_checked_before_activation(self):
        self.stage_plan()
        ownership = self.root / "stage.ownership.json"
        record = json.loads(ownership.read_text())
        record["release_revision"] = "release-v2"
        ownership.write_text(json.dumps(record))
        ownership.chmod(0o600)
        from contextlib import ExitStack
        with ExitStack() as stack:
            payloads, actual = linux_services._read_stage(
                stack, self.stage, record["plan_digest"], "release-v2")
            self.assertEqual(set(payloads), set(record["units"]))
            self.assertEqual(actual["release_revision"], "release-v2")
        with ExitStack() as stack, self.assertRaisesRegex(ValueError, "revision"):
            linux_services._read_stage(stack, self.stage, record["plan_digest"], "wrong")
        with ExitStack() as stack, self.assertRaisesRegex(ValueError, "revision"):
            linux_services._read_stage(stack, self.stage, record["plan_digest"])
        self.assertEqual(self.manager.calls, [])

    def test_nondefault_litellm_port_is_pinned_in_staged_unit(self):
        plan = local_plan()
        plan["services"]["litellm"]["endpoint"] = "http://127.0.0.1:54412/v1"
        plan["services"]["client"]["endpoint"] = "http://127.0.0.1:54412/v1"
        self.stage_plan(plan)
        unit = (self.stage / "opencode-stack-litellm.service").read_text()
        self.assertIn("run-service.sh litellm 54412\n", unit)

    def test_litellm_launcher_uses_validated_port_and_rejects_invalid(self):
        import shutil
        import subprocess
        launcher = self.root / "launcher"
        runtime = launcher / "runtime" / "litellm-venv" / "bin"
        runtime.mkdir(parents=True)
        shutil.copyfile(Path(linux_services.__file__).with_name("run-service.sh"), launcher / "run-service.sh")
        python = runtime / "python"
        python.write_text("#!/bin/sh\nexit 0\n")
        python.chmod(0o700)
        lite = runtime / "litellm"
        lite.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
        lite.chmod(0o700)
        env = {"PATH": "/usr/bin:/bin", "OPENCODE_STACK_LEGACY": "1",
               "LITELLM_MASTER_KEY": "fixture", "DATABASE_URL": "fixture"}
        def run(port):
            return subprocess.run(["/bin/sh", str(launcher / "run-service.sh"), "litellm", port],
                env=env,
                capture_output=True, text=True)
        default = subprocess.run(
            ["/bin/sh", str(launcher / "run-service.sh"), "litellm"],
            env={**env, "OPENCODE_STACK_LITELLM_PORT": "54412"},
            capture_output=True, text=True)
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn("--host\n127.0.0.1\n--port\n4412\n", default.stdout)
        result = run("54412")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--host\n127.0.0.1\n--port\n54412\n", result.stdout)
        for invalid in ("0", "65536", "999999999999999999999", "1;echo"):
            self.assertNotEqual(run(invalid).returncode, 0, invalid)

    def test_unit_rejects_port_overrides_and_arbitrary_extra_commands(self):
        self.stage_plan()
        path = self.stage / "opencode-stack-litellm.service"
        data = path.read_bytes()
        record = json.loads((self.root / "stage.ownership.json").read_text())
        for extra in (b"EnvironmentFile=/tmp/override\n", b"ExecStartPre=/bin/true\n",
                      b"Environment=OPENCODE_STACK_LITELLM_PORT=12;bad\n",
                      b"OnFailure=unrelated.service\n", b"ExecReload=/bin/true\n"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                linux_services.validate_unit(path.name, data + extra, record["plan_digest"])

    def test_inventory_reports_owned_units_dependencies_ports_and_external_services(self):
        before = snapshot(self.home)
        report = linux_services.inventory(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertFalse(report["blocked"], report["conflicts"])
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["startup_order"], [
            "opencode-stack-storage.service",
            "opencode-stack-litellm.service",
            "opencode-stack-classification.service",
        ])
        units = {unit["name"]: unit for unit in report["units"]}
        self.assertEqual(units["opencode-stack-storage.service"]["dependencies"], [])
        self.assertEqual(
            units["opencode-stack-litellm.service"]["dependencies"],
            ["opencode-stack-storage.service"],
        )
        self.assertEqual(report["external_services"], [])
        self.assertEqual(report["remote_services"], [])
        self.assertIn("client", {item["component"] for item in report["configuration_only"]})
        self.assertEqual(report["credentials"], sorted(
            [
                {"reference": "env:OPENCODE_GATEWAY_KEY", "available": True},
                {"reference": "keychain:opencode-stack/database-url", "available": True},
                {"reference": "keychain:opencode-stack/litellm-master-key", "available": True},
            ],
            key=lambda item: item["reference"],
        ))
        self.assertNotIn(str(self.home), json.dumps(report))
        self.assertEqual(snapshot(self.home), before)
        self.assertEqual(self.manager.mutations(), [])

        split = linux_services.inventory(
            split_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertFalse(split["blocked"], split["conflicts"])
        self.assertEqual(split["units"], [])
        self.assertEqual(
            {item["component"] for item in split["remote_services"]},
            {"litellm", "classification", "storage", "secrets", "accounting"},
        )

    def test_unmanaged_external_service_is_reused_without_owning_its_unit(self):
        plan = local_plan()
        plan["services"]["storage"]["ownership"] = "unmanaged"
        plan["services"]["storage"]["adopt"] = True
        report = linux_services.inventory(
            plan, self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertFalse(report["blocked"], report["conflicts"])
        self.assertEqual(report["external_services"], [{
            "component": "storage",
            "host": "linux",
            "adopted": True,
            "handling": "external_reused",
        }])
        units = {unit["name"]: unit for unit in report["units"]}
        self.assertNotIn("opencode-stack-storage.service", units)
        self.assertEqual(
            units["opencode-stack-litellm.service"]["external_dependencies"],
            ["storage"],
        )
        self.assertEqual(units["opencode-stack-litellm.service"]["dependencies"], [])
        external_unit = self.home / ".config" / "systemd" / "user" / \
            "opencode-stack-storage.service"
        external_unit.parent.mkdir(parents=True, mode=0o700)
        external_unit.write_bytes(b"# external service owned elsewhere\n")
        external_unit.chmod(0o600)
        self.manager.states["opencode-stack-storage.service"] = "active"
        self.stage_plan(plan)
        result = linux_services.activate(
            plan, self.home, self.stage, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(result["status"], "active", result["conflicts"])
        self.assertEqual(self.manager.states["opencode-stack-storage.service"], "active")
        self.assertNotIn(("start", "opencode-stack-storage.service"), self.manager.calls)
        uninstalled = linux_services.uninstall(
            plan, self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(uninstalled["status"], "rolled-back")
        self.assertTrue(external_unit.exists())
        self.assertEqual(external_unit.read_bytes(), b"# external service owned elsewhere\n")
        self.assertEqual(self.manager.states["opencode-stack-storage.service"], "active")
        self.assertEqual(self.manager.actions(
            "stop", "disable") and [
                call for call in self.manager.actions("stop", "disable")
                if call[1] == "opencode-stack-storage.service"
            ], [])

        unadopted = deepcopy(plan)
        unadopted["services"]["storage"]["adopt"] = False
        blocked = linux_services.inventory(
            unadopted, self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertTrue(blocked["blocked"])
        self.assertIn("unmanaged_adoption", blocked["conflict_codes"])
    def test_stage_activate_status_rollback_uninstall_and_repeat_uninstall(self):
        user_dir = self.home / ".config" / "systemd" / "user"
        user_dir.mkdir(parents=True, mode=0o700)
        unrelated = user_dir / "other.service"
        unrelated.write_bytes(b"[Unit]\nDescription=unrelated\n")
        unrelated.chmod(0o600)
        note = self.home / "notes.txt"
        note.write_bytes(b"leave user notes untouched\n")
        before_stage = snapshot(self.home)
        staged = self.stage_plan()
        self.assertFalse(staged["blocked"], staged["conflicts"])
        self.assertEqual(staged["status"], "staged")
        self.assertEqual(snapshot(self.home), before_stage)
        self.assertEqual(set(staged["staged_units"]), {
            "opencode-stack-storage.service",
            "opencode-stack-litellm.service",
            "opencode-stack-classification.service",
        })
        stage_files = sorted(path.name for path in self.stage.iterdir())
        self.assertEqual(stage_files, [
            "opencode-stack-classification.service",
            "opencode-stack-litellm.service",
            "opencode-stack-storage.service",
        ])
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o700)
        ownership = self.root / "stage.ownership.json"
        self.assertEqual(stat.S_IMODE(ownership.stat().st_mode), 0o600)
        for name in stage_files:
            path = self.stage / name
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("fixture-provider-secret", text)
            self.assertNotIn("Environment=", text)
        litellm_unit = (self.stage / "opencode-stack-litellm.service").read_text(
            encoding="utf-8")
        self.assertIn("Requires=opencode-stack-storage.service", litellm_unit)
        self.assertIn("ExecStart=/bin/sh", litellm_unit)
        self.assertIn("UMask=0077", litellm_unit)
        with self.assertRaises(ValueError):
            linux_services.stage(
                local_plan(), self.home, self.stage,
                credential_check=self.credentials,
            )

        preview = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager,
            apply=False, credential_check=self.credentials,
        )
        self.assertFalse(preview["blocked"], preview["conflicts"])
        self.assertFalse(preview["applied"])
        self.assertEqual(self.manager.mutations(), [])
        self.assertFalse((user_dir / "opencode-stack-litellm.service").exists())

        active = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager,
            apply=True, credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active", active["conflicts"])
        self.assertTrue(active["applied"])
        self.assertEqual(
            [call[1] for call in self.manager.actions("start")],
            [
                "opencode-stack-storage.service",
                "opencode-stack-litellm.service",
                "opencode-stack-classification.service",
            ],
        )
        for name in stage_files:
            live = user_dir / name
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
            self.assertEqual(live.read_bytes(), (self.stage / name).read_bytes())
        managed = user_dir / linux_services.MANAGED_DIRECTORY
        self.assertEqual(stat.S_IMODE(managed.stat().st_mode), 0o700)
        for internal in ("manifest.json", "state.json"):
            self.assertEqual(stat.S_IMODE((managed / internal).stat().st_mode), 0o600)
        self.assertEqual(unrelated.read_bytes(), b"[Unit]\nDescription=unrelated\n")
        self.assertEqual(note.read_bytes(), b"leave user notes untouched\n")

        before_idempotent = snapshot(self.home)
        mutations = list(self.manager.mutations())
        again = linux_services.activate(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(again["status"], "active")
        self.assertEqual(self.manager.mutations(), mutations)
        self.assertEqual(snapshot(self.home), before_idempotent)

        status = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertEqual(status["status"], "active")
        self.assertTrue(status["healthy"])
        self.assertEqual(status["unrelated_units"], ["other.service"])
        self.assertTrue(all(unit["owned"] for unit in status["units"]))

        rollback_preview = linux_services.rollback(
            local_plan(), self.home, manager=self.manager, apply=False,
            credential_check=self.credentials,
        )
        self.assertIn("stop and disable", rollback_preview["message"])
        self.assertEqual(snapshot(self.home), before_idempotent)
        rollback = linux_services.rollback(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(rollback["status"], "inactive", rollback["conflicts"])
        self.assertEqual(
            [call[1] for call in self.manager.actions("stop")],
            [
                "opencode-stack-classification.service",
                "opencode-stack-litellm.service",
                "opencode-stack-storage.service",
            ],
        )
        for name in stage_files:
            self.assertTrue((user_dir / name).exists())
        status = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertEqual(status["status"], "inactive")
        self.assertFalse(status["active"])

        reactivated = linux_services.activate(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(reactivated["status"], "active")
        uninstalled = linux_services.uninstall(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(uninstalled["status"], "rolled-back", uninstalled["conflicts"])
        for name in stage_files:
            self.assertFalse((user_dir / name).exists())
        self.assertTrue(managed.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(note.read_bytes(), b"leave user notes untouched\n")
        status = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertEqual(status["status"], "rolled-back")
        self.assertEqual(status["unrelated_units"], ["other.service"])

        before_repeat = snapshot(self.home)
        mutations = list(self.manager.mutations())
        repeated = linux_services.uninstall(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(repeated["status"], "rolled-back")
        self.assertIn("already uninstalled", repeated["message"])
        self.assertEqual(self.manager.mutations(), mutations)
        self.assertEqual(snapshot(self.home), before_repeat)
        refused = linux_services.activate(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertTrue(refused["blocked"])
        self.assertIn("batch_uninstalled", refused["conflict_codes"])
        self.assertEqual(self.manager.mutations(), mutations)
        self.assertEqual(snapshot(self.home), before_repeat)

    def test_process_failure_restores_prior_state_and_restart_recovers_failed_unit(self):
        self.stage_plan()
        litellm = "opencode-stack-litellm.service"
        self.manager.fail_start.add(litellm)
        with self.assertRaisesRegex(linux_services.ServiceManagerError, "restored prior"):
            linux_services.activate(
                local_plan(), self.home, self.stage, manager=self.manager,
                apply=True, credential_check=self.credentials,
            )
        self.assertEqual(self.manager.states.get(litellm), "inactive")
        self.assertEqual(self.manager.states.get("opencode-stack-storage.service"), "inactive")
        status = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertEqual(status["status"], "inactive")
        self.assertFalse(status["blocked"], status["conflicts"])
        self.manager.fail_start.clear()
        active = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager,
            apply=True, credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active")
        self.assertEqual(
            [call[1] for call in self.manager.actions("start")][-3:],
            [
                "opencode-stack-storage.service",
                litellm,
                "opencode-stack-classification.service",
            ],
        )
        self.manager.states[litellm] = "failed"
        degraded = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertEqual(degraded["status"], "degraded")
        self.assertFalse(degraded["active"])
        self.manager.calls.clear()
        restarted = linux_services.restart(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(restarted["status"], "active", restarted["conflicts"])
        self.assertIn(("reset-failed", litellm), self.manager.calls)
        self.assertEqual(
            [call[1] for call in self.manager.actions("restart")],
            [
                "opencode-stack-storage.service",
                litellm,
                "opencode-stack-classification.service",
            ],
        )
        self.assertTrue(all(state == "active" for state in self.manager.states.values()))

    def test_interrupted_registration_is_recovered_without_removing_owned_files(self):
        self.stage_plan()
        litellm = "opencode-stack-litellm.service"
        storage = "opencode-stack-storage.service"
        self.manager.fail_start.add(litellm)
        self.manager.fail_stop.add(storage)
        with self.assertRaisesRegex(linux_services.ServiceManagerError, "run recover"):
            linux_services.activate(
                local_plan(), self.home, self.stage, manager=self.manager,
                apply=True, credential_check=self.credentials,
            )
        status = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertEqual(status["status"], "interrupted")
        self.assertTrue(status["managed"]["pending"])
        self.manager.fail_start.clear()
        self.manager.fail_stop.clear()
        preview = linux_services.recover(
            local_plan(), self.home, manager=self.manager, apply=False,
            credential_check=self.credentials,
        )
        self.assertIn("Would restore", preview["message"])
        recovered = linux_services.recover(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(recovered["status"], "inactive", recovered["conflicts"])
        self.assertEqual(recovered["managed"]["pending"], [])
        active = linux_services.activate(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active")

    def test_missing_secret_blocks_all_changes_without_echoing_values(self):
        secret_value = "fixture-secret-value-must-not-appear"
        checker = lambda reference: reference != "keychain:opencode-stack/database-url"
        report = linux_services.inventory(
            local_plan(), self.home, manager=self.manager,
            credential_check=checker,
        )
        self.assertTrue(report["blocked"])
        self.assertIn("missing_secret", report["conflict_codes"])
        self.assertIn("keychain:opencode-stack/database-url", " ".join(report["conflicts"]))
        self.assertNotIn(secret_value, json.dumps(report))
        staged = linux_services.stage(
            local_plan(), self.home, self.stage, credential_check=checker,
        )
        self.assertTrue(staged["blocked"])
        self.assertFalse(self.stage.exists())
        activate = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager, apply=True,
            credential_check=checker,
        )
        self.assertTrue(activate["blocked"])
        self.assertEqual(self.manager.mutations(), [])
        self.assertEqual(list(self.home.iterdir()), [])

        self.stage_plan()
        active = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active", active["conflicts"])
        removed = linux_services.uninstall(
            local_plan(), self.home, manager=self.manager, apply=True,
            credential_check=checker,
        )
        self.assertEqual(removed["status"], "rolled-back", removed["conflicts"])
        self.assertNotIn("missing_secret", removed["conflict_codes"])

    def test_port_collision_and_occupied_port_block_activation(self):
        collision = local_plan()
        collision["services"]["classification"]["endpoint"] = \
            "http://127.0.0.1:4412/v1/systemone"
        report = linux_services.inventory(
            collision, self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertTrue(report["blocked"])
        self.assertIn("port_collision", report["conflict_codes"])
        self.assertIn("4412", " ".join(report["conflicts"]))

        occupied = linux_services.inventory(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
            port_probe=lambda host, port: host == "127.0.0.1" and port == 4412,
        )
        self.assertTrue(occupied["blocked"])
        self.assertIn("port_in_use", occupied["conflict_codes"])
        activate = linux_services.activate(
            local_plan(), self.home, manager=self.manager, apply=False,
            credential_check=self.credentials,
            port_probe=lambda host, port: port == 4412,
        )
        self.assertTrue(activate["blocked"])
        self.assertEqual(self.manager.mutations(), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_foreign_reserved_unit_blocks_without_changing_it(self):
        user_dir = self.home / ".config" / "systemd" / "user"
        user_dir.mkdir(parents=True, mode=0o700)
        foreign = user_dir / "opencode-stack-litellm.service"
        foreign.write_bytes(b"# foreign unit must be preserved\n")
        foreign.chmod(0o600)
        before = snapshot(self.home)
        report = linux_services.inventory(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertTrue(report["blocked"])
        self.assertIn("unmanaged_unit_conflict", report["conflict_codes"])
        blocked_stage = linux_services.stage(
            local_plan(), self.home, self.stage,
            credential_check=self.credentials,
        )
        self.assertTrue(blocked_stage["blocked"])
        self.assertFalse(self.stage.exists())
        blocked_activate = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertTrue(blocked_activate["blocked"])
        self.assertEqual(self.manager.mutations(), [])
        self.assertEqual(snapshot(self.home), before)

    def test_unsafe_owned_unit_is_reported_as_drift_without_raising(self):
        self.stage_plan()
        active = linux_services.activate(
            local_plan(), self.home, self.stage, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active", active["conflicts"])
        target = self.home / ".config" / "systemd" / "user" / \
            "opencode-stack-litellm.service"
        target.chmod(0o666)
        before = snapshot(self.home)
        mutations = list(self.manager.mutations())
        report = linux_services.status(
            local_plan(), self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertTrue(report["blocked"])
        self.assertEqual(report["status"], "drift")
        self.assertIn("unit_drift", report["conflict_codes"])
        self.assertIn("unowned_unit_active", report["conflict_codes"])
        self.assertEqual(self.manager.mutations(), mutations)
        self.assertEqual(snapshot(self.home), before)

    def test_data_path_privacy_and_preservation(self):
        runtime = self.home / ".config" / "rex" / "gateway" / "runtime"
        runtime.mkdir(parents=True, mode=0o700)
        runtime.chmod(0o755)
        plan = local_plan()
        plan["services"]["litellm"]["adopt"] = True
        blocked = linux_services.inventory(
            plan, self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertTrue(blocked["blocked"])
        self.assertIn("unsafe_permissions", blocked["conflict_codes"])
        runtime.chmod(0o700)
        models = runtime / "models.bin"
        models.write_bytes(b"preserve model bytes\n")
        models.chmod(0o600)
        report = linux_services.inventory(
            plan, self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertFalse(report["blocked"], report["conflicts"])
        self.stage_plan(plan)
        active = linux_services.activate(
            plan, self.home, self.stage, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active", active["conflicts"])
        self.assertEqual(models.read_bytes(), b"preserve model bytes\n")
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
        linux_services.uninstall(
            plan, self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(models.read_bytes(), b"preserve model bytes\n")
        self.assertEqual(stat.S_IMODE(models.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)

    def test_cli_fixture_flow_and_tooling_registration(self):
        cli_plan = local_plan()
        cli_plan["services"]["secrets"]["backend"] = "environment"
        cli_plan["services"]["secrets"]["references"] = ["env:OPENCODE_GATEWAY_KEY"]
        environment = patch.dict(os.environ, {"OPENCODE_GATEWAY_KEY": "fixture-only"})
        environment.start()
        self.addCleanup(environment.stop)
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(cli_plan), encoding="utf-8")
        plan_path.chmod(0o600)
        before = snapshot(self.home)

        def run(*args):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = linux_services.main(list(args), manager=self.manager)
            return code, stdout.getvalue(), stderr.getvalue()

        code, out, err = run("inventory", "--plan", str(plan_path),
                             "--home", str(self.home))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "ready")
        self.assertNotIn(str(self.home), out)
        self.assertEqual(snapshot(self.home), before)
        code, out, err = run("stage", "--plan", str(plan_path),
                             "--home", str(self.home),
                             "--destination", str(self.stage))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "staged")
        code, out, err = run("activate", "--plan", str(plan_path),
                             "--home", str(self.home), "--stage", str(self.stage),
                             "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "active")
        code, out, err = run("status", "--plan", str(plan_path),
                             "--home", str(self.home))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "active")
        code, out, err = run("uninstall", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "rolled-back")
        code, out, err = run("uninstall", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("already uninstalled", json.loads(out)["message"])
        code, out, err = run("activate", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(out)["blocked"])

        self.assertTrue(affects_cli("gateway/linux_services.py"))
        self.assertTrue(affects_cli("gateway/test_linux_services.py"))

    def test_cli_lifecycle_options_keep_preview_read_only_and_restart_failed_unit(self):
        cli_plan = local_plan()
        cli_plan["services"]["secrets"]["backend"] = "environment"
        cli_plan["services"]["secrets"]["references"] = ["env:OPENCODE_GATEWAY_KEY"]
        environment = patch.dict(os.environ, {"OPENCODE_GATEWAY_KEY": "fixture-only"})
        environment.start()
        self.addCleanup(environment.stop)
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(cli_plan), encoding="utf-8")
        plan_path.chmod(0o600)
        litellm = "opencode-stack-litellm.service"

        def run(*args):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = linux_services.main(list(args), manager=self.manager)
            return code, stdout.getvalue(), stderr.getvalue()

        code, out, err = run("stage", "--plan", str(plan_path),
                             "--home", str(self.home),
                             "--destination", str(self.stage))
        self.assertEqual(code, 0, err)
        code, out, err = run("activate", "--plan", str(plan_path),
                             "--home", str(self.home), "--stage", str(self.stage),
                             "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "active")

        before_preview = snapshot(self.home)
        mutations = list(self.manager.mutations())
        code, out, err = run("rollback", "--plan", str(plan_path),
                             "--home", str(self.home))
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["applied"])
        self.assertIn("Would stop and disable", json.loads(out)["message"])
        self.assertEqual(self.manager.mutations(), mutations)
        self.assertEqual(snapshot(self.home), before_preview)

        code, out, err = run("rollback", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "inactive")
        code, out, err = run("activate", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "active")

        self.manager.states[litellm] = "failed"
        code, out, err = run("status", "--plan", str(plan_path),
                             "--home", str(self.home))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "degraded")
        mutations = list(self.manager.mutations())
        code, out, err = run("restart", "--plan", str(plan_path),
                             "--home", str(self.home))
        self.assertEqual(code, 0, err)
        self.assertIn("Would restart managed Linux units in order", json.loads(out)["message"])
        self.assertEqual(self.manager.mutations(), mutations)
        self.manager.calls.clear()
        code, out, err = run("restart", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "active")
        self.assertIn(("reset-failed", litellm), self.manager.calls)
        self.assertTrue(all(state == "active" for state in self.manager.states.values()))

        code, out, err = run("uninstall", "--plan", str(plan_path),
                             "--home", str(self.home), "--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "rolled-back")

    def test_database_and_user_settings_survive_lifecycle_and_rollback(self):
        runtime = self.home / ".config" / "rex" / "gateway" / "runtime"
        database = runtime / "postgres"
        database.mkdir(parents=True, mode=0o700)
        runtime.chmod(0o700)
        database.chmod(0o700)
        database_file = database / "data.bin"
        database_file.write_bytes(b"preserve database bytes\n")
        database_file.chmod(0o600)
        settings = self.home / ".config" / "opencode" / "opencode.json"
        settings.parent.mkdir(parents=True, mode=0o700)
        settings.write_bytes(b'{"theme":"fixture"}\n')
        settings.chmod(0o600)
        plan = local_plan()
        for component in ("client", "litellm", "storage"):
            plan["services"][component]["adopt"] = True
        report = linux_services.inventory(
            plan, self.home, manager=self.manager,
            credential_check=self.credentials,
        )
        self.assertFalse(report["blocked"], report["conflicts"])
        self.stage_plan(plan)
        active = linux_services.activate(
            plan, self.home, self.stage, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(active["status"], "active", active["conflicts"])
        self.assertEqual(database_file.read_bytes(), b"preserve database bytes\n")
        self.assertEqual(settings.read_bytes(), b'{"theme":"fixture"}\n')
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
        rolled_back = linux_services.rollback(
            plan, self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(rolled_back["status"], "inactive", rolled_back["conflicts"])
        uninstalled = linux_services.uninstall(
            plan, self.home, manager=self.manager, apply=True,
            credential_check=self.credentials,
        )
        self.assertEqual(uninstalled["status"], "rolled-back", uninstalled["conflicts"])
        self.assertEqual(database_file.read_bytes(), b"preserve database bytes\n")
        self.assertEqual(settings.read_bytes(), b'{"theme":"fixture"}\n')
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
