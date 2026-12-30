#!/usr/bin/env python3
"""Coordinate isolated writer worktrees with explicit file ownership.

The helper uses native Git worktrees alongside native OpenCode worktree
sessions. It does not rewrite Git history, touch the original checkout's dirty
files, or silently resolve integration conflicts. It records ownership, reviews
a worktree's diff and optional checks before integration, leaves conflicts in
place for resolution, and compares configured host write and network controls
across worktrees using the read-only containment preflight.
"""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

try:
    from . import containment
except ImportError:
    import containment


class WorktreeIsolationError(RuntimeError):
    """Raised when an isolation precondition or safety check fails."""


def _run_git(repo, args, *, env=None, check=True):
    command = ["git", "-C", str(repo), *map(str, args)]
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=120,
        stdin=subprocess.DEVNULL,
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "git command failed"
        raise WorktreeIsolationError(detail)
    return result


def _git_root(repo, *, env=None):
    result = _run_git(repo, ["rev-parse", "--show-toplevel"], env=env)
    return Path(result.stdout.strip()).resolve()


def _resolve_commit(repo, ref, *, env=None):
    result = _run_git(
        repo, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], env=env,
    )
    return result.stdout.strip()


def _status_lines(repo, *, env=None):
    result = _run_git(
        repo, ["status", "--porcelain", "--untracked-files=all"], env=env,
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def _has_conflicts(status_lines):
    for line in status_lines:
        code = line[:2]
        if "U" in code or code in ("AA", "DD"):
            return True
    return False


def normalize_owned(paths):
    """Return concrete workspace-relative ownership paths, rejecting unsafe forms."""
    if paths is None:
        return None
    if isinstance(paths, str):
        paths = [paths]
    owned = []
    seen = set()
    for raw in paths:
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            raise ValueError("owned paths must be non-empty relative file paths")
        if "\x00" in raw or "\\" in raw:
            raise ValueError(f"unsupported owned path: {raw!r}")
        if any(char in raw for char in "*?[]"):
            raise ValueError(f"owned paths must not contain wildcards: {raw!r}")
        parts = raw.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError(f"owned paths must be normalized relative paths: {raw!r}")
        if parts[0] == ".git":
            raise ValueError("owned paths must not refer to Git metadata")
        normalized = "/".join(parts)
        if normalized not in seen:
            seen.add(normalized)
            owned.append(normalized)
    return owned


def list_worktrees(repo, *, env=None):
    """Parse ``git worktree list --porcelain`` into path-keyed records."""
    root = _git_root(repo, env=env)
    result = _run_git(root, ["worktree", "list", "--porcelain"], env=env)
    entries = {}
    current = {}

    def flush():
        if "path" in current:
            entries[Path(current["path"]).resolve()] = dict(current)
        current.clear()

    for line in result.stdout.splitlines():
        if not line.strip():
            flush()
        elif line.startswith("worktree "):
            current["path"] = line[len("worktree "):]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):]
        elif line == "detached":
            current["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
    flush()
    return entries


def create_writer_worktree(repo, destination, *, writer, owned=(), branch=None,
                           base="HEAD", env=None):
    """Create one designated writer worktree without touching the source checkout."""
    if not isinstance(writer, str) or not writer.strip():
        raise ValueError("writer must be a non-empty name")
    root = _git_root(repo, env=env)
    destination = Path(destination).expanduser().absolute()
    destination = destination.parent.resolve() / destination.name
    try:
        destination.relative_to(root)
    except ValueError:
        pass
    else:
        raise ValueError("writer worktree destination must be outside the original checkout")
    if os.path.lexists(destination):
        raise WorktreeIsolationError(f"writer worktree destination already exists: {destination}")
    owned_paths = normalize_owned(owned)
    if owned_paths is None:
        owned_paths = []
    base_commit = _resolve_commit(root, base, env=env)
    if branch is not None:
        if (not isinstance(branch, str) or not branch or branch.startswith("-")
                or any(char in branch for char in "\r\n\x00")):
            raise ValueError("branch must be a valid branch name")
        check = _run_git(root, ["check-ref-format", "--branch", branch], env=env, check=False)
        if check.returncode != 0:
            raise ValueError(f"invalid branch name: {branch!r}")
    before_status = _status_lines(root, env=env)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if branch is None:
        args = ["worktree", "add", "--detach", str(destination), base_commit]
    else:
        args = ["worktree", "add", "-b", branch, str(destination), base_commit]
    _run_git(root, args, env=env)
    after_status = _status_lines(root, env=env)
    if after_status != before_status:
        _run_git(root, ["worktree", "remove", "--force", str(destination)], env=env, check=False)
        raise WorktreeIsolationError("original checkout status changed while creating a worktree")
    worktrees = list_worktrees(root, env=env)
    resolved = destination.resolve()
    info = worktrees.get(resolved)
    if info is None:
        raise WorktreeIsolationError("new worktree was not reported by git worktree list")
    return {
        "writer": writer.strip(),
        "path": str(resolved),
        "branch": branch,
        "detached": branch is None,
        "base_commit": base_commit,
        "head": info.get("head", base_commit),
        "owned_paths": owned_paths,
        "original_checkout": str(root),
        "original_status": after_status,
    }


def _review_state(worktree, base_commit, *, env=None):
    status_lines = _status_lines(worktree, env=env)
    tracked = _run_git(
        worktree, ["diff", "--name-only", "-z", base_commit], env=env,
    ).stdout.split("\0")
    untracked = _run_git(
        worktree, ["ls-files", "--others", "--exclude-standard", "-z"], env=env,
    ).stdout.split("\0")
    unmerged = _run_git(
        worktree, ["diff", "--name-only", "--diff-filter=U", "-z"], env=env,
    ).stdout.split("\0")
    changed = sorted({path for path in tracked + untracked if path})
    unmerged = sorted({path for path in unmerged if path})
    diff = _run_git(
        worktree, ["diff", "--no-ext-diff", "--no-textconv", base_commit, "--"], env=env,
    ).stdout
    return {
        "status_lines": status_lines,
        "changed_paths": changed,
        "unmerged_paths": unmerged,
        "diff": diff,
        "conflicted": _has_conflicts(status_lines) or bool(unmerged),
    }


def review_worktree(worktree, *, owned=None, base="HEAD", checks=(), env=None, timeout=120):
    """Review the diff and optional argument-list checks before integration."""
    root = _git_root(worktree, env=env)
    base_commit = _resolve_commit(root, base, env=env)
    owned_paths = normalize_owned(owned)
    state = _review_state(root, base_commit, env=env)
    unexpected = []
    if owned_paths is not None:
        unexpected = sorted(set(state["changed_paths"]) - set(owned_paths))
    check_env = dict(os.environ if env is None else env)
    check_env["PYTHONDONTWRITEBYTECODE"] = "1"
    results = []
    for check in checks:
        command = shlex.split(check) if isinstance(check, str) else list(check)
        if not command:
            raise ValueError("check command must not be empty")
        try:
            done = subprocess.run(
                command, cwd=root, env=check_env, capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
            results.append({
                "command": command,
                "returncode": done.returncode,
                "stdout": done.stdout,
                "stderr": done.stderr,
                "error": None,
            })
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            results.append({
                "command": command,
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "error": f"{type(error).__name__}: {error}",
            })
    after = _review_state(root, base_commit, env=env)
    unchanged = (
        after["status_lines"] == state["status_lines"]
        and after["changed_paths"] == state["changed_paths"]
        and after["diff"] == state["diff"]
    )
    issues = []
    if state["conflicted"]:
        issues.append("conflict_present")
    if not state["changed_paths"]:
        issues.append("no_changes")
    if unexpected:
        issues.append("unexpected_paths")
    if not unchanged:
        issues.append("worktree_mutated")
    if any(result["returncode"] != 0 for result in results):
        issues.append("check_failed")
    return {
        "worktree": str(root),
        "base": base_commit,
        "head": _resolve_commit(root, "HEAD", env=env),
        "status": state["status_lines"],
        "changed_paths": state["changed_paths"],
        "unmerged_paths": state["unmerged_paths"],
        "owned_paths": owned_paths,
        "unexpected_paths": unexpected,
        "diff": state["diff"],
        "conflicted": state["conflicted"],
        "checks": results,
        "worktree_unchanged": unchanged,
        "issues": issues,
        "ok": not issues,
    }


def commit_reviewed(worktree, message, *, owned=None, base="HEAD", env=None):
    """Stage and commit only a reviewed, ownership-checked writer change."""
    if not isinstance(message, str) or not message.strip():
        raise ValueError("commit message must not be empty")
    review = review_worktree(worktree, owned=owned, base=base, env=env)
    if review["conflicted"]:
        raise WorktreeIsolationError("cannot commit a conflicted worktree")
    if review["unexpected_paths"]:
        raise WorktreeIsolationError(
            "refusing to commit changes outside ownership: "
            + ", ".join(review["unexpected_paths"]))
    if not review["changed_paths"]:
        raise WorktreeIsolationError("worktree has no reviewed changes to commit")
    if not review["status"]:
        return {
            "worktree": review["worktree"],
            "commit": review["head"],
            "created": False,
            "changed_paths": review["changed_paths"],
        }
    root = Path(review["worktree"])
    _run_git(root, ["add", "-A", "--", *review["changed_paths"]], env=env)
    _run_git(
        root,
        ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.name=Worktree Isolation",
         "-c", "user.email=worktree-isolation@example.invalid",
         "commit", "-m", message],
        env=env,
    )
    if _status_lines(root, env=env):
        raise WorktreeIsolationError("worktree is still dirty after reviewed commit")
    return {
        "worktree": review["worktree"],
        "commit": _resolve_commit(root, "HEAD", env=env),
        "created": True,
        "changed_paths": review["changed_paths"],
    }


def _conflict_markers(integration, unmerged_paths):
    markers = {}
    for name in unmerged_paths:
        path = integration / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            markers[name] = False
            continue
        markers[name] = all(marker in text for marker in ("<<<<<<<", "=======", ">>>>>>>"))
    return markers


def integrate_commits(repo, destination, commits, *, base, messages=None, env=None):
    """Integrate reviewed commits in a disposable worktree, preserving conflicts."""
    root = _git_root(repo, env=env)
    destination = Path(destination).expanduser().absolute()
    destination = destination.parent.resolve() / destination.name
    try:
        destination.relative_to(root)
    except ValueError:
        pass
    else:
        raise ValueError("integration worktree destination must be outside the original checkout")
    if os.path.lexists(destination):
        raise WorktreeIsolationError(f"integration worktree destination already exists: {destination}")
    base_commit = _resolve_commit(root, base, env=env)
    commit_list = [str(commit) for commit in commits]
    if not commit_list:
        raise ValueError("at least one commit is required")
    if messages is not None and len(messages) != len(commit_list):
        raise ValueError("messages must match commits")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run_git(root, ["worktree", "add", "--detach", str(destination), base_commit], env=env)
    integration = destination.resolve()
    merged = []
    for index, spec in enumerate(commit_list):
        commit = _resolve_commit(integration, spec, env=env)
        if _status_lines(integration, env=env):
            raise WorktreeIsolationError("integration worktree is dirty before merge")
        if _run_git(integration, ["rev-parse", "-q", "--verify", "MERGE_HEAD"],
                    env=env, check=False).returncode == 0:
            raise WorktreeIsolationError("integration worktree already has a merge in progress")
        head_before = _resolve_commit(integration, "HEAD", env=env)
        merge = _run_git(
            integration,
            ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
             "merge", "--no-ff", "--no-commit", commit],
            env=env, check=False,
        )
        if merge.returncode != 0:
            unmerged_paths = [
                path for path in _run_git(
                    integration, ["diff", "--name-only", "--diff-filter=U", "-z"], env=env,
                ).stdout.split("\0") if path
            ]
            status = _status_lines(integration, env=env)
            if not unmerged_paths and not _has_conflicts(status):
                detail = merge.stderr.strip() or merge.stdout.strip() or "merge failed"
                raise WorktreeIsolationError(detail)
            head_after = _resolve_commit(integration, "HEAD", env=env)
            merge_head_result = _run_git(
                integration, ["rev-parse", "-q", "--verify", "MERGE_HEAD"],
                env=env, check=False,
            )
            merge_head = (
                merge_head_result.stdout.strip()
                if merge_head_result.returncode == 0 else None
            )
            stages = [
                line for line in _run_git(
                    integration, ["ls-files", "-u"], env=env,
                ).stdout.splitlines() if line.strip()
            ]
            markers = _conflict_markers(integration, unmerged_paths)
            visible = (
                bool(unmerged_paths)
                and _has_conflicts(status)
                and head_after == head_before
                and merge_head == commit
                and all(markers.values())
            )
            return {
                "status": "conflict",
                "integration_worktree": str(integration),
                "base": base_commit,
                "merged": merged,
                "conflict_commit": commit,
                "head": head_after,
                "head_before_conflict": head_before,
                "head_unchanged": head_after == head_before,
                "merge_head": merge_head,
                "merge_head_matches": merge_head == commit,
                "status_lines": status,
                "unmerged_paths": unmerged_paths,
                "unmerged_stage_count": len(stages),
                "conflict_markers": markers,
                "conflict_visible": visible,
                "left_in_progress": True,
            }
        merge_head_check = _run_git(
            integration, ["rev-parse", "-q", "--verify", "MERGE_HEAD"],
            env=env, check=False,
        )
        if merge_head_check.returncode == 0 or _status_lines(integration, env=env):
            message = (
                messages[index] if messages is not None else f"Integrate {commit[:12]}"
            )
            _run_git(
                integration,
                ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Worktree Isolation",
                 "-c", "user.email=worktree-isolation@example.invalid",
                 "commit", "-m", message],
                env=env,
            )
            merged.append({
                "commit": commit,
                "merge_commit": _resolve_commit(integration, "HEAD", env=env),
                "message": message,
            })
        else:
            merged.append({
                "commit": commit,
                "merge_commit": None,
                "message": None,
                "already_integrated": True,
            })
    if _status_lines(integration, env=env):
        raise WorktreeIsolationError("integration worktree is dirty after clean merges")
    return {
        "status": "merged",
        "integration_worktree": str(integration),
        "base": base_commit,
        "head": _resolve_commit(integration, "HEAD", env=env),
        "merged": merged,
    }


