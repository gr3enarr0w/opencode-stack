"""Disposable remote baseline helper and binding regressions."""
import os
from pathlib import Path
import pwd
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import remote_linux_runtime
import linux_services
import installer_ssh
import ssh_stage
from test_ssh_stage import LocalHelperRunner


class RemoteLinuxRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.fake = self.root / "systemctl"
        self.fake.write_text("#!/bin/sh\nprintf 'not-found\\ninactive\\n'\n")
        self.fake.chmod(0o700)
        self.runner = LocalHelperRunner()
        self.runner.destination = pwd.getpwuid(os.geteuid()).pw_name + "@forge.internal"
        self.runner.port = 22
        self.user = pwd.getpwuid(os.geteuid()).pw_name
        self.helper = (ssh_stage.REMOTE_HELPER
            .replace('ident["platform"] != "linux"', 'False')
            .replace('os.path.realpath(pwd.getpwuid(os.geteuid()).pw_dir)', repr(str(self.home)))
            .replace('"/usr/bin/systemctl"', repr(str(self.fake))))

    def factory(self, **changes):
        config = dict(runner=self.runner, destination=self.runner.destination, port=22,
                      expected_hostname=socket.gethostname(), remote_root=str(self.root / "remote"))
        config.update(changes)
        return remote_linux_runtime.make_lifecycle(
            {"kind": "linux_services", "home": str(self.home), "stage": str(self.root / "stage"), "placement": {}, "ssh": config})

    def test_installer_attaches_real_factory(self):
        runtime = {"kind": "linux_services", "home": str(self.home),
                   "stage": str(self.root / "stage"), "placement": {"hosts": [{"id": "forge", "kind": "remote",
                                            "address": "forge.internal"}]}}
        config = {"remote_root": "/srv/fixture", "expected_hostname": socket.gethostname(),
                  "known_hosts": "/tmp/known"}
        self.runner.destination = self.user + "@forge.internal"
        installer_ssh.attach({"forge": runtime}, "forge", config, self.runner)
        self.assertTrue(callable(runtime["remote_lifecycle"]))
        with patch.object(ssh_stage, "REMOTE_HELPER", self.helper):
            self.assertEqual(runtime["remote_lifecycle"]("observe")["linux"]["status"], "absent")

    def test_absent_baseline_and_refusals_without_mutation(self):
        lifecycle = self.factory()
        path = ".config/systemd/user/opencode-stack-litellm.service"
        with patch.object(ssh_stage, "REMOTE_HELPER", self.helper):
            result = lifecycle("observe", file_paths=(path,))
            self.assertEqual(result["linux"]["status"], "absent")
            self.assertEqual(result["files"], {path: None})
            with self.assertRaises(ssh_stage.StageError):
                self.factory(expected_hostname="wrong-host")("observe", file_paths=(path,))
            with self.assertRaises(ValueError):
                lifecycle("activate")
            with self.assertRaises(ssh_stage.StageError):
                remote_linux_runtime.make_lifecycle({
                    "kind": "linux_services", "home": str(self.root / "wrong"),
                    "stage": str(self.root / "stage"), "placement": {},
                    "ssh": {"runner": self.runner, "destination": self.runner.destination,
                            "port": 22, "expected_hostname": socket.gethostname(),
                            "remote_root": str(self.root / "remote")},
                })("observe", file_paths=(path,))
            config = self.home / ".config"
            config.symlink_to(self.root, target_is_directory=True)
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("observe", file_paths=(path,))
            config.unlink()
            unit = self.home / path
            unit.parent.mkdir(parents=True)
            unit.write_text("unmanaged")
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("observe", file_paths=(path,))
            unit.unlink()
            self.fake.write_text("#!/bin/sh\nprintf 'loaded\\nactive\\n'\n")
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("observe", file_paths=(path,))

    def test_runner_mismatch_refused(self):
        with self.assertRaises(ValueError):
            self.factory(destination="other@forge.internal")
        self.assertEqual(self.runner.calls, [])
        self.runner.destination = "forge.internal"
        with self.assertRaises(ValueError):
            self.factory()
        self.assertEqual(self.runner.calls, [])


