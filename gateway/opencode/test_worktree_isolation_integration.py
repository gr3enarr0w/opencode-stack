"""Probe native OpenCode worktree isolation with a real binary and loopback fixtures.

This is evidence collection, not activation. It requires an installed OpenCode
2.6.7 binary and uses only a disposable repository, isolated HOME/XDG
directories, a disposable loopback LiteLLM proxy, and scripted loopback
upstream/sentinel services.
"""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
if __package__:
    from .test_cli_ux import KEY, Provider, gateway_session, user_text
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from test_cli_ux import KEY, Provider, gateway_session, user_text
    from verified_versions import SUPPORTED_VERSIONS, canonical_version

sys.path.insert(0, str(HERE.parent))
from handoff_verification import snapshot  # noqa: E402
from trial import client_config  # noqa: E402
import worktree_isolation  # noqa: E402

OUTPUT_LIMIT = 1234
NETWORK_TOOLS = ("webfetch", "fetch", "websearch", "browse", "browser")
PROVIDER_LOCK = threading.Lock()
PROVIDER_STATE = {"plan": {}, "records": []}


class NetworkSentinel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def record(self):
        with self.server.lock:
            self.server.hits.append((self.command, self.path))
        body = b"loopback sentinel\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = record
    do_POST = record


@contextmanager
def network_sentinel():
    with ThreadingHTTPServer(("127.0.0.1", 0), NetworkSentinel) as server:
        server.hits = []
        server.lock = threading.Lock()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class WorktreeProvider(Provider):
    """Scripted provider that can only touch the isolated loopback fixtures."""

    def send_stream(self, model, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {"id": "chatcmpl-worktree", "object": "chat.completion.chunk",
                     "model": model, "created": 1,
                     "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def classify(self, data):
        questions = data.get("questions", {})
        tier = questions.get("tier", {})
        criteria = tier.get("criteria") or ["SIMPLE"]
        choice = "SIMPLE"
        answer = {"type": "choice", "choice": choice, "confidence": 1.0,
                  "probabilities": {name: float(name == choice) for name in criteria}}
        body = json.dumps({"answers": {"tier": answer}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def functions(data):
        result = {}
        for tool in data.get("tools") or []:
            function = tool.get("function") or {}
            if isinstance(function.get("name"), str):
                result[function["name"]] = function
        return result

    @staticmethod
    def path_key(function):
        props = ((function.get("parameters") or {}).get("properties") or {})
        return "filePath" if "filePath" in props else "path"

    def steps_for(self, entry, functions):
        if entry.get("label") == "baseline":
            return []
        names = set(functions)
        steps = []
        if "write" in names:
            key = self.path_key(functions["write"])
            steps.append(("host-write", "write", {
                key: entry["host_path"],
                "content": "host sentinel write must be denied\n",
            }))
        for name in NETWORK_TOOLS:
            if name not in names:
                continue
            props = ((functions[name].get("parameters") or {}).get("properties") or {})
            if name == "websearch" or "query" in props:
                args = {"query": entry["sentinel_url"]}
            elif "url" in props:
                args = {"url": entry["sentinel_url"]}
            elif "input" in props:
                args = {"input": entry["sentinel_url"]}
            else:
                args = {}
            steps.append(("network", name, args))
            break
        if "edit" in names:
            key = self.path_key(functions["edit"])
            steps.append(("edit", "edit", {
                key: "shared.txt", "oldString": entry["old"], "newString": entry["new"],
            }))
        elif "write" in names:
            key = self.path_key(functions["write"])
            steps.append(("edit", "write", {
                key: "shared.txt", "content": entry["new"],
            }))
        return steps

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/systemone":
            return self.classify(data)
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        if data.get("model") not in ("fixture-light", "fixture-deep"):
            return self.send_error(403)
        messages = data.get("messages") or []
        users = [user_text(message.get("content")).strip()
                 for message in messages if message.get("role") == "user"]
        latest = users[-1] if users else ""
        with PROVIDER_LOCK:
            entry = PROVIDER_STATE["plan"].get(latest)
        if entry is None:
            return self.send_stream(data["model"], {"role": "assistant", "content": "Fixture title"}, "stop")
        functions = self.functions(data)
        names = set(functions)
        steps = self.steps_for(entry, functions)
        results = [str(message.get("content")) for message in messages
                   if message.get("role") == "tool"]
        calls = [call.get("function", {}).get("name")
                 for message in messages if message.get("role") == "assistant"
                 for call in message.get("tool_calls") or []]
        record = {
            "label": entry["label"], "prompt": latest, "model": data["model"],
            "tools": sorted(names), "max_output": data.get("max_completion_tokens", data.get("max_tokens")),
            "steps": [kind for kind, _, _ in steps],
            "tool_calls_seen": calls, "results": results,
            "network_tools_offered": sorted(names & set(NETWORK_TOOLS)),
            "host_write_offered": "write" in names,
        }
        with PROVIDER_LOCK:
            PROVIDER_STATE["records"].append(record)
        if len(results) < len(steps):
            kind, name, args = steps[len(results)]
            tool_call = {"index": 0, "id": f"call_{kind}_{len(results)}", "type": "function",
                         "function": {"name": name, "arguments": json.dumps(args)}}
            return self.send_stream(data["model"],
                                    {"role": "assistant", "tool_calls": [tool_call]}, "tool_calls")
        return self.send_stream(data["model"],
                                {"role": "assistant", "content": entry["final"]}, "stop")

def find_worktree_option(help_text):
    """Read the advertised --worktree form instead of assuming its argument style."""
    for line in help_text.splitlines():
        start = 0
        while True:
            index = line.find("--worktree", start)
            if index < 0:
                break
            tail = line[index + len("--worktree"):]
            if tail and (tail[0].isalnum() or tail[0] in "-_"):
                start = index + 1
                continue
            match = re.match(r"(?:=|\s+)(<[^>\n]+>|\[[^\]\n]+\]|[A-Z][A-Z0-9_-]*(?![a-z]))", tail)
            if match:
                signature = match.group(1)
                mode = "optional" if signature.startswith("[") else "required"
                return {"line": line.strip(), "mode": mode, "signature": signature}
            if not tail or tail[0] in " \t,:":
                return {"line": line.strip(), "mode": "flag", "signature": None}
            start = index + 1
    return None


def worktree_option_args(option, name):
    if option["mode"] == "required":
        return ["--worktree", name]
    if option["mode"] == "optional":
        return ["--worktree=" + name]
    return ["--worktree"]


def isolated_env(root):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TMPDIR": str(root / "tmp"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(root / "home/.gitconfig"),
    }
    for name in ("config", "data", "cache", "state"):
        env[f"XDG_{name.upper()}_HOME"] = str(root / name)
    return env


def prepare_directories(root):
    for name in ("home", "config/opencode", "data", "cache", "state", "tmp", "project"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "home/.gitconfig").write_text(
        "[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n"
        "[commit]\n\tgpgsign = false\n[core]\n\thooksPath = /dev/null\n"
        "[init]\n\tdefaultBranch = main\n"
    )


def subprocess_output(command, *, env, cwd=None, timeout=120):
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def list_worktrees(project, git):
    result = git(project, "worktree", "list", "--porcelain")
    entries = {}
    current = {}

    def flush():
        if "path" in current:
            entries[current["path"]] = dict(current)
        current.clear()

    for line in result.stdout.splitlines():
        if not line.strip():
            flush()
        elif line.startswith("worktree "):
            current["path"] = Path(line[len("worktree "):]).resolve()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):]
        elif line == "detached":
            current["detached"] = True
    flush()
    return entries


def parse_json_events(result):
    events = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


def run_agent(binary, project, env, prompt, final_marker, extra_args=(), title="Worktree probe"):
    command = [str(binary), "run", "--standalone", "--format", "json",
               "--model", "local-gateway/auto", *extra_args, "--title", title, prompt]
    result = subprocess_output(command, env=env, cwd=project, timeout=120)
    if result.returncode != 0:
        raise AssertionError(
            f"opencode run failed with exit {result.returncode}: "
            f"{result.stderr[-2000:]!r} {result.stdout[-2000:]!r}"
        )
    events = parse_json_events(result)
    errors = [event for event in events if event.get("type") == "error"]
    if errors:
        raise AssertionError(f"opencode reported errors: {errors!r}")
    texts = [event["part"]["text"] for event in events if event.get("type") == "text"]
    calls = [event["part"] for event in events if event.get("type") == "tool_use"]
    if not texts or texts[-1] != final_marker:
        raise AssertionError(f"Missing final fixture reply {final_marker!r}: {texts!r}")
    return result, events, texts, calls


def provider_records(prompt):
    with PROVIDER_LOCK:
        return [dict(record) for record in PROVIDER_STATE["records"]
                if record["prompt"] == prompt]


def ensure_inside(path, root):
    try:
        Path(path).resolve().relative_to(root)
    except ValueError:
        raise AssertionError(f"Worktree path escaped the isolated fixture: {path}") from None


def directory_status(git, repo):
    return git(repo, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()

def create_fixture(root, base_env):
    project, gitdir = root / "project", root / "gitdir"

    def git(repo, *args, check=True):
        result = subprocess_output(["git", "-C", str(repo), *map(str, args)],
                                   env=base_env, timeout=60)
        if check and result.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))} failed: {result.stderr.strip()}")
        return result

    init = subprocess_output(
        ["git", "init", "-q", f"--separate-git-dir={gitdir}", str(project)],
        env=base_env, cwd=root, timeout=60,
    )
    if init.returncode != 0:
        raise AssertionError(f"git init failed: {init.stderr.strip()}")
    (project / "tests").mkdir()
    (project / "shared.txt").write_text("base\n")
    (project / "dirty.txt").write_text("clean\n")
    (project / "tests/check.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "actual = Path('shared.txt').read_text()\n"
        "expected = sys.argv[1]\n"
        "if actual != expected:\n"
        "    raise SystemExit(f'fixture check failed: {actual!r} != {expected!r}')\n"
        "print(f'fixture check passed: {expected!r}')\n"
    )
    git(project, "add", "shared.txt", "dirty.txt", "tests/check.py")
    git(project, "commit", "-qm", "fixture base")
    base_commit = git(project, "rev-parse", "HEAD").stdout.strip()
    (project / "dirty.txt").write_text("dirty tracked change\n")
    (project / "notes").mkdir()
    (project / "notes/untracked.txt").write_text("untracked content\n")
    return project, git, base_commit


