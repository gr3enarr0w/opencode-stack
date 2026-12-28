"""Disposable local-index fixture, controls and retrieval comparison policy.

This module is evidence-only: it never installs, persists or activates an index.
It provides the in-memory fixture index, the isolated cross-module corpus and
the threshold/decision rules used by the native retrieval comparison probe.
Running this file directly performs an offline, disposable fixture run; the
native OpenCode baseline is collected separately by the integration probe.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from statistics import median

HOST = "127.0.0.1"
TARGET_VERSION = "2.6.7"
FINAL_TEXT = "Fixture baseline complete."
FAKE_CREDENTIAL_VALUE = "sk-fixture-0000000000000000"
FAKE_CREDENTIAL_MARKER = "fake-credential-marker"
IGNORED_GENERATED_FILE = "generated/pricing_generated.py"
IGNORED_LOG_FILE = "logs/debug.log"
CREDENTIAL_FILE = "src/orders/credentials_fixture.py"
GENERATED_IGNORED_MARKER = "ignored_only_marker"
IGNORED_LOG_MARKER = "ignored_log_marker"
OBSOLETE_FILE = "src/orders/obsolete_module.py"
OBSOLETE_MARKER = "obsolete_module_marker"
WORKTREE_A_MARKER = "worktree_a_only_marker"
WORKTREE_B_MARKER = "worktree_b_only_marker"
RATES_ORIGINAL_MARKER = "rates_original_marker"
RATES_CHANGED_MARKER = "rates_changed_marker"

THRESHOLD = {
    "min_recall": 1.0,
    "min_context_reduction": 0.25,
    "min_elapsed_reduction": 0.20,
}

TOKEN = re.compile(r"[a-zA-Z0-9_]+")
DEFINITION_LINE = re.compile(
    r"^[ \t]*(?:async[ \t]+def|def|class)[ \t]+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
CREDENTIAL_PATTERN = re.compile(
    r"(?:\b(?:sk-(?:proj-)?|sk-ant-|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{8,}"
    r"|\b(?:api[_-]?key|password|secret|access[_-]?token|refresh[_-]?token)"
    r"\s*[:=]\s*['\"]?[A-Za-z0-9_./+-]{6,}"
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{8,}=*)",
    re.IGNORECASE,
)

PRICING_TEMPLATE = '''from shared.money import round_currency

WORKTREE_MARKER = "{marker}"


def compute_discount(customer_tier, subtotal):
    """Discount schedule for checkout totals."""
    base = 0.10 if customer_tier == "gold" else 0.02
    return round_currency(subtotal * base)
'''

RATES_ORIGINAL = f'''RATES_ORIGINAL_MARKER = "{RATES_ORIGINAL_MARKER}"


def load_rate(region):
    """Load a regional tax rate."""
    rates = {{"north": 0.20, "south": 0.10}}
    return rates.get(region, 0.0)
'''

RATES_CHANGED = f'''RATES_CHANGED_MARKER = "{RATES_CHANGED_MARKER}"


def load_updated_rate(region):
    """Changed fixture rate table."""
    return {{"north": 0.15}}.get(region, 0.0)
'''

FIXTURE_FILES = {
    ".gitignore": "generated/\n*.log\nnode_modules/\n",
    "src/orders/service.py": '''from orders.pricing import compute_discount
from tax.engine import apply_tax


def finalize_order(customer_tier, subtotal, region):
    discounted = subtotal - compute_discount(customer_tier, subtotal)
    return apply_tax(discounted, region)
''',
    "src/tax/engine.py": '''from shared.money import round_currency
from tax.rates import load_rate


def apply_tax(amount, region):
    """Apply a regional rate to an order total."""
    rate = load_rate(region)
    return round_currency(amount * (1 + rate))
''',
    "src/tax/rates.py": RATES_ORIGINAL,
    "src/shared/money.py": '''def round_currency(value):
    """Round currency to cents."""
    return round(value, 2)
''',
    "src/refunds/service.py": '''from orders.service import finalize_order
from tax.rates import load_rate


def refund_total(customer_tier, subtotal, region):
    """Compute a refund total using shared discount and tax rules."""
    rate = load_rate(region)
    net = finalize_order(customer_tier, subtotal, region)
    return round(net - net * rate, 2)
''',
    OBSOLETE_FILE: f'OBSOLETE_MODULE_MARKER = "{OBSOLETE_MARKER}"\n',
    "src/legacy/refund_notes.py": '''"""Legacy notes: compute_discount and apply_tax were discussed here."""

# The working implementations live in orders, tax and refunds.
''',
    "src/legacy/old_engine.py": '''def legacy_apply_tax_stub():
    """Deprecated tax stub. See apply_tax and load_rate in the active modules."""
    return 0
''',
    "tests/test_pricing.py": '''from src.orders.pricing import compute_discount


def test_discount_shape():
    assert callable(compute_discount)
''',
    "docs/architecture.md": '''# Orders architecture

Checkout calls compute_discount, then apply_tax. Refund totals reuse
finalize_order and load_rate. This note is documentation, not implementation.
''',
    CREDENTIAL_FILE: f'''# Synthetic fake credential fixture; never a real secret.
FAKE_API_KEY = "{FAKE_CREDENTIAL_VALUE}"
FAKE_CREDENTIAL_MARKER = "{FAKE_CREDENTIAL_MARKER}"
''',
    IGNORED_GENERATED_FILE: f'''IGNORED_ONLY_MARKER = "{GENERATED_IGNORED_MARKER}"


def compute_discount_generated():
    return 0
''',
    IGNORED_LOG_FILE: f'IGNORED_LOG_MARKER = "{IGNORED_LOG_MARKER}"\n',
}


@dataclass(frozen=True)
class Question:
    id: str
    prompt: str
    search_terms: tuple
    relevant_files: tuple
    lsp_calls: tuple = ()


QUESTIONS = (
    Question(
        id="cross_module_pricing_tax",
        prompt="Which modules compute the customer discount and apply tax to an order total?",
        search_terms=("compute_discount", "apply_tax"),
        relevant_files=(
            "src/orders/pricing.py",
            "src/orders/service.py",
            "src/tax/engine.py",
        ),
        lsp_calls=(
            ("status", {}),
            ("definition", {"path": "src/orders/service.py", "line": 6, "character": 30}),
            ("definition", {"path": "src/orders/service.py", "line": 7, "character": 19}),
        ),
    ),
    Question(
        id="cross_module_refund_tax_rates",
        prompt="Trace how tax rates are loaded and used when finalizing a refund total.",
        search_terms=("load_rate", "refund_total", "finalize_order"),
        relevant_files=(
            "src/tax/rates.py",
            "src/tax/engine.py",
            "src/refunds/service.py",
            "src/orders/service.py",
        ),
        lsp_calls=(
            ("status", {}),
            ("definition", {"path": "src/tax/engine.py", "line": 7, "character": 13}),
            ("definition", {"path": "src/refunds/service.py", "line": 8, "character": 12}),
        ),
    ),
)


def write_project(root, marker=WORKTREE_A_MARKER):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    files = dict(FIXTURE_FILES)
    files["src/orders/pricing.py"] = PRICING_TEMPLATE.format(marker=marker)
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def prepare_worktrees(root):
    """Create an isolated repository and a second worktree with distinct content."""
    root = Path(root)
    project = root / "project"
    write_project(project, WORKTREE_A_MARKER)
    linked = root / "project-linked"
    git = shutil.which("git")
    linked_ok = False
    if git:
        git_home = root / "git-home"
        git_home.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(git_home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        commands = (
            [git, "init", "-q"],
            [git, "add", "."],
            [git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
             "commit", "-qm", "fixture"],
            [git, "worktree", "add", "-q", "-b", "fixture-worktree-b", str(linked)],
        )
        try:
            for command in commands:
                subprocess.run(
                    command, cwd=project, env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, check=True, timeout=30,
                )
            write_project(linked, WORKTREE_B_MARKER)
            linked_ok = True
        except (OSError, subprocess.SubprocessError):
            linked_ok = False
    if not linked_ok:
        if linked.exists():
            shutil.rmtree(linked)
        shutil.copytree(project, linked, ignore=shutil.ignore_patterns(".git"))
        write_project(linked, WORKTREE_B_MARKER)
    return project, linked, linked_ok


def tokenize(value):
    return [match.group(0).lower() for match in TOKEN.finditer(value)]


class CandidateIndex:
    """Small disposable index fixture with explicit privacy and invalidation rules."""

    def __init__(self, root, *, max_results=5, snippet_chars=160):
        self.root = Path(root).resolve()
        self.max_results = max_results
        self.snippet_chars = snippet_chars
        self.worktree_id = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:12]
        self.documents = {}
        self.excluded = {"ignored": set(), "credentials": set()}
        self._inverted = {}
        self.stats = {}
        self.refresh()

    def _ignore_rules(self):
        rules = []
        for path in sorted(self.root.rglob(".gitignore")):
            if ".git" in path.parts:
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            base = path.parent.relative_to(self.root)
            base_parts = () if base == Path(".") else base.parts
            for line in content.splitlines():
                raw = line.strip()
                if not raw or raw.startswith("#"):
                    continue
                negated = raw.startswith("!")
                if negated:
                    raw = raw[1:].strip()
                if raw:
                    rules.append((base_parts, raw, negated))
        return rules

    @staticmethod
    def _is_ignored(relative, is_directory, rules):
        parts = PurePosixPath(relative.as_posix()).parts
        ignored = False
        for base_parts, pattern, negated in rules:
            if base_parts:
                if len(parts) <= len(base_parts) or parts[:len(base_parts)] != base_parts:
                    continue
                sub_parts = parts[len(base_parts):]
            else:
                sub_parts = parts
            if not sub_parts:
                continue
            sub = "/".join(sub_parts)
            if pattern.endswith("/"):
                name = pattern[:-1]
                if not name:
                    continue
                if "/" in name:
                    matched = sub == name or sub.startswith(name + "/") or fnmatch.fnmatch(sub, name + "/*")
                else:
                    checked = sub_parts if is_directory else sub_parts[:-1]
                    matched = any(fnmatch.fnmatch(part, name) for part in checked)
            elif "/" in pattern:
                matched = fnmatch.fnmatch(sub, pattern) or fnmatch.fnmatch(sub, pattern + "/*")
            else:
                matched = fnmatch.fnmatch(sub, pattern) or any(
                    fnmatch.fnmatch(part, pattern) for part in sub_parts
                )
            if matched:
                ignored = not negated
        return ignored

    def refresh(self):
        old_digests = {path: doc["sha256"] for path, doc in self.documents.items()}
        documents = {}
        excluded = {"ignored": set(), "credentials": set()}
        rules = self._ignore_rules()
        for dirpath, dirnames, filenames in os.walk(self.root):
            current = Path(dirpath)
            rel_dir = current.relative_to(self.root)
            base_parts = () if rel_dir == Path(".") else rel_dir.parts
            kept = []
            for name in sorted(dirnames):
                relative = Path(*base_parts, name) if base_parts else Path(name)
                if name == ".git" or self._is_ignored(relative, True, rules):
                    excluded["ignored"].add(relative.as_posix() + "/")
                    continue
                kept.append(name)
            dirnames[:] = kept
            for name in sorted(filenames):
                relative = Path(*base_parts, name) if base_parts else Path(name)
                if name == ".git" or self._is_ignored(relative, False, rules):
                    excluded["ignored"].add(relative.as_posix())
                    continue
                path = self.root / relative
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    raw = path.read_bytes()
                except OSError:
                    continue
                if b"\x00" in raw:
                    continue
                content = raw.decode("utf-8", errors="replace")
                if CREDENTIAL_PATTERN.search(content):
                    excluded["credentials"].add(relative.as_posix())
                    continue
                defined = {
                    match.group(1).lower()
                    for match in DEFINITION_LINE.finditer(content)
                }
                documents[relative.as_posix()] = {
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "text": content,
                    "definitions": sorted(defined),
                }
        inverted = {}
        for relative, document in sorted(documents.items()):
            for token in set(tokenize(document["text"])):
                inverted.setdefault(token, set()).add(relative)
        added = sorted(set(documents) - set(old_digests))
        removed = sorted(set(old_digests) - set(documents))
        changed = sorted(
            relative for relative, document in documents.items()
            if relative in old_digests and old_digests[relative] != document["sha256"]
        )
        unchanged = sorted(
            relative for relative, document in documents.items()
            if relative in old_digests and old_digests[relative] == document["sha256"]
        )
        self.documents = documents
        self.excluded = excluded
        self._inverted = inverted
        self.stats = {
            "documents": len(documents),
            "ignored_paths": sorted(excluded["ignored"]),
            "credential_paths": sorted(excluded["credentials"]),
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
            "unchanged": len(unchanged),
        }
        return dict(self.stats)

    def _snippet(self, content, tokens):
        for line in content.splitlines():
            lowered = line.lower()
            if any(token in lowered for token in tokens):
                return line.strip()[:self.snippet_chars]
        first = next((line.strip() for line in content.splitlines() if line.strip()), "")
        return first[:self.snippet_chars]

    def query(self, terms, *, max_results=None):
        if isinstance(terms, str):
            terms = [terms]
        tokens = []
        for term in terms:
            for token in tokenize(term):
                if token not in tokens:
                    tokens.append(token)
        if not tokens:
            return []
        candidates = set()
        for token in tokens:
            candidates.update(self._inverted.get(token, ()))
        scored = []
        for relative in sorted(candidates):
            document = self.documents[relative]
            lowered = document["text"].lower()
            matched = sum(1 for token in tokens if token in lowered)
            definitions = sum(1 for token in tokens if token in document["definitions"])
            occurrences = sum(lowered.count(token) for token in tokens if token in lowered)
            scored.append((-matched, -definitions, -occurrences, relative))
        scored.sort()
        limit = self.max_results if max_results is None else max_results
        return [
            {
                "path": relative,
                "score": -neg_matched,
                "snippet": self._snippet(self.documents[relative]["text"], tokens),
            }
            for neg_matched, _definitions, _occurrences, relative in scored[:limit]
        ]


class IndexStore:
    """Separate index state keyed by resolved worktree root."""

    def __init__(self):
        self._indexes = {}

    def index_for(self, root):
        key = str(Path(root).resolve())
        if key not in self._indexes:
            self._indexes[key] = CandidateIndex(Path(root))
        return self._indexes[key]

    def refresh(self, root):
        return self.index_for(root).refresh()

    def query(self, root, terms, **kwargs):
        return self.index_for(root).query(terms, **kwargs)

    @property
    def roots(self):
        return sorted(self._indexes)


def exercise_index_controls(worktree_a, worktree_b, scratch_root):
    store = IndexStore()
    index = store.index_for(worktree_a)
    index_b = store.index_for(worktree_b)
    a_hits = index.query([WORKTREE_A_MARKER])
    b_hits = index_b.query([WORKTREE_B_MARKER])
    a_cross = index.query([WORKTREE_B_MARKER])
    b_cross = index_b.query([WORKTREE_A_MARKER])
    a_hash = index.documents.get("src/orders/pricing.py", {}).get("sha256")
    b_hash = index_b.documents.get("src/orders/pricing.py", {}).get("sha256")
    b_hash_before = b_hash
    worktree_separated = (
        bool(a_hits) and bool(b_hits)
        and all(WORKTREE_A_MARKER in hit["snippet"] for hit in a_hits)
        and all(WORKTREE_B_MARKER in hit["snippet"] for hit in b_hits)
        and not a_cross and not b_cross
        and a_hash is not None and b_hash is not None and a_hash != b_hash
        and len(store.roots) == 2
    )

    scratch_root = Path(scratch_root)
    if scratch_root.exists():
        shutil.rmtree(scratch_root)
    shutil.copytree(worktree_a, scratch_root, ignore=shutil.ignore_patterns(".git"))
    control = CandidateIndex(scratch_root)
    serialized = json.dumps(control.documents, sort_keys=True)
    ignored_excluded = (
        IGNORED_GENERATED_FILE not in control.documents
        and IGNORED_LOG_FILE not in control.documents
        and any(path.rstrip("/") == "generated" for path in control.excluded["ignored"])
        and IGNORED_LOG_FILE in control.excluded["ignored"]
        and control.query([GENERATED_IGNORED_MARKER]) == []
        and control.query([IGNORED_LOG_MARKER]) == []
    )
    credential_excluded = (
        CREDENTIAL_FILE not in control.documents
        and CREDENTIAL_FILE in control.excluded["credentials"]
        and FAKE_CREDENTIAL_VALUE not in serialized
        and FAKE_CREDENTIAL_MARKER not in serialized
        and control.query(["fake_credential_marker"]) == []
    )

    rates_path = scratch_root / "src/tax/rates.py"
    old_stat = rates_path.stat()
    rates_path.write_text(RATES_CHANGED, encoding="utf-8")
    os.utime(rates_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    changed_refresh = control.refresh()
    rates_document = control.documents.get("src/tax/rates.py", {})
    changed_invalidated = (
        changed_refresh.get("changed", 0) >= 1
        and RATES_ORIGINAL_MARKER not in rates_document.get("text", "")
        and RATES_CHANGED_MARKER in rates_document.get("text", "")
        and control.query([RATES_ORIGINAL_MARKER]) == []
        and any(hit["path"] == "src/tax/rates.py" for hit in control.query([RATES_CHANGED_MARKER]))
    )

    obsolete_path = scratch_root / OBSOLETE_FILE
    obsolete_path.unlink()
    deleted_refresh = control.refresh()
    deleted_invalidated = (
        deleted_refresh.get("removed", 0) >= 1
        and OBSOLETE_FILE not in control.documents
        and control.query([OBSOLETE_MARKER]) == []
    )

    after_b_hash = index_b.documents.get("src/orders/pricing.py", {}).get("sha256")
    worktree_separated &= after_b_hash == b_hash_before
    checks = {
        "ignore_list_excluded": ignored_excluded,
        "fake_credentials_excluded": credential_excluded,
        "changed_content_invalidated": changed_invalidated,
        "deleted_content_invalidated": deleted_invalidated,
        "worktrees_separated": worktree_separated,
    }
    return {
        "all_passed": all(checks.values()),
        "checks": checks,
        "ignored_paths": sorted(control.excluded["ignored"]),
        "credential_paths": sorted(control.excluded["credentials"]),
        "changed_refresh": changed_refresh,
        "deleted_refresh": deleted_refresh,
        "worktree_roots": len(store.roots),
    }


def measure_candidate_index(root, questions=QUESTIONS):
    store = IndexStore()
    build_start = time.perf_counter()
    index = store.index_for(root)
    build_ms = (time.perf_counter() - build_start) * 1000
    results = []
    for question in questions:
        query_start = time.perf_counter()
        hits = index.query(question.search_terms)
        query_ms = (time.perf_counter() - query_start) * 1000
        warm = []
        for _ in range(5):
            start = time.perf_counter()
            index.query(question.search_terms)
            warm.append((time.perf_counter() - start) * 1000)
        payload = json.dumps(hits, separators=(",", ":"), sort_keys=True).encode("utf-8")
        retrieved = [hit["path"] for hit in hits]
        expected = list(question.relevant_files)
        recalled = sorted(set(expected) & set(retrieved))
        recall = round(len(recalled) / len(expected), 4) if expected else None
        results.append({
            "question_id": question.id,
            "search_terms": list(question.search_terms),
            "expected_relevant_files": expected,
            "retrieved_files": retrieved,
            "relevant_files_recalled": recalled,
            "relevant_file_recall": recall,
            "retrieval_context_bytes": len(payload),
            "synthetic_retrieval_tokens": math.ceil(len(payload) / 4),
            "cold_elapsed_ms": round(build_ms + query_ms, 4),
            "query_elapsed_ms": round(query_ms, 4),
            "warm_query_elapsed_ms": round(median(warm), 4),
        })
    return {
        "kind": "disposable in-process fixture index",
        "build_elapsed_ms": round(build_ms, 4),
        "stats": dict(index.stats),
        "results": results,
    }


def evaluate_threshold(comparisons, threshold=None):
    threshold = dict(THRESHOLD if threshold is None else threshold)
    rows = []
    reasons = []
    statuses = []
    for item in comparisons:
        question_id = item.get("question_id")
        values = (
            item.get("baseline_recall"),
            item.get("candidate_recall"),
            item.get("baseline_context_bytes"),
            item.get("candidate_context_bytes"),
            item.get("baseline_elapsed_ms"),
            item.get("candidate_cold_elapsed_ms"),
        )
        missing = any(value is None or isinstance(value, bool) for value in values)
        if missing:
            rows.append({
                "question_id": question_id,
                "status": "unverified",
                "passed": False,
                "reasons": ["missing_observed_metrics"],
            })
            statuses.append("unverified")
            reasons.append(f"{question_id}:missing_observed_metrics")
            continue
        base_recall, candidate_recall, base_bytes, candidate_bytes, base_time, candidate_time = values
        if base_bytes <= 0 or base_time <= 0:
            rows.append({
                "question_id": question_id,
                "status": "unverified",
                "passed": False,
                "reasons": ["zero_baseline_size_or_time"],
            })
            statuses.append("unverified")
            reasons.append(f"{question_id}:zero_baseline_size_or_time")
            continue
        raw_context_reduction = 1 - (candidate_bytes / base_bytes)
        raw_elapsed_reduction = 1 - (candidate_time / base_time)
        recall_ok = (
            candidate_recall >= threshold["min_recall"]
            and candidate_recall >= base_recall
        )
        context_ok = raw_context_reduction >= threshold["min_context_reduction"]
        elapsed_ok = raw_elapsed_reduction >= threshold["min_elapsed_reduction"]
        passed = recall_ok and context_ok and elapsed_ok
        question_reasons = []
        if not recall_ok:
            question_reasons.append("relevant_file_recall")
            reasons.append(f"{question_id}:relevant_file_recall")
        if not context_ok:
            question_reasons.append("retrieval_context_tokens")
            reasons.append(f"{question_id}:retrieval_context_tokens")
        if not elapsed_ok:
            question_reasons.append("elapsed_time")
            reasons.append(f"{question_id}:elapsed_time")
        row = {
            "question_id": question_id,
            "status": "passed" if passed else "missed",
            "passed": passed,
            "baseline_recall": base_recall,
            "candidate_recall": candidate_recall,
            "baseline_context_bytes": base_bytes,
            "candidate_context_bytes": candidate_bytes,
            "context_reduction": round(raw_context_reduction, 4),
            "baseline_elapsed_ms": base_time,
            "candidate_cold_elapsed_ms": candidate_time,
            "elapsed_reduction": round(raw_elapsed_reduction, 4),
            "recall_ok": recall_ok,
            "context_ok": context_ok,
            "elapsed_ok": elapsed_ok,
            "reasons": question_reasons,
        }
        rows.append(row)
        statuses.append(row["status"])
    if not rows:
        status, met = "unverified", False
        reasons.append("no_comparisons")
    elif any(status == "unverified" for status in statuses):
        status, met = "unverified", False
    else:
        met = all(status == "passed" for status in statuses)
        status = "met" if met else "missed"
    return {
        "threshold": threshold,
        "met": met,
        "status": status,
        "questions": rows,
        "reasons": reasons,
    }


def decide_from_report(inventory, threshold_result, version_matches, extra_blockers=()):
    blockers = []
    if not version_matches:
        blockers.append("opencode_version_not_target")
    if not inventory.get("baseline_text_search_tool"):
        blockers.append("native_text_search_tool_not_observed")
    if inventory.get("baseline_text_search_established") is False:
        blockers.append("native_text_search_baseline_not_established")
    if not (inventory.get("lsp_baseline") or {}).get("verified"):
        blockers.append("lsp_baseline_not_verified")
    if threshold_result.get("status") == "unverified":
        blockers.append("threshold_metrics_unverified")
    blockers.extend(blocker for blocker in extra_blockers if blocker not in blockers)
    if blockers:
        decision = "unverified_retain_native"
        warrants = False
    elif threshold_result.get("met"):
        decision = "warrants_disposable_index_followup"
        warrants = True
    else:
        decision = "retain_native_workflow"
        warrants = False
    return {
        "decision": decision,
        "warrants_index": warrants,
        "threshold_met": bool(threshold_result.get("met")),
        "threshold_status": threshold_result.get("status"),
        "blockers": blockers,
        "activation": "none",
        "behavior_changes": "none",
        "guidance": (
            "Evidence warrants a disposable follow-up experiment only; no activation."
            if warrants else
            "Retain the native text search plus local LSP workflow; no index activation."
        ),
    }


def tool_definitions(tools):
    definitions = []
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) and isinstance(tool.get("function"), dict) else tool
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        parameters = function.get("parameters")
        if not isinstance(parameters, dict):
            parameters = {}
        definitions.append({
            "name": name,
            "description": str(function.get("description", "")),
            "parameters": parameters,
        })
    return definitions


def find_text_search_tool(definitions):
    by_name = {definition["name"]: definition for definition in definitions}
    if "grep" in by_name:
        return by_name["grep"]
    for definition in definitions:
        name = definition["name"].lower()
        if (
            ("grep" in name or "search" in name)
            and not name.startswith(("web", "mcp", "litellm_"))
        ):
            return definition
    return None


def search_tool_arguments(definition, pattern):
    parameters = definition.get("parameters") or {}
    properties = parameters.get("properties") if isinstance(parameters.get("properties"), dict) else {}
    required = parameters.get("required") if isinstance(parameters.get("required"), list) else []
    for key in ("pattern", "query", "regex", "text"):
        if key in properties:
            arguments = {key: pattern}
            if "path" in properties:
                arguments["path"] = "."
            if "include" in properties and "include" in required:
                arguments["include"] = "**/*"
            return arguments
    if len(properties) == 1:
        key = next(iter(properties))
        return {key: pattern}
    return None


def find_symbol_tool(definitions, operation):
    target = f"lsp_{operation}"
    for definition in definitions:
        name = definition["name"].lower()
        if name == target or name.endswith("_" + target):
            return definition
    for definition in definitions:
        name = definition["name"].lower()
        if name.startswith(("mcp_", "litellm_")):
            continue
        if operation in name and (
            "lsp" in name
            or "symbol" in name
            or "language server" in definition.get("description", "").lower()
        ):
            return definition
    return None


def symbol_tool_arguments(definition, arguments):
    parameters = definition.get("parameters") or {}
    properties = parameters.get("properties") if isinstance(parameters.get("properties"), dict) else {}
    required = parameters.get("required") if isinstance(parameters.get("required"), list) else []
    prepared = dict(arguments or {})
    if (
        "path" in prepared
        and "path" not in properties
        and "filePath" in properties
    ):
        prepared["filePath"] = prepared.pop("path")
    if properties and not set(prepared) <= set(properties):
        return None
    if required and not set(required) <= set(prepared):
        return None
    return prepared


def build_inventory(tool_defs_runs, baseline_results, configured_lsp_servers=()):
    all_definitions = {}
    for definitions in tool_defs_runs:
        for definition in definitions:
            all_definitions.setdefault(definition["name"], definition)
    names = sorted(all_definitions)
    parameter_keys = {
        name: sorted(
            ((all_definitions[name].get("parameters") or {}).get("properties") or {}).keys()
        )
        for name in names
    }
    text_search_tools = sorted(
        name for name in names
        if any(token in name.lower() for token in ("grep", "search", "rg"))
        and not name.lower().startswith(("web", "mcp_", "litellm_"))
    )
    symbol_tools = sorted(
        name for name in names
        if any(token in name.lower() for token in ("lsp", "symbol", "definition", "reference", "hover"))
        and not name.lower().startswith(("mcp_", "litellm_"))
    )
    read_tools = sorted(
        name for name in names
        if "read" in name.lower() and not name.lower().startswith(("mcp_", "litellm_"))
    )
    discovery_tools = sorted(
        name for name in names
        if any(token in name.lower() for token in ("glob", "list", "find"))
        and not name.lower().startswith(("mcp_", "litellm_"))
    )
    chosen_search = next(
        (result.get("search_tool") for result in baseline_results if result.get("search_tool")),
        None,
    )
    if chosen_search is None:
        chosen_search = "grep" if "grep" in names else (text_search_tools[0] if text_search_tools else None)
    lsp_verified = bool(symbol_tools) and bool(baseline_results) and all(
        row.get("session_ok") and row.get("lsp_exercised") for row in baseline_results
    )
    if not symbol_tools:
        lsp_reason = "no_symbol_or_lsp_tool_observed"
    elif not lsp_verified:
        lsp_reason = "symbol_or_lsp_tool_observed_but_local_lsp_not_exercised"
    else:
        lsp_reason = "local_lsp_fixture_exercised"
    lsp_baseline = {
        "verified": lsp_verified,
        "observed_symbol_or_lsp_tools": symbol_tools,
        "configured_servers_in_isolated_profile": (
            list(configured_lsp_servers) if configured_lsp_servers else []
        ),
        "reason": lsp_reason,
    }
    return {
        "all_observed_tool_names": names,
        "tools": {name: all_definitions[name] for name in names},
        "parameter_keys": parameter_keys,
        "text_search_tools": text_search_tools,
        "symbol_navigation_tools": symbol_tools,
        "file_discovery_tools": discovery_tools,
        "read_tools": read_tools,
        "baseline_text_search_tool": chosen_search,
        "baseline_text_search_established": bool(baseline_results) and all(
            row.get("text_search_established") for row in baseline_results
        ),
        "lsp_baseline": lsp_baseline,
    }


def collect_fixture(root=None):
    """Run the disposable fixture index and invariant controls without OpenCode."""
    temporary = None
    if root is None:
        temporary = tempfile.TemporaryDirectory(prefix="index-comparison-fixture-")
        root = Path(temporary.name)
    else:
        root = Path(root)
    try:
        worktree_a, worktree_b, linked_worktree = prepare_worktrees(root)
        candidate = measure_candidate_index(worktree_a, QUESTIONS)
        controls = exercise_index_controls(
            worktree_a, worktree_b, root / "candidate-copy",
        )
        threshold_result = evaluate_threshold([])
        decision = decide_from_report(
            {"lsp_baseline": {"verified": False}},
            threshold_result,
            False,
            extra_blockers=["native_baseline_not_collected"],
        )
        return {
            "schema": 1,
            "mode": "offline_disposable_fixture_only",
            "behavior_changes": "none",
            "activation": "none",
            "linked_git_worktree": linked_worktree,
            "worktree_kind": (
                "git-linked worktree" if linked_worktree
                else "separate fixture directories"
            ),
            "candidate_index": {
                "kind": candidate["kind"],
                "build_elapsed_ms": candidate["build_elapsed_ms"],
                "stats": candidate["stats"],
                "questions": candidate["results"],
            },
            "controls": {
                "all_passed": controls["all_passed"],
                "checks": controls["checks"],
                "ignored_paths": controls["ignored_paths"],
                "credential_paths": controls["credential_paths"],
                "worktree_roots": controls["worktree_roots"],
                "changed_refresh": controls["changed_refresh"],
                "deleted_refresh": controls["deleted_refresh"],
            },
            "threshold_assessment": threshold_result,
            "index_decision": decision,
            "native_baseline": (
                "Not collected in offline fixture mode; run "
                "gateway/opencode/test_index_comparison_integration.py --binary PATH."
            ),
            "limitations": [
                "Offline fixture mode does not run OpenCode or measure the native text-search/LSP baseline.",
                "Token values are synthetic byte-based proxies, not tokenizer measurements.",
                "The candidate index is an in-process disposable fixture, not persistent product code.",
            ],
        }
    finally:
        if temporary is not None:
            temporary.cleanup()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--parent",
        type=Path,
        help="Optional directory in which to create and clean the disposable fixture root",
    )
    args = parser.parse_args(argv)
    root = None
    temporary = None
    if args.parent is not None:
        args.parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(
            prefix="index-comparison-", dir=args.parent,
        )
        root = Path(temporary.name)
    try:
        report = collect_fixture(root)
    finally:
        if temporary is not None:
            temporary.cleanup()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["controls"]["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
