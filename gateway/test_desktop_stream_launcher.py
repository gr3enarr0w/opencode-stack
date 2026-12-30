import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

GATEWAY = Path(__file__).resolve().parent
sys.path.insert(0, str(GATEWAY / "opencode"))
sys.path.insert(0, str(GATEWAY))

import test_gateway_stream_integration as f
import desktop_stream_launcher as launcher

SECRET = "fake-secret-never-log"


class DesktopStreamLauncherTests(unittest.TestCase):
    def fixture(self, base):
        endpoint = "http://127.0.0.1:54321/v1"
        home = base / "plan-home"
        home.mkdir(mode=0o700)
        plan = f.local_plan(endpoint=endpoint)
        plan["services"]["client"]["adopt"] = True
        prepared = f.gs.prepare_clients(
            f.install_plan.preview(plan, home), server_identity=f.IDENTITY
        )
        root, env, cfg, _ = f.prepare_client_root(
            base, "desktop-client", prepared, "desktop", "auto", SECRET
        )
        scenario = {
            "schema_version": 1,
            "surface": "desktop",
            "endpoint": prepared["endpoint"],
            "server_identity": prepared["server_identity"],
            "identity_header": prepared["identity_header"],
            "credential_ref": prepared["credential_ref"],
            "allowed": {
                "model": "auto",
                "prompt": "Read evidence.txt and report the sentinel.",
                "final_text": "DESK-OK",
                "evidence_file": "evidence.txt",
                "evidence_sentinel": "DESK-EVID",
                "tool": "read",
            },
            "denied": {
                "model": "auto",
                "prompt": "Request the lead model with the worker credential.",
            },
            "cancellation": {
                "model": "auto",
                "prompt": "Stream until cancelled.",
                "first_text": "partial",
            },
            "malformed": {
                "model": "auto",
                "prompt": "Observe a malformed terminal stream.",
            },
            "boundaries": {
                "routes": list(f.gs.DESKTOP_DENIED_ROUTES),
                "expected_status": 404,
            },
        }
        return root, env, cfg, scenario

    def run_launcher(self, root, env, scenario):
        path = root / "desktop-scenario.json"
        path.write_text(json.dumps(scenario), encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["desktop_stream_launcher.py", "--gateway-stream-verify", str(path)]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(Path, "cwd", return_value=root / "project"),
            mock.patch.object(
                launcher.subprocess, "Popen", side_effect=AssertionError("Popen called")
            ) as popen,
            mock.patch.object(
                launcher.http.client,
                "HTTPConnection",
                side_effect=AssertionError("HTTPConnection created"),
            ) as connection,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = launcher.main()
        popen.assert_not_called()
        connection.assert_not_called()
        output = stdout.getvalue()
        errors = stderr.getvalue()
        self.assertEqual(output, "")
        self.assertNotIn(SECRET, output + errors)
        return result, output, errors

    def test_valid_config_reaches_probes_but_never_replaces_running_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, env, _, scenario = self.fixture(Path(tmp).resolve())
            path = root / "desktop-scenario.json"
            path.write_text(json.dumps(scenario))
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(Path, "cwd", return_value=root / "project"),
                mock.patch.object(launcher, "probe", return_value={}) as probe,
                mock.patch.object(launcher, "desktop_running", return_value=True),
                mock.patch.object(launcher.subprocess, "Popen") as popen,
                self.assertRaisesRegex(launcher.LauncherError, "desktop already running"),
            ):
                launcher.run(path)
            probe.assert_called_once()
            popen.assert_not_called()

    def test_worker_must_discover_exactly_auto(self):
        body = json.dumps({"data": [{"id": "auto"}]}).encode()
        boundary = {route: 404 for route in f.gs.DESKTOP_DENIED_ROUTES}
        replies = [(200, f.IDENTITY, body)] + [
            (404, f.IDENTITY, b"{}") for _ in f.gs.DESKTOP_DENIED_ROUTES
        ]
        with mock.patch.object(launcher, "direct", side_effect=replies) as direct:
            self.assertEqual(
                launcher.probe({"server_identity": f.IDENTITY}, {}, SECRET),
                boundary,
            )
        self.assertEqual(direct.call_count, 1 + len(f.gs.DESKTOP_DENIED_ROUTES))
        for ids in (
            [],
            ["work"],
            ["auto", "work"],
            ["work", "auto"],
            ["auto", "muse"],
            ["auto", "auto"],
            ["work", "auto", "muse"],
        ):
            with self.subTest(ids=ids):
                body = json.dumps(
                    {"data": [{"id": model} for model in ids]}
                ).encode()
                with mock.patch.object(
                    launcher, "direct", return_value=(200, f.IDENTITY, body)
                ):
                    with self.assertRaisesRegex(
                        launcher.LauncherError, "models probe mismatch"
                    ):
                        launcher.probe({"server_identity": f.IDENTITY}, {}, SECRET)

    def test_scenario_requires_auto_for_all_four_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _, _, scenario = self.fixture(Path(tmp).resolve())
            path = root / "desktop-scenario.json"
            path.write_text(json.dumps(scenario), encoding="utf-8")
            loaded, _ = launcher.load_scenario(path, root)
            self.assertEqual(loaded, scenario)
            for name in ("allowed", "denied", "cancellation", "malformed"):
                with self.subTest(session=name):
                    changed = json.loads(json.dumps(scenario))
                    changed[name]["model"] = "work"
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    with self.assertRaisesRegex(
                        launcher.LauncherError, "scenario model is invalid"
                    ):
                        launcher.load_scenario(path, root)

    def test_report_from_requires_auto_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _, cfg, scenario = self.fixture(Path(tmp).resolve())
            expected_config = json.loads(cfg.read_text(encoding="utf-8"))
            statuses = {route: 404 for route in f.gs.DESKTOP_DENIED_ROUTES}
            observations = {
                "streaming": {
                    "model": "auto",
                    "incremental": True,
                    "final_text": scenario["allowed"]["final_text"],
                    "tool_calls": ["read"],
                    "usage": {
                        "prompt_tokens": 21,
                        "completion_tokens": 5,
                        "total_tokens": 26,
                    },
                },
                "denied": {
                    "model": "auto",
                    "rejected": True,
                    "reason": "Credential is not scoped for this model",
                },
                "cancellation": {
                    "in_flight": True,
                    "cancelled": True,
                    "terminal": True,
                },
                "malformed_stream": {
                    "model": "auto",
                    "terminal": True,
                    "error_code": "malformed_stream",
                },
            }
            path = root / "observations.json"
            path.write_text(json.dumps(observations), encoding="utf-8")
            path.chmod(0o600)
            report = launcher.report_from(
                root, scenario, SECRET, statuses, "OpenCode", "2.7.0", expected_config
            )
            self.assertEqual(report["streaming"]["model"], "auto")
            self.assertEqual(report["denied"]["model"], "auto")
            for section, field in (
                ("streaming", "model"),
                ("denied", "model"),
                ("malformed_stream", "model"),
            ):
                with self.subTest(section=section):
                    changed = json.loads(json.dumps(observations))
                    changed[section][field] = "work"
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    path.chmod(0o600)
                    with self.assertRaisesRegex(
                        launcher.LauncherError, "verification invalid"
                    ):
                        launcher.report_from(
                            root,
                            scenario,
                            SECRET,
                            statuses,
                            "OpenCode",
                            "2.7.0",
                            expected_config,
                        )

    def test_effective_picker_requires_auto_only_and_orchestrator(self):
        prepared = self.prepared_for_config()
        config = f.prepared_client_config(prepared, "desktop", "work")
        launcher.check_effective_picker(config, "local-gateway")
        mutations = (
            ("stale Work model", lambda c: c["providers"]["local-gateway"]["models"].update({"work": {"name": "Work"}})),
            ("additional alias", lambda c: c["providers"]["local-gateway"]["models"].update({"muse": {"name": "Muse"}})),
            ("renamed Auto", lambda c: c["providers"]["local-gateway"]["models"]["auto"].update({"name": "Work"})),
            ("work default", lambda c: c.update({"model": "local-gateway/work"})),
            ("work small_model", lambda c: c.update({"small_model": "local-gateway/work"})),
            ("wrong agent", lambda c: c.update({"default_agent": "general"})),
            ("missing Orchestrator", lambda c: c["agents"].clear()),
            ("non-primary Orchestrator", lambda c: c["agents"].update({"orchestrator": {"mode": "subagent"}})),
        )
        for label, mutate in mutations:
            with self.subTest(label=label):
                changed = json.loads(json.dumps(config))
                mutate(changed)
                expected = "effective agent picker mismatch" if "Orchestrator" in label or label == "wrong agent" else "effective model picker mismatch"
                with self.assertRaisesRegex(launcher.LauncherError, expected):
                    launcher.check_effective_picker(changed, "local-gateway")

    def prepared_for_config(self):
        return {
            "provider": "local-gateway",
            "env": ["LOCAL_GATEWAY_TOKEN"],
            "endpoint": "http://127.0.0.1:54321/v1",
            "desktop": {
                "api_key": "desktop-secret",
                "policies": {"allow": ["read"], "deny": ["bash"]},
            },
            "tui": {
                "api_key": "tui-secret",
                "policies": {"allow": ["read", "edit"], "deny": ["bash"]},
            },
        }

    def test_prepared_client_config_exposes_only_auto_for_both_surfaces(self):
        prepared = self.prepared_for_config()
        for surface in ("desktop", "tui"):
            for default_alias in ("auto", "work"):
                with self.subTest(surface=surface, default_alias=default_alias):
                    config = f.prepared_client_config(prepared, surface, default_alias)
                    self.assertEqual(config["model"], "local-gateway/auto")
                    self.assertEqual(config["small_model"], "local-gateway/auto")
                    self.assertEqual(config["default_agent"], "orchestrator")
                    self.assertEqual(
                        config["agents"]["orchestrator"], {"mode": "primary"}
                    )
                    provider = config["providers"]["local-gateway"]
                    self.assertEqual(list(provider["models"]), ["auto"])
                    self.assertNotIn("work", provider["models"])
                    self.assertEqual(
                        config["policies"], prepared[surface]["policies"]
                    )
                    self.assertEqual(config["permissions"], f.PERMISSIONS)
                    self.assertIsNot(
                        config["policies"], prepared[surface]["policies"]
                    )
                    self.assertIsNot(config["permissions"], f.PERMISSIONS)

    def test_rejections_happen_before_network_or_client_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root, env, cfg, scenario = self.fixture(base)

            malformed = dict(scenario, endpoint="http://127.0.0.1:not-a-port/v1")
            result, _, _ = self.run_launcher(root, env, malformed)
            self.assertNotEqual(result, 0)

            stale = json.loads(json.dumps(scenario))
            stale["denied"]["model"] = "work"
            result, _, _ = self.run_launcher(root, env, stale)
            self.assertNotEqual(result, 0)

            changed = dict(scenario)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["enabled_providers"] = ["changed-provider"]
            data["providers"] = {
                "changed-provider": data["providers"].pop("local-gateway")
            }
            cfg.write_text(json.dumps(data), encoding="utf-8")
            result, _, _ = self.run_launcher(root, env, changed)
            self.assertNotEqual(result, 0)


if __name__ == "__main__":
    unittest.main()
