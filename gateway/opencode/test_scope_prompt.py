"""Exercise native child permission prompts and checked launch of source offers."""
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time

from mini_screen import COLUMNS, ROWS, SYNC_END, SYNC_START, MiniScreen
from test_cli_ux import ANSI, KEY, gateway_session, mini_diagnostics, user_text
from test_development_agents_integration import (
    CHILD, FAILURE, PARENT, SUCCESS, DevelopmentProvider, client_config, install,
)


OFFER_REQUEST = "Change the offered source value from 1 to 2."
OFFER_CHILD = CHILD + "\nEdit only the newly assigned file: "
CURSOR_QUERY = b"\x1b[6n"
CURSOR_RESPONSE = b"\x1b[1;1R"


def drain_cursor_queries(raw, cursor_scan):
    """Count complete cursor reports, tolerating reports split across reads."""
    responses = 0
    while True:
        request = raw.find(CURSOR_QUERY, cursor_scan)
        if request < 0:
            return responses, max(cursor_scan, len(raw) - (len(CURSOR_QUERY) - 1))
        responses += 1
        cursor_scan = request + len(CURSOR_QUERY)


def check_cursor_synchronization():
    stream = b"before" + CURSOR_QUERY + b"between" + CURSOR_QUERY + b"after"
    for cut in range(1, len(stream)):
        raw, scan, responses = bytearray(), 0, 0
        for chunk in (stream[:cut], stream[cut:]):
            raw.extend(chunk)
            count, scan = drain_cursor_queries(raw, scan)
            responses += count
        assert responses == 2, ("Split cursor query lost a response", cut, responses)
    raw, scan, responses = bytearray(), 0, 0
    for byte in stream:
        raw.append(byte)
        count, scan = drain_cursor_queries(raw, scan)
        responses += count
    assert responses == 2, ("Bytewise cursor query lost a response", responses)


def check_screen_synchronization():
    marker = FAILURE
    prefix, suffix = marker.split("-", 1)
    # A diff redraw can keep the prefix in place and only repaint the suffix.
    # Only the screen cells tell us whether the old and new text are adjacent.
    before = b"\x1b[5;1H" + prefix.encode() + b"-old"
    update = (SYNC_START + f"\x1b[5;{len(prefix) + 1}H\x1b[K-" + suffix).encode()
    after = SYNC_END.encode() + b"\x1b[2J"
    assert marker.encode() not in ANSI.sub(b"", before + update + after)
    for cut in range(len(update) + 1):
        screen = MiniScreen()
        assert not screen.feed(before, marker)
        assert not screen.feed(update[:cut], marker)
        assert not screen.feed(update[cut:], marker)
        assert not screen.ready, "Input would be sent before the synchronized frame completes"
        assert screen.feed(after, marker), "Lost a visible reply in a partial redraw"
        assert not screen.contains(marker), "Cleared text is not on the current screen"

    screen = MiniScreen()
    label = "Reject permission"
    frame = (SYNC_START + "\u21c6 " + label + SYNC_END).encode()
    for byte in frame[:-1]:
        screen.feed(bytes([byte]))
        assert not screen.ready, "A partial frame enabled input"
    screen.feed(frame[-1:])
    assert screen.ready and screen.contains(label)
    assert not screen.feed(b"\r\x1b[K", marker)
    assert not screen.contains(label), "An erased dialog must no longer enable input"

    assert not screen.feed(SYNC_START.encode() + marker.encode() + b"\r\x1b[K" + SYNC_END.encode(), marker)
    separate_rows = prefix.encode() + b"\x1b[2;1H-" + suffix.encode()
    assert marker.encode() in ANSI.sub(b"", separate_rows)
    assert not screen.feed(separate_rows, marker), "Text on unrelated rows is not a reply"

    # Preserve a painted reply that scrolls away in the same PTY read.
    screen = MiniScreen()
    assert screen.feed(b"\x1b[4;6r\x1b[4;1H" + marker.encode() + b"\x1b[1S", marker)
    assert not screen.contains(marker)


def scope_question(path):
    return f"Please add {path} so I can update its value."


def scope_grant(path):
    return f"Add {path} to the assignment. Wait for my tool permission decision."


