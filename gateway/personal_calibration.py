"""Run the shared calibration fixtures on this Mac's active personal LiteLLM."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import yaml
from calibrate_routing import NoRedirect, SCORER_VERSION, answer_outcome

ROOT = Path.home() / ".config/rex"
URL = "http://127.0.0.1:4412"
CLAUDE_ENV_VARS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL", "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
    "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
    "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
)
CLAUDE_AUTH_ISSUES = {
    "signed_out": "School Claude Code login is not active",
    "wrong_account": "School Claude Code is not signed in with the verified school account",
    "unsupported_auth": "School Claude Code is not using the verified school subscription login",
    "status_unavailable": "Could not verify school Claude Code login",
}
CLAUDE_SESSION_ISSUES = {
    "claude_login_lost": "Claude Code school login was lost during the run",
    "claude_account_changed": "Claude Code account changed during the run",
    "claude_auth_unavailable": "Could not verify Claude Code login during the run",
}


def private_file(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Missing or insecure local benchmark credential file")
    return path.read_text().strip()


def local_request(path, key, payload=None, session=False, timeout=12, session_key=None):
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if session_key is not None:
        if not isinstance(session_key, str) or not session_key:
            raise ValueError("session_key must be a non-empty string")
        headers["x-litellm-session-id"] = session_key
    elif session:
        headers["x-litellm-session-id"] = str(uuid4())
    req = Request(URL + path, data=json.dumps(payload).encode() if payload is not None else None,
                  headers=headers)
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
        return json.load(response)


def model_ids(key):
    return {row["id"] for row in local_request("/v1/models", key)["data"]}


def pick_cases(cases, full):
    if not cases or len({row["id"] for row in cases}) != len(cases):
        raise ValueError("Benchmark fixtures must have unique identifiers")
    if full:
        return cases
    first = {}
    for row in cases:
        first.setdefault(row["workload"], row)
    return list(first.values())


def claude_environment():
    env = os.environ.copy()
    for name in CLAUDE_ENV_VARS:
        env.pop(name, None)
    return env


def resolve_claude_binary():
    binary = shutil.which("claude")
    if not binary and (Path.home() / ".local/bin/claude").is_file():
        binary = str(Path.home() / ".local/bin/claude")
    if not binary:
        return None
    try:
        return str(Path(binary).resolve())
    except OSError:
        return str(binary)


def claude_executable_label(binary):
    if not binary:
        return "claude"
    try:
        executable = Path(binary).resolve()
    except OSError:
        executable = Path(binary)
    try:
        relative = executable.relative_to(Path.home().resolve())
    except ValueError:
        return shlex.quote(str(executable))
    if str(relative) == ".":
        return "~"
    return "~/" + shlex.quote(str(relative))


def claude_reauth_guidance(binary):
    executable = claude_executable_label(binary)
    cleared = " ".join("-u " + name for name in CLAUDE_ENV_VARS)
    return (f"Run `{executable} auth login --claudeai` for the school account, then verify with "
            f"`env {cleared} {executable} auth status` and rerun.")


def claude_auth(binary, clean_env, *, expected_email=None):
    """Return native login state and an in-memory account fingerprint."""
    try:
        auth = subprocess.run([binary, "auth", "status"], env=clean_env,
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "status_unavailable", None
    try:
        data = json.loads(auth.stdout)
    except (TypeError, ValueError):
        return "status_unavailable", None
    if not isinstance(data, dict) or type(data.get("loggedIn")) is not bool:
        return "status_unavailable", None
    if data["loggedIn"] is False:
        if auth.returncode == 0:
            return "signed_out", None
        if auth.returncode == 1 and data.get("authMethod") in (None, "none"):
            return "signed_out", None
        return "status_unavailable", None
    if auth.returncode:
        return "status_unavailable", None
    if data.get("authMethod") != "claude.ai":
        return "unsupported_auth", None
    email = data.get("email")
    if expected_email is None:
        if not isinstance(email, str) or not email.lower().endswith("@uchicago.edu"):
            return "wrong_account", None
    else:
        if (not isinstance(expected_email, str) or not expected_email
                or not isinstance(email, str) or email.lower() != expected_email.lower()):
            return "wrong_account", None
    # The fingerprint is compared in memory only and never written to reports.
    return "verified", sha256(email.lower().encode()).hexdigest()


def verify_school_claude(binary, env):
    return claude_auth(binary, env)[0] == "verified"


def claude_session_issue(binary, clean_env, expected_account, *, expected_email=None):
    state, account = claude_auth(binary, clean_env, expected_email=expected_email)
    if state == "verified":
        return None if account == expected_account else "claude_account_changed"
    if state in {"signed_out", "wrong_account", "unsupported_auth"}:
        return "claude_login_lost"
    return "claude_auth_unavailable"


def claude_auth_reason(state):
    return CLAUDE_AUTH_ISSUES.get(state, "Could not verify school Claude Code login")


def claude_stop_reason(issue, binary):
    return (CLAUDE_SESSION_ISSUES.get(issue, "Claude Code login could not be verified")
            + ". " + claude_reauth_guidance(binary))


def gateway_failure_outcome(code):
    if code == 401:
        return "gateway_auth"
    if code in {400, 403, 404}:
        return "model_access"
    if code in {408, 429} or code >= 500:
        return "service_outage"
    return "gateway_http_error"


def claude_failure_outcome(text):
    err = text.lower()
    if any(token in err for token in (
            "invalid credential", "invalid api key", "invalid proxy server token",
            "unauthorized", "authentication", "401")):
        return "gateway_auth"
    if any(token in err for token in (
            "not allowed", "not available", "forbidden", "does not have access",
            "permission denied", "model not found", "404")):
        return "model_access"
    if any(token in err for token in (
            "rate limit", "overloaded", "service unavailable", "temporarily unavailable",
            "timeout", "timed out", "connection", "429", "500", "502", "503", "504", "529")):
        return "service_outage"
    return "claude_client_error"


def input_prompt(case):
    return case["prompt"] + "\nReply with strict JSON only, one object with key answer."


def go_attempt(row, case, key, token_cap):
    response = local_request("/v1/chat/completions", key, {
        "model": row["alias"], "messages": [{"role": "user", "content": input_prompt(case)}],
        "max_tokens": token_cap, "num_retries": 0, "disable_fallbacks": True,
    }, session=True, timeout=38)
    choice = response["choices"][0]
    row.update(status=200, reported_model=response.get("model"), finish=choice.get("finish_reason"))
    if row["reported_model"] not in {row["alias"], row["upstream"], "opencode_go/" + row["upstream"]}:
        row.update(outcome="route_mismatch", status="route_mismatch")
    else:
        row["outcome"] = answer_outcome(choice["message"].get("content"), case["answer"], row["finish"])


def token_count(primary, fallback, names):
    for source in (primary, fallback):
        if isinstance(source, dict):
            for name in names:
                value = source.get(name)
                if type(value) is int and value >= 0:
                    return value
    return None


def claude_attempt(row, case, binary, env, folder):
    proc = subprocess.run([binary, "-p", "--no-session-persistence", "--strict-mcp-config",
                           "--tools", "", "--output-format", "json", "--model", row["alias"],
                           "--effort", "high", input_prompt(case)],
                          env=env, cwd=folder, capture_output=True, text=True, timeout=70)
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    model_usage = data.get("modelUsage")
    observed = list(model_usage) if isinstance(model_usage, dict) else []
    row.update(requested_effort="high")
    if proc.returncode or data.get("is_error"):
        err = (proc.stderr or "") + " " + str(data.get("result", ""))
        row.update(status="client_error", outcome=claude_failure_outcome(err))
    elif observed != [row["upstream"]]:
        row.update(status="route_mismatch", outcome="route_mismatch",
                   reported_model_count=len(observed))
    else:
        row["reported_models"] = [row["upstream"]]
        entry = model_usage.get(row["upstream"])
        usage = data.get("usage")
        for field, names in (
            ("cache_read_input_tokens", ("cacheReadInputTokens", "cache_read_input_tokens")),
            ("cache_creation_input_tokens", ("cacheCreationInputTokens", "cache_creation_input_tokens")),
        ):
            value = token_count(entry, usage, names)
            if value is not None:
                row[field] = value
        row.update(status=200, outcome=answer_outcome(data.get("result"), case["answer"], data.get("stop_reason")))


def collect(fixtures, *, max_output_tokens, full=False, discover_only=False):
    config_path = ROOT / "gateway/runtime/podman-models-native.yaml"
    config = yaml.safe_load(config_path.read_text())
    private = ROOT / "gateway-private"
    go_key = private_file(private / "opencode-key")
    master = json.loads(private_file(private / "secrets.json"))["LITELLM_MASTER_KEY"]
    catalog = model_ids(master)
    go_scope = model_ids(go_key)
    active_routes, not_tested = {}, {}
    for item in config["model_list"]:
        alias = item["model_name"]
        if alias not in catalog:
            continue
        provider, _, upstream = item["litellm_params"]["model"].partition("/")
        if provider == "opencode_go" and alias in go_scope:
            active_routes[alias] = (provider, upstream)
        elif provider == "anthropic" and alias == upstream and "api_key" not in item["litellm_params"]:
            active_routes[alias] = (provider, upstream)
        else:
            not_tested[alias] = "No approved personal benchmark transport for this deployment"
    for alias in catalog - active_routes.keys() - not_tested.keys():
        not_tested[alias] = "Registered outside the deployed file"
    fixture_data = fixtures.read_bytes()
    cases = pick_cases(json.loads(fixture_data), full)
    report = {"profile": "personal-native-litellm", "scorer_version": SCORER_VERSION,
              "fixture_sha256": sha256(fixture_data).hexdigest(), "scope": "full" if full else "screen",
              "cases": [case["id"] for case in cases], "catalog": sorted(catalog),
              "not_tested": not_tested, "results": []}
    if discover_only:
        return report
    claude_models = sorted(alias for alias, (provider, _) in active_routes.items() if provider == "anthropic")
    key = None
    binary = resolve_claude_binary()
    clean_env = claude_environment()
    request_env, expected_account = None, None
    if claude_models:
        if not binary:
            not_tested.update({alias: "Claude Code CLI is not available for the school subscription login"
                               for alias in claude_models})
        else:
            state, account = claude_auth(binary, clean_env)
            if state != "verified":
                guidance = claude_reauth_guidance(binary)
                reason = claude_auth_reason(state) + ". " + guidance
                report["operator_action"] = guidance
                not_tested.update({alias: reason for alias in claude_models})
                print("Claude: " + reason, flush=True)
            else:
                try:
                    key = local_request("/key/generate", master, {
                        "models": claude_models, "key_type": "llm_api",
                        "key_alias": "personal-claude-bench-" + uuid4().hex[:10],
                        "duration": "1h",
                    })["key"]
                    if model_ids(key) != set(claude_models):
                        raise ValueError("Benchmark key scope mismatch")
                    request_env = {**clean_env, "ANTHROPIC_BASE_URL": URL,
                                   "ANTHROPIC_CUSTOM_HEADERS": "x-litellm-api-key: Bearer " + key}
                    expected_account = account
                except HTTPError as exc:
                    reason = {
                        "gateway_auth": "Gateway rejected the scoped Claude benchmark credential",
                        "model_access": "Gateway denied model access for the scoped Claude benchmark",
                        "service_outage": "Gateway was unavailable while establishing the scoped Claude benchmark session",
                    }.get(gateway_failure_outcome(exc.code),
                          "Could not establish a scoped Claude Code gateway session")
                    not_tested.update({alias: reason for alias in claude_models})
                except URLError:
                    not_tested.update({alias: "Gateway was unavailable while establishing the scoped Claude benchmark session"
                                       for alias in claude_models})
                except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                    not_tested.update({alias: "Could not establish a scoped Claude Code gateway session"
                                       for alias in claude_models})

    def batch(alias, provider, upstream, folder):
        rows = []
        for case in cases:
            row = {"alias": alias, "provider": provider, "upstream": upstream,
                   "case": case["id"], "workload": case["workload"]}
            start = time.monotonic()
            try:
                go_attempt(row, case, go_key, max_output_tokens)
            except HTTPError as exc:
                row.update(status=exc.code, outcome=gateway_failure_outcome(exc.code))
            except (URLError, TimeoutError):
                row.update(status="service_outage", outcome="service_outage")
            except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
                row.update(status="request_error", outcome=type(exc).__name__)
            row.update(ms=round(1000 * (time.monotonic() - start)), passed=row.get("outcome") == "pass")
            rows.append(row)
            if (row.get("status") in {401, 403, 429, "client_error"}
                    or row.get("outcome") in {"gateway_auth", "model_access", "service_outage"}):
                break
        return rows

    def claude_batches(folder):
        rows, stop_issue = [], None
        for alias, (provider, upstream) in active_routes.items():
            if provider != "anthropic" or alias in not_tested:
                continue
            for case in cases:
                issue = claude_session_issue(binary, clean_env, expected_account)
                if issue:
                    stop_issue = issue
                    break
                row = {"alias": alias, "provider": provider, "upstream": upstream,
                       "case": case["id"], "workload": case["workload"]}
                start = time.monotonic()
                try:
                    claude_attempt(row, case, binary, request_env, folder)
                except HTTPError as exc:
                    row.update(status=exc.code, outcome=gateway_failure_outcome(exc.code))
                except (subprocess.TimeoutExpired, URLError, TimeoutError):
                    row.update(status="client_error", outcome="service_outage")
                except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
                    row.update(status="request_error", outcome=type(exc).__name__)
                issue = claude_session_issue(binary, clean_env, expected_account)
                if issue:
                    stop_issue = issue
                    if row.get("outcome") == "pass" or (
                            row.get("status") != 200 and row.get("outcome") in {"gateway_auth", "claude_client_error"}):
                        row["outcome"] = issue
                    row["session_stopped"] = issue
                row.update(ms=round(1000 * (time.monotonic() - start)), passed=row.get("outcome") == "pass")
                rows.append(row)
                if stop_issue:
                    break
                if (row.get("status") in {401, 403, 429, "client_error"}
                        or row.get("outcome") in {"gateway_auth", "model_access", "service_outage"}):
                    break
            if stop_issue:
                break
        if stop_issue:
            guidance = claude_reauth_guidance(binary)
            reason = claude_stop_reason(stop_issue, binary)
            report["operator_action"] = guidance
            for alias in claude_models:
                if sum(row["alias"] == alias for row in rows) < len(cases):
                    not_tested[alias] = reason
            print("Claude: " + reason, flush=True)
        for alias in claude_models:
            alias_rows = [row for row in rows if row["alias"] == alias]
            if alias_rows:
                print(f"{alias}: {sum(r['passed'] for r in alias_rows)}/{len(alias_rows)} passed", flush=True)
        return rows

    try:
        with tempfile.TemporaryDirectory(prefix="personal-calibration-") as folder, ThreadPoolExecutor(6) as pool:
            futures = {pool.submit(batch, alias, provider, upstream, folder): alias
                       for alias, (provider, upstream) in active_routes.items()
                       if provider == "opencode_go" and alias not in not_tested}
            if request_env and expected_account:
                report["results"].extend(claude_batches(folder))
            for f in as_completed(futures):
                rows = f.result()
                report["results"].extend(rows)
                print(f"{futures[f]}: {sum(r['passed'] for r in rows)}/{len(rows)} passed", flush=True)
    finally:
        if key:
            try:
                local_request("/key/delete", master, {"keys": [key]})
            except (OSError, ValueError):
                report["cleanup_note"] = "The Claude benchmark key will expire automatically."
    report["collected_at"] = datetime.now(timezone.utc).isoformat()
    report["results"].sort(key=lambda row: (row["alias"], row["case"]))
    return report
