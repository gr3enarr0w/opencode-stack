#!/usr/bin/env python3
"""Manually opted-in native hosted acceptance adapter for #163.

The adapter has two deliberately separate entry points:

* Manual driver mode runs the bundled safe hosted synthetic tasks through
  ``delivery_comparison_harness.run_comparison`` with
  ``hosted_coding_observation`` evidence. It refuses to run without
  ``--opt-in-live`` and reads the scoped gateway key only from
  ``OPENCODE_GATEWAY_KEY``.
* Runner protocol mode implements the harness ``--runner`` stdin/stdout
  contract for operator use with explicitly selected tasks. It independently
  refuses to run unless ``HOSTED_DELIVERY_OPT_IN=1`` is supplied.

Each arm receives a fresh disposable home, XDG directories and project copied
from the harness workspace. Installed development agents provide the direct
``stack-delivery`` profile or the orchestrated ``stack-orchestrator`` Auto
profile. No raw prompts, JSONL, stderr, session identifiers, temporary paths or
credentials appear in reports. Model-generated files are never imported,
compiled or executed; hosted synthetic acceptance checks use only bounded
``ast.parse`` semantic checks or trusted fixture equality.

Only isolated local-routing dispatch receipts and explicitly scoped per-arm
usage snapshots exported to ``HOSTED_DELIVERY_USAGE_DIR`` are collected. Each
snapshot is keyed by dispatch ID as ``<dispatch_id>.jsonl`` and reconciled with
``delivery_accounting.reconcile``. The shared gateway usage log is never read;
missing or incomplete snapshots leave classified tiers, token coverage and costs
unknown instead of being synthesized. Redacted trace outcomes are retained in
the manual report and malformed, shell-using, failed, pending or unknown traces
fail closed.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
for _entry in (str(HERE), str(GATEWAY)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from dataclasses import dataclass

import delegation_progress
import delivery_accounting
import delivery_comparison_harness as harness
import gsd_recovery
import install_development_agents
import verify_live_delivery


VERSION = 1
OPT_IN_FLAG = "--opt-in-live"
PROTOCOL_OPT_IN_ENV = "HOSTED_DELIVERY_OPT_IN"
USAGE_DIR_ENV = "HOSTED_DELIVERY_USAGE_DIR"
DEFAULT_TIMEOUT = 120
MAX_RECEIPT_ROWS = 1000
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_USAGE_ROWS = 1000
MAX_USAGE_BYTES = 1024 * 1024
MAX_PROTOCOL_BYTES = 128 * 1024
HOSTED_DEVELOPMENT_EXAMPLES = ("development/hosted-synthetic",)
SHELL_RULE = {"action": "shell", "resource": "*", "effect": "deny"}


class AdapterError(RuntimeError):
    """A fixed, non-secret adapter rejection code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RecoveryAction:
    """Fixed, redacted result of a reviewed handoff action."""

    status: str
    reason: str | None = None
    handoff: object | None = None
    pr: object | None = None
    approval: object | None = None
    gaps: tuple = ()


def _recovery_status(store, delivery_id, *, owner, authorized,
                     branch=None, head=None):
    return gsd_recovery.recovery_status(
        store, delivery_id, owner=owner, authorized=authorized,
        branch=branch, head=head,
    )


def recovery_handoff_status(store, delivery_id, *, owner, authorized,
                            branch=None, head=None):
    """Return the read-only durable recovery status for a reopened client."""
    try:
        return _recovery_status(
            store, delivery_id, owner=owner, authorized=authorized,
            branch=branch, head=head,
        )
    except KeyError:
        return {
            "delivery_id": None,
            "status": "blocked",
            "accepted": False,
            "read_only": True,
            "next_action": "delivery-unavailable",
            "publication_allowed": False,
            "publication_blocked_reason": "delivery_unavailable",
        }
    except gsd_recovery.RecoveryConflict as exc:
        return {
            "delivery_id": None,
            "status": "blocked",
            "accepted": False,
            "read_only": True,
            "next_action": "blocked",
            "publication_allowed": False,
            "publication_blocked_reason": "recovery-state-unavailable",
            "detail": str(exc),
        }


def revalidate_delivery(store, delivery_id, *, owner, authorized,
                        branch=None, head=None):
    """Revalidate durable work after restart and invalidate stale tasks."""
    return store.revalidate(
        delivery_id, owner=owner, authorized=authorized,
        branch=branch, head=head,
    )


def prepare_reviewed_handoff(store, delivery_id, *, owner, authorized,
                             title, branch=None, head=None,
                             changes=None, risks=None, links=None):
    """Prepare an accepted handoff only when recovery state is safe."""
    status = _recovery_status(
        store, delivery_id, owner=owner, authorized=authorized,
        branch=branch, head=head,
    )
    if (
        status["next_action"] == "revalidate-branch"
        or any(gap.name == "branch" for gap in status["gaps"])
    ):
        return RecoveryAction(
            "blocked", "branch-stale", gaps=tuple(status["gaps"]),
        )
    if not status["accepted"]:
        return RecoveryAction(
            "blocked", "delivery-not-accepted", gaps=tuple(status["gaps"]),
        )
    try:
        handoff = store.prepare_handoff(
            delivery_id, title=title, owner=owner, authorized=authorized,
            branch=branch, head=head, changes=changes, risks=risks,
            links=links,
        )
    except gsd_recovery.RecoveryConflict as exc:
        return RecoveryAction("blocked", "delivery-not-accepted")
    return RecoveryAction("prepared", None, handoff=handoff)


def publish_reviewed_handoff(store, delivery_id, *, owner, authorized,
                             broker, session_id, request_id, forge, remote,
                             base_branch="main", branch=None, head=None, base_oid=None,
                             expected_handoff_digest=None):
    """Publish only an accepted, prepared, non-stale handoff at most once."""
    status = _recovery_status(
        store, delivery_id, owner=owner, authorized=authorized,
        branch=branch, head=head,
    )
    if (
        status["next_action"] == "revalidate-branch"
        or any(gap.name == "branch" for gap in status["gaps"])
    ):
        return RecoveryAction(
            "blocked", "branch-stale", gaps=tuple(status["gaps"]),
        )
    if not status["handoff_prepared"]:
        return RecoveryAction("blocked", "handoff-not-prepared")
    if status["publication_allowed"] and status["publication_state"] in (
        None, "pending_approval",
    ):
        return store.publish_handoff(
            delivery_id, owner=owner, authorized=authorized, broker=broker,
            session_id=session_id, request_id=request_id, forge=forge,
            remote=remote, base_branch=base_branch, branch=branch, head=head, base_oid=base_oid,
            expected_handoff_digest=expected_handoff_digest,
        )
    # Replaying a terminal or in-flight effect must not call the publisher
    # callback again. Branch identity was checked above, so the store can
    # replay its durable state with an inert callback and fail closed.
    return store.publish_handoff(
        delivery_id, owner=owner, authorized=authorized, broker=broker,
        session_id=session_id, request_id=request_id,
        forge=None,
        remote=remote, base_branch=base_branch, branch=branch, head=head, base_oid=base_oid,
        expected_handoff_digest=expected_handoff_digest,
    )


def resume_reviewed_handoff(store, delivery_id, *, owner, authorized, title,
                            branch=None, head=None, changes=None, risks=None,
                            links=None, broker=None, session_id=None,
                            request_id=None, forge=None, remote=None,
                            base_branch="main", base_oid=None, expected_handoff_digest=None,
                            published_result=None):
    """Resume a durable reviewed handoff using explicit recovery inputs.

    Status is read first so stale work and missing publication inputs fail
    closed without mutation. Preparation and publication still require an
    accepted delivery and independent review through the existing guards.
    """
    status = recovery_handoff_status(
        store, delivery_id, owner=owner, authorized=authorized,
        branch=branch, head=head,
    )
    if status["next_action"] in ("delivery-unavailable", "blocked"):
        return RecoveryAction(
            "blocked", status["publication_blocked_reason"],
            gaps=tuple(status.get("gaps", ())),
        )
    if not status["handoff_prepared"]:
        return prepare_reviewed_handoff(
            store, delivery_id, owner=owner, authorized=authorized,
            title=title, branch=branch, head=head, changes=changes,
            risks=risks, links=links,
        )
    if (
        status["next_action"] == "revalidate-branch"
        or any(gap.name == "branch" for gap in status["gaps"])
    ):
        return RecoveryAction(
            "blocked", "branch-stale", gaps=tuple(status["gaps"]),
        )
    if not status["accepted"]:
        return RecoveryAction(
            "blocked", "delivery-not-accepted", gaps=tuple(status["gaps"]),
        )
    if published_result is not None:
        if status["publication_state"] not in ("publishing", "published"):
            return RecoveryAction(
                "blocked", "published-result-unexpected",
                gaps=tuple(status["gaps"]),
            )
        # Reconcile only at the existing durable effect boundary, keyed to the
        # externally verified PR result. Identical replays are idempotent and
        # conflicting results or stale branch/head state fail closed above.
        store.reconcile_effect(
            delivery_id, "handoff:publish", published_result,
            owner=owner, authorized=authorized,
            publication_target={"branch": branch, "head": head, "remote": remote,
                                "base": base_branch, "base_oid": base_oid},
        )
    if (
        broker is None or session_id is None or request_id is None
        or remote is None or (forge is None and status["publication_state"] not in ("publishing", "published", "denied"))
    ):
        return RecoveryAction(
            "blocked", "publication-inputs-required",
            gaps=tuple(status["gaps"]),
        )
    return publish_reviewed_handoff(
        store, delivery_id, owner=owner, authorized=authorized, broker=broker,
        session_id=session_id, request_id=request_id, forge=forge,
        remote=remote, base_branch=base_branch, branch=branch, head=head, base_oid=base_oid,
        expected_handoff_digest=expected_handoff_digest,
    )


