"""Host-bound, fail-closed SSH Linux lifecycle boundary.

The unstaged baseline is read-only and fail-closed. Mutations require the
fixed lifecycle bundle and unit files bound to an approved staged manifest.
"""
import os
import re

import ssh_stage
from managed_jobs import OWNED_OPERATIONS


def make_lifecycle(runtime):
    if not isinstance(runtime, dict) or runtime.get("kind") != "linux_services":
        raise ValueError("remote lifecycle requires a Linux runtime")
    config = runtime.get("ssh")
    if not isinstance(config, dict):
        raise ValueError("remote lifecycle requires explicit SSH binding")
    runner = config.get("runner")
    destination = ssh_stage._validate_destination(config.get("destination"))
    port = config.get("port") or 22
    expected_hostname = config.get("expected_hostname")
    home = str(runtime.get("home", ""))
    if destination.count("@") != 1:
        raise ValueError("SSH destination must explicitly name the remote user")
    expected_user = destination.split("@", 1)[0]
    if (not callable(getattr(runner, "call", None))
            or getattr(runner, "destination", None) != destination
            or type(port) is not int or not 1 <= port <= 65535
            or (getattr(runner, "port", None) or 22) != port):
        raise ValueError("remote lifecycle runner is not bound to host and port")
    if (not isinstance(expected_hostname, str) or not expected_hostname
            or not isinstance(expected_user, str)
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", expected_user)
            or not isinstance(home, str) or not home.startswith("/")
            or os.path.normpath(home) != home):
        raise ValueError("remote lifecycle identity is invalid")

    pinned_snapshot = None
    from pathlib import Path
    stage = runtime.get("stage")
    if not isinstance(stage, (str, Path)) or not Path(stage).is_absolute() or ".." in Path(stage).parts:
        raise ValueError("remote lifecycle requires an absolute stage")
    stage = Path(stage)
    stage_name = stage.name
    remote_root = config.get("remote_root")
    plan = runtime.get("placement")
    if (not isinstance(stage_name, str) or not stage_name or "/" in stage_name
            or not isinstance(plan, dict)):
        raise ValueError("remote lifecycle requires explicit stage and placement")
    ssh_stage._validate_remote_root(remote_root)
    if "system_service" in config:
        return _system_lifecycle(config["system_service"], runner, destination, port,
                                 expected_hostname, expected_user)

    def lifecycle(operation, *, snapshot=None, file_paths=(), upgrade=False,
                  release_revision=None, allow_plan_change=False, owned=None):
        import hashlib
        import json
        nonlocal pinned_snapshot
        if operation not in {"observe", "preview", "activate", "recover", "restore", *OWNED_OPERATIONS}:
            raise ValueError("unsupported remote lifecycle operation")
        if isinstance(snapshot, dict) and "lifecycle_files" in snapshot:
            metadata = snapshot.get("lifecycle_files")
            files = snapshot.get("ssh_stage_files")
            expected = {"lifecycle/" + name for name in BUNDLE_FILES}
            if (not isinstance(metadata, dict) or set(metadata) != expected
                    or not isinstance(files, dict)
                    or any(files.get(path) != value for path, value in metadata.items())):
                raise ValueError("invalid pinned lifecycle manifest")
            pinned_snapshot = json.loads(json.dumps(snapshot))
        paths = ([".config/systemd/user/" + name for name in sorted(snapshot["linux_units"])]
                 if isinstance(snapshot, dict) and "linux_units" in snapshot else sorted(file_paths))
        if operation in ("observe", "preview", *OWNED_OPERATIONS) and pinned_snapshot is not None:
            import base64
            metadata = pinned_snapshot["lifecycle_files"]
            names = sorted(metadata)
            payload = ssh_stage._build_payload(stage.parent, names)
            if payload["files"] != metadata:
                raise ValueError("local lifecycle bundle differs from pinned manifest")
            hashes = {path.removeprefix("lifecycle/"): spec["sha256"]
                      for path, spec in metadata.items()}
            pin = hashlib.sha256(json.dumps(hashes, sort_keys=True,
                                           separators=(",", ":")).encode("ascii")).hexdigest()
            encoded = {path.removeprefix("lifecycle/"): base64.b64encode(data).decode("ascii")
                       for path, data in payload["data"].items()}
            request = {"expected_hostname": expected_hostname, "expected_user": expected_user,
                       "home": home, "stage_snapshot": pinned_snapshot, "bundle_digest": pin,
                       "file_paths": paths, "plan": plan}
            input_bytes = json.dumps(encoded, sort_keys=True).encode("ascii")
            if operation in OWNED_OPERATIONS:
                request.update(owned_operation=operation, owned=owned)
                return runner.call("owned_lifecycle", request, input_bytes)
            result = runner.call("observe_installed", request, input_bytes)
            if (not isinstance(result, dict) or set(result) != {"linux", "files"}
                    or not isinstance(result["linux"], dict)
                    or not isinstance(result["files"], dict) or set(result["files"]) != set(paths)):
                raise ValueError("invalid remote installed observation")
            if operation == "observe":
                return result
            if result["linux"].get("blocked") or (upgrade and not result["linux"].get("healthy")):
                raise ValueError("remote installed baseline is not healthy")
            request["read_only_operation"] = "check_ports"
            ports = runner.call("observe_installed", request,
                                json.dumps(encoded, sort_keys=True).encode("ascii"))
            expected_ports = sorted(set(pinned_snapshot["unit_ports"].values()))
            if (not isinstance(ports, dict) or ports.get("ports") != expected_ports
                    or ports.get("status") not in ("available", "blocked")):
                raise ValueError("remote port preflight failed")
            if ports["status"] == "blocked":
                port = ports.get("unavailable")
                if type(port) is not int or port not in pinned_snapshot["unit_ports"].values():
                    raise ValueError("remote port preflight failed")
                raise ValueError(f"Forge loopback port {port} is occupied or unavailable")
            return {"status": "not-staged", "blocked": False, "applied": False,
                    "message": "Remote activation requires verified staging."}
        if operation in ("preview", *OWNED_OPERATIONS):
            raise ValueError("operation requires a pinned lifecycle snapshot")
        if pinned_snapshot is not None:
            metadata = pinned_snapshot["lifecycle_files"]
            hashes = {path.removeprefix("lifecycle/"): spec["sha256"]
                      for path, spec in metadata.items()}
            pin = hashlib.sha256(json.dumps(hashes, sort_keys=True,
                                           separators=(",", ":")).encode("ascii")).hexdigest()
            revision = pinned_snapshot.get("release_revision")
            if not revision:
                raise ValueError("pinned release revision is required")
            files = pinned_snapshot["ssh_stage_files"]
            request = {
                "root": remote_root, "files": files,
                "revision": ssh_stage.payload_revision(files, revision),
                "release_revision": revision, "expected_hostname": expected_hostname,
                "expected_user": expected_user, "home": home, "stage_name": stage_name,
                "stage_snapshot": pinned_snapshot, "bundle_digest": pin,
                "operation": operation, "operation_snapshot": snapshot,
                "file_paths": paths, "upgrade": upgrade,
                "allow_plan_change": allow_plan_change, "plan": plan,
            }
            try:
                return runner.call("linux_lifecycle", request)
            except ssh_stage.StageError as exc:
                if operation != "observe" or exc.code != "release_mismatch":
                    raise
        if operation != "observe":
            raise ValueError("remote lifecycle requires verified staged bundle")
        result = runner.call("observe_absent_baseline", {
            "expected_hostname": expected_hostname, "expected_user": expected_user,
            "home": home, "file_paths": paths,
        })
        if (not isinstance(result, dict) or result.get("hostname") != expected_hostname
                or result.get("user") != expected_user or result.get("home") != home
                or result.get("linux") != {
                    "status": "absent", "blocked": False, "conflict_codes": [],
                    "active": False, "healthy": False, "managed": None, "units": {}}
                or result.get("files") != {path: None for path in paths}):
            raise ValueError("remote baseline response is invalid")
        return {"linux": result["linux"], "files": result["files"]}

    lifecycle.ssh_destination = destination
    lifecycle.effective_port = port
    lifecycle.ssh_runner = runner
    lifecycle.expected_hostname = expected_hostname
    lifecycle.requires_bundle = True
    lifecycle.supports_owned_rollback = True
    return lifecycle