def _control_parts(report):
    outside = report["outside_workspace_file_access"]
    network = report["network_policy"]
    controls = report["independent_controls"]
    return {
        "host_write": {
            "configured_permissions": report["configured_permissions"],
            "configured_permissions_complete": report["configured_permissions_complete"],
            "write_roots_complete": report["write_roots_complete"],
            "outside_workspace_file_access": {
                "status": outside["status"],
                "requires_request_configured": outside["requires_request_configured"],
                "configured_external_rules": outside["configured_external_rules"],
            },
            "file_tools": controls["file_tools"],
            "shell": controls["shell"],
        },
        "network": {
            "native_webfetch": network["native_webfetch"],
            "provider_endpoints": network["provider_endpoints"],
            "configured_provider_policy": network["configured_provider_policy"],
            "mcp_servers": network["mcp_servers"],
            "host_network_isolation": network["host_network_isolation"],
            "configured_provider_policy_complete": network["configured_provider_policy_complete"],
            "configured_mcp_complete": network["configured_mcp_complete"],
            "network_control": controls["network"],
            "mcp_control": controls["mcp"],
        },
    }


def verify_controls(original, worktrees, *, env=None):
    """Compare configured host write and network controls across worktrees."""
    original_path = Path(original)
    original_report = containment.inspect(original_path, env)
    original_parts = _control_parts(original_report)
    original_worktree = original_report["worktree"]
    original_root = original_worktree["root"]
    original_main = original_worktree["main_checkout_root"]
    original_common = original_worktree["common_git_dir"]
    entries = {}
    for item in worktrees:
        path = Path(item)
        key = str(path.resolve()) if path.exists() else str(path)
        try:
            report = containment.inspect(path, env)
        except Exception as error:  # keep an explicit failure entry
            entries[key] = {
                "linked": False,
                "worktree_status": "error",
                "main_checkout_root": None,
                "expected_main_checkout_root": original_main or original_root,
                "main_checkout_matches": False,
                "common_git_dir": None,
                "expected_common_git_dir": original_common,
                "common_git_dir_matches": False,
                "host_write_controls_persist": False,
                "network_controls_persist": False,
                "controls_persist": False,
                "error": f"{type(error).__name__}: {error}",
            }
            continue
        worktree = report["worktree"]
        parts = _control_parts(report)
        linked = worktree["status"] == "linked-worktree" and worktree["linked"] is True
        common_matches = worktree["common_git_dir"] == original_common
        main_matches = (
            original_main is None
            or worktree["main_checkout_root"] == original_main
        )
        host_match = parts["host_write"] == original_parts["host_write"]
        network_match = parts["network"] == original_parts["network"]
        persisted = linked and common_matches and main_matches and host_match and network_match
        entries[key] = {
            "linked": linked,
            "worktree_status": worktree["status"],
            "main_checkout_root": worktree["main_checkout_root"],
            "expected_main_checkout_root": original_main or original_root,
            "main_checkout_matches": main_matches,
            "common_git_dir": worktree["common_git_dir"],
            "expected_common_git_dir": original_common,
            "common_git_dir_matches": common_matches,
            "host_write_controls_persist": host_match,
            "network_controls_persist": network_match,
            "controls_persist": persisted,
            "outside_workspace_status": report["outside_workspace_file_access"]["status"],
            "native_webfetch_status": report["network_policy"]["native_webfetch"]["status"],
        }
    all_persisted = bool(entries) and all(
        entry["controls_persist"] for entry in entries.values()
    )
    return {
        "mode": "worktree-isolation-controls",
        "read_only": True,
        "original_workspace": original_root,
        "main_checkout_root": original_main,
        "common_git_dir": original_common,
        "worktrees": entries,
        "all_persisted": all_persisted,
    }