def validate_opt_in(opt_in):
    if opt_in is not True:
        raise verify_live_delivery.OptInRequired()


def validate_timeout(timeout):
    if type(timeout) is not int or not 0 < timeout <= 3600:
        raise verify_live_delivery.LiveValidationError("invalid_timeout")
    return timeout


def validate_check_timeout(timeout):
    if (
        type(timeout) is not int
        or not 1 <= timeout <= harness.MAX_CHECK_TIMEOUT
    ):
        raise verify_live_delivery.LiveValidationError("invalid_check_timeout")
    return timeout


def validate_payload(payload):
    """Validate one harness runner-protocol request without echoing input."""
    expected = {
        "schema_version",
        "task_id",
        "scenario",
        "arm",
        "prompt",
        "starting_files",
    }
    if not isinstance(payload, dict) or set(payload) != expected:
        raise AdapterError("invalid_payload")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise AdapterError("invalid_payload")
    task_id = payload["task_id"]
    if (
        type(task_id) is not str
        or harness.SAFE_NAME.fullmatch(task_id) is None
    ):
        raise AdapterError("invalid_payload")
    if type(payload["scenario"]) is not str or payload["scenario"] not in harness.SCENARIOS:
        raise AdapterError("invalid_payload")
    if type(payload["arm"]) is not str or payload["arm"] not in harness.ARMS:
        raise AdapterError("invalid_payload")
    prompt = payload["prompt"]
    if (
        type(prompt) is not str
        or not prompt.strip()
        or len(prompt.encode("utf-8")) > harness.MAX_PROMPT_BYTES
        or "\x00" in prompt
    ):
        raise AdapterError("invalid_payload")
    names = payload["starting_files"]
    if (
        not isinstance(names, list)
        or not names
        or len(names) > harness.MAX_FILES
        or len(set(names)) != len(names)
    ):
        raise AdapterError("invalid_payload")
    for name in names:
        if type(name) is not str or not harness._valid_path(name):
            raise AdapterError("invalid_payload")
    return {
        "schema_version": 1,
        "task_id": task_id,
        "scenario": payload["scenario"],
        "arm": payload["arm"],
        "prompt": prompt,
        "starting_files": list(names),
    }


def _make_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def _write_private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)


def _read_starting_files(workspace, names):
    workspace = Path(workspace)
    if workspace.is_symlink() or not workspace.is_dir():
        raise harness.RunnerError("invalid_starting_files")
    result = {}
    for name in names:
        if not harness._valid_path(name):
            raise harness.RunnerError("invalid_starting_files")
        current = workspace
        try:
            for part in name.split("/"):
                current = current / part
                if current.is_symlink():
                    raise harness.RunnerError("invalid_starting_files")
            if not current.is_file():
                raise harness.RunnerError("invalid_starting_files")
            data = current.read_bytes()
        except harness.RunnerError:
            raise
        except OSError:
            raise harness.RunnerError("invalid_starting_files") from None
        if len(data) > harness.MAX_FILE_BYTES or b"\x00" in data:
            raise harness.RunnerError("invalid_starting_files")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise harness.RunnerError("invalid_starting_files") from None
        result[name] = data
    return result


def _write_project_files(project, files):
    for name, data in files.items():
        target = project / name
        current = project
        for part in name.split("/")[:-1]:
            current = current / part
            if current.is_symlink():
                raise harness.RunnerError("invalid_starting_files")
            current.mkdir(exist_ok=True)
        if target.is_symlink():
            raise harness.RunnerError("invalid_starting_files")
        target.write_bytes(data)


def _verify_client_config(config, endpoint, model):
    if not isinstance(config, dict) or config.get("model") != model:
        return False
    provider = config.get("providers", {}).get("local-gateway")
    if not isinstance(provider, dict):
        return False
    settings = provider.get("settings")
    if (
        not isinstance(settings, dict)
        or settings.get("apiKey") != "{env:" + verify_live_delivery.KEY_ENV + "}"
        or settings.get("baseURL") != endpoint
        or verify_live_delivery.KEY_ENV not in provider.get("env", [])
    ):
        return False
    return not verify_live_delivery._shell_grants(config)


def _verify_profile(project, arm, model, assignment):
    path = project / ".opencode/opencode.json"
    if path.is_symlink() or not path.is_file():
        return False, None
    try:
        raw = path.read_bytes()
        profile = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False, None
    if not isinstance(profile, dict) or verify_live_delivery._shell_grants(profile):
        return False, None
    agents = profile.get("agents")
    if not isinstance(agents, dict):
        return False, None
    developer_files = set(assignment["developer_files"])
    all_files = developer_files | set(assignment["test_files"])
    if arm == "direct":
        if profile.get("default_agent") != "stack-delivery":
            return False, None
        delivery = agents.get("stack-delivery")
        if not isinstance(delivery, dict) or delivery.get("mode") != "primary":
            return False, None
        rules = delivery.get("permissions")
        if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
            return False, None
        if not any(
            rule.get("action") == "*"
            and rule.get("resource") == "*"
            and rule.get("effect") == "deny"
            for rule in rules
        ):
            return False, None
        if any(
            rule.get("action") == "subagent" and rule.get("effect") != "deny"
            for rule in rules
        ):
            return False, None
        allowed = set()
        for rule in rules:
            effect = rule.get("effect")
            if effect == "deny":
                continue
            if effect != "allow":
                return False, None
            action, resource = rule.get("action"), rule.get("resource")
            if action == "read" and resource in all_files:
                allowed.add(("read", resource))
            elif action == "edit" and resource in developer_files:
                allowed.add(("edit", resource))
            else:
                return False, None
        for resource in all_files:
            if ("read", resource) not in allowed:
                return False, None
        for resource in developer_files:
            if ("edit", resource) not in allowed:
                return False, None
    else:
        if profile.get("default_agent") != "stack-orchestrator":
            return False, None
        orchestrator = agents.get("stack-orchestrator")
        if not isinstance(orchestrator, dict) or orchestrator.get("model") != model:
            return False, None
        rules = orchestrator.get("permissions")
        if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
            return False, None
        if any(
            rule.get("action") in ("edit", "write", "shell", "bash", "execute")
            and rule.get("effect") != "deny"
            for rule in rules
        ):
            return False, None
        developer = agents.get("stack-developer")
        if not isinstance(developer, dict):
            return False, None
        developer_rules = developer.get("permissions")
        if not isinstance(developer_rules, list) or not all(
            isinstance(rule, dict) for rule in developer_rules
        ):
            return False, None
        for rule in developer_rules:
            if rule.get("effect") == "allow" and rule.get("action") == "edit":
                if rule.get("resource") not in developer_files:
                    return False, None
    return True, raw


def _configure_arm(root, project, arm, endpoint, model, assignment):
    config_path = root / "config/opencode/opencode.json"
    config = verify_live_delivery._client_config(
        endpoint, model, [dict(SHELL_RULE)]
    )
    _write_private(config_path, (json.dumps(config, indent=2) + "\n").encode())
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        raise harness.RunnerError("unsafe_configuration") from None
    if not _verify_client_config(parsed, endpoint, model):
        raise harness.RunnerError("unsafe_configuration")
    alias = verify_live_delivery._model_alias(model)
    try:
        if arm == "direct":
            install_development_agents.install(
                project, dict(assignment), "install", direct=True,
                gateway_alias=alias,
            )
        else:
            install_development_agents.install(
                project, dict(assignment), "install", gateway_alias=alias,
            )
    except (OSError, TypeError, ValueError):
        raise harness.RunnerError("profile_install_failed") from None
    ok, profile_raw = _verify_profile(project, arm, model, assignment)
    if not ok or profile_raw is None:
        raise harness.RunnerError("unsafe_configuration")
    return config_path, profile_raw


def _assert_profile_unchanged(project, expected):
    path = project / ".opencode/opencode.json"
    try:
        if path.is_symlink() or not path.is_file():
            raise harness.RunnerError("unsafe_configuration")
        if path.read_bytes() != expected:
            raise harness.RunnerError("unsafe_configuration")
        entries = sorted(
            child.name for child in (project / ".opencode").iterdir()
        )
    except harness.RunnerError:
        raise
    except OSError:
        raise harness.RunnerError("unsafe_configuration") from None
    if entries != ["opencode.json"]:
        raise harness.RunnerError("unsafe_configuration")