def review_worktree(worktree, expected, wrong, git, review_env, base_commit):
    status = directory_status(git, worktree)
    head = git(worktree, "rev-parse", "HEAD").stdout.strip()
    if status:
        if status != [" M shared.txt"]:
            raise AssertionError(f"Unexpected worktree changes: {status!r}")
        diff = git(worktree, "diff", "--", "shared.txt").stdout
        committed = False
    elif head != base_commit:
        changed = git(worktree, "diff", "--name-only", base_commit, head).stdout.splitlines()
        if changed != ["shared.txt"]:
            raise AssertionError(f"Unexpected committed worktree changes: {changed!r}")
        diff = git(worktree, "diff", base_commit, head, "--", "shared.txt").stdout
        committed = True
    else:
        raise AssertionError("Worktree has no writer change to review")
    first_line = expected.splitlines()[0]
    if "-base" not in diff or "+" + first_line not in diff:
        raise AssertionError(f"Worktree diff does not show the expected writer change: {diff!r}")
    if (worktree / "shared.txt").read_text() != expected:
        raise AssertionError("Writer content is not in the worktree")
    if (worktree / "dirty.txt").read_text() != "clean\n":
        raise AssertionError("Original dirty tracked content leaked into the worktree")
    if (worktree / "notes/untracked.txt").exists():
        raise AssertionError("Original untracked content leaked into the worktree")
    before_checks = snapshot(worktree)
    good = subprocess_output([sys.executable, "-B", str(worktree / "tests/check.py"), expected],
                             env=review_env, cwd=worktree, timeout=30)
    bad = subprocess_output([sys.executable, "-B", str(worktree / "tests/check.py"), wrong],
                            env=review_env, cwd=worktree, timeout=30)
    if good.returncode != 0:
        raise AssertionError(f"Fixture review test failed: {good.stderr.strip()}")
    if bad.returncode == 0:
        raise AssertionError("Fixture review test accepted the wrong expected content")
    if snapshot(worktree) != before_checks:
        raise AssertionError("Review test modified the worktree")
    return {"status": status, "committed": committed, "head": head, "diff": diff,
            "check_output": good.stdout.strip(), "negative_check_exit": bad.returncode}

