"""Local memory policy for the OpenCode plugin. Input and output are JSON on stdio."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from urllib.request import ProxyHandler, Request, build_opener

CATEGORIES = ("workflow", "testing", "communication", "review")
TYPES = ("checkpoint", "fact", "preference")
QUESTIONS = {
    "checkpoint": ("sprint", "Would this note help resume engineering work in the current sprint?",
                   "Concrete progress, test result, decision, failed approach, or blocker useful when resuming",
                   "Filler, ordinary chatter, one-off instruction, or unsupported guess without evidence"),
    "fact": ("fact", "Does the evidence support a fact about how this repository works?",
             "Durable repository fact supported by a current source",
             "Temporary progress, one-time status, or speculation without a supporting source"),
    "preference": ("preference",
                   "Does the evidence state a persistent future rule or several independent corrections, or does it limit this instruction to this particular run? Judge only the Evidence field.",
                   "Evidence explicitly says this is a rule for future work, or describes repeated independent feedback",
                   "Evidence applies only to the current task, run, deadline, or session, or offers no durable signal"),
}
SECRET = re.compile(
    r"(?i)\bauthorization\s*[:=]\s*(?:bearer|basic)\s+\S+|-----BEGIN [^-]+PRIVATE KEY-----|(?:bearer|api[_ -]?key|access[_ -]?token|password|secret)\s*[:=]\s*\S{8,}"
    r"|\b(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|AKIA)[a-zA-Z0-9_-]{12,}"
)
HOME = Path.home()
REVIEWS = frozenset({"approve", "reject", "defer"})
GLOBAL = "opencode-global"


def strands(state, questions):
    body = {"model": "strands-decider:2b-nvfp4", "keep_alive": "5m",
            "state": state, "questions": questions}
    try:
        req = Request("http://127.0.0.1:11434/v1/systemone", json.dumps(body).encode(),
                      {"Content-Type": "application/json"})
        with build_opener(ProxyHandler({})).open(req, timeout=18) as response:
            answers = json.loads(response.read(65536))["answers"]
        return {
            key: answers[key]["choice"] for key, question in questions.items()
            if key in answers and not answers[key].get("abstain")
            and not answers[key].get("low_confidence")
            and answers[key].get("choice") in question["criteria"]
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def relationship(candidate, prior):
    """Compare rule meanings separately from their storage scopes."""
    return strands("Existing: " + prior + "\nProposed: " + candidate, {
        "relation": {"type": "choice", "instructions": "Compare the rules by meaning and applicability.",
                     "criteria": {"duplicate": "Same rule expressed differently",
                                  "contradiction": "Incompatible rules in the same situation",
                                  "exception": "The proposed rule applies to a narrower subset of the existing rule’s situations",
                                  "broader": "The existing rule applies to a narrower subset of the proposed rule’s situations",
                                  "unrelated": "Independent rules"}},
    }).get("relation", "uncertain")


def semantic_matches(query, rules):
    if not query.strip():
        return set()
    questions = {
        str(index): {"type": "choice", "instructions": "Does the goal involve this rule? " + rule,
                     "criteria": {"related": "The rule is relevant to the goal, including paraphrases",
                                  "unrelated": "The rule deals with a different goal"}}
        for index, rule in enumerate(rules) if not SECRET.search(rule)
    }
    if not questions:
        return set()
    answers = strands(query[:2200], questions)
    return {int(index) for index, choice in answers.items() if choice == "related"} if answers else None


FEEDBACK_SCHEMA = """
    CREATE TABLE IF NOT EXISTS preference_feedback (
      id INTEGER PRIMARY KEY, project TEXT, category TEXT, proposal TEXT,
      context TEXT, review TEXT CHECK(review IN ('approve', 'reject', 'defer')),
      review_type TEXT, model_choice TEXT, recorded TEXT DEFAULT CURRENT_TIMESTAMP
    )