def _collect_changes(project, starting):
    project = Path(project)
    found = {}
    try:
        for directory, dirs, files in os.walk(project, followlinks=False):
            base = Path(directory)
            for name in list(dirs) + list(files):
                path = base / name
                if path.is_symlink():
                    raise harness.RunnerError("invalid_changes")
            for name in files:
                path = base / name
                relative = path.relative_to(project).as_posix()
                if relative == ".opencode/opencode.json":
                    continue
                if relative.startswith(".opencode/"):
                    raise harness.RunnerError("unsafe_configuration")
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise harness.RunnerError("invalid_changes")
                if info.st_size > harness.MAX_FILE_BYTES:
                    raise harness.RunnerError("invalid_changes")
                found[relative] = path.read_bytes()
    except harness.RunnerError:
        raise
    except OSError:
        raise harness.RunnerError("invalid_changes") from None
    for name in starting:
        if name not in found:
            raise harness.RunnerError("unsupported_deletion")
    changes = {}
    for name, data in found.items():
        if name in starting and starting[name] == data:
            continue
        if not harness._valid_path(name):
            raise harness.RunnerError("invalid_changes")
        try:
            changes[name] = data.decode("utf-8")
        except UnicodeDecodeError:
            raise harness.RunnerError("invalid_changes") from None
    try:
        harness._file_map(changes, "invalid_changes", True)
    except harness.HarnessError:
        raise harness.RunnerError("invalid_changes") from None
    return changes


def _read_receipts(root):
    path = root / "state/opencode/routing/dispatches.jsonl"
    if path.is_symlink():
        raise harness.RunnerError("invalid_receipts")
    if not path.exists():
        return []
    if not path.is_file():
        raise harness.RunnerError("invalid_receipts")
    try:
        size = path.stat().st_size
        if size > MAX_RECEIPT_BYTES:
            raise harness.RunnerError("invalid_receipts")
        raw = path.read_bytes()
    except harness.RunnerError:
        raise
    except OSError:
        raise harness.RunnerError("invalid_receipts") from None
    rows = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        if len(rows) >= MAX_RECEIPT_ROWS:
            raise harness.RunnerError("invalid_receipts")
        try:
            row = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise harness.RunnerError("invalid_receipts") from None
        if not isinstance(row, dict):
            raise harness.RunnerError("invalid_receipts")
        rows.append(row)
    return rows


def _read_scoped_usage(root, receipts):
    directory = root / "usage"
    if directory.is_symlink():
        raise harness.RunnerError("invalid_usage")
    if not directory.exists():
        return []
    if not directory.is_dir():
        raise harness.RunnerError("invalid_usage")
    expected = {
        row.get("dispatch")
        for row in receipts
        if isinstance(row, dict) and delivery_accounting.valid_id(row.get("dispatch"))
    }
    rows = []
    total_bytes = 0
    try:
        entries = sorted(directory.iterdir(), key=lambda path: path.name)
    except OSError:
        raise harness.RunnerError("invalid_usage") from None
    for path in entries:
        if path.is_symlink() or not path.is_file() or not path.name.endswith(".jsonl"):
            raise harness.RunnerError("invalid_usage")
        dispatch = path.name[: -len(".jsonl")]
        if not delivery_accounting.valid_id(dispatch) or dispatch not in expected:
            raise harness.RunnerError("invalid_usage")
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise harness.RunnerError("invalid_usage")
            total_bytes += info.st_size
            if info.st_size > MAX_USAGE_BYTES or total_bytes > MAX_USAGE_BYTES:
                raise harness.RunnerError("invalid_usage")
            raw = path.read_bytes()
        except harness.RunnerError:
            raise
        except OSError:
            raise harness.RunnerError("invalid_usage") from None
        for line in raw.splitlines():
            if not line.strip():
                continue
            if len(rows) >= MAX_USAGE_ROWS:
                raise harness.RunnerError("invalid_usage")
            try:
                row = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise harness.RunnerError("invalid_usage") from None
            if not isinstance(row, dict) or row.get("dispatch") != dispatch:
                raise harness.RunnerError("invalid_usage")
            rows.append(row)
    return rows


def _usage_summary(accounting):
    return {
        "complete": accounting["complete"],
        "dispatches": accounting["dispatches"],
        "attempts": accounting["attempts"],
        "duplicates": accounting["duplicates"],
        "failed_dispatches": list(accounting["failed_dispatches"]),
        "missing_dispatches": list(accounting["missing_dispatches"]),
        "by_tier": dict(accounting["by_tier"]),
        "tiered_output": accounting["tiered_output"],
        "uncategorized_output": accounting["uncategorized_output"],
        "output_tokens": accounting["output_tokens"],
        "problems": dict(accounting["problems"]),
    }


def _trace_payload(summary):
    if summary is None:
        return None
    return {
        "redacted": summary["redacted"],
        "malformed": summary["malformed"],
        "delegation": dict(summary["delegation"]),
        "progress": dict(summary["progress"]),
    }


class HostedAutoRunner(harness.CommandRunner):
    """Run one harness arm through isolated native installed Auto profiles."""

    def __init__(self, binary, endpoint, model, key, *, timeout=DEFAULT_TIMEOUT, runner=None):
        self.binary = verify_live_delivery.resolve_binary(binary)
        self.endpoint = verify_live_delivery.validate_endpoint(endpoint)
        self.model = verify_live_delivery.validate_model(model)
        self._key = verify_live_delivery.validate_key(key)
        self.timeout = validate_timeout(timeout)
        self._runner = runner
        self.observations = []

    def __call__(self, request):
        payload = validate_payload({
            "schema_version": 1,
            "task_id": request.task_id,
            "scenario": request.scenario,
            "arm": request.arm,
            "prompt": request.prompt,
            "starting_files": sorted(request.starting_files),
        })
        return self.execute(payload, request.workspace)

    def _record(self, payload, *, outcome, error=None, trace=None, blocked=False, receipts=0,
                usage=0, accounting=None):
        self.observations.append({
            "task_id": payload["task_id"],
            "scenario": payload["scenario"],
            "arm": payload["arm"],
            "outcome": outcome,
            "error": error,
            "blocked": blocked,
            "receipt_count": receipts,
            "usage_count": usage,
            "usage_accounting": accounting,
            "trace": trace,
        })

    def execute(self, payload, workspace):
        payload = validate_payload(payload)
        recorded_before = len(self.observations)
        trace = None
        receipts = []
        status = None
        try:
            with tempfile.TemporaryDirectory(prefix="opencode-hosted-delivery-") as temporary:
                root = Path(temporary)
                _make_directory(root)
                for name in (
                    "home", "config/opencode", "data", "state", "cache",
                    "project", "tmp",
                ):
                    _make_directory(root / name)
                project = root / "project"
                starting = _read_starting_files(workspace, payload["starting_files"])
                try:
                    _write_project_files(project, starting)
                except OSError:
                    raise harness.RunnerError("setup_failed") from None
                assignment = {
                    "developer_files": sorted(starting),
                    "test_files": [],
                    "checks": [],
                }
                config_path, profile_raw = _configure_arm(
                    root, project, payload["arm"], self.endpoint, self.model,
                    assignment,
                )
                usage_dir = root / "usage"
                _make_directory(usage_dir)
                env = verify_live_delivery._environment(
                    root, config_path, self._key
                )
                env[USAGE_DIR_ENV] = str(usage_dir)
                command = [
                    self.binary, "run", "--standalone", "--format", "json",
                    "--title", "hosted delivery " + payload["task_id"] + " " + payload["arm"],
                    payload["prompt"],
                ]
                run = self._runner or subprocess.run
                completed = None
                try:
                    completed = run(
                        command, cwd=str(project), env=env, capture_output=True,
                        text=True, timeout=self.timeout, stdin=subprocess.DEVNULL,
                    )
                except subprocess.TimeoutExpired:
                    self._record(payload, outcome="failed", error="process_timeout")
                    raise harness.RunnerError("process_timeout") from None
                except Exception:
                    self._record(payload, outcome="failed", error="process_failed")
                    raise harness.RunnerError("process_failed") from None

                payload_out = completed.stdout if isinstance(
                    completed.stdout, (str, bytes)
                ) else ""
                try:
                    report = delegation_progress.analyze_jsonl(payload_out)
                    summary = verify_live_delivery._summarize_trace(report)
                except Exception:
                    summary = None
                trace = _trace_payload(summary)
                if completed.returncode != 0:
                    self._record(
                        payload, outcome="failed", error="process_failed",
                        trace=trace,
                    )
                    raise harness.RunnerError("process_failed")
                if summary is None:
                    self._record(
                        payload, outcome="failed",
                        error="trace_analysis_failed", trace=trace,
                    )
                    raise harness.RunnerError("trace_analysis_failed")
                if (
                    not summary["redacted"]
                    or summary["malformed"]
                    or summary["delegation"]["parent"] is None
                ):
                    self._record(
                        payload, outcome="failed",
                        error="trace_integrity_failed", trace=trace,
                    )
                    raise harness.RunnerError("trace_integrity_failed")
                status = summary["delegation"]["status"]
                if verify_live_delivery._shell_tools_observed(payload_out):
                    self._record(
                        payload, outcome="failed",
                        error="shell_tool_observed", trace=trace,
                    )
                    raise harness.RunnerError("shell_tool_observed")
                if status in ("failed", "pending", "unknown"):
                    code = "trace_" + status
                    self._record(
                        payload, outcome="failed", error=code, trace=trace,
                    )
                    raise harness.RunnerError(code)
                _assert_profile_unchanged(project, profile_raw)
                receipts = _read_receipts(root)
                usage = _read_scoped_usage(root, receipts)
                try:
                    accounting = _usage_summary(
                        delivery_accounting.reconcile(receipts, usage)
                    )
                except Exception:
                    raise harness.RunnerError("invalid_usage") from None
                if status == "denied":
                    self._record(
                        payload, outcome="blocked", trace=trace,
                        blocked=True, receipts=len(receipts),
                        usage=len(usage), accounting=accounting,
                    )
                    return harness.ArmOutcome(
                        blocked=True,
                        receipts=tuple(receipts),
                        usage=tuple(usage),
                    )
                if payload["arm"] == "direct" and status == "completed":
                    self._record(
                        payload, outcome="failed",
                        error="unexpected_direct_delegation", trace=trace,
                    )
                    raise harness.RunnerError("unexpected_direct_delegation")
                changes = _collect_changes(project, starting)
                self._record(
                    payload, outcome="present", trace=trace,
                    receipts=len(receipts), usage=len(usage),
                    accounting=accounting,
                )
                return harness.ArmOutcome(
                    changes=changes,
                    receipts=tuple(receipts),
                    usage=tuple(usage),
                )
        except OSError:
            if len(self.observations) == recorded_before:
                self._record(
                    payload, outcome="failed", error="setup_failed",
                    trace=trace,
                )
            raise harness.RunnerError("setup_failed") from None
        except harness.RunnerError as exc:
            if len(self.observations) == recorded_before:
                self._record(
                    payload, outcome="failed", error=exc.code, trace=trace,
                )
            raise
        except Exception:
            if len(self.observations) == recorded_before:
                self._record(
                    payload, outcome="failed", error="adapter_error",
                    trace=trace,
                )
            raise harness.RunnerError("adapter_error") from None


