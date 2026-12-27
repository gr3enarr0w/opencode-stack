"""Exercise native OpenCode question forms through the terminal and scripted model."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from provider_profiles import ORCHESTRATOR_DECISION_GUIDANCE
from test_cli_ux import Provider, terminal

BINARY = Path(os.environ.get("OPENCODE_TEST_BINARY", Path.home() / ".local/bin/opencode"))
QARGS = json.dumps({"questions": [{"header": "Color", "question": "What color?",
    "options": [{"label": "Blue", "description": "ocean"}, {"label": "Red", "description": "fire"}]}]})
ASK = {"role": "assistant", "tool_calls": [{"id": "call_q", "index": 0, "type": "function",
       "function": {"name": "question", "arguments": QARGS}}]}


def text(value):
    if isinstance(value, list):
        return "".join(p.get("text", "") for p in value if isinstance(p, dict))
    return value if isinstance(value, str) else ""


class Demo(Provider):
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tools = {v["function"]["name"] for v in data.get("tools", [])}
        if not tools:
            delta, finish = {"role": "assistant", "content": "Fixture title"}, "stop"
        else:
            messages = data.get("messages", [])
            self.server.records.append({"tools": tools, "messages": messages})
            res = [m for m in messages if m.get("role") == "tool"]
            mode = self.server.mode
            if mode == "resume":
                content = "RESUME-DONE"
                delta, finish = {"role": "assistant", "content": content}, "stop"
            elif mode in ("clear", "denied") or res:
                content = "What color? Please reply Blue or Red." if mode == "noninteractive" else "PROBE-DONE"
                delta, finish = {"role": "assistant", "content": content}, "stop"
            else:
                delta, finish = ASK, "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for d, f in ((delta, None), ({}, finish)):
            chunk = dict(id="chatcmpl-test", object="chat.completion.chunk", created=1,
                         model=data["model"], choices=[dict(index=0, delta=d, finish_reason=f)])
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def make_root(base, name, port, deny=False):
    root = base / name
    (root / "project").mkdir(parents=True)
    (root / "calls").touch()
    cfg = json.loads((HERE / "opencode.json").read_text())
    for key in ("plugins", "instructions", "mcp"):
        cfg.pop(key, None)
    cfg["providers"]["local-gateway"]["settings"] = {
        "apiKey": "fake", "baseURL": f"http://127.0.0.1:{port}/v1"}
    if deny:
        cfg["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"},
                              {"action": "question", "resource": "*", "effect": "deny"}]
    (root / "opencode.json").write_text(json.dumps(cfg))
    env = {"HOME": str(root), "PATH": os.environ["PATH"], "TERM": "xterm-256color",
           "LANG": "en_US.UTF-8", "OPENCODE_CONFIG": str(root / "opencode.json"),
           "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_DISABLE_AUTOUPDATE": "1"}
    return root, env


def tool_results(records):
    return [text(m.get("content")) for r in records for m in r["messages"]
            if m.get("role") == "tool"]


def assert_guidance(records):
    assert records
    for record in records:
        system = "\n".join(text(m.get("content")) for m in record["messages"]
                           if m.get("role") == "system")
        assert ORCHESTRATOR_DECISION_GUIDANCE in system, system[-2000:]


def run_cli(root, env, *args):
    done = subprocess.run([str(BINARY), "run", *args], cwd=root / "project", env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    out = done.stdout + done.stderr
    assert done.returncode == 0, (done.returncode, out[-1500:])
    return out


def main():
    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Demo) as srv:
        base, srv.records, srv.mode = Path(temp), [], ""
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def tui(name, turns, *, deny=False):
            root, env = make_root(base, name, srv.server_port, deny)
            srv.records.clear()
            srv.mode = name
            terminal([str(BINARY), "--standalone", "--prompt", "probe"],
                     root, env, root / "calls", turns=turns)
            records = list(srv.records)
            assert_guidance(records)
            return root, env, records

        root, env, records = tui("select",
                                 [("probe", "What color?"), ("\x1b[B", "PROBE-DONE")])
        assert any('"What color?"="Red"' in t for t in tool_results(records)), tool_results(records)
        srv.records.clear()
        srv.mode = "resume"
        out = run_cli(root, env, "--continue", "--standalone", "resume")
        resumed = list(srv.records)
        assert "RESUME-DONE" in out, out[-1500:]
        assert len(resumed) == 1, resumed
        assert_guidance(resumed)
        prior = tool_results(resumed)
        assert len(prior) == 1 and '"What color?"="Red"' in prior[0], prior

        _, _, records = tui("custom",
                            [("probe", "What color?"), ("\x1b[B\x1b[B", "Type your own answer"),
                             ("Purple", "PROBE-DONE")])
        assert any('"What color?"="Purple"' in t for t in tool_results(records)), tool_results(records)

        root, _, _ = tui("escape", [("probe", "What color?"), ("\x1b", "interrupted")])
        with sqlite3.connect(next(root.rglob("opencode.db"))) as conn:
            parts = [json.loads(row[0]) for row in conn.execute("SELECT data FROM session_part")]
        dismissed = [p for p in parts if p.get("state", {}).get("error", {}).get("type") == "aborted"]
        assert dismissed and all(p["state"]["error"].get("message") == "The user dismissed this question"
                                 for p in dismissed), dismissed

        _, _, records = tui("clear", [("probe", "PROBE-DONE")])
        assert len(records) == 1 and "question" in records[0]["tools"], records
        assert not tool_results(records)

        _, _, records = tui("denied", [("probe", "PROBE-DONE")], deny=True)
        assert records and all("question" not in r["tools"] for r in records), records

        root, env = make_root(base, "noninteractive", srv.server_port)
        srv.records.clear()
        srv.mode = "noninteractive"
        out = run_cli(root, env, "--standalone", "probe")
        records = list(srv.records)
        assert_guidance(records)
        assert any("question" in r["tools"] for r in records), records
        assert any("non-interactive run cannot ask" in t for t in tool_results(records)), tool_results(records)
        assert "What color? Please reply Blue or Red." in out, out[-1500:]
        srv.shutdown()
    print("Native question terminal fixture passed select, resume, custom, escape, clear, denied and noninteractive paths.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
