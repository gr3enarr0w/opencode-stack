"""Verify Go session affinity using the supplied OpenCode binary and a local synthetic relay."""

import sys, asyncio
from test_scoped_auto import ScopedAutoTests
from test_final_step import MARKER
from pathlib import Path
import tempfile, json, os, subprocess as sp, threading, http.server

requests = []
f = ScopedAutoTests()
f.setUp()
mw = f.make_middleware(f.make_router(["MEDIUM"]))


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        headers = [(k.lower().encode(), v.encode()) for k, v in self.headers.items()
                   if k.lower() in ("x-opencode-session-id", "x-forge-session")]
        assert [k for k, _ in headers] == [b"x-opencode-session-id"]
        o = json.loads(self.rfile.read(int(self.headers["content-length"])))
        ms = o["messages"]
        requests.append(o)
        print(
            len(requests),
            o["model"],
            [(m["role"], len(m.get("content") or "")) for m in ms],
            o.get("max_tokens"),
            o.get("max_completion_tokens"),
            flush=True,
        )
        response = asyncio.run(f.request(mw, o, headers=headers, auth=f.worker_auth()))
        assert f.status(response) == 200, f.status(response)
        body = f.relay_payload()[3]
        assert body["max_tokens"] == 32000, body["max_tokens"]
        assert body["model"] == "forge-medium"
        first = len(requests) == 1
        if not first:
            assert ms[-1] == MARKER
            assert "tools" not in body and body["messages"][-1] == dict(
                MARKER, role="user"
            )
            assert len(f.classifier_calls) == 1
        delta = {"role": "assistant"}
        if first:
            delta["tool_calls"] = [
                dict(
                    index=0,
                    id="call_a",
                    type="function",
                    function=dict(
                        name="read",
                        arguments=json.dumps(dict(filePath=str(proj / "a.txt"))),
                    ),
                )
            ]
        else:
            delta["content"] = "done"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for d, reason in [(delta, None), ({}, "tool_calls" if first else "stop")]:
            self.wfile.write(
                (
                    "data: "
                    + json.dumps(
                        dict(
                            id="chatcmpl-example",
                            model="auto",
                            object="chat.completion.chunk",
                            created=1,
                            choices=[dict(index=0, delta=d, finish_reason=reason)],
                        )
                    )
                    + "\n\n"
                ).encode()
            )
        self.wfile.write(b"data: [DONE]\n\n")


with (
    tempfile.TemporaryDirectory() as td,
    http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server,
):
    root = Path(td)
    proj = root / "project"
    proj.mkdir()
    (proj / "a.txt").write_text("fixture")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    agent = dict(
        mode="primary",
        model="local-gateway/auto",
        steps=2,
        permissions=[
            dict(action="*", resource="*", effect="deny"),
            dict(action="read", resource="*", effect="allow"),
        ],
    )
    provider = dict(
        name="Local Gateway",
        package="@opencode/ai/providers/openai-compatible",
        models={
            "auto": dict(
                name="Auto", limit=dict(context=256000, input=256000, output=32000)
            )
        },
    )
    j = dict(
        model="local-gateway/auto",
        default_agent="fixture",
        agents={"fixture": agent},
        providers={"local-gateway": provider},
        enabled_providers=["local-gateway"],
    )
    j["providers"]["local-gateway"]["settings"] = {
        "baseURL": f"http://127.0.0.1:{server.server_port}/v1",
        "apiKey": "fixture",
    }
    cfg = root / "config/opencode/opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps(j))
    e = dict(
        PATH=os.environ["PATH"],
        HOME=td,
        TMPDIR=td,
        OPENCODE_GATEWAY_KEY="fixture",
        OPENCODE_CONFIG=str(cfg),
        OPENCODE_DISABLE_MODELS_FETCH="true",
        OPENCODE_DISABLE_DEFAULT_PLUGINS="true",
        OPENCODE_DISABLE_AUTOUPDATE="1",
        OPENCODE_DISABLE_FREE_MODELS="1",
    )
    for x in ["config", "data", "state", "cache"]:
        e["XDG_" + x.upper() + "_HOME"] = str(root / x)
    cli = Path(sys.argv[1]).resolve(strict=True)
    r = sp.run(
        [
            cli,
            "run",
            "--standalone",
            "--agent",
            "fixture",
            "--format",
            "json",
            "--title",
            "Fixture",
            "Read a.txt once",
        ],
        cwd=proj,
        env=e,
        capture_output=True,
        timeout=35,
    )
    print("exit", r.returncode, "requests", len(requests))

    def prefix(o):
        m = o["messages"]
        return m[: max(i for i, x in enumerate(m) if x["role"] == "user") + 1]

    if len(requests) > 1:
        print(
            "prefix unchanged",
            prefix(requests[0]) == prefix(requests[1]),
            "last role",
            requests[1]["messages"][-1]["role"],
        )

    assert (
        len(requests) == len(f.relayed) == 2
        and r.returncode == 0
        and b"done" in r.stdout
    )

    values = [json.loads(raw)["extra_headers"]["x-opencode-session"]
              for _, raw, _ in f.relayed]
    assert len(values) == 2 and values[0] == values[1]
    print("Two-turn Medium session affinity passed")