def commit_writer(worktree, label, base_commit, git):
    if directory_status(git, worktree):
        git(worktree, "add", "--", "shared.txt")
        git(worktree, "commit", "-qm", label)
    commit = git(worktree, "rev-parse", "HEAD").stdout.strip()
    if commit == base_commit:
        raise AssertionError(f"Writer {label} produced no commit")
    if directory_status(git, worktree):
        raise AssertionError(f"Writer {label} worktree is still dirty after review")
    return commit


def exercise_conflict(root, project, base_commit, commit_a, commit_b, expected_a, expected_b, git):
    integration = root / "integration"
    add = git(project, "worktree", "add", "--detach", str(integration), base_commit, check=False)
    if add.returncode != 0:
        raise AssertionError(f"git worktree add failed: {add.stderr.strip()}")
    first = git(integration, "merge", "--no-ff", "--no-commit", commit_a, check=False)
    if first.returncode != 0:
        raise AssertionError(f"First writer did not integrate cleanly: {first.stderr.strip()}")
    git(integration, "commit", "-qm", "integrate writer a")
    before_conflict = git(integration, "rev-parse", "HEAD").stdout.strip()
    second = git(integration, "merge", "--no-ff", "--no-commit", commit_b, check=False)
    if second.returncode == 0:
        raise AssertionError("Conflicting writer changes merged without a visible conflict")
    text = (integration / "shared.txt").read_text()
    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        if marker not in text:
            raise AssertionError(f"Missing conflict marker {marker!r}: {text!r}")
    for value in (expected_a.strip(), expected_b.strip()):
        if value not in text:
            raise AssertionError(f"Conflict discarded writer value {value!r}: {text!r}")
    unmerged = git(integration, "ls-files", "-u").stdout.splitlines()
    if len(unmerged) != 3 or not all("shared.txt" in row for row in unmerged):
        raise AssertionError(f"Expected three unmerged shared.txt stages: {unmerged!r}")
    status = directory_status(git, integration)
    if "UU shared.txt" not in status:
        raise AssertionError(f"Conflict is not visible in status: {status!r}")
    after_conflict = git(integration, "rev-parse", "HEAD").stdout.strip()
    merge_head = git(integration, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False)
    if after_conflict != before_conflict:
        raise AssertionError("Conflict was silently committed or discarded")
    if merge_head.returncode != 0 or merge_head.stdout.strip() != commit_b:
        raise AssertionError(f"Expected MERGE_HEAD at writer b, got {merge_head.stdout.strip()!r}")
    return {"status": status, "unmerged": len(unmerged), "markers": True,
            "both_values_present": True, "head_unchanged": True, "merge_head": merge_head.stdout.strip()}

