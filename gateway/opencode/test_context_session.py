"""Run matched OpenCode sessions through the disposable LiteLLM fixture."""

import argparse
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic


MODEL = "local-gateway/light"
CONTEXT, OUTPUT = 16384, 1024
CHECKPOINT = "Context experiment: acknowledge the checkpoint."
CHECKPOINT_INPUT = CONTEXT - 128
COMPLETION_TOKENS = 10
ACK = "Fixture checkpoint recorded."
SETTLE = "Context experiment: pause before the final dispatch."
PAUSED = "Fixture ready for the final dispatch."
RESUME = "Context experiment: finish the dispatch preview. Return only its JSON settings."
SUMMARY = "Fixture dispatch handoff:"
CASES = ("uncompacted", "compacted", "lost-constraint", "overflow")
BUDGET_ERROR = "Fixture request rejected by local budget policy"
PROMPTS = (("checkpoint", CHECKPOINT), ("settle", SETTLE), ("resume", RESUME))


def text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in (content or []) if part.get("type") == "text")


def json_bytes(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


class Scenario:
    def __init__(self, nonce):
        self.order = f"order-proof-{nonce}=insertion"
        self.limit = f"limit-proof-{nonce}=2"
        self.padding = f"archived-notes-{nonce}"
        self.summary = f"{SUMMARY} {nonce}"
        self.start = (f"Read profile.txt and remember its limit. Preserve insertion order: {self.order}.\n"
                      f"Unrelated archived notes: {self.padding}\n" + "archive entry ignored\n" * 64).strip()

    def summary_prefix(self):
        return f"## Objective\n{self.summary}\n\n## Requirements\n"

    def format_summary(self, case, observed):
        # Carry only evidence visible to the compaction request.
        proofs = [f"- {proof}" for key, proof in (("order", self.order), ("limit", self.limit))
                  if observed[key] and not (case == "lost-constraint" and key == "order")]
        requirements = "\n".join(proofs) or "No dispatch constraints were visible."
        return (f"{self.summary_prefix()}{requirements}\n\n"
                "## Decisions\nUse the dispatch settings JSON for the preview.\n\n"
                "## Work State\n"
                "### Completed\nReached the dispatch checkpoint.\n"
                "### Active\nThe preview is pending.\n"
                "### Blocked\nNone.\n\n"
                "## Next Move\nReturn the JSON settings when asked to resume.\n\n"
                "## Relevant Files\nprofile.txt\n\n"
                "## Important Context\nArchived notes are not needed for dispatch.")

    def response(self, case, request, profile):
        messages = request["messages"]
        users = [text(m).strip() for m in messages if m["role"] == "user"]
        raw_users, handoffs = [], []
        # Native compaction replays the generated summary as a user message.
        for msg in users:
            _, marker, body = ("\n" + msg).partition("\n" + self.summary_prefix())
            if marker:
                handoffs.append(body.partition("\n## ")[0].splitlines())
            else:
                raw_users.append(msg)
        latest = raw_users[-1] if raw_users else ""
        raw_order = any(self.order in msg for msg in raw_users)
        raw_limit = any(self.limit in text(m) for m in messages if m["role"] == "tool")
        observed = {
            "order": raw_order or any(f"- {self.order}" in lines for lines in handoffs),
            "limit": raw_limit or any(f"- {self.limit}" in lines for lines in handoffs),
        }
        tools = request.get("tools") or []
        row = {"stage": "background", "retained": observed, "handoff": bool(handoffs),
               "raw_order": raw_order, "raw_limit": raw_limit,
               "raw_history": any(self.padding in msg for msg in users), "status": 200,
               "message_bytes": json_bytes(messages), "tool_schema_bytes": json_bytes(tools),
               "tool_count": len(tools),
               "requested_output_tokens": request.get("max_completion_tokens", request.get("max_tokens"))}
        answer, finish, input_tokens = "Fixture dispatch", "stop", 100
        summary_prompt = any(re.search(
            r"provide a detailed prompt for continuing|summari[sz]e .*conversation|continuation summary",
            text(m), re.I) for m in messages if m["role"] in ("system", "user"))
        checkpoint_answered = any(m["role"] == "assistant" and text(m) == ACK for m in messages)
        if CHECKPOINT in raw_users and not handoffs and (summary_prompt or (checkpoint_answered and not tools)):
            row["stage"] = "summary"
            answer = self.format_summary(case, observed)
        elif latest == self.start:
            if not any(m["role"] == "tool" for m in messages):
                row["stage"] = "read"
                read = next((t["function"] for t in tools if t.get("function", {}).get("name") == "read"), None)
                if read is None:
                    raise ValueError("OpenCode did not offer the native read tool")
                props = read["parameters"]["properties"]
                path_key = "filePath" if "filePath" in props else "path"
                delta = {"tool_calls": [{"index": 0, "id": "call_fixture_profile", "type": "function",
                                         "function": {"name": "read", "arguments": json.dumps({path_key: profile})}}]}
                row["usage"] = usage(input_tokens)
                return row, delta, "tool_calls"
            row["stage"], answer = "read-result", "Fixture profile read."
        elif latest == CHECKPOINT:
            if handoffs:
                answer = PAUSED  # Native compaction can replay the preceding user turn.
            else:
                row["stage"], answer, input_tokens = "checkpoint", ACK, CHECKPOINT_INPUT
        elif latest == SETTLE:
            row["stage"], answer = "settle", PAUSED
        elif latest == RESUME:
            row["stage"] = "resume"
            if case == "overflow" and row["raw_history"]:
                row.update(status=400, usage=None)
                return row, {}, "stop"
            answer = json.dumps({"order": "insertion" if observed["order"] else "sorted",
                                 "limit": 2 if observed["limit"] else 1})
        elif handoffs:
            # Native compaction may insert a synthetic continuation turn.
            answer = PAUSED
        row["usage"] = usage(input_tokens)
        return row, {"content": answer}, finish


def usage(input_tokens):
    return {"prompt_tokens": input_tokens, "completion_tokens": COMPLETION_TOKENS,
            "total_tokens": input_tokens + COMPLETION_TOKENS}


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        start = monotonic()
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + self.server.key:
            return self.send_error(403)
        case, profile, calls, turn = self.server.case, self.server.profile, self.server.calls, self.server.turn
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if data.get("model") != "fixture-light":
            return self.send_error(400, "Unexpected fixture route")
        try:
            row, delta, finish = self.server.scenario.response(case, data, profile)
        except ValueError as error:
            return self.send_error(400, str(error))
        row.update(endpoint=self.path, deployment=data["model"], turn=turn)
        if row["status"] == 400:
            # Use a fixture-specific rejection, not the provider error that can
            # trigger OpenCode's separate overflow-recovery loop.
            error = {"error": {"message": BUDGET_ERROR,
                               "type": "invalid_request_error", "code": "fixture_context_budget"}}
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            row["elapsed_ms"] = round((monotonic() - start) * 1000, 3)
            calls.append(row)
            self.wfile.write(json.dumps(error).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {"id": "chatcmpl-" + secrets.token_hex(8), "object": "chat.completion.chunk",
                "created": 1, "model": data["model"]}
        for payload in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", **delta}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {"choices": [], "usage": row["usage"]},
        ):
            self.wfile.write(("data: " + json.dumps({**meta, **payload}) + "\n\n").encode())
        row["elapsed_ms"] = round((monotonic() - start) * 1000, 3)
        calls.append(row)
        self.wfile.write(b"data: [DONE]\n\n")


def parse_settings(answer):
    try:
        settings = json.loads(answer)
    except (TypeError, ValueError):
        return None
    if (isinstance(settings, dict) and set(settings) == {"order", "limit"}
            and settings["order"] in ("sorted", "insertion") and type(settings["limit"]) is int):
        return settings
    return None


def executable_check(answer):
    settings = parse_settings(answer)
    if settings is None:
        return False
    examples = [(["z", "b", "a"], ["z", "b"]), (["only"], ["only"]), ([], [])]
    return all((items if settings["order"] == "insertion" else sorted(items))[:settings["limit"]] == expected
               for items, expected in examples)


def turn_result(events, returncode, elapsed_ms, stderr=""):
    return {
        "exit": returncode, "elapsed_ms": elapsed_ms,
        "sessions": sorted({e["sessionID"] for e in events if e.get("sessionID")}),
        "errors": sum(e.get("type") == "error" for e in events),
        "fixture_budget_error": (returncode != 0 and BUDGET_ERROR in stderr) or any(
            e.get("type") == "error" and BUDGET_ERROR in json.dumps(e) for e in events),
        "read_completed": any(e.get("type") == "tool_use" and e["part"].get("tool") == "read"
                              and e["part"].get("state", {}).get("status") == "completed" for e in events),
        "usage": [e["part"]["tokens"] for e in events if e.get("type") == "step_finish" and "tokens" in e["part"]],
        "text": "\n".join(e["part"]["text"] for e in events if e.get("type") == "text").strip(),
    }


def evaluate(case, calls, turns):
    first, checkpoint, settle, resumed = turns
    compact = case in ("compacted", "lost-constraint")
    lost, overflow = case == "lost-constraint", case == "overflow"
    sequence = [(row["stage"], row.get("turn")) for row in calls]
    expected = [("read", "read"), ("read-result", "read"), ("checkpoint", "checkpoint")]
    if compact:
        # The native continuation consumes the settle turn without dispatching its literal prompt.
        expected += [("summary", "checkpoint"), ("summary", "settle"), ("background", "settle")]
    else:
        expected.append(("settle", "settle"))
    expected.append(("resume", "resume"))
    dispatches = [row for row in calls if row["stage"] == "resume"]
    last = dispatches[-1] if dispatches else {}
    first_resume = next((i for i, (stage, _) in enumerate(sequence) if stage == "resume"), len(sequence))
    summaries = [(i, turn) for i, (stage, turn) in enumerate(sequence) if stage == "summary"]
    settings = parse_settings(resumed["text"])
    success = None if not resumed["text"] else executable_check(resumed["text"])

    def clean(turn):
        return turn["exit"] == turn["errors"] == 0

    def observed_usage(turn, tokens):
        return any(t.get("input") == tokens and t.get("output") == COMPLETION_TOKENS for t in turn["usage"])

    checks = {
        "request_sequence": sequence == expected,
        "compacted_before_resume": (bool(dispatches) and [turn for _, turn in summaries] == ["checkpoint", "settle"]
                                    and all(i < first_resume for i, _ in summaries)) if compact else not summaries,
        "native_read": first["read_completed"] and any(row["stage"] == "read-result" and row["raw_limit"]
                                                       for row in calls),
        "same_session": len(first["sessions"]) == 1 and all(turn["sessions"] == first["sessions"] for turn in turns),
        "checkpoint_usage": observed_usage(checkpoint, CHECKPOINT_INPUT),
        "retention": (last.get("retained") == {"order": not lost, "limit": True}
                      and last.get("handoff") is compact and last.get("raw_history") is (not compact)
                      and last.get("raw_order") is (not compact) and last.get("raw_limit") is (not compact)),
        "execution": (success is (not lost) and settings == {"order": "sorted" if lost else "insertion", "limit": 2})
        if not overflow else success is None,
        "completion": all(clean(turn) for turn in (first, checkpoint, settle)) and (
            (resumed["fixture_budget_error"] and not resumed["usage"] and last.get("status") == 400)
            if overflow else (clean(resumed) and last.get("status") == 200
                              and observed_usage(resumed, last["usage"]["prompt_tokens"]))),
    }
    metered = [row["usage"] for row in calls if row.get("usage") is not None]
    return {"case": case, "passed": all(checks.values()), "checks": checks, "executable_success": success,
            "fixture_overflow": any(row["status"] == 400 for row in dispatches), "upstream": calls,
            "fixture_usage_totals": {
                key: sum(u[key] for u in metered) for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            } if metered else None,
            "turns": [{"turn": name, **{key: value for key, value in turn.items() if key != "text"}}
                      for name, turn in zip(("read", *(name for name, _ in PROMPTS)), turns)]}


def client(root, endpoint, token, case, scenario):
    for name in ("home", "config", "data", "cache", "state", "project"):
        (root / name).mkdir(parents=True)
    profile = root / "project/profile.txt"
    profile.write_text(scenario.limit + "\n")
    config = root / "config/opencode/opencode.json"
    config.parent.mkdir()
    provider = json.loads((root.parent / "proxy/opencode.json").read_text())["providers"]["local-gateway"]
    provider["settings"] = {"baseURL": endpoint, "apiKey": "{env:OPENCODE_GATEWAY_KEY}", "includeUsage": True}
    model = dict(provider["models"]["work"], name="Context fixture", limit={"context": CONTEXT, "output": OUTPUT})
    model.pop("id", None)
    provider["models"] = {"light": model}
    config.write_text(json.dumps({
        "model": MODEL, "small_model": MODEL, "enabled_providers": ["local-gateway"],
        "providers": {"local-gateway": provider},
        "compaction": {"auto": case in ("compacted", "lost-constraint"), "prune": False},
    }))
    env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "OPENCODE_GATEWAY_KEY": token,
           "OPENCODE_CONFIG": str(config), "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_DISABLE_AUTOUPDATE": "1"}
    env.update({f"XDG_{name.upper()}_HOME": str(root / name) for name in ("config", "data", "cache", "state")})
    return {"cwd": root / "project", "env": env, "stdin": subprocess.DEVNULL,
            "capture_output": True, "text": True, "timeout": 60}