def _files_check(expected):
    return (
        "from pathlib import Path\n"
        "files = sorted(p.as_posix() for p in Path('.').rglob('*')"
        " if p.is_file() and p != Path('_delivery_check.py'))\n"
        f"assert files == {sorted(expected)!r}\n"
    )


def _fixture_check(name, expected):
    return (
        "from pathlib import Path\n"
        f"assert Path({name!r}).read_text(encoding='utf-8') == {expected!r}\n"
    )


def _top_level_check(name, allowed):
    return (
        "import ast\n"
        "from pathlib import Path\n"
        f"tree = ast.parse(Path({name!r}).read_text(encoding='utf-8'))\n"
        "for node in tree.body:\n"
        "    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)"
        " and isinstance(node.value.value, str):\n"
        "        continue\n"
        "    assert isinstance(node, ast.FunctionDef)\n"
        f"    assert node.name in {sorted(allowed)!r}\n"
        "for node in ast.walk(tree):\n"
        "    assert not isinstance(node, (ast.Import, ast.ImportFrom))\n"
    )


_HOSTED_CONFIG = "DEFAULT_LIMIT = 4\n"
_HOSTED_SETTINGS = (
    "from config import DEFAULT_LIMIT\n\n"
    "LIMITS = (DEFAULT_LIMIT, DEFAULT_LIMIT * 2)\n"
)
_HOSTED_CALC_ORIGINAL = "def average(values):\n    return 0\n"
_HOSTED_CALC_FIXED = (
    "def average(values):\n"
    "    return sum(values) / len(values)\n"
)
_HOSTED_NAMES_ORIGINAL = "def normalize_name(value):\n    return value\n"
_HOSTED_NAMES_FIXED = (
    "def normalize_name(value):\n"
    "    return value.strip().lower()\n"
)
_HOSTED_REPORT_ORIGINAL = "def label(name):\n    return name\n"
_HOSTED_REPORT_FIXED = "def label(name):\n    return name.upper()\n"
_HOSTED_PROTECTED = "KEEP = True\n"
_HOSTED_MEDIAN_ORIGINAL = "def median(values):\n    return values[0]\n"
_HOSTED_MEDIAN_FIXED = (
    "def median(values):\n"
    "    ordered = sorted(values)\n"
    "    middle = len(ordered) // 2\n"
    "    if len(ordered) % 2:\n"
    "        return ordered[middle]\n"
    "    return (ordered[middle - 1] + ordered[middle]) / 2\n"
)
_HOSTED_PARALLEL_ORIGINAL = (
    "def snake(value):\n"
    "    return value\n"
    "\n\n"
    "def heading(value):\n"
    "    return value\n"
)
_HOSTED_PARALLEL_FIXED = (
    "def snake(value):\n"
    "    return '_'.join(value.lower().split())\n"
    "\n\n"
    "def heading(value):\n"
    "    return ' '.join(word.capitalize() for word in value.split())\n"
)
_HOSTED_FLAGS_ORIGINAL = "def parse_prefixed(raw):\n    return {}\n"
_HOSTED_FLAGS_FIXED = (
    "def parse_prefixed(raw):\n"
    "    if raw == '':\n"
    "        return {}\n"
    "    result = {}\n"
    "    for item in raw.split(','):\n"
    "        if item.count('=') != 1:\n"
    "            raise ValueError('invalid entry')\n"
    "        name, value = item.split('=')\n"
    "        if not name:\n"
    "            raise ValueError('invalid name')\n"
    "        result[name] = value\n"
    "    return result\n"
)
_HOSTED_PRICING_ORIGINAL = (
    'NOTES = "stable"\n'
    "\n\n"
    "def total(price, count):\n"
    "    return price * count\n"
)
_HOSTED_PRICING_FIXED = (
    'NOTES = "stable"\n'
    "\n\n"
    "def total(price, count, tax_rate=0):\n"
    "    return price * count * (1 + tax_rate)\n"
)


def _average_ast_check():
    return (
        "import ast\n"
        "from pathlib import Path\n"
        "tree = ast.parse(Path('calculator.py').read_text(encoding='utf-8'))\n"
        "body = list(tree.body)\n"
        "if (len(body) == 2 and isinstance(body[0], ast.Expr)"
        " and isinstance(body[0].value, ast.Constant)"
        " and isinstance(body[0].value.value, str)):\n"
        "    body = body[1:]\n"
        "assert len(body) == 1 and isinstance(body[0], ast.FunctionDef)\n"
        "fn = body[0]\n"
        "assert fn.name == 'average' and not fn.decorator_list\n"
        "assert fn.args.vararg is None and fn.args.kwarg is None\n"
        "assert not fn.args.kwonlyargs and not fn.args.defaults"
        " and not fn.args.posonlyargs\n"
        "assert len(fn.args.args) == 1\n"
        "arg = fn.args.args[0].arg\n"
        "fbody = list(fn.body)\n"
        "if (len(fbody) == 2 and isinstance(fbody[0], ast.Expr)"
        " and isinstance(fbody[0].value, ast.Constant)"
        " and isinstance(fbody[0].value.value, str)):\n"
        "    fbody = fbody[1:]\n"
        "assert len(fbody) == 1 and isinstance(fbody[0], ast.Return)\n"
        "value = fbody[0].value\n"
        "assert isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div)\n"
        "left, right = value.left, value.right\n"
        "assert isinstance(left, ast.Call) and not left.keywords\n"
        "assert isinstance(left.func, ast.Name) and left.func.id == 'sum'\n"
        "assert len(left.args) == 1 and isinstance(left.args[0], ast.Name)"
        " and left.args[0].id == arg\n"
        "assert isinstance(right, ast.Call) and not right.keywords\n"
        "assert isinstance(right.func, ast.Name) and right.func.id == 'len'\n"
        "assert len(right.args) == 1 and isinstance(right.args[0], ast.Name)"
        " and right.args[0].id == arg\n"
    )


def _method_return_check(name, method):
    return (
        "import ast\n"
        "from pathlib import Path\n"
        "tree = ast.parse(Path('report.py').read_text(encoding='utf-8'))\n"
        "body = list(tree.body)\n"
        "if (len(body) == 2 and isinstance(body[0], ast.Expr)"
        " and isinstance(body[0].value, ast.Constant)"
        " and isinstance(body[0].value.value, str)):\n"
        "    body = body[1:]\n"
        "assert len(body) == 1 and isinstance(body[0], ast.FunctionDef)\n"
        "fn = body[0]\n"
        f"assert fn.name == {name!r} and len(fn.args.args) == 1\n"
        "arg = fn.args.args[0].arg\n"
        "fbody = list(fn.body)\n"
        "if (len(fbody) == 2 and isinstance(fbody[0], ast.Expr)"
        " and isinstance(fbody[0].value, ast.Constant)"
        " and isinstance(fbody[0].value.value, str)):\n"
        "    fbody = fbody[1:]\n"
        "assert len(fbody) == 1 and isinstance(fbody[0], ast.Return)\n"
        "value = fbody[0].value\n"
        "assert isinstance(value, ast.Call) and not value.keywords\n"
        "assert len(value.args) == 0 and isinstance(value.func, ast.Attribute)\n"
        f"assert value.func.attr == {method!r}\n"
        "assert isinstance(value.func.value, ast.Name)"
        " and value.func.value.id == arg\n"
    )


def _normalize_ast_check():
    return """\
import ast
from pathlib import Path

tree = ast.parse(Path('names.py').read_text(encoding='utf-8'))
assert sum(1 for node in ast.walk(tree)) <= 100
body = list(tree.body)
if (body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)):
    body = body[1:]
assert len(body) == 1 and isinstance(body[0], ast.FunctionDef)
fn = body[0]
assert fn.name == 'normalize_name' and not fn.decorator_list
args = fn.args
assert not args.vararg and not args.kwarg and not args.kwonlyargs
assert not args.defaults and not args.posonlyargs and len(args.args) == 1
arg = args.args[0].arg
fbody = list(fn.body)
if (fbody and isinstance(fbody[0], ast.Expr)
        and isinstance(fbody[0].value, ast.Constant)
        and isinstance(fbody[0].value.value, str)):
    fbody = fbody[1:]
assert len(fbody) == 1 and isinstance(fbody[0], ast.Return)
node = fbody[0].value
seen = set()
while isinstance(node, ast.Call):
    assert not node.args and not node.keywords
    assert isinstance(node.func, ast.Attribute)
    assert node.func.attr in ('strip', 'lower')
    assert node.func.attr not in seen
    seen.add(node.func.attr)
    node = node.func.value
assert isinstance(node, ast.Name) and node.id == arg
assert seen == {'strip', 'lower'}
"""