def _system_lifecycle(unit, runner, destination, port, hostname, account):
    """Use the fixed, installed root helper. Only approval metadata crosses SSH."""
    import forge_system_service as forge

    if unit != forge.UNIT:
        raise ValueError("unsupported Forge system service")
    approval_id = None

    def lifecycle(operation, *, snapshot=None, file_paths=(), upgrade=False,
                  release_revision=None, allow_plan_change=False, owned=None):
        nonlocal approval_id
        if snapshot is not None and "system_service" in snapshot:
            approval = forge.validate_approval(snapshot["system_service"])
            if approval["hostname"] != hostname or approval["account"] != account:
                raise ValueError("Forge release approval differs from SSH identity")
            current = forge.digest(approval)
            if approval_id is not None and approval_id != current:
                raise ValueError("cannot rebind a Forge system lifecycle to another release")
            approval_id = current
        if operation not in forge.OPERATIONS or approval_id is None:
            raise ValueError("Forge system lifecycle requires a pinned approval and operation")
        request = {"operation": operation, "approval": approval_id}
        if operation in ("check_owned", "restore_owned", "verify_owned"):
            request["receipt"] = owned["receipt"]
        return runner.call("forge_system_release", {}, forge.encode(request))

    lifecycle.ssh_destination = destination
    lifecycle.effective_port = port
    lifecycle.ssh_runner = runner
    lifecycle.expected_hostname = hostname
    lifecycle.supports_owned_rollback = True
    return lifecycle


