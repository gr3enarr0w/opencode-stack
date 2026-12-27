"""Exercise native OpenCode V2 streaming, routing signals, and helper isolation with a synthetic provider."""
from pathlib import Path
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64, json, os, re, secrets, socket, subprocess, tempfile, threading, time
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

source = Path(__file__).resolve().parent
opencode = Path(os.environ.get("OPENCODE_TEST_BINARY", Path.home() / ".local/bin/opencode"))
requests = []
preview_sizes = []
cap_prompt = "Fixture native key budget cap."
helper_alias = "enmaas-muse-spark-open-xhigh"
tool_call = lambda name, args, i: {"index":0,"id":"call_fixture_"+str(i),"type":"function","function":{"name":name,"arguments":json.dumps(args)}}
steps = [
    ("shell", {"command": "node -e 'process.stdout.write(\"Z\".repeat(60000))'"}),
    ("shell", {"command":"node --test"}),
    ("edit", {"path":"fixture.test.js","oldString":"equal(1, 3)","newString":"equal(2, 3)"}),
    ("shell", {"command":"node --test"}),
    ("subagent", {"agent":"free-repo-reader","description":"Inspect synthetic fixture","prompt":"Find the fixture check in the local repo.","model":"local-gateway/work"}),
    ("shell", {"command":"node --version"}),
]