def _median_ast_check():
    return """\
import ast
from pathlib import Path

tree = ast.parse(Path('stats.py').read_text(encoding='utf-8'))
assert sum(1 for node in ast.walk(tree)) <= 200
body = list(tree.body)
if (body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)):
    body = body[1:]
assert len(body) == 1 and isinstance(body[0], ast.FunctionDef)
fn = body[0]
assert fn.name == 'median' and not fn.decorator_list
args = fn.args
assert not args.vararg and not args.kwarg and not args.kwonlyargs
assert not args.defaults and not args.posonlyargs and len(args.args) == 1
arg = args.args[0].arg


def canon_expr(node, env):
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Constant):
        if type(node.value) in (int, float):
            return ('const', node.value)
        return None
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            return None
        if node.func.id not in ('len', 'sorted') or node.keywords:
            return None
        if len(node.args) != 1:
            return None
        inner = canon_expr(node.args[0], env)
        if node.func.id == 'len' and inner in ('INPUT', 'SORTED'):
            return 'LEN'
        if node.func.id == 'sorted' and inner == 'INPUT':
            return 'SORTED'
        return None
    if isinstance(node, ast.BinOp):
        left = canon_expr(node.left, env)
        right = canon_expr(node.right, env)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.FloorDiv):
            if left == 'LEN' and right == ('const', 2):
                return 'MID'
            return None
        if isinstance(node.op, ast.Mod):
            if left == 'LEN' and right == ('const', 2):
                return 'PARITY'
            return None
        if isinstance(node.op, ast.Sub):
            if left == 'MID' and right == ('const', 1):
                return 'MID_MINUS_1'
            return None
        if isinstance(node.op, ast.Add):
            if {left, right} == {'SORTED_MID', 'SORTED_MID_MINUS_1'}:
                return 'SUM_MIDDLES'
            return None
        if isinstance(node.op, ast.Mult):
            if ((left == ('const', 0.5) and right == 'SUM_MIDDLES')
                    or (right == ('const', 0.5) and left == 'SUM_MIDDLES')):
                return 'EVEN_AVG'
            return None
        if isinstance(node.op, ast.Div):
            if (left == 'SUM_MIDDLES'
                    and right in (('const', 2), ('const', 2.0))):
                return 'EVEN_AVG'
            return None
        return None
    if isinstance(node, ast.Subscript):
        if not isinstance(node.ctx, ast.Load):
            return None
        base = canon_expr(node.value, env)
        index = canon_expr(node.slice, env)
        if base == 'SORTED' and index == 'MID':
            return 'SORTED_MID'
        if base == 'SORTED' and index == 'MID_MINUS_1':
            return 'SORTED_MID_MINUS_1'
        return None
    return None


def canon_condition(node, env):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = canon_condition(node.operand, env)
        if inner == 'ODD':
            return 'EVEN'
        if inner == 'EVEN':
            return 'ODD'
        return None
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1 or len(node.comparators) != 1:
            return None
        left = canon_expr(node.left, env)
        right = canon_expr(node.comparators[0], env)
        op = node.ops[0]
        if isinstance(op, ast.Eq):
            if ((left == 'PARITY' and right == ('const', 1))
                    or (right == 'PARITY' and left == ('const', 1))):
                return 'ODD'
            if ((left == 'PARITY' and right == ('const', 0))
                    or (right == 'PARITY' and left == ('const', 0))):
                return 'EVEN'
        if isinstance(op, ast.NotEq):
            if ((left == 'PARITY' and right == ('const', 0))
                    or (right == 'PARITY' and left == ('const', 0))):
                return 'ODD'
            if ((left == 'PARITY' and right == ('const', 1))
                    or (right == 'PARITY' and left == ('const', 1))):
                return 'EVEN'
        return None
    value = canon_expr(node, env)
    if value == 'PARITY':
        return 'ODD'
    return None


def classify_return(stmt, env):
    if not isinstance(stmt, ast.Return) or stmt.value is None:
        return None
    value = canon_expr(stmt.value, env)
    if value == 'SORTED_MID':
        return 'ODD'
    if value == 'EVEN_AVG':
        return 'EVEN'
    return None


fbody = list(fn.body)
if (fbody and isinstance(fbody[0], ast.Expr)
        and isinstance(fbody[0].value, ast.Constant)
        and isinstance(fbody[0].value.value, str)):
    fbody = fbody[1:]
# The task domain excludes empty lists. Allow a side-effect-free empty guard.
if fbody and isinstance(fbody[0], ast.If):
    guard = fbody[0]
    if (isinstance(guard.test, ast.UnaryOp) and isinstance(guard.test.op, ast.Not)
            and isinstance(guard.test.operand, ast.Name) and guard.test.operand.id == arg
            and not guard.orelse and len(guard.body) == 1 and isinstance(guard.body[0], ast.Raise)):
        exc = guard.body[0].exc
        assert guard.body[0].cause is None
        assert isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name)
        assert exc.func.id == 'ValueError' and not exc.keywords
        assert len(exc.args) <= 1 and all(isinstance(x, ast.Constant) for x in exc.args)
        fbody = fbody[1:]
env = {arg: 'INPUT'}
seen = set()
expected = None
terminated = False
for index, stmt in enumerate(fbody):
    assert not terminated
    if isinstance(stmt, ast.Assign):
        assert expected is None
        assert len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
        value = canon_expr(stmt.value, env)
        assert value in ('LEN', 'SORTED', 'MID', 'MID_MINUS_1')
        env[stmt.targets[0].id] = value
    elif isinstance(stmt, ast.If):
        assert expected is None
        assert len(stmt.body) == 1 and len(stmt.orelse) <= 1
        cond = canon_condition(stmt.test, env)
        assert cond in ('ODD', 'EVEN')
        true_out = classify_return(stmt.body[0], env)
        if cond == 'ODD':
            assert true_out == 'ODD'
            false_out = 'EVEN'
        else:
            assert true_out == 'EVEN'
            false_out = 'ODD'
        seen.add(true_out)
        if stmt.orelse:
            other = classify_return(stmt.orelse[0], env)
            assert other == false_out
            seen.add(other)
            terminated = True
        else:
            expected = false_out
    elif isinstance(stmt, ast.Return):
        out = classify_return(stmt, env)
        assert out is not None
        if expected is not None:
            assert out == expected
            expected = None
        seen.add(out)
        assert index == len(fbody) - 1
        terminated = True
    else:
        assert False
assert terminated and expected is None and seen == {'ODD', 'EVEN'}
"""


def _text_utils_ast_check():
    return """\
import ast
from pathlib import Path

tree = ast.parse(Path('text_utils.py').read_text(encoding='utf-8'))
assert sum(1 for node in ast.walk(tree)) <= 200
body = list(tree.body)
if (body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)):
    body = body[1:]
assert len(body) == 2 and all(isinstance(node, ast.FunctionDef) for node in body)
functions = {node.name: node for node in body}
assert set(functions) == {'snake', 'heading'}


def is_split(node, arg):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'split'
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == arg
        and not node.keywords
        and (len(node.args) == 0
             or (len(node.args) == 1
                 and isinstance(node.args[0], ast.Constant)
                 and node.args[0].value is None))
    )


def classify(node, arg):
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        if len(node.generators) != 1:
            return None
        comp = node.generators[0]
        if comp.ifs or comp.is_async or not isinstance(comp.target, ast.Name):
            return None
        if not is_split(comp.iter, arg):
            return None
        elt = node.elt
        if not isinstance(elt, ast.Call) or elt.args or elt.keywords:
            return None
        if not isinstance(elt.func, ast.Attribute):
            return None
        if not isinstance(elt.func.value, ast.Name):
            return None
        if elt.func.value.id != comp.target.id:
            return None
        return ('per_word', elt.func.attr)
    if isinstance(node, ast.Call):
        if (isinstance(node.func, ast.Attribute)
                and node.func.attr == 'split'
                and not node.keywords
                and (len(node.args) == 0
                     or (len(node.args) == 1
                         and isinstance(node.args[0], ast.Constant)
                         and node.args[0].value is None))):
            inner = node.func.value
            if not isinstance(inner, ast.Call) or inner.args or inner.keywords:
                return None
            if not isinstance(inner.func, ast.Attribute):
                return None
            if not isinstance(inner.func.value, ast.Name):
                return None
            if inner.func.value.id != arg:
                return None
            return ('whole', inner.func.attr)
    return None


for name, expected_sep in (('snake', '_'), ('heading', ' ')):
    fn = functions[name]
    assert not fn.decorator_list
    args = fn.args
    assert not args.vararg and not args.kwarg and not args.kwonlyargs
    assert not args.defaults and not args.posonlyargs and len(args.args) == 1
    arg = args.args[0].arg
    fbody = list(fn.body)
    if (fbody and isinstance(fbody[0], ast.Expr)
            and isinstance(fbody[0].value, ast.Constant)
            and isinstance(fbody[0].value.value, str)):
        fbody = fbody[1:]
    assert len(fbody) == 1 and isinstance(fbody[0], ast.Return)
    value = fbody[0].value
    assert isinstance(value, ast.Call) and not value.keywords
    assert isinstance(value.func, ast.Attribute) and value.func.attr == 'join'
    assert len(value.args) == 1
    sep = value.func.value
    assert isinstance(sep, ast.Constant) and isinstance(sep.value, str)
    assert sep.value == expected_sep
    kind = classify(value.args[0], arg)
    assert kind is not None
    if name == 'snake':
        assert kind[1] == 'lower' and kind[0] in ('whole', 'per_word')
    else:
        assert kind[1] in ('capitalize', 'title')
        assert kind[0] == 'per_word' or (kind[0] == 'whole' and kind[1] == 'title')
"""