"""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def classify(candidate):
    accepted, instruction, positive, negative = QUESTIONS[candidate["kind"]]
    state = ("Evidence: " + candidate["evidence"] + "\nCandidate note: " + candidate["text"])[:3500]
    return strands(state, {"memory": {
        "type": "choice", "instructions": instruction,
        "criteria": {accepted: positive, "skip": negative},
    }}).get("memory", "unavailable")


def source_hash(root, name):
    if not name:
        return None
    try:
        supplied = Path(name)
        if supplied.is_absolute() or any(
            part.startswith(".env") or part in {".git", ".ssh", ".aws", ".npmrc", ".netrc"}
            for part in supplied.parts
        ):
            return None
        path = (root / supplied).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 2_000_000:
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


class Memory:
    def __init__(self, root, state_dir=None):
        self.root = Path(root).resolve(strict=True)
        if self.root in {Path("/"), HOME}:
            raise ValueError("Start the session in the project directory.")
        self.project = "opencode-" + digest(str(self.root))[:20]
        self.directory = state_dir or HOME / ".engram" / "opencode-policy"
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory / "policy.sqlite3", isolation_level=None, timeout=25)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS notes (
              project TEXT, id TEXT, topic TEXT, kind TEXT, category TEXT,
              session TEXT, text TEXT, evidence TEXT, source TEXT, fingerprint TEXT,
              replaced TEXT, recorded TEXT DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (project, id)
            );
            CREATE INDEX IF NOT EXISTS notes_topic ON notes(project, topic);
            CREATE TABLE IF NOT EXISTS retired_preferences (
              project TEXT, id TEXT, PRIMARY KEY (project, id)
            );
            CREATE TABLE IF NOT EXISTS preference_observations (
              proposal_hash TEXT, session_hash TEXT,
              PRIMARY KEY (proposal_hash, session_hash)
            );
        """)
        self.migrate_feedback()

    def migrate_feedback(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(FEEDBACK_SCHEMA)
            schema = self.db.execute(
                "SELECT sql FROM sqlite_schema WHERE type='table' AND name='preference_feedback'"
            ).fetchone()[0]
            if "'defer'" not in schema:
                self.db.execute("ALTER TABLE preference_feedback RENAME TO preference_feedback_v1")
                self.db.execute(FEEDBACK_SCHEMA)
                self.db.execute("""
                    INSERT INTO preference_feedback
                      (id, project, category, proposal, context, review, review_type, model_choice, recorded)
                    SELECT id, project, category, proposal, context, review, review_type, model_choice, recorded
                    FROM preference_feedback_v1
                """)
                self.db.execute("DROP TABLE preference_feedback_v1")
            self.db.commit()
        finally:
            if self.db.in_transaction:
                self.db.rollback()

    def latest(self, topic, target=None):
        return self.db.execute("""
            SELECT n.* FROM notes n WHERE project=? AND topic=?
            AND rowid = (SELECT max(rowid) FROM notes WHERE project=n.project AND topic=n.topic)
            AND NOT EXISTS (SELECT 1 FROM retired_preferences WHERE project=n.project AND id=n.id)
        """, (target or self.project, topic)).fetchone()

    def observe(self, candidate, session):
        if candidate.get("kind") != "preference" or candidate.get("scope", "project") != "project":
            raise ValueError("Observations require a project preference.")
        if not isinstance(session, str) or not session.strip() or len(session) > 500:
            raise ValueError("An independent session is required.")
        self.prepare(candidate, "unavailable")
        normalized = " ".join(candidate["text"].split()).casefold()
        proposal = digest(json.dumps([self.project, candidate["category"], candidate["topic"], normalized], ensure_ascii=False))
        session_hash = digest(json.dumps([self.project, session], ensure_ascii=False))
        # Count each distinct session once. Claim each pair before classification
        # so a concurrent retry or a dismissal cannot prompt again for the same pair.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            inserted = self.db.execute("INSERT OR IGNORE INTO preference_observations VALUES (?, ?)",
                                       (proposal, session_hash)).rowcount
            count = self.db.execute("SELECT count(*) FROM preference_observations WHERE proposal_hash=?",
                                    (proposal,)).fetchone()[0]
            self.db.commit()
        finally:
            if self.db.in_transaction:
                self.db.rollback()
        if not inserted or count % 2:
            return {"plan": {"action": "skip", "reason": "Awaiting an independent observation."}}
        proposed = {**candidate, "source": "", "evidence":
                    "The assistant proposed this project preference in two independent sessions. "
                    "Confirm whether this should be a standing rule for future work."}
        # The repetition count is evidence for opening a review, not evidence
        # that the user already approved a permanent rule. Judge the rule itself.
        verdict = strands("Proposed rule: " + proposed["text"], {"memory": {
            "type": "choice",
            "instructions": "Does the text explicitly prescribe a standing rule for future tasks?",
            "criteria": {"skip": "A temporary instruction for this run only or a historical fact",
                         "preference": "An ongoing preference such as always or by default"},
        }}).get("memory", "unavailable")
        return {"candidate": proposed, "verdict": verdict, "plan": self.prepare(proposed, verdict)}

    def preferences(self):
        return self.db.execute("""
            SELECT n.* FROM notes n WHERE project IN (?, ?) AND kind='preference'
            AND rowid = (SELECT max(rowid) FROM notes WHERE project=n.project AND topic=n.topic)
            AND NOT EXISTS (SELECT 1 FROM retired_preferences WHERE project=n.project AND id=n.id)
            ORDER BY n.rowid DESC
        """, (GLOBAL, self.project)).fetchall()

    def prepare(self, candidate, verdict, reviewed=None):
        kind, topic, category = (candidate[k] for k in ("kind", "topic", "category"))
        if kind not in TYPES or category not in CATEGORIES or not re.fullmatch(r"[a-z0-9][a-z0-9/-]{0,79}", topic):
            raise ValueError("Use a stable topic, a supported kind, and a supported category.")
        if any(not isinstance(candidate[k], str) or len(candidate[k]) > limit
               for k, limit in (("text", 2200), ("evidence", 1000), ("source", 240))):
            raise ValueError("Use a short note and short evidence references.")
        if not candidate["text"].strip() or not candidate["evidence"].strip():
            raise ValueError("A note and evidence are both required.")
        if SECRET.search("\n".join(candidate[k] for k in ("text", "evidence", "source"))):
            raise ValueError("Possible credential detected. Remove it before saving.")
        expected = {"checkpoint": "sprint", "fact": "fact", "preference": "preference"}[kind]
        if verdict != expected:
            return {"action": "skip", "reason": verdict}
        fingerprint = source_hash(self.root, candidate["source"])
        if kind == "fact" and not fingerprint:
            raise ValueError("Durable facts require a readable project-relative source file.")
        scope = candidate.get("scope", "project")
        if scope not in {"project", "global"} or (scope == "global" and kind != "preference"):
            raise ValueError("Only preferences may use global scope.")
        target = GLOBAL if scope == "global" else self.project
        prior = self.latest(topic, target) if kind != "checkpoint" else None
        if prior and prior["kind"] != kind:
            raise ValueError("Use the prior entry's kind when changing a durable topic.")
        if prior and prior["text"] == candidate["text"] and prior["fingerprint"] == fingerprint:
            return {"action": "duplicate"}
        if prior and prior["category"] != category:
            raise ValueError("Keep the existing category when replacing a durable entry.")
        plan = {
            "candidate_digest": digest(json.dumps(candidate, sort_keys=True, ensure_ascii=False)),
            "action": "replace" if prior else ("review" if kind == "preference" else "save"),
            "old_id": prior["id"] if prior else None,
            "old_text": prior["text"] if prior else None,
            "fingerprint": fingerprint,
        }
        if kind != "preference":
            return plan
        rows = self.preferences()
        snapshot = [[row["project"], row["id"]] for row in rows]
        if reviewed is not None and snapshot != reviewed.get("snapshot"):
            raise ValueError("The approved preferences changed during review. Propose the rule again.")
        classified = {tuple(item[:2]): item[2] for item in reviewed["relations"]} if reviewed else {}
        relations = []
        related = []
        for row in rows:
            key = (row["project"], row["id"])
            if SECRET.search(row["text"]):
                return {"action": "skip", "reason": "A current rule needs credential review."}
            relation = classified[key] if reviewed is not None else relationship(candidate["text"], row["text"])
            relations.append([*key, relation])
            if relation == "uncertain":
                return {"action": "skip", "reason": "Uncertain relationship. Approved preferences preserved."}
            row_scope = "global" if row["project"] == GLOBAL else "project"
            if relation == "duplicate" and row_scope == scope:
                return {"action": "duplicate"}
            same_topic = prior is not None and key == (prior["project"], prior["id"])
            if relation != "unrelated" or same_topic:
                related.append({"id": row["id"], "text": row["text"], "scope": row_scope, "relation": relation})
        if related:
            options = ["keep", "defer"]
            if all(row["scope"] == scope for row in related):
                options.insert(1, "replace")
            if all(row["scope"] == "global" for row in related) and not self.latest(topic):
                options.insert(-1, "narrow")
                plan["narrow_scope"] = "project"
            elif not prior and all(row["relation"] == "exception" for row in related):
                options.insert(-1, "narrow")
                plan["narrow_scope"] = scope
            plan.update(action="conflict", options=options)
        return {**plan, "scope": scope, "related": related, "snapshot": snapshot, "relations": relations}

    def engram(self, title, body, topic, kind, project=None):
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(HOME), "ENGRAM_DATA_DIR": str(self.directory / "engram"),
            "ENGRAM_CLOUD_AUTOSYNC": "0", "ENGRAM_NO_UPDATE_CHECK": "1",
        }
        result = subprocess.run(
            [str(HOME / ".local/bin/engram"), "save", title, body,
             "--project", project or self.project, "--type", kind, "--topic", topic],
            cwd=self.root, env=env, capture_output=True, timeout=18,
        )
        if result.returncode or b"Memory saved:" not in result.stdout:
            raise ValueError("Engram could not save this entry.")

    def commit(self, candidate, session, verdict, plan, review):
        kind, topic, category = (candidate[k] for k in ("kind", "topic", "category"))
        if plan["action"] in {"skip", "duplicate"}:
            return plan
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.prepare(candidate, verdict, plan if kind == "preference" else None)
            if current != plan:
                raise ValueError("The evidence or current memory changed during review. Recheck and propose it again.")
            action = current["action"]
            if action in {"skip", "duplicate"}:
                return current
            target = GLOBAL if candidate.get("scope") == "global" else self.project
            retired = []
            supersedes = current["old_id"]
            if action == "conflict":
                if review not in current["options"]:
                    return {"action": "cancelled"}
                if review == "replace":
                    retired = [row["id"] for row in current["related"]]
                if review == "narrow":
                    target = GLOBAL if current["narrow_scope"] == "global" else self.project
                    supersedes = None
            elif action in {"replace", "review"} and review not in REVIEWS:
                return {"action": "cancelled"}
            if kind == "preference":
                label = {"keep": "reject", "replace": "approve", "narrow": "approve"}.get(review, review)
                review_type = "conflict_" + review if action == "conflict" else action
                self.db.execute(
                    "INSERT INTO preference_feedback(project,category,proposal,context,review,review_type,model_choice) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (self.project, category, candidate["text"], candidate["evidence"], label, review_type, verdict),
                )
            if action in {"replace", "review", "conflict"} and review in {"reject", "defer", "keep"}:
                self.db.commit()
                return {"action": {"reject": "declined", "defer": "deferred", "keep": "kept"}[review]}
            previous_in_slot = self.db.execute(
                "SELECT id FROM notes WHERE project=? AND topic=? ORDER BY rowid DESC LIMIT 1",
                (target, topic),
            ).fetchone() if kind == "preference" else None
            identity = digest(json.dumps([
                topic, kind, candidate["text"], candidate["evidence"], current["fingerprint"],
                previous_in_slot["id"] if previous_in_slot else supersedes,
                session if kind == "checkpoint" else None,
            ], ensure_ascii=False))
            prior = self.db.execute(
                "SELECT 1 FROM notes WHERE project=? AND id=?", (target, identity)
            ).fetchone()
            if prior:
                return {"action": "duplicate"}
            body = candidate["text"] + "\nEvidence: " + candidate["evidence"]
            if candidate["source"]:
                body += "\nSource: " + candidate["source"]
            if supersedes:
                body += "\nSupersedes: " + supersedes
            self.engram(topic, body, "opencode-memory/" + identity, kind, target)
            self.db.execute(
                "INSERT INTO notes(project,id,topic,kind,category,session,text,evidence,source,fingerprint,replaced) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (target, identity, topic, kind, category, session, candidate["text"],
                 candidate["evidence"], candidate["source"], current["fingerprint"], supersedes),
            )
            self.db.executemany("INSERT INTO retired_preferences(project,id) VALUES (?,?)",
                                [(target, identifier) for identifier in retired])
            self.db.commit()
            return {"action": "saved", "id": identity}
        finally:
            if self.db.in_transaction:
                self.db.rollback()

    def recall(self, query):
        words = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
        preferences = self.preferences()
        rows = preferences + self.db.execute("""
            SELECT n.* FROM notes n WHERE project=? AND kind!='preference'
            AND (kind='checkpoint' OR rowid = (
                SELECT max(rowid) FROM notes WHERE project=n.project AND topic=n.topic
            )) ORDER BY rowid DESC LIMIT 600
        """, (self.project,)).fetchall()
        matches = semantic_matches(query, [row["text"] for row in preferences]) if not SECRET.search(query) else None
        semantic = matches or set()
        results = []
        for position, row in enumerate(rows):
            topic, kind = row["topic"], row["kind"]
            if SECRET.search(row["text"] + "\n" + row["evidence"]):
                continue
            index = set(re.findall(r"[a-z0-9]{3,}", (" ".join((topic, row["text"], row["evidence"]))).lower()))
            score = len(words & index)
            fallback = kind == "preference" and matches is None
            if words and not score and position not in semantic and not fallback:
                continue
            result = {key: row[key] for key in ("topic", "kind", "text", "evidence", "source", "recorded")}
            if kind == "preference":
                result["scope"] = "global" if row["project"] == GLOBAL else "project"
            if kind == "fact":
                result["status"] = ("source unchanged; confirm applicability" if row["fingerprint"]
                                    and source_hash(self.root, row["source"]) == row["fingerprint"]
                                    else "unverified; source changed or is missing")
            elif kind == "checkpoint":
                result["status"] = "historical observation"
            results.append((max(score, int(position in semantic)), result))
        return [row for _, row in sorted(results, key=lambda item: (item[1].get("scope") == "project", item[0]), reverse=True)[:10]]


