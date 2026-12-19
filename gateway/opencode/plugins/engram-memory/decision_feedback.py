"""Persist only decisions explicitly reviewed by a person in OpenCode."""

from collections import deque
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

GATEWAY = Path(__file__).resolve().parents[3]
CATALOG = GATEWAY / "opencode/upstream-skills/catalog.json"
REGISTRY = GATEWAY / "litellm.json"
USAGE = GATEWAY / "runtime/work-task-usage.jsonl"
TASK = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
CLASSES = {"debug", "feature", "planning", "review", "documentation", "testing", "other"}
REVIEWS = {"approve", "reject", "defer"}
KINDS = {"route", "skill", "tool"}
TOOLS = {"read", "grep", "glob", "shell", "edit", "write", "apply_patch", "subagent", "skill",
         "search", "call", "mcp_search", "mcp_call", "litellm_tools_mcp_tool_search", "litellm_tools_mcp_tool_call"}
STATUSES = {"succeeded", "error"}
TIERS = {"SIMPLE", "MEDIUM", "COMPLEX", "REASONING"}
EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
SCHEMA = """CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY, context TEXT NOT NULL, review TEXT NOT NULL,
    recorded TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""


def project_id(root):
    project = Path(root).resolve(strict=True)
    if not project.is_dir() or project in {Path("/"), Path.home().resolve()}:
        raise ValueError("Start the session in a project directory.")
    return "opencode-" + sha256(str(project).encode()).hexdigest()[:20]


def route_observation(task, usage=USAGE):
    routes = {row["model_name"] for row in json.loads(REGISTRY.read_text())["model_list"]
              if not row["model_info"].get("blocked")} - {"auto", "work", "strands-decider-local"}
    try:
        with usage.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(size - 2_000_000, 0))
            rows = deque(stream, maxlen=2048)
    except FileNotFoundError:
        return None
    for line in reversed(rows):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if (not isinstance(row, dict) or row.get("task") != task or row.get("kind") != "primary"
                or row.get("status") != "succeeded" or row.get("deployment") not in routes):
            continue
        return {"choice": row["deployment"], "outcome": "succeeded",
                "tier": row.get("classified_tier") if row.get("classified_tier") in TIERS else None,
                "effort": row.get("reasoning_effort") if row.get("reasoning_effort") in EFFORTS else None}
    return None


def observation(payload, usage=USAGE):
    kind, task, task_class = (payload[name] for name in ("kind", "task", "task_class"))
    if kind not in KINDS or task_class not in CLASSES or not isinstance(task, str) or not TASK.fullmatch(task):
        raise ValueError("Use an observed task and a supported review category.")
    result = {"decision_task": kind + "_review", "schema_version": 1, "source": "opencode_observation",
              "project": project_id(payload["root"]), "task_class": task_class}
    if kind == "route":
        row = route_observation(task, usage)
        return {**result, **row} if row else None

    name, status = (payload[field] for field in ("choice", "outcome"))
    known = TOOLS if kind == "tool" else {row["id"] for row in json.loads(CATALOG.read_text())}
    if name not in known or status not in STATUSES:
        raise ValueError("The observed OpenCode choice is outside the feedback allowlist.")
    target = payload.get("tool_target")
    if target is not None:
        configured = json.loads(REGISTRY.read_text())["mcp_servers"]
        target_names = {f"{server}-{tool}" for server, settings in configured.items()
                        for tool in settings.get("allowed_tools", [])}
        if kind != "tool" or name != "litellm_tools_mcp_tool_call" or target not in target_names:
            raise ValueError("The MCP target is outside the feedback allowlist.")
        result["tool_target"] = target
    return {**result, "choice": name, "outcome": status}


def review_id(task, context):
    fields = [task, context["project"], context["decision_task"], context["choice"],
              context.get("tier"), context.get("effort"), context.get("tool_target"), context["outcome"]]
    return sha256(json.dumps(fields).encode()).hexdigest()


def run(payload, directory, usage=USAGE):
    context = observation(payload, usage)
    if context is None:
        return {"status": "unavailable"}
    receipt = review_id(payload["task"], context)
    if payload["operation"] == "prepare":
        return {"status": "ready", "receipt": receipt, "observation": context}
    if (payload["operation"] != "commit" or payload.get("receipt") != receipt
            or payload.get("review") not in REVIEWS):
        raise ValueError("An explicit review of the same observed decision is required.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "decisions.sqlite3"
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
    os.close(os.open(path, flags, 0o600))
    with closing(sqlite3.connect(path, timeout=15)) as db:
        with db:
            db.execute(SCHEMA)
            stored = db.execute("INSERT OR IGNORE INTO decisions(id, context, review) VALUES (?, ?, ?)",
                                (receipt, json.dumps(context), payload["review"]))
    return {"status": "recorded" if stored.rowcount else "already_reviewed", "review": payload["review"]}


def iter_reviewed(directory):
    """Yield only explicit human decisions, with no task/session IDs or raw context."""
    path = directory / "decisions.sqlite3"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for context, review, recorded in db.execute("SELECT context, review, recorded FROM decisions ORDER BY rowid"):
            yield {**json.loads(context), "review": review, "recorded": recorded}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(run(json.load(sys.stdin), Path.home() / ".engram" / "opencode-policy")))
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as error:
        message = str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError) else "Local decision review failed."
        print(json.dumps({"status": "unavailable", "error": message}))
        sys.exit(1)