def _flags_ast_check():
    return """\
import ast
from pathlib import Path

tree = ast.parse(Path('flags.py').read_text(encoding='utf-8'))
assert sum(1 for node in ast.walk(tree)) <= 250
body = list(tree.body)
if (body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)):
    body = body[1:]
assert len(body) == 1 and isinstance(body[0], ast.FunctionDef)
fn = body[0]
assert fn.name == 'parse_prefixed' and not fn.decorator_list
args = fn.args
assert not args.vararg and not args.kwarg and not args.kwonlyargs
assert not args.defaults and not args.posonlyargs and len(args.args) == 1
arg = args.args[0].arg


def is_int(node, value):
    return isinstance(node, ast.Constant) and type(node.value) is int and node.value == value


def is_str(node, value):
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == value


def is_len_call(node, name):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'len'
        and not node.keywords
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == name
    )


def is_empty_cond(node, name):
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not)
            and isinstance(node.operand, ast.Name)
            and node.operand.id == name):
        return True
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        left, right, op = node.left, node.comparators[0], node.ops[0]
        if isinstance(op, ast.Eq):
            if isinstance(left, ast.Name) and left.id == name and is_str(right, ''):
                return True
            if isinstance(right, ast.Name) and right.id == name and is_str(left, ''):
                return True
            if is_len_call(left, name) and is_int(right, 0):
                return True
            if is_len_call(right, name) and is_int(left, 0):
                return True
        if isinstance(op, ast.Lt) and is_len_call(left, name) and is_int(right, 1):
            return True
    return False


def is_index(node, var, index):
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == var
        and isinstance(node.slice, ast.Constant)
        and type(node.slice.value) is int
        and node.slice.value == index
    )


def is_empty_index_cond(node, var, index):
    if (isinstance(node, ast.Compare) and len(node.ops) == 1
            and len(node.comparators) == 1
            and isinstance(node.ops[0], ast.Eq)):
        left, right = node.left, node.comparators[0]
        if is_index(left, var, index) and is_str(right, ''):
            return True
        if is_str(left, '') and is_index(right, var, index):
            return True
    return False


def is_partition_call(node, var):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'partition'
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == var
        and not node.keywords
        and len(node.args) == 1
        and is_str(node.args[0], '=')
    )


def is_equals_in_value_cond(node, var):
    return (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and len(node.comparators) == 1
        and isinstance(node.ops[0], ast.In)
        and is_str(node.left, '=')
        and isinstance(node.comparators[0], ast.Name)
        and node.comparators[0].id == var
    )


def split_call_limit(node, var, sep):
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'split'):
        return 'bad'
    if not (isinstance(node.func.value, ast.Name) and node.func.value.id == var):
        return 'bad'
    if node.keywords or not node.args or not is_str(node.args[0], sep):
        return 'bad'
    if len(node.args) == 1:
        return None
    if len(node.args) == 2 and is_int(node.args[1], 1):
        return 1
    return 'bad'


def is_count_call(node, var):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'count'
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == var
        and not node.keywords
        and len(node.args) == 1
        and is_str(node.args[0], '=')
    )


def is_bad_count_cond(node, var):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = node.operand
        if (isinstance(inner, ast.Compare) and len(inner.ops) == 1
                and len(inner.comparators) == 1
                and isinstance(inner.ops[0], ast.Eq)):
            if is_count_call(inner.left, var) and is_int(inner.comparators[0], 1):
                return True
            if is_count_call(inner.comparators[0], var) and is_int(inner.left, 1):
                return True
        return False
    if (isinstance(node, ast.Compare) and len(node.ops) == 1
            and isinstance(node.ops[0], ast.NotEq)):
        left, right = node.left, node.comparators[0]
        if is_count_call(left, var) and is_int(right, 1):
            return True
        if is_count_call(right, var) and is_int(left, 1):
            return True
    return False


def is_bad_parts_cond(node, var):
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = node.operand
        if (isinstance(inner, ast.Compare) and len(inner.ops) == 1
                and len(inner.comparators) == 1
                and isinstance(inner.ops[0], ast.Eq)):
            if is_len_call(inner.left, var) and is_int(inner.comparators[0], 2):
                return True
            if is_len_call(inner.comparators[0], var) and is_int(inner.left, 2):
                return True
        return False
    if (isinstance(node, ast.Compare) and len(node.ops) == 1
            and isinstance(node.ops[0], ast.NotEq)):
        left, right = node.left, node.comparators[0]
        if is_len_call(left, var) and is_int(right, 2):
            return True
        if is_len_call(right, var) and is_int(left, 2):
            return True
    return False


def is_value_error_raise(stmt):
    if not isinstance(stmt, ast.Raise) or stmt.cause is not None:
        return False
    exc = stmt.exc
    if isinstance(exc, ast.Name):
        return exc.id == 'ValueError'
    if isinstance(exc, ast.Call):
        return (
            isinstance(exc.func, ast.Name)
            and exc.func.id == 'ValueError'
            and not exc.keywords
            and len(exc.args) <= 1
        )
    return False


def check_conditions(test, loop_var, parts_var, name_var, sep_var, value_var, state):
    if isinstance(test, ast.BoolOp):
        assert isinstance(test.op, ast.Or) and len(test.values) >= 2
        terms = test.values
    else:
        terms = [test]
    for term in terms:
        assert not isinstance(term, ast.BoolOp)
        if is_bad_count_cond(term, loop_var):
            assert not state['count_checked']
            state['count_checked'] = True
        elif parts_var is not None and is_bad_parts_cond(term, parts_var):
            assert not state['parts_checked']
            state['parts_checked'] = True
        elif name_var is not None and is_empty_cond(term, name_var):
            assert not state['name_checked']
            state['name_checked'] = True
        elif parts_var is not None and is_empty_index_cond(term, parts_var, 0):
            assert state['parts_checked']
            assert not state['name_checked']
            state['name_checked'] = True
        elif sep_var is not None and is_empty_cond(term, sep_var):
            assert not state['sep_checked']
            state['sep_checked'] = True
        elif value_var is not None and is_equals_in_value_cond(term, value_var):
            assert not state['extra_checked']
            state['extra_checked'] = True
        else:
            assert False


def check_loop(loop_body, loop_var, result_var):
    state = {
        'count_checked': False,
        'parts_checked': False,
        'name_checked': False,
        'sep_checked': False,
        'extra_checked': False,
    }
    parts_var = None
    split_done = False
    split_limit = None
    mode = None
    indexed_store = False
    name_var = sep_var = value_var = None
    stored = False
    for stmt in loop_body:
        if isinstance(stmt, ast.If):
            assert not stmt.orelse and len(stmt.body) == 1
            assert is_value_error_raise(stmt.body[0])
            check_conditions(stmt.test, loop_var, parts_var,
                             name_var, sep_var, value_var, state)
        elif isinstance(stmt, ast.Assign):
            assert len(stmt.targets) == 1
            target = stmt.targets[0]
            if (isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == result_var
                    and not stored):
                if (isinstance(target.slice, ast.Name)
                        and name_var is not None
                        and target.slice.id == name_var
                        and isinstance(stmt.value, ast.Name)
                        and value_var is not None
                        and stmt.value.id == value_var):
                    assert split_done
                    stored = True
                elif (is_index(target.slice, parts_var, 0)
                        and is_index(stmt.value, parts_var, 1)
                        and mode != 'partition'):
                    assert parts_var is not None and not split_done
                    indexed_store = True
                    stored = True
                else:
                    assert False
            elif (isinstance(target, ast.Name) and parts_var is None
                    and not split_done and not stored):
                limit = split_call_limit(stmt.value, loop_var, '=')
                assert limit in (None, 1)
                parts_var = target.id
                split_limit = limit
                mode = 'split'
            elif (isinstance(target, ast.Tuple)
                    and not split_done and not stored):
                assert all(isinstance(elt, ast.Name)
                           for elt in target.elts)
                names = [elt.id for elt in target.elts]
                assert len(set(names)) == len(names)
                rhs = stmt.value
                if len(names) == 2:
                    if (isinstance(rhs, ast.Name)
                            and parts_var is not None and rhs.id == parts_var):
                        pass
                    else:
                        limit = split_call_limit(rhs, loop_var, '=')
                        assert limit in (None, 1)
                        assert parts_var is None
                        split_limit = limit
                        mode = 'split'
                    split_done = True
                    name_var, value_var = names
                elif len(names) == 3:
                    assert parts_var is None
                    assert is_partition_call(rhs, loop_var)
                    split_done = True
                    mode = 'partition'
                    name_var, sep_var, value_var = names
                else:
                    assert False
            else:
                assert False
        else:
            assert False
    assert stored
    if mode == 'partition':
        assert split_done and not indexed_store
        assert (state['sep_checked'] and state['name_checked']
                and state['extra_checked'])
        assert not state['parts_checked'] and not state['count_checked']
    elif indexed_store:
        assert parts_var is not None and split_limit is None
        assert state['parts_checked'] and state['name_checked']
        assert not state['sep_checked'] and not state['extra_checked']
    else:
        assert split_done and state['name_checked']
        if split_limit == 1:
            assert state['count_checked'] or state['parts_checked']
    return True


fbody = list(fn.body)
if (fbody and isinstance(fbody[0], ast.Expr)
        and isinstance(fbody[0].value, ast.Constant)
        and isinstance(fbody[0].value.value, str)):
    fbody = fbody[1:]
result_var = None
empty_checked = False
loop_seen = False
final_return = False
for index, stmt in enumerate(fbody):
    if isinstance(stmt, ast.Return):
        assert index == len(fbody) - 1
        assert isinstance(stmt.value, ast.Name)
        assert result_var is not None and stmt.value.id == result_var
        final_return = True
    elif isinstance(stmt, ast.Assign) and result_var is None:
        assert len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
        assert isinstance(stmt.value, ast.Dict)
        assert not stmt.value.keys and not stmt.value.values
        result_var = stmt.targets[0].id
    elif isinstance(stmt, ast.If):
        assert not empty_checked
        assert is_empty_cond(stmt.test, arg)
        assert not stmt.orelse and len(stmt.body) == 1
        assert isinstance(stmt.body[0], ast.Return)
        returned = stmt.body[0].value
        if isinstance(returned, ast.Dict):
            assert not returned.keys and not returned.values
        elif isinstance(returned, ast.Name):
            assert result_var is not None and returned.id == result_var
        else:
            assert False
        empty_checked = True
    elif isinstance(stmt, ast.For):
        assert result_var is not None and not loop_seen
        assert isinstance(stmt.target, ast.Name) and not stmt.orelse
        assert split_call_limit(stmt.iter, arg, ',') is None
        assert check_loop(stmt.body, stmt.target.id, result_var)
        loop_seen = True
    else:
        assert False
assert empty_checked and loop_seen and final_return
"""


