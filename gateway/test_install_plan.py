import base64
import copy
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import install_plan
from tooling_changes import affects_cli

SCRIPT = Path(__file__).with_name("install_plan.py")


def local_plan():
    return {
        "schema_version": 1,
        "profile": "local",
        "name": "fixture-single-machine",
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
    plan["services"]["client"]["data_paths"] = [".config/opencode", ".local/state/opencode"]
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


def employer_models_plan():
    plan = local_plan()
    plan["profile"] = "local-employer-models"
    plan["name"] = "fixture-local-employer-models"
    plan["services"]["secrets"]["references"] = sorted(
        plan["services"]["secrets"]["references"] + ["env:EMPLOYER_KEY"]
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


def snapshot(root):
    result = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if path.is_symlink():
            result[relative] = ("link", mode, os.readlink(path))
        elif path.is_dir():
            result[relative] = ("dir", mode)
        else:
            result[relative] = ("file", mode, info.st_ino, path.read_bytes())
    return result


class InstallPlanTests(unittest.TestCase):
    def fresh_home(self, root):
        home = root / "home"
        home.mkdir(mode=0o700)
        return home

    def run_cli(self, plan_path, home, *, stdin=None):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--plan", str(plan_path), "--home", str(home)],
            cwd=str(script_root()),
            env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
            input=stdin,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_local_preview_is_deterministic_read_only_and_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            plan = local_plan()
            with (
                patch("subprocess.run", side_effect=AssertionError("no subprocess for local preview")),
                patch("socket.socket", side_effect=AssertionError("no network for local preview")),
            ):
                first = install_plan.preview(plan, home)
                second = install_plan.preview(copy.deepcopy(plan), home)

            self.assertEqual(first, second)
            self.assertEqual(first["status"], "ready")
            self.assertFalse(first["blocked"])
            self.assertEqual(first["conflicts"], [])
            self.assertEqual(first["conflict_codes"], [])
            self.assertEqual(len(first["plan_digest"]), 64)
            self.assertEqual(len(first["preview_digest"]), 64)
            self.assertEqual(first["profile"], "local")
            self.assertEqual(first["topology"]["profile"], "local")
            self.assertTrue(first["topology"]["single_machine"])
            self.assertTrue(first["topology"]["offline"])
            self.assertTrue(first["topology"]["client_local"])
            self.assertTrue(first["topology"]["client_endpoint_local"])
            self.assertFalse(first["topology"]["remote_gateway"])
            self.assertEqual(first["topology"]["remote_provider_ids"], [])
            self.assertFalse(first["topology"]["direct_client_provider_access"])
            self.assertEqual([host["id"] for host in first["hosts"]], ["mac"])
            self.assertEqual(first["hosts"][0]["inspection"], "local-read-only")
            self.assertEqual(set(first["services"]), set(install_plan.COMPONENTS))
            self.assertEqual(first["services"]["client"]["host"], "mac")
            self.assertEqual(first["services"]["litellm"]["host"], "mac")
            self.assertEqual(first["services"]["litellm"]["version"], "litellm[proxy]==1.113.4")
            self.assertEqual(first["services"]["secrets"]["backend"], "keychain")
            self.assertEqual(
                first["services"]["secrets"]["references"],
                sorted(
                    [
                        "env:OPENCODE_GATEWAY_KEY",
                        "keychain:opencode-stack/database-url",
                        "keychain:opencode-stack/litellm-master-key",
                    ]
                ),
            )
            self.assertTrue(first["versions"]["client"]["matches"])
            self.assertTrue(first["versions"]["litellm"]["matches"])
            self.assertTrue(first["versions"]["storage"]["matches"])
            self.assertTrue(first["versions"]["client"]["tracked_pin"])
            self.assertEqual(first["client_settings"]["terminal"], first["client_settings"]["desktop"])
            self.assertTrue(first["client_settings"]["equivalent"])
            self.assertEqual(len(first["client_settings"]["settings_digest"]), 64)
            self.assertEqual(
                first["client_settings"]["terminal"]["endpoint"], "http://127.0.0.1:4412/v1"
            )
            self.assertEqual(
                first["client_settings"]["terminal"]["api_key"], "{env:OPENCODE_GATEWAY_KEY}"
            )
            self.assertEqual(first["client_endpoints"]["gateway"]["transport"], "loopback")
            self.assertFalse(first["client_endpoints"]["gateway"]["remote_gateway"])
            self.assertEqual(first["client_endpoints"]["provider_access"], "gateway-only")
            self.assertEqual(first["local_inventory"]["profile_status"], "fresh")
            self.assertEqual(first["local_inventory"]["blocked"], False)
            self.assertTrue(first["data_locations"])
            self.assertEqual(list(home.iterdir()), [])

    def test_cli_is_deterministic_and_preserves_home_and_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            marker = home / "unrelated.txt"
            marker.write_bytes(b"leave untouched\n")
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps(local_plan()), encoding="utf-8")
            plan_path.chmod(0o600)
            before_home = snapshot(home)
            before_plan = plan_path.read_bytes()

            first = self.run_cli(plan_path, home)
            second = self.run_cli(plan_path, home)

            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(first.stdout, second.stdout)
            report = json.loads(first.stdout)
            self.assertEqual(report["status"], "ready")
            self.assertTrue(report["client_settings"]["equivalent"])
            self.assertNotIn(str(home), first.stdout)
            self.assertEqual(snapshot(home), before_home)
            self.assertEqual(plan_path.read_bytes(), before_plan)
            self.assertEqual(list(home.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"leave untouched\n")

            via_stdin = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--plan", "-", "--home", str(home)],
                input=json.dumps(local_plan()),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(via_stdin.returncode, 0, via_stdin.stderr)
            self.assertEqual(json.loads(via_stdin.stdout)["status"], "ready")
            self.assertEqual(snapshot(home), before_home)

    def test_split_profile_keeps_client_local_and_reports_remote_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            report = install_plan.preview(split_plan(), home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            self.assertFalse(report["blocked"])
            self.assertTrue(report["topology"]["remote_gateway"])
            self.assertTrue(report["topology"]["client_local"])
            self.assertFalse(report["topology"]["client_endpoint_local"])
            self.assertEqual(report["topology"]["remote_provider_ids"], ["employer-models"])
            self.assertFalse(report["topology"]["single_machine"])
            self.assertFalse(report["topology"]["offline"])
            self.assertTrue(report["topology"]["direct_client_provider_access"] is False)
            self.assertEqual(
                report["hosts"],
                [
                    {"id": "forge", "kind": "remote", "local": False, "address": "forge.internal",
                     "platform": None, "inspection": "declared-only"},
                    {"id": "mac", "kind": "local", "local": True, "address": None,
                     "platform": None, "inspection": "local-read-only"},
                ],
            )
            self.assertEqual(report["services"]["client"]["host"], "mac")
            self.assertTrue(report["services"]["client"]["local"])
            for component in install_plan.SERVER_COMPONENTS:
                self.assertEqual(report["services"][component]["host"], "forge", component)
                self.assertEqual(report["services"][component]["host_kind"], "remote", component)
            self.assertEqual(report["client_settings"]["terminal"], report["client_settings"]["desktop"])
            self.assertEqual(
                report["client_settings"]["terminal"]["endpoint"],
                "https://forge.internal:4412/v1",
            )
            self.assertEqual(report["client_endpoints"]["gateway"]["transport"], "https")
            self.assertTrue(report["client_endpoints"]["gateway"]["remote_gateway"])
            local_paths = [
                location["path"] for location in report["data_locations"]
                if location["component"] == "client"
            ]
            self.assertTrue(all(not path.startswith("/") for path in local_paths))
            remote_paths = [
                location["path"] for location in report["data_locations"]
                if location["component"] == "litellm"
            ]
            self.assertTrue(all(path.startswith("/") for path in remote_paths))
            self.assertIn("remote_host_unverified", report["warning_codes"])
            self.assertIn("network_unverified", report["warning_codes"])

    def test_split_remote_gateway_with_loopback_provider_is_not_remote_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            plan = split_plan()
            plan["services"]["secrets"]["references"] = [
                "env:OPENCODE_GATEWAY_KEY",
                "keychain:opencode-stack/database-url",
                "keychain:opencode-stack/litellm-master-key",
            ]
            plan["providers"] = [
                {
                    "id": "forge-ollama",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "paid": False,
                    "credential_ref": None,
                }
            ]
            report = install_plan.preview(plan, home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            self.assertTrue(report["topology"]["remote_gateway"])
            self.assertEqual(report["topology"]["remote_provider_ids"], [])
            self.assertEqual(report["topology"]["local_provider_ids"], ["forge-ollama"])
            provider = report["providers"][0]
            self.assertTrue(provider["endpoint_local"])
            self.assertFalse(provider["remote"])
            self.assertFalse(provider["remote_from_gateway"])
            self.assertTrue(provider["remote_from_client"])
            self.assertEqual(report["client_endpoints"]["gateway"]["transport"], "https")

    def test_local_employer_models_uses_loopback_gateway_and_remote_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            plan = employer_models_plan()
            report = install_plan.preview(plan, home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            self.assertEqual(report["profile"], "local-employer-models")
            self.assertTrue(report["topology"]["single_machine"])
            self.assertFalse(report["topology"]["remote_gateway"])
            self.assertTrue(report["topology"]["client_local"])
            self.assertTrue(report["topology"]["client_endpoint_local"])
            self.assertEqual(report["topology"]["remote_provider_ids"], ["employer-models"])
            self.assertFalse(report["topology"]["offline"])
            self.assertFalse(report["topology"]["direct_client_provider_access"])
            provider = report["providers"][0]
            self.assertEqual(provider["credential_ref"], "env:EMPLOYER_KEY")
            self.assertTrue(provider["remote"])
            self.assertTrue(provider["remote_from_gateway"])
            self.assertTrue(provider["remote_from_client"])
            self.assertEqual(
                report["client_settings"]["terminal"]["endpoint"],
                "http://127.0.0.1:4412/v1",
            )
            self.assertEqual(report["client_settings"]["terminal"], report["client_settings"]["desktop"])
            self.assertIn("env:EMPLOYER_KEY", report["services"]["secrets"]["references"])
            self.assertEqual(report["client_endpoints"]["provider_access"], "gateway-only")

    def test_unmanaged_local_resource_requires_explicit_adoption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            config_dir = home / ".config/opencode"
            config_dir.mkdir(parents=True)
            target = config_dir / "opencode.json"
            target.write_bytes(b'{"existing":true}')
            target.chmod(0o600)
            before = snapshot(home)

            report = install_plan.preview(local_plan(), home)
            self.assertTrue(report["blocked"])
            self.assertIn("unmanaged_adoption", report["conflict_codes"])
            self.assertTrue(
                any(
                    ".config/opencode/opencode.json" in message
                    for message in report["conflicts"]
                )
            )
            self.assertEqual(snapshot(home), before)

            adopted = local_plan()
            adopted["services"]["client"]["adopt"] = True
            accepted = install_plan.preview(adopted, home)
            self.assertEqual(accepted["status"], "ready", accepted["conflicts"])
            self.assertTrue(accepted["services"]["client"]["adopt"])
            self.assertEqual(
                accepted["services"]["client"]["adopted_paths"],
                [".config/opencode/opencode.json"],
            )
            self.assertEqual(snapshot(home), before)

            unmanaged = local_plan()
            unmanaged["services"]["client"]["ownership"] = "unmanaged"
            blocked = install_plan.preview(unmanaged, home)
            self.assertTrue(blocked["blocked"])
            self.assertIn("unmanaged_adoption", blocked["conflict_codes"])

            unmanaged["services"]["client"]["adopt"] = True
            accepted_unmanaged = install_plan.preview(unmanaged, home)
            self.assertEqual(
                accepted_unmanaged["status"], "ready", accepted_unmanaged["conflicts"]
            )
            self.assertEqual(
                accepted_unmanaged["services"]["client"]["ownership"], "unmanaged"
            )
            self.assertTrue(accepted_unmanaged["services"]["client"]["adopt"])
            self.assertEqual(snapshot(home), before)

    def test_managed_local_profile_and_blocked_local_inventory_are_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            config_dir = home / ".config/opencode"
            config_dir.mkdir(parents=True)
            target = config_dir / "opencode.json"
            target.write_bytes(b'{"phase":"after"}')
            backup = config_dir / ".opencode-stack-migration.json"
            backup.write_text(
                json.dumps(
                    {
                        "existed": True,
                        "profile": "a" * 64,
                        "before": base64.b64encode(b'{"phase":"before"}').decode(),
                        "after": base64.b64encode(b'{"phase":"after"}').decode(),
                    }
                ),
                encoding="utf-8",
            )
            report = install_plan.preview(local_plan(), home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            self.assertIn(
                ".config/opencode/opencode.json",
                report["local_inventory"]["managed_candidates"],
            )
            self.assertEqual(report["services"]["client"]["adopted_paths"], [])

            target.write_bytes(b"drifted")
            before = snapshot(home)
            blocked = install_plan.preview(local_plan(), home)
            self.assertTrue(blocked["blocked"])
            self.assertIn("local_blocked", blocked["conflict_codes"])
            self.assertEqual(blocked["local_inventory"]["profile_status"], "drift")
            self.assertEqual(snapshot(home), before)

    def test_rejects_incomplete_conflicting_and_wrong_placement_plans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)

            def expect_blocked(plan, *codes):
                report = install_plan.preview(plan, home)
                self.assertTrue(report["blocked"], report)
                for code in codes:
                    self.assertIn(code, report["conflict_codes"], report["conflicts"])
                return report

            missing_storage = local_plan()
            del missing_storage["services"]["storage"]
            expect_blocked(missing_storage, "incomplete")

            missing_version = local_plan()
            del missing_version["services"]["client"]["version"]
            expect_blocked(missing_version, "incomplete")

            missing_data = local_plan()
            missing_data["services"]["storage"]["data_paths"] = []
            expect_blocked(missing_data, "incomplete")

            missing_provider = local_plan()
            missing_provider["providers"] = []
            expect_blocked(missing_provider, "incomplete")

            endpoint_mismatch = local_plan()
            endpoint_mismatch["services"]["client"]["endpoint"] = "http://127.0.0.1:9999/v1"
            expect_blocked(endpoint_mismatch, "conflict")

            local_remote_provider = local_plan()
            local_remote_provider["services"]["secrets"]["references"].append("env:EMPLOYER_KEY")
            local_remote_provider["providers"] = [
                {
                    "id": "employer-models",
                    "endpoint": "https://models.employer.internal/v1",
                    "paid": True,
                    "credential_ref": "env:EMPLOYER_KEY",
                }
            ]
            expect_blocked(local_remote_provider, "conflict")

            local_remote_classifier = local_plan()
            local_remote_classifier["services"]["classification"]["endpoint"] = (
                "https://classifier.internal/v1/systemone"
            )
            expect_blocked(local_remote_classifier, "conflict")

            version_mismatch = local_plan()
            version_mismatch["services"]["client"]["version"] = "0.0.0"
            expect_blocked(version_mismatch, "version_conflict")

            duplicate_data = local_plan()
            duplicate_data["services"]["classification"]["data_paths"] = [
                ".config/rex/gateway/runtime"
            ]
            expect_blocked(duplicate_data, "conflict")

            classifier_loop = local_plan()
            classifier_loop["services"]["classification"]["endpoint"] = (
                "http://127.0.0.1:4412/v1"
            )
            expect_blocked(classifier_loop, "conflict")

            local_remote_host = local_plan()
            local_remote_host["hosts"].append(
                {"id": "forge", "kind": "remote", "address": "forge.internal"}
            )
            expect_blocked(local_remote_host, "conflict")

            no_local = local_plan()
            no_local["hosts"] = []
            expect_blocked(no_local, "incomplete")

            split_wrong_host = split_plan()
            split_wrong_host["services"]["storage"]["host"] = "mac"
            split_wrong_host["services"]["storage"]["data_paths"] = [".config/rex/postgres"]
            expect_blocked(split_wrong_host, "conflict")

            split_client_remote = split_plan()
            split_client_remote["services"]["client"]["host"] = "forge"
            split_client_remote["services"]["client"]["data_paths"] = ["/srv/opencode/client"]
            expect_blocked(split_client_remote, "conflict")

            split_http = split_plan()
            split_http["services"]["client"]["endpoint"] = "http://forge.internal:4412/v1"
            split_http["services"]["litellm"]["endpoint"] = "http://forge.internal:4412/v1"
            expect_blocked(split_http, "exposed_credential", "conflict")

            split_mismatch = split_plan()
            split_mismatch["services"]["client"]["endpoint"] = "https://other.internal/v1"
            split_mismatch["services"]["litellm"]["endpoint"] = "https://other.internal/v1"
            expect_blocked(split_mismatch, "conflict")

            split_missing_remote = split_plan()
            split_missing_remote["hosts"] = [{"id": "mac", "kind": "local"}]
            expect_blocked(split_missing_remote, "conflict")

            employer_loopback = employer_models_plan()
            employer_loopback["providers"] = [
                {
                    "id": "local-ollama",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "paid": False,
                    "credential_ref": None,
                }
            ]
            expect_blocked(employer_loopback, "conflict")

            employer_http = employer_models_plan()
            employer_http["providers"][0]["endpoint"] = "http://models.employer.internal/v1"
            expect_blocked(employer_http, "exposed_credential")

            missing_remote_credential = employer_models_plan()
            missing_remote_credential["providers"][0]["credential_ref"] = None
            expect_blocked(missing_remote_credential, "incomplete")

            unlisted_client_key = local_plan()
            unlisted_client_key["services"]["secrets"]["references"] = [
                "keychain:opencode-stack/database-url",
                "keychain:opencode-stack/litellm-master-key",
            ]
            expect_blocked(unlisted_client_key, "incomplete")

            wrong_profile = local_plan()
            wrong_profile["profile"] = "portable"
            expect_blocked(wrong_profile, "incomplete")

            unknown_field = local_plan()
            unknown_field["services"]["client"]["unsupported"] = True
            expect_blocked(unknown_field, "invalid")

    def test_rejects_exposed_credentials_without_echoing_values(self):
        secret = "sk-fixture-secret-value-419"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            plans = []

            literal_ref = local_plan()
            literal_ref["services"]["client"]["gateway_key_ref"] = secret
            plans.append(literal_ref)

            literal_field = local_plan()
            literal_field["services"]["client"]["api_key"] = secret
            plans.append(literal_field)

            userinfo = local_plan()
            userinfo["providers"][0]["endpoint"] = (
                f"https://user:{secret}@models.employer.internal/v1"
            )
            plans.append(userinfo)

            query = local_plan()
            query["providers"][0]["endpoint"] = (
                f"http://127.0.0.1:11434/v1?api_key={secret}"
            )
            plans.append(query)

            for plan in plans:
                with self.subTest(plan=plan):
                    report = install_plan.preview(plan, home)
                    self.assertTrue(report["blocked"])
                    self.assertIn("exposed_credential", report["conflict_codes"])
                    rendered = json.dumps(report, sort_keys=True)
                    self.assertNotIn(secret, rendered)
                    self.assertNotIn("fixture-secret-value", rendered)

            plan_path = root / "exposed-plan.json"
            plan_path.write_text(json.dumps(literal_ref), encoding="utf-8")
            plan_path.chmod(0o600)
            result = self.run_cli(plan_path, home)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(secret, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertIn("exposed_credential", report["conflict_codes"])

    def test_cli_exit_codes_for_blocked_and_invalid_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)

            blocked_plan = local_plan()
            del blocked_plan["services"]["storage"]
            blocked_path = root / "blocked.json"
            blocked_path.write_text(json.dumps(blocked_plan), encoding="utf-8")
            blocked_path.chmod(0o600)
            result = self.run_cli(blocked_path, home)
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertTrue(report["blocked"])
            self.assertEqual(report["status"], "blocked")
            self.assertIn("incomplete", report["conflict_codes"])

            malformed_path = root / "malformed.json"
            malformed_path.write_text("{not json", encoding="utf-8")
            malformed_path.chmod(0o600)
            malformed = self.run_cli(malformed_path, home)
            self.assertEqual(malformed.returncode, 2)
            self.assertNotIn("Traceback", malformed.stderr)
            self.assertEqual(malformed.stdout, "")

            list_path = root / "list.json"
            list_path.write_text("[]", encoding="utf-8")
            list_path.chmod(0o600)
            not_object = self.run_cli(list_path, home)
            self.assertEqual(not_object.returncode, 2)
            self.assertNotIn("Traceback", not_object.stderr)
            self.assertEqual(not_object.stdout, "")

            relative_home = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--plan", str(blocked_path),
                 "--home", "relative-home"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(relative_home.returncode, 2)
            self.assertNotIn("Traceback", relative_home.stderr)
            self.assertEqual(list(home.iterdir()), [])

    def test_declared_local_data_paths_detect_existing_unmanaged_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            skills = home / ".config/opencode/skills"
            skills.mkdir(parents=True)
            (skills / "SKILL.md").write_text("fixture\n", encoding="utf-8")
            custom = home / ".config/custom-gateway"
            custom.mkdir(parents=True)
            (custom / "config.json").write_text("{}\n", encoding="utf-8")
            plan = local_plan()
            plan["services"]["litellm"]["data_paths"].append(".config/custom-gateway")
            before = snapshot(home)

            report = install_plan.preview(plan, home)
            self.assertTrue(report["blocked"])
            self.assertIn("unmanaged_adoption", report["conflict_codes"])
            conflicts = "\n".join(report["conflicts"])
            self.assertIn(".config/opencode/skills", conflicts)
            self.assertIn(".config/custom-gateway", conflicts)
            self.assertEqual(snapshot(home), before)

            adopted = copy.deepcopy(plan)
            adopted["services"]["client"]["adopt"] = True
            adopted["services"]["litellm"]["adopt"] = True
            accepted = install_plan.preview(adopted, home)
            self.assertEqual(accepted["status"], "ready", accepted["conflicts"])
            self.assertIn(
                ".config/opencode/skills",
                accepted["services"]["client"]["adopted_paths"],
            )
            self.assertIn(
                ".config/custom-gateway/config.json",
                accepted["services"]["litellm"]["adopted_paths"],
            )
            self.assertEqual(snapshot(home), before)

    def test_split_plan_does_not_attribute_local_leftovers_to_remote_services(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            legacy = home / ".config/rex/gateway"
            legacy.mkdir(parents=True)
            (legacy / "litellm.json").write_text("{}\n", encoding="utf-8")
            plan = split_plan()
            plan["services"]["litellm"]["adopt"] = True

            report = install_plan.preview(plan, home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            self.assertEqual(report["services"]["litellm"]["adopted_paths"], [])
            litellm_locations = [
                location
                for location in report["data_locations"]
                if location["component"] == "litellm"
            ]
            self.assertTrue(litellm_locations)
            self.assertTrue(
                all(location["path"].startswith("/") for location in litellm_locations)
            )
            self.assertIn(
                ".config/rex/gateway",
                report["local_inventory"]["retained_unverified"],
            )

    def test_adoption_is_reported_per_data_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            config_dir = home / ".config/opencode"
            config_dir.mkdir(parents=True)
            target = config_dir / "opencode.json"
            target.write_bytes(b'{"existing":true}')
            target.chmod(0o600)
            plan = local_plan()
            plan["services"]["client"]["adopt"] = True

            report = install_plan.preview(plan, home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            locations = {
                location["path"]: location["adopted"]
                for location in report["data_locations"]
                if location["component"] == "client"
            }
            self.assertTrue(locations[".config/opencode/opencode.json"])
            self.assertFalse(locations[".config/opencode"])
            self.assertFalse(locations[".local/state/opencode"])
            for location in report["data_locations"]:
                service = report["services"][location["component"]]
                self.assertEqual(
                    location["adopted"],
                    location["path"] in service["adopted_paths"],
                )

    def test_client_settings_enforce_gateway_only_and_report_client_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = self.fresh_home(root)
            report = install_plan.preview(split_plan(), home)
            self.assertEqual(report["status"], "ready", report["conflicts"])
            expected_policies = [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {
                    "action": "provider.use",
                    "resource": "local-gateway",
                    "effect": "allow",
                },
            ]
            terminal = report["client_settings"]["terminal"]
            desktop = report["client_settings"]["desktop"]
            self.assertEqual(terminal, desktop)
            self.assertEqual(terminal["policies"], expected_policies)
            self.assertEqual(desktop["policies"], expected_policies)
            self.assertEqual(terminal["provider_access"], "gateway-only")
            self.assertTrue(report["client_settings"]["equivalent"])
            self.assertEqual(
                report["client_settings"]["terminal_digest"],
                report["client_settings"]["desktop_digest"],
            )
            placement = report["client_placement"]
            self.assertEqual(placement["host"], "mac")
            self.assertEqual(placement["host_kind"], "local")
            self.assertTrue(placement["local"])
            for surface in install_plan.CLIENT_SURFACES:
                self.assertEqual(placement["components"][surface], "client")

    def test_new_integration_paths_select_cli_regressions(self):
        self.assertTrue(affects_cli("gateway/install_plan.py"))
        self.assertTrue(affects_cli("gateway/test_install_plan.py"))


def script_root():
    return SCRIPT.resolve().parent.parent


if __name__ == "__main__":
    unittest.main()
