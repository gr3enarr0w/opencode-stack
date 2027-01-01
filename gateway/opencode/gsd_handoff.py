"""Interactive, explicitly approved native GSD handoff through tracker #91."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import quote
import uuid

GATEWAY = Path(__file__).resolve().parent.parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

import approvals
from delivery_revision import derive_revision_digest
import gsd_recovery
import gsd_session
import tracker_updates


def _preflight(payload, expected_head, *, project, approved_paths):
    """Check remote revisions and the complete PR file scope without writes."""
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_HOST="github.com")
    remote_head = subprocess.run(
        ["gh", "api", f"repos/{payload['remote']}/commits/{quote(payload['head'], safe='')}",
         "--jq", ".sha"], text=True, capture_output=True, check=True, timeout=30, env=env,
    ).stdout.strip()
    if remote_head != expected_head:
        raise ValueError("remote branch does not match the reviewed commit")
    base_head = subprocess.run(
        ["gh", "api", f"repos/{payload['remote']}/commits/{quote(payload['base'], safe='')}",
         "--jq", ".sha"], text=True, capture_output=True, check=True, timeout=30, env=env,
    ).stdout.strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_head):
        raise ValueError("remote base revision is unavailable")
    git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    merge_base = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(project), "merge-base", base_head, expected_head],
        env=git_env, text=True, capture_output=True, check=True, timeout=30,
    ).stdout.strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", merge_base):
        raise ValueError("cannot verify the PR base")
    changes = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(project), "diff", "--no-ext-diff",
         "--no-renames", "--name-only", "-z", merge_base, expected_head, "--"],
        env=git_env, text=True, capture_output=True, check=True, timeout=30,
    ).stdout.split("\0")
    if set(filter(None, changes)) - set(approved_paths):
        raise ValueError("PR includes files outside the approved scope")
    return base_head


def _publish(payload, expected_head, *, project, approved_paths):
    """Recheck after approval, then create and verify the claimed PR."""
    try:
        base_head = _preflight(payload, expected_head, project=project, approved_paths=approved_paths)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("publication preflight changed; reconcile the in-flight attempt") from None
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_HOST="github.com")
    result = subprocess.run(
        ["gh", "pr", "create", "--repo", payload["remote"], "--head", payload["head"],
         "--base", payload["base"], "--title", payload["title"], "--body", payload["body"]],
        text=True, capture_output=True, check=True, timeout=120, env=env,
    )
    url = result.stdout.strip()
    match = re.fullmatch(r"https://github\.com/([^/]+)/([^/]+)/pull/([1-9][0-9]*)", url)
    if not match or f"{match.group(1)}/{match.group(2)}".casefold() != payload["remote"].casefold():
        raise ValueError("publisher did not return a single PR URL; reconcile the attempt")
    number = int(match.group(3))
    view = subprocess.run(
        ["gh", "pr", "view", str(number), "--repo", payload["remote"], "--json",
         "number,url,title,headRefName,headRefOid,baseRefName,baseRefOid"],
        text=True, capture_output=True, check=True, timeout=30, env=env,
    )
    try:
        observed = json.loads(view.stdout)
    except (TypeError, ValueError):
        raise ValueError("published PR could not be verified; reconcile the attempt") from None
    expected = {"number": number, "url": url, "title": payload["title"],
                "headRefName": payload["head"], "headRefOid": expected_head,
                "baseRefName": payload["base"], "baseRefOid": base_head}
    if not isinstance(observed, dict) or any(observed.get(key) != value for key, value in expected.items()):
        raise ValueError("published PR differs from the approved handoff; reconcile the attempt")
    return {"number": number, "url": url}


def main(argv=None, *, stdin=None, stdout=None, publisher=None):
    parser = argparse.ArgumentParser(prog="opencode-stack gsd-handoff")
    parser.add_argument("--project", default=os.getcwd())
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--profile", choices=("work", "personal"), required=True)
    parser.add_argument("--delivery-id", required=True)
    parser.add_argument("--remote", required=True, help="approved owner/repository")
    parser.add_argument("--base", default="main")
    parser.add_argument("--title", required=True)
    parser.add_argument("--reviewer", help="independent reviewer whose approval you have verified")
    args = parser.parse_args(argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    if not stdin.isatty() or not stdout.isatty():
        print("gsd-handoff: an interactive terminal is required", file=stdout)
        return 2
    try:
        project = Path(args.project).resolve(strict=True)
        binding = gsd_session.recovery_options(project, {
            "stateDir": args.state_dir, "profile": args.profile,
            "deliveryId": args.delivery_id,
        })
        path = gsd_recovery.store_path(args.state_dir, project, profile=args.profile)
        if not path.is_file():
            raise ValueError("recovery delivery store does not exist")
        store = gsd_recovery.open_project_store(args.state_dir, project, profile=args.profile)
        owner, branch, head = binding["owner"], binding["branch"], binding["head"]
        delivery = store.get_delivery(args.delivery_id, owner=owner, authorized=True)
        if any(task["status"] == "active" for task in delivery["tasks"]):
            raise ValueError("active tasks require explicit reconciliation before handoff")
        if (delivery["branch"], delivery["head"]) != (branch, head):
            if delivery["publication"] is not None:
                raise ValueError("branch or commit changed after publication began; reconcile it first")
            print(f"Branch or commit changed: {delivery['branch']} ({delivery['head']}) -> "
                  f"{branch} ({head}). Revalidation invalidates prior task evidence.", file=stdout)
            print("Type revalidate to invalidate the old evidence: ", end="", file=stdout, flush=True)
            if stdin.readline().strip() != "revalidate":
                raise ValueError("branch revalidation was not confirmed")
            current = gsd_session.recovery_options(project, {
                "stateDir": args.state_dir, "profile": args.profile, "deliveryId": args.delivery_id})
            if (current["branch"], current["head"]) != (branch, head):
                raise ValueError("branch or commit changed during revalidation confirmation")
            report = store.revalidate(args.delivery_id, owner=owner, authorized=True,
                                      branch=branch, head=head, require_inactive=True)
            print("gsd-handoff: revalidated; rerun invalidated tasks: " +
                  (", ".join(report.invalidated) or "none"), file=stdout)
            return 2
        if delivery["handoff"] and delivery["handoff"]["title"] != args.title:
            raise ValueError("the prepared handoff has a different title")
        # Revalidate first so a changed file cannot reuse stale evidence.
        store.revalidate(args.delivery_id, owner=owner, authorized=True, branch=branch, head=head,
                         require_inactive=True)
        git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        status = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(project), "status", "--porcelain=v1",
             "--untracked-files=all", "--", *delivery["approved_paths"]],
            env=git_env, text=True, capture_output=True, check=True, timeout=10,
        )
        if status.stdout:
            raise ValueError("approved files have uncommitted changes; the PR would omit them")
        acceptance = store.delivery_acceptance(
            args.delivery_id, owner=owner, authorized=True, branch=branch, head=head)
        if args.reviewer and acceptance.gaps and all(gap.name == "review" for gap in acceptance.gaps):
            revision = derive_revision_digest(project, delivery["approved_paths"])
            print(f"Independent reviewer: {args.reviewer}\nCommit: {head}\nScoped revision: {revision}", file=stdout)
            print("Approved paths: " + ", ".join(delivery["approved_paths"]), file=stdout)
            for task in delivery["tasks"]:
                print(f"  {task['id']}: {task['status']}; checks: {', '.join(task['task']['checks'])}", file=stdout)
                for requirement in task["task"]["source_requirements"]:
                    print(f"    requirement: {requirement}", file=stdout)
            print("Confirm this reviewer independently approved these requirements and current files. "
                  "Type record-review to record that approval: ", end="", file=stdout, flush=True)
            if stdin.readline().strip() != "record-review":
                raise ValueError("independent review was not confirmed")
            current = gsd_session.recovery_options(project, {
                "stateDir": args.state_dir, "profile": args.profile, "deliveryId": args.delivery_id})
            if ((current["branch"], current["head"]) != (branch, head)
                    or derive_revision_digest(project, delivery["approved_paths"]) != revision):
                raise ValueError("revision changed during independent review confirmation")
            store.record_review(args.delivery_id, reviewer=args.reviewer, status="approved",
                                owner=owner, authorized=True, branch=branch, head=head)
        existing = delivery["handoff"]
        revision = derive_revision_digest(project, delivery["approved_paths"])
        if existing and ((existing["branch"], existing["head"], existing["acceptance_revision"]) != (
                branch, head, revision) or "- Closes #455" in existing["body"]):
            if delivery["publication"] is not None:
                raise ValueError("prepared handoff is stale after publication began; reconcile it first")
            store.prepare_handoff(args.delivery_id, title=args.title, owner=owner, authorized=True,
                                  branch=branch, head=head, changes=existing["changes"],
                                  risks=existing["risks"], links=existing["links"],
                                  related_issues=existing["related_issues"])
        broker = approvals.ApprovalBroker(approvals.Containment(str(project)))
        session_id, request_id = str(uuid.uuid4()), str(uuid.uuid4())
        def publish(payload):
            current = gsd_session.recovery_options(project, {
                "stateDir": args.state_dir, "profile": args.profile,
                "deliveryId": args.delivery_id,
            })
            if (current["branch"], current["head"]) != (branch, head):
                raise ValueError("Git revision changed before publication; reconcile the attempt")
            if not store.delivery_acceptance(args.delivery_id, owner=owner, authorized=True,
                                             branch=branch, head=head).accepted:
                raise ValueError("delivery evidence changed before publication; reconcile the attempt")
            return (publisher(payload) if publisher is not None else
                    _publish(payload, head, project=project, approved_paths=delivery["approved_paths"]))
        common = dict(tracker=SimpleNamespace(repo=args.remote), project=project,
                      state_dir=args.state_dir, profile=args.profile,
                      delivery_id=args.delivery_id, owner=owner, authorized=True,
                      branch=branch, head=head, title=args.title, broker=broker,
                      session_id=session_id, request_id=request_id, forge=publish,
                      remote=args.remote, base_branch=args.base)
        result = tracker_updates.resume_gsd_handoff(**common)
        if result.status == "prepared":
            result = tracker_updates.resume_gsd_handoff(**common)
        saved = store.get_delivery(args.delivery_id, owner=owner, authorized=True)
        handoff = saved.get("handoff")
        if result.status == "approval_required":
            # Refuse a known-invalid PR before creating the durable effect
            # claim. The publisher repeats this check after approval to catch
            # a branch move between preview and creation.
            if publisher is None:
                _preflight({"remote": args.remote, "head": branch, "base": args.base}, head,
                           project=project, approved_paths=delivery["approved_paths"])
            print(f"Repository: {args.remote}\nHead: {branch} ({head})\nBase: {args.base}", file=stdout)
            print(f"Title: {handoff['title']}\n\n{handoff['body']}", file=stdout)
            print("Type publish to approve this exact PR once; anything else denies: ", end="", file=stdout, flush=True)
            choice = "allow_once" if stdin.readline().strip() == "publish" else "reject"
            broker.resolve(result.approval["decision_id"], choice)
            result = tracker_updates.resume_gsd_handoff(**common)
        print(f"gsd-handoff: {result.status}" + (f" ({result.reason})" if result.reason else ""), file=stdout)
        for gap in result.gaps:
            print(f"  {gap.name}: {gap.reason}", file=stdout)
        if result.pr:
            print(result.pr["url"], file=stdout)
        return 0 if result.status in ("published", "already_published") else 2
    except subprocess.SubprocessError:
        print("gsd-handoff: paused: a Git or GitHub command failed; inspect the publication state before retrying", file=stdout)
        return 2
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"gsd-handoff: paused: {exc}", file=stdout)
        return 2
