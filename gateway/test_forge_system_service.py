"""Fixtures for the fixed Forge system service protocol and its root-local snapshots."""
import os
import stat
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import forge_system_service as forge
import ssh_stage


class ForgeFixture:
    hostname = "forge"
    account = "deploy"
    destination = "deploy@forge.internal"
    port = 2242
    previous_revision = "1" * 40
    release_revision = "2" * 40

    def __init__(self, root):
        self.root = root
        self.live = root / "subscription-v1"
        self.store = root / "store"
        self.previous = {name: ("previous " + name).encode() for name in forge.OWNED}
        self.desired = {name: ("candidate " + name).encode() for name in forge.OWNED}
        self.policy = "a" * 64
        self.online = True
        self.running = True
        self.restarts = 0
        self.fail_restart = False
        self.operations = []
        self.approval = {
            "version": 1, "unit": forge.UNIT, "hostname": self.hostname,
            "account": self.account, "previous_revision": self.previous_revision,
            "release_revision": self.release_revision, "policy": self.policy,
            "previous": forge.file_hashes(self.previous), "desired": forge.file_hashes(self.desired),
        }
        self.approval_id = forge.digest(self.approval)
        self.approval_dir = self.store / "approvals" / self.approval_id
        for directory in (root, self.live, self.store, self.store / "approvals",
                          self.approval_dir, self.store / "backups"):
            directory.mkdir(mode=0o700)
        for name, raw in self.previous.items():
            path = self.live / name
            path.write_bytes(raw)
            path.chmod(0o644)
        self.approval_file = self.approval_dir / "approval.json"
        for name, raw in {"approval.json": forge.encode(self.approval), **self.desired}.items():
            path = self.approval_dir / name
            path.write_bytes(raw)
            path.chmod(0o600)

    def restart(self):
        self.restarts += 1
        self.running = not self.fail_restart
        if self.fail_restart:
            self.fail_restart = False
            raise forge.ServiceError("Synthetic Forge restart failed.")

    def proc(self, operation, **extra):
        return forge.transact({"operation": operation, "approval": self.approval_id, **extra},
                              store=self.store, live=self.live, uid=os.geteuid(),
                              hostname=self.hostname, account=self.account,
                              policy_probe=lambda: (self.policy, self.running, str(self.restarts)),
                              restart=self.restart)

    def call(self, operation, arguments, input_bytes):
        if operation != "forge_system_release" or arguments:
            raise AssertionError("unexpected command to Forge")
        if not self.online:
            raise ssh_stage.StageError("ssh_unreachable", "Synthetic Forge disconnect.")
        request = forge.load(input_bytes)
        if request["approval"] != self.approval_id:
            raise AssertionError("unexpected Forge approval")
        self.operations.append(request["operation"])
        try:
            return self.proc(request.pop("operation"), **{k: v for k, v in request.items() if k != "approval"})
        except (forge.ServiceError, OSError) as exc:
            raise ssh_stage.StageError("forge_release_refused", str(exc)) from exc

    def contents(self):
        return {name: (self.live / name).read_bytes() for name in forge.OWNED}


class ForgeSystemServiceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.forge = ForgeFixture(Path(root.name).resolve() / "forge")

    def test_read_only_policy_and_failed_restart_recover_from_local_backup(self):
        forge_host = self.forge
        unrelated = forge_host.live / "operator.conf"
        unrelated.write_bytes(b"operator config")
        self.assertFalse(forge_host.proc("preview")["applied"])
        self.assertFalse(list((forge_host.store / "backups").iterdir()))
        backup = forge_host.proc("backup_owned")
        self.assertNotIn("previous active.json", str(backup))
        forge_host.fail_restart = True
        with self.assertRaisesRegex(forge.ServiceError, "Synthetic Forge restart failed"):
            forge_host.proc("activate")
        self.assertEqual(forge_host.contents(), forge_host.desired)
        observe = forge_host.proc("observe")
        self.assertFalse(observe["linux"]["healthy"])
        self.assertEqual(observe["linux"]["managed"]["pending"], ["desired"])
        self.assertTrue(forge_host.proc("restore")["applied"])
        self.assertEqual(forge_host.contents(), forge_host.previous)
        self.assertEqual(unrelated.read_bytes(), b"operator config")
        self.assertEqual(forge_host.proc("verify_owned", receipt=backup["receipt"]), {"verified": True})
        self.assertFalse(forge_host.proc("restore")["applied"])
        self.assertEqual(forge_host.restarts, 2)
        self.assertEqual(sorted(path.name for path in (forge_host.store / "backups" / forge_host.approval_id).iterdir()),
                         ["active.json", "gateway.py", "receipt.json"])

    def test_refuses_policy_file_receipt_unit_account_path_and_ssh_command_drift(self):
        target = self.forge
        receipt = target.proc("backup_owned")["receipt"]
        with self.assertRaisesRegex(forge.ServiceError, "receipt differs"):
            target.proc("check_owned", receipt="0" * 64)
        target.policy = "b" * 64
        with self.assertRaisesRegex(forge.ServiceError, "policy differs"):
            target.proc("activate")
        target.policy = target.approval["policy"]
        target.account = "other"
        with self.assertRaisesRegex(forge.ServiceError, "identity differs"):
            target.proc("activate")
        target.account = target.approval["account"]
        for invalid in ({"unit": "sshd.service"}, {"launcher": "/bin/sh"},
                        {"desired": {**target.approval["desired"], "/etc/passwd": "0" * 64}}):
            with self.assertRaises(forge.ServiceError):
                forge.validate_approval({**target.approval, **invalid})
        with self.assertRaises(forge.ServiceError):
            target.proc("activate", path="/etc/passwd")
        runner = ssh_stage.SSHRunner(target.destination)
        self.assertEqual(runner.remote_command("forge_system_release", {}),
                         "/usr/bin/sudo -n -- /usr/local/libexec/opencode-forge-release")
        with self.assertRaises(ssh_stage.StageError):
            runner.remote_command("forge_system_release", {"command": "/bin/sh"})
        self.assertEqual(target.restarts, 0)
        target.proc("activate")
        (target.live / "gateway.py").write_bytes(b"newer operator edit")
        with self.assertRaisesRegex(forge.ServiceError, "files changed"):
            target.proc("restore")
        self.assertEqual((target.live / "gateway.py").read_bytes(), b"newer operator edit")
        self.assertEqual((target.live / "active.json").read_bytes(), target.desired["active.json"])
        self.assertEqual(target.restarts, 1)
        (target.live / "gateway.py").write_bytes(target.desired["gateway.py"])
        (target.store / "backups" / target.approval_id / "gateway.py").write_bytes(b"corrupt")
        with self.assertRaisesRegex(forge.ServiceError, "backup objects differ"):
            target.proc("check_owned", receipt=receipt)
        self.assertEqual(target.contents(), target.desired)

    def test_exact_effective_launcher_and_drop_ins_define_policy(self):
        properties = {
            "Id": forge.UNIT, "LoadState": "loaded", "FragmentPath": forge.FRAGMENT,
            "User": forge.ACCOUNT, "Group": forge.ACCOUNT, "WorkingDirectory": str(forge.ROOT),
            "DynamicUser": "yes", "Type": "simple", "NeedDaemonReload": "no",
            "RootDirectory": "", "RootImage": "", "DropInPaths": " ".join(sorted(forge.DROP_INS)),
            "ExecStart": f"{{ path={forge.PYTHON_LINK} ; argv[]={forge.PYTHON_LINK} -IB "
                         f"{forge.LIVE / 'gateway.py'} ; ignore_errors=no ; pid=123 ; status=0/0 }}",
            "ActiveState": "active", "SubState": "running", "InvocationID": "1" * 32,
        }
        contents = {"80-auto.conf": b"fixture private drop-in"}

        def show(*_args):
            return "\n".join(f"{key}={value}" for key, value in properties.items())

        def read(_parent, name, _uid, **_options):
            return contents.get(name, b"fixture file"), 0o600 if name in contents else 0o644

        with mock.patch.object(forge, "systemctl", side_effect=show), \
             mock.patch.object(forge, "open_dir", return_value=41), \
             mock.patch.object(forge, "read_file", side_effect=read), \
             mock.patch.object(forge.os, "stat", return_value=SimpleNamespace(
                 st_mode=stat.S_IFLNK, st_uid=0, st_gid=0)), \
             mock.patch.object(forge.os, "readlink", return_value="../../python/bin/python3.12"):
            original, active, invocation = forge.inspect_policy()
            self.assertTrue(active)
            self.assertEqual(invocation, "1" * 32)
            contents["80-auto.conf"] = b"operator changed drop-in"
            self.assertNotEqual(forge.inspect_policy()[0], original)
            properties["DropInPaths"] += " /etc/systemd/system/unrelated.conf"
            with self.assertRaisesRegex(forge.ServiceError, "drop-ins differ"):
                forge.inspect_policy()
            properties["DropInPaths"] = " ".join(sorted(forge.DROP_INS))
            properties["ExecStart"] = properties["ExecStart"].replace(str(forge.LIVE), "/opt/unrelated")
            with self.assertRaisesRegex(forge.ServiceError, "launcher differs"):
                forge.inspect_policy()

    def test_partial_activation_resumes_from_observed_owned_files(self):
        target = self.forge
        target.proc("backup_owned")
        replace = forge.replace_file

        def interrupt(parent, name, raw, mode, **options):
            if name == "gateway.py" and options.get("retain_label"):
                raise OSError("Interrupted replacement")
            return replace(parent, name, raw, mode, **options)

        with mock.patch.object(forge, "replace_file", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "Interrupted"):
                target.proc("activate")
        self.assertEqual(target.contents(), {**target.previous, "active.json": target.desired["active.json"]})
        self.assertTrue(target.proc("recover")["applied"])
        self.assertEqual(target.contents(), target.desired)
        self.assertTrue(target.proc("observe")["linux"]["healthy"])


if __name__ == "__main__":
    unittest.main()