def run(payload):
    candidate = payload.get("candidate")
    memory = Memory(payload["root"])
    operation = payload["operation"]
    if operation == "recall":
        return memory.recall(payload["query"])
    if operation == "observation":
        return memory.observe(candidate, payload["session"])
    if operation == "prepare":
        memory.prepare(candidate, "unavailable")
        verdict = classify(candidate)
        return {"verdict": verdict, "plan": memory.prepare(candidate, verdict)}
    if operation == "commit":
        return memory.commit(candidate, payload["session"], payload["verdict"],
                             payload["plan"], payload["review"])
    raise ValueError("Unknown memory operation.")


def preference_feedback(storage):
    if not storage.is_file():
        return
    with closing(sqlite3.connect(storage.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT 'preference_review' AS decision_task, "
            "CASE review WHEN 'defer' THEN 2 ELSE 1 END AS schema_version, "
            "project,category,proposal,context,review,review_type,model_choice,recorded "
            "FROM preference_feedback ORDER BY id"
        )
        yield from map(dict, rows)


def export_feedback(destination):
    from itertools import chain
    from decision_feedback import iter_reviewed

    directory = HOME / ".engram" / "opencode-policy"
    rows = chain(preference_feedback(directory / "policy.sqlite3"), iter_reviewed(directory))
    with Path(destination).open("x", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) == 3 and sys.argv[1] == "export-feedback":
        export_feedback(sys.argv[2])
        sys.exit()
    try:
        print(json.dumps(run(json.load(sys.stdin))))
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error) if isinstance(error, ValueError) else "Local memory operation failed."}))
        sys.exit(1)