class LifecycleBundleTests(unittest.TestCase):
    def test_verified_bundle_preview_activate_observe_restore_and_refusals(self):
        # Bundle execution intentionally rejects processes with other live threads.
        # Earlier integration tests may have listener threads winding down.
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "LifecycleBundleTests._test_verified_bundle_preview_activate_observe_restore_and_refusals"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _test_verified_bundle_preview_activate_observe_restore_and_refusals(self):
        import sys
        import types
        import socket
        import update_journal
        import test_linux_services
        fixture = test_linux_services.LinuxServicesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.stage_plan()
        snapshot, _ = update_journal._linux_stage_snapshot(fixture.stage)
        snapshot["unit_ports"] = {
            name: linux_services.unit_listen_port(name, (fixture.stage / name).read_bytes())
            for name in snapshot["linux_units"]
        }
        snapshot["unit_launchers"] = {
            name: linux_services.unit_launcher_path((fixture.stage / name).read_bytes())
            for name in snapshot["linux_units"]
        }
        bundle = remote_linux_runtime.build_bundle(Path(__file__).parent.resolve())
        user = pwd.getpwuid(os.geteuid()).pw_name
        identity = types.SimpleNamespace(pw_name=user, pw_dir=str(fixture.home))
        args = dict(files=bundle["files"], expected_digest=bundle["digest"],
                    expected_hostname="fixture-host", expected_user=user,
                    home=str(fixture.home), plan=test_linux_services.local_plan(),
                    manager=fixture.manager, credential_check=fixture.credentials)
        def run(operation, **kwargs):
            return remote_linux_runtime.execute_verified_bundle(
                operation=operation, **args, **kwargs)
        original_socket = socket.socket
        class FreePortProbe:
            def __init__(self, *args, **kwargs):
                self.sock = original_socket(*args, **kwargs)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.sock.close()
            def bind(self, address):
                self.sock.bind(("127.0.0.1", 0))
        with patch.object(sys, "platform", "linux"), \
             patch("socket.gethostname", return_value="fixture-host"), \
             patch("pwd.getpwuid", return_value=identity), \
             patch("socket.socket", side_effect=FreePortProbe):
            with self.assertRaisesRegex(ValueError, "unsupported"):
                run("arbitrary")
            with self.assertRaisesRegex(ValueError, "identity"):
                remote_linux_runtime.execute_verified_bundle(
                    **dict(args, expected_hostname="wrong"), operation="observe")
            tampered = dict(bundle["files"])
            tampered["linux_services.py"] += b"\n# tampered"
            with self.assertRaisesRegex(ValueError, "digest"):
                remote_linux_runtime.execute_verified_bundle(
                    **dict(args, files=tampered), operation="observe")
            self.assertEqual(fixture.manager.calls, [])
            preview = run("preview", stage=str(fixture.stage), snapshot=snapshot)
            self.assertFalse(preview["blocked"])
            self.assertEqual(fixture.manager.mutations(), [])
            stage_manifest = fixture.stage.parent / (fixture.stage.name + ".ownership.json")
            before = stage_manifest.read_bytes()
            stage_manifest.write_bytes(before + b" ")
            calls_before = list(fixture.manager.calls)
            with self.assertRaisesRegex(ValueError, "snapshot changed"):
                run("activate", stage=str(fixture.stage), snapshot=snapshot)
            self.assertEqual(fixture.manager.calls, calls_before)
            stage_manifest.write_bytes(before)
            applied = run("activate", stage=str(fixture.stage), snapshot=snapshot)
            self.assertFalse(applied["blocked"])
            observed = run("observe", snapshot=snapshot)
            self.assertTrue(observed["linux"]["active"])
            self.assertTrue(all(value is not None for value in observed["files"].values()))
            restored = run("restore", snapshot={"linux": {"managed": None}})
            self.assertFalse(restored["blocked"])
            self.assertTrue(all(state == "inactive" for state in fixture.manager.states.values()))


