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
            base, "desktop-client", prepared, "desktop", "work", SECRET
        )
        scenario = {
            "schema_version": 1,
            "surface": "desktop",
            "endpoint": prepared["endpoint"],
            "server_identity": prepared["server_identity"],
            "identity_header": prepared["identity_header"],
            "credential_ref": prepared["credential_ref"],
            "allowed": {
                "model": "work",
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
                "model": "work",
                "prompt": "Stream until cancelled.",
                "first_text": "partial",
            },
            "malformed": {
                "model": "work",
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

    def test_worker_must_not_discover_lead_model(self):
        body = json.dumps({"data": [{"id": "work"}, {"id": "auto"}]}).encode()
        with mock.patch.object(launcher, "direct", return_value=(200, f.IDENTITY, body)):
            with self.assertRaisesRegex(launcher.LauncherError, "models probe mismatch"):
                launcher.probe({"server_identity": f.IDENTITY}, {}, SECRET)

    def test_rejections_happen_before_network_or_client_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root, env, cfg, scenario = self.fixture(base)

            malformed = dict(scenario, endpoint="http://127.0.0.1:not-a-port/v1")
            result, _, _ = self.run_launcher(root, env, malformed)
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
