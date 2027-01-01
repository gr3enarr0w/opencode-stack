"""Interactive, explicitly approved native GSD handoff through tracker #91."""

import argparse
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


def _preview(handoff, *, remote, branch, head, base_branch, base_oid, stdout):
    base = f"{base_branch} ({base_oid})" if base_oid is not None else base_branch
    print(f"Repository: {remote}\nHead: {branch} ({head})\nBase: {base}", file=stdout)
    print(f"Title: {handoff['title']}\n\n{handoff['body']}", file=stdout)


def main(argv=None, *, stdin=None, stdout=None, publisher=None):
    """Prepare a handoff or publish through a trusted conditional backend.

    A publisher's create_if_revisions operation must atomically enforce the
    head_oid and base_oid from the approved payload. GitHub's branch-name
    creation endpoint has no such contract, so the installed CLI prepares
    handoffs and replays recorded publications without opening new PRs.
    """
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
        gsd_recovery.validate_publication_target(args.remote, args.base)
        project = Path(args.project).resolve(strict=True)
        recovery = {
            "stateDir": args.state_dir, "profile": args.profile,
            "deliveryId": args.delivery_id,
        }
        binding = gsd_session.recovery_options(project, recovery)
        path = gsd_recovery.store_path(args.state_dir, project, profile=args.profile)
        if not path.is_file():
            raise ValueError("recovery delivery store does not exist")
        store = gsd_recovery.open_project_store(args.state_dir, project, profile=args.profile)
        owner, branch, head = binding["owner"], binding["branch"], binding["head"]
        delivery = store.get_delivery(args.delivery_id, owner=owner, authorized=True)
        if any(task["status"] == "active" for task in delivery["tasks"]):
            raise ValueError("active tasks require explicit reconciliation before handoff")
        if (delivery["branch"], delivery["head"]) != (branch, head):
            publication = delivery["publication"] or {}
            if publication.get("state") in ("publishing", "published", "denied"):
                raise ValueError("branch or commit changed after publication began; reconcile it first")
            print(f"Branch or commit changed: {delivery['branch']} ({delivery['head']}) -> "
                  f"{branch} ({head}). Revalidation invalidates prior task evidence.", file=stdout)
            print("Type revalidate to invalidate the old evidence: ", end="", file=stdout, flush=True)
            if stdin.readline().strip() != "revalidate":
                raise ValueError("branch revalidation was not confirmed")
            current = gsd_session.recovery_options(project, recovery)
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
            current = gsd_session.recovery_options(project, recovery)
            if ((current["branch"], current["head"]) != (branch, head)
                    or derive_revision_digest(project, delivery["approved_paths"]) != revision):
                raise ValueError("revision changed during independent review confirmation")
            store.record_review(args.delivery_id, reviewer=args.reviewer, status="approved",
                                owner=owner, authorized=True, branch=branch, head=head)
        existing = delivery["handoff"]
        revision = derive_revision_digest(project, delivery["approved_paths"])
        if existing and ((existing["branch"], existing["head"], existing["acceptance_revision"]) != (
                branch, head, revision) or "- Closes #455" in existing["body"]):
            if (delivery["publication"] or {}).get("state") in ("publishing", "published", "denied"):
                raise ValueError("prepared handoff is stale after publication began; reconcile it first")
            store.prepare_handoff(args.delivery_id, title=args.title, owner=owner, authorized=True,
                                  branch=branch, head=head, changes=existing["changes"],
                                  risks=existing["risks"], links=existing["links"],
                                  related_issues=existing["related_issues"])
        broker = approvals.ApprovalBroker(approvals.Containment(str(project)))
        session_id, request_id = str(uuid.uuid4()), str(uuid.uuid4())
        publication = store.get_delivery(args.delivery_id, owner=owner, authorized=True)["publication"] or {}
        replay = publication.get("state") in ("published", "publishing", "denied")
        base_oid = publication.get("base_oid") if replay else None
        create_if_revisions = getattr(publisher, "create_if_revisions", None)

        def publish(payload):
            current = gsd_session.recovery_options(project, recovery)
            if (current["branch"], current["head"]) != (branch, head):
                raise ValueError("Git revision changed before publication; reconcile the attempt")
            if not store.delivery_acceptance(args.delivery_id, owner=owner, authorized=True,
                                             branch=branch, head=head).accepted:
                raise ValueError("delivery evidence changed before publication; reconcile the attempt")
            if not callable(create_if_revisions) or (payload.get("head_oid"), payload.get("base_oid")) != (head, base_oid):
                raise ValueError("publication cannot enforce the approved Git revisions")
            return create_if_revisions(payload)

        common = dict(tracker=SimpleNamespace(repo=args.remote), project=project,
                      state_dir=args.state_dir, profile=args.profile,
                      delivery_id=args.delivery_id, owner=owner, authorized=True,
                      branch=branch, head=head, title=args.title, broker=broker,
                      session_id=session_id, request_id=request_id, forge=None,
                      remote=args.remote, base_branch=args.base, base_oid=base_oid)
        result = tracker_updates.resume_gsd_handoff(**common)
        if result.status == "prepared" or result.reason == "publication-inputs-required":
            handoff = store.get_delivery(args.delivery_id, owner=owner, authorized=True)["handoff"]
            preview = dict(remote=args.remote, branch=branch, head=head, base_branch=args.base, stdout=stdout)
            if not store.forge_enabled or not callable(create_if_revisions):
                _preview(handoff, base_oid=None, **preview)
                reason = ("no publisher can enforce the exact reviewed revisions" if store.forge_enabled
                          else "Forge publication is disabled in the work profile")
                print(f"gsd-handoff: prepared; publication paused: {reason}", file=stdout)
                return 2
            target = {"remote": args.remote, "head": branch, "base": args.base}
            base_oid = _preflight(target, head, project=project, approved_paths=delivery["approved_paths"])
            common.update(forge=SimpleNamespace(create_if_revisions=publish), base_oid=base_oid,
                          expected_handoff_digest=handoff["digest"])
            result = tracker_updates.resume_gsd_handoff(**common)
            if result.status == "approval_required":
                _preview(handoff, base_oid=base_oid, **preview)
                print("Type publish to approve this exact PR once; anything else denies: ", end="", file=stdout, flush=True)
                choice = "allow_once" if stdin.readline().strip() == "publish" else "reject"
                if choice == "allow_once":
                    current = gsd_session.recovery_options(project, recovery)
                    if (current["branch"], current["head"]) != (branch, head):
                        raise ValueError("Git revision changed after preview; revalidate before requesting approval")
                    if _preflight(target, head, project=project, approved_paths=delivery["approved_paths"]) != base_oid:
                        raise ValueError("remote base changed after preview; request a fresh approval")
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