class SSHLifecycleWireTests(unittest.TestCase):
    def test_occupied_shipped_port_blocks_before_manager_mutation(self):
        # Bundle execution intentionally rejects processes with other live threads.
        # Earlier integration tests may have listener threads winding down.
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "SSHLifecycleWireTests._test_occupied_shipped_port_blocks_before_manager_mutation"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _test_occupied_shipped_port_blocks_before_manager_mutation(self):
        import socket
        import sys
        import types
        import update_journal
        import test_linux_services
        fixture = test_linux_services.LinuxServicesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        plan = test_linux_services.local_plan()
        plan["services"]["litellm"]["endpoint"] = "http://127.0.0.1:54412/v1"
        plan["services"]["client"]["endpoint"] = "http://127.0.0.1:54412/v1"
        fixture.stage_plan(plan)
        snapshot, _ = update_journal._linux_stage_snapshot(fixture.stage)
        snapshot["unit_ports"] = {
            name: linux_services.unit_listen_port(name, (fixture.stage / name).read_bytes())
            for name in snapshot["linux_units"]
        }
        snapshot["unit_launchers"] = {
            name: linux_services.unit_launcher_path((fixture.stage / name).read_bytes())
            for name in snapshot["linux_units"]
        }
        bundle = remote_linux_runtime.build_bundle(Path(__file__).parent.resolve())
        user = pwd.getpwuid(os.geteuid()).pw_name
        identity = types.SimpleNamespace(pw_name=user, pw_dir=str(fixture.home))
        args = dict(files=bundle["files"], expected_digest=bundle["digest"],
                    expected_hostname="fixture-host", expected_user=user,
                    home=str(fixture.home), plan=plan,
                    manager=fixture.manager, credential_check=fixture.credentials,
                    snapshot=snapshot)
        original_socket = socket.socket
        with original_socket(socket.AF_INET, socket.SOCK_STREAM) as held:
            held.bind(("127.0.0.1", 0))
            held.listen()
            occupied = held.getsockname()[1]
            class FixtureProbe:
                def __init__(self, *args, **kwargs):
                    self.sock = original_socket(*args, **kwargs)
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    self.sock.close()
                def bind(self, address):
                    self.sock.bind(("127.0.0.1", occupied if address[1] == 54412 else 0))
            with patch.object(sys, "platform", "linux"), \
                 patch("socket.gethostname", return_value="fixture-host"), \
                 patch("pwd.getpwuid", return_value=identity), \
                 patch("socket.socket", side_effect=FixtureProbe):
                blocked = remote_linux_runtime.execute_verified_bundle(operation="check_ports", **args)
                self.assertEqual(blocked["status"], "blocked")
                self.assertEqual(blocked["unavailable"], 54412)
                with self.assertRaisesRegex(ValueError, "54412"):
                    remote_linux_runtime.execute_verified_bundle(
                        operation="activate", stage=str(fixture.stage), **args)
            self.assertEqual(fixture.manager.calls, [])
        collision = dict(snapshot, unit_ports={**snapshot["unit_ports"],
                         "opencode-stack-litellm.service": 4413})
        with patch.object(sys, "platform", "linux"), \
             patch("socket.gethostname", return_value="fixture-host"), \
             patch("pwd.getpwuid", return_value=identity):
            with self.assertRaisesRegex(ValueError, "unit ports"):
                remote_linux_runtime.execute_verified_bundle(
                    **dict(args, snapshot=collision), operation="check_ports")
        self.assertEqual(fixture.manager.calls, [])

    def test_pinned_bundle_over_fake_ssh_without_live_services(self):
        import json
        import shlex
        import subprocess
        import sys
        import test_linux_services
        import test_ssh_stage
        import update_journal

        fixture = test_linux_services.LinuxServicesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        import shutil
        launcher_dir = fixture.root / "fixture-launcher"
        launcher_dir.mkdir(mode=0o700)
        launcher = launcher_dir / "run-service.sh"
        shutil.copyfile(Path(linux_services.__file__).with_name("run-service.sh"), launcher)
        launcher.chmod(0o600)
        plan = test_linux_services.local_plan()
        plan["services"]["litellm"]["endpoint"] = "http://127.0.0.1:54412/v1"
        plan["services"]["client"]["endpoint"] = "http://127.0.0.1:54412/v1"
        staged_local = linux_services.stage(plan, fixture.home,
                                            fixture.stage, credential_check=fixture.credentials,
                                            gateway=launcher_dir)
        self.assertEqual(staged_local["status"], "staged")
        import test_update_journal
        bundle_source, revision = test_update_journal.make_git_bundle_source(fixture.root)
        update_journal.prepare_ssh_lifecycle(
            fixture.stage, bundle_source, revision)
        snapshot, _ = update_journal._linux_stage_snapshot(fixture.stage)
        snapshot = update_journal._with_ssh_lifecycle(fixture.stage, snapshot)
        snapshot["release_revision"] = revision
        remote = fixture.root / "remote"
        state_dir = fixture.root / "fake-systemd"
        state_dir.mkdir(mode=0o700)
        fake = fixture.root / "fake-systemctl"
        fake.write_text(
            "#!" + sys.executable + "\n"
            "import pathlib,sys\n"
            "root=pathlib.Path(" + repr(str(state_dir)) + ")\n"
            "action=sys.argv[2]; unit=sys.argv[-1]; p=root/unit\n"
            "with (root/'calls').open('a') as f: f.write(action+' '+unit+'\\n')\n"
            "if action == 'show' and '--property=DropInPaths' in sys.argv: "
            "print('/fixture/override.conf' if (root/'override').exists() else '')\n"
            "elif action == 'show': print('loaded' if p.exists() else 'not-found'); "
            "print('active' if p.exists() else 'inactive')\n"
            "elif action == 'start': p.touch()\n"
            "elif action == 'stop': p.unlink(missing_ok=True)\n"
        )
        fake.chmod(0o700)
        home = str(fixture.home)
        user = pwd.getpwuid(os.geteuid()).pw_name
        hostname = socket.gethostname()
        helper = (ssh_stage.REMOTE_HELPER
                  .replace('ident["platform"] != "linux"', 'False')
                  .replace('os.path.realpath(pwd.getpwuid(os.geteuid()).pw_dir)', repr(home))
                  .replace('"/usr/bin/systemctl"', repr(str(fake))))

        class WireRunner(test_ssh_stage.LocalHelperRunner):
            def __init__(self):
                super().__init__()
                self.destination = user + "@forge.internal"
                self.port = 22
                self.corrupt_observation = False
            def call(self, operation, arguments, input_bytes=b""):
                if operation not in ("linux_lifecycle", "observe_installed", "owned_lifecycle"):
                    return super().call(operation, arguments, input_bytes)
                self.calls.append((operation, json.loads(json.dumps(arguments)), len(input_bytes)))
                if operation == "observe_installed" and self.corrupt_observation:
                    import base64
                    payload = json.loads(input_bytes)
                    payload["linux_services.py"] = base64.b64encode(b"tampered").decode("ascii")
                    input_bytes = json.dumps(payload).encode("ascii")
                command = shlex.split(ssh_stage.SSHRunner(
                    self.destination, port=22).remote_command(operation, arguments))
                command[0] = sys.executable
                command[4] = (command[4]
                    .replace('sys.platform != "linux"', 'False')
                    .replace('str(Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve())', repr(home))
                    .replace('probe.bind(("127.0.0.1", port))', 'probe.bind(("127.0.0.1", 0))')
                    .replace('credential_check=credential_check', 'credential_check=(lambda reference: True)')
                    .replace('linux.Systemctl(command=("/usr/bin/systemctl",))',
                             'linux.Systemctl(command=(' + repr(str(fake)) + ',))'))
                done = subprocess.run(command, input=input_bytes, capture_output=True,
                                      timeout=30, check=False)
                response = json.loads(done.stdout)
                if done.returncode == 0 and response.get("ok") is True:
                    return response["result"]
                raise ssh_stage.StageError(response.get("code", "remote_error"),
                                           response.get("message", "failed"))
        runner = WireRunner()
        runtime = {"kind": "linux_services", "home": home, "stage": str(fixture.stage),
                   "placement": plan,
                   "ssh": {"runner": runner, "destination": runner.destination,
                           "port": 22, "expected_hostname": hostname, "remote_root": str(remote)}}
        with patch.object(ssh_stage, "REMOTE_HELPER", helper):
            lifecycle = remote_linux_runtime.make_lifecycle(runtime)
            self.assertTrue(lifecycle.requires_bundle)
            before = lifecycle("preview", snapshot=snapshot)
            self.assertFalse(before["blocked"])
            self.assertEqual(snapshot["unit_ports"]["opencode-stack-litellm.service"], 54412)
            port_calls = [args for op, args, _ in runner.calls
                          if op == "observe_installed" and args.get("read_only_operation") == "check_ports"]
            self.assertEqual(port_calls[-1]["stage_snapshot"]["unit_ports"]["opencode-stack-litellm.service"], 54412)
            self.assertFalse(remote.exists())

            # The pinned backup channel works before staging and does not
            # send any owned file contents back over the SSH wire.
            config = fixture.home / ".config/opencode/opencode.json"
            marker = fixture.home / ".config/opencode/.opencode-stack-migration.json"
            config.parent.mkdir(parents=True, mode=0o700)
            config.write_bytes(b"synthetic prior config")
            marker.write_bytes(b"synthetic prior marker")
            config.chmod(0o600)
            marker.chmod(0o600)
            paths = sorted(str(path.relative_to(fixture.home)) for path in (config, marker))
            request = {"backup": "a" * 64, "paths": paths}
            saved = lifecycle("backup_owned", snapshot=snapshot, owned=request)
            self.assertNotIn("synthetic prior", json.dumps(saved))
            self.assertEqual(set(saved["paths"]), set(paths))
            private = fixture.home / ".opencode-stack-upgrade-rollback-backups" / request["backup"]
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            self.assertEqual((private / "manifest.json").stat().st_mode & 0o777, 0o600)
            self.assertFalse(remote.exists())
            self.assertEqual(lifecycle("backup_owned", snapshot=snapshot, owned=request), saved)
            config.write_bytes(b"installed replacement")
            marker.write_bytes(b"installed marker")
            applied_owned = lifecycle("observe_owned", snapshot=snapshot, owned=request)
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("backup_owned", snapshot=snapshot, owned=request)
            marker.write_bytes(b"later operator edit")
            rollback_request = {**request, "receipt": saved["receipt"]}
            fresh_rollback = remote_linux_runtime.make_lifecycle(runtime)
            with self.assertRaises(ssh_stage.StageError):
                fresh_rollback("restore_owned", snapshot=snapshot,
                               owned={**rollback_request, "receipt": "0" * 64,
                                      "expected": applied_owned["paths"]})
            self.assertEqual(config.read_bytes(), b"installed replacement")
            restored_owned = fresh_rollback("restore_owned", snapshot=snapshot,
                                            owned={**rollback_request,
                                                   "expected": applied_owned["paths"]})
            self.assertEqual(restored_owned["preserved"], [paths[0]])
            self.assertEqual(config.read_bytes(), b"synthetic prior config")
            self.assertEqual(marker.read_bytes(), b"later operator edit")
            with self.assertRaises(ssh_stage.StageError):
                fresh_rollback("verify_owned", snapshot=snapshot, owned=rollback_request)
            self.assertEqual(fresh_rollback("verify_owned", snapshot=snapshot,
                                           owned={**rollback_request, **restored_owned}),
                             {"verified": True})
            with self.assertRaises(ssh_stage.StageError):
                fresh_rollback("backup_owned", snapshot=snapshot,
                               owned={"backup": "b" * 64, "paths": [".ssh/authorized_keys"]})
            (config.parent / "copy").hardlink_to(config)
            with self.assertRaises(ssh_stage.StageError):
                fresh_rollback("backup_owned", snapshot=snapshot,
                               owned={**request, "backup": "b" * 64})
            (config.parent / "copy").unlink()
            config.unlink()
            marker.unlink()
            config.parent.rmdir()

            (state_dir / "override").touch()
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("preview", snapshot=snapshot)
            (state_dir / "override").unlink()
            files = sorted(snapshot["ssh_stage_files"])
            preview = ssh_stage.preview(test_ssh_stage.split_plan(), fixture.home,
                destination=runner.destination, source=fixture.root, approved_files=files,
                remote_root=str(remote), runner=runner, release_revision=revision)
            self.assertFalse(preview["blocked"], preview)
            staged = ssh_stage.apply(test_ssh_stage.split_plan(), fixture.home,
                expected_preview_digest=preview["preview_digest"], destination=runner.destination,
                source=fixture.root, approved_files=files, remote_root=str(remote),
                runner=runner, release_revision=revision)
            self.assertEqual(staged["status"], "staged")
            calls_file = state_dir / "calls"
            calls_before = calls_file.read_bytes()
            approved_launcher = launcher.read_bytes()
            launcher.write_bytes(approved_launcher + b"\n# tampered")
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("activate", snapshot=snapshot, release_revision=revision)
            self.assertEqual(calls_file.read_bytes(), calls_before)
            launcher.write_bytes(approved_launcher)
            staged_revision = staged["result"]["revision"]
            code_path = remote / "releases" / staged_revision / "lifecycle" / "linux_services.py"
            original_code = code_path.read_bytes()
            code_path.write_bytes(original_code + b"\n# tampered")
            with self.assertRaises(ssh_stage.StageError):
                lifecycle("activate", snapshot=snapshot, release_revision=revision)
            self.assertEqual(calls_file.read_bytes(), calls_before)
            code_path.write_bytes(original_code)
            wrong_runtime = dict(runtime, ssh={**runtime["ssh"], "expected_hostname": "wrong-host"})
            with self.assertRaises(ssh_stage.StageError):
                remote_linux_runtime.make_lifecycle(wrong_runtime)(
                    "activate", snapshot=snapshot, release_revision=revision)
            self.assertEqual(calls_file.read_bytes(), calls_before)
            applied = lifecycle("activate", snapshot=snapshot, release_revision=revision)
            self.assertFalse(applied["blocked"], applied)
            observed = lifecycle("observe", snapshot=snapshot)
            self.assertTrue(observed["linux"]["active"], observed)
            future = dict(snapshot, release_revision="b" * 40)
            future_revision = ssh_stage.payload_revision(future["ssh_stage_files"], future["release_revision"])
            self.assertFalse((remote / "releases" / future_revision).exists())
            writes_before = {p.name: p.read_bytes() for p in state_dir.iterdir() if p.name != "calls"}
            fresh = remote_linux_runtime.make_lifecycle(runtime)
            installed = fresh("observe", snapshot=future)
            self.assertTrue(installed["linux"]["active"])
            upgraded_preview = fresh("preview", snapshot=future, upgrade=True,
                                     release_revision=future["release_revision"])
            self.assertFalse(upgraded_preview["blocked"])
            self.assertFalse((remote / "releases" / future_revision).exists())
            self.assertEqual(writes_before, {p.name: p.read_bytes() for p in state_dir.iterdir() if p.name != "calls"})
            source_code = fixture.root / "lifecycle" / "linux_services.py"
            source_original = source_code.read_bytes()
            calls_before = (state_dir / "calls").read_bytes()
            source_code.write_bytes(source_original + b"\n# changed")
            with self.assertRaises(ValueError):
                fresh("observe", snapshot=future)
            self.assertEqual((state_dir / "calls").read_bytes(), calls_before)
            source_code.write_bytes(source_original)
            runner.corrupt_observation = True
            calls_before = (state_dir / "calls").read_bytes()
            with self.assertRaises(ssh_stage.StageError):
                fresh("observe", snapshot=future)
            self.assertEqual((state_dir / "calls").read_bytes(), calls_before)
            runner.corrupt_observation = False
            wrong = dict(runtime, ssh={**runtime["ssh"], "expected_hostname": "wrong-host"})
            calls_before = (state_dir / "calls").read_bytes()
            with self.assertRaises(ssh_stage.StageError):
                remote_linux_runtime.make_lifecycle(wrong)("observe", snapshot=future)
            self.assertEqual((state_dir / "calls").read_bytes(), calls_before)

            self.assertTrue(all(item is not None for item in observed["files"].values()))
            restored = lifecycle("restore", snapshot={"linux": {"managed": None}})
            self.assertFalse(restored["blocked"], restored)
            self.assertFalse(lifecycle("observe", snapshot=snapshot)["linux"]["active"])


if __name__ == "__main__":
    unittest.main()
