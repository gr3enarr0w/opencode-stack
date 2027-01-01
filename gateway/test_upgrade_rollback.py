"""Offline acceptance tests for compatibility checks and safe upgrades.

Every host is a disposable temporary home with synthetic LaunchAgent stages and
an in-memory launchctl double.  No network, Keychain, provider credits, real
launchd or user state is touched.
"""

import json
import io
from contextlib import redirect_stdout, redirect_stderr
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import plistlib
import stat
import tempfile
import threading
import unittest
from unittest import mock

import installer_ssh
import managed_jobs
import provision_runtime
import provision_mac
import service_lifecycle
import setup_service
import tooling_changes
import update_journal
import upgrade_rollback


NAMES = (
    "local.opencodestack.broker.plist",
    "local.opencodestack.catalog.plist",
)
LABELS = tuple(name[:-6] for name in NAMES)
ARTIFACT_CONFIG = ".config/rex/gateway/runtime/config.json"


class FakeLaunchctl:
    """In-memory launchctl double isolated to one synthetic host."""

    def __init__(self, domain):
        self.domain = domain
        self.loaded_paths = set()
        self.calls = []
        self.failures = set()

    def loaded(self, path):
        self.calls.append(("print", str(path)))
        return str(path) in self.loaded_paths

    def change(self, path, active):
        operation = "bootstrap" if active else "bootout"
        self.calls.append((operation, str(path)))
        label = Path(path).stem
        if (operation, label) in self.failures:
            raise ValueError(f"launchctl {operation} failed for {label} (exit 5)")
        if active:
            self.loaded_paths.add(str(path))
        else:
            self.loaded_paths.discard(str(path))

    def mutations(self):
        return [call for call in self.calls if call[0] != "print"]


class OneShotFailLaunchctl(FakeLaunchctl):
    """Fail the next matching operation, then allow recovery to proceed."""

    def change(self, path, active):
        operation = "bootstrap" if active else "bootout"
        label = Path(path).stem
        if (operation, label) in self.failures:
            self.calls.append((operation, str(path)))
            self.failures.discard((operation, label))
            raise ValueError(f"launchctl {operation} failed for {label} (exit 5)")
        super().change(path, active)


class SyntheticHost:
    def __init__(self, root, name, domain):
        self.name = name
        self.root = root / name
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.home.chmod(0o700)
        self.launchctl = FakeLaunchctl(domain)


class UpgradeRollbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o700)
        self.profiles = self.root / "profiles"
        self.profiles.mkdir(mode=0o700)
        self.profiles.chmod(0o700)

    # -- fixtures ---------------------------------------------------------

    def write_fixture_file(self, path, content, mode=0o600):
        if isinstance(content, str):
            content = content.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def make_hosts(self, tag, domain_base=1000):
        parent = self.root / tag
        parent.mkdir(mode=0o700)
        parent.chmod(0o700)
        return (
            SyntheticHost(parent, "host-one", f"gui/{domain_base + 1}"),
            SyntheticHost(parent, "host-two", f"gui/{domain_base + 2}"),
        )

    def make_deployment(self, name):
        directory = self.root / name
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        return directory

    def make_stage(self, name, tag, artifacts=None):
        parent = self.root / "stage-store"
        parent.mkdir(mode=0o700, exist_ok=True)
        parent.chmod(0o700)
        stage = parent / name
        stage.mkdir(mode=0o700)
        stage.chmod(0o700)
        jobs = {}
        for job_name in NAMES:
            data = plistlib.dumps({
                "Label": job_name[:-6],
                "ProgramArguments": ["/bin/sh", f"/synthetic/{tag}/run-service.sh"],
                "EnvironmentVariables": {"FIXTURE_GENERATION": tag},
            })
            path = stage / job_name
            path.write_bytes(data)
            path.chmod(0o600)
            jobs[job_name] = managed_jobs.sha256(data).hexdigest()
        record = {"jobs": jobs}
        if artifacts is not None:
            artifacts_dir = stage / managed_jobs.ARTIFACTS
            artifacts_dir.mkdir(mode=0o700)
            artifacts_dir.chmod(0o700)
            specs = {}
            for index, (relative, (data, mode)) in enumerate(sorted(artifacts.items())):
                source = f"fixture-artifact-{index}"
                source_path = artifacts_dir / source
                source_path.write_bytes(data)
                source_path.chmod(0o600)
                specs[relative] = {
                    "source": source,
                    "sha256": managed_jobs.sha256(data).hexdigest(),
                    "mode": mode,
                }
            record = {"version": 2, "jobs": jobs, "artifacts": specs}
        manifest = parent / (name + ".ownership.json")
        manifest.write_text(json.dumps(record, sort_keys=True), encoding="ascii")
        manifest.chmod(0o600)
        return stage

    def make_gateway(self, tag):
        suffix = 0
        while True:
            suffix += 1
            gateway = self.root / f"provision-source-{tag}-{suffix}"
            if not gateway.exists():
                break
        gateway.mkdir(mode=0o700)
        gateway.chmod(0o700)
        pins = {
            "opencode_npm": "@opencode/cli@latest",
            "dcp_npm": "@tarquinen/opencode-dcp@3.2.2",
            "litellm_requirement": "litellm[proxy]==1.113.4",
            "prisma_requirement": "prisma==0.15.0",
            "postgres_local": "18.3",
        }
        self.write_fixture_file(gateway / "versions.json", json.dumps(pins))
        for name in (
            "resolve-python.sh",
            "resolve-postgres.sh",
            "install_inventory.py",
            "update_opencode.py",
            "stage_launchagents.py",
        ):
            self.write_fixture_file(gateway / name, f"# fixture {tag} {name}\n")
        packages = [pins["dcp_npm"], *provision_runtime.LOCAL_PLUGINS]
        self.write_fixture_file(
            gateway / "opencode" / "opencode.json",
            json.dumps({
                "plugins": [{"package": package} for package in packages],
                "instructions": [
                    "./sprint-instructions.md",
                    "./plugins/engram-memory/instructions.md",
                ],
                "fixture": tag,
            }),
        )
        self.write_fixture_file(
            gateway / "opencode" / "sprint-instructions.md",
            f"# Fixture instructions {tag}\n",
        )
        self.write_fixture_file(
            gateway / "opencode" / "dcp.jsonc",
            json.dumps({"enabled": True}),
        )
        for plugin, files in provision_runtime.PLUGIN_FILES.items():
            for filename in files:
                self.write_fixture_file(
                    gateway / "opencode" / "plugins" / plugin / filename,
                    f"# fixture {tag} {plugin}/{filename}\n",
                )
        self.write_fixture_file(
            gateway / "opencode" / "upstream-skills" / "catalog.json",
            json.dumps([{"id": "sample-skill"}]),
        )
        self.write_fixture_file(
            gateway / "opencode" / "upstream-skills" / "sample-skill" / "SKILL.md",
            f"# Sample skill {tag}\n",
        )
        template = plistlib.dumps({
            "Label": "local.opencodestack.litellm",
            "ProgramArguments": [
                "/bin/sh",
                provision_runtime.GATEWAY_MARKER + "/run-service.sh",
                "litellm",
            ],
        })
        self.write_fixture_file(gateway / "local.opencodestack.litellm.plist", template)
        return gateway

    def file_identity(self, path):
        info = path.lstat()
        return stat.S_IMODE(info.st_mode), info.st_ino, path.read_bytes()

    def seed_user_state(self, host):
        files = {
            ".config/opencode/opencode.json": f'{{"model":"{host.name}/auto"}}\n',
            ".local/state/opencode/memory.json": f'{{"owner":"{host.name}"}}\n',
            ".config/opencode/plugins/local-extension/index.ts":
                f"export const host = {host.name!r}\n",
            ".config/rex/gateway/runtime/unrelated-settings.json":
                f'{{"preserved":"{host.name}"}}\n',
            "Library/LaunchAgents/unrelated-fixture.plist":
                f"{host.name} unrelated launch agent fixture\n",
        }
        baseline = {}
        for relative, content in files.items():
            path = host.home / relative
            self.write_fixture_file(path, content)
            baseline[relative] = self.file_identity(path)
        return baseline

    def assert_preserved(self, host, baseline):
        for relative, expected in baseline.items():
            path = host.home / relative
            self.assertTrue(path.is_file(), f"missing preserved fixture: {relative}")
            self.assertEqual(
                self.file_identity(path), expected,
                f"preserved fixture changed on {host.name}: {relative}",
            )

    def assert_registered(self, host):
        target = host.home / "Library" / "LaunchAgents"
        self.assertEqual(
            host.launchctl.loaded_paths,
            {str(target / name) for name in NAMES},
        )

    def assert_stage_applied(self, host, stage, artifacts, expected_jobs=None):
        target = host.home / "Library" / "LaunchAgents"
        expected_jobs = expected_jobs or {}
        for name in NAMES:
            live = target / name
            expected = expected_jobs.get(name, (stage / name).read_bytes())
            self.assertEqual(live.read_bytes(), expected)
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
            self.assertEqual(live.stat().st_nlink, 2)
        for relative, (data, mode) in artifacts.items():
            live = host.home / relative
            self.assertEqual(live.read_bytes(), data)
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), mode)
            self.assertEqual(live.stat().st_nlink, 2)

    def apply_and_activate(self, host, stage, artifacts):
        managed_jobs.manage(host.home, stage, "apply")
        if setup_service.inspect_inputs(host.home)["status"] == "applied":
            setup_service.activate(host.home, host.launchctl, apply=True)
        else:
            message = service_lifecycle.manage(
                host.home, host.launchctl, "activate", apply=True)
            self.assertIn("registrations loaded", message)
        self.assert_stage_applied(host, stage, artifacts)
        self.assert_registered(host)

    def provision_inputs(self, hosts, gateway):
        identities = {}
        for index, host in enumerate(hosts):
            profile = self.profiles / f"{host.name}-{index}-{gateway.name}.json"
            profile.write_text(json.dumps({
                "profiles": [{
                    "id": "fixture",
                    "connected": True,
                    "operator": f"{host.name} operator",
                    "account": f"{host.name} account",
                    "endpoint": f"http://127.0.0.1:{45301 + index}/v1",
                    "api_key_env": f"FIXTURE_PROVIDER_KEY_{index + 1}",
                }],
                "routes": [{
                    "alias": "local-chat",
                    "profile": "fixture",
                    "model": "openai/local-chat",
                }],
            }), encoding="utf-8")
            profile.chmod(0o600)
            result = setup_service.provision_inputs(host.home, gateway, profile, apply=True)
            self.assertEqual(result["status"], "applied")
            identities[host.name] = {
                "profile": self.file_identity(setup_service.profile_path(host.home)),
                "wrapper": self.file_identity(setup_service.wrapper_path(host.home)),
            }
        return identities

    def host_specs(self, hosts, stage, previous="v1", desired="v2"):
        integrity = update_journal.stage_integrity(stage)
        return {
            host.name: {
                "domain": host.launchctl.domain,
                "components": {
                    "managed_jobs": {
                        "previous": previous,
                        "desired": desired,
                        "integrity": integrity,
                    },
                },
            }
            for host in hosts
        }

    def releases(self):
        first = {
            "revision": "release-1",
            "components": {
                "client": "1.0.0",
                "gateway": "1.0.0",
                "plugin": "1.0.0",
                "configuration": "schema-1",
                "data": "v1",
            },
        }
        second = {
            "revision": "release-2",
            "components": {
                "client": "1.1.0",
                "gateway": "1.1.0",
                "plugin": "1.1.0",
                "configuration": "schema-1",
                "data": "v1",
            },
        }
        compatibility = [
            {"component": "client", "from": "1.0.0", "to": "1.1.0", "compatible": True},
            {"component": "gateway", "from": "1.0.0", "to": "1.1.0", "compatible": True},
            {"component": "plugin", "from": "1.0.0", "to": "1.1.0", "compatible": True},
        ]
        return first, second, compatibility

    def make_plan(self, name, hosts, stage, *, releases=None, compatibility=None,
                  migration_plans=None, owned_paths=None):
        first, second, default_rules = self.releases()
        return upgrade_rollback.build_plan(
            name,
            self.host_specs(hosts, stage),
            releases if releases is not None else [first, second],
            compatibility=compatibility if compatibility is not None else default_rules,
            migration_plans=migration_plans,
            owned_paths=owned_paths,
        )

    def make_health(self, hosts, fail_host=None, fail_revision=None, *,
                    fail_hook=None, secret=None):
        calls = []
        controls = {}
        for host in hosts:
            per_host = {}
            for check in upgrade_rollback.HEALTH_CHECKS:
                def callback(check=check, **context):
                    calls.append((context["host"], check, context["revision"]))
                    if (
                        context["host"] == fail_host
                        and context["revision"] == fail_revision
                    ):
                        if fail_hook is not None:
                            fail_hook(context)
                        if secret is not None:
                            raise RuntimeError(
                                f"{check} denied for {context['home']} with "
                                f"{context['env'].get('PROVIDER_API_KEY', secret)}"
                            )
                        return {"ok": False, "error": "injected stale health state"}
                    return {"ok": True}
                per_host[check] = callback
            controls[host.name] = per_host
        return controls, calls

    def make_runtimes(self, hosts, stage, *, health=None, reachable=None,
                      env=None):
        runtimes = {}
        for index, host in enumerate(hosts):
            runtime = {
                "home": host.home,
                "launchctl": host.launchctl,
                "stage": stage,
                "env": dict(env or {}),
            }
            if reachable is not None:
                runtime["reachable"] = lambda name=host.name: reachable[name]
            if health is not None:
                runtime["health"] = health[host.name]
            runtimes[host.name] = runtime
        return runtimes

    def prepare_upgrade(self, tag, *, gateway=None, domain_base=1000):
        hosts = self.make_hosts(tag, domain_base=domain_base)
        artifacts_v1 = {ARTIFACT_CONFIG: (b'{"generation":1}\n', 0o600)}
        artifacts_v2 = {ARTIFACT_CONFIG: (b'{"generation":2}\n', 0o600)}
        stage_v1 = self.make_stage(f"{tag}-v1", "v1", artifacts=artifacts_v1)
        stage_v2 = self.make_stage(f"{tag}-v2", "v2", artifacts=artifacts_v2)
        baselines = {}
        for host in hosts:
            baselines[host.name] = self.seed_user_state(host)
        identities = (
            self.provision_inputs(hosts, gateway) if gateway is not None else {}
        )
        for host in hosts:
            self.apply_and_activate(host, stage_v1, artifacts_v1)
        directory = self.make_deployment(f"deployment-{tag}")
        plan = self.make_plan(f"deployment-{tag}", hosts, stage_v2)
        upgrade_rollback.write_plan(directory, plan)
        return {
            "hosts": hosts,
            "stage_v1": stage_v1,
            "stage_v2": stage_v2,
            "artifacts_v1": artifacts_v1,
            "artifacts_v2": artifacts_v2,
            "baselines": baselines,
            "identities": identities,
            "directory": directory,
            "plan": plan,
        }

    # -- tests ------------------------------------------------------------

    def test_success_and_rollback_keep_state_and_private_backups(self):
        gateway = self.make_gateway("success")
        fixture = self.prepare_upgrade("success", gateway=gateway)
        hosts = fixture["hosts"]
        directory = fixture["directory"]
        plan = fixture["plan"]
        stage_v2 = fixture["stage_v2"]
        health, calls = self.make_health(hosts)
        env = {"PROVIDER_API_KEY": "fixture-secret-value"}
        runtimes = self.make_runtimes(hosts, stage_v2, health=health, env=env)

        before_preview = {
            host.name: (host.launchctl.mutations(), host.home.joinpath(
                ".config/opencode/opencode.json").read_bytes())
            for host in hosts
        }
        preview = upgrade_rollback.preview(directory, runtimes, health=health)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["compatibility"], "verified")
        self.assertFalse((directory / upgrade_rollback.BACKUP_NAME).exists())
        for host in hosts:
            self.assertEqual(host.launchctl.mutations(), before_preview[host.name][0])
            self.assertEqual(
                host.home.joinpath(".config/opencode/opencode.json").read_bytes(),
                before_preview[host.name][1],
            )

        result = upgrade_rollback.apply(directory, runtimes, health=health)
        self.assertEqual(result["status"], "applied")
        self.assertTrue(result["complete"])
        self.assertEqual(upgrade_rollback.status(directory)["phase"], "applied")
        self.assertEqual(update_journal.status(directory)["phase"], "completed")
        for host in hosts:
            self.assert_stage_applied(host, stage_v2, fixture["artifacts_v2"])
            self.assert_registered(host)
            self.assert_preserved(host, fixture["baselines"][host.name])
            if gateway is not None:
                self.assertEqual(
                    self.file_identity(setup_service.profile_path(host.home)),
                    fixture["identities"][host.name]["profile"],
                )
                self.assertEqual(
                    self.file_identity(setup_service.wrapper_path(host.home)),
                    fixture["identities"][host.name]["wrapper"],
                )
        for host_name in ("host-one", "host-two"):
            for check in upgrade_rollback.HEALTH_CHECKS:
                self.assertIn((host_name, check, "release-2"), calls)

        plan_id = upgrade_rollback.plan_id(plan)
        backup_root = directory / upgrade_rollback.BACKUP_NAME
        self.assertEqual(stat.S_IMODE(backup_root.stat().st_mode), 0o700)
        plan_backup = backup_root / plan_id[:24]
        self.assertEqual(stat.S_IMODE(plan_backup.stat().st_mode), 0o700)
        for host_name in ("host-one", "host-two"):
            host_backup = plan_backup / host_name
            self.assertEqual(stat.S_IMODE(host_backup.stat().st_mode), 0o700)
            manifest_path = host_backup / "manifest.json"
            self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertIn(".config/opencode/opencode.json", manifest["paths"])
            self.assertIn(
                "Library/LaunchAgents/.opencode-stack-service-lifecycle.json",
                manifest["paths"],
            )
            self.assertIn(
                "Library/LaunchAgents/.opencode-stack-managed-jobs/backup.json",
                manifest["paths"],
            )
            objects_dir = host_backup / "objects"
            self.assertEqual(stat.S_IMODE(objects_dir.stat().st_mode), 0o700)
            for item in objects_dir.iterdir():
                self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE((directory / upgrade_rollback.PLAN_NAME).stat().st_mode),
            0o600,
        )
        self.assertEqual(
            stat.S_IMODE((directory / upgrade_rollback.STATE_NAME).stat().st_mode),
            0o600,
        )

        # A newer user edit to an owned setting and a new unmanaged file must
        # survive rollback byte-for-byte.
        edited = {}
        for host in hosts:
            config = host.home / ".config/opencode/opencode.json"
            config.write_bytes(b'{"model":"newer-user-edit"}\n')
            config.chmod(0o600)
            edited[host.name] = self.file_identity(config)
            extra = host.home / ".config/opencode/plugins/local-extension/new.ts"
            extra.write_bytes(b"export const newer = true\n")
            extra.chmod(0o600)
            edited[host.name + ":extra"] = self.file_identity(extra)

        rolled = upgrade_rollback.rollback(
            directory, runtimes, health=health, apply=True)
        self.assertEqual(rolled["status"], "rolled-back")
        self.assertTrue(rolled["complete"])
        self.assertEqual(upgrade_rollback.status(directory)["phase"], "rolled-back")
        self.assertEqual(update_journal.status(directory)["phase"], "rolled-back")
        for host in hosts:
            self.assert_stage_applied(host, fixture["stage_v1"], fixture["artifacts_v1"])
            self.assert_registered(host)
            self.assert_preserved(host, {
                key: value
                for key, value in fixture["baselines"][host.name].items()
                if key != ".config/opencode/opencode.json"
            })
            self.assertEqual(
                self.file_identity(host.home / ".config/opencode/opencode.json"),
                edited[host.name],
            )
            self.assertEqual(
                self.file_identity(
                    host.home / ".config/opencode/plugins/local-extension/new.ts"),
                edited[host.name + ":extra"],
            )
            self.assertIn(
                ".config/opencode/opencode.json",
                rolled["hosts"][host.name]["preserved_edits"],
            )
            if gateway is not None:
                self.assertEqual(
                    self.file_identity(setup_service.profile_path(host.home)),
                    fixture["identities"][host.name]["profile"],
                )
                self.assertEqual(
                    self.file_identity(setup_service.wrapper_path(host.home)),
                    fixture["identities"][host.name]["wrapper"],
                )
        for host_name in ("host-one", "host-two"):
            for check in upgrade_rollback.HEALTH_CHECKS:
                self.assertIn((host_name, check, "release-1"), calls)
        evidence = upgrade_rollback.read_evidence(directory)
        self.assertTrue(evidence)
        self.assertTrue(all(entry["error"] is None for entry in evidence))

    def test_incompatible_and_irreversible_plans_refused_before_writes(self):
        first, second, rules = self.releases()
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError, r"plugin 1\.0\.0 -> 1\.1\.0"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second], compatibility=rules[:2])
        denied_rule = [*rules, {
            "component": "plugin", "from": "1.0.0", "to": "1.1.0",
            "compatible": False,
        }]
        with self.assertRaisesRegex(upgrade_rollback.CompatibilityError, "incompatible"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second], compatibility=denied_rule)

        third = {
            "revision": "release-3",
            "components": {
                **second["components"],
                "client": "2.0.0",
            },
        }
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError, r"release-2 -> release-3"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second, third],
                compatibility=[
                    *rules,
                    {"component": "client", "from": "1.1.0", "to": "2.0.0",
                     "compatible": False},
                ],
            )

        migrating = {
            "revision": "release-migrating",
            "components": {**first["components"], "data": "v2"},
            "migrations": [{
                "component": "data",
                "from": "v1",
                "to": "v2",
                "irreversible": True,
            }],
        }
        migration_rules = [{
            "component": "data", "from": "v1", "to": "v2", "compatible": True,
        }]
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError, "requires a recoverable plan"):
            upgrade_rollback.validate_compatibility_chain(
                [first, migrating], compatibility=migration_rules)
        plans = {
            "data:v1:v2": {
                "backup": [".local/state/opencode"],
                "restore": "restore the retained data snapshot",
            },
        }
        normalized, _, _, checked = upgrade_rollback.validate_compatibility_chain(
            [first, migrating],
            compatibility=migration_rules,
            migration_plans=plans,
        )
        self.assertEqual(checked[0]["migrations"][0]["plan"], plans["data:v1:v2"])
        self.assertEqual(normalized[1]["components"]["data"], "v2")

        hosts = self.make_hosts("compatibility")
        stage = self.make_stage("compatibility-v2", "v2")
        name = "deployment-compatibility"
        directory = self.make_deployment(name)
        with self.assertRaises(upgrade_rollback.CompatibilityError):
            upgrade_rollback.build_plan(
                name, self.host_specs(hosts, stage), [first, migrating],
                compatibility=migration_rules,
            )
        self.assertEqual(list(directory.iterdir()), [])

        valid = self.make_plan(name, hosts, stage)
        tampered = json.loads(json.dumps(valid))
        tampered["releases"][1]["components"]["plugin"] = "9.9.9"
        with self.assertRaises(upgrade_rollback.CompatibilityError):
            upgrade_rollback.write_plan(directory, tampered)
        self.assertEqual(list(directory.iterdir()), [])

        upgrade_rollback.write_plan(directory, valid)
        with self.assertRaisesRegex(
                upgrade_rollback.UpgradeRollbackError, "missing injected health"):
            upgrade_rollback.apply(
                directory,
                self.make_runtimes(hosts, stage),
                health={"host-one": {}},
            )
        self.assertFalse((directory / upgrade_rollback.STATE_NAME).exists())
        self.assertFalse((directory / upgrade_rollback.BACKUP_NAME).exists())
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

    def test_all_components_and_intermediate_pairs_are_checked(self):
        first = self.releases()[0]
        second = {
            "revision": "release-2",
            "components": {
                **first["components"],
                "configuration": "schema-2",
                "data": "v2",
            },
            "migrations": [
                {
                    "component": "configuration",
                    "from": "schema-1",
                    "to": "schema-2",
                    "irreversible": True,
                },
                {
                    "component": "data",
                    "from": "v1",
                    "to": "v2",
                    "recoverable": False,
                },
            ],
        }
        third = {
            "revision": "release-3",
            "components": {
                **second["components"],
                "client": "1.1.0",
                "gateway": "1.1.0",
                "plugin": "1.1.0",
            },
        }
        base_rules = [
            {
                "component": "configuration",
                "from": "schema-1",
                "to": "schema-2",
                "compatible": True,
            },
            {
                "component": "data",
                "from": "v1",
                "to": "v2",
                "compatible": True,
            },
        ]
        chain_rules = base_rules + [
            {
                "component": component,
                "from": "1.0.0",
                "to": "1.1.0",
                "compatible": True,
            }
            for component in ("client", "gateway", "plugin")
        ]
        plans = {
            "configuration:schema-1:schema-2": {
                "backup": [".config/opencode/opencode.json"],
                "restore": "restore configuration snapshot",
            },
            "data:v1:v2": {
                "backup": [".local/state/opencode"],
                "restore": "restore data snapshot",
            },
        }
        configuration_plan = {
            "configuration:schema-1:schema-2": plans[
                "configuration:schema-1:schema-2"
            ],
        }

        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError,
                r"no compatibility rule for configuration schema-1 -> schema-2"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second], compatibility=base_rules[1:])
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError,
                r"incompatible configuration transition"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second],
                compatibility=[
                    {**base_rules[0], "compatible": False},
                    base_rules[1],
                ],
            )
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError,
                r"incompatible data transition"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second],
                compatibility=[
                    base_rules[0],
                    {**base_rules[1], "compatible": False},
                ],
                migration_plans=plans,
            )
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError,
                r"irreversible configuration migration schema-1 -> schema-2 "
                r"requires a recoverable plan"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second], compatibility=base_rules)
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError,
                r"irreversible data migration v1 -> v2 "
                r"requires a recoverable plan"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second],
                compatibility=base_rules,
                migration_plans=configuration_plan,
            )
        _, _, _, checked = upgrade_rollback.validate_compatibility_chain(
            [first, second],
            compatibility=base_rules,
            migration_plans=plans,
        )
        self.assertEqual(
            [entry["component"] for entry in checked[0]["migrations"]],
            ["configuration", "data"],
        )
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError,
                r"no compatibility rule for plugin 1\.0\.0 -> 1\.1\.0 "
                r"\(release-2 -> release-3\)"):
            upgrade_rollback.validate_compatibility_chain(
                [first, second, third],
                compatibility=chain_rules[:-1],
                migration_plans=plans,
            )
        _, _, _, checked_chain = upgrade_rollback.validate_compatibility_chain(
            [first, second, third],
            compatibility=chain_rules,
            migration_plans=plans,
        )
        self.assertEqual(
            [(pair["from"], pair["to"]) for pair in checked_chain],
            [("release-1", "release-2"), ("release-2", "release-3")],
        )
        self.assertTrue(
            checked_chain[1]["components"]["plugin"]["compatible"])

    def test_owned_restore_order_puts_service_state_before_client_and_data(self):
        hosts = self.make_hosts("restore-order", domain_base=2700)
        stage = self.make_stage("restore-order-v2", "v2")
        owned = [
            ".local/state/opencode/data.json",
            ".config/opencode/opencode.json",
            ".config/opencode/plugins/local-extension/index.ts",
            ".config/rex/gateway-private/providers.json",
            "Library/LaunchAgents/.opencode-stack-service-lifecycle.json",
        ]
        plan = self.make_plan(
            "deployment-restore-order", hosts, stage, owned_paths=owned)
        self.assertEqual(
            upgrade_rollback._ordered_owned_paths(plan),
            [
                "Library/LaunchAgents/.opencode-stack-service-lifecycle.json",
                ".config/rex/gateway-private/providers.json",
                ".config/opencode/plugins/local-extension/index.ts",
                ".config/opencode/opencode.json",
                ".local/state/opencode/data.json",
            ],
        )

    def test_each_health_check_individually_gates_activation(self):
        domain_base = 2800
        for check_index, check in enumerate(upgrade_rollback.HEALTH_CHECKS):
            for host_index in (0, 1):
                with self.subTest(check=check, host=host_index):
                    tag = f"health-check-{check_index}-{host_index}"
                    fixture = self.prepare_upgrade(
                        tag,
                        domain_base=domain_base + check_index * 20 + host_index * 10,
                    )
                    hosts = fixture["hosts"]
                    fail_host = hosts[host_index]
                    controls, _ = self.make_health(hosts)
                    original = controls[fail_host.name][check]

                    def failing(_check=check, _host=fail_host, _original=original, **context):
                        if (
                            context["host"] == _host.name
                            and context["check"] == _check
                            and context["revision"] == "release-2"
                        ):
                            return {
                                "ok": False,
                                "error": f"injected {_check} failure",
                            }
                        return _original(**context)

                    controls[fail_host.name][check] = failing
                    runtimes = self.make_runtimes(
                        hosts, fixture["stage_v2"], health=controls)
                    result = upgrade_rollback.apply(
                        fixture["directory"], runtimes, health=controls)
                    self.assertEqual(result["status"], "rolled-back")
                    self.assertTrue(result["complete"])
                    self.assertEqual(result["failure"]["operation"], "activate")
                    for host in hosts:
                        self.assert_stage_applied(
                            host, fixture["stage_v1"], fixture["artifacts_v1"])
                        self.assert_registered(host)
                        self.assert_preserved(
                            host, fixture["baselines"][host.name])
                    evidence = upgrade_rollback.read_evidence(
                        fixture["directory"])
                    failed = [
                        entry for entry in evidence
                        if not entry["ok"]
                        and entry["operation"] == "activate"
                        and entry["host"] == fail_host.name
                        and entry["check"] == check
                    ]
                    self.assertTrue(failed)
                    self.assertEqual(
                        upgrade_rollback.status(fixture["directory"])["phase"],
                        "rolled-back",
                    )

    def test_failed_health_on_either_host_rolls_back_and_redacts(self):
        for case_index, fail_index in enumerate((0, 1)):
            with self.subTest(fail_host=fail_index):
                fixture = self.prepare_upgrade(
                    f"health-{case_index}", domain_base=2000 + case_index * 10)
                hosts = fixture["hosts"]
                fail_host = hosts[fail_index]
                secret = "sk-fixture-super-secret-123456789"
                controls, _ = self.make_health(
                    hosts,
                    fail_host=fail_host.name,
                    fail_revision="release-2",
                    secret=secret,
                )
                runtimes = self.make_runtimes(
                    hosts, fixture["stage_v2"], health=controls,
                    env={"PROVIDER_API_KEY": secret},
                )
                result = upgrade_rollback.apply(
                    fixture["directory"], runtimes, health=controls)
                self.assertEqual(result["status"], "rolled-back")
                self.assertTrue(result["complete"])
                self.assertEqual(result["failure"]["operation"], "activate")
                self.assertNotIn(secret, result["failure"]["message"])
                self.assertNotIn(str(fail_host.home), result["failure"]["message"])
                for host in hosts:
                    self.assert_stage_applied(
                        host, fixture["stage_v1"], fixture["artifacts_v1"])
                    self.assert_registered(host)
                    self.assert_preserved(host, fixture["baselines"][host.name])
                evidence = upgrade_rollback.read_evidence(fixture["directory"])
                failed = [
                    entry for entry in evidence
                    if not entry["ok"] and entry["operation"] == "activate"
                ]
                self.assertTrue(failed)
                self.assertTrue(any(entry["host"] == fail_host.name for entry in failed))
                for entry in evidence:
                    if entry["error"] is not None:
                        self.assertNotIn(secret, entry["error"])
                        self.assertNotIn(str(fail_host.home), entry["error"])
                        self.assertNotIn(str(fixture["directory"]), entry["error"])

    def test_failed_activation_on_either_host_restores_previous_pair(self):
        for case_index, fail_index in enumerate((0, 1)):
            with self.subTest(fail_host=fail_index):
                fixture = self.prepare_upgrade(
                    f"activation-{case_index}", domain_base=2200 + case_index * 10)
                hosts = fixture["hosts"]
                for host in hosts:
                    host.launchctl = OneShotFailLaunchctl(host.launchctl.domain)
                    host.launchctl.loaded_paths = {
                        str(host.home / "Library/LaunchAgents" / name)
                        for name in NAMES
                    }
                fail_host = hosts[fail_index]
                fail_host.launchctl.failures.add(("bootstrap", LABELS[0]))
                controls, _ = self.make_health(hosts)
                runtimes = self.make_runtimes(
                    hosts, fixture["stage_v2"], health=controls)
                result = upgrade_rollback.apply(
                    fixture["directory"], runtimes, health=controls)
                self.assertEqual(result["status"], "rolled-back")
                self.assertTrue(result["complete"])
                self.assertEqual(result["failure"]["operation"], "apply")
                for host in hosts:
                    self.assert_stage_applied(
                        host, fixture["stage_v1"], fixture["artifacts_v1"])
                    self.assert_registered(host)
                    self.assert_preserved(host, fixture["baselines"][host.name])
                self.assertEqual(
                    service_lifecycle.inspect_lifecycle(
                        hosts[0].home, hosts[0].launchctl.domain)["status"],
                    "valid",
                )
                self.assertEqual(
                    managed_jobs.inspect_batch(hosts[1].home)["status"], "applied")

    def test_stale_live_state_is_incomplete_and_resumes_after_repair(self):
        for case_index, fail_index in enumerate((0, 1)):
            with self.subTest(stale_host=fail_index):
                fixture = self.prepare_upgrade(
                    f"stale-{case_index}", domain_base=2400 + case_index * 20)
                hosts = fixture["hosts"]
                controls, _ = self.make_health(hosts)
                runtimes = self.make_runtimes(
                    hosts, fixture["stage_v2"], health=controls)
                applied = upgrade_rollback.apply(
                    fixture["directory"], runtimes, health=controls)
                self.assertEqual(applied["status"], "applied")

                stale_host = hosts[fail_index]
                healthy_host = hosts[1 - fail_index]
                live = stale_host.home / "Library/LaunchAgents" / NAMES[0]
                original = live.read_bytes()
                live.write_bytes(original + b"\n")

                result = upgrade_rollback.rollback(
                    fixture["directory"], runtimes, health=controls, apply=True)
                self.assertEqual(result["status"], "rollback-incomplete")
                self.assertFalse(result["complete"])
                self.assertEqual(result["pending_hosts"], [stale_host.name])
                self.assertTrue(
                    result["hosts"][healthy_host.name]["rolled_back"])
                self.assertFalse(result["hosts"][stale_host.name]["rolled_back"])
                self.assertEqual(live.read_bytes(), original + b"\n")
                self.assert_stage_applied(
                    healthy_host, fixture["stage_v1"], fixture["artifacts_v1"])
                self.assert_stage_applied(
                    stale_host, fixture["stage_v2"], fixture["artifacts_v2"],
                    expected_jobs={NAMES[0]: original + b"\n"})
                with self.assertRaisesRegex(
                        upgrade_rollback.UpgradeRollbackError,
                        "rollback is incomplete"):
                    upgrade_rollback.apply(
                        fixture["directory"], runtimes, health=controls)
                with self.assertRaisesRegex(
                        upgrade_rollback.UpgradeRollbackError,
                        "rollback is incomplete"):
                    upgrade_rollback.preview(
                        fixture["directory"], runtimes, health=controls)

                live.write_bytes(original)
                resumed = upgrade_rollback.resume(
                    fixture["directory"], runtimes, health=controls, apply=True)
                self.assertEqual(resumed["status"], "rolled-back")
                self.assertTrue(resumed["complete"])
                for host in hosts:
                    self.assert_stage_applied(
                        host, fixture["stage_v1"], fixture["artifacts_v1"])
                    self.assert_registered(host)

    def test_unreachable_host_defers_rollback_and_resumes_after_reconnect(self):
        fixture = self.prepare_upgrade("unreachable", domain_base=2500)
        hosts = fixture["hosts"]
        reachable = {"host-one": True, "host-two": True}
        failure_armed = {"value": True}
        edited = {}
        unmanaged = {}

        def disconnect(context):
            if failure_armed["value"]:
                failure_armed["value"] = False
                reachable["host-two"] = False
                config = hosts[1].home / ".config/opencode/opencode.json"
                config.write_bytes(b'{"model":"during-rollback-edit"}\n')
                config.chmod(0o600)
                edited["host-two"] = self.file_identity(config)
                extra = (
                    hosts[1].home
                    / ".config/opencode/plugins/local-extension/during-rollback.ts"
                )
                extra.write_bytes(b"export const during = true\n")
                extra.chmod(0o600)
                unmanaged["host-two"] = self.file_identity(extra)

        controls, calls = self.make_health(
            hosts,
            fail_host="host-one",
            fail_revision="release-2",
            fail_hook=disconnect,
        )
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls, reachable=reachable)
        result = upgrade_rollback.apply(
            fixture["directory"], runtimes, health=controls)
        self.assertEqual(result["status"], "rollback-incomplete")
        self.assertFalse(result["complete"])
        self.assertEqual(set(result["pending_hosts"]), {"host-one", "host-two"})
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v2"], fixture["artifacts_v2"])
        self.assertEqual(
            self.file_identity(hosts[1].home / ".config/opencode/opencode.json"),
            edited["host-two"],
        )
        self.assertEqual(
            self.file_identity(
                hosts[1].home
                / ".config/opencode/plugins/local-extension/during-rollback.ts"),
            unmanaged["host-two"],
        )
        self.assertEqual(
            update_journal.status(fixture["directory"])["phase"], "completed")
        self.assertEqual(
            upgrade_rollback.status(fixture["directory"])["phase"],
            "rollback-incomplete",
        )
        with self.assertRaisesRegex(
                upgrade_rollback.UpgradeRollbackError, "rollback is incomplete"):
            upgrade_rollback.apply(
                fixture["directory"], runtimes, health=controls)
        with self.assertRaisesRegex(
                upgrade_rollback.UpgradeRollbackError, "rollback is incomplete"):
            upgrade_rollback.preview(
                fixture["directory"], runtimes, health=controls)
        preview = upgrade_rollback.resume(
            fixture["directory"], runtimes, health=controls, apply=False)
        self.assertEqual(preview["status"], "preview")
        self.assertIn("host-one", preview["message"])
        mutations_before_retry = [list(host.launchctl.mutations()) for host in hosts]
        retry = upgrade_rollback.resume(
            fixture["directory"], runtimes, health=controls, apply=True)
        self.assertEqual(retry["status"], "rollback-incomplete")
        self.assertEqual(
            [host.launchctl.mutations() for host in hosts], mutations_before_retry)
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertTrue(any(
            entry["check"] == "reachability" and not entry["ok"]
            for entry in evidence
        ))

        reachable["host-two"] = True
        resumed = upgrade_rollback.resume(
            fixture["directory"], runtimes, health=controls, apply=True)
        self.assertEqual(resumed["status"], "rolled-back")
        self.assertTrue(resumed["complete"])
        self.assertEqual(upgrade_rollback.status(fixture["directory"])["phase"], "rolled-back")
        self.assertEqual(update_journal.status(fixture["directory"])["phase"], "rolled-back")
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v1"], fixture["artifacts_v1"])
            self.assert_registered(host)
            if host.name == "host-two":
                self.assert_preserved(host, {
                    key: value
                    for key, value in fixture["baselines"][host.name].items()
                    if key != ".config/opencode/opencode.json"
                })
                self.assertEqual(
                    self.file_identity(
                        host.home / ".config/opencode/opencode.json"),
                    edited["host-two"],
                )
                self.assertEqual(
                    self.file_identity(
                        host.home
                        / ".config/opencode/plugins/local-extension/during-rollback.ts"),
                    unmanaged["host-two"],
                )
                self.assertIn(
                    ".config/opencode/opencode.json",
                    resumed["hosts"]["host-two"]["preserved_edits"],
                )
            else:
                self.assert_preserved(host, fixture["baselines"][host.name])
        for host_name in ("host-one", "host-two"):
            for check in upgrade_rollback.HEALTH_CHECKS:
                self.assertIn((host_name, check, "release-1"), calls)
        mutations_after_restore = [list(host.launchctl.mutations()) for host in hosts]
        self.assertEqual(upgrade_rollback.resume(
            fixture["directory"], runtimes, health=controls, apply=True)["status"], "noop")
        self.assertEqual(upgrade_rollback.rollback(
            fixture["directory"], runtimes, health=controls, apply=True)["status"], "noop")
        self.assertEqual(
            [host.launchctl.mutations() for host in hosts], mutations_after_restore)

    def test_failed_probe_callbacks_roll_back_and_wrong_client_version_fails(self):
        for case_index, failing in enumerate(
            ("terminal", "desktop", "discovery", "wrong-version")
        ):
            with self.subTest(probe=failing):
                fixture = self.prepare_upgrade(
                    f"probes-{case_index}", domain_base=2900 + case_index * 10
                )
                hosts = fixture["hosts"]

                def discovery_probe(**context):
                    if failing == "discovery" and context["revision"] == "release-2":
                        return {"ok": False, "error": "authenticated discovery returned 401"}
                    return {"ok": True, "authenticated": True}

                def client_probe(**context):
                    if context["revision"] == "release-1":
                        return {"ok": True, "version": "1.0.0"}
                    if failing == "wrong-version":
                        return {"ok": True, "version": "9.9.9"}
                    if context["check"] == failing:
                        return {"ok": False, "error": f"{failing} version probe failed"}
                    return {
                        "ok": True,
                        "version": context["expected_version"],
                    }

                runtimes = self.make_runtimes(hosts, fixture["stage_v2"])
                for runtime in runtimes.values():
                    runtime["discovery_probe"] = discovery_probe
                    runtime["client_probe"] = client_probe
                result = upgrade_rollback.apply(fixture["directory"], runtimes)
                self.assertEqual(result["status"], "rolled-back")
                self.assertTrue(result["complete"])
                self.assertEqual(result["failure"]["operation"], "activate")
                for host in hosts:
                    self.assert_stage_applied(
                        host, fixture["stage_v1"], fixture["artifacts_v1"]
                    )
                    self.assert_registered(host)
                    self.assert_preserved(host, fixture["baselines"][host.name])
                evidence = upgrade_rollback.read_evidence(fixture["directory"])
                expected_checks = ("terminal",) if failing == "wrong-version" else (failing,)
                for check in expected_checks:
                    self.assertTrue(any(
                        not entry["ok"]
                        and entry["operation"] == "activate"
                        and entry["check"] == check
                        and entry["host"] == "host-one"
                        for entry in evidence
                    ))

    def test_missing_discovery_refused_before_install(self):
        fixture = self.prepare_upgrade("installed-probe", domain_base=2950)
        hosts = fixture["hosts"]
        runtimes = self.make_runtimes(hosts, fixture["stage_v2"])
        before = [host.launchctl.mutations() for host in hosts]
        with self.assertRaisesRegex(upgrade_rollback.UpgradeRollbackError, "discovery"):
            upgrade_rollback.apply(fixture["directory"], runtimes)
        self.assertEqual(before, [host.launchctl.mutations() for host in hosts])
        for host in hosts:
            self.assert_stage_applied(host, fixture["stage_v1"], fixture["artifacts_v1"])

    def test_discovery_waits_for_startup_but_refuses_authentication_failure(self):
        from urllib.error import HTTPError, URLError

        url = "http://127.0.0.1:4412/v1/models"
        runtime = {"discovery_url": url, "discovery_token": "test-token"}
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.geturl.return_value = url
        response.read.return_value = b'{"data":[{"id":"auto"}]}'
        opener = mock.Mock()
        with mock.patch.object(upgrade_rollback.urllib.request, "build_opener", return_value=opener), \
                mock.patch.object(upgrade_rollback.time, "sleep") as sleep:
            opener.open.side_effect = [URLError(ConnectionRefusedError()), response]
            self.assertTrue(upgrade_rollback._default_discovery_probe(runtime, home=self.root, env={})["ok"])
            self.assertEqual(opener.open.call_count, 2)
            sleep.assert_called_once()
            opener.reset_mock()
            sleep.reset_mock()
            opener.open.side_effect = HTTPError(url, 401, "unauthorized", None, None)
            self.assertFalse(upgrade_rollback._default_discovery_probe(runtime, home=self.root, env={})["ok"])
            opener.open.assert_called_once()
            sleep.assert_not_called()

    def test_default_probes_pinned_loopback_and_persistent_bad_binary_recovery(self):
        allowed = "upgrade-rollback-fixture-scoped-token"
        state = {"replies": []}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer " + allowed:
                    self.send_error(401)
                    return
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/other")
                    self.end_headers()
                    return
                reply = state["replies"].pop(0) if state["replies"] else (200, b"[]")
                status, body = reply
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        runtime = {"discovery_token": allowed}
        env = {"OPENCODE_GATEWAY_DISCOVERY_TOKEN": allowed}

        state["replies"] = [(200, b'{"data":[{"id":"auto"}]}')]
        probe = upgrade_rollback._default_discovery_probe(
            {**runtime, "discovery_url": base + "/ok"}, home=self.root, env={})
        self.assertEqual(probe, {"ok": True, "authenticated": True})

        for url in (
            base + "/ok",
            "http://user:pass@127.0.0.1:%d/ok" % server.server_port,
            "http://example.invalid:%d/ok" % server.server_port,
            "http://127.0.0.1:%d/redirect" % server.server_port,
        ):
            result = upgrade_rollback._default_discovery_probe(
                {**runtime, "discovery_url": url}, home=self.root, env={})
            self.assertFalse(result["ok"], url)
            self.assertNotIn(str(server.server_port), result["error"])

        # No activation when discovery is unset or only a provider/generic token exists.
        self.assertFalse(upgrade_rollback._default_discovery_probe(
            {}, home=self.root, env={})["ok"])
        for bad_env in (
            {"PROVIDER_API_KEY": "provider-secret-123456"},
            {"GATEWAY_API_KEY": "gateway-secret-123456"},
            {"OPENCODE_GATEWAY_TOKEN": "generic-secret-123456"},
        ):
            self.assertFalse(upgrade_rollback._default_discovery_probe(
                {"discovery_url": base + "/ok"}, home=self.root, env=bad_env)["ok"])
        self.assertFalse(upgrade_rollback._default_discovery_probe(
            {"discovery_url": base + "/ok", "token": "generic-secret-123456"},
            home=self.root, env={})["ok"])
        self.assertFalse(upgrade_rollback._default_discovery_probe(
            {"discovery_url": "http://example.invalid:1/ok", "discovery_token": allowed},
            home=self.root, env={})["ok"])
        for body in (b"not-json", b'{"models": "bad"}', b'{"ok": false}'):
            state["replies"] = [(200, body)]
            self.assertFalse(upgrade_rollback._default_discovery_probe(
                {**runtime, "discovery_url": base + "/ok"},
                home=self.root, env={})["ok"])

        # Explicit client paths only; no PATH search, inherited credentials, or raw errors.
        marker = self.root / "env-leak"
        client_dir = self.root / "clients"
        client_dir.mkdir()
        leaking = client_dir / "leak.sh"
        leaking.write_text(
            "#!/bin/sh\necho \"$PROVIDER_API_KEY|$OPENCODE_GATEWAY_TOKEN\"\n",
            encoding="utf-8")
        leaking.chmod(0o700)
        state_name = self.root / "client-state"
        state_name.write_text("v2.7.0", encoding="utf-8")
        script = client_dir / "opencode"
        script.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"--version\" ]; then\n"
            f"  printf '%s\\n' \"$(cat '{state_name}')\"\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8")
        script.chmod(0o700)
        path_runtime = {"env": {"PATH": str(self.root / "missing")}, "home": self.root}
        self.assertFalse(upgrade_rollback._default_client_probe(
            path_runtime, check="terminal", home=self.root, env={},
            expected_version="2.7.0")["ok"])
        self.assertFalse(upgrade_rollback._default_client_probe(
            {"client_binaries": {"terminal": str(leaking)}}, check="terminal",
            home=self.root, env={"PROVIDER_API_KEY": "provider-secret-123456",
                                 "OPENCODE_GATEWAY_TOKEN": "generic-secret-123456"},
            expected_version="2.7.0")["ok"])
        self.assertTrue(upgrade_rollback._default_client_probe(
            {"client_binaries": {"terminal": str(script)}}, check="terminal",
            home=self.root, env={}, expected_version="2.7.0")["ok"])
        self.assertFalse(upgrade_rollback._default_client_probe(
            {"client_binaries": {"terminal": str(self.root / "absent.sh")}},
            check="terminal", home=self.root, env={},
            expected_version="2.7.0")["ok"])
        for raw in (
            {"discovery_url": base + "/ok"},
            {"discovery_url": base + "/ok", "discovery_token": ""},
        ):
            result = upgrade_rollback._default_discovery_probe(
                raw, home=self.root, env={})
            self.assertFalse(result["ok"])
            self.assertNotIn("Traceback", result["error"])
        state["replies"] = [(500, b"boom")]
        result = upgrade_rollback._default_discovery_probe(
            {**runtime, "discovery_url": base + "/ok"}, home=self.root, env={})
        self.assertFalse(result["ok"])
        self.assertNotIn(allowed, result["error"])

        fixture = self.prepare_upgrade("default-probes", domain_base=2970)
        hosts = fixture["hosts"]
        state["replies"] = [(200, b'{"data":[{"id":"auto"}]}') for _ in range(8)]
        for host in hosts:
            host_bin = host.home / "bin"
            host_bin.mkdir(parents=True, exist_ok=True)
            (host_bin / "opencode").symlink_to(script)
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"],
            env={"OPENCODE_GATEWAY_DISCOVERY_TOKEN": allowed},
        )
        for host in hosts:
            runtimes[host.name]["discovery_url"] = base + "/ok"
            runtimes[host.name]["client_binaries"] = {
                "terminal": str(host.home / "bin/opencode"),
                "desktop": str(host.home / "bin/opencode"),
            }
        result = upgrade_rollback.apply(fixture["directory"], runtimes)
        self.assertEqual(result["status"], "rollback-incomplete")
        self.assertFalse(result["complete"])
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertTrue(any(
            not entry["ok"] and entry["operation"] == "activate"
            and entry["check"] == "terminal" and entry["host"] == hosts[0].name
            for entry in evidence))
        self.assertFalse(any(
            not entry["ok"] and entry["operation"] == "activate"
            and entry["check"] == "desktop"
            for entry in evidence))

        state_name.write_text("1.0.0", encoding="utf-8")
        state["replies"] = [(200, b'{"data":[{"id":"auto"}]}') for _ in range(8)]
        resumed = upgrade_rollback.resume(
            fixture["directory"], runtimes, apply=True)
        self.assertEqual(resumed["status"], "rolled-back")
        self.assertTrue(resumed["complete"])
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertTrue(any(
            not entry["ok"] and entry["check"] == "terminal"
            for entry in evidence))
        for host in hosts:
            self.assert_stage_applied(host, fixture["stage_v1"], fixture["artifacts_v1"])
            self.assert_registered(host)

    def test_installer_health_cannot_skip_a_journaled_host(self):
        fixture = self.prepare_upgrade("installer-health", domain_base=3000)
        hosts = fixture["hosts"]
        controls, _ = self.make_health(hosts)
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls)
        for host in hosts:
            runtimes[host.name]["installer_health"] = {
                "status": "applied",
                "steps": {"activation": "applied", "health": "verified"},
                "health": "local roster verified",
            }
        runtimes["host-two"]["installer_health"] = {
            "status": "failed",
            "steps": {"activation": "skipped", "health": "failed"},
            "health": "local roster verification failed",
        }
        result = upgrade_rollback.apply(
            fixture["directory"], runtimes, health=controls)
        self.assertEqual(result["status"], "rolled-back")
        self.assertTrue(result["complete"])
        self.assertEqual(result["failure"]["operation"], "activate")
        self.assertIn("host-two", result["failure"]["message"])
        status = upgrade_rollback.status(fixture["directory"])
        self.assertEqual(status["phase"], "rolled-back")
        self.assertTrue(status["hosts"]["host-one"]["rolled_back"])
        self.assertTrue(status["hosts"]["host-two"]["rolled_back"])
        self.assertEqual(status["hosts"]["host-one"]["activated"], True)
        self.assertEqual(status["hosts"]["host-two"]["activated"], True)
        self.assert_stage_applied(
            hosts[0], fixture["stage_v1"], fixture["artifacts_v1"])
        self.assert_stage_applied(
            hosts[1], fixture["stage_v1"], fixture["artifacts_v1"])
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertTrue(any(
            entry["host"] == "host-two" and entry["check"] == "installer"
            and not entry["ok"] and entry["stage"].get("health") == "failed"
            for entry in evidence))
        self.assertTrue(any(
            entry["host"] == "host-one" and entry["operation"] == "rollback"
            and entry["check"] == "restore" and entry["ok"]
            for entry in evidence))

    def test_installer_health_runs_all_callbacks_when_first_host_fails(self):
        fixture = self.prepare_upgrade(
            "installer-health-callbacks", domain_base=3020)
        hosts = fixture["hosts"]
        controls, _ = self.make_health(hosts)
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls)
        calls = {"host-one": 0, "host-two": 0}

        def failing_health(**_):
            calls["host-one"] += 1
            return None

        def verified_health(**_):
            calls["host-two"] += 1
            return {
                "status": "applied",
                "steps": {"activation": "applied", "health": "verified"},
                "health": "local roster verified",
            }

        runtimes["host-one"]["installer_health"] = failing_health
        runtimes["host-two"]["installer_health"] = verified_health
        result = upgrade_rollback.apply(
            fixture["directory"], runtimes, health=controls)
        self.assertEqual(calls, {"host-one": 1, "host-two": 1})
        self.assertEqual(result["status"], "rolled-back")
        self.assertTrue(result["complete"])
        self.assertEqual(result["failure"]["operation"], "activate")
        self.assertIn("host-one", result["failure"]["message"])
        status = upgrade_rollback.status(fixture["directory"])
        self.assertEqual(status["phase"], "rolled-back")
        for host_name in calls:
            self.assertTrue(status["hosts"][host_name]["rolled_back"])
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v1"], fixture["artifacts_v1"])
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertTrue(any(
            entry["host"] == "host-one" and entry["check"] == "installer"
            and not entry["ok"] and entry["stage"] == "installer"
            for entry in evidence))

    def test_installer_stage_failure_preserves_evidence_without_host_changes(self):
        fixture = self.prepare_upgrade("installer-stage", domain_base=3040)
        hosts = fixture["hosts"]
        controls, _ = self.make_health(hosts)
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls)
        for host in hosts:
            runtimes[host.name]["installer_health"] = {
                "status": "failed",
                "activated": False,
                "steps": {
                    "ownership": "applied",
                    "stage": "failed: conflict",
                    "activation": "skipped",
                    "health": "not run",
                },
                "error": "Configuration staging failed",
            }
        before = [host.launchctl.mutations() for host in hosts]
        result = upgrade_rollback.apply(
            fixture["directory"], runtimes, health=controls)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["complete"])
        self.assertEqual(upgrade_rollback.status(fixture["directory"])["phase"], "failed")
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v1"], fixture["artifacts_v1"])
        self.assertEqual(before, [host.launchctl.mutations() for host in hosts])
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertFalse(any(
            entry["operation"] == "rollback" for entry in evidence))
        self.assertTrue(any(
            entry["check"] == "stage:stage" and not entry["ok"]
            and entry["stage"].get("stage") == "failed: conflict"
            for entry in evidence))
        with self.assertRaisesRegex(
                upgrade_rollback.UpgradeRollbackError, "stage failed"):
            upgrade_rollback.apply(
                fixture["directory"], runtimes, health=controls)

    def test_linux_rollback_safety_refuses_blocked_state_with_fake_manager(self):
        class FakeManager:
            pass

        host = SyntheticHost(self.root, "host-linux", "linux/1")
        manager = FakeManager()
        runtime = {
            "kind": "linux_services",
            "home": host.home,
            "manager": manager,
            "placement": {"fixture": True},
        }
        seen = []
        original = upgrade_rollback.linux_services.status

        def fake_status(placement, home, **options):
            seen.append((placement, home, options["manager"]))
            return {"blocked": True, "conflicts": ["unit drift"]}

        upgrade_rollback.linux_services.status = fake_status
        try:
            with self.assertRaisesRegex(
                    upgrade_rollback.UpgradeRollbackError,
                    "stale or unverified Linux state on host-linux during rollback"):
                upgrade_rollback._direct_restore_linux_host(
                    "host-linux", runtime, "linux/1", {})
        finally:
            upgrade_rollback.linux_services.status = original
        self.assertEqual(seen, [({"fixture": True}, host.home, manager)])
        self.assertEqual(list(host.home.iterdir()), [])

    def test_linux_direct_restore_resumes_interrupted_rollback_with_fake_manager(self):
        class FakeManager:
            pass

        host = SyntheticHost(self.root, "host-linux-resume", "linux/1")
        manager = FakeManager()
        runtime = {
            "kind": "linux_services",
            "home": host.home,
            "manager": manager,
            "placement": {"fixture": True},
        }
        calls = []
        original_status = upgrade_rollback.linux_services.status
        original_uninstall = upgrade_rollback.linux_services.uninstall
        original_rollback = upgrade_rollback.linux_services.rollback
        original_observe = upgrade_rollback._observe_baseline
        original_matches = upgrade_rollback._observe_previous_matches
        uninstalled = False

        def fake_status(placement, home, **options):
            return {
                "blocked": False,
                "status": "rolled-back" if uninstalled else "interrupted",
                "managed": {
                    "phase": "rolled-back" if uninstalled else "rollback",
                    "pending": [],
                },
            }

        def fake_uninstall(placement, home, **options):
            nonlocal uninstalled
            calls.append((placement, home, options["manager"]))
            uninstalled = True
            return {"blocked": False, "status": "rolled-back"}

        def unexpected_rollback(placement, home, **options):
            self.fail("interrupted uninstall must be completed before runtime rollback")

        upgrade_rollback.linux_services.status = fake_status
        upgrade_rollback.linux_services.uninstall = fake_uninstall
        upgrade_rollback.linux_services.rollback = unexpected_rollback
        upgrade_rollback._observe_baseline = lambda runtime, domain: {"fixture": "previous"}
        upgrade_rollback._observe_previous_matches = lambda baseline, current: True
        try:
            upgrade_rollback._direct_restore_linux_host(
                "host-linux-resume", runtime, "linux/1", {"fixture": "previous"})
        finally:
            upgrade_rollback.linux_services.status = original_status
            upgrade_rollback.linux_services.uninstall = original_uninstall
            upgrade_rollback.linux_services.rollback = original_rollback
            upgrade_rollback._observe_baseline = original_observe
            upgrade_rollback._observe_previous_matches = original_matches
        self.assertEqual(calls, [({"fixture": True}, host.home, manager)])

    def test_mixed_host_failed_health_rolls_back_with_fake_linux_manager(self):
        from test_update_journal import LinuxFakeManager, UpdateJournalAcceptanceTests
        journal = UpdateJournalAcceptanceTests()
        journal.setUp()
        self.addCleanup(journal.doCleanups)
        mac, linux = self.make_hosts("mixed-health", domain_base=3060)
        fixture = {"directory": self.make_deployment("mixed-release"),
                   "stage_v1": self.make_stage("mixed-old", "v1"),
                   "artifacts_v1": {}}
        self.apply_and_activate(mac, fixture["stage_v1"], {})
        stage = self.make_stage("mixed-new", "v2")
        journal.seed_linux_user_state(linux)
        baseline = journal.tree_snapshot(linux.home)
        remote = journal.make_linux_stage(linux)
        manager = LinuxFakeManager()
        specs = self.host_specs([mac], stage)
        specs.update(journal.make_linux_plan("linux-one", linux, remote)["hosts"])
        first, second, rules = self.releases()
        plan = upgrade_rollback.build_plan("mixed-release", specs, [first, second],
                                           compatibility=rules)
        upgrade_rollback.write_plan(fixture["directory"], plan)
        controls, _ = self.make_health([mac, linux], fail_host=linux.name,
                                       fail_revision="release-2")
        runtimes = self.make_runtimes([mac], stage, health=controls)
        runtimes[linux.name] = journal.linux_runtime(linux, remote, manager)
        result = upgrade_rollback.apply(fixture["directory"], runtimes, health=controls)
        self.assertEqual(result["status"], "rolled-back", result)
        self.assertEqual(result["failure"]["operation"], "activate")
        self.assertTrue(result["complete"])
        self.assertTrue(manager.mutations())
        journal.assert_linux_home_restored(linux, baseline)
        self.assert_stage_applied(mac, fixture["stage_v1"], {})
        evidence = upgrade_rollback.read_evidence(fixture["directory"])
        self.assertTrue(any(
            entry["host"] == "host-two" and entry["operation"] == "activate"
            and not entry["ok"] for entry in evidence))

    def test_isolated_rollback_acceptance_runs_with_fake_manager(self):
        from test_update_journal import LinuxFakeManager

        manager = LinuxFakeManager()
        work_parent = self.root / "acceptance-work"
        work_parent.mkdir(mode=0o700)
        report = upgrade_rollback.run_acceptance(
            manager, work_parent=work_parent, token="0123456789abcdef")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["kind"], "linux_services")
        self.assertEqual(set(report["scenarios"]), {
            "initially_unmanaged",
            "existing_operator_service",
            "failed_health",
            "loss_of_contact",
        })
        for scenario in report["scenarios"].values():
            self.assertEqual(scenario["rollback_status"], "rolled-back")
            self.assertTrue(scenario["operator_files_preserved"])
        self.assertTrue(
            report["scenarios"]["existing_operator_service"][
                "existing_service_preserved"])
        self.assertTrue(report["temporary_root_removed"])
        self.assertEqual(list(work_parent.iterdir()), [])
        self.assertTrue(manager.mutations())
        self.assertEqual(manager.state("operator-existing.service"), "active")
        for name in (
                "opencode-stack-storage.service",
                "opencode-stack-litellm.service",
                "opencode-stack-classification.service"):
            self.assertEqual(manager.state(name), "inactive")

    def test_rollback_acceptance_refuses_non_disposable_targets(self):
        # The runner's temporary root can live below the real home, which would
        # trip the dedicated overlap guard before the marker/name checks.
        home_patch = mock.patch.object(
            upgrade_rollback.Path, "home", return_value=self.root / "isolated-home")
        home_patch.start()
        self.addCleanup(home_patch.stop)
        target = (
            self.root
            / "opencode-stack-rollback-acceptance-0123456789abcdef-fixture"
        )
        target.mkdir(mode=0o700)
        with self.assertRaisesRegex(
                upgrade_rollback.AcceptanceTargetError,
                "specific disposable marker"):
            upgrade_rollback._prepare_acceptance_root(
                None, target, "0123456789abcdef")
        marker = target / upgrade_rollback.ACCEPTANCE_MARKER
        marker.write_text("disposable\n", encoding="ascii")
        marker.chmod(0o600)
        (target / "home").mkdir(mode=0o700)
        with self.assertRaisesRegex(
                upgrade_rollback.AcceptanceTargetError,
                "only the disposable marker"):
            upgrade_rollback._prepare_acceptance_root(
                None, target, "0123456789abcdef")
        (target / "home").rmdir()
        marker.write_text("not-the-marker\n", encoding="ascii")
        with self.assertRaisesRegex(
                upgrade_rollback.AcceptanceTargetError,
                "specific disposable marker"):
            upgrade_rollback._prepare_acceptance_root(
                None, target, "0123456789abcdef")
        marker.write_text("disposable\n", encoding="ascii")
        self.assertEqual(
            upgrade_rollback._prepare_acceptance_root(
                None, target, "0123456789abcdef"),
            target.resolve(),
        )
        wrong = self.root / "not-disposable"
        wrong.mkdir(mode=0o700)
        marker2 = wrong / upgrade_rollback.ACCEPTANCE_MARKER
        marker2.write_text("disposable\n", encoding="ascii")
        marker2.chmod(0o600)
        with self.assertRaisesRegex(
                upgrade_rollback.AcceptanceTargetError,
                "must include the disposable prefix"):
            upgrade_rollback._prepare_acceptance_root(
                None, wrong, "0123456789abcdef")
        with self.assertRaisesRegex(
                upgrade_rollback.AcceptanceTargetError,
                "prefix, run token and suffix"):
            upgrade_rollback._prepare_acceptance_root(
                None,
                self.root / "opencode-stack-rollback-acceptance-0123456789abcdef-",
                "0123456789abcdef",
            )
        home_parent = self.root / "home-overlap-parent"
        home_parent.mkdir(mode=0o700)
        overlap = (
            home_parent
            / "opencode-stack-rollback-acceptance-0123456789abcdef-fixture"
        )
        overlap.mkdir(mode=0o700)
        overlap_marker = overlap / upgrade_rollback.ACCEPTANCE_MARKER
        overlap_marker.write_text("disposable\n", encoding="ascii")
        overlap_marker.chmod(0o600)
        with mock.patch.object(
                upgrade_rollback.Path, "home", return_value=home_parent):
            with self.assertRaisesRegex(
                    upgrade_rollback.AcceptanceTargetError,
                    "overlap the home directory"):
                upgrade_rollback._prepare_acceptance_root(
                    None, overlap, "0123456789abcdef")

    def test_acceptance_write_never_chmods_ancestors_and_rejects_escape(self):
        home = self.root / "disposable-home"
        home.mkdir(mode=0o700)
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        with mock.patch.object(
                upgrade_rollback.os, "chmod",
                side_effect=AssertionError("chmod must not touch ancestors")):
            upgrade_rollback._acceptance_write(
                home, "notes.txt", b"operator note\n")
            upgrade_rollback._acceptance_write(
                home, ".config/opencode/opencode.json", b"{}\n")
            self.assertEqual((home / "notes.txt").read_bytes(), b"operator note\n")
            self.assertEqual(
                stat.S_IMODE((home / "notes.txt").stat().st_mode), 0o600)
            escape = home / ".config" / "escape"
            escape.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(
                    upgrade_rollback.AcceptanceTargetError,
                    "symlink|escape|safely"):
                upgrade_rollback._acceptance_write(
                    home, ".config/escape/file.txt", b"escaped\n")
            with self.assertRaisesRegex(
                    upgrade_rollback.AcceptanceTargetError,
                    "contained in the disposable home"):
                upgrade_rollback._acceptance_write(
                    home, "../outside/file.txt", b"escaped\n")
            with self.assertRaisesRegex(
                    upgrade_rollback.AcceptanceTargetError,
                    "contained in the disposable home"):
                upgrade_rollback._acceptance_write(
                    home, "/absolute.txt", b"escaped\n")

    def test_rollback_acceptance_main_requires_opt_in_and_platform(self):
        manager = object()
        with self.assertRaises(SystemExit) as caught:
            upgrade_rollback.main(
                [], platform="linux", uid=1000, euid=1000,
                manager_factory=lambda: manager)
        self.assertEqual(caught.exception.code, 2)
        with self.assertRaises(SystemExit) as caught:
            upgrade_rollback.main(
                ["--opt-in-live"], platform="darwin", uid=501, euid=501,
                manager_factory=lambda: manager)
        self.assertEqual(caught.exception.code, 2)
        with self.assertRaises(SystemExit) as caught:
            upgrade_rollback.main(
                ["--opt-in-live"], platform="linux", uid=0, euid=0,
                manager_factory=lambda: manager)
        self.assertEqual(caught.exception.code, 2)

    def test_installer_cli_release_failed_health_and_unreachable(self):
        revision = "a" * 40
        original_specs = self.host_specs
        with mock.patch.object(self, "host_specs",
                side_effect=lambda hosts, stage: original_specs(hosts, stage, desired=revision)):
            fixture = self.prepare_upgrade("installer-cli", domain_base=3220)
        hosts = fixture["hosts"]
        controls, _ = self.make_health(hosts, fail_host="host-two", fail_revision="release-2")
        runtimes_file = self.root / "installer-cli-runtimes.json"
        runtimes_file.write_text(json.dumps({
            host.name: {"home": str(host.home), "stage": str(fixture["stage_v2"])}
            for host in hosts
        }), encoding="utf-8")
        by_domain = {host.launchctl.domain: host.launchctl for host in hosts}
        args = ["--update-release", "--update-deployment", str(fixture["directory"]),
                "--update-runtimes", str(runtimes_file), "--update-revision", revision,
                "--apply"]
        def bind(domain, host_name):
            return by_domain[domain]
        def run():
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                code = provision_mac.main(args)
            return code, output.getvalue(), errors.getvalue()
        with mock.patch.object(update_journal, "_local_launchctl", side_effect=bind), \
             mock.patch.object(provision_mac, "_git_revision", return_value=revision), \
             mock.patch.object(upgrade_rollback, "_resolve_health_controls",
                               side_effect=lambda host, runtime, health: controls[host]):
            with mock.patch.object(upgrade_rollback, "_host_reachable", return_value=False):
                code, output, errors = run()
            self.assertEqual(code, 1)
            self.assertFalse((fixture["directory"] / upgrade_rollback.BACKUP_NAME).exists())
            code, output, errors = run()
        self.assertEqual(code, 1, errors)
        self.assertEqual(json.loads(output)["status"], "rolled-back")
        for host in hosts:
            self.assert_stage_applied(host, fixture["stage_v1"], fixture["artifacts_v1"])

    def test_installer_forge_system_release_failed_discovery_reconnect_and_restore(self):
        from test_forge_system_service import ForgeFixture
        from test_update_journal import split_placement

        fixture = self.prepare_upgrade("forge-system", domain_base=3240)
        mac, linux = fixture["hosts"]
        remote = ForgeFixture(self.root / "forge-system-target")
        directory = fixture["directory"]
        stage = self.root / "forge-approval.json"
        self.write_fixture_file(stage, remote.approval_file.read_bytes())
        mac_component = self.host_specs(
            [mac], fixture["stage_v2"], desired=remote.release_revision)[mac.name]
        plan = upgrade_rollback.build_plan(
            "deployment-forge-system", {mac.name: mac_component, linux.name: {
                "domain": "linux/system", "components": {"linux_services": {
                    "previous": remote.previous_revision, "desired": remote.release_revision,
                    "integrity": update_journal.stage_integrity(stage, system_service=True),
                }},
            }}, fixture["plan"]["releases"], compatibility=fixture["plan"]["compatibility"],
        )
        (directory / upgrade_rollback.PLAN_NAME).unlink()
        (directory / update_journal.PLAN_NAME).unlink()
        upgrade_rollback.write_plan(directory, plan)

        token = "forge-discovery-fixture"
        key_file = self.root / "discovery-key"
        self.write_fixture_file(key_file, token)
        discovery = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                verified = self.headers.get("Authorization") == f"Bearer {token}"
                discovery.append((self.path, verified))
                failed = (len(discovery) == 2 and remote.contents() == remote.desired)
                if failed:
                    remote.online = False
                self.send_response(200 if verified and not failed else 401)
                self.end_headers()
                if verified and not failed:
                    self.wfile.write(b'{"data":[{"id":"auto"}]}')

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)

        launches = self.root / "launches"
        clients = {}
        for check in ("terminal", "desktop"):
            binary = self.root / check
            self.write_fixture_file(
                binary,
                f'#!/bin/sh\nprintf "%s\\n" {check} >> "{launches}"\n'
                f'if /usr/bin/cmp -s "{remote.live / "gateway.py"}" '
                f'"{remote.approval_dir / "gateway.py"}"; then\n'
                '  echo 1.1.0\nelse\n  echo 1.0.0\nfi\n', mode=0o700)
            clients[check] = str(binary)
        verification = {
            "discovery_url": f"http://127.0.0.1:{server.server_port}/v1/models",
            "discovery_token_file": str(key_file), "client_binaries": clients,
        }
        runtimes_file = self.root / "forge-runtimes.json"
        self.write_fixture_file(runtimes_file, json.dumps({
            mac.name: {"home": str(mac.home), "stage": str(fixture["stage_v2"]),
                       "verification": verification},
            linux.name: {"kind": "linux_services", "home": "/home/deploy",
                         "stage": str(stage), "placement": split_placement(), "verification": verification},
        }))
        known = self.root / "known_hosts"
        self.write_fixture_file(known, "fixture host key")
        binding = self.root / "forge-binding.json"
        self.write_fixture_file(binding, json.dumps({
            "host": linux.name, "placement_host": "forge", "destination": remote.destination,
            "port": remote.port, "known_hosts": str(known), "remote_root": "/var/lib/unused-stage",
            "expected_hostname": remote.hostname, "system_service": "forge-litellm.service",
        }))
        args = ["--update-release", "--update-deployment", str(directory),
                "--update-runtimes", str(runtimes_file), "--update-ssh-binding", str(binding)]

        def run(extra):
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                code = provision_mac.main([*args, *extra])
            self.assertTrue(output.getvalue(), errors.getvalue())
            return code, json.loads(output.getvalue())

        real_bind = installer_ssh.bind
        with mock.patch.object(update_journal, "_local_launchctl", return_value=mac.launchctl), \
             mock.patch.object(provision_mac, "_git_revision", return_value=remote.release_revision), \
             mock.patch.object(installer_ssh, "bind", side_effect=lambda *a: real_bind(
                 *a, runner_factory=lambda *_a, **_kw: remote)):
            code, preview = run([])
            self.assertEqual((code, preview["status"]), (0, "preview"))
            self.assertFalse(list((remote.store / "backups").iterdir()))
            code, failed = run(["--update-revision", remote.release_revision, "--apply"])
            self.assertEqual((code, failed["status"]), (1, "rollback-incomplete"))
            self.assertEqual(remote.contents(), remote.desired)
            self.assert_stage_applied(mac, fixture["stage_v2"], fixture["artifacts_v2"])
            remote.online = True
            code, restored = run(["--update-resume", "--apply"])
        self.assertEqual((code, restored["status"]), (0, "rolled-back"))
        self.assert_stage_applied(mac, fixture["stage_v1"], fixture["artifacts_v1"])
        self.assert_registered(mac)
        self.assertEqual(remote.contents(), remote.previous)
        self.assertEqual(remote.restarts, 2)
        self.assertEqual(discovery, [("/v1/models", True)] * 4)
        self.assertEqual(launches.read_text().splitlines(), ["terminal", "desktop"] * 3)
        self.assertLess(remote.operations.index("backup_owned"), remote.operations.index("activate"))
        self.assertIn("verify_owned", remote.operations)
        controller_record = (directory / upgrade_rollback.STATE_NAME).read_text()
        for content in (*remote.previous.values(), *remote.desired.values()):
            self.assertNotIn(content.decode(), controller_record)

    def test_installer_adapter_gates_compatibility_and_routes_update(self):
        fixture = self.prepare_upgrade("installer-adapter", domain_base=3080)
        hosts = fixture["hosts"]
        directory = fixture["directory"]
        controls, _ = self.make_health(hosts)
        runtimes = self.make_runtimes(hosts, fixture["stage_v2"], health=controls)

        with self.assertRaises(upgrade_rollback.UpgradeRollbackError):
            upgrade_rollback.installer_update(
                directory, runtimes, action="unknown", apply=True)
        with self.assertRaises(upgrade_rollback.UpgradeRollbackError):
            upgrade_rollback.installer_update(
                directory, runtimes, action="preview", apply=True)

        previewed = upgrade_rollback.installer_update(
            directory, runtimes, action="update", apply=False, health=controls)
        self.assertEqual(previewed["status"], "preview")
        self.assertEqual(previewed["mode"], "update")
        self.assertFalse(previewed["apply"])
        self.assertFalse((directory / upgrade_rollback.BACKUP_NAME).exists())
        self.assertFalse((directory / update_journal.JOURNAL_NAME).exists())

        applied = upgrade_rollback.installer_update(
            directory, runtimes, action="update", apply=True, health=controls)
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["apply"])
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v2"], fixture["artifacts_v2"])

        rolled_preview = upgrade_rollback.installer_update(
            directory, runtimes, action="rollback", apply=False, health=controls)
        self.assertEqual(rolled_preview["status"], "preview")
        rolled = upgrade_rollback.installer_update(
            directory, runtimes, action="rollback", apply=True, health=controls)
        self.assertEqual(rolled["status"], "rolled-back")
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v1"], fixture["artifacts_v1"])

        tampered = json.loads(
            (directory / upgrade_rollback.PLAN_NAME).read_text(encoding="utf-8"))
        tampered["compatibility"] = [
            ({**rule, "compatible": False}
             if rule["component"] == "plugin" else rule)
            for rule in tampered["compatibility"]
        ]
        (directory / upgrade_rollback.PLAN_NAME).write_text(
            json.dumps(tampered), encoding="utf-8")
        with self.assertRaisesRegex(
                upgrade_rollback.CompatibilityError, "incompatible"):
            upgrade_rollback.installer_update(
                directory, runtimes, action="preview", apply=False)

    def test_repeated_installer_apply_rechecks_drift_without_mutating(self):
        fixture = self.prepare_upgrade("repeat-installer", domain_base=3600)
        hosts = fixture["hosts"]
        directory = fixture["directory"]
        health, calls = self.make_health(hosts)
        runtimes = self.make_runtimes(hosts, fixture["stage_v2"], health=health)
        first = upgrade_rollback.installer_update(
            directory, runtimes, action="update", apply=True, health=health)
        self.assertEqual(first["status"], "applied")
        state = (directory / upgrade_rollback.STATE_NAME).read_bytes()
        existing_calls = list(calls)

        with mock.patch.object(upgrade_rollback, "_apply_migrations",
                               wraps=upgrade_rollback._apply_migrations) as migrations, \
             mock.patch.object(upgrade_rollback, "_finish_rollback") as restore, \
             mock.patch.object(update_journal, "apply", wraps=update_journal.apply) as activation:
            second = upgrade_rollback.installer_update(
                directory, runtimes, action="update", apply=True, health=health)
            self.assertEqual(second["status"], "noop")
            migrations.assert_not_called()
            restore.assert_not_called()
            activation.assert_not_called()
        self.assertEqual(calls, existing_calls)
        self.assertEqual((directory / upgrade_rollback.STATE_NAME).read_bytes(), state)
        self.write_fixture_file(hosts[0].home / ARTIFACT_CONFIG, "changed after apply")
        with self.assertRaisesRegex(update_journal.UpdateJournalError, "live drift"):
            upgrade_rollback.installer_update(
                directory, runtimes, action="update", apply=True, health=health)
        self.assertEqual((directory / upgrade_rollback.STATE_NAME).read_bytes(), state)

    def test_release_rejects_overlapping_rollback_before_checks_or_state_writes(self):
        fixture = self.prepare_upgrade("overlapping-installer", domain_base=3650)
        hosts = fixture["hosts"]
        directory = fixture["directory"]
        health, _ = self.make_health(hosts)
        runtimes = self.make_runtimes(hosts, fixture["stage_v2"], health=health)
        real_migrations = upgrade_rollback._apply_migrations
        overlaps = []

        def apply_migrations(*args):
            state = (directory / upgrade_rollback.STATE_NAME).read_bytes()
            with self.assertRaisesRegex(upgrade_rollback.UpgradeRollbackError,
                                        "another release operation is in progress"):
                upgrade_rollback.installer_update(
                    directory, runtimes, action="rollback", apply=True, health=health)
            self.assertEqual((directory / upgrade_rollback.STATE_NAME).read_bytes(), state)
            overlaps.append(True)
            return real_migrations(*args)

        with mock.patch.object(upgrade_rollback, "_apply_migrations",
                               side_effect=apply_migrations):
            applied = upgrade_rollback.installer_update(
                directory, runtimes, action="update", apply=True, health=health)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(overlaps), len(hosts))

    def test_remote_release_never_reads_local_home_or_writes_backups(self):
        fixture = self.prepare_upgrade("remote-release-guard", domain_base=3200)
        hosts = fixture["hosts"]
        controls, _ = self.make_health(hosts)
        runtimes = self.make_runtimes(hosts, fixture["stage_v2"], health=controls)
        runtimes["host-one"]["kind"] = "linux_services"
        runtimes["host-one"]["manager"] = object()
        runtimes["host-one"]["placement"] = {}
        runtimes["host-one"]["ssh"] = {"destination": "fixture.invalid"}
        with mock.patch.object(upgrade_rollback.linux_services, "status") as local_status, \
             mock.patch.object(update_journal, "preview", return_value={}):
            with self.assertRaises(upgrade_rollback.UpgradeRollbackError):
                upgrade_rollback.installer_update(
                    fixture["directory"], runtimes, action="update", apply=True, health=controls)
            local_status.assert_not_called()
        self.assertFalse((fixture["directory"] / upgrade_rollback.BACKUP_NAME).exists())
        self.assertFalse((fixture["directory"] / upgrade_rollback.STATE_NAME).exists())

    def test_remote_owned_rollback_resumes_after_reconnect_and_preserves_edits(self):
        fixture = self.prepare_upgrade("remote-owned", domain_base=3400)
        remote, mac = fixture["hosts"]
        directory = fixture["directory"]
        profile = ".config/opencode/opencode.json"
        marker = ".config/opencode/.opencode-stack-migration.json"
        self.write_fixture_file(remote.home / profile, "prior Forge profile")
        self.write_fixture_file(remote.home / marker, "prior Forge marker")
        self.write_fixture_file(mac.home / profile, "prior Mac profile")
        simulated = {"reachable": True, "generation": "before"}
        operations = []
        snapshot = {"release_revision": "a" * 40}

        def lifecycle(operation, *, snapshot=None, owned=None, **options):
            operations.append(operation)
            if not simulated["reachable"]:
                raise OSError("synthetic SSH disconnect")
            self.assertEqual(snapshot, {"release_revision": "a" * 40})
            if operation in managed_jobs.OWNED_OPERATIONS:
                return managed_jobs.linux_owned_rollback(remote.home, operation, owned)
            self.assertEqual(operation, "observe")
            return {"linux": {"status": "active", "blocked": False,
                              "active": True, "healthy": True,
                              "managed": {"phase": "applied",
                                          "plan_digest": simulated["generation"]},
                              "units": {}}, "files": {}}

        lifecycle.supports_owned_rollback = True

        def disconnect(_context):
            self.write_fixture_file(remote.home / marker, "later Forge edit")
            simulated["reachable"] = False

        controls, _ = self.make_health(fixture["hosts"], fail_host=remote.name,
                                       fail_revision="release-2", fail_hook=disconnect)
        hosts = self.make_runtimes(fixture["hosts"], fixture["stage_v2"], health=controls)
        hosts[remote.name].update(kind="linux_services", home="/controller-must-not-use-this-home",
                                  manager=object(), placement={}, ssh={"destination": "synthetic"},
                                  remote_lifecycle=lifecycle)

        def update(*args, **kwargs):
            simulated["generation"] = "after"
            self.write_fixture_file(remote.home / profile, "new Forge profile")
            self.write_fixture_file(remote.home / marker, "new Forge marker")
            self.write_fixture_file(mac.home / profile, "new Mac profile")
            return {"status": "applied"}

        def rollback(*args, **kwargs):
            simulated["generation"] = "before"
            return {"status": "rolled-back"}

        with mock.patch.object(update_journal, "_validate_runtimes", return_value=hosts), \
             mock.patch.object(update_journal, "_verify_stages", return_value={remote.name: snapshot}), \
             mock.patch.object(update_journal, "preview", return_value={}), \
             mock.patch.object(update_journal, "apply", side_effect=update), \
             mock.patch.object(update_journal, "status", return_value={"phase": "applied"}), \
             mock.patch.object(update_journal, "rollback", side_effect=rollback) as roll:
            result = upgrade_rollback.apply(directory, hosts, health=controls)
            self.assertEqual(result["status"], "rollback-incomplete")
            roll.assert_not_called()
            self.assertEqual((mac.home / profile).read_text(), "new Mac profile")
            self.assertEqual((remote.home / profile).read_text(), "new Forge profile")
            simulated["reachable"] = True
            result = upgrade_rollback.resume(directory, hosts, health=controls, apply=True)
            self.assertEqual(result["status"], "rolled-back")
            roll.assert_called_once()
            self.assertEqual((mac.home / profile).read_text(), "prior Mac profile")
            self.assertEqual((remote.home / profile).read_text(), "prior Forge profile")
            self.assertEqual((remote.home / marker).read_text(), "later Forge edit")

        persisted = (directory / upgrade_rollback.STATE_NAME).read_text()
        for content in ("prior Forge profile", "new Forge profile", "later Forge edit"):
            self.assertNotIn(content, persisted)
        self.assertIn("backup_owned", operations)
        self.assertIn("restore_owned", operations)
        self.assertIn("verify_owned", operations)

    def test_installer_adapter_blocks_unreachable_and_health_rolls_back(self):
        fixture = self.prepare_upgrade(
            "installer-adapter-health", domain_base=3100)
        hosts = fixture["hosts"]
        directory = fixture["directory"]
        controls, _ = self.make_health(
            hosts, fail_host="host-two", fail_revision="release-2")
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls)
        unreachable = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls,
            reachable={"host-one": True, "host-two": False})
        with self.assertRaises(upgrade_rollback.HostUnreachable):
            upgrade_rollback.installer_update(
                directory, unreachable, action="update", apply=True,
                health=controls)
        self.assertFalse((directory / upgrade_rollback.BACKUP_NAME).exists())
        self.assertFalse((directory / upgrade_rollback.STATE_NAME).exists())

        result = upgrade_rollback.installer_update(
            directory, runtimes, action="update", apply=True, health=controls)
        self.assertEqual(result["status"], "rolled-back")
        self.assertTrue(result["complete"])
        for host in hosts:
            self.assert_stage_applied(
                host, fixture["stage_v1"], fixture["artifacts_v1"])
            self.assert_registered(host)

    def test_tooling_changes_registers_upgrade_rollback_paths(self):
        self.assertTrue(tooling_changes.affects_cli("gateway/upgrade_rollback.py"))
        self.assertTrue(tooling_changes.affects_cli("gateway/test_upgrade_rollback.py"))

    def test_unreachable_host_before_apply_refuses_without_writes(self):
        fixture = self.prepare_upgrade("preflight", domain_base=2600)
        hosts = fixture["hosts"]
        controls, _ = self.make_health(hosts)
        reachable = {"host-one": True, "host-two": False}
        runtimes = self.make_runtimes(
            hosts, fixture["stage_v2"], health=controls, reachable=reachable)
        before = {
            host.name: (
                host.launchctl.mutations(),
                sorted(str(path.relative_to(host.home))
                       for path in host.home.rglob("*")),
            )
            for host in hosts
        }
        with self.assertRaisesRegex(
                upgrade_rollback.HostUnreachable, "host-two is unreachable"):
            upgrade_rollback.apply(
                fixture["directory"], runtimes, health=controls)
        for host in hosts:
            self.assertEqual(host.launchctl.mutations(), before[host.name][0])
            self.assertEqual(
                sorted(str(path.relative_to(host.home))
                       for path in host.home.rglob("*")),
                before[host.name][1],
            )
        self.assertFalse((fixture["directory"] / upgrade_rollback.STATE_NAME).exists())
        self.assertFalse((fixture["directory"] / update_journal.JOURNAL_NAME).exists())


if __name__ == "__main__":
    unittest.main()
