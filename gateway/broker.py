"""Loopback OpenAI-compatible broker. LiteLLM owns provider transport and spend."""
import argparse
from dataclasses import dataclass
from functools import partial
import hmac
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from decimal import Decimal, DecimalException
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic

from policy import MICRODOLLARS_PER_DOLLAR, SQLITE_INTEGER_MAX, PaidBudget, Route, Work, choose, decision_payload, decision_rank

ALIAS = "work"
MAX_BODY = 512 * 1024
ALLOWED = {
    "model", "messages", "tools", "tool_choice", "parallel_tool_calls", "stream",
    "temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "stream_options",
}
FAILOVER = {429, 502, 503, 504}


@dataclass(frozen=True)
class Deployment:
    route: Route
    key_env: str
    # This revision relies on the approved upstream quota enforcement.
    # Routes with soft quotas or billable overage must remain disabled.
    hard_quota_upstream: bool


def upstream(port, path, payload, key=None, timeout=100):
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        connection.request("POST", path, json.dumps(payload), headers)
        return connection, connection.getresponse()
    except BaseException:
        connection.close()
        raise


def classify(text, send=upstream):
    try:
        payload = decision_payload(text)
        key = os.environ.get("LITELLM_ROUTER_DECISION_KEY")
        if key:
            payload["model"] = "strands-decider-local"
            connection, response = send(4412, "/v1/systemone", payload, key=key, timeout=10)
        else:
            connection, response = send(11434, "/v1/systemone", payload, timeout=10)
        try:
            if response.status == 200:
                return decision_rank(json.loads(response.read(65536)))
        finally:
            connection.close()
    except (HTTPException, OSError, ValueError):
        pass
    return 3


def parse_work(body, data_class, classify_text, failures):
    if not isinstance(body, dict) or body.get("model") != ALIAS or body.keys() - ALLOWED:
        raise ValueError("Unsupported chat request")
    if type(body.get("stream", False)) is not bool:
        raise ValueError("Invalid streaming selection")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("Missing chat messages")
    text = ""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {
            "user", "assistant", "developer", "system", "tool",
        }:
            raise ValueError("Unsupported message role")
        content = message.get("content")
        if isinstance(content, list):
            if any(not isinstance(part, dict) or part.get("type") != "text"
                   or not isinstance(part.get("text"), str) for part in content):
                raise ValueError("Only text content is supported")
            content = "\n".join(part["text"] for part in content)
        if content is not None and not isinstance(content, str):
            raise ValueError("Unsupported message payload")
        if message["role"] == "user" and content:
            text = content
    size = len(json.dumps(body, ensure_ascii=False).encode()) + 16 * len(messages)
    output = body.get("max_completion_tokens", body.get("max_tokens", 8192))
    if type(output) is not int or not 0 < output <= 8192:
        raise ValueError("Invalid output limit")
    task = "feature"
    if re.search(r"\b(review|audit)\b", text, re.I):
        task = "review"
    elif size >= 40_000:
        task = "long_context"
    elif re.search(r"\b(debug|fix|diagnose|regression)\b", text, re.I):
        task = "debug"
    rank = max(3 if task == "review" else 1, classify_text(text))
    return Work(task, rank, size, output, data_class, bool(body.get("tools")), failures)


class Broker:
    def __init__(self, deployments, budget, snapshot, data_class, send=upstream):
        self.backends = {
            d.route.id: d for d in deployments
            if d.route.approved and (d.route.cost_class == "company_free" or d.hard_quota_upstream)
        }
        self.budget = budget
        self.snapshot = snapshot
        self.data_class = data_class
        self.send = send
        self.lock = Lock()
        self.pins = {}
        self.ranks = {}

    def order(self, body, session, failures):
        work = parse_work(body, self.data_class, partial(classify, send=self.send), failures)
        with self.lock:
            now = monotonic()
            self.pins = {key: pin for key, pin in self.pins.items() if pin[0] > now}
            pinned = self.pins.get(session)
            try:
                snapshot = json.loads(self.snapshot.read_text())
                updated = snapshot["comparison"]
                ranks = {}
                for task, value in updated.items():
                    ids = value["ranked_approved_ids"]
                    if not isinstance(ids, list) or any(not isinstance(key, str) for key in ids):
                        raise ValueError("Invalid ranking")
                    ranks[task] = {key: i for i, key in enumerate(ids) if key in self.backends}
                self.ranks = ranks
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                pass
            routes = (d.route for d in self.backends.values() if os.environ.get(d.key_env))
            candidates = choose(
                routes, work, pinned=pinned[1] if pinned else None, ranking=self.ranks.get(work.task),
            )
        return work, candidates

    def dispatch(self, body, session, failures):
        work, candidates = self.order(body, session, failures)
        for route in candidates:
            key = os.environ.get(self.backends[route.id].key_env)
            if not key or not self.budget.reserve(route.reservation(work.output)):
                continue
            request = dict(body, model=route.id, max_completion_tokens=work.output)
            request.pop("max_tokens", None)
            if request.get("stream") is True:
                request["stream_options"] = {"include_usage": True}
            else:
                request.pop("stream_options", None)
            try:
                connection, response = self.send(4412, "/v1/chat/completions", request, key=key)
            except (HTTPException, OSError):
                continue
            if response.status in FAILOVER:
                connection.close()
                continue
            if response.status != 200:
                connection.close()
                return None
            if session:
                with self.lock:
                    self.pins[session] = (monotonic() + 48 * 3600, route)
            return connection, response
        return None