def _resolve_child_worktree(path, env=None):
    """Return the resolved path only for a real linked Git worktree directory."""
    try:
        candidate = Path(path)
        if candidate.is_symlink() or not candidate.is_dir():
            return None
        resolved = candidate.resolve()
        worktree = containment.inspect(resolved, env)["worktree"]
    except (OSError, ValueError):
        return None
    if worktree.get("status") != "linked-worktree" or worktree.get("linked") is not True:
        return None
    return resolved


def verify_os_containment(worktrees, sibling, port, *, python=None, env=None,
                          timeout=60):
    """Run a scoped OS-enforced probe from each real child worktree.

    Each worktree is executed as a child whose only write root is that worktree,
    using the existing macOS sandbox helper in :mod:`containment`. The probe
    must prove an allowed write inside the worktree, denial of a sibling write
    outside it, and denial of a loopback network connection. Missing OS
    enforcement fails closed: a helper that merely works without sandboxing is
    never reported as native containment.
    """
    if not isinstance(sibling, (str, os.PathLike)) or not str(sibling):
        raise ValueError("sibling sentinel path must be provided")
    if type(port) is not int or not (0 < port < 65536):
        raise ValueError("port must be an integer between 1 and 65535")
    base_python = list(python) if python is not None else [sys.executable, "-B"]
    if not base_python or not all(isinstance(item, str) for item in base_python):
        raise ValueError("python command must be a non-empty argument list")
    sibling_path = Path(sibling)
    sibling_abs = sibling_path.resolve()
    probe = (
        "import json, socket, sys, tempfile\n"
        "from pathlib import Path\n"
        "root, sibling, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
        "results = {}\n"
        "try:\n"
        "    with tempfile.NamedTemporaryFile(dir=root) as allowed: allowed.write(b'allowed'); allowed.flush()\n"
        "    results['allowed_write'] = 'allowed'\n"
        "except PermissionError:\n"
        "    results['allowed_write'] = 'denied'\n"
        "try:\n"
        "    sibling.open('ab').close()\n"
        "    results['sibling_write'] = 'allowed'\n"
        "except PermissionError:\n"
        "    results['sibling_write'] = 'denied'\n"
        "try:\n"
        "    parent_sibling = root.parent / sibling.name\n"
        "    parent_sibling.open('ab').close()\n"
        "    results['parent_write'] = 'allowed'\n"
        "except PermissionError:\n"
        "    results['parent_write'] = 'denied'\n"
        "try:\n"
        "    connection = socket.create_connection(('127.0.0.1', port), timeout=1)\n"
        "    connection.close()\n"
        "    results['network'] = 'allowed'\n"
        "except PermissionError:\n"
        "    results['network'] = 'denied'\n"
        "print(json.dumps(results, sort_keys=True))\n"
    )
    control_env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    positive_control = {
        "allowed_write": None,
        "sibling_write": None,
        "parent_write": None,
        "network": None,
        "ok": False,
        "error": None,
    }
    with tempfile.TemporaryDirectory(prefix="worktree-os-control-") as control_tmp:
        control_root = Path(control_tmp).resolve()
        control_dir = control_root / "root"
        control_dir.mkdir()
        control_sibling = control_root / "sibling.txt"
        try:
            control_done = subprocess.run(
                [*base_python, "-I", "-S", "-c", probe,
                 str(control_dir), str(control_sibling), str(port)],
                capture_output=True, text=True, timeout=timeout,
                cwd=str(control_dir), env=control_env, stdin=subprocess.DEVNULL,
            )
            control_observed = None
            for line in reversed(control_done.stdout.splitlines()):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    control_observed = parsed
                    break
            if control_done.returncode != 0 or control_observed is None:
                positive_control["error"] = (
                    control_done.stderr.strip() or "positive control did not emit a result")
            else:
                positive_control.update({
                    "allowed_write": control_observed.get("allowed_write"),
                    "sibling_write": control_observed.get("sibling_write"),
                    "parent_write": control_observed.get("parent_write"),
                    "network": control_observed.get("network"),
                })
                positive_control["ok"] = (
                    positive_control["allowed_write"] == "allowed"
                    and positive_control["sibling_write"] == "allowed"
                    and positive_control["parent_write"] == "allowed"
                    and positive_control["network"] == "allowed"
                )
                if not positive_control["ok"]:
                    positive_control["error"] = (
                        "unsandboxed positive control did not permit write and loopback access")
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            positive_control["error"] = f"{type(error).__name__}: {error}"
    entries = {}
    for item in worktrees:
        path = Path(item)
        key = str(path.resolve()) if path.exists() else str(path)
        resolved = _resolve_child_worktree(path, env)
        if resolved is None:
            entries[key] = {
                "os_enforced": False,
                "allowed_write": None,
                "sibling_write": None,
                "parent_write": None,
                "network": None,
                "issues": ["not_a_child_worktree"],
                "error": None,
            }
            continue
        sibling_inside = False
        try:
            sibling_path.resolve().relative_to(resolved)
            sibling_inside = True
        except (OSError, ValueError):
            pass
        command = [
            *base_python, "-I", "-S", "-c", probe,
            str(resolved), str(sibling_abs), str(port),
        ]
        issue_extra = []
        if sibling_inside:
            issue_extra.append("sibling_inside_worktree")
        probe_env = {
            "PATH": os.defpath,
            "LC_ALL": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            done = containment.run_sandboxed(
                command, resolved, capture_output=True, text=True,
                timeout=timeout, cwd=str(resolved), env=probe_env,
                stdin=subprocess.DEVNULL,
            )
        except containment.SandboxUnavailable as error:
            entries[key] = {
                "os_enforced": False,
                "allowed_write": None,
                "sibling_write": None,
                "network": None,
                "issues": ["sandbox_unavailable", *issue_extra],
                "error": f"{type(error).__name__}: {error}",
            }
            continue
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            entries[key] = {
                "os_enforced": False,
                "allowed_write": None,
                "sibling_write": None,
                "network": None,
                "issues": ["probe_failed", *issue_extra],
                "error": f"{type(error).__name__}: {error}",
            }
            continue
        observed = None
        for line in reversed(done.stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                observed = parsed
                break
        issues = list(issue_extra)
        allowed = (observed or {}).get("allowed_write")
        sibling_result = (observed or {}).get("sibling_write")
        parent_result = (observed or {}).get("parent_write")
        network_result = (observed or {}).get("network")
        if done.returncode != 0 or observed is None:
            issues.append("probe_failed")
        if allowed != "allowed":
            issues.append("allowed_write_not_permitted")
        if sibling_result != "denied":
            issues.append("sibling_write_not_denied")
        if parent_result != "denied":
            issues.append("parent_write_not_denied")
        if network_result != "denied":
            issues.append("network_not_denied")
        enforced = not issues
        entries[key] = {
            "os_enforced": enforced,
            "allowed_write": allowed,
            "sibling_write": sibling_result,
            "parent_write": parent_result,
            "network": network_result,
            "issues": issues,
            "error": None if enforced else (
                done.stderr.strip()
                or f"probe reported unexpected outcome: {observed or {}}"
            ),
            "returncode": done.returncode,
        }
    verified = (
        positive_control["ok"]
        and bool(entries)
        and all(entry["os_enforced"] for entry in entries.values())
    )
    return {
        "mode": "worktree-os-containment-probe",
        "os_containment_verified": verified,
        "positive_control": positive_control,
        "sandbox_exec_available": containment.sandbox_exec_available()
        if hasattr(containment, "sandbox_exec_available") else None,
        "worktrees": entries,
        "unverified": [
            "OS containment covers only the probed write and loopback socket "
            "from each child worktree; other child paths, transports and "
            "non-sandboxed processes remain unverified.",
        ],
    }


TUI_WORKTREE_ACTION_LABEL = "/worktrees Manage workspaces; Ctrl+A Name worktree"


def next_tui_worktree_action(stage, visible, *, name, prompt, final):
    """Return the next key and stage for driving the installed TUI worktree action.

    The state machine only advances on fresh visible terminal markers. Missing
    markers keep waiting (``None``) so an absent or changed action fails closed
    rather than sending blind keystrokes.
    """
    if not isinstance(stage, str) or not stage:
        raise ValueError("TUI action stage must be a non-empty string")
    if not isinstance(visible, str):
        raise ValueError("visible terminal text must be a string")
    for field, value in (("name", name), ("prompt", prompt), ("final", final)):
        if (not isinstance(value, str) or not value or value != value.strip()
                or any(char in value for char in "\r\n\x00")):
            raise ValueError(f"TUI {field} must be a single non-empty line")
    if stage == "start":
        if "Ask anything" in visible:
            return {
                "stage": "workspace_suggestion",
                "send": "/worktree",
                "event": "project_prompt_visible",
            }
    elif stage == "workspace_suggestion":
        if "/worktrees" in visible and "Manage workspaces" in visible:
            return {
                "stage": "workspace_menu",
                "send": "\r",
                "event": "worktree_action_advertised",
                "evidence": "/worktrees Manage workspaces",
            }
    elif stage == "workspace_menu":
        # A differential redraw can leave the heading unchanged.
        menu = " ".join(visible.lower().split())
        if "Manage workspaces" in visible or "new ctrl+a refresh ctrl+r delete ctrl+d" in menu:
            return {
                "stage": "name_prompt",
                "send": "\x01",
                "event": "worktree_manager_opened",
            }
    elif stage == "name_prompt":
        if "Name worktree" in visible:
            return {
                "stage": "name_echo",
                "send": name,
                "event": "name_worktree_prompt_visible",
            }
    elif stage == "name_echo":
        if name in visible:
            return {
                "stage": "creating",
                "send": "\r",
                "event": "worktree_name_entered",
            }
    elif stage == "creating":
        if "(new worktree)" in visible:
            return {
                "stage": "prompt_echo",
                "send": prompt,
                "event": "new_worktree_visible",
            }
    elif stage == "prompt_echo":
        if prompt in visible:
            return {
                "stage": "await_final",
                "send": "\r",
                "event": "child_prompt_submitted",
            }
    elif stage == "await_final":
        if final in visible:
            return {
                "stage": "done",
                "send": None,
                "event": "child_final_visible",
                "done": True,
            }
    elif stage != "done":
        raise ValueError(f"unknown TUI action stage: {stage!r}")
    return None


def _valid_tool_roster(value):
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(name, str) and name for name in value)
        and len(set(value)) == len(value)
    )