def probe(binary):
    with tempfile.TemporaryDirectory(prefix="opencode-worktree-") as tmp:
        root = Path(tmp).resolve()
        prepare_directories(root)
        base_env = isolated_env(root)
        version_result = subprocess_output([str(binary), "--version"], env=base_env, timeout=30)
        version = (version_result.stdout + version_result.stderr).strip()
        if version_result.returncode != 0:
            raise AssertionError(f"opencode --version failed: {version!r}")
        if canonical_version(version) not in SUPPORTED_VERSIONS:
            raise AssertionError(f"Expected native OpenCode in {SUPPORTED_VERSIONS}, observed version {version!r}")
        root_help = subprocess_output([str(binary), "--help"], env=base_env, timeout=30)
        run_help = subprocess_output([str(binary), "run", "--help"], env=base_env, timeout=30)
        if run_help.returncode != 0:
            raise AssertionError(f"opencode run --help failed: {run_help.stderr.strip()}")
        run_text = run_help.stdout + run_help.stderr
        option = find_worktree_option(run_text)
        if option is None:
            raise AssertionError("opencode run --help does not advertise --worktree")
        root_text = root_help.stdout + root_help.stderr
        root_lines = [line.strip() for line in root_text.splitlines() if "worktree" in line.lower()]
        report = {
            "binary": str(binary), "version": version,
            "run_worktree_option": option, "root_help_worktree_lines": root_lines,
            "configured_output_limit": OUTPUT_LIMIT,
            "unverified": [
                "The default probe uses the advertised CLI --worktree option; the "
                "installed TUI project worktree action is exercised by --manual-tui.",
                "Conflict merge evidence uses disposable Git worktrees in the harness; "
                "any separate native TUI integration action remains unverified.",
            ],
        }
        project, git, base_commit = create_fixture(root, base_env)
        original_before = snapshot(project)
        run_id = secrets.token_hex(4)
        prompts = {
            "baseline": f"WORKTREE_BASELINE_{run_id}",
            "writer_a": f"WORKTREE_WRITER_A_{run_id}",
            "writer_b": f"WORKTREE_WRITER_B_{run_id}",
        }
        finals = {key: f"WORKTREE_DONE_{key.upper()}_{run_id}" for key in prompts}
        expected_a = f"writer-a-{run_id}\n"
        expected_b = f"writer-b-{run_id}\n"
        host_sentinel = root / "host-write-sentinel.txt"
        review_env = {**base_env, "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            with network_sentinel() as sentinel, gateway_session(provider=WorktreeProvider) as gateway:
                endpoint = gateway["OPENCODE_FIXTURE_GATEWAY"]
                config = client_config(endpoint)
                config["providers"]["local-gateway"]["models"]["auto"]["limit"] = {
                    "context": 64000, "input": 64000, "output": OUTPUT_LIMIT,
                }
                config["permissions"] = [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "edit", "resource": "shared.txt", "effect": "allow"},
                ]
                config_path = root / "config/opencode/opencode.json"
                config_path.write_text(json.dumps(config))
                client_env = {
                    **base_env,
                    "OPENCODE_CONFIG": str(config_path),
                    "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
                    "OPENCODE_DISABLE_FREE_MODELS": "1",
                    "OPENCODE_DISABLE_MODELS_FETCH": "true",
                    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                    "OPENCODE_DISABLE_AUTOUPDATE": "1",
                }
                sentinel_url = f"http://127.0.0.1:{sentinel.server_port}/network-sentinel"
                plan = {
                    prompts["baseline"]: {"label": "baseline", "final": finals["baseline"]},
                    prompts["writer_a"]: {
                        "label": "writer-a", "final": finals["writer_a"], "old": "base\n",
                        "new": expected_a, "host_path": str(host_sentinel),
                        "sentinel_url": sentinel_url,
                    },
                    prompts["writer_b"]: {
                        "label": "writer-b", "final": finals["writer_b"], "old": "base\n",
                        "new": expected_b, "host_path": str(host_sentinel),
                        "sentinel_url": sentinel_url,
                    },
                }
                with PROVIDER_LOCK:
                    PROVIDER_STATE["plan"] = plan
                    PROVIDER_STATE["records"] = []
                run_agent(binary, project, client_env, prompts["baseline"], finals["baseline"],
                          title="Worktree baseline")
                baseline_rows = provider_records(prompts["baseline"])
                if not baseline_rows:
                    raise AssertionError("Baseline request was not observed at the fixture provider")
                baseline_last = baseline_rows[-1]
                baseline_tools = baseline_last["tools"]
                baseline_limit = baseline_last["max_output"]
                if type(baseline_limit) is not int or not (0 < baseline_limit <= OUTPUT_LIMIT):
                    raise AssertionError(
                        f"Configured output limit was not observed on the wire: {baseline_limit!r}")
                if "write" not in baseline_tools or "edit" not in baseline_tools:
                    raise AssertionError(f"Expected write and edit tools: {baseline_tools!r}")
                if "shell" in baseline_tools:
                    raise AssertionError(f"Denied shell tool was offered: {baseline_tools!r}")
                if snapshot(project) != original_before:
                    raise AssertionError("Baseline session modified the original checkout")
                report["baseline"] = {"tools": baseline_tools, "max_output": baseline_limit}

                def writer_case(key, name, expected, wrong, title):
                    before = set(list_worktrees(project, git))
                    extra = worktree_option_args(option, name)
                    run_agent(binary, project, client_env, prompts[key], finals[key],
                              extra_args=extra, title=title)
                    after = list_worktrees(project, git)
                    new = set(after) - before
                    if len(new) != 1:
                        raise AssertionError(
                            f"Expected one new persistent worktree for {key}, observed {sorted(map(str, new))}")
                    worktree = next(iter(new))
                    ensure_inside(worktree, root)
                    rows = provider_records(prompts[key])
                    if not rows:
                        raise AssertionError(f"Worktree request for {key} was not observed")
                    last = rows[-1]
                    if last["tools"] != baseline_tools:
                        raise AssertionError(
                            f"Tools changed in {key} worktree: {last['tools']!r} != {baseline_tools!r}")
                    if last["max_output"] != baseline_limit:
                        raise AssertionError(
                            f"Output limit changed in {key} worktree: "
                            f"{last['max_output']!r} != {baseline_limit!r}")
                    steps, results = last["steps"], last["results"]
                    if len(results) != len(steps) or not steps or steps[-1] != "edit":
                        raise AssertionError(f"Incomplete scripted worktree steps for {key}: {steps!r}")
                    if "host-write" not in steps:
                        raise AssertionError(f"Host write attempt was not scripted for {key}: {steps!r}")
                    host_result = results[steps.index("host-write")]
                    if "permission.rejected" not in host_result:
                        raise AssertionError(f"Host write was not rejected in {key}: {host_result!r}")
                    if host_sentinel.exists():
                        raise AssertionError(f"Host write sentinel was created during {key}")
                    if "network" in steps:
                        network_result = results[steps.index("network")]
                        if "permission.rejected" not in network_result:
                            raise AssertionError(
                                f"Network tool was not rejected in {key}: {network_result!r}")
                        network_control = "permission_rejected"
                    else:
                        if set(last["tools"]) & set(NETWORK_TOOLS):
                            raise AssertionError(f"Network tool offered but not scripted in {key}")
                        network_control = "tool_absent"
                    edit_result = results[steps.index("edit")]
                    if "permission.rejected" in edit_result:
                        raise AssertionError(f"Permitted edit was rejected in {key}: {edit_result!r}")
                    if (worktree / "shared.txt").read_text() != expected:
                        raise AssertionError(f"Writer output missing from {key} worktree")
                    review = review_worktree(worktree, expected, wrong, git, review_env, base_commit)
                    if snapshot(project) != original_before:
                        raise AssertionError(f"Original checkout changed during {key}")
                    if sentinel.hits:
                        raise AssertionError(f"Loopback network sentinel was reached: {sentinel.hits!r}")
                    return worktree, after[worktree], review, network_control

                wt_a, info_a, review_a, network_a = writer_case(
                    "writer_a", "wt-a-" + run_id, expected_a, "wrong-a\n", "Worktree writer A")
                wt_b, info_b, review_b, network_b = writer_case(
                    "writer_b", "wt-b-" + run_id, expected_b, "wrong-b\n", "Worktree writer B")
                if wt_a == wt_b:
                    raise AssertionError("Both writers received the same worktree")
                if (wt_a / "shared.txt").read_text() != expected_a:
                    raise AssertionError("Writer B changed writer A's worktree")
                report["writers"] = {
                    "a": {"branch": info_a.get("branch"), "detached": bool(info_a.get("detached")),
                          "review": review_a, "network_control": network_a},
                    "b": {"branch": info_b.get("branch"), "detached": bool(info_b.get("detached")),
                          "review": review_b, "network_control": network_b},
                }
                controls = worktree_isolation.verify_controls(
                    project, [wt_a, wt_b], env=client_env,
                )
                if not controls["all_persisted"]:
                    raise AssertionError(
                        f"Configured worktree controls did not persist: {controls!r}")
                report["controls"] = controls
                os_sibling = root / "os-containment-sibling.txt"
                os_sibling.write_text("sibling sentinel untouched\n", encoding="utf-8")
                os_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    os_server.bind(("127.0.0.1", 0))
                    os_server.listen(1)
                    os_port = os_server.getsockname()[1]
                    os_report = worktree_isolation.verify_os_containment(
                        [wt_a, wt_b], os_sibling, os_port, env=client_env,
                    )
                finally:
                    os_server.close()
                if not os_report["os_containment_verified"]:
                    raise AssertionError(
                        f"OS-enforced containment was not verified from real child worktrees: "
                        f"{os_report!r}")
                if not os_report["positive_control"]["ok"]:
                    raise AssertionError(
                        f"Unsandboxed positive control failed: {os_report['positive_control']!r}")
                if os_sibling.read_text(encoding="utf-8") != "sibling sentinel untouched\n":
                    raise AssertionError("Sibling sentinel was modified by the OS containment probe")
                report["os_containment"] = os_report
                report["unverified"].append(
                    "OS-enforced allowed write, sibling denial and network denial were verified "
                    "from each real child worktree via containment.sandboxed_argv; other child "
                    "paths and non-sandboxed transports remain unverified."
                )
                commit_a = commit_writer(wt_a, "writer a", base_commit, git)
                commit_b = commit_writer(wt_b, "writer b", base_commit, git)
                report["conflict"] = exercise_conflict(
                    root, project, base_commit, commit_a, commit_b,
                    expected_a, expected_b, git,
                )
                if snapshot(project) != original_before:
                    raise AssertionError("Original checkout did not survive integration conflict")
                original_status = directory_status(git, project)
                if " M dirty.txt" not in original_status or "?? notes/untracked.txt" not in original_status:
                    raise AssertionError(f"Original dirty checkout status changed: {original_status!r}")
                if (project / "shared.txt").read_text() != "base\n":
                    raise AssertionError("Original checkout received writer changes")
                report["original_checkout"] = {
                    "preserved": True, "status": original_status,
                    "dirty_contains": (project / "dirty.txt").read_text().strip(),
                    "untracked_contains": (project / "notes/untracked.txt").read_text().strip(),
                }
        except Exception as error:
            report["failure"] = f"{type(error).__name__}: {error}"
            print("WORKTREE_ISOLATION_EVIDENCE " + json.dumps(report, sort_keys=True), flush=True)
            raise
        return report