def response_chunks(response, stream):
    if not stream:
        raw = response.read(8 * MAX_BODY + 1)
        if len(raw) > 8 * MAX_BODY:
            raise ValueError("Upstream response exceeded size limit")
        payload = json.loads(raw)
        if "model" in payload:
            payload["model"] = ALIAS
        yield json.dumps(payload).encode()
        return
    for line in iter(lambda: response.readline(MAX_BODY + 1), b""):
        if len(line) > MAX_BODY:
            raise ValueError("Upstream event exceeded size limit")
        if line.startswith(b"data: ") and line.strip() != b"data: [DONE]":
            event = json.loads(line[6:])
            if "model" in event:
                event["model"] = ALIAS
            line = b"data: " + json.dumps(event).encode() + b"\n"
        yield line


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, broker, key, **kwargs):
        self.broker = broker
        self.key = key
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        pass

    def reply(self, code, data):
        payload = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def authenticated(self):
        actual = self.headers.get("Authorization", "").encode()
        return hmac.compare_digest(actual, ("Bearer " + self.key).encode())

    def do_GET(self):
        if not self.authenticated():
            self.reply(401, {"error": {"message": "Authentication required"}})
        elif self.path == "/v1/models":
            self.reply(200, {"object": "list", "data": [
                {"id": ALIAS, "object": "model", "created": 0, "owned_by": "local"},
            ]})
        else:
            self.reply(404, {"error": {"message": "Unknown endpoint"}})

    def do_POST(self):
        self.connection.settimeout(10)
        if not self.authenticated():
            self.reply(401, {"error": {"message": "Authentication required"}})
            return
        if self.path != "/v1/chat/completions":
            self.reply(404, {"error": {"message": "Unknown endpoint"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY or "Transfer-Encoding" in self.headers:
                raise ValueError("Invalid content length")
            body = json.loads(self.rfile.read(length))
            session = self.headers.get("X-Local-Session", "")
            if session and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session):
                raise ValueError("Invalid session ID")
            failures = int(self.headers.get("X-Local-Tool-Failures", "0"))
            dispatch = self.broker.dispatch(body, session, failures)
        except (ValueError, OverflowError):
            self.reply(400, {"error": {"message": "Invalid or unsupported request"}})
            return
        except (OSError, sqlite3.Error):
            dispatch = None
        if dispatch is None:
            self.reply(503, {"error": {"message": "No eligible deployment available"}})
            return
        connection, response = dispatch
        try:
            self.send_response(200)
            content_type = "text/event-stream" if body.get("stream") else "application/json"
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            for chunk in response_chunks(response, body.get("stream", False)):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (HTTPException, OSError, ValueError):
            pass
        finally:
            connection.close()


def monthly_budget(environ=None):
    environ = os.environ if environ is None else environ
    raw = environ.get("OPENCODE_BROKER_MONTHLY_BUDGET_USD")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("OPENCODE_BROKER_MONTHLY_BUDGET_USD is required")
    try:
        amount = Decimal(raw.strip()) * MICRODOLLARS_PER_DOLLAR
        if not amount.is_finite() or amount != amount.to_integral_value():
            raise ValueError("invalid OPENCODE_BROKER_MONTHLY_BUDGET_USD")
        limit = int(amount)
    except (DecimalException, ValueError):
        raise ValueError("invalid OPENCODE_BROKER_MONTHLY_BUDGET_USD") from None
    if not 0 < limit <= SQLITE_INTEGER_MAX:
        raise ValueError("invalid OPENCODE_BROKER_MONTHLY_BUDGET_USD")
    return limit


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("routes", type=Path)
    parser.add_argument("runtime", type=Path)
    args = parser.parse_args()
    key = os.environ.get("OPENCODE_GATEWAY_KEY")
    data_class = os.environ.get("OPENCODE_GATEWAY_DATA_CLASS")
    if not key or not data_class:
        parser.error("gateway key or trusted data classification is unavailable")
    try:
        budget_limit = monthly_budget()
    except ValueError as exc:
        parser.error(str(exc))
    deployments = []
    ids = set()
    for row in json.loads(args.routes.read_text()):
        route = dict(row["route"])
        route["data_classes"] = frozenset(route["data_classes"])
        route["tasks"] = frozenset(route["tasks"])
        identifier = route["id"]
        if identifier in ids or identifier == ALIAS or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", identifier):
            parser.error("invalid or duplicate internal route ID")
        ids.add(identifier)
        deployments.append(Deployment(Route(**route), row["key_env"], row["hard_quota_upstream"] is True))
    os.umask(0o077)
    args.runtime.mkdir(parents=True, exist_ok=True)
    budget = PaidBudget(args.runtime / "budget.sqlite", budget_limit)
    broker = Broker(deployments, budget, args.runtime / "catalog.json", data_class)
    with ThreadingHTTPServer(("127.0.0.1", 4411), partial(Handler, broker=broker, key=key)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
