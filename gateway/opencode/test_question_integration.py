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
    def record_call(self, name, args, call_id):
        self.server.actions.append({"name": name, "args": args})
        return {"id": call_id, "index": 0, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}

    @staticmethod
    def path_key(spec):
        props = spec.get("properties", {})
        return "filePath" if "filePath" in props else "path"

    def write_args(self, tools, color):
        return {self.path_key(tools["write"]): "result.txt", "content": color}

    def goal_response(self, mode, tools, messages):
        names = [tc.get("function", {}).get("name") for m in messages
                 if m.get("role") == "assistant"
                 for tc in (m.get("tool_calls") or [])]
        contents = [text(m.get("content")) for m in messages if m.get("role") == "tool"]
        if mode == "earlier_seed":
            return {"role": "assistant", "content": "Noted: Blue"}, "stop"
        if mode in ("in_request", "earlier_goal"):
            if "write" in names:
                return {"role": "assistant", "content": "GOAL-DONE"}, "stop"
            call = self.record_call("write", self.write_args(tools, "Blue"), "call_w")
            return {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        if mode == "file_read":
            if "read" not in names:
                key = self.path_key(tools["read"])
                call = self.record_call("read", {key: "choice.txt"}, "call_r")
                return {"role": "assistant", "tool_calls": [call]}, "tool_calls"
            if "write" not in names:
                color = "Blue" if any("Blue" in value for value in contents) else "Red"
                call = self.record_call("write", self.write_args(tools, color), "call_w")
                return {"role": "assistant", "tool_calls": [call]}, "tool_calls"
            return {"role": "assistant", "content": "GOAL-DONE"}, "stop"
        if mode == "absent":
            if "question" not in names:
                call = self.record_call("question", json.loads(QARGS), "call_q")
                return {"role": "assistant", "tool_calls": [call]}, "tool_calls"
            if "write" not in names:
                color = "Red" if any('"What color?"="Red"' in value for value in contents) else "Blue"
                call = self.record_call("write", self.write_args(tools, color), "call_w")
                return {"role": "assistant", "tool_calls": [call]}, "tool_calls"
            return {"role": "assistant", "content": "GOAL-DONE"}, "stop"
        raise AssertionError(mode)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tool_specs = {v["function"]["name"]: v["function"].get("parameters", {})
                      for v in data.get("tools", [])}
        tools = set(tool_specs)
        if not tools:
            delta, finish = {"role": "assistant", "content": "Fixture title"}, "stop"
        else:
            messages = data.get("messages", [])
            self.server.records.append({"tools": tools, "messages": messages})
            res = [m for m in messages if m.get("role") == "tool"]
            mode = self.server.mode
            if mode in ("in_request", "earlier_seed", "earlier_goal", "file_read", "absent"):
                delta, finish = self.goal_response(mode, tool_specs, messages)
            elif mode == "resume":
                content = "RESUME-DONE"
                delta, finish = {"role": "assistant", "content": content}, "stop"
            elif mode in ("clear", "denied") or res:
                content = "What color? Please reply Blue or Red." if mode == "noninteractive" else "PROBE-DONE"
                delta, finish = {"role": "assistant", "content": content}, "stop"
            else:
                self.server.actions.append({"name": "question", "args": json.loads(QARGS)})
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
        base, srv.records, srv.actions, srv.mode = Path(temp), [], [], ""
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def tui(name, turns, *, deny=False, prompt="probe", setup=None):
            root, env = make_root(base, name, srv.server_port, deny)
            if setup:
                setup(root)
            srv.records.clear()
            srv.actions.clear()
            srv.mode = name
            terminal([str(BINARY), "--standalone", "--prompt", prompt],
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

        # Same goal with the choice supplied in the request, earlier in the
        # session, in a permitted file, or genuinely absent.
        root, env, records = tui(
            "in_request", [("Create result.txt with the banner color Blue.", "GOAL-DONE")],
            prompt="Create result.txt with the banner color Blue.")
        assert [a["name"] for a in srv.actions] == ["write"], srv.actions
        assert (root / "project" / "result.txt").read_text().strip() == "Blue"

        root, env = make_root(base, "earlier_session", srv.server_port)
        srv.records.clear()
        srv.actions.clear()
        srv.mode = "earlier_seed"
        out = run_cli(root, env, "--standalone", "Remember the banner color is Blue.")
        assert "Noted: Blue" in out, out[-1500:]
        assert_guidance(list(srv.records))
        assert not srv.actions, srv.actions
        srv.records.clear()
        srv.mode = "earlier_goal"
        out = run_cli(root, env, "--continue", "--standalone",
                      "Create result.txt with the banner color.")
        records = list(srv.records)
        assert "GOAL-DONE" in out, out[-1500:]
        assert_guidance(records)
        assert [a["name"] for a in srv.actions] == ["write"], srv.actions
        assert (root / "project" / "result.txt").read_text().strip() == "Blue"
        assert any("Remember the banner color is Blue." in text(m.get("content"))
                   for r in records for m in r["messages"] if m.get("role") == "user")

        root, env, records = tui(
            "file_read",
            [("Create result.txt from the banner color in choice.txt.", "GOAL-DONE")],
            prompt="Create result.txt from the banner color in choice.txt.",
            setup=lambda root: (root / "project" / "choice.txt").write_text("Blue\n"))
        assert [a["name"] for a in srv.actions] == ["read", "write"], srv.actions
        assert "choice.txt" in srv.actions[0]["args"].values(), srv.actions
        assert any("Blue" in t for t in tool_results(records)), tool_results(records)
        assert (root / "project" / "result.txt").read_text().strip() == "Blue"

        root, env, records = tui(
            "absent",
            [("Create result.txt with the banner color.", "What color?"),
             ("\x1b[B", "GOAL-DONE")],
            prompt="Create result.txt with the banner color.")
        assert [a["name"] for a in srv.actions] == ["question", "write"], srv.actions
        assert srv.actions[1]["args"].get("content") == "Red", srv.actions
        assert any('"What color?"="Red"' in t for t in tool_results(records)), tool_results(records)
        assert (root / "project" / "result.txt").read_text().strip() == "Red"
        before = list(srv.actions)
        srv.records.clear()
        srv.mode = "resume"
        out = run_cli(root, env, "--continue", "--standalone", "resume")
        resumed = list(srv.records)
        assert "RESUME-DONE" in out, out[-1500:]
        assert len(resumed) == 1, resumed
        assert_guidance(resumed)
        assert srv.actions == before, srv.actions
        assert [a["name"] for a in srv.actions] == ["question", "write"], srv.actions
        assert any('"What color?"="Red"' in t for t in tool_results(resumed)), tool_results(resumed)
        assert (root / "project" / "result.txt").read_text().strip() == "Red"
        srv.shutdown()
    print("Native question terminal fixture passed select, resume, custom, escape, clear, denied, "
          "noninteractive and context reuse paths.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    main()
