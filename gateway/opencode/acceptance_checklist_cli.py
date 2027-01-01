"""Operator entry point for freezing and reviewing the existing delivery checklist."""

import argparse
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

GATEWAY = str(Path(__file__).resolve().parents[1])
if GATEWAY not in sys.path:
    sys.path.insert(0, GATEWAY)

import acceptance_checklist as checklist
from gsd_intake import IntakePath, route_request
from gsd_recovery import RecoveryConflict, open_project_store
from reconcile_tracker import ReconcileError, number, unique_object
from tracker_updates import deposit_frozen_acceptance


def _load(path):
    with path.open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("checklist input exceeds size limit")
    return json.loads(raw, object_pairs_hook=unique_object)


def _setup_store(args):
    project = args.project.resolve(strict=True)
    state = args.state_dir
    if not state.is_absolute() or state.resolve() != state or state == project or project in state.parents:
        raise ValueError("state directory must be canonical, absolute, and outside the project")
    return open_project_store(state, project, profile=args.profile)


def _intake(args, payload, owner, tracker_factory):
    if not isinstance(payload, dict) or not isinstance(payload.get("request"), dict):
        raise ValueError("intake needs a structured routing request")
    route = route_request(payload["request"])
    if route.path in (IntakePath.ADVICE, IntakePath.CLARIFY):
        return {"route": route.path.value, "reason": route.reason, "clarification": route.clarification}
    reuse = "reuse_checklist_id" in payload
    fields = "request repo issue reuse_checklist_id" if reuse else "request repo issue bindings"
    checklist._fields(payload, fields, "tracked intake")
    repo, issue_id = payload["repo"], payload["issue"]
    if not isinstance(repo, str) or not checklist.REPO.fullmatch(repo) or not number(issue_id):
        raise ValueError("invalid tracked issue identity")
    project = args.project.resolve(strict=True)
    tracker = tracker_factory(project, repo.lower())
    issue = tracker.api(f"issues/{issue_id}")
    if issue.get("number") != issue_id:
        raise ValueError("tracker returned another issue")
    store = _setup_store(args)
    if reuse:
        ident = payload["reuse_checklist_id"]
        frozen, target, _ = store.acceptance_checklist_state(
            ident, owner=owner, authorized=True,
        )
        if frozen["repo"] != repo.lower() or frozen["route"] != route.path or target.outside_scope:
            raise checklist.ChecklistConflict("saved bindings do not match the approved scope and intake route")
        checklist.require_current_issue(frozen, issue)
        return {"checklist_id": ident, "frozen": frozen}
    frozen = checklist.freeze_issue(repo, issue, payload["bindings"], payload["request"],
                                    base=checklist.resolve_revision(project, "HEAD"))
    checklist_id = store.freeze_acceptance(frozen, owner=owner, authorized=True)
    return {"checklist_id": checklist_id, "frozen": frozen}


def _current(store, checklist_id, owner, revision, tracker_factory):
    frozen, target, review = store.acceptance_checklist_state(
        checklist_id, owner=owner, authorized=True, revision=revision,
    )
    tracker = tracker_factory(store.root, frozen["repo"])
    issue = tracker.api(f"issues/{frozen['issue']}")
    checklist.require_current_issue(frozen, issue)
    return frozen, target, review, tracker, issue


def _status(checklist_id, frozen, target, review):
    verdicts = checklist.evaluate(frozen, target, review)
    return {
        "checklist_id": checklist_id, "issue": frozen["issue"], "issue_snapshot": frozen["snapshot"],
        "route": frozen["route"], "revision": target.revision, "diff_digest": target.diff_digest,
        "changed_paths": target.changed_paths, "outside_scope": target.outside_scope,
        "scoped_revisions": target.scopes, "criteria": verdicts,
        "complete": all(row["status"] == "pass" for row in verdicts),
    }


def main(argv=None, *, stdin=None, stdout=None, stderr=None, tracker_factory=None):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    tracker_factory = checklist.configured_tracker if tracker_factory is None else tracker_factory

    parser = argparse.ArgumentParser(prog="opencode-stack acceptance")
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--profile", choices=("work", "personal"), default="work")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("intake").add_argument("input", type=Path)
    for command in ("status", "review", "deposit"):
        operation = commands.add_parser(command)
        operation.add_argument("checklist_id")
        operation.add_argument("--revision", default="HEAD")
        if command == "review":
            operation.add_argument("input", type=Path)
    args = parser.parse_args(argv)
    owner = pwd.getpwuid(os.getuid()).pw_name
    try:
        if args.command == "intake":
            result = _intake(args, _load(args.input), owner, tracker_factory)
        else:
            store = _setup_store(args)
            frozen, target, review, tracker, issue = _current(
                store, args.checklist_id, owner, args.revision, tracker_factory,
            )
            if args.command == "status":
                result = _status(args.checklist_id, frozen, target, review)
            elif args.command == "review":
                if not stdin.isatty():
                    raise PermissionError("record the independent BMAD review from the operator terminal")
                report = _load(args.input)
                if not isinstance(report, dict) or report.get("revision") != target.revision:
                    raise ValueError("BMAD review does not match the requested revision")
                result = {"criteria": store.record_checklist_review(
                    args.checklist_id, issue, report, owner=owner, authorized=True,
                )}
            else:
                result = deposit_frozen_acceptance(
                    tracker, store, args.checklist_id, target.revision,
                    owner=owner, authorized=True,
                )
        print(json.dumps(result, sort_keys=True), file=stdout)
        return 0
    except (KeyError, TypeError, OSError, ValueError, RecoveryConflict) as error:
        if isinstance(error, (TypeError, KeyError, OSError)) and not isinstance(error, PermissionError):
            error = "checklist input or private project state is unavailable"
        print(f"acceptance: {error}", file=stderr)
        return 3
    except (ReconcileError, subprocess.SubprocessError):
        print("acceptance: unable to verify the requested tracker or Git revision", file=stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