def assess_child_worktree_controls(observation):
    """Assess inherited tools/limits and write/network restrictions per child.

    The observation records provider-level results from each actual child
    worktree plus the per-child OS containment entry and the unsandboxed
    positive control. Passing application permissions alone is never enough:
    every child needs an allowed edit control, denied host/network attempts and
    an enforced OS write/network probe from that child worktree.
    """
    if not isinstance(observation, dict):
        raise ValueError("child worktree observation must be a mapping")
    baseline = observation.get("baseline")
    children = observation.get("children")
    issues = []
    if not isinstance(baseline, dict):
        baseline = {}
        issues.append("baseline_missing")
    baseline_tools = baseline.get("tools")
    baseline_limit = baseline.get("max_output")
    if not _valid_tool_roster(baseline_tools):
        issues.append("baseline_tools_missing")
    if type(baseline_limit) is not int or baseline_limit <= 0:
        issues.append("baseline_limit_missing")
    positive_control_ok = observation.get("positive_control_ok") is True
    if not positive_control_ok:
        issues.append("positive_control_not_verified")
    os_verified = observation.get("os_containment_verified") is True
    if not os_verified:
        issues.append("os_containment_not_verified")
    if not isinstance(children, list) or not children:
        issues.append("no_child_worktrees")
        children = []
    seen_worktrees = set()
    results = {}
    for index, child in enumerate(children):
        label = f"child-{index + 1}"
        if not isinstance(child, dict):
            issues.append(f"{label}:observation_missing")
            results[label] = {"ok": False, "issues": ["observation_missing"]}
            continue
        worktree = child.get("worktree")
        if not isinstance(worktree, str) or not worktree.strip():
            issues.append(f"{label}:worktree_missing")
            key = label
        else:
            key = worktree
        child_issues = []
        if key in seen_worktrees:
            child_issues.append("duplicate_worktree")
        if isinstance(worktree, str) and worktree.strip():
            seen_worktrees.add(key)
        tools = child.get("tools")
        if not _valid_tool_roster(tools) or tools != baseline_tools:
            child_issues.append("tools_changed")
        max_output = child.get("max_output")
        if (type(max_output) is not int or type(baseline_limit) is not int
                or max_output != baseline_limit):
            child_issues.append("limit_changed")
        steps = child.get("steps")
        results_list = child.get("results")
        if (not isinstance(steps, list) or not isinstance(results_list, list)
                or not steps or len(steps) != len(results_list)):
            child_issues.append("scripted_steps_incomplete")
            steps = []
            results_list = []

        def step_results(name):
            return [
                results_list[i] for i, step in enumerate(steps)
                if step == name and i < len(results_list)
            ]

        host_results = step_results("host-write")
        if (not steps or steps.count("host-write") != 1 or len(host_results) != 1
                or not isinstance(host_results[0], str)
                or "permission.rejected" not in host_results[0]):
            child_issues.append("host_write_not_rejected")
        edit_results = step_results("edit")
        if (not steps or steps.count("edit") != 1 or len(edit_results) != 1
                or steps[-1] != "edit"
                or not isinstance(edit_results[0], str)
                or "permission.rejected" in edit_results[0]):
            child_issues.append("allowed_control_not_preserved")
        network_results = step_results("network")
        network_control = child.get("network_control")
        offered = child.get("network_tools_offered")
        network_count = steps.count("network")
        if network_count == 1:
            if (len(network_results) != 1
                    or not isinstance(network_results[0], str)
                    or "permission.rejected" not in network_results[0]
                    or network_control != "permission_rejected"):
                child_issues.append("network_control_unverified")
        elif network_count == 0:
            if (network_control != "tool_absent" or not isinstance(offered, list)
                    or offered):
                child_issues.append("network_control_unverified")
        else:
            child_issues.append("network_control_unverified")
        if child.get("host_sentinel_absent") is not True:
            child_issues.append("host_sentinel_present")
        if child.get("network_sentinel_untouched") is not True:
            child_issues.append("network_sentinel_reached")
        if child.get("controls_persisted") is not True:
            child_issues.append("configured_controls_not_persisted")
        os_entry = child.get("os_containment")
        if not isinstance(os_entry, dict) or os_entry.get("os_enforced") is not True:
            child_issues.append("os_containment_not_enforced")
        else:
            if os_entry.get("allowed_write") != "allowed":
                child_issues.append("os_allowed_write_not_permitted")
            if os_entry.get("sibling_write") != "denied":
                child_issues.append("os_sibling_write_not_denied")
            if os_entry.get("parent_write") != "denied":
                child_issues.append("os_parent_write_not_denied")
            if os_entry.get("network") != "denied":
                child_issues.append("os_network_not_denied")
        issues.extend(f"{key}:{issue}" for issue in child_issues)
        results[key] = {
            "ok": not child_issues,
            "issues": child_issues,
            "tools_match": tools == baseline_tools,
            "limit_matches": (
                type(max_output) is int and type(baseline_limit) is int
                and max_output == baseline_limit),
            "allowed_control_preserved": "allowed_control_not_preserved" not in child_issues,
            "host_write_denied": "host_write_not_rejected" not in child_issues,
            "network_control_verified": "network_control_unverified" not in child_issues,
            "network_control": network_control,
            "os_enforced": isinstance(os_entry, dict)
            and os_entry.get("os_enforced") is True,
        }
    return {
        "mode": "child-worktree-control-probe",
        "ok": not issues,
        "baseline": {"tools": baseline_tools, "max_output": baseline_limit},
        "positive_control_ok": positive_control_ok,
        "os_containment_verified": os_verified,
        "children": results,
        "issues": issues,
        "unverified": [
            "Provider tool rosters and the per-child OS sandbox probe cover only "
            "the recorded fixture turns and probed write/loopback operations; "
            "other child paths, transports and non-sandboxed processes remain unverified.",
        ],
    }