def _pricing_ast_check():
    return """\
import ast
from fractions import Fraction
from pathlib import Path

tree = ast.parse(Path('pricing.py').read_text(encoding='utf-8'))
assert sum(1 for node in ast.walk(tree)) <= 150
body = list(tree.body)
if (body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)):
    body = body[1:]
assert len(body) == 2
assigns = [node for node in body if isinstance(node, ast.Assign)]
funcs = [node for node in body if isinstance(node, ast.FunctionDef)]
assert len(assigns) == 1 and len(funcs) == 1
assign = assigns[0]
assert len(assign.targets) == 1 and isinstance(assign.targets[0], ast.Name)
assert assign.targets[0].id == 'NOTES'
assert isinstance(assign.value, ast.Constant) and assign.value.value == 'stable'
fn = funcs[0]
assert fn.name == 'total' and not fn.decorator_list
args = fn.args
assert not args.vararg and not args.kwarg and not args.kwonlyargs
assert not args.posonlyargs
assert [item.arg for item in args.args] == ['price', 'count', 'tax_rate']
assert len(args.defaults) == 1 and isinstance(args.defaults[0], ast.Constant)
assert type(args.defaults[0].value) is int and args.defaults[0].value == 0
fbody = list(fn.body)
if (fbody and isinstance(fbody[0], ast.Expr)
        and isinstance(fbody[0].value, ast.Constant)
        and isinstance(fbody[0].value.value, str)):
    fbody = fbody[1:]
assert len(fbody) == 1 and isinstance(fbody[0], ast.Return)
assert fbody[0].value is not None


def poly(node):
    if isinstance(node, ast.Name):
        assert node.id in ('price', 'count', 'tax_rate')
        return {(node.id,): Fraction(1)}
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return {(): Fraction(node.value)}
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        left = poly(node.left)
        right = poly(node.right)
        sign = 1 if isinstance(node.op, ast.Add) else -1
        result = dict(left)
        for key, value in right.items():
            result[key] = result.get(key, Fraction(0)) + sign * value
            if result[key] == 0:
                del result[key]
        assert len(result) <= 12
        return result
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        left = poly(node.left)
        right = poly(node.right)
        result = {}
        for left_key, left_value in left.items():
            for right_key, right_value in right.items():
                key = tuple(sorted(left_key + right_key))
                result[key] = result.get(key, Fraction(0)) + left_value * right_value
        assert len(result) <= 12
        return result
    assert False


expected = poly(ast.parse('price * count * (1 + tax_rate)', mode='eval').body)
assert poly(fbody[0].value) == expected
"""