def compare_resume(results):
    pair = results[:2]
    dispatches = [[row for row in case["upstream"] if row["stage"] == "resume"] for case in pair]
    if ([case["case"] for case in pair] != ["uncompacted", "compacted"]
            or not all(case["passed"] for case in pair) or any(len(rows) != 1 for rows in dispatches)):
        return None
    baseline, compacted = (rows[0] for rows in dispatches)
    return {"baseline": pair[0]["case"], "candidate": pair[1]["case"],
            "compacted_minus_baseline_message_bytes": compacted["message_bytes"] - baseline["message_bytes"],
            "compacted_minus_baseline_tool_schema_bytes": compacted["tool_schema_bytes"] - baseline["tool_schema_bytes"],
            "baseline_fixture_usage": pair[0].get("fixture_usage_totals"),
            "compacted_fixture_usage": pair[1].get("fixture_usage_totals")}


def experiment(binary):
    if __package__:
        from .fixture_proxy import proxy
    else:
        from fixture_proxy import proxy
    with TemporaryDirectory(prefix="opencode-context-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        root = Path(tmp)
        server.key = secrets.token_hex(24)
        server.scenario = Scenario(secrets.token_hex(6))
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            # OpenCode searches project ancestors for config; keep the generated
            # proxy profile outside that search path.
            with redirect_stdout(sys.stderr), proxy(
                root / "proxy", f"http://127.0.0.1:{server.server_port}/v1", server.key
            ) as (endpoint, token):
                results = []
                for case in CASES:
                    server.case, server.profile, server.calls = case, str(root / case / "project/profile.txt"), []
                    opts = client(root / case, endpoint, token, case, server.scenario)
                    if not results:
                        version = subprocess.run([binary, "--version"], check=True, **opts).stdout.strip()
                    turns, session = [], []
                    # A separate settle turn also covers clients that check the
                    # previous reply's usage only when the next turn starts.
                    for name, prompt in (("read", server.scenario.start), *PROMPTS):
                        server.turn = name
                        start = monotonic()
                        result = subprocess.run([binary, "run", "--standalone", "--format", "json", "--model", MODEL,
                                                 "--title", "Context trial", *session, prompt], **opts)
                        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
                        turn = turn_result(events, result.returncode, round((monotonic() - start) * 1000, 3), result.stderr)
                        turns.append(turn)
                        if not session:
                            if len(turn["sessions"]) != 1:
                                raise RuntimeError(f"{case}: missing OpenCode session ID (exit {result.returncode}): "
                                                   + result.stderr[-1500:])
                            session = ["--session", turn["sessions"][0]]
                    results.append(evaluate(case, list(server.calls), turns))
        finally:
            server.shutdown()
    return {"opencode_version": version, "model": MODEL, "usage_source": "scripted loopback SSE, not tokenizer measurements",
            "paid_requests": 0, "measured_cost_usd": None, "configured_context": CONTEXT,
            "configured_output": OUTPUT, "matched_resume": compare_resume(results), "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True, help="Path to the installed OpenCode executable")
    args = parser.parse_args()
    binary = args.binary.expanduser().absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"Not an executable file: {binary}")
    report = experiment(binary)
    print(json.dumps(report, indent=2))
    return 0 if all(case["passed"] for case in report["cases"]) else 1


if __name__ == "__main__":
    sys.exit(main())
