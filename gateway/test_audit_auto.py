"""Offline regression tests for the post-migration audit."""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
from pathlib import Path
import plistlib
import tempfile
import unittest

import yaml

from audit_auto import main
from migrate_auto import plan
from migrate_profile import migrate
from provider_profiles import configure_auto


SECRET = "fixture-value-not-for-diagnostics"


def roster(*names):
    return {"data": [{"id": name, "object": "model"} for name in names]}


class AuditAutoTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.plist = self.root / "gateway.plist"
        self.settings = self.root / "settings.yaml"
        self.roster = self.root / "roster.json"
        self.before_client = self.root / "before-client.json"
        self.before_roster = self.root / "before-roster.json"
        self.client = self.root / ".config/opencode/opencode.json"
        self.client.parent.mkdir(parents=True)
        self.profile = self.root / "generated-profile.json"
        self.launchd = {
            "ProgramArguments": ["/fixture/litellm", "--config", self.settings.name, "--port=4412"],
            "WorkingDirectory": str(self.root),
            "EnvironmentVariables": {"OPENCODE_CONFIG": str(self.client), "FIXTURE_TOKEN": SECRET},
        }
        self.plist.write_bytes(plistlib.dumps(self.launchd))
        backend = {"model": "openai/fixture-base", "api_base": "http://127.0.0.1:1/v1", "api_key": SECRET}
        self.static = {"model_list": [
            {"model_name": "fixture-base", "litellm_params": dict(backend)},
            {"model_name": "work", "litellm_params": dict(backend)},
            {"model_name": "fixture-second", "litellm_params": {**backend, "model": "openai/fixture-second"}},
        ]}
        source = {
            "model": "local-gateway/work",
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "local-gateway", "effect": "allow"},
            ],
            "providers": {"local-gateway": {
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": "http://127.0.0.1:4412/v1", "apiKey": "{env:OPENCODE_GATEWAY_KEY}"},
                "models": {"work": {"name": "Work"}, "fixture-base": {"name": "Fixture"}},
            }},
        }
        self.dynamic, (profile,) = plan(
            self.static, [source], ["fixture-base", "fixture-second"],
            {"SIMPLE": ["fixture-base"], "MEDIUM": ["fixture-base"],
             "COMPLEX": ["fixture-second"], "REASONING": ["fixture-second"]},
            {"model_name": "fixture-classifier", "litellm_params": {
                "model": "strands_decider/fixture-classifier", "api_base": "http://127.0.0.1:2/v1",
            }},
            "fixture-base", replace_static="fixture-base",
        )
        self.write_settings(self.dynamic)
        self.write_json(self.profile, profile)
        self.write_json(self.roster, roster("auto", "work", "fixture-base"))
        self.write_json(self.before_roster, roster("work", "fixture-base"))

    @staticmethod
    def write_json(path, value):
        path.write_text(json.dumps(value))

    def write_settings(self, config):
        self.settings.write_text(yaml.safe_dump(config))

    def run_audit(self, *extra, status=0, diagnostic="Audit passed", forbidden=()):
        argv = ["--plist", str(self.plist), "--client", str(self.client),
                "--settings", str(self.settings), "--roster", str(self.roster), *extra]
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(argv), status)
        self.assertIn(diagnostic, out.getvalue() if status == 0 else err.getvalue())
        self.assertEqual(err.getvalue() if status == 0 else out.getvalue(), "")
        for value in (SECRET, str(self.root), "fixture-classifier", "fixture-base", *forbidden):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def test_generated_default_profile(self):
        self.client.write_bytes(self.profile.read_bytes())
        self.run_audit()

    def test_assignment_routing_requires_one_task_meter_callback(self):
        self.client.write_bytes(self.profile.read_bytes())
        config = copy.deepcopy(self.dynamic)
        config["model_list"] = [row for row in config["model_list"]
                                if row["model_name"] != "auto"]
        configure_auto(
            config,
            {"SIMPLE": ["fixture-base"], "MEDIUM": ["fixture-base"],
             "COMPLEX": ["fixture-second"], "REASONING": ["fixture-second"]},
            "fixture-classifier", "fixture-base", assignment_routing=True,
        )
        self.assertEqual(config["litellm_settings"]["callbacks"],
                         ["assignment_classifier.stamp", "work_routing.task_meter"])
        self.write_settings(config)
        self.run_audit()
        for callbacks in (
            ["assignment_classifier.stamp"],
            ["assignment_classifier.stamp", "work_routing.task_meter", "work_routing.task_meter"],
            ["work_routing.task_meter"],
        ):
            with self.subTest(callbacks=callbacks):
                config["litellm_settings"]["callbacks"] = callbacks
                self.write_settings(config)
                self.run_audit(status=1, diagnostic="Invalid LiteLLM classifier")
        config["litellm_settings"]["callbacks"] = [
            "existing.callback", "assignment_classifier.stamp", "work_routing.task_meter"]
        self.write_settings(config)
        self.run_audit()

    def test_explicit_other_provider_and_work_selections(self):
        client = json.loads(self.profile.read_bytes())
        for selection in ("other-provider/fixture-base", "local-gateway/work"):
            with self.subTest(selection=selection):
                self.write_json(self.client, {**client, "model": selection})
                self.run_audit()

    def test_migration_retains_explicit_model_and_grants(self):
        before = {"model": "local-gateway/fixture-base", "enabled_providers": ["local-gateway"],
                  "permissions": {"edit": "ask"}}
        self.write_json(self.before_client, before)
        self.client.write_bytes(self.before_client.read_bytes())
        self.client.chmod(0o600)
        with redirect_stdout(io.StringIO()):
            migrate(Namespace(action="apply", profile=self.profile), self.client.parent)
        baseline = ("--before-client", str(self.before_client), "--before-roster", str(self.before_roster))
        self.run_audit(*baseline)
        migrated = json.loads(self.client.read_bytes())
        for key, value in (("model", "local-gateway/auto"), ("permissions", {"edit": "allow"})):
            with self.subTest(key=key):
                self.write_json(self.client, {**migrated, key: value})
                self.run_audit(*baseline, status=1, diagnostic="changed since the supplied baseline")
        self.write_json(self.client, migrated)
        self.write_json(self.roster, roster("auto", "work", "fixture-base", "fixture-classifier"))
        self.run_audit(*baseline, status=1, diagnostic="Concrete scoped model grants changed")
        self.client.write_bytes(self.profile.read_bytes())
        self.write_json(self.roster, roster("auto", "work"))
        self.run_audit("--before-roster", str(self.before_roster), status=1,
                       diagnostic="Concrete scoped model grants changed")

    def test_launchd_and_profile_reference_drift(self):
        self.client.write_bytes(self.profile.read_bytes())
        for changed, diagnostic in (
            (dict(self.launchd, ProgramArguments=["litellm", "--config", SECRET, "--port=4412"]),
             "gateway config reference"),
            (dict(self.launchd, EnvironmentVariables={"OPENCODE_CONFIG": SECRET}), "OpenCode config reference"),
            (dict(self.launchd, ProgramArguments=[*self.launchd["ProgramArguments"], "--port", SECRET]),
             "Ambiguous launchd"),
            (dict(self.launchd, ProgramArguments=[*self.launchd["ProgramArguments"][:-1], "--port=4413"]),
             "loopback gateway"),
        ):
            self.plist.write_bytes(plistlib.dumps(changed))
            self.run_audit(status=1, diagnostic=diagnostic)
        self.plist.write_bytes(plistlib.dumps(self.launchd))
        client = json.loads(self.client.read_bytes())
        client["providers"]["local-gateway"]["settings"]["apiKey"] = SECRET
        self.write_json(self.client, client)
        self.run_audit(status=1, diagnostic="scoped key environment variable")

    def test_static_and_dynamic_policy_drift(self):
        self.client.write_bytes(self.profile.read_bytes())
        self.write_settings(self.static)
        self.run_audit(status=1, diagnostic="redirect work")
        auto = next(row for row in self.dynamic["model_list"] if row["model_name"] == "auto")
        auto["litellm_params"] = dict(self.static["model_list"][0]["litellm_params"])
        self.write_settings(self.dynamic)
        self.run_audit(status=1, diagnostic="routing is static")

    def test_duplicate_route_and_alias_drift(self):
        self.client.write_bytes(self.profile.read_bytes())
        auto = next(row for row in self.dynamic["model_list"] if row["model_name"] == "auto")
        self.dynamic["model_list"].append({**auto, "model_name": "work"})
        self.write_settings(self.dynamic)
        self.run_audit(status=1, diagnostic="no work deployment")
        self.dynamic["model_list"].pop()
        self.dynamic["router_settings"]["model_group_alias"]["work"] = "fixture-base"
        self.write_settings(self.dynamic)
        self.run_audit(status=1, diagnostic="redirect work")

    def test_invalid_access_policy(self):
        self.client.write_bytes(self.profile.read_bytes())
        auto = next(row for row in self.dynamic["model_list"] if row["model_name"] == "auto")
        auto["model_info"] = {"access_groups": [False]}
        self.write_settings(self.dynamic)
        self.run_audit(status=1, diagnostic="access groups")

    def test_fallback_policy_and_roster_drift(self):
        self.client.write_bytes(self.profile.read_bytes())
        self.write_json(self.roster, roster("auto", "fixture-base"))
        self.run_audit(status=1, diagnostic="Scoped model roster is missing")
        self.write_json(self.roster, roster("auto", "work", "fixture-base"))
        self.dynamic["router_settings"]["context_window_fallbacks"] = [{"work": ["fixture-base"]}]
        self.write_settings(self.dynamic)
        self.run_audit(status=1, diagnostic="fallback policy")

    def test_recovery_alias_and_credential_ownership(self):
        self.client.write_bytes(self.profile.read_bytes())
        config = copy.deepcopy(self.dynamic)
        rows = {row["model_name"]: row for row in config["model_list"]}
        rows["fixture-base"]["model_info"] = {
            "id": "stack.fixture-account.fixture-base",
        }
        rows["fixture-second"]["model_info"] = {
            "id": "stack.fixture-account.fixture-second",
        }
        config["litellm_settings"] = {"callbacks": [
            "existing.callback", "account_recovery.guard",
        ]}
        self.write_settings(config)
        self.run_audit()

        for name, row in rows.items():
            if name not in ("fixture-base", "fixture-second"):
                continue
            for deployment in (
                "stack.fixture-account.other",
                "stack.only-two",
                "stack..fixture-base",
            ):
                original = row["model_info"]
                row["model_info"] = {"id": deployment}
                self.write_settings(config)
                self.run_audit(status=1,
                               diagnostic="Invalid LiteLLM recovery alias ownership.")
                row["model_info"] = original
        auto = rows["auto"]
        auto["model_info"] = {"id": "stack.fixture-account.auto"}
        self.write_settings(config)
        self.run_audit(status=1, diagnostic="Invalid LiteLLM recovery alias ownership.")
        auto.pop("model_info")

        rows["fixture-base"]["model_info"] = {"id": "custom-deployment"}
        rows["fixture-second"]["model_info"] = {"id": "custom-deployment-2"}
        config["litellm_settings"] = {}
        self.write_settings(config)
        self.run_audit()
        rows["fixture-base"]["model_info"] = {
            "id": "stack.fixture-account.fixture-base",
        }
        rows["fixture-second"]["model_info"] = {
            "id": "stack.fixture-account.fixture-second",
        }
        config["litellm_settings"] = {"callbacks": ["account_recovery.guard"]}

        helper = {
            "model_name": "helper-alias",
            "litellm_params": {"model": "openai/helper", "api_key": SECRET},
            "model_info": {"id": "stack.fixture-account.helper-alias"},
        }
        config["model_list"].extend([helper, copy.deepcopy(helper)])
        self.write_settings(config)
        self.run_audit(status=1, diagnostic="Ambiguous LiteLLM recovery alias ownership.")
        config["model_list"].pop()
        self.write_settings(config)
        self.run_audit()

        rows["fixture-second"]["model_info"] = {
            "id": "stack.other-account.fixture-second",
        }
        for credential in (SECRET, "os.environ/SHARED_GATEWAY_KEY"):
            for name in ("fixture-base", "fixture-second"):
                rows[name]["litellm_params"]["api_key"] = credential
            self.write_settings(config)
            self.run_audit(status=1, diagnostic="Ambiguous LiteLLM recovery credential ownership.")
        for name in ("fixture-base", "fixture-second"):
            rows[name]["litellm_params"]["model"] = "chatgpt/fixture"
        self.write_settings(config)
        self.run_audit(status=1, diagnostic="Ambiguous LiteLLM recovery credential ownership.")
        rows["fixture-second"]["model_info"] = {
            "id": "stack.fixture-account.fixture-second",
        }

        for callbacks, diagnostic in (
            ([], "Account recovery guard callback is absent"),
            (["account_recovery.guard", "account_recovery.guard"],
             "Duplicate account recovery guard callbacks"),
        ):
            config["litellm_settings"] = {"callbacks": callbacks}
            self.write_settings(config)
            self.run_audit(status=1, diagnostic=diagnostic)

    def test_custom_recovery_callback_fails_closed_as_unverified(self):
        self.client.write_bytes(self.profile.read_bytes())
        config = copy.deepcopy(self.dynamic)
        rows = {row["model_name"]: row for row in config["model_list"]}
        rows["fixture-base"]["model_info"] = {
            "id": "stack.fixture-account.fixture-base",
        }
        rows["fixture-second"]["model_info"] = {
            "id": "stack.fixture-account.fixture-second",
        }
        custom_callback = "offline_fixture_recovery.callback"
        for callbacks in ([custom_callback], ["existing.callback", custom_callback]):
            with self.subTest(callbacks=callbacks):
                config["litellm_settings"] = {"callbacks": callbacks}
                self.write_settings(config)
                self.run_audit(
                    status=1,
                    diagnostic="custom callbacks are unverified and require manual confirmation.",
                    forbidden=(custom_callback,),
                )
        config["litellm_settings"] = {"callbacks": [
            "existing.callback", "account_recovery.guard",
        ]}
        self.write_settings(config)
        self.run_audit()

    def test_invalid_usage_does_not_echo_arguments(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            main(["--plist", SECRET, "--client", SECRET, "--settings", SECRET,
                  "--roster", SECRET, "--" + SECRET])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("Invalid arguments", err.getvalue())
        self.assertNotIn(SECRET, err.getvalue())

    def test_malformed_inputs_do_not_leak_values(self):
        self.client.write_bytes(self.profile.read_bytes())
        for path, data, label in (
            (self.plist, f"<plist>{SECRET}".encode(), "launchd plist"),
            (self.client, ('{"model": 1, "model": "' + SECRET + '"}').encode(), "active OpenCode profile"),
            (self.settings, f"model_list: []\nmodel_list: {SECRET}\n".encode(), "LiteLLM settings"),
            (self.roster, f"{{ {SECRET}".encode(), "scoped model roster"),
        ):
            with self.subTest(label=label):
                original = path.read_bytes()
                path.write_bytes(data)
                self.run_audit(status=1, diagnostic=f"Cannot read {label}")
                path.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