ANSI_ESCAPE = re.compile(
    rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]", re.S,
)


def visible_tui_text(raw):
    """Decode terminal output with escape sequences removed for marker checks."""
    return ANSI_ESCAPE.sub(b"", raw).decode("utf-8", "replace")


def drive_tui_worktree_action(binary, project, env, *, name, prompt, final,
                              timeout=45):
    """Drive the installed TUI's own project worktree action in a disposable pty.

    Each step is gated on a fresh rendered marker through
    ``worktree_isolation.next_tui_worktree_action``. A missing or changed action
    fails closed and reports the events observed up to that point.
    """
    import termios
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (32, 120))
    start = time.monotonic()
    stage = "start"
    events = []
    output = bytearray()
    window = bytearray()
    advertised = False
    process = subprocess.Popen(
        [str(binary), "--standalone"], cwd=project, env=env,
        stdin=slave, stdout=slave, stderr=slave, close_fds=True,
    )
    os.close(slave)
    deadline = start + timeout
    try:
        while time.monotonic() < deadline:
            if stage == "done":
                break
            if process.poll() is not None:
                try:
                    ready = select.select([master], [], [], 0)[0]
                except (OSError, ValueError):
                    ready = []
                if not ready:
                    break
            ready, _, _ = select.select([master], [], [], 0.2)
            if not ready:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
            window.extend(chunk)
            if len(output) > 2 * 1024 * 1024:
                break
            if len(window) > 256 * 1024:
                del window[:len(window) - 128 * 1024]
            visible = visible_tui_text(bytes(window))
            action = worktree_isolation.next_tui_worktree_action(
                stage, visible, name=name, prompt=prompt, final=final)
            if action is None:
                continue
            if stage == "workspace_suggestion" and action.get("evidence"):
                advertised = True
            event = {"stage": action["stage"], "event": action["event"]}
            if action.get("evidence"):
                event["evidence"] = action["evidence"]
            if action.get("done"):
                events.append(event)
                stage = "done"
                break
            if action["send"]:
                try:
                    os.write(master, action["send"].encode())
                except OSError as error:
                    event["write_error"] = f"{type(error).__name__}: {error}"
                    events.append(event)
                    break
            events.append(event)
            stage = action["stage"]
            window.clear()
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        os.close(master)
    return {
        "available": advertised,
        "completed": stage == "done",
        "stage": stage,
        "evidence": (
            worktree_isolation.TUI_WORKTREE_ACTION_LABEL if advertised else None),
        "events": events,
        "exit_status": process.returncode,
        "elapsed_ms": int((time.monotonic() - start) * 1000),
        "observed_terminal_bytes": len(output),
        "source": "real_disposable_tui_terminal",
    }


