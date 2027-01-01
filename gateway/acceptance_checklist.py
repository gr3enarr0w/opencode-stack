"""Freeze tracked acceptance at intake and evaluate independent delivery receipts."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

if __package__:
    from .gsd_intake import IntakePath, route_request, source_key
    from .reconcile_tracker import REPO, Tracker, issue_snapshot, sha, sha256_string
else:
    from gsd_intake import IntakePath, route_request, source_key
    from reconcile_tracker import REPO, Tracker, issue_snapshot, sha, sha256_string


class ChecklistConflict(ValueError):
    """The observed plan, scope, or evidence no longer matches the freeze."""


HEADING = re.compile(r"^(#{1,6}) +(.*?)\s*#*\s*$")
BULLET = re.compile(r"^(?:[-*+] |[1-9][0-9]*[.)] )(?:\[[ xX]\] )?(\S.*)$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
SURFACES = frozenset((
    "unit", "terminal_fixture", "installed_tui", "real_desktop_gui",
    "deployed_service", "live_service", "repository",
))
STATUSES = frozenset(("pass", "fail", "blocked", "skipped", "collected", "claim"))


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()


def _fields(value, keys, label):
    if not isinstance(value, dict) or value.keys() != set(keys.split()):
        raise ValueError(f"invalid {label}")


def _string(value):
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _strings(values, *, nonempty=False):
    return (isinstance(values, list) and (values or not nonempty)
            and all(map(_string, values)) and len(set(values)) == len(values))


def _paths(paths):
    return (_strings(paths, nonempty=True) and all(
        not set(path) & set("\\\r\n") and not path.startswith("/")
        and all(part not in ("", ".", "..") and part.casefold() != ".git"
                for part in path.split("/")) for path in paths
    ))


def original_criteria(body):
    """Read ordered top-level bullets exclusively from the acceptance section."""
    if not isinstance(body, str):
        raise ValueError("tracked issue has no body")
    result = {}
    level = None
    sections = 0
    fence = None
    previous = None
    continuation = False
    for number, line in enumerate(body.splitlines(), 1):
        fence_match = FENCE.match(line)
        if fence_match:
            marker = fence_match[1]
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not line[fence_match.end():].strip():
                fence = None
            continue
        if fence is not None:
            if level is not None:
                raise ValueError("ambiguous fenced content in acceptance criteria")
            continue
        heading = HEADING.fullmatch(line)
        if heading and (level is None or len(heading[1]) <= level):
            level = None
            if heading[2].strip().casefold() in ("acceptance", "acceptance criteria"):
                sections += 1
                level = len(heading[1])
                previous = None
                continuation = False
            continue
        bullet = BULLET.fullmatch(line)
        if level is not None and bullet:
            result[number] = bullet[1]
            previous = number
            continuation = True
        elif level is not None and line.strip():
            if previous is None or (not continuation and not line.startswith("  ")):
                raise ValueError("ambiguous acceptance criteria; identify the original list before execution")
            result[previous] += " " + line.strip()
            continuation = True
        elif level is not None:
            continuation = False
    if sections != 1 or not result:
        raise ValueError("tracked issue needs one explicit acceptance section")
    return result


def _source(repo, issue):
    return source_key("forge", f"https://github.com/{repo}", str(issue))


def _criterion_id(repo, issue, snapshot, line):
    return f"{_source(repo, issue)}:{snapshot}:{line}"


def _requirements(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("criterion requires evidence")
    names = set()
    for need in rows:
        _fields(need, "source surface version service", "required evidence")
        if (not _string(need["source"]) or need["source"] in names
                or not _string(need["surface"]) or need["surface"] not in SURFACES
                or (need["version"] is not None and not _string(need["version"]))
                or (need["service"] is not None and not _string(need["service"]))
                or (need["surface"] in ("installed_tui", "real_desktop_gui") and need["version"] is None)
                or (need["surface"] in ("deployed_service", "live_service")
                    and (need["service"] is None or need["version"] is None))):
            raise ValueError("invalid required evidence binding")
        names.add(need["source"])


def freeze_issue(repo, issue, bindings, request, *, base):
    """Pair every original line with approved, explicit check and evidence bindings."""
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
        raise ValueError("invalid tracked repository")
    repo = repo.lower()
    snapshot = issue_snapshot(issue)
    if snapshot["state"] != "open":
        raise ChecklistConflict("tracked issue is not open")
    route = route_request(request)
    if route.path in (IntakePath.ADVICE, IntakePath.CLARIFY):
        return {"route": route.path.value, "reason": route.reason, "clarification": route.clarification}
    original = original_criteria(issue["body"])
    if not isinstance(bindings, list):
        raise ValueError("invalid criterion bindings")
    by_line = {}
    for binding in bindings:
        _fields(binding, "line check expected paths depends_on evidence", "criterion binding")
        line = binding["line"]
        if type(line) is not int or line not in original or line in by_line:
            raise ChecklistConflict("each frozen source line requires one binding")
        by_line[line] = binding
    if set(by_line) != set(original):
        raise ChecklistConflict("each frozen source line requires one binding")
    issue_id = snapshot["number"]
    revision = snapshot["snapshot"]
    criteria = []
    for line, text in original.items():
        row = by_line[line]
        deps = row["depends_on"]
        if (not isinstance(deps, list) or not all(type(dep) is int and dep in original for dep in deps)):
            raise ValueError("criterion dependency must name an original acceptance line")
        criteria.append(dict(
            row, id=_criterion_id(repo, issue_id, revision, line), text=text,
            depends_on=[_criterion_id(repo, issue_id, revision, dep) for dep in deps],
        ))
    frozen = {
        "repo": repo, "issue": issue_id, "snapshot": revision, "updated_at": snapshot["updated_at"],
        "base": base, "route": route.path.value, "criteria": criteria,
    }
    validate_checklist(frozen)
    return frozen


def ordered_criteria(criteria):
    waiting = {row["id"]: row for row in criteria}
    order = []
    while waiting:
        ready = [row for row in waiting.values() if not set(row["depends_on"]) & waiting.keys()]
        if not ready:
            raise ChecklistConflict("acceptance dependencies contain a cycle")
        for row in ready:
            order.append(waiting.pop(row["id"]))
    return order


def validate_checklist(frozen):
    _fields(frozen, "repo issue snapshot updated_at base route criteria", "frozen checklist")
    repo, issue, snapshot = frozen["repo"], frozen["issue"], frozen["snapshot"]
    if (not isinstance(repo, str) or repo != repo.lower() or not REPO.fullmatch(repo)
            or repo.split("/")[1] in (".", "..")
            or type(issue) is not int or issue < 1 or not sha256_string(snapshot)
            or not _string(frozen["updated_at"]) or not sha(frozen["base"])
            or frozen["route"] not in (IntakePath.GSD_PHASED, IntakePath.GSD_QUICK, IntakePath.DIRECT)
            or not isinstance(frozen["criteria"], list) or not frozen["criteria"]):
        raise ValueError("invalid frozen checklist")
    lines = []
    for row in frozen["criteria"]:
        _fields(row, "id line text check expected paths depends_on evidence", "frozen criterion")
        line = row["line"]
        if (type(line) is not int or line < 1 or not all(_string(row[key]) for key in ("text", "check", "expected"))
                or row["id"] != _criterion_id(repo, issue, snapshot, line)
                or not _paths(row["paths"]) or not _strings(row["depends_on"])):
            raise ValueError("invalid frozen criterion binding")
        _requirements(row["evidence"])
        lines.append(line)
    if lines != sorted(set(lines)):
        raise ValueError("invalid frozen criterion order")
    ids = {row["id"] for row in frozen["criteria"]}
    has_dependencies = False
    for row in frozen["criteria"]:
        if not set(row["depends_on"]) <= ids:
            raise ValueError("unknown acceptance dependency")
        has_dependencies |= bool(row["depends_on"])
    if has_dependencies and frozen["route"] != IntakePath.GSD_PHASED:
        raise ChecklistConflict("dependent acceptance requires phased GSD intake")
    ordered_criteria(frozen["criteria"])


def approved_paths(frozen):
    return sorted({path for row in frozen["criteria"] for path in row["paths"]})


def designated_checks(frozen, tasks):
    """Identify the one task responsible for observing each frozen criterion."""
    criteria = {row["id"]: row for row in frozen["criteria"]}
    checks = {}
    for task in tasks:
        ids = task["requirement_ids"]
        if not ids or not set(ids) <= criteria.keys():
            raise ChecklistConflict("GSD task must reference a frozen acceptance criterion")
        for ident in ids:
            row = criteria[ident]
            if row["text"] not in task["source_requirements"]:
                raise ChecklistConflict("GSD task altered a frozen criterion")
            if (row["check"] in task["checks"] and task["expected_result"] == row["expected"]
                    and set(row["paths"]) <= set(task["reads"] + task["writes"])):
                if ident in checks:
                    raise ChecklistConflict("GSD criterion has more than one designated check task")
                checks[ident] = task["id"]
    if criteria.keys() != checks.keys():
        raise ChecklistConflict("every frozen criterion needs a GSD task with its original check and scope")
    return checks


def validate_wave_checklist(frozen, tasks, approved):
    validate_checklist(frozen)
    if frozen["route"] != IntakePath.GSD_PHASED or set(approved_paths(frozen)) != set(approved):
        raise ChecklistConflict("frozen checklist does not match the approved GSD scope")
    checks = designated_checks(frozen, tasks)
    criteria = {row["id"]: row for row in frozen["criteria"]}
    for task in tasks:
        for ident in task["requirement_ids"]:
            required = {checks[dep] for dep in criteria[ident]["depends_on"]}
            if not required <= set(task["depends_on"]):
                raise ChecklistConflict("GSD task omits a frozen acceptance dependency")


def require_current_issue(frozen, issue):
    snapshot = issue_snapshot(issue)
    if (snapshot["number"] != frozen["issue"] or snapshot["snapshot"] != frozen["snapshot"]
            or original_criteria(issue["body"]) != {row["line"]: row["text"] for row in frozen["criteria"]}):
        raise ChecklistConflict("issue revision or original criteria changed; decide scope before continuing")


def configured_tracker(project, repo):
    if (os.environ.get("OPENCODE_TRACKER_RECONCILE") != "1"
            or os.environ.get("OPENCODE_TRACKER_REPO", "").lower() != repo):
        raise PermissionError("configured tracker access is required for this issue")
    return Tracker(repo, project)


def _git(project, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", "-C", str(project), *args],
        env=env, capture_output=True, timeout=30, check=True,
    ).stdout


def resolve_revision(project, revision):
    if revision != "HEAD" and not sha(revision):
        raise ValueError("review target must be HEAD or a full Git commit ID")
    return _git(project, "rev-parse", "--verify", f"{revision}^{{commit}}").decode("ascii").strip()


def require_ancestor(project, ancestor, revision, message):
    try:
        _git(project, "merge-base", "--is-ancestor", ancestor, revision)
    except subprocess.CalledProcessError as error:
        raise ChecklistConflict(message) from error


@dataclass(frozen=True)
class ReviewTarget:
    revision: str
    diff_digest: str
    changed_paths: tuple[str, ...]
    scopes: dict
    outside_scope: tuple[str, ...]


def inspect_target(project, frozen, revision):
    """Inspect the real Git delta, using immutable tree objects for reuse decisions."""
    project = Path(project).resolve()
    revision = resolve_revision(project, revision)
    base = frozen["base"]
    require_ancestor(project, base, revision, "target does not derive from the frozen base; decide scope")
    diff_args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")
    diff = _git(project, *diff_args, "--binary", "--full-index", base, revision, "--")
    changed = tuple(path.decode("utf-8", "surrogateescape") for path in
                    _git(project, *diff_args, "--name-only", "-z", base, revision, "--").split(b"\0") if path)
    outside = tuple(sorted(set(changed) - set(approved_paths(frozen))))
    base_tree = _tree(project, base)
    target_tree = _tree(project, revision)
    scopes, scope_paths = {}, {}
    for row in ordered_criteria(frozen["criteria"]):
        paths = set(row["paths"])
        for dep in row["depends_on"]:
            paths.update(scope_paths[dep])
        scope_paths[row["id"]] = paths
        scopes[row["id"]] = digest({path: [base_tree.get(path), target_tree.get(path)] for path in paths})
    return ReviewTarget(revision, hashlib.sha256(diff).hexdigest(), changed, scopes, outside)


def _tree(project, revision):
    entries = {}
    for entry in _git(project, "ls-tree", "-rz", revision).split(b"\0"):
        if entry:
            details, path = entry.split(b"\t", 1)
            entries[path.decode("utf-8", "surrogateescape")] = details.decode("ascii")
    return entries


def _valid_scope(receipt, target, criterion_id):
    return (receipt["scope"] == target.scopes[criterion_id]
            and (receipt["surface"] != "deployed_service" or receipt["revision"] == target.revision))


def _matches(receipt, need):
    return all(receipt[key] == need[key] for key in ("source", "surface", "version", "service"))


def evaluate(frozen, target, review):
    """Produce per-criterion outcomes and the smallest current evidence gaps."""
    record = review or {}
    receipts = record.get("receipts", {})
    verdicts = {}
    for row in ordered_criteria(frozen["criteria"]):
        ident = row["id"]
        pending = [dep for dep in row["depends_on"] if verdicts[dep]["status"] != "pass"]
        current = receipts.get(ident, {})
        missing, failed, blocked, reusable = [], [], [], []
        for need in row["evidence"]:
            receipt = current.get(need["source"])
            if (not receipt or not _matches(receipt, need) or not _valid_scope(receipt, target, ident)
                    or receipt["status"] in ("skipped", "collected", "claim")):
                missing.append(need["source"])
            elif receipt["status"] == "fail":
                failed.append(receipt["observation"])
            elif receipt["status"] == "blocked":
                blocked.append(receipt["observation"])
            else:
                reusable.append(need["source"])
        if target.outside_scope:
            status, action = "blocked", "decide whether to approve the changed diff scope"
        elif pending or blocked:
            status, action = "blocked", "resolve the reported dependency or blocked check"
        elif failed:
            status, action = "fail", "repair the failed check and supply new evidence"
        elif missing:
            status, action = "unverified", "collect the required scoped evidence"
        elif record.get("diff_digest") != target.diff_digest or record.get("revision") != target.revision:
            status, action = "unverified", "independently review the current diff; scoped receipts are reusable"
        else:
            status, action = "pass", "preserve the accepted evidence"
        verdicts[ident] = {
            "id": ident, "text": row["text"], "status": status, "next_action": action,
            "missing": missing, "failed": failed, "blocked": blocked, "dependencies": pending,
            "reusable_receipts": reusable,
        }
    return [verdicts[row["id"]] for row in frozen["criteria"]]


def update_review(frozen, target, previous, report, *, owner):
    """Accept an independent review against the current diff and preserve valid receipts."""
    expected = "reviewer revision diff_digest observation receipts"
    if isinstance(report, dict) and "tracker_proof" in report:
        expected += " tracker_proof"
    _fields(report, expected, "BMAD review")
    reviewer = report["reviewer"]
    if not _string(reviewer) or reviewer.casefold() == owner.casefold():
        raise PermissionError("checklist review requires a trusted independent reviewer")
    if (report["revision"], report["diff_digest"]) != (target.revision, target.diff_digest):
        raise ChecklistConflict("BMAD review does not match the intended revision and actual diff")
    if target.outside_scope:
        raise ChecklistConflict("changed files are outside the frozen scope; decide scope")
    if not _string(report["observation"]) or not isinstance(report["receipts"], list):
        raise ValueError("BMAD review needs the observed diff and specific receipts")
    existing = (previous or {}).get("receipts", {})
    receipts = {ident: dict(rows) for ident, rows in existing.items()}
    criteria = {row["id"]: row for row in frozen["criteria"]}
    changed = False
    seen = set()
    for item in report["receipts"]:
        _fields(item, "criterion source surface version service status observation artifact scope revision", "receipt")
        ident, source = item["criterion"], item["source"]
        if (not _string(ident) or not _string(source) or ident not in criteria
                or (ident, source) in seen or not _string(item["status"]) or item["status"] not in STATUSES
                or not _string(item["observation"]) or not sha256_string(item["artifact"])
                or not sha(item["revision"]) or item["revision"] != target.revision
                or item["scope"] != target.scopes[ident]):
            raise ValueError("receipt does not match its current criterion scope or revision")
        seen.add((ident, source))
        required = next((need for need in criteria[ident]["evidence"] if need["source"] == source), None)
        if required is None or not _matches(item, required):
            raise ChecklistConflict("receipt does not match the required surface, service, or version")
        prior = existing.get(ident, {}).get(source)
        superseded = ()
        if prior and _valid_scope(prior, target, ident):
            if ((prior["status"] == "pass" and item["status"] not in ("fail", "blocked"))
                    or (prior["status"], prior["artifact"]) == (item["status"], item["artifact"])):
                continue
            if prior["artifact"] == item["artifact"]:
                raise ChecklistConflict("a different outcome needs a new observed artifact")
            superseded = (*prior.get("superseded_artifacts", ()), prior["artifact"])
            if item["artifact"] in superseded:
                raise ChecklistConflict("a superseded artifact cannot restore a previous outcome")
        recorded = dict(item, reviewer=reviewer)
        if superseded:
            recorded["superseded_artifacts"] = superseded
        receipts.setdefault(ident, {})[source] = recorded
        changed = True
    same_target = (previous and
                   (previous["diff_digest"], previous["revision"]) == (target.diff_digest, target.revision))
    supplied_proof = report.get("tracker_proof", {})
    if not isinstance(supplied_proof, dict) or supplied_proof.keys() - criteria.keys():
        raise ValueError("tracker proof references an unknown criterion")
    for ident, refs in supplied_proof.items():
        _fields(refs, "implementation tests checks", "tracker proof references")
        if (not all(_paths(refs[key]) and set(refs[key]) <= set(criteria[ident]["paths"])
                    for key in ("implementation", "tests"))
                or not isinstance(refs["checks"], list) or not refs["checks"]
                or not all(type(check) is int and check > 0 for check in refs["checks"])
                or len(set(refs["checks"])) != len(refs["checks"])):
            raise ValueError("tracker proof must name reviewed paths and successful check IDs")
    previous_proof = previous.get("tracker_proof", {}) if same_target else {}
    tracker_proof = {**previous_proof, **supplied_proof}
    if not changed and same_target and tracker_proof == previous_proof:
        raise ChecklistConflict("unchanged review retry; inspect the failed observation and supply new evidence")
    return {
        "reviewer": reviewer, "revision": target.revision, "diff_digest": target.diff_digest,
        "observation": report["observation"], "receipts": receipts, "tracker_proof": tracker_proof,
    }


def new_failures(target, previous, review):
    """Return only newly accepted and currently valid failed observations."""
    result = {}
    old_receipts = (previous or {}).get("receipts", {})
    for ident, receipts in review["receipts"].items():
        for source, receipt in receipts.items():
            if (receipt["status"] == "fail" and _valid_scope(receipt, target, ident)
                    and receipt != old_receipts.get(ident, {}).get(source)):
                result.setdefault(ident, []).append(receipt["observation"])
    return result


def tracker_review(frozen, target, review, *, project, merged_pr):
    """Convert current BMAD outcomes to the existing #91 input shape."""
    if not review or review["revision"] != target.revision or review["diff_digest"] != target.diff_digest:
        raise ChecklistConflict("current revision has no independent diff review")
    if target.outside_scope:
        raise ChecklistConflict("changed files are outside the frozen scope; decide scope")
    references = review["tracker_proof"]
    tree = _tree(project, target.revision)
    results = []
    verdicts = {row["id"]: row for row in evaluate(frozen, target, review)}
    if references.keys() != verdicts.keys() or any(row["status"] != "pass" for row in verdicts.values()):
        raise ChecklistConflict("partial acceptance stays local; all criteria and tracker proof are required")
    for row in frozen["criteria"]:
        ident = row["id"]
        refs = references[ident]
        if not all(all(path in tree and tree[path].split()[:2] in (["100644", "blob"], ["100755", "blob"])
                       for path in refs[kind])
                   for kind in ("implementation", "tests")):
            raise ValueError("tracker proof names unavailable reviewed files")
        criterion = {
            "id": ident, "description": row["text"], "status": "met", "checks": refs["checks"],
            "note": "BMAD compared the intended diff and observed all required receipts",
        }
        criterion.update({
            kind: {path: tree[path].split()[2] for path in refs[kind]}
            for kind in ("implementation", "tests")
        })
        results.append(criterion)
    return {
        "repo": frozen["repo"], "main_sha": target.revision, "reviewer": review["reviewer"],
        "issues": [{"number": frozen["issue"], "snapshot": frozen["snapshot"],
                    "complete": True, "criteria": results, "related_prs": [merged_pr]}],
    }