class ScopeProvider(DevelopmentProvider):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return super().do_POST()
        fixture = self.server.directory
        offer = fixture / "scope-offer"
        if not offer.exists():
            return super().do_POST()
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        path = offer.read_text()
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = data["messages"]
        users = [user_text(m["content"]) for m in messages if m["role"] == "user"]
        tools = {t["function"]["name"] for t in data.get("tools", [])}
        calls = [c for m in messages for c in m.get("tool_calls", [])]
        results = [str(m["content"]) for m in messages if m["role"] == "tool"]
        if data["model"] != "fixture-light":
            return self.send_error(403)
        operation = None
        if OFFER_REQUEST in users:
            # With no initially assigned reads the parent may have only subagent.
            if "subagent" not in tools or tools - {"read", "subagent"}:
                return self.send_error(403)
            if not any(m["role"] in {"system", "developer"}
                       and f"Offered source files (not assigned): {path}." in str(m.get("content", ""))
                       for m in messages):
                return self.send_error(403, "Missing installed source offer")
            if scope_grant(path) not in users:
                assert not calls and not results
                stage, text = "scope-question", scope_question(path)
            else:
                assert any(m["role"] == "assistant" and scope_question(path) in str(m["content"])
                           for m in messages if "content" in m), "Scope grant lost the first turn"
                if not calls:
                    stage, text = "delegate", None
                    operation = ("subagent", {
                        "agent": "stack-developer", "description": "Edit the assigned source",
                        "prompt": OFFER_CHILD + path,
                    })
                else:
                    stage, text = "parent-wait", "Pending"
                    child_results = [u for u in users if "<background-result" in u]
                    if any("fixture-child-edited" in u for u in child_results):
                        stage, text = "reported-approval", SUCCESS
                    elif any("fixture-child-rejected" in u or 'state="cancelled"' in u for u in child_results):
                        stage, text = "reported-rejection", FAILURE
        elif any(OFFER_CHILD + path in text for text in users):
            if not {"read", "edit"} <= tools or tools - {"read", "edit", "write"}:
                return self.send_error(403)
            if not calls:
                stage, text = "read", None
                operation = ("read", {"path": path})
            elif len(calls) == 1:
                assert len(results) == 1 and "value = 1" in results[0], results
                stage, text = "edit", None
                operation = ("edit", {"path": path, "oldString": "value = 1", "newString": "value = 2"})
            else:
                assert len(calls) == len(results) == 2
                if "permission.rejected" in results[1]:
                    stage, text = "edit-rejected", "fixture-child-rejected"
                else:
                    stage, text = "edit-returned", "fixture-child-edited"
        else:
            return self.send_error(403)

        delta = {"role": "assistant", "content": text}
        finish = "stop"
        if operation:
            name, args = operation
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": f"call_{len(calls)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }]}
            finish = "tool_calls"
        with (fixture / "scope-requests").open("a") as log:
            log.write(stage + "\n")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {"id": "chatcmpl-scope", "object": "chat.completion.chunk", "model": data["model"],
                     "created": 1, "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def check(gateway, allow, alias="auto", *, write_path="candidate.json", offer_source_dir=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        for name in ["home", "project", "config/opencode", "data", "cache", "state"]:
            (root / name).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", project], check=True)
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        models = config["providers"]["local-gateway"]["models"]
        models[alias] = {**models["auto"], "name": alias}
        config["permissions"] = [{"action": "*", "resource": "*", "effect": "deny"}]
        # The installed routing plugin removes native worktree tools from scoped roles.
        config["plugins"] = [{
            "package": str(Path(__file__).resolve().parent / "plugins/local-routing"),
            "options": {"routingSignals": True},
        }]
        conf = root / "config/opencode/opencode.json"
        conf.write_text(json.dumps(config))
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "TERM": "xterm-256color",
               "OPENCODE_CONFIG": str(conf), "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
               "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true",
               "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true", "OPENCODE_DIRECT_TRACE": "1"}
        env.update({f"XDG_{n.upper()}_HOME": str(root / n) for n in ("config", "data", "cache", "state")})
        binary = Path(os.environ["OPENCODE_TEST_BINARY"]).absolute()
        command = [str(binary), "mini", "--standalone", "--agent", "stack-orchestrator", "--prompt", PARENT]
        cwd = project
        decoys = {}
        target = project / write_path
        original = None
        edited = b"{}\n"
        fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
        offer = fixture / "scope-offer"
        log = fixture / "scope-requests"
        offer.unlink(missing_ok=True)
        if offer_source_dir is None:
            install(project, dict(developer_files=[write_path], test_files=[], checks=[]),
                    "install", interactive=True, gateway_alias=alias)
            expected = "fixture-deep" if alias == "deep" else "fixture-light"
            (fixture / "assignment").write_text(json.dumps({
                "role": "stack-developer", "prompted": True, "expected_model": expected,
                "write_path": write_path,
            }))
        else:
            target.parent.mkdir(parents=True)
            original, edited = b"value = 1\n", b"value = 2\n"
            target.write_bytes(original)
            decoys = {project / target.name: b"value = -1\n", root / write_path: b"value = -2\n"}
            for decoy, content in decoys.items():
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_bytes(content)
            subprocess.run(["git", "add", "--", write_path], cwd=project, check=True)
            # Exercise the checked launcher from outside the project. The only
            # opencode on this fixture's PATH ahead of system tools is the test binary.
            cwd = root
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "opencode").symlink_to(binary)
            env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
            installer = Path(__file__).resolve().parents[1] / "install_development_agents.py"
            launcher = ["--project", "project", "--offer-source-dir", offer_source_dir,
                        "--gateway-alias", alias]
            subprocess.run([sys.executable, str(installer), "install", *launcher], cwd=cwd, env=env, check=True)
            command = [sys.executable, str(installer), "start", *launcher, "--prompt", OFFER_REQUEST]
            offer.write_text(write_path)
            log.write_text("")

        settings = project / ".opencode/opencode.json"
        installed = settings.read_bytes()
        snapshot = settings.with_name("development-source-offers.json")
        identities = snapshot.read_bytes() if offer_source_dir is not None else None

        def stages():
            return log.read_text().splitlines()

        def assert_unchanged(message):
            if original is None:
                assert not target.exists(), message
            else:
                assert target.read_bytes() == original, message

        development_log = fixture / "development-requests"
        development_start = development_log.stat().st_size if development_log.exists() else 0
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        try:
            raw = bytearray()
            screen = MiniScreen()
            decision_visible = False
            cursor_scan = cursor_responses = 0
            prompt_offset = 0
            needs_scope = offer_source_dir is not None
            granted = read_approved = not needs_scope
            answered = rejected = False
            prompt_markers = (write_path, "Allow once", "Reject")
            outcome = SUCCESS if allow else FAILURE
            start = time.monotonic()
            end = start + 35
            last_read_ms = None
            inputs = []

            def send_input(action, payload):
                inputs.append((action, round((time.monotonic() - start) * 1000), len(raw)))
                while payload:
                    written = os.write(master, payload)
                    if not written:
                        raise OSError("Mini PTY did not accept input")
                    payload = payload[written:]

            while (remaining := end - time.monotonic()) > 0:
                if not select.select([master], [], [], min(0.2, remaining))[0]:
                    if proc.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:  # The PTY slave closed.
                        raise
                    break
                if not chunk:
                    break
                last_read_ms = round((time.monotonic() - start) * 1000)
                raw.extend(chunk)
                count, cursor_scan = drain_cursor_queries(raw, cursor_scan)
                for _ in range(count):
                    os.write(master, CURSOR_RESPONSE)
                    cursor_responses += 1
                # In the denial case, require a reply after both keys, not just
                # after Escape opened the confirmation dialog.
                decision_visible |= screen.feed(chunk, outcome if answered and (allow or rejected) else None)
                if decision_visible:
                    break
                if not screen.ready:
                    continue
                visible = ANSI.sub(b"", raw[prompt_offset:])
                if not granted:
                    if screen.contains(scope_question(write_path)):
                        assert_unchanged("Child wrote before the scope update")
                        assert stages() == ["scope-question"], stages()
                        assert b"Allow once" not in visible and not screen.contains("Allow once"), (
                            "Permission requested before scope update"
                        )
                        send_input("grant-scope", b"\x1b[200~" + scope_grant(write_path).encode() + b"\x1b[201~\r")
                        granted = True
                        prompt_offset = len(raw)
                    continue
                if not read_approved:
                    if ("read" in stages() and all(screen.contains(s) for s in prompt_markers)
                            and all(s.encode() in visible for s in prompt_markers)):
                        assert "edit" not in stages(), "Read bypassed its permission prompt"
                        assert_unchanged("Child wrote before read approval")
                        send_input("allow-read-once", b"\r")
                        read_approved = True
                        prompt_offset = len(raw)
                    continue
                if (not answered and (not needs_scope or "edit" in stages())
                        and all(screen.contains(s) for s in prompt_markers)
                        and all(s.encode() in visible for s in prompt_markers)):
                    assert_unchanged("Child wrote before the user's decision")
                    assert not screen.contains(outcome), "Parent reported the decision before input"
                    send_input("allow-write-once" if allow else "open-reject", b"\r" if allow else b"\x1b")
                    answered = True
                    prompt_offset = len(raw)
                    continue
                if (answered and not allow and not rejected
                        and any(s.encode() in visible and screen.contains(s) for s in (
                            "Reject permission", "Tell OpenCode what to do differently"))):
                    assert not screen.contains(outcome), "Parent reported rejection before confirmation"
                    send_input("confirm-reject", b"\r")
                    rejected = True
            captured_tools = []
            if development_log.exists():
                with development_log.open("rb") as history:
                    history.seek(min(development_start, development_log.stat().st_size))
                    for line in history.read().splitlines()[-8:]:
                        try:
                            record = json.loads(line)
                        except ValueError:
                            captured_tools.append(line.decode(errors="replace"))
                        else:
                            captured_tools.append({
                                key: record.get(key)
                                for key in ("parent", "child_role", "nested", "tools", "results",
                                            "instruction_role", "backgrounds", "reply")
                            })
            diagnostics = {
                "scope_stages": stages() if needs_scope and log.exists() else [],
                "captured_tools": captured_tools,
                "state": {
                    "needs_scope": needs_scope, "granted": granted,
                    "read_approved": read_approved, "answered": answered,
                    "rejected": rejected, "prompt_offset": prompt_offset,
                    "raw_bytes": len(raw), "cursor_responses": cursor_responses,
                    "elapsed_ms": round((time.monotonic() - start) * 1000),
                    "last_read_ms": last_read_ms,
                    "deadline_expired": time.monotonic() >= end, "exit": proc.poll(),
                    "inputs": inputs,
                },
                "mini_reply": mini_diagnostics(root, outcome),
                "screen": ["".join(line).rstrip() for line in screen.lines],
                "screen_ready": screen.ready,
                "input_frames": {
                    action: bytes(raw[max(0, offset - 512):offset + 512])
                    for action, _, offset in inputs
                },
                "terminal_tail": ANSI.sub(b"", raw)[-4000:],
                "after_prompt": ANSI.sub(b"", raw[prompt_offset:])[-2000:],
            }
            assert granted, ("Expected the exact scope question in Mini", diagnostics)
            assert read_approved, ("Expected a read request in Mini", diagnostics)
            assert answered, ("Expected an edit request in Mini", diagnostics)
            assert allow or rejected, ("Expected to confirm Reject permission in Mini", diagnostics)
            assert decision_visible, ("Parent did not report the expected decision", diagnostics)
            if allow:
                assert target.read_bytes() == edited
            else:
                assert_unchanged("Rejected edit reached disk")
            assert settings.read_bytes() == installed, "In-session scope changed the installed settings"
            for decoy, content in decoys.items():
                assert decoy.read_bytes() == content, decoy
            if needs_scope:
                assert snapshot.read_bytes() == identities, "In-session scope changed the offer snapshot"
                observed = [s for s in stages() if s != "parent-wait"]
                assert observed[:4] == ["scope-question", "delegate", "read", "edit"], observed
                if allow:
                    assert observed[4:] == ["edit-returned", "reported-approval"], observed
                else:
                    # Reject may cancel the child before it can report the tool error.
                    assert observed[4:] in (["edit-rejected", "reported-rejection"],
                                             ["reported-rejection"]), observed
        finally:
            proc.terminate()
            os.close(master)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    check_cursor_synchronization()
    check_screen_synchronization()
    with gateway_session(ScopeProvider) as session:
        check(session, False)
        check(session, True)
        check(session, True, "deep")
        check(session, False, write_path="src/candidate.py", offer_source_dir="src")
        check(session, True, write_path="src/candidate.py", offer_source_dir="src")
    print("OpenCode Mini respected denial and one-time approval of a delegated edit.")
