"""Private, bounded Forge routing state. No prompt, credential or raw ID storage."""

import hashlib, hmac, os, re, sqlite3, stat, time, math
from pathlib import Path


def header(headers, name):
    values = [v for k, v in headers if k.lower() == name]
    if not values:
        return b""
    if len(values) != 1 or not re.fullmatch(rb"[a-zA-Z0-9._:-]{1,128}", values[0]):
        raise ValueError("ambiguous identifier")
    return values[0]


def digest(owner, kind, value):
    return (
        hmac.digest(owner, b"forge-v1:" + kind + b":" + value, "sha256")
        if value
        else None
    )


def billing(value):
    if not isinstance(value, dict):
        return {}
    go = value.get("opencode")
    if (
        not isinstance(go, dict)
        or go.get("estimated") is not False
        and "estimated" in go
    ):
        return {}
    source = go.get("billing_source")
    if source not in ("go", "go-plus", "free", "balance"):
        return {}

    def amount(n):
        if type(n) in (int, float) and 0 <= n <= 1e9 and math.isfinite(n):
            return n

    return dict(
        source=source,
        billed=amount(value.get("cost")),
        allowance=amount(go.get("allowance")) if source in ("go", "go-plus") else None,
        list_cost=amount(go.get("list_cost")),
    )


def cache_fields(value, counts):
    p = value.get("prompt_tokens_details")
    p = p if isinstance(p, dict) else {}
    go = value.get("opencode")
    tok = go.get("tokens") if isinstance(go, dict) else None
    tok = tok if isinstance(tok, dict) else {}
    found = {}

    def valid(n):
        return type(n) is int and 0 <= n <= counts["prompt_tokens"]

    for n in (
        tok.get("cache_read"),
        p.get("cached_tokens"),
        value.get("prompt_cache_hit_tokens"),
        value.get("cache_read_input_tokens"),
    ):
        if valid(n):
            found["cached_tokens"] = n
            break
    a, b = tok.get("cache_write_5m"), tok.get("cache_write_1h")
    for n in (
        a + b if valid(a) and valid(b) else None,
        p.get("cache_creation_tokens"),
        value.get("cache_creation_input_tokens"),
    ):
        if valid(n) and n + found.get("cached_tokens", 0) <= counts["prompt_tokens"]:
            found["cache_creation_tokens"] = n
            break
    if found:
        counts["prompt_tokens_details"] = found


class State:
    def __init__(self):
        self.db = None
        path = os.environ.get("STATE_DIRECTORY")
        if not path:
            return
        root = Path(path)
        # DynamicUser may expose the private directory by systemd's root-owned link.
        if (
            root == Path("/var/lib/forge-litellm")
            and root.is_symlink()
            and root.lstat().st_uid == 0
            and root.resolve(strict=True) == Path("/var/lib/private/forge-litellm")
        ):
            root = root.resolve(strict=True)
        st = root.lstat()
        if (
            not root.is_absolute()
            or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
        ):
            raise ValueError("unsafe service directory")
        f = root / "routing-v1.sqlite"
        fd = os.open(f, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            s = os.fstat(fd)
            if (
                not stat.S_ISREG(s.st_mode)
                or s.st_nlink != 1
                or s.st_uid != os.getuid()
                or s.st_mode & 0o077
            ):
                raise ValueError("unsafe routing state")
        finally:
            os.close(fd)
        self.db = sqlite3.connect(f, timeout=0.25)
        self.db.executescript("""
  CREATE TABLE IF NOT EXISTS decisions(id BLOB PRIMARY KEY,tier TEXT NOT NULL, stamp REAL NOT NULL);
  CREATE TABLE IF NOT EXISTS accounts(account TEXT PRIMARY KEY, failed REAL NOT NULL);
  CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY,stamp REAL,session BLOB,task BLOB,model TEXT,tier TEXT,effort TEXT,status INTEGER,completed INTEGER,cancelled INTEGER,prompt INTEGER,output INTEGER,reasoning INTEGER,cache_read INTEGER,cache_write INTEGER,source TEXT,billed REAL,allowance REAL,list_cost REAL,depth INTEGER);
  """)

    def get(self, key, ttl):
        if self.db is None or not key:
            return None
        r = self.db.execute(
            "SELECT tier,stamp FROM decisions WHERE id=?", (key,)
        ).fetchone()
        if r and 0 <= time.time() - r[1] < ttl:
            return r[0]

    def put(self, key, tier, ttl, limit):
        if self.db is None or not key:
            return
        now = time.time()
        with self.db:
            self.db.execute(
                "DELETE FROM decisions WHERE stamp<=? OR stamp>?", (now - ttl, now)
            )
            self.db.execute(
                "INSERT OR REPLACE INTO decisions VALUES (?,?,?)", (key, tier, now)
            )
            self.db.execute(
                "DELETE FROM decisions WHERE id IN (SELECT id FROM decisions ORDER BY stamp DESC,rowid DESC LIMIT -1 OFFSET ?)",
                (limit,),
            )

    def blocked(self, account):
        if self.db is None:
            return None
        row = self.db.execute(
            "SELECT failed FROM accounts WHERE account=?", (account,)
        ).fetchone()
        return row[0] if row else None

    def record(
        self, account, session, task, model, tier, effort, result, probe=None, depth=0
    ):
        if self.db is None:
            return
        u = result.get("usage") or {}
        p = u.get("prompt_tokens_details", {})
        c = u.get("completion_tokens_details", {})
        costs = result.get("billing") or {}
        status = result.get("status")
        with self.db:
            if status == 401:
                self.db.execute(
                    "INSERT OR REPLACE INTO accounts VALUES (?,?)",
                    (account, time.time()),
                )
            elif (
                probe is not None
                and status == 200
                and result.get("completed")
                and not result.get("cancelled")
                and result.get("finish_reason") == "stop"
            ):
                self.db.execute(
                    "DELETE FROM accounts WHERE account=? AND failed=?",
                    (account, probe),
                )
            cur = self.db.execute(
                "INSERT INTO attempts VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    session,
                    task,
                    model,
                    tier,
                    effort,
                    status,
                    result.get("completed"),
                    result.get("cancelled"),
                    u.get("prompt_tokens"),
                    u.get("completion_tokens"),
                    c.get("reasoning_tokens"),
                    p.get("cached_tokens"),
                    p.get("cache_creation_tokens"),
                    costs.get("source"),
                    costs.get("billed"),
                    costs.get("allowance"),
                    costs.get("list_cost"),
                    depth,
                ),
            )
            self.db.execute(
                "DELETE FROM attempts WHERE id<=?", (cur.lastrowid - 50000,)
            )