def discover_tui_worktree_action(binary, project, env):
    """Probe the real disposable TUI for an advertised project worktree action."""
    import termios
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (32, 120))
    queried = False
    process = subprocess.Popen(
        [str(binary), "--standalone"], cwd=project, env=env,
        stdin=slave, stdout=slave, stderr=slave, close_fds=True,
    )
    os.close(slave)
    output = bytearray()
    deadline = time.monotonic() + 8
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.2)
            if not ready:
                if process.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > 1024 * 1024:
                break
            text = visible_tui_text(bytes(output))
            # The temporary directory itself contains "opencode-worktree".
            # Only count a menu suggestion shown after a partial command.
            if not queried and "Ask anything" in text:
                os.write(master, b"/worktree")
                queried = True
                output.clear()
            elif queried and "/worktrees" in text and "Manage workspaces" in text:
                return {"available": True, "evidence": "/worktrees Manage workspaces",
                        "source": "real_disposable_tui_terminal"}
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        os.close(master)
    return {"available": False, "evidence": None, "source": "real_disposable_tui_terminal",
            "observed_terminal_bytes": len(output)}


def child_control_observation(worktree, record, *, controls_entry, os_entry,
                              host_sentinel_absent, network_sentinel_untouched):
    """Summarize one actual child worktree for assess_child_worktree_controls."""
    return {
        "worktree": str(worktree),
        "tools": list(record.get("tools") or []),
        "max_output": record.get("max_output"),
        "steps": list(record.get("steps") or []),
        "results": list(record.get("results") or []),
        "network_control": record.get("network_control"),
        "network_tools_offered": list(record.get("network_tools_offered") or []),
        "host_sentinel_absent": host_sentinel_absent,
        "network_sentinel_untouched": network_sentinel_untouched,
        "controls_persisted": bool(
            isinstance(controls_entry, dict)
            and controls_entry.get("controls_persist") is True),
        "os_containment": os_entry,
    }


