"""Bind an explicitly approved native GSD request to project recovery state."""

import os
from pathlib import Path
import pwd
import subprocess
import uuid


def recovery_options(project, value):
    """Derive recovery inputs without accepting a revision or owner from a plan.

    The native routing plugin calls this only for the current explicit request.
    The state directory is outside the worktree; RecoveryStore checks its owner
    and private mode before creating or opening a database.
    """
    if not isinstance(value, dict) or set(value) - {"stateDir", "profile", "deliveryId"}:
        raise ValueError("invalid GSD recovery options")
    if value.get("profile") not in ("work", "personal"):
        raise ValueError("invalid GSD recovery profile")
    raw = value.get("stateDir")
    if not isinstance(raw, str) or not os.path.isabs(raw) or "\x00" in raw:
        raise ValueError("GSD recovery state directory must be absolute")
    path = Path(raw)
    if os.path.normpath(raw) != raw or path.resolve() != path:
        raise ValueError("GSD recovery state directory must be canonical")
    project = Path(project).resolve(strict=True)
    if path == project or project in path.parents:
        raise ValueError("GSD recovery state must be outside the project")
    delivery_id = value.get("deliveryId")
    if delivery_id is not None:
        try:
            delivery_id = str(uuid.UUID(delivery_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid GSD delivery id") from None

    # Ignore inherited Git overrides so neither a worktree nor the shell can
    # substitute a different repository or revision for this binding.
    env = {key: item for key, item in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")

    def git(*args):
        try:
            result = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-C", str(project), *args],
                env=env, text=True, capture_output=True, timeout=10, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("cannot bind GSD recovery to the current Git revision") from exc
        return result.stdout.strip()

    branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
    head = git("rev-parse", "--verify", "HEAD^{commit}")
    if not branch or len(head) not in (40, 64) or any(c not in "0123456789abcdef" for c in head):
        raise ValueError("cannot bind GSD recovery to the current Git revision")
    result = {
        "state_dir": str(path), "owner": pwd.getpwuid(os.getuid()).pw_name,
        "branch": branch, "head": head, "authorized": True, "profile": value["profile"],
    }
    if delivery_id is not None:
        result["delivery_id"] = delivery_id
    return result


def delivery_id(project, options, approved):
    """Return the uniquely bound delivery ID without exposing claim tokens."""
    import gsd_recovery

    store = gsd_recovery.open_project_store(options["state_dir"], project, profile=options["profile"])
    matches = []
    for ident in store.list_deliveries(owner=options["owner"], authorized=True):
        if options.get("delivery_id") is not None and ident != options["delivery_id"]:
            continue
        saved = store.get_delivery(ident, owner=options["owner"], authorized=True)
        if saved["approved_paths"] == sorted(set(approved)):
            matches.append(ident)
    if len(matches) != 1:
        raise ValueError("cannot identify a unique recovery delivery")
    return matches[0]