# The independently pinned digest covers exactly this fixed dependency closure.
BUNDLE_MODULES = ("install_inventory", "managed_jobs", "service_lifecycle",
                  "preview_install", "install_plan", "linux_services")
BUNDLE_FILES = tuple(name + ".py" for name in BUNDLE_MODULES) + ("run-service.sh",)


def build_bundle(gateway_dir):
    """Snapshot the fixed approved module set without following symlinks."""
    import hashlib
    import json
    from pathlib import Path
    root = Path(gateway_dir)
    if not root.is_absolute():
        raise ValueError("bundle source must be absolute")
    names = list(BUNDLE_FILES)
    payload = ssh_stage._build_payload(root, names)
    files = {name: bytes(payload["data"][name]) for name in names}
    hashes = {name: hashlib.sha256(files[name]).hexdigest() for name in names}
    pin = hashlib.sha256(json.dumps(hashes, sort_keys=True,
                                   separators=(",", ":")).encode("ascii")).hexdigest()
    return {"files": files, "hashes": hashes, "digest": pin}


def verify_bundle(files, expected_digest):
    """Verify an independently supplied trusted digest before loading code."""
    import hashlib
    import hmac
    import json
    names = set(BUNDLE_FILES)
    if (not isinstance(files, dict) or set(files) != names
            or not isinstance(expected_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)):
        raise ValueError("invalid lifecycle bundle")
    if any(type(data) is not bytes or not data or len(data) > 1_000_000
           for data in files.values()):
        raise ValueError("invalid lifecycle bundle content")
    frozen = {name: bytes(data) for name, data in files.items()}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in frozen.items()}
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True,
                                       separators=(",", ":")).encode("ascii")).hexdigest()
    if not hmac.compare_digest(digest, expected_digest):
        raise ValueError("lifecycle bundle digest mismatch")
    return frozen