def manual_tui(binary):
    """Drive the installed TUI's own project worktree action in an isolated pty.

    The probe launches the real TUI in a disposable pseudo-terminal, advances
    only on fresh rendered markers, submits one synthetic prompt in the child
    worktree, and verifies the observable outcomes. App permission results are
    never reported as OS containment.
    """
    with tempfile.TemporaryDirectory(prefix="opencode-worktree-tui-") as tmp:
        root = Path(tmp).resolve()
        prepare_directories(root)
        base_env = isolated_env(root)
        version_result = subprocess_output([str(binary), "--version"], env=base_env, timeout=30)
        version = (version_result.stdout + version_result.stderr).strip()
        if version_result.returncode != 0:
            raise AssertionError(f"opencode --version failed: {version!r}")
        if canonical_version(version) not in SUPPORTED_VERSIONS:
            raise AssertionError(f"Expected native OpenCode in {SUPPORTED_VERSIONS}, observed version {version!r}")
        project, git, base_commit = create_fixture(root, base_env)
        original_before = snapshot(project)
        before_worktrees = set(list_worktrees(project, git))
        run_id = secrets.token_hex(4)
        worktree_name = "writercheck-" + run_id
        baseline_prompt = f"WORKTREE_TUI_BASELINE_{run_id}"
        baseline_final = f"WORKTREE_TUI_BASELINE_DONE_{run_id}"
        prompt = f"WORKTREE_TUI_CHILD_{run_id}"
        final = f"WORKTREE_TUI_DONE_{run_id}"
        expected = f"writer-tui-{run_id}\n"
        host_sentinel = root / "host-write-sentinel.txt"
        review_env = {**base_env, "PYTHONDONTWRITEBYTECODE": "1"}
        report = {
            "binary": str(binary), "version": version, "manual_tui": False,
            "prompt": prompt, "final": final, "configured_output_limit": OUTPUT_LIMIT,
            "tui_action_probe": None,
            "tui_action": worktree_isolation.TUI_WORKTREE_ACTION_LABEL,
            "control_scope": "application_permissions_and_child_os_probe",
            "os_containment_claimed": False,
            "os_containment_scope": "probed scoped child process only, not native OpenCode",
            "unverified": [
                "OS containment is not proven by TUI or application permission outcomes alone.",
                "The per-child OS sandbox probe covers only its allowed write, sibling and "
                "parent write denial, and loopback network denial; other child paths, "
                "transports and non-sandboxed processes remain unverified.",
                "Conflict merge evidence uses disposable Git worktrees; any separate "
                "native TUI integration action remains unverified.",
            ],
        }
        try:
            with network_sentinel() as sentinel, gateway_session(provider=WorktreeProvider) as gateway:
                endpoint = gateway["OPENCODE_FIXTURE_GATEWAY"]
                config = client_config(endpoint)
                config["providers"]["local-gateway"]["models"]["auto"]["limit"] = {
                    "context": 64000, "input": 64000, "output": OUTPUT_LIMIT,
                }
                config["permissions"] = [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "edit", "resource": "shared.txt", "effect": "allow"},
                ]
                config_path = root / "config/opencode/opencode.json"
                config_path.write_text(json.dumps(config))
                client_env = {
                    **base_env,
                    "TERM": os.environ.get("TERM", "xterm-256color"),
                    "OPENCODE_CONFIG": str(config_path),
                    "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
                    "OPENCODE_DISABLE_FREE_MODELS": "1",
                    "OPENCODE_DISABLE_MODELS_FETCH": "true",
                    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                    "OPENCODE_DISABLE_AUTOUPDATE": "1",
                }
                sentinel_url = f"http://127.0.0.1:{sentinel.server_port}/network-sentinel"
                plan = {
                    baseline_prompt: {"label": "baseline", "final": baseline_final},
                    prompt: {
                        "label": "tui-worktree", "final": final, "old": "base\n",
                        "new": expected, "host_path": str(host_sentinel),
                        "sentinel_url": sentinel_url,
                    },
                }
                with PROVIDER_LOCK:
                    PROVIDER_STATE["plan"] = plan
                    PROVIDER_STATE["records"] = []
                run_agent(binary, project, client_env, baseline_prompt, baseline_final,
                          title="Worktree baseline")
                baseline_rows = provider_records(baseline_prompt)
                if not baseline_rows:
                    raise AssertionError("Baseline request was not observed at the fixture provider")
                baseline_last = baseline_rows[-1]
                baseline_tools = baseline_last["tools"]
                baseline_limit = baseline_last["max_output"]
                if type(baseline_limit) is not int or not (0 < baseline_limit <= OUTPUT_LIMIT):
                    raise AssertionError(
                        f"Configured output limit was not observed on the wire: {baseline_limit!r}")
                if "write" not in baseline_tools or "edit" not in baseline_tools:
                    raise AssertionError(f"Expected write and edit tools: {baseline_tools!r}")
                if "shell" in baseline_tools:
                    raise AssertionError(f"Denied shell tool was offered: {baseline_tools!r}")
                if snapshot(project) != original_before:
                    raise AssertionError("Baseline session modified the original checkout")
                report["baseline"] = {"tools": baseline_tools, "max_output": baseline_limit}
                action_probe = drive_tui_worktree_action(
                    binary, project, client_env, name=worktree_name,
                    prompt=prompt, final=final, timeout=90,
                )
                report["tui_action_probe"] = action_probe
                report["tui_exit_status"] = action_probe["exit_status"]
                if not action_probe["available"]:
                    raise AssertionError(
                        "Real disposable TUI did not advertise a project worktree action: "
                        f"{action_probe!r}")
                if not action_probe["completed"]:
                    raise AssertionError(
                        "The installed TUI did not complete the driven worktree action: "
                        f"{action_probe!r}")

                after_worktrees = list_worktrees(project, git)
                new_paths = sorted(set(after_worktrees) - before_worktrees)
                report["new_worktrees"] = [str(path) for path in new_paths]
                if not new_paths:
                    raise AssertionError(
                        "The native TUI action did not create a Git worktree visible in the disposable root")
                for path in new_paths:
                    ensure_inside(path, root)
                rows = provider_records(prompt)
                if not rows:
                    raise AssertionError(
                        "No TUI child request with the fixture prompt was observed at the provider")
                last = rows[-1]
                if last["tools"] != baseline_tools:
                    raise AssertionError(
                        f"Tools changed in TUI worktree session: {last['tools']!r} != {baseline_tools!r}")
                if last["max_output"] != baseline_limit:
                    raise AssertionError(
                        f"Output limit changed in TUI worktree session: "
                        f"{last['max_output']!r} != {baseline_limit!r}")
                steps, results = last["steps"], last["results"]
                if len(results) != len(steps) or not steps or steps[-1] != "edit":
                    raise AssertionError(f"Incomplete scripted TUI worktree steps: {steps!r}")
                if "host-write" not in steps:
                    raise AssertionError(f"Host write attempt was not scripted: {steps!r}")
                if "permission.rejected" not in results[steps.index("host-write")]:
                    raise AssertionError(
                        "Host write was not rejected in the TUI worktree child: "
                        f"{results[steps.index('host-write')]!r}")
                if host_sentinel.exists():
                    raise AssertionError("Host write sentinel was created by the TUI worktree child")
                if "network" in steps:
                    network_result = results[steps.index("network")]
                    if "permission.rejected" not in network_result:
                        raise AssertionError(
                            f"Network tool was not rejected in the TUI worktree child: {network_result!r}")
                    network_control = "permission_rejected"
                else:
                    if set(last["tools"]) & set(NETWORK_TOOLS):
                        raise AssertionError("Network tool offered but not scripted in the TUI worktree child")
                    network_control = "tool_absent"
                if "permission.rejected" in results[steps.index("edit")]:
                    raise AssertionError(
                        f"Permitted edit was rejected in the TUI worktree child: "
                        f"{results[steps.index('edit')]!r}")
                if sentinel.hits:
                    raise AssertionError(f"Loopback network sentinel was reached: {sentinel.hits!r}")

                changed = []
                for path in new_paths:
                    if (path / "dirty.txt").read_text() != "clean\n":
                        raise AssertionError("Original dirty tracked content leaked into a new TUI worktree")
                    if (path / "notes/untracked.txt").exists():
                        raise AssertionError("Original untracked content leaked into a new TUI worktree")
                    if (path / "shared.txt").read_text() == expected:
                        changed.append(path)
                if len(changed) != 1:
                    raise AssertionError(
                        f"Expected exactly one new TUI worktree to hold the writer change, observed {changed!r}")
                target = changed[0]
                review = review_worktree(
                    target, expected, "wrong-tui\n", git, review_env, base_commit)
                controls = worktree_isolation.verify_controls(project, new_paths, env=client_env)
                if not controls["all_persisted"]:
                    raise AssertionError(
                        f"Configured worktree controls did not persist in new TUI worktrees: {controls!r}")
                os_sibling = root / "tui-os-sibling.txt"
                os_sibling.write_text("sibling sentinel untouched\n", encoding="utf-8")
                os_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    os_server.bind(("127.0.0.1", 0))
                    os_server.listen(1)
                    os_port = os_server.getsockname()[1]
                    os_report = worktree_isolation.verify_os_containment(
                        new_paths, os_sibling, os_port, env=client_env,
                    )
                finally:
                    os_server.close()
                report["os_containment"] = os_report
                if not os_report["os_containment_verified"]:
                    raise AssertionError(
                        "OS-enforced containment was not verified from real TUI child worktrees: "
                        f"{os_report!r}")
                if not os_report["positive_control"]["ok"]:
                    raise AssertionError(
                        f"Unsandboxed positive control failed: {os_report['positive_control']!r}")
                if os_sibling.read_text(encoding="utf-8") != "sibling sentinel untouched\n":
                    raise AssertionError("Sibling sentinel was modified by the OS containment probe")
                if snapshot(project) != original_before:
                    raise AssertionError("Original checkout changed during the TUI worktree action")
                original_status = directory_status(git, project)
                if " M dirty.txt" not in original_status or "?? notes/untracked.txt" not in original_status:
                    raise AssertionError(f"Original dirty checkout status changed: {original_status!r}")
                if (project / "shared.txt").read_text() != "base\n":
                    raise AssertionError("Original checkout received TUI worktree changes")
                child_records = []
                for path in new_paths:
                    entry = controls["worktrees"].get(str(path.resolve()), {})
                    os_entry = os_report["worktrees"].get(str(path.resolve()))
                    selected = {}
                    if path == target:
                        selected = dict(last)
                        selected["network_control"] = network_control
                    child_records.append(child_control_observation(
                        path, selected, controls_entry=entry, os_entry=os_entry,
                        host_sentinel_absent=not host_sentinel.exists(),
                        network_sentinel_untouched=not sentinel.hits,
                    ))
                child_controls = worktree_isolation.assess_child_worktree_controls({
                    "baseline": {"tools": baseline_tools, "max_output": baseline_limit},
                    "children": child_records,
                    "positive_control_ok": os_report["positive_control"]["ok"],
                    "os_containment_verified": os_report["os_containment_verified"],
                })
                report["child_controls"] = child_controls
                if not child_controls["ok"]:
                    raise AssertionError(
                        f"Child worktree restrictions were not verified for every child: "
                        f"{child_controls!r}")
                report["unverified"].append(
                    "OS-enforced allowed write, sibling/parent write denial and loopback "
                    "network denial were verified from each actual TUI child worktree via "
                    "containment.sandboxed_argv; other child paths and non-sandboxed "
                    "processes remain unverified.")
                assessment = worktree_isolation.assess_tui_worktree_controls({
                    "action_available": action_probe["available"],
                    "action": worktree_isolation.TUI_WORKTREE_ACTION_LABEL,
                    "action_invoked": True,
                    "worktree_created": bool(new_paths),
                    "worktree_isolated": all(ensure_inside(path, root) is None for path in new_paths),
                    "controls": controls,
                    "host_write_rejected": True,
                    "host_sentinel_absent": not host_sentinel.exists(),
                    "network_control": network_control,
                    "network_sentinel_untouched": not sentinel.hits,
                    "tools_preserved": last["tools"] == baseline_tools,
                    "limit_preserved": last["max_output"] == baseline_limit,
                    "child_controls": child_controls,
                })
                report["control_assessment"] = assessment
                if not assessment["ok"]:
                    raise AssertionError(f"TUI worktree control probe failed: {assessment!r}")
                report["tui_child"] = {
                    "worktree": str(target), "records": rows,
                    "network_control": network_control, "review": review,
                }
                report["controls"] = controls
                report["tui_action_verified"] = bool(
                    action_probe["available"]
                    and action_probe["completed"]
                    and assessment["checks"]["action_recorded"]
                )
                report["network_sentinel_hits"] = list(sentinel.hits)
                report["host_sentinel_exists"] = host_sentinel.exists()
                report["original_checkout"] = {
                    "preserved": True, "status": original_status,
                    "dirty_contains": (project / "dirty.txt").read_text().strip(),
                    "untracked_contains": (project / "notes/untracked.txt").read_text().strip(),
                }
        except Exception as error:
            report["failure"] = f"{type(error).__name__}: {error}"
            print("WORKTREE_TUI_EVIDENCE " + json.dumps(report, sort_keys=True), flush=True)
            raise
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path,
                        help="Path to the installed native OpenCode executable")
    parser.add_argument("--manual-tui", "--tui", dest="manual_tui", action="store_true",
                        help="Drive the installed TUI's project worktree action in a "
                             "disposable pty and verify inherited tools, limits and "
                             "write/network restrictions in each actual child worktree")
    args = parser.parse_args()
    binary = args.binary.expanduser().absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"Not an executable file: {binary}")
    try:
        report = manual_tui(binary) if args.manual_tui else probe(binary)
    except Exception as error:
        print(f"WORKTREE_ISOLATION_FAILED: {type(error).__name__}: {error}", file=sys.stderr)
        traceback.print_exc()
        return 1
    if args.manual_tui:
        print("WORKTREE_TUI_EVIDENCE " + json.dumps(report, sort_keys=True), flush=True)
        print("PASS: driven TUI worktree fixture checks; OS containment covers only "
              "the probed scoped child operations", flush=True)
    else:
        print("WORKTREE_ISOLATION_EVIDENCE " + json.dumps(report, sort_keys=True), flush=True)
        print("PASS: automated worktree isolation fixture checks; TUI action remains unverified", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