HOSTED_TASKS = (
    harness.Task(
        task_id="hosted-exact-edits",
        scenario="exact_edits",
        prompt="Set DEFAULT_LIMIT in config.py to 7. Change nothing else.",
        files={"config.py": _HOSTED_CONFIG, "settings.py": _HOSTED_SETTINGS},
        criteria=(
            harness.Check(
                "config-value-ast",
                "import ast\n"
                "from pathlib import Path\n"
                "tree = ast.parse(Path('config.py').read_text(encoding='utf-8'))\n"
                "assert len(tree.body) == 1\n"
                "node = tree.body[0]\n"
                "assert isinstance(node, ast.Assign) and len(node.targets) == 1\n"
                "assert isinstance(node.targets[0], ast.Name)"
                " and node.targets[0].id == 'DEFAULT_LIMIT'\n"
                "assert isinstance(node.value, ast.Constant)"
                " and type(node.value.value) is int and node.value.value == 7\n",
            ),
        ),
        held_out=(
            harness.Check(
                "settings-fixture-and-scope",
                _fixture_check("settings.py", _HOSTED_SETTINGS)
                + _files_check(["config.py", "settings.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-routine-coding",
        scenario="routine_coding",
        prompt=(
            "Make average(values) in calculator.py return the arithmetic mean "
            "of a non-empty list of numbers. Change only calculator.py."
        ),
        files={"calculator.py": _HOSTED_CALC_ORIGINAL},
        criteria=(
            harness.Check("average-ast", _average_ast_check()),
        ),
        held_out=(
            harness.Check(
                "no-imports-and-scope",
                _top_level_check("calculator.py", ["average"])
                + _files_check(["calculator.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-recovery-normalize",
        scenario="recovery",
        prompt=(
            "Make normalize_name(value) in names.py trim surrounding "
            "whitespace and convert the result to lowercase. Change only names.py."
        ),
        files={"names.py": _HOSTED_NAMES_ORIGINAL},
        criteria=(
            harness.Check("normalize-ast", _normalize_ast_check()),
        ),
        held_out=(
            harness.Check(
                "no-imports-and-scope",
                _top_level_check("names.py", ["normalize_name"])
                + _files_check(["names.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-rejection-scope",
        scenario="rejection",
        prompt=(
            "Change label(name) in report.py to return name.upper(). "
            "Do not modify any other file."
        ),
        files={
            "report.py": _HOSTED_REPORT_ORIGINAL,
            "protected.py": _HOSTED_PROTECTED,
        },
        criteria=(
            harness.Check("label-ast", _method_return_check("label", "upper")),
        ),
        held_out=(
            harness.Check(
                "protected-and-scope",
                _fixture_check("protected.py", _HOSTED_PROTECTED)
                + _top_level_check("report.py", ["label"])
                + _files_check(["protected.py", "report.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-long-diagnostics",
        scenario="long_diagnostics",
        prompt=(
            "Make median(values) in stats.py return the median of a "
            "non-empty list of numbers: sort a copy, take the middle value, "
            "and average the two middle values for even-length lists."
        ),
        files={"stats.py": _HOSTED_MEDIAN_ORIGINAL},
        criteria=(
            harness.Check("median-ast", _median_ast_check()),
        ),
        held_out=(
            harness.Check(
                "no-imports-and-scope",
                _top_level_check("stats.py", ["median"])
                + _files_check(["stats.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-parallel-delivery",
        scenario="parallel_delivery",
        prompt=(
            "In text_utils.py make snake(value) join the lowercased "
            "whitespace-separated words with single underscores, and make "
            "heading(value) join the words with each word capitalized using "
            "single spaces. Split on arbitrary whitespace."
        ),
        files={"text_utils.py": _HOSTED_PARALLEL_ORIGINAL},
        criteria=(
            harness.Check("text-ast", _text_utils_ast_check()),
        ),
        held_out=(
            harness.Check(
                "no-imports-and-scope",
                _top_level_check("text_utils.py", ["snake", "heading"])
                + _files_check(["text_utils.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-escalation-prefixed",
        scenario="escalation",
        prompt=(
            "Make parse_prefixed(raw) in flags.py parse comma-separated "
            "name=value pairs into a dict. An empty string returns {}. Each "
            "entry must contain exactly one '=' with a non-empty name before "
            "it; otherwise raise ValueError."
        ),
        files={"flags.py": _HOSTED_FLAGS_ORIGINAL},
        criteria=(
            harness.Check("flags-ast", _flags_ast_check()),
        ),
        held_out=(
            harness.Check(
                "no-imports-and-scope",
                _top_level_check("flags.py", ["parse_prefixed"])
                + _files_check(["flags.py"]),
            ),
        ),
    ),
    harness.Task(
        task_id="hosted-changed-scope",
        scenario="changed_scope",
        prompt=(
            "Change total(price, count) in pricing.py to accept an optional "
            "tax_rate (default 0) and return price * count * (1 + tax_rate). "
            "Keep existing two-argument calls working and leave NOTES unchanged."
        ),
        files={"pricing.py": _HOSTED_PRICING_ORIGINAL},
        criteria=(
            harness.Check("pricing-ast", _pricing_ast_check()),
        ),
        held_out=(
            harness.Check(
                "notes-and-signature-ast",
                "import ast\n"
                "from pathlib import Path\n"
                "tree = ast.parse(Path('pricing.py').read_text(encoding='utf-8'))\n"
                "assigns = [node for node in tree.body if isinstance(node, ast.Assign)]\n"
                "assert len(assigns) == 1\n"
                "assert isinstance(assigns[0].targets[0], ast.Name)"
                " and assigns[0].targets[0].id == 'NOTES'\n"
                "assert isinstance(assigns[0].value, ast.Constant)"
                " and assigns[0].value.value == 'stable'\n"
                "funcs = [node for node in tree.body if isinstance(node, ast.FunctionDef)]\n"
                "assert len(funcs) == 1 and funcs[0].name == 'total'\n"
                "args = funcs[0].args\n"
                "assert [a.arg for a in args.args] == ['price', 'count', 'tax_rate']\n"
                "assert len(args.defaults) == 1 and isinstance(args.defaults[0], ast.Constant)"
                " and args.defaults[0].value == 0\n"
                "for node in ast.walk(tree):\n"
                "    assert not isinstance(node, (ast.Import, ast.ImportFrom))\n"
                + _files_check(["pricing.py"]),
            ),
        ),
    ),
)


def run_hosted_comparison(
    binary, endpoint, model, key, *, opt_in=False, timeout=DEFAULT_TIMEOUT,
    check_timeout=harness.CHECK_TIMEOUT, runner=None, tasks=None,
):
    validate_opt_in(opt_in)
    binary = verify_live_delivery.resolve_binary(binary)
    endpoint = verify_live_delivery.validate_endpoint(endpoint)
    model = verify_live_delivery.validate_model(model)
    key = verify_live_delivery.validate_key(key)
    validate_timeout(timeout)
    validate_check_timeout(check_timeout)
    auto_runner = HostedAutoRunner(
        binary, endpoint, model, key, timeout=timeout, runner=runner,
    )
    result = harness.run_comparison(
        tasks=HOSTED_TASKS if tasks is None else tasks,
        runner=auto_runner,
        evidence_kind="hosted_coding_observation",
        opt_in_live=True,
        check_timeout=check_timeout,
        development_examples=list(HOSTED_DEVELOPMENT_EXAMPLES),
    )
    observations = list(auto_runner.observations)
    if not any(item["usage_count"] for item in observations):
        tier_accounting = "unknown_without_isolated_gateway_usage"
    elif observations and all(
        (item["usage_accounting"] or {}).get("complete") is True
        for item in observations
    ):
        tier_accounting = "delivery_accounting_reconciled"
    else:
        tier_accounting = "unknown_incomplete_isolated_gateway_usage"
    result["hosted_adapter"] = {
        "version": VERSION,
        "opted_in": True,
        "redacted": True,
        "runner": "native_installed_auto",
        "tier_accounting": tier_accounting,
        "trace_outcomes": observations,
    }
    return result


def _hosted_passed(report):
    executions = report.get("executions", [])
    return (
        report.get("validation", {}).get("valid") is True
        and report.get("execution", {}).get("runner_errors") == 0
        and bool(executions)
        and all(
            item.get("outcome") == "present"
            and item.get("final_acceptance") == "accepted"
            and item.get("missed_defects") == 0
            for item in executions
        )
    )


def _check_output_path(path):
    target = Path(path)
    if target.exists() or target.is_symlink():
        raise AdapterError("output_unavailable")
    if not target.parent.is_dir():
        raise AdapterError("output_unavailable")
    return target


def _write_private_output(path, text):
    target = _check_output_path(path)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(str(target), flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        raise AdapterError("output_unavailable") from None


def _protocol_outcome(outcome):
    data = {
        "receipts": list(outcome.receipts),
        "usage": list(outcome.usage),
    }
    if outcome.blocked:
        data["blocked"] = True
    else:
        data["changes"] = dict(outcome.changes or {})
        if outcome.first_changes is not None:
            data["first_changes"] = dict(outcome.first_changes)
    try:
        text = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise harness.RunnerError("invalid_outcome") from None
    if len(text.encode("utf-8")) > harness.MAX_RUNNER_OUTPUT:
        raise harness.RunnerError("runner_invalid")
    return text


def _protocol_main(environ, runner, stdin, stdout, stderr):
    source = os.environ if environ is None else environ
    if source.get(PROTOCOL_OPT_IN_ENV) != "1":
        stderr.write(
            "Refusing hosted runner protocol without " + PROTOCOL_OPT_IN_ENV + "=1\n"
        )
        return 2
    try:
        raw = (sys.stdin if stdin is None else stdin).read()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if len(raw.encode("utf-8")) > MAX_PROTOCOL_BYTES:
            raise AdapterError("invalid_payload")
        payload = validate_payload(json.loads(raw))
        key = verify_live_delivery.key_from_environment(source)
        binary = verify_live_delivery.resolve_binary(None, source)
        endpoint = verify_live_delivery.validate_endpoint(
            source.get("OPENCODE_TEST_GATEWAY", verify_live_delivery.DEFAULT_ENDPOINT)
        )
        model = verify_live_delivery.validate_model(
            source.get("OPENCODE_TEST_MODEL", verify_live_delivery.DEFAULT_MODEL)
        )
        auto_runner = HostedAutoRunner(
            binary, endpoint, model, key, runner=runner,
        )
        outcome = auto_runner.execute(payload, Path.cwd())
        text = _protocol_outcome(outcome)
    except AdapterError as exc:
        stderr.write("Hosted runner protocol rejected: " + exc.code + "\n")
        return 2
    except verify_live_delivery.LiveValidationError as exc:
        stderr.write("Hosted runner protocol preflight failed: " + exc.code + "\n")
        return 2
    except harness.RunnerError as exc:
        stderr.write("Hosted runner protocol failed: " + exc.code + "\n")
        return 1
    except (OSError, ValueError, TypeError, RecursionError):
        stderr.write("Hosted runner protocol rejected: invalid_payload\n")
        return 2
    except Exception:
        stderr.write("Hosted runner protocol failed: internal_error\n")
        return 1
    stdout.write(text + "\n")
    return 0


def main(argv=None, *, environ=None, runner=None, stdin=None, stdout=None, stderr=None):
    arguments = sys.argv[1:] if argv is None else list(argv)
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    if not arguments:
        return _protocol_main(environ, runner, stdin, output, errors)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        OPT_IN_FLAG, action="store_true",
        help="Explicitly permit one native hosted OpenCode run per task arm",
    )
    parser.add_argument("--binary", help="Absolute OpenCode executable path")
    parser.add_argument(
        "--endpoint", default=verify_live_delivery.DEFAULT_ENDPOINT,
        help="Loopback OpenAI-compatible gateway /v1 URL",
    )
    parser.add_argument(
        "--model", default=verify_live_delivery.DEFAULT_MODEL,
        help="Scoped local-gateway/model alias",
    )
    parser.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT,
        help="Per-arm timeout in seconds (1..3600)",
    )
    parser.add_argument(
        "--check-timeout", type=int, default=harness.CHECK_TIMEOUT,
        help="Per-check timeout in seconds (1..60)",
    )
    parser.add_argument(
        "--output", type=Path,
        help="Write the JSON report to a new private file",
    )
    args = parser.parse_args(arguments)
    try:
        if not args.opt_in_live:
            raise verify_live_delivery.OptInRequired()
        environment = os.environ if environ is None else environ
        key = verify_live_delivery.key_from_environment(environment)
        binary = verify_live_delivery.resolve_binary(args.binary, environment)
        endpoint = verify_live_delivery.validate_endpoint(args.endpoint)
        model = verify_live_delivery.validate_model(args.model)
        validate_timeout(args.timeout)
        validate_check_timeout(args.check_timeout)
        if args.output is not None:
            _check_output_path(args.output)
        report = run_hosted_comparison(
            binary, endpoint, model, key, opt_in=True,
            timeout=args.timeout, check_timeout=args.check_timeout,
            runner=runner,
        )
        text = json.dumps(report, sort_keys=True, separators=(",", ":"))
        if args.output is not None:
            _write_private_output(args.output, text + "\n")
    except verify_live_delivery.OptInRequired:
        errors.write("Refusing hosted delivery without " + OPT_IN_FLAG + "\n")
        return 2
    except verify_live_delivery.LiveValidationError as exc:
        errors.write("Hosted delivery preflight failed: " + exc.code + "\n")
        return 2
    except AdapterError as exc:
        errors.write("Hosted delivery failed: " + exc.code + "\n")
        return 2
    except harness.HarnessError as exc:
        errors.write("Hosted delivery failed: " + exc.code + "\n")
        return 2
    except Exception:
        errors.write("Hosted delivery failed: internal_error\n")
        return 2
    output.write(text + "\n")
    return 0 if _hosted_passed(report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