def execute_verified_bundle(*, files, expected_digest, expected_hostname, expected_user,
                            home, operation, plan, stage=None, snapshot=None,
                            file_paths=(), upgrade=False, release_revision=None,
                            allow_plan_change=False, manager=None,
                            credential_check=None, owned=None):
    """Run fixed lifecycle operations in a dedicated verified remote process."""
    import hashlib
    import pwd
    import socket
    import stat
    import sys
    import threading
    import types
    from contextlib import ExitStack
    from pathlib import Path

    if operation not in {"observe", "check_ports", "preview", "activate", "recover", "restore",
                         *OWNED_OPERATIONS}:
        raise ValueError("unsupported lifecycle operation")
    if (sys.platform != "linux" or os.getuid() != os.geteuid()
            or socket.gethostname() != expected_hostname
            or pwd.getpwuid(os.geteuid()).pw_name != expected_user
            or str(Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve()) != str(home)):
        raise ValueError("remote host identity mismatch")
    home = Path(home)
    if threading.active_count() != 1:
        raise ValueError("lifecycle bundle requires an isolated process")
    frozen = verify_bundle(files, expected_digest)
    old = {name: sys.modules.get(name) for name in BUNDLE_MODULES}
    modules = {}
    try:
        for name in BUNDLE_MODULES:
            module = types.ModuleType(name)
            module.__file__ = "<verified-lifecycle>/" + name + ".py"
            sys.modules[name] = module
            exec(compile(frozen[name + ".py"], module.__file__, "exec"), module.__dict__)
            modules[name] = module
        linux = modules["linux_services"]
        managed = modules["managed_jobs"]
        if operation in OWNED_OPERATIONS:
            return managed.linux_owned_rollback(home, operation, owned)
        manager = manager if manager is not None else linux.Systemctl(command=("/usr/bin/systemctl",))
        def check_ports():
            fixed = {"opencode-stack-storage.service": 4414,
                     "opencode-stack-litellm.service": None,
                     "opencode-stack-classification.service": 4413}
            units = snapshot.get("linux_units") if isinstance(snapshot, dict) else None
            actual = snapshot.get("unit_ports") if isinstance(snapshot, dict) else None
            if (not isinstance(units, dict) or not units or not set(units) <= set(fixed)
                    or not isinstance(actual, dict) or set(actual) != set(units)
                    or len(set(actual.values())) != len(actual)
                    or any(type(port) is not int or not 1 <= port <= 65535
                           or (fixed[name] is not None and fixed[name] != port)
                           for name, port in actual.items())):
                raise ValueError("invalid pinned unit ports for preflight")
            ports = sorted(set(actual.values()))
            for port in ports:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                        probe.bind(("127.0.0.1", port))
                except OSError:
                    return {"status": "blocked", "ports": ports, "unavailable": port}
            return {"status": "available", "ports": ports}
        if operation == "check_ports":
            return check_ports()
        if operation in {"preview", "activate"}:
            if not isinstance(snapshot, dict) or not isinstance(stage, str):
                raise ValueError("verified stage snapshot required")
            with ExitStack() as stack:
                payloads, _ = linux._read_stage(stack, Path(stage),
                                                snapshot["plan_digest"], release_revision)
                parent = managed.absolute_directory(stack, Path(stage).parent)
                raw = managed.private_file(parent, Path(stage).name + ".ownership.json",
                                           linux.RECORD_LIMIT)
            if (hashlib.sha256(raw).hexdigest() != snapshot["manifest_sha256"]
                    or {name: hashlib.sha256(data).hexdigest()
                        for name, data in payloads.items()} != snapshot["linux_units"]):
                raise ValueError("staged lifecycle snapshot changed")
            if ({name: linux.unit_listen_port(name, data) for name, data in payloads.items()} != snapshot["unit_ports"]
                    or {name: linux.unit_launcher_path(data) for name, data in payloads.items()} != snapshot["unit_launchers"]):
                raise ValueError("staged unit launch settings differ from pinned snapshot")
            ports = check_ports()
            if ports["status"] == "blocked":
                raise ValueError(f"required shipped loopback port is unavailable: {ports['unavailable']}")
            return linux.activate(plan, home, Path(stage), manager=manager,
                                  credential_check=credential_check,
                                  apply=operation == "activate", upgrade=upgrade,
                                  release_revision=release_revision,
                                  expected_stage_units=snapshot["linux_units"])
        if operation == "recover":
            return linux.recover(plan, home, manager=manager, apply=True,
                                 credential_check=credential_check,
                                 allow_upgrade=allow_plan_change)
        if operation == "restore":
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("linux"), dict):
                raise ValueError("verified prior observation required")
            action = linux.restore_previous if snapshot["linux"].get("managed") is not None else linux.uninstall
            return action(plan, home, manager=manager, apply=True,
                          credential_check=credential_check)
        report = linux.status(plan, home, manager=manager, credential_check=credential_check,
                              allow_upgrade=True)
        units = {unit["name"]: {"manager_state": unit["manager_state"],
                               "owned": bool(unit["owned"])} for unit in report.get("units", [])}
        paths = ([".config/systemd/user/" + name for name in sorted(snapshot["linux_units"])]
                 if snapshot is not None else sorted(file_paths))
        output = {}
        for path in paths:
            prefix = ".config/systemd/user/"
            if not isinstance(path, str) or not path.startswith(prefix) or path[len(prefix):] not in linux.UNIT_BY_NAME:
                raise ValueError("unsupported observation path")
            with ExitStack() as stack:
                parent = managed.absolute_directory(stack, home)
                for part in (".config", "systemd", "user"):
                    parent = managed.directory(stack, parent, part, optional=True)
                    if parent is None:
                        break
                item = None if parent is None else managed.file_at(
                    parent, path[len(prefix):], linux.UNIT_LIMIT, optional=True)
                output[path] = (None if item is None else {
                    "sha256": hashlib.sha256(item[1]).hexdigest(),
                    "mode": stat.S_IMODE(item[0].st_mode)})
        return {"linux": {"status": report["status"], "blocked": bool(report["blocked"]),
                          "conflict_codes": sorted(report["conflict_codes"]),
                          "active": bool(report["active"]), "healthy": bool(report["healthy"]),
                          "managed": report["managed"], "units": units}, "files": output}
    finally:
        for name, previous in old.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