class Model(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = data["model"]
        for message in data.get("messages", []):
            if message["role"] == "tool":
                chunks = re.findall(r"Z{128,}", json.dumps(message.get("content", "")))
                preview_sizes.extend(map(len, chunks))
        kind = self.headers.get("x-local-kind")
        tool_names = {t.get("function", {}).get("name") for t in data.get("tools", [])}
        cap_test = any(m.get("role") == "user" and cap_prompt in json.dumps(m.get("content")) for m in data.get("messages", []))
        dispatch = self.headers.get("x-local-dispatch")
        dispatch_ref = sha256(f"dispatch:{dispatch}".encode()).hexdigest() if dispatch else None
        row = {"cap_test": cap_test, "fallback": self.headers.get("x-local-fallback"), "model":model, "kind":kind, "task":self.headers.get("x-local-task"),"outcome":self.headers.get("x-local-outcome"),"outcome_id":self.headers.get("x-local-outcome-id"),"tools":sorted(k for k in tool_names if k), "dispatch_ref": dispatch_ref}
        requests.append(row)
        if cap_test and model == "auto":
            self.send_response(422)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"type": "budget_exceeded", "code": "422", "param": None,
                "message": "Budget has been exceeded! Current cost: 250.0, Max budget: 250.0"}}).encode())
            return
        i = sum(r["model"] == "auto" and r["kind"] == "primary" for r in requests)-1
        if model == "auto" and kind == "primary" and i < len(steps) and steps[i][0] in tool_names:
            name, args = steps[i]
            delta,finish = {"role":"assistant","tool_calls":[tool_call(name,args,i)]},"tool_calls"
        else:
            delta,finish = {"role":"assistant","content":"Fixture complete."},"stop"
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        if row["outcome_id"] and sum(r["outcome_id"] == row["outcome_id"] for r in requests) >= 2:
            self.send_header("x-local-outcome-ack", row["outcome_id"])
        self.end_headers()
        meta = {"id":"chatcmpl-fixture-"+str(len(requests)),"object":"chat.completion.chunk","created":1,"model":model}
        for payload in [
            {"choices":[{"index":0,"delta":delta,"finish_reason":None}]},
            {"choices":[{"index":0,"delta":{},"finish_reason":finish}]},
            {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":10,"total_tokens":110}},
        ]:
            self.wfile.write(("data: "+json.dumps({**meta,**payload})+"\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

def sid(data):
    if isinstance(data, dict):
        if isinstance(data.get("id"),str) and data["id"].startswith("ses_"): return data["id"]
        for value in data.values():
            found = sid(value)
            if found: return found
    return None

def run_scenario(provider, trusted):
    requests.clear()
    preview_sizes.clear()
    with tempfile.TemporaryDirectory(prefix="opencode-routing-fixture-") as tmp:
        root = Path(tmp)
        for name in ("home","config/opencode","project","data","cache","state","plugin"):
            (root/name).mkdir(parents=True,exist_ok=True)
        (root/"plugin/free-budget-fallback.ts").write_text((source/"plugins/local-routing/free-budget-fallback.ts").read_text())
        (root/"plugin/compaction-receipt.ts").write_text((source/"plugins/local-routing/compaction-receipt.ts").read_text())
        (root/"plugin/orchestrator-turn.ts").write_text((source/"plugins/local-routing/orchestrator-turn.ts").read_text())
        (root/"plugin/adviser.ts").write_text((source/"plugins/local-routing/adviser.ts").read_text())
        (root/"plugin/index.ts").write_text((source/"plugins/local-routing/index.ts").read_text())
        (root/"plugin/task-signals.ts").write_text((source/"plugins/local-routing/task-signals.ts").read_text().replace("http://127.0.0.1:4412",f"http://127.0.0.1:{provider.server_port}"))
        (root/"plugin/scope-offer.ts").write_text((source/"plugins/local-routing/scope-offer.ts").read_text())
        config = json.loads((source/"opencode.json").read_text())
        plugin_options = {"routingSignals":True}
        if trusted:
            plugin_options["trustedAssignments"] = {
                "approvedScopeRevisions":["fixture-scope-v1"],
                "scopeRevision":"fixture-scope-v1",
                "criteria":["fixture-check"],
            }
        config["plugins"]=[{"package":str(root/"plugin"),"options":plugin_options}]
        config["instructions"]=[]
        config["permissions"]=[{"action":"*","resource":"*","effect":"allow"}]
        config["providers"]["local-gateway"]["settings"]={"baseURL":f"http://127.0.0.1:{provider.server_port}/v1","apiKey":"fixture-only"}
        (root/"config/opencode/opencode.json").write_text(json.dumps(config))
        (root/"project/fixture.test.js").write_text("const test=require('node:test'); const assert=require('node:assert/strict'); test('fixture',()=>assert.equal(1, 3));\n")
        password=secrets.token_urlsafe(24)
        env={"PATH":os.environ["PATH"],"HOME":str(root/"home"),"OPENCODE_PASSWORD":password}
        env.update({f"XDG_{name.upper()}_HOME":str(root/name) for name in ("config","data","cache","state")})
        auth="Basic "+base64.b64encode(("opencode:"+password).encode()).decode()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        opener=build_opener(ProxyHandler({}))
        def api(path,data=None):
            request=Request(f"http://127.0.0.1:{port}"+path,None if data is None else json.dumps(data).encode(),
                {"Content-Type":"application/json","Authorization":auth})
            with opener.open(request,timeout=10) as response:
                raw=response.read()
                return json.loads(raw) if raw else {}
        def poll(fn,secs):
            deadline=time.monotonic()+secs
            while time.monotonic()<deadline:
                try:
                    result=fn()
                    if result: return result
                except URLError:
                    pass
                time.sleep(.2)
            return None
        with (root/"server.log").open("w+") as log:
            process=subprocess.Popen([str(opencode),"serve","--hostname","127.0.0.1","--port",str(port)],cwd=root/"project",env=env,stdout=log,stderr=subprocess.STDOUT)
            try:
                session = poll(lambda:sid(api("/api/session",{"title":"Synthetic routing fixture"})),12)
                assert session, "The isolated V2 fixture server did not start"
                ref = "/api/session/"+session
                api(ref+"/prompt",{"text":"Apply the synthetic fixture steps and inspect the result."})
                path = root/"state/opencode/routing/outcomes.jsonl"
                assert poll(lambda:path.exists() and '"observed_check":"failed"' in path.read_text()
                    and '"execution":"succeeded"' in path.read_text(),20), ("No failing-check telemetry", requests, path.read_text() if path.exists() else "")
                primary=[r for r in requests if r["kind"]=="primary"]
                assert len(primary)>=4, ("Insufficient primary turns",requests)
                assert all(re.fullmatch("[0-9a-f-]{36}",r["task"] or "") for r in primary), primary
                assert len({r["task"] for r in primary}) == 1,primary
                signaled = [r for r in primary if r["outcome"]]
                assert [r["outcome"] for r in signaled] == ["check_failed_after_repair"] * 2, requests
                assert signaled[0]["outcome_id"] == signaled[1]["outcome_id"] and signaled[0]["outcome_id"], requests
                assert primary[-1]["outcome"] is None, requests
                # Native ordering sends the child prompt before session.created; the
                # trusted session.created relink holds the helper and parent on one task.
                helper=[r for r in requests if r["model"]==helper_alias]
                assert helper and all(r["kind"]=="helper" and r["task"]==primary[0]["task"] for r in helper), requests
                assert all(r["tools"] and set(r["tools"]) <= {"read","grep","glob"} for r in helper),helper
                helper_at = next(i for i, r in enumerate(requests) if r["model"] == helper_alias)
                after_helper = [r for r in requests[helper_at + 1:] if r["kind"] == "primary"]
                assert after_helper and requests[-1] is after_helper[-1], requests
                assert all(r["task"] == primary[0]["task"] for r in after_helper), requests
                assert preview_sizes and max(preview_sizes) <= 32768, preview_sizes
                rows=[json.loads(line) for line in path.read_text().splitlines()]
                assert any(r["task"]==primary[0]["task"] and r["execution"]=="succeeded"
                    and r["observed_check"]=="failed" for r in rows),rows
                assert all(set(r)=={"task","observed_check","execution","elapsed_ms","at"} for r in rows),rows
                cap_session = sid(api("/api/session", {"title": "Synthetic budget cap"}))
                cap_ref = "/api/session/" + cap_session
                api(cap_ref + "/prompt", {"text": cap_prompt})
                assert poll(lambda: "Fixture complete." in json.dumps(api(cap_ref+"/message")), 15), requests
                cap_calls = [r for r in requests if r["cap_test"]]
                assert [(r["model"], r["fallback"]) for r in cap_calls] == [("auto", None), (helper_alias, "budget")], cap_calls
                assert len({r["task"] for r in cap_calls}) == 1, cap_calls
                # The replacement must not overwrite the denied Auto dispatch;
                # each HTTP leg should have its own TaskMeter join.
                cap_dispatches = [r["dispatch_ref"] for r in cap_calls]
                assert all(cap_dispatches), cap_calls
                assert len(set(cap_dispatches)) == 2, "Budget fallback reused the denied dispatch ID"
                trace_path = root/"state/opencode/routing/compaction.jsonl"

                def observed_cap_legs():
                    if not trace_path.exists():
                        return None
                    events = [json.loads(line) for line in trace_path.read_text().splitlines()]
                    outgoing = {r["dispatch"]: r for r in events if r["event"] == "request"}
                    incoming = {(r["session"], r["id"]): r["status"] for r in events if r["event"] == "response"}
                    legs = [outgoing.get(ref) for ref in cap_dispatches]
                    if not all(legs):
                        return None
                    statuses = [incoming.get((r["session"], r["id"])) for r in legs]
                    return (legs, statuses) if all(statuses) else None

                observed = poll(observed_cap_legs, 5)
                assert observed, "Budget fallback has no complete HTTP trace"
                legs, statuses = observed
                assert statuses == [422, 200], statuses
                assert legs[0]["session"] == legs[1]["session"]
                assert [r["alias"] for r in legs] == ["auto", "auto"], legs
                trace_text = trace_path.read_text()
                for secret in (cap_prompt, cap_session, "fixture-only", str(root)):
                    assert secret not in trace_text, "Compaction trace leaked private request data"
                mode = "trusted" if trusted else "legacy"
                print(f"[{mode}] The same scoped credential completed streaming on the pinned free route after one native budget denial.")
                print(f"[{mode}] OpenCode V2 sent live-origin typed metadata for a failing check after repair, called the pinned read-only helper, bounded shell output, and saved metadata-only task outcomes.")
            except BaseException:
                log.seek(0)
                print("\n".join(log.read().splitlines()[-16:]),flush=True)
                raise
            finally:
                process.terminate()
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired: process.kill();process.wait()

with ThreadingHTTPServer(("127.0.0.1",0),Model) as provider:
    threading.Thread(target=provider.serve_forever,daemon=True).start()
    run_scenario(provider, False)
    run_scenario(provider, True)
    provider.shutdown()