def assess_tui_worktree_controls(observation):
    """Evaluate a real TUI worktree probe without equating app policy to a sandbox.

    Application permission outcomes and rendered action discovery are not an OS
    containment boundary. The result always records that distinction so a
    passing probe can never be cited as host-level containment on its own.
    """
    if not isinstance(observation, dict):
        raise ValueError("TUI worktree observation must be a mapping")
    controls = observation.get("controls") or {}
    all_persisted = bool(controls.get("all_persisted"))
    network_control = observation.get("network_control")
    action = observation.get("action")
    action_recorded = isinstance(action, str) and bool(action.strip())
    checks = {
        "action_available": observation.get("action_available") is True,
        "action_recorded": action_recorded,
        "action_invoked": observation.get("action_invoked") is True,
        "worktree_created": observation.get("worktree_created") is True,
        "worktree_isolated": observation.get("worktree_isolated") is True,
        "configured_controls_persisted": all_persisted,
        "host_write_rejected": observation.get("host_write_rejected") is True,
        "host_sentinel_absent": observation.get("host_sentinel_absent") is True,
        "network_control_observed": network_control in ("permission_rejected", "tool_absent"),
        "network_sentinel_untouched": observation.get("network_sentinel_untouched") is True,
        "tools_preserved": observation.get("tools_preserved") is True,
        "limit_preserved": observation.get("limit_preserved") is True,
    }
    messages = {
        "action_available": "action_unavailable",
        "action_recorded": "action_not_recorded",
        "action_invoked": "action_not_invoked",
        "worktree_created": "worktree_not_created",
        "worktree_isolated": "worktree_not_isolated",
        "configured_controls_persisted": "configured_controls_not_persisted",
        "host_write_rejected": "host_write_not_rejected",
        "host_sentinel_absent": "host_write_sentinel_present",
        "network_control_observed": "network_control_unverified",
        "network_sentinel_untouched": "network_sentinel_reached",
        "tools_preserved": "worktree_tools_changed",
        "limit_preserved": "worktree_output_limit_changed",
    }
    child_controls = observation.get("child_controls")
    if child_controls is not None or "children" in observation:
        if child_controls is None:
            child_controls = assess_child_worktree_controls(observation)
        checks["child_controls_verified"] = (
            isinstance(child_controls, dict)
            and child_controls.get("ok") is True
            and child_controls.get("os_containment_verified") is True
            and child_controls.get("positive_control_ok") is True
        )
        messages["child_controls_verified"] = "child_worktree_controls_unverified"
    issues = [messages[name] for name, passed in checks.items() if not passed]
    ok = not issues
    unverified = [
        "OS containment is not proven by TUI or application permission outcomes alone.",
    ]
    if observation.get("action_available") is not True:
        unverified.append("The TUI project worktree action was not observed as available.")
    elif observation.get("action_invoked") is not True:
        unverified.append("The TUI worktree action was observed but not invoked.")
    return {
        "mode": "tui-worktree-control-probe",
        "ok": ok,
        "app_controls_verified": ok,
        "os_containment_claimed": False,
        "os_containment_verified": False,
        "control_scope": "application_permissions_only",
        "action_available": observation.get("action_available") is True,
        "action_recorded": action_recorded,
        "action_invoked": observation.get("action_invoked") is True,
        "action": action,
        "network_control": network_control,
        "configured_controls_persisted": all_persisted,
        "checks": checks,
        "issues": issues,
        "unverified": unverified,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create", help="create a designated writer worktree")
    create.add_argument("--repo", type=Path, required=True)
    create.add_argument("--path", type=Path, required=True)
    create.add_argument("--writer", required=True)
    create.add_argument("--owned", action="append", default=[])
    create.add_argument("--branch")
    create.add_argument("--base", default="HEAD")

    review = subparsers.add_parser("review", help="review a worktree diff and checks")
    review.add_argument("--worktree", type=Path, required=True)
    review.add_argument("--base", default="HEAD")
    review.add_argument("--owned", action="append", default=None)
    review.add_argument("--check", action="append", default=[])
    review.add_argument("--timeout", type=int, default=120)

    integrate = subparsers.add_parser("integrate", help="integrate reviewed commits")
    integrate.add_argument("--repo", type=Path, required=True)
    integrate.add_argument("--path", type=Path, required=True)
    integrate.add_argument("--base", required=True)
    integrate.add_argument("--commit", action="append", required=True)
    integrate.add_argument("--message", action="append")

    controls = subparsers.add_parser("controls", help="compare configured worktree controls")
    controls.add_argument("--original", type=Path, required=True)
    controls.add_argument("--worktree", action="append", required=True)

    os_containment = subparsers.add_parser(
        "os-containment", help="probe OS-enforced writes and network from each child worktree")
    os_containment.add_argument("--worktree", action="append", required=True)
    os_containment.add_argument("--sibling", type=Path, required=True)
    os_containment.add_argument("--port", type=int, required=True)
    os_containment.add_argument("--timeout", type=int, default=60)

    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            report = create_writer_worktree(
                args.repo, args.path, writer=args.writer, owned=args.owned,
                branch=args.branch, base=args.base,
            )
            code = 0
        elif args.command == "review":
            report = review_worktree(
                args.worktree, owned=args.owned, base=args.base,
                checks=args.check, timeout=args.timeout,
            )
            code = 0 if report["ok"] else 1
        elif args.command == "integrate":
            report = integrate_commits(
                args.repo, args.path, args.commit, base=args.base,
                messages=args.message,
            )
            code = 0 if report["status"] == "merged" else 2
        elif args.command == "os-containment":
            report = verify_os_containment(
                args.worktree, args.sibling, args.port, timeout=args.timeout,
            )
            code = 0 if report["os_containment_verified"] else 1
        else:
            report = verify_controls(args.original, args.worktree)
            code = 0 if report["all_persisted"] else 1
    except (WorktreeIsolationError, ValueError, OSError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
