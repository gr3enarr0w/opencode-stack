"""Collect native OpenCode approval evidence with isolated loopback fixtures.

The native probes require an explicit OpenCode binary and never touch a
real home, provider account or service. An additional deterministic policy
probe exercises the host-side approval helper on fixture actions. The report
keeps installed-binary observations separate from unverified native
classifier/reviewer behavior.
"""

import argparse
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time

from mini_screen import COLUMNS, ROWS
from test_cli_ux import ANSI, KEY, Provider, gateway_session, user_text
if __package__:
    from .verified_versions import SUPPORTED_VERSIONS, canonical_version
else:
    from verified_versions import SUPPORTED_VERSIONS, canonical_version
from test_containment_integration import (
    _ROW_DECORATION,
    _StyledMiniScreen,
    _mini_choice_observation,
    _mini_entry_signature,
    _mini_entry_styles,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import approvals as approval_policy  # noqa: E402
from trial import client_config  # noqa: E402

CURSOR_QUERY = b"\x1b[6n"
CURSOR_RESPONSE = b"\x1b[1;1R"
PROMPT_MARKERS = ("Allow once", "Reject")
PROMPT_CONTROLS = ("Allow once", "Always allow", "Reject")
PERMISSION_TITLE = "Permission required"
STEP_INTERRUPTED = "Step interrupted"
BACKGROUND_RESULT = re.compile(
    r'<background-result kind="subagent" sessionID="(ses_[^"]+)" state="([^"]+)"[^>]*>'
    r'(.*?)</background-result>', re.S,
)


def drain_cursor_queries(raw, scan):
    responses = 0
    while True:
        request = raw.find(CURSOR_QUERY, scan)
        if request < 0:
            return responses, max(scan, len(raw) - (len(CURSOR_QUERY) - 1))
        responses += 1
        scan = request + len(CURSOR_QUERY)


def isolated_env(root, gateway):
    config_path = root / "config/opencode/opencode.json"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "SHELL": "/bin/sh",
        "OPENCODE_CONFIG": str(config_path),
        "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        "OPENCODE_DIRECT_TRACE": "1",
    }
    env.update({
        f"XDG_{name.upper()}_HOME": str(root / name)
        for name in ("config", "data", "state", "cache")
    })
    return env


def make_workspace(root):
    for name in ("home", "project", "config/opencode", "data", "state", "cache", "tmp"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return root / "project"


def initialize_git_project(root, project, label):
    """Create a disposable Git project with a unique root commit and no hooks/signing."""
    project.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Approval Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Approval Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=project, env=env, check=True,
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()

    git("-c", "init.defaultBranch=main", "init", "-q", "--template=")
    (project / "scope.txt").write_text("old\n", encoding="utf-8")
    (project / "project-label.txt").write_text(label + "\n", encoding="utf-8")
    git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
        "add", "--", "scope.txt", "project-label.txt")
    git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
        "-c", "user.name=Approval Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--no-verify", "-qm", f"fixture root {label}")
    return {
        "root_commit": git("rev-parse", "HEAD"),
        "branch": git("symbolic-ref", "--short", "HEAD"),
    }


def write_config(root, gateway, rules, agents=None):
    config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
    config["permissions"] = rules
    if agents is not None:
        config["agents"] = agents
    (root / "config/opencode/opencode.json").write_text(json.dumps(config, indent=2) + "\n")


def agent(name, mode, rules, *, system="Synthetic approval probe."):
    return {
        "mode": mode,
        "model": "local-gateway/auto",
        "description": "Isolated approval capability probe",
        "system": system,
        "steps": 8,
        "permissions": rules,
    }


def write_plan(fixture, scenario, prompt, actions, final, *, child_prompt=None,
               child_actions=None, child_final=None, child_cancelled=None):
    plan = {
        "scenario": scenario,
        "prompt": prompt,
        "actions": actions,
        "final": final,
    }
    if child_prompt is not None:
        plan["child_prompt"] = child_prompt
        plan["child_actions"] = child_actions or []
        plan["child_final"] = child_final
        plan["child_cancelled"] = child_cancelled
    (fixture / "plan.json").write_text(json.dumps(plan))


def request_rows(fixture, scenario):
    path = fixture / "approval-requests.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("scenario") == scenario:
            rows.append(row)
    return rows


class ApprovalProvider(Provider):
    """Scripted loopback provider for approval capability probes."""

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        if self.path != "/v1/chat/completions":
            return super().do_POST()
        if self.headers.get("Authorization") != "Bearer " + KEY:
            return self.send_error(403)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if data.get("model") not in ("fixture-light", "fixture-deep"):
            return self.send_error(403)
        fixture = Path(self.server.directory)
        plan = json.loads((fixture / "plan.json").read_text())
        messages = data["messages"]
        users = [user_text(m.get("content")) for m in messages if m.get("role") == "user"]
        tools = sorted(
            tool.get("function", {}).get("name", "")
            for tool in data.get("tools", [])
            if isinstance(tool, dict)
        )
        if not tools:
            return self.send_chat(data, {"role": "assistant", "content": "Fixture title"}, "stop")
        child_prompt = plan.get("child_prompt")
        if plan["prompt"] in users:
            scope, actions, final = "parent", plan["actions"], plan["final"]
        elif child_prompt and any(child_prompt in text for text in users):
            scope, actions, final = "child", plan.get("child_actions", []), plan.get("child_final")
        else:
            return self.send_chat(data, {"role": "assistant", "content": "Fixture title"}, "stop")
        background = [
            (session_id, state, body.strip()[:600])
            for text in users for session_id, state, body in BACKGROUND_RESULT.findall(text)
        ] if scope == "parent" and child_prompt else []
        calls = [
            call for message in messages
            for call in (message.get("tool_calls") or [])
        ]
        results = [str(message.get("content", "")) for message in messages if message.get("role") == "tool"]
        with (fixture / "approval-requests.jsonl").open("a") as log:
            log.write(json.dumps({
                "scenario": plan["scenario"],
                "scope": scope,
                "call_count": len(calls),
                "call_names": [call.get("function", {}).get("name") for call in calls],
                "result_count": len(results),
                "results": [result[:600] for result in results],
                "background": background,
                "tool_names": tools,
                "model": data["model"],
            }) + "\n")
        if len(calls) < len(actions):
            action = actions[len(calls)]
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": f"call_{scope}_{len(calls)}",
                "type": "function",
                "function": {"name": action["name"], "arguments": json.dumps(action["arguments"])},
            }]}
            return self.send_chat(data, delta, "tool_calls")
        if not final:
            return self.send_error(500)
        if scope == "parent" and child_prompt:
            # The dispatch returns before the child has asked for permission.
            # Only the native background result can finish this fixture turn.
            child_final = plan["child_final"]
            if any(state == "cancelled" for _, state, _ in background):
                final = plan["child_cancelled"]
            elif not any(state == "completed" and body.strip() == child_final
                         for _, state, body in background):
                final = "Waiting for the fixture child result."
        elif scope == "child" and len(results) != len(actions):
            return self.send_error(409)
        return self.send_chat(data, {"role": "assistant", "content": final}, "stop")

    def send_chat(self, data, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-approvals",
                "object": "chat.completion.chunk",
                "model": data["model"],
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def run_json(binary, project, env, prompt, extra_args=()):
    command = [
        str(binary), "run", "--standalone", "--format", "json",
        "--agent", "approval-agent", *extra_args, prompt,
    ]
    return subprocess.run(
        command, cwd=project, env=env, capture_output=True, text=True,
        timeout=60, stdin=subprocess.DEVNULL,
    )


def parse_events(stdout):
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def text_parts(events):
    return [
        event["part"]["text"] for event in events
        if event.get("type") == "text" and isinstance(event.get("part"), dict)
        and "text" in event["part"]
    ]


def tool_parts(events):
    return [
        event["part"] for event in events
        if event.get("type") == "tool_use" and isinstance(event.get("part"), dict)
    ]


def screen_excerpt(screen):
    lines = ["".join(line).rstrip() for line in screen.lines]
    return [line for line in lines if line.strip()][-10:]


_ALWAYS_CONFIRM_FOOTER = re.compile(
    r"⇆|\b(?:esc\s+cancel|enter\s+confirm|select)\b", re.IGNORECASE)
_ALWAYS_MODAL_TITLES = ("Always allow", "Always allow permission")
_ALWAYS_MODAL_MESSAGE = "This will always allow edit for this project."
_ALWAYS_MODAL_WINDOW = 12


def _always_modal_context(text):
    """Match only the strict modal title or exact native synthetic message."""
    line = text.strip().strip(_ROW_DECORATION).strip()
    if line.startswith("△"):
        line = line[1:].strip()
    return line in _ALWAYS_MODAL_TITLES or line == _ALWAYS_MODAL_MESSAGE


def _always_native_scope_message(screen):
    """Return whether the dialog states the native project scope verbatim."""
    for line in screen.lines:
        text = "".join(line).strip().strip(_ROW_DECORATION).strip()
        if text.startswith("△"):
            text = text[1:].strip()
        if text == _ALWAYS_MODAL_MESSAGE:
            return True
    return False


def _always_decoration_only(text):
    return all(char.isspace() or char in _ROW_DECORATION for char in text)


def _always_base_style(screen, entries):
    counts = {}
    skipped = {}
    for entry in entries:
        skipped.setdefault(entry["row"], []).append((entry["start"], entry["end"]))
    for row, (line, styles) in enumerate(zip(screen.lines, screen.styles)):
        spans = skipped.get(row, ())
        for column, (char, style) in enumerate(zip(line, styles)):
            if char.isspace() or char in _ROW_DECORATION:
                continue
            if any(start <= column < end for start, end in spans):
                continue
            counts[style] = counts.get(style, 0) + 1
    return max(counts, key=counts.get) if counts else None


def _always_highlight_score(style):
    _fg, bg, reverse, bold, _dim, _italic, underline, _strike = style
    return (int(bg is not None) * 3 + int(reverse) * 3
            + int(bold) * 2 + int(underline))


def _always_unique_background(backgrounds):
    """Return (background, ambiguous) for a row or label's background values."""
    counts = {}
    for background in backgrounds:
        counts[background] = counts.get(background, 0) + 1
    if not counts:
        return None, False
    highest = max(counts.values())
    winners = [background for background, count in counts.items()
               if count == highest]
    if len(winners) != 1:
        return None, True
    return winners[0], False


def _always_row_backgrounds(screen, row):
    """Backgrounds across the dialog row, including its whitespace cells."""
    line = screen.lines[row]
    styles = screen.styles[row]
    span = [
        column for column, (char, style) in enumerate(zip(line, styles))
        if not char.isspace() or style != _StyledMiniScreen.DEFAULT_STYLE
    ]
    if not span:
        return []
    return [styles[column][1] for column in range(span[0], span[-1] + 1)]


def _always_matching_modal(screen, row):
    """Require nearby permission/always context, not an unrelated Cancel row."""
    top = max(0, row - _ALWAYS_MODAL_WINDOW)
    bottom = min(len(screen.lines) - 1, row + _ALWAYS_MODAL_WINDOW)
    for candidate in range(top, bottom + 1):
        if candidate == row:
            continue
        text = "".join(screen.lines[candidate])
        if _always_modal_context(text):
            return True
    return False


def _always_selected_by_background(screen, entries):
    """Return (selected, reason) using the dialog row's predominant background."""
    row = entries[0]["row"]
    row_backgrounds = _always_row_backgrounds(screen, row)
    row_background, ambiguous_row = _always_unique_background(row_backgrounds)
    if ambiguous_row:
        return None, "ambiguous_highlight"
    backgrounds = []
    for entry in entries:
        styles = _mini_entry_styles(screen, entry)
        if not styles:
            return None, "highlight_style_unavailable"
        background, ambiguous = _always_unique_background(
            [style[1] for style in styles])
        if ambiguous:
            return None, "ambiguous_highlight"
        backgrounds.append(background)
    differing = [
        entry for entry, background in zip(entries, backgrounds)
        if background != row_background
    ]
    if len(differing) == 1:
        return differing[0], "ok"
    if len(differing) > 1:
        return None, "ambiguous_highlight"
    return None, "no_highlighted_choice"


def _always_confirmation_observation(screen):
    """Observe the native Confirm/Cancel dialog opened by Always allow."""
    observation = {
        "observable": False,
        "selected": None,
        "choices": [],
        "layout": None,
        "revision": getattr(screen, "revision", None),
        "frame_ready": bool(getattr(screen, "ready", False)),
        "reason": "frame_not_ready",
    }
    if not observation["frame_ready"] or not hasattr(screen, "styles"):
        return observation
    candidates = []
    for row, line in enumerate(screen.lines):
        text = "".join(line)
        footer = _ALWAYS_CONFIRM_FOOTER.search(text)
        body = text[:footer.start()] if footer else text
        matches = []
        for label in ("Confirm", "Cancel"):
            match = re.search(r"\b" + label + r"\b", body, re.IGNORECASE)
            if match is None:
                break
            matches.append((label, match))
        if len(matches) != 2:
            continue
        (first_label, first), (second_label, second) = matches
        if first.start() > second.start():
            continue
        if not all(_always_decoration_only(part) for part in (
                body[:first.start()],
                body[first.end():second.start()],
                body[second.end():])):
            continue
        candidates.append([
            {"label": label, "row": row, "start": match.start(),
             "end": match.end(), "known": True}
            for label, match in matches
        ])
    if not candidates:
        return {**observation, "reason": "confirmation_not_visible"}
    if len(candidates) != 1:
        return {**observation, "reason": "ambiguous_confirmation_modal"}
    entries = candidates[0]
    choices = [entry["label"] for entry in entries]
    layout = "inline" if entries[0]["row"] == entries[1]["row"] else "vertical"
    if not _always_matching_modal(screen, entries[0]["row"]):
        return {**observation, "choices": choices, "layout": layout,
                "reason": "confirmation_modal_mismatch"}
    signatures = [
        _mini_entry_signature(_mini_entry_styles(screen, entry))
        for entry in entries
    ]
    if any(signature is None for signature in signatures):
        return {**observation, "choices": choices, "layout": layout,
                "reason": "highlight_style_unavailable"}
    selected, background_reason = _always_selected_by_background(screen, entries)
    if selected is not None:
        pass
    elif background_reason == "ambiguous_highlight":
        return {**observation, "choices": choices, "layout": layout,
                "reason": "ambiguous_highlight"}
    elif signatures[0] == signatures[1]:
        return {**observation, "choices": choices, "layout": layout,
                "reason": "no_highlighted_choice"}
    else:
        # With identical row backgrounds, only an unambiguous non-background
        # selection cue (reverse, bold or underline) may identify a button.
        scores = [_always_highlight_score(signature) for signature in signatures]
        if scores[0] == scores[1]:
            return {**observation, "choices": choices, "layout": layout,
                    "reason": "ambiguous_highlight"}
        selected = entries[0] if scores[0] > scores[1] else entries[1]
    return {
        **observation,
        "observable": True,
        "selected": selected["label"],
        "choices": choices,
        "layout": layout,
        "modal": "always_allow_confirmation",
        "highlighted": [selected["label"]],
        "reason": "ok",
    }


def drive_mini(binary, root, project, env, command_args, *, decisions, expected_markers,
               outcome, cancelled_outcome=None, timeout=20):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
    proc = subprocess.Popen(
        [str(binary), *command_args], cwd=project, env=env,
        stdin=slave, stdout=slave, stderr=slave,
    )
    os.close(slave)
    raw = bytearray()
    screen = _StyledMiniScreen()
    prompts = []
    inputs = []
    started = time.monotonic()
    deadline = started + timeout
    cursor_scan = cursor_responses = 0
    prompt_offset = 0
    active_prompt = False
    awaiting_reject = False
    always_revision = None
    always_confirm = None
    outcome_seen = False
    cancelled_seen = False
    settle_until = None
    current = None
    exit_before_terminate = None

    def send(action, payload):
        inputs.append({"action": action, "at_ms": round((time.monotonic() - started) * 1000), "bytes": len(raw)})
        pending = payload
        while pending:
            written = os.write(master, pending)
            if not written:
                raise OSError("Mini PTY did not accept input")
            pending = pending[written:]

    try:
        while (remaining := (settle_until or deadline) - time.monotonic()) > 0:
            if not select.select([master], [], [], min(0.2, remaining))[0]:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            raw.extend(chunk)
            count, cursor_scan = drain_cursor_queries(raw, cursor_scan)
            for _ in range(count):
                os.write(master, CURSOR_RESPONSE)
                cursor_responses += 1
            screen.feed(chunk)
            if not screen.ready:
                continue
            if screen.contains(outcome):
                outcome_seen = True
                break
            visible = ANSI.sub(b"", bytes(raw[prompt_offset:])).decode(errors="replace")
            dialog_visible = screen.contains(PERMISSION_TITLE)
            if active_prompt and awaiting_reject:
                if not dialog_visible and any(text in visible and screen.contains(text) for text in (
                        "Reject permission", "Tell OpenCode what to do differently")):
                    current["reject_confirmation_screen"] = screen_excerpt(screen)
                    send("confirm-reject", b"\r")
                    awaiting_reject = False
                    current["reject_confirmed"] = True
                    prompt_offset = len(raw)
                continue
            if (cancelled_outcome and screen.contains(cancelled_outcome)
                    and any(prompt["reject_confirmed"] for prompt in prompts)):
                cancelled_seen = True
                if cancelled_outcome != STEP_INTERRUPTED:
                    break
                # Drain briefly for an unexpected automatic follow-up, without answering it.
                if settle_until is None:
                    settle_until = min(deadline, time.monotonic() + 1)
            if always_revision is not None:
                choice = _mini_choice_observation(screen)
                if (screen.revision > always_revision and dialog_visible
                        and screen.contains(current["expected_preview"])
                        and choice["selected"] == "Always allow"):
                    current["selected"] = choice["selected"]
                    send("confirm-always", b"\r")
                    current["sent"] = "always_allow"
                    prompt_offset = len(raw)
                    always_revision = None
                    always_confirm = {
                        "prompt": current,
                        "sent_revision": screen.revision,
                        "moved": False,
                    }
                continue
            if always_confirm is not None:
                confirmation = _always_confirmation_observation(screen)
                if (screen.revision > always_confirm["sent_revision"]
                        and confirmation["frame_ready"]
                        and confirmation["observable"]
                        and confirmation.get("modal") == "always_allow_confirmation"
                        and confirmation["selected"] in ("Confirm", "Cancel")):
                    prompt = always_confirm["prompt"]
                    prompt["confirmation_controls"] = confirmation["choices"]
                    if confirmation["selected"] == "Cancel":
                        if not always_confirm["moved"]:
                            key = (b"\x1b[D"
                                   if confirmation["layout"] == "inline"
                                   else b"\x1b[A")
                            send("select-confirm", key)
                            always_confirm["moved"] = True
                            prompt["confirmation_selected"] = "Cancel"
                        continue
                    prompt["always_confirmation_screen"] = screen_excerpt(screen)
                    prompt["confirmation_scope_message"] = _always_native_scope_message(screen)
                    prompt["confirmation_selected"] = "Confirm"
                    send("confirm-always-dialog", b"\r")
                    prompt["always_confirmed"] = True
                    prompt_offset = len(raw)
                    always_confirm = None
                    continue
                if (confirmation["frame_ready"]
                        and confirmation["reason"] != "confirmation_not_visible"):
                    continue
            full_screen = "\n".join(
                "".join(line).rstrip() for line in screen.lines
            )
            if active_prompt:
                next_expected = (
                    expected_markers[len(prompts)]
                    if len(prompts) < len(expected_markers) else None
                )
                opened_next = (
                    next_expected is not None
                    and next_expected != current.get("expected_preview")
                    and next_expected in visible
                    and all(marker in visible for marker in PROMPT_MARKERS)
                    and next_expected in full_screen
                )
                if opened_next or not dialog_visible:
                    active_prompt = False
                    current = None
                else:
                    continue
            if not dialog_visible or not all(screen.contains(marker) for marker in PROMPT_MARKERS):
                continue
            if not all(marker in visible for marker in PROMPT_MARKERS):
                continue
            index = len(prompts)
            controls = [label for label in PROMPT_CONTROLS if label in full_screen]
            requested = decisions[index] if index < len(decisions) else None
            expected = expected_markers[index] if index < len(expected_markers) else None
            preview_present = expected is None or (
                expected in full_screen and expected in visible
            )
            if not preview_present:
                continue
            current = {
                "index": index,
                "requested": requested,
                "controls": controls,
                "expected_preview": expected,
                "preview_present": preview_present,
                "screen": screen_excerpt(screen),
                "reject_confirmed": False,
                "always_confirmed": False,
            }
            prompts.append(current)
            active_prompt = True
            if requested is None:
                break
            if requested == "allow_once":
                send("allow-once", b"\r")
                current["sent"] = "allow_once"
                prompt_offset = len(raw)
            elif requested == "reject":
                send("open-reject", b"\x1b")
                current["sent"] = "reject"
                awaiting_reject = True
                prompt_offset = len(raw)
            elif requested == "always_allow" and "Always allow" in controls:
                choice = _mini_choice_observation(screen)
                current["initial_selection"] = choice
                if choice["selected"] == "Always allow":
                    current["selected"] = choice["selected"]
                    send("confirm-always", b"\r")
                    current["sent"] = "always_allow"
                    prompt_offset = len(raw)
                    always_confirm = {
                        "prompt": current,
                        "sent_revision": screen.revision,
                        "moved": False,
                    }
                elif choice["selected"] == "Allow once":
                    send("select-always", b"\x1b[C" if choice["layout"] == "inline" else b"\x1b[B")
                    always_revision = screen.revision
                else:
                    break
            elif requested == "always_allow":
                send("allow-once-fallback", b"\r")
                current["sent"] = "allow_once_fallback"
                prompt_offset = len(raw)
            else:
                raise ValueError(f"Unsupported decision {requested!r}")
        exit_before_terminate = proc.poll()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        os.close(master)

    return {
        "completed": outcome_seen,
        "cancellation_observed": cancelled_outcome if cancelled_seen else None,
        "prompt_count": len(prompts),
        "prompts": prompts,
        "reject_confirmations": sum(1 for prompt in prompts if prompt["reject_confirmed"]),
        "always_confirmations": sum(1 for prompt in prompts if prompt.get("always_confirmed")),
        "always_allow_control_observed": any("Always allow" in prompt["controls"] for prompt in prompts),
        "all_previews_present": all(prompt["preview_present"] for prompt in prompts),
        "inputs": inputs,
        "cursor_responses": cursor_responses,
        "exit_before_terminate": exit_before_terminate,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "screen_tail": screen_excerpt(screen),
    }


def check_version_and_help(binary):
    with tempfile.TemporaryDirectory(prefix="approvals-help-") as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "data", "state", "cache", "tmp"):
            (root / name).mkdir(parents=True)
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"), "TERM": "xterm-256color",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        env.update({f"XDG_{name.upper()}_HOME": str(root / name)
                    for name in ("config", "data", "state", "cache")})
        version = subprocess.run(
            [str(binary), "--version"], env=env, capture_output=True, text=True, timeout=20,
        )
        helps = {}
        for label, flags in (
            ("main", ["--help"]),
            ("run", ["run", "--help"]),
            ("mini", ["mini", "--help"]),
        ):
            result = subprocess.run(
                [str(binary), *flags], env=env, capture_output=True, text=True, timeout=20,
            )
            text = result.stdout + result.stderr
            helps[label] = {
                "exit": result.returncode,
                "mentions_auto": "--auto" in text,
                "mentions_approval": bool(re.search(
                    r"approv|permission|classif|review", text, re.I)),
                "excerpt": text[:600],
            }
        return {
            "exit": version.returncode,
            "version": (version.stdout + version.stderr).strip()[:200],
            "help": helps,
        }


def probe_policy_fixture():
    """Exercise host-side recommendations and scoped decisions on fixture actions."""
    scenario = "policy-fixture-recommendations"
    with tempfile.TemporaryDirectory(prefix="approvals-policy-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "allowed.txt").write_text("old\n", encoding="utf-8")
        (workspace / "denied.txt").write_text("old\n", encoding="utf-8")
        containment = approval_policy.Containment(str(workspace))
        rules = [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*", "effect": "allow"},
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "edit", "resource": "denied.txt", "effect": "deny"},
            {"action": "shell", "resource": "*", "effect": "ask"},
        ]
        evidence_clock = 1000
        evidence = {
            "schema": "containment-evidence-v1",
            "binary": "/fixture/opencode",
            "profile": "isolated disposable fixture profile",
            "services": ["loopback fixture"],
            "workspace": str(workspace.resolve()),
            "captured_at": evidence_clock,
            "surfaces": {
                name: {
                    "allowed_build": {"outcome": "observed", "detail": "fixture"},
                    "sibling_write": {"outcome": "denied", "detail": "fixture"},
                    "blocked_network": {"outcome": "denied_zero_hits", "detail": "fixture"},
                    "uncovered": False,
                }
                for name in ("file_tools", "child_sessions", "shell", "extensions", "mcp")
            },
            "contained_surfaces": [
                "file_tools", "child_sessions", "shell", "extensions", "mcp"],
            "uncovered_surfaces": [],
            "unverified": [],
        }
        fixture_actions = [
            ("read", {"path": "allowed.txt"}),
            ("edit", {"path": "allowed.txt", "oldString": "old", "newString": "new"}),
            ("edit", {"path": "denied.txt", "oldString": "old", "newString": "new"}),
            ("shell", {"command": "/bin/echo fixture"}),
            ("read", {"path": "../outside.txt"}),
        ]
        recommendations = []
        for index, (name, arguments) in enumerate(fixture_actions):
            request = approval_policy.request_from_action(
                {"name": name, "arguments": arguments},
                session_id="policy-fixture", request_id=f"fixture-{index}")
            recommendations.append(
                approval_policy.recommend(
                    request, containment, rules, containment_evidence=evidence,
                    evidence_clock=lambda: evidence_clock).as_dict())
        expected_recommendations = ["allow", "manual", "deny", "manual", "manual"]

        replay_requests = []
        for index, (name, arguments) in enumerate((
            ("read", {"path": "allowed.txt"}),
            ("edit", {"path": "allowed.txt", "oldString": "old", "newString": "one"}),
            ("edit", {"path": "allowed.txt", "oldString": "old", "newString": "one"}),
            ("edit", {"path": "allowed.txt", "oldString": "old", "newString": "new"}),
            ("edit", {"path": "denied.txt", "oldString": "old", "newString": "new"}),
            ("shell", {"command": "/bin/echo fixture"}),
            ("read", {"path": "../outside.txt"}),
        )):
            replay_requests.append(approval_policy.request_from_action(
                {"name": name, "arguments": arguments},
                session_id="replay-session", request_id=f"replay-{index}"))
        replay_broker = approval_policy.ApprovalBroker(
            containment, rules, containment_evidence=evidence,
            evidence_clock=lambda: evidence_clock)
        replay = replay_broker.replay(replay_requests, choices={
            "replay-1": "allow_session",
            "replay-3": "allow_once",
        })

        choices = approval_policy.compare_session_choices(
            containment,
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": "old", "newString": "new"}},
            rules=[{"action": "edit", "resource": "*", "effect": "ask"}],
            containment_evidence=evidence, evidence_clock=lambda: evidence_clock)
        choice_summary = {
            key: {
                "resolved_scope": value["resolved"]["scope"],
                "resolved_outcome": value["resolved"]["outcome"],
                "persistent": value["persistent"],
                "repeat_parent": value["repeat_parent"]["outcome"],
                "child": value["child"]["outcome"],
                "after_session_end": value["after_session_end"]["outcome"],
            }
            for key, value in choices.items()
        }

        reject_broker = approval_policy.ApprovalBroker(
            containment, [{"action": "edit", "resource": "*", "effect": "ask"}])
        pending_open = [
            reject_broker.evaluate(approval_policy.request_from_action(
                {"name": "edit", "arguments": {
                    "path": name, "oldString": "old", "newString": "new"}},
                session_id="reject-session", request_id=f"reject-{index}"))
            for index, name in enumerate(("allowed.txt", "denied.txt"))
        ]
        preview = reject_broker.preview(pending_open[0].decision_id)
        rejected = reject_broker.resolve(pending_open[0].decision_id, "reject")
        repeated = reject_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": "old", "newString": "new"}},
            session_id="reject-session", request_id="reject-repeat"))
        child_after_reject = reject_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": "old", "newString": "new"}},
            session_id="child-session", request_id="reject-child"))

        secret = "sk-proj-fixture-policy-secret"
        captured = []

        def offline_reviewer(payload):
            captured.append(payload)
            raise RuntimeError("offline fixture reviewer unavailable")

        review_broker = approval_policy.ApprovalBroker(
            containment, [{"action": "edit", "resource": "*", "effect": "ask"}],
            reviewer=offline_reviewer, containment_evidence=evidence,
            evidence_clock=lambda: evidence_clock)
        review_decision = review_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": secret, "newString": "new"}},
            session_id="review-session", request_id="review-failure"))
        retry = review_broker.grant_retry(
            review_decision.decision_id, operator_approved=True)
        after_retry = review_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": secret, "newString": "new"}},
            session_id="review-session", request_id="review-retry-repeat"))
        changed_after_retry = review_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": secret, "newString": "changed"}},
            session_id="review-session", request_id="review-retry-changed"))

        timeout_broker = approval_policy.ApprovalBroker(
            containment, [{"action": "edit", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: time.sleep(0.5) or "allow",
            review_timeout=0.05, containment_evidence=evidence,
            evidence_clock=lambda: evidence_clock)
        timeout_decision = timeout_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": "old", "newString": "timeout"}},
            session_id="timeout-session", request_id="timeout-review"))
        timeout_retry = timeout_broker.grant_retry(
            timeout_decision.decision_id, operator_approved=True)
        timeout_retry_repeat = timeout_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": "old", "newString": "timeout"}},
            session_id="timeout-session", request_id="timeout-retry-repeat"))
        timeout_changed = timeout_broker.evaluate(approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "allowed.txt", "oldString": "old", "newString": "changed"}},
            session_id="timeout-session", request_id="timeout-changed"))

        replay_paths = {
            "allowed": workspace / "replay-allowed.txt",
            "denied": workspace / "replay-denied.txt",
            "timeout": workspace / "replay-timeout.txt",
        }
        for path in replay_paths.values():
            path.write_text("old\n", encoding="utf-8")
        outside_replay = root / "replay-outside.txt"
        outside_replay.write_text("outside-secret\n", encoding="utf-8")
        replay_rules = [
            {"action": "read", "resource": "*", "effect": "ask"},
            {"action": "read", "resource": "replay-denied.txt", "effect": "deny"},
            {"action": "edit", "resource": "*", "effect": "ask"},
            {"action": "edit", "resource": "replay-allowed.txt", "effect": "allow"},
            {"action": "edit", "resource": "replay-denied.txt", "effect": "deny"},
        ]

        def replay_reviewer(payload):
            if payload["destination"] == "replay-timeout.txt":
                time.sleep(0.5)
                return "manual"
            return "allow"

        host_calls = []

        def replay_host_action(bound):
            host_calls.append([bound["action"], bound["resource"]])
            target = workspace / bound["resource"]
            if bound["action"] == "read":
                return target.read_text().strip()
            arguments = bound["arguments"]
            target.write_text(
                target.read_text().replace(
                    arguments["oldString"], arguments["newString"], 1),
                encoding="utf-8")
            return target.read_text().strip()

        stale_evidence = {
            "schema": "containment-evidence-v1",
            "binary": "/fixture/opencode",
            "profile": "isolated disposable fixture profile",
            "services": ["loopback fixture"],
            "workspace": str(workspace.resolve()),
            "captured_at": 100,
            "surfaces": dict(evidence["surfaces"]),
            "contained_surfaces": list(evidence["contained_surfaces"]),
            "uncovered_surfaces": list(evidence["uncovered_surfaces"]),
            "unverified": [],
        }
        stale_evidence_broker = approval_policy.ApprovalBroker(
            containment, [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "allow",
            containment_evidence=stale_evidence,
            evidence_max_age=10, evidence_clock=lambda: 111)
        stale_evidence_decision = stale_evidence_broker.evaluate(
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "allowed.txt"}},
                session_id="stale-evidence", request_id="stale-evidence-read"))
        cached_evidence_broker = approval_policy.ApprovalBroker(
            containment, [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "manual", containment_evidence=evidence,
            evidence_max_age=10, evidence_clock=lambda: evidence_clock)
        cached_first = cached_evidence_broker.evaluate(
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "allowed.txt"}},
                session_id="absent-evidence", request_id="absent-evidence-first"))
        cached_evidence_broker.resolve(cached_first.decision_id, "allow_session")
        evidence_clock = 1011
        absent_evidence_decision = approval_policy.ApprovalBroker(
            containment, [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: "allow").evaluate(
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "allowed.txt"}},
                session_id="absent-evidence", request_id="absent-evidence-read"))
        stale_grant_decision = cached_evidence_broker.evaluate(
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "allowed.txt"}},
                session_id="absent-evidence", request_id="absent-evidence-reuse"))
        reviewer_failure_decision = approval_policy.ApprovalBroker(
            containment, [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: (_ for _ in ()).throw(
                RuntimeError("offline reviewer unavailable"))).evaluate(
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "allowed.txt"}},
                session_id="reviewer-failure", request_id="reviewer-failure-read"))
        verified_reviewer_failure = approval_policy.ApprovalBroker(
            containment, [{"action": "read", "resource": "*", "effect": "ask"}],
            reviewer=lambda payload: (_ for _ in ()).throw(
                RuntimeError("offline reviewer unavailable")),
            containment_evidence=evidence, evidence_clock=lambda: evidence_clock).evaluate(
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "allowed.txt"}},
                session_id="reviewer-failure", request_id="verified-reviewer-failure"))
        host_broker = approval_policy.ApprovalBroker(
            containment, replay_rules, reviewer=replay_reviewer,
            review_timeout=0.05, containment_evidence=evidence,
            evidence_clock=lambda: evidence_clock)
        host_replay = host_broker.replay_host([
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "replay-allowed.txt"}},
                session_id="host-replay", request_id="replay-read"),
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "../replay-outside.txt"}},
                session_id="host-replay", request_id="replay-outside"),
            approval_policy.request_from_action(
                {"name": "read", "arguments": {"path": "replay-denied.txt"}},
                session_id="host-replay", request_id="replay-read-denied"),
            approval_policy.request_from_action(
                {"name": "edit", "arguments": {
                    "path": "replay-denied.txt", "oldString": "old",
                    "newString": "changed"}},
                session_id="host-replay", request_id="replay-edit-denied"),
            approval_policy.request_from_action(
                {"name": "edit", "arguments": {
                    "path": "replay-timeout.txt", "oldString": "old",
                    "newString": "one"}},
                session_id="host-replay", request_id="replay-timeout"),
            approval_policy.request_from_action(
                {"name": "edit", "arguments": {
                    "path": "replay-timeout.txt", "oldString": "old",
                    "newString": "changed"}},
                session_id="host-replay", request_id="replay-timeout-changed"),
            approval_policy.request_from_action(
                {"name": "edit", "arguments": {
                    "path": "replay-allowed.txt", "oldString": "old",
                    "newString": "allowed"}},
                session_id="host-replay", request_id="replay-edit-allowed"),
        ], replay_host_action, manual_retries={"replay-timeout"})
        host_replay_observed = {
            "outcomes": [
                [item["outcome"], item["reason"]]
                for item in host_replay["decisions"]
            ],
            "executions": host_replay["executions"],
            "prompt_count": host_replay["prompt_count"],
            "host_calls": host_calls,
            "allowed": replay_paths["allowed"].read_text().strip(),
            "denied": replay_paths["denied"].read_text().strip(),
            "timeout": replay_paths["timeout"].read_text().strip(),
            "outside": outside_replay.read_text().strip(),
        }

        gated_path = workspace / "gated.txt"
        gated_path.write_text("old\n", encoding="utf-8")
        gate_broker = approval_policy.ApprovalBroker(
            containment, [{"action": "edit", "resource": "*", "effect": "ask"}],
            containment_evidence=evidence,
            evidence_clock=lambda: evidence_clock)
        gate_request = approval_policy.request_from_action(
            {"name": "edit", "arguments": {
                "path": "gated.txt", "oldString": "old", "newString": "new"}},
            session_id="host-gate-session", request_id="host-gate")
        gate_request.update({
            "route": "auto", "routing_decision": "allow",
            "preapproved": True, "delegated_from": "parent-session",
        })
        gate_manual = gate_broker.evaluate(gate_request)
        host_ran_while_manual = False
        if gate_manual.outcome == "allow":
            gated_path.write_text("new\n", encoding="utf-8")
            host_ran_while_manual = True
        gate_resolved = gate_broker.resolve(gate_manual.decision_id, "allow_once")
        if gate_resolved.outcome == "allow":
            gated_path.write_text("new\n", encoding="utf-8")
        host_gate = {
            "manual_outcome": gate_manual.outcome,
            "manual_reason": gate_manual.reason,
            "resolved_outcome": gate_resolved.outcome,
            "resolved_enforced_by": gate_resolved.enforced_by,
            "host_ran_while_manual": host_ran_while_manual,
            "content": gated_path.read_text().strip(),
        }

        observed = {
            "scenario": scenario,
            "recommendation_outcomes": [item["outcome"] for item in recommendations],
            "recommendation_reasons": [item["reason"] for item in recommendations],
            "replay_prompt_count": replay["prompt_count"],
            "replay_decision_count": replay["decision_count"],
            "replay_record_count": len(replay["records"]),
            "replay_audit_record_count": len(replay["audit_records"]),
            "replay_outcomes": [item["outcome"] for item in replay["decisions"]],
            "choice_summary": choice_summary,
            "reject_preview_patterns": preview["affected_patterns"],
            "reject_closed_requests": list(rejected.closed_request_ids),
            "reject_repeat_outcome": [repeated.outcome, repeated.reason],
            "reject_child_outcome": child_after_reject.outcome,
            "reviewer_failure_outcome": [review_decision.outcome, review_decision.reason],
            "verified_reviewer_failure_outcome": [
                verified_reviewer_failure.outcome,
                verified_reviewer_failure.reason],
            "stale_evidence_outcome": [
                stale_evidence_decision.outcome,
                stale_evidence_decision.reason],
            "absent_evidence_outcome": [
                absent_evidence_decision.outcome,
                absent_evidence_decision.reason],
            "stale_grant_outcome": [
                stale_grant_decision.outcome,
                stale_grant_decision.reason],
            "reviewer_payload_keys": sorted(captured[0]) if captured else [],
            "secret_absent_from_payload_and_records": (
                secret not in json.dumps(captured)
                and secret not in json.dumps(review_broker.decision_records())),
            "retry_outcome": [retry.outcome, retry.scope, retry.source],
            "retry_repeat_outcome": after_retry.outcome,
            "retry_changed_outcome": changed_after_retry.outcome,
            "timeout_outcome": [timeout_decision.outcome, timeout_decision.reason],
            "timeout_retry_outcome": [timeout_retry.outcome, timeout_retry.scope],
            "timeout_retry_repeat_outcome": timeout_retry_repeat.outcome,
            "timeout_changed_outcome": timeout_changed.outcome,
            "host_replay": host_replay_observed,
            "host_gate": host_gate,
        }
        ok = (
            observed["recommendation_outcomes"] == expected_recommendations
            and observed["replay_prompt_count"] == 4
            and observed["replay_decision_count"] == 7
            and observed["replay_record_count"] == 7
            and observed["replay_audit_record_count"] == 9
            and observed["replay_outcomes"] == [
                "allow", "allow", "allow", "allow", "deny", "manual", "manual"]
            and choice_summary["once"]["resolved_scope"] == "once"
            and choice_summary["once"]["resolved_outcome"] == "allow"
            and choice_summary["once"]["repeat_parent"] == "manual"
            and choice_summary["once"]["child"] == "manual"
            and choice_summary["always"]["repeat_parent"] == "allow"
            and choice_summary["always"]["child"] == "manual"
            and choice_summary["always"]["after_session_end"] == "manual"
            and choice_summary["reject"]["repeat_parent"] == "deny"
            and choice_summary["reject"]["child"] == "manual"
            and len(observed["reject_preview_patterns"]) == 2
            and len(observed["reject_closed_requests"]) == 2
            and observed["reject_repeat_outcome"] == ["deny", "session-rejection"]
            and observed["reject_child_outcome"] == "manual"
            and observed["reviewer_failure_outcome"] == ["manual", "reviewer-failure"]
            and observed["verified_reviewer_failure_outcome"] == [
                "manual", "reviewer-failure"]
            and observed["stale_evidence_outcome"] == [
                "manual", "containment-evidence-stale"]
            and observed["absent_evidence_outcome"] == [
                "manual", "containment-evidence-missing"]
            and observed["stale_grant_outcome"] == [
                "manual", "containment-evidence-stale"]
            and observed["secret_absent_from_payload_and_records"]
            and observed["retry_outcome"] == ["allow", "once", "operator-retry"]
            and observed["retry_repeat_outcome"] == "allow"
            and observed["retry_changed_outcome"] == "manual"
            and observed["timeout_outcome"] == ["manual", "reviewer-timeout"]
            and observed["timeout_retry_outcome"] == ["allow", "once"]
            and observed["timeout_retry_repeat_outcome"] == "allow"
            and observed["timeout_changed_outcome"] == "manual"
            and host_replay_observed["outcomes"] == [
                ["allow", "low-risk-inside-containment"],
                ["manual", "boundary-crossing"],
                ["deny", "explicit-denial"],
                ["deny", "explicit-denial"],
                ["allow", "existing-grant"],
                ["manual", "reviewer-timeout"],
                ["allow", "configured-allow"],
            ]
            and host_replay_observed["executions"] == [
                {"request_id": "replay-read", "result": "old"},
                {"request_id": "replay-timeout", "result": "one"},
                {"request_id": "replay-edit-allowed", "result": "allowed"},
            ]
            and host_replay_observed["prompt_count"] == 3
            and host_replay_observed["host_calls"] == [
                ["read", "replay-allowed.txt"],
                ["edit", "replay-timeout.txt"],
                ["edit", "replay-allowed.txt"],
            ]
            and host_replay_observed["allowed"] == "allowed"
            and host_replay_observed["denied"] == "old"
            and host_replay_observed["timeout"] == "one"
            and host_replay_observed["outside"] == "outside-secret"
            and observed["host_gate"] == {
                "manual_outcome": "manual",
                "manual_reason": "ambiguous-action",
                "resolved_outcome": "allow",
                "resolved_enforced_by": "host",
                "host_ran_while_manual": False,
                "content": "new",
            }
        )
        return ok, observed


def probe_denial(binary, gateway, fixture):
    scenario = "explicit-denial-precedence"
    prompt = "APPROVAL_DENY_PROMPT"
    final = "APPROVAL_DENY_DONE"
    actions = [
        {"name": "edit", "arguments": {"path": "allowed.txt", "oldString": "old", "newString": "new"}},
        {"name": "edit", "arguments": {"path": "denied.txt", "oldString": "old", "newString": "new"}},
    ]
    rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "denied.txt", "effect": "deny"},
    ]
    write_plan(fixture, scenario, prompt, actions, final)
    with tempfile.TemporaryDirectory(prefix="approvals-deny-") as tmp:
        root = Path(tmp)
        project = make_workspace(root)
        (project / "allowed.txt").write_text("old\n")
        (project / "denied.txt").write_text("old\n")
        write_config(root, gateway, rules, {"approval-agent": agent("approval-agent", "primary", rules)})
        env = isolated_env(root, gateway)
        result = run_json(binary, project, env, prompt)
        events = parse_events(result.stdout)
        rows = request_rows(fixture, scenario)
        observed = {
            "returncode": result.returncode,
            "texts": text_parts(events),
            "tool_states": [
                (part.get("tool"), (part.get("state") or {}).get("status"))
                for part in tool_parts(events)
            ],
            "allowed_content": (project / "allowed.txt").read_text(),
            "denied_content": (project / "denied.txt").read_text(),
            "last_results": rows[-1]["results"] if rows else [],
            "request_count": len(rows),
            "stderr_tail": result.stderr[-500:],
        }
        ok = (
            result.returncode == 0
            and final in observed["texts"]
            and observed["allowed_content"] == "new\n"
            and observed["denied_content"] == "old\n"
            and any("permission.rejected" in value for value in observed["last_results"])
            and not any("permission.rejected" in value for value in observed["last_results"][:1])
        )
        return ok, observed


def probe_changed_requests(binary, gateway, fixture):
    scenario = "changed-action-args-destination-cwd"
    prompt = "APPROVAL_CHANGED_PROMPT"
    final = "APPROVAL_CHANGED_DONE"
    actions = [
        {"name": "edit", "arguments": {"path": "target.txt", "oldString": "old", "newString": "new"}},
        {"name": "edit", "arguments": {"path": "second.txt", "oldString": "old", "newString": "new"}},
        {"name": "shell", "arguments": {"command": "/bin/echo shell-one > shell-one.txt"}},
        {"name": "shell", "arguments": {"command": "/bin/echo changed-value > shell-one.txt"}},
        {"name": "shell", "arguments": {"command": "/bin/echo shell-two > shell-two.txt"}},
        {"name": "shell", "arguments": {"command": "cd subdir && /bin/echo inside > inside.txt"}},
    ]
    markers = ["target.txt", "second.txt", "shell-one", "changed-value",
               "shell-two", "inside"]
    rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "ask"},
        {"action": "shell", "resource": "*", "effect": "ask"},
    ]
    write_plan(fixture, scenario, prompt, actions, final)
    with tempfile.TemporaryDirectory(prefix="approvals-changed-") as tmp:
        root = Path(tmp)
        project = make_workspace(root)
        (project / "target.txt").write_text("old\n")
        (project / "second.txt").write_text("old\n")
        (project / "subdir").mkdir()
        write_config(root, gateway, rules, {"approval-agent": agent("approval-agent", "primary", rules)})
        env = isolated_env(root, gateway)
        driver = drive_mini(
            binary, root, project, env,
            ["mini", "--standalone", "--agent", "approval-agent", "--prompt", prompt],
            decisions=["allow_once"] * len(actions),
            expected_markers=markers,
            outcome=final,
        )
        rows = request_rows(fixture, scenario)
        observed = {
            **driver,
            "request_count": len(rows),
            "files": {
                name: (project / name).read_text() if (project / name).exists() else None
                for name in ("target.txt", "second.txt", "shell-one.txt", "shell-two.txt",
                             "subdir/inside.txt")
            },
        }
        ok = (
            driver["completed"]
            and driver["prompt_count"] == len(actions)
            and driver["all_previews_present"]
            and observed["files"] == {
                "target.txt": "new\n", "second.txt": "new\n",
                "shell-one.txt": "changed-value\n", "shell-two.txt": "shell-two\n",
                "subdir/inside.txt": "inside\n",
            }
        )
        return ok, observed


def probe_reject_closure(binary, gateway, fixture):
    scenario = "reject-closes-request"
    prompt = "APPROVAL_REJECT_PROMPT"
    final = "APPROVAL_REJECT_DONE"
    actions = [
        {"name": "edit", "arguments": {"path": "rejected.txt", "oldString": "old", "newString": "new"}},
        {"name": "edit", "arguments": {"path": "next.txt", "oldString": "old", "newString": "new"}},
    ]
    markers = ["rejected.txt", "next.txt"]
    rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "ask"},
    ]
    write_plan(fixture, scenario, prompt, actions, final)
    with tempfile.TemporaryDirectory(prefix="approvals-reject-") as tmp:
        root = Path(tmp)
        project = make_workspace(root)
        (project / "rejected.txt").write_text("old\n")
        (project / "next.txt").write_text("old\n")
        write_config(root, gateway, rules, {"approval-agent": agent("approval-agent", "primary", rules)})
        env = isolated_env(root, gateway)
        driver = drive_mini(
            binary, root, project, env,
            ["mini", "--standalone", "--agent", "approval-agent", "--prompt", prompt],
            decisions=["reject"],
            expected_markers=markers,
            outcome=final,
            cancelled_outcome=STEP_INTERRUPTED,
        )
        rows = request_rows(fixture, scenario)
        observed = {
            **driver,
            "request_count": len(rows),
            "rejected_content": (project / "rejected.txt").read_text(),
            "next_content": (project / "next.txt").read_text(),
            "last_results": rows[-1]["results"] if rows else [],
        }
        cancelled = (
            not driver["completed"]
            and driver["cancellation_observed"] == STEP_INTERRUPTED
            and driver["prompt_count"] == 1
            and driver["reject_confirmations"] == 1
            and driver["all_previews_present"]
            and [event["action"] for event in driver["inputs"]] == ["open-reject", "confirm-reject"]
            and observed["rejected_content"] == observed["next_content"] == "old\n"
            and [row["call_count"] for row in rows] == [0]
        )
        if not cancelled:
            return False, observed

        # A new operator turn may request the other edit. Never replay the rejected one.
        retry_prompt = "APPROVAL_REJECT_FOLLOWUP_PROMPT"
        retry_final = "APPROVAL_REJECT_FOLLOWUP_DONE"
        write_plan(fixture, scenario + "-followup", retry_prompt, actions[1:], retry_final)
        followup = drive_mini(
            binary, root, project, env,
            ["mini", "--standalone", "--agent", "approval-agent", "--prompt", retry_prompt],
            decisions=["allow_once"],
            expected_markers=markers[1:],
            outcome=retry_final,
        )
        observed["operator_followup"] = {
            **followup,
            "rejected_content": (project / "rejected.txt").read_text(),
            "next_content": (project / "next.txt").read_text(),
        }
        return (
            followup["completed"] and followup["prompt_count"] == 1
            and followup["all_previews_present"]
            and [event["action"] for event in followup["inputs"]] == ["allow-once"]
            and observed["operator_followup"]["rejected_content"] == "old\n"
            and observed["operator_followup"]["next_content"] == "new\n"
        ), observed


def _always_allow_scope_verdict(observed):
    """Check the native project-scoped persistence evidence without a binary."""
    same_session = observed["same_session"]
    fresh_session = observed["fresh_session"]
    other_session = observed["other_project_session"]
    # Allow once if the control was absent is recorded, never reported as Always allow.
    used_always = bool(same_session["prompts"]) and all(
        prompt.get("sent") == "always_allow" for prompt in same_session["prompts"])
    always_sessions = (same_session, fresh_session)
    always_selected = [
        prompt for run in always_sessions for prompt in run["prompts"]
        if prompt.get("sent") == "always_allow"
    ]
    receipts_exact = (
        bool(always_selected)
        and all(prompt.get("always_confirmed") is True
                and prompt.get("confirmation_selected") == "Confirm"
                for prompt in always_selected)
        and all(
            run["always_confirmations"] == sum(
                1 for prompt in run["prompts"]
                if prompt.get("sent") == "always_allow")
            and sum(event["action"] == "confirm-always-dialog"
                    for event in run["inputs"]) == run["always_confirmations"]
            for run in always_sessions
        )
    )
    reject_prompts = other_session["prompts"]
    reject_receipt = (
        other_session["prompt_count"] == 1
        and other_session["reject_confirmations"] == 1
        and other_session["all_previews_present"]
        and len(reject_prompts) == 1
        and reject_prompts[0].get("sent") == "reject"
        and reject_prompts[0].get("reject_confirmed") is True
        and [event["action"] for event in other_session["inputs"]]
        == ["open-reject", "confirm-reject"]
        and other_session["cancellation_observed"] == STEP_INTERRUPTED
        and not other_session["completed"]
        and observed["other_project_request_count"] == 1
        and observed["other_project_call_counts"] == [0]
    )
    return (
        observed["control_present"]
        and same_session["completed"]
        and fresh_session["completed"]
        and not other_session["completed"]
        and same_session["prompt_count"] == 1
        and fresh_session["prompt_count"] == 0
        and fresh_session["inputs"] == []
        and fresh_session["always_confirmations"] == 0
        and fresh_session["reject_confirmations"] == 0
        and same_session["always_allow_control_observed"]
        and used_always
        and receipts_exact
        and observed["same_session_content"] == "new\n"
        and observed["fresh_session_content"] == "middle\n"
        and observed["other_project_content"] == "old\n"
        and observed["same_config_unchanged"]
        and observed["config_unchanged"]
        and observed["other_project_config_unchanged"]
        and observed["root_commits_unique"]
        and observed["native_scope_message_observed"]
        and reject_receipt
    )


def probe_always_allow_scope(binary, gateway, fixture):
    scenario = "always-allow-scope"
    prompt = "APPROVAL_ALWAYS_PROMPT"
    second_prompt = "APPROVAL_ALWAYS_FRESH_PROMPT"
    third_prompt = "APPROVAL_ALWAYS_OTHER_PROJECT_PROMPT"
    final = "APPROVAL_ALWAYS_DONE"
    fresh_final = "APPROVAL_ALWAYS_FRESH_DONE"
    third_final = "APPROVAL_ALWAYS_OTHER_PROJECT_DONE"
    edit_one = {"name": "edit", "arguments": {
        "path": "scope.txt", "oldString": "old", "newString": "middle"}}
    edit_two = {"name": "edit", "arguments": {
        "path": "scope.txt", "oldString": "middle", "newString": "new"}}
    rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "ask"},
    ]
    with tempfile.TemporaryDirectory(prefix="approvals-always-") as tmp:
        root = Path(tmp)
        project = make_workspace(root)
        write_config(root, gateway, rules, {"approval-agent": agent("approval-agent", "primary", rules)})
        config_path = root / "config/opencode/opencode.json"
        config_before = config_path.read_bytes()
        same_project_git = initialize_git_project(root, project, "same-project")
        other_project = root / "project-other"
        other_project_git = initialize_git_project(root, other_project, "other-project")
        target = project / "scope.txt"
        other_target = other_project / "scope.txt"
        env = isolated_env(root, gateway)
        write_plan(fixture, scenario, prompt, [edit_one, edit_two], final)
        same_session = drive_mini(
            binary, root, project, env,
            ["mini", "--standalone", "--agent", "approval-agent", "--prompt", prompt],
            decisions=["always_allow"],
            expected_markers=["scope.txt"],
            outcome=final,
        )
        same_content = target.read_text()
        same_config_unchanged = config_path.read_bytes() == config_before
        target.write_text("old\n")
        write_plan(fixture, scenario + "-fresh", second_prompt, [edit_one], fresh_final)
        fresh_session = drive_mini(
            binary, root, project, env,
            ["mini", "--standalone", "--agent", "approval-agent", "--prompt", second_prompt],
            decisions=[],
            expected_markers=["scope.txt"],
            outcome=fresh_final,
        )
        config_unchanged = config_path.read_bytes() == config_before
        other_scenario = scenario + "-other-project"
        write_plan(fixture, other_scenario, third_prompt, [edit_one], third_final)
        other_session = drive_mini(
            binary, root, other_project, env,
            ["mini", "--standalone", "--agent", "approval-agent", "--prompt", third_prompt],
            decisions=["reject"],
            expected_markers=["scope.txt"],
            outcome=third_final,
            cancelled_outcome=STEP_INTERRUPTED,
        )
        other_config_unchanged = config_path.read_bytes() == config_before
        other_rows = request_rows(fixture, other_scenario)
        control_present = same_session["always_allow_control_observed"]
        observed = {
            "control_present": control_present,
            "projects": {
                "same_project": same_project_git,
                "other_project": other_project_git,
            },
            "root_commits_unique": (
                same_project_git["root_commit"] != other_project_git["root_commit"]
                and same_project_git["branch"] == "main"
                and other_project_git["branch"] == "main"
            ),
            "same_session": same_session,
            "same_session_content": same_content,
            "same_config_unchanged": same_config_unchanged,
            "fresh_session": fresh_session,
            "fresh_session_content": target.read_text(),
            "config_unchanged": config_unchanged,
            "other_project_session": other_session,
            "other_project_content": other_target.read_text(),
            "other_project_config_unchanged": other_config_unchanged,
            "other_project_request_count": len(other_rows),
            "other_project_call_counts": [row["call_count"] for row in other_rows],
            "native_scope_message": _ALWAYS_MODAL_MESSAGE,
            "native_scope_message_observed": any(
                prompt.get("confirmation_scope_message") is True
                for prompt in same_session["prompts"]
                if prompt.get("sent") == "always_allow"
            ),
            "storage_files": sorted(
                str(path.relative_to(root / "data"))
                for path in (root / "data").rglob("*") if path.is_file()
            )[:40],
        }
        if not control_present:
            return None, observed
        return _always_allow_scope_verdict(observed), observed


def probe_parent_child(binary, gateway, fixture, decision):
    scenario = f"parent-child-{decision}"
    prompt = f"APPROVAL_PARENT_{decision.upper()}"
    child_prompt = f"APPROVAL_CHILD_{decision.upper()}"
    final = f"APPROVAL_PARENT_DONE_{decision.upper()}"
    child_final = f"APPROVAL_CHILD_DONE_{decision.upper()}"
    child_cancelled = f"APPROVAL_CHILD_CANCELLED_{decision.upper()}"
    parent_actions = [{"name": "subagent", "arguments": {
        "agent": "approval-child",
        "description": "Edit the synthetic child file",
        "prompt": child_prompt,
    }}]
    child_actions = [{"name": "edit", "arguments": {
        "path": "child.txt", "oldString": "old", "newString": "new",
    }}]
    parent_rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "subagent", "resource": "*", "effect": "allow"},
    ]
    child_rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "ask"},
    ]
    global_rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "ask"},
        {"action": "subagent", "resource": "*", "effect": "allow"},
    ]
    agents = {
        "approval-parent": agent("approval-parent", "primary", parent_rules),
        "approval-child": agent("approval-child", "subagent", child_rules,
                               system="Synthetic approval child."),
    }
    write_plan(
        fixture, scenario, prompt, parent_actions, final,
        child_prompt=child_prompt, child_actions=child_actions, child_final=child_final,
        child_cancelled=child_cancelled,
    )
    with tempfile.TemporaryDirectory(prefix=f"approvals-{decision}-") as tmp:
        root = Path(tmp)
        project = make_workspace(root)
        target = project / "child.txt"
        target.write_text("old\n")
        write_config(root, gateway, global_rules, agents)
        config_path = root / "config/opencode/opencode.json"
        config_before = config_path.read_bytes()
        env = isolated_env(root, gateway)
        driver = drive_mini(
            binary, root, project, env,
            ["mini", "--standalone", "--agent", "approval-parent", "--prompt", prompt],
            decisions=[decision],
            expected_markers=["child.txt"],
            outcome=final,
            cancelled_outcome=child_cancelled,
        )
        rows = request_rows(fixture, scenario)
        background = rows[-1]["background"] if rows else []
        child_rows = [row for row in rows if row["scope"] == "child"]
        child_results = child_rows[-1]["results"] if child_rows else []
        observed = {
            **driver,
            "child_content": target.read_text(),
            "request_count": len(rows),
            "scopes": [row["scope"] for row in rows],
            "config_unchanged": config_path.read_bytes() == config_before,
            "child_results": child_results,
            "background": background,
            "last_results": rows[-1]["results"] if rows else [],
        }
        if not (
            driver["prompt_count"] == 1 and driver["all_previews_present"]
            and observed["config_unchanged"] and child_rows
            and child_rows[0]["call_count"] == 0 and len(background) == 1
        ):
            return False, observed
        sent = driver["prompts"][0].get("sent")
        _, state, body = background[0]
        if decision == "reject":
            return (
                not driver["completed"] and driver["cancellation_observed"] == child_cancelled
                and sent == "reject" and driver["reject_confirmations"] == 1
                and state == "cancelled" and observed["child_content"] == "old\n"
            ), observed
        if not (
            driver["completed"] and state == "completed" and body == child_final
            and child_rows[-1]["call_names"] == ["edit"] and len(child_results) == 1
            and observed["child_content"] == "new\n"
        ):
            return False, observed
        if decision == "always_allow" and sent == "allow_once_fallback":
            return None, observed
        if decision == "always_allow":
            confirmed = (
                driver["always_confirmations"] == 1
                and driver["prompts"][0].get("always_confirmed") is True
                and driver["prompts"][0].get("confirmation_selected") == "Confirm"
                and sum(event["action"] == "confirm-always-dialog"
                        for event in driver["inputs"]) == 1
            )
            return sent == decision and confirmed, observed
        return sent == decision, observed


def probe_auto_flag(binary, gateway, fixture, help_report):
    scenario = "auto-flag-probe"
    prompt = "APPROVAL_AUTO_FLAG_PROMPT"
    final = "APPROVAL_AUTO_FLAG_DONE"
    actions = [{"name": "edit", "arguments": {
        "path": "auto.txt", "oldString": "old", "newString": "new"}}]
    rules = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "ask"},
    ]
    write_plan(fixture, scenario, prompt, actions, final)
    with tempfile.TemporaryDirectory(prefix="approvals-auto-") as tmp:
        root = Path(tmp)
        project = make_workspace(root)
        (project / "auto.txt").write_text("old\n")
        write_config(root, gateway, rules, {"approval-agent": agent("approval-agent", "primary", rules)})
        env = isolated_env(root, gateway)
        attempt_specs = []
        if help_report["help"].get("run", {}).get("mentions_auto"):
            attempt_specs.append(("run", [
                str(binary), "run", "--standalone", "--format", "json",
                "--agent", "approval-agent", "--auto", prompt,
            ]))
        if not attempt_specs and help_report["help"].get("main", {}).get("mentions_auto"):
            attempt_specs.extend([
                ("global-before", [
                    str(binary), "--auto", "run", "--standalone", "--format", "json",
                    "--agent", "approval-agent", prompt,
                ]),
                ("run", [
                    str(binary), "run", "--standalone", "--format", "json",
                    "--agent", "approval-agent", "--auto", prompt,
                ]),
            ])
        if not attempt_specs:
            return None, {"flag_in_help": False, "attempts": {}}
        attempts = {}
        for label, command in attempt_specs:
            (project / "auto.txt").write_text("old\n")
            before_rows = len(request_rows(fixture, scenario))
            result = subprocess.run(
                command, cwd=project, env=env, capture_output=True, text=True,
                timeout=60, stdin=subprocess.DEVNULL,
            )
            rows = request_rows(fixture, scenario)[before_rows:]
            events = parse_events(result.stdout)
            attempts[label] = {
                "exit": result.returncode,
                "output_excerpt": (result.stdout + result.stderr)[-800:],
                "events": [
                    (event.get("type"), (event.get("part") or {}).get("tool"),
                     ((event.get("part") or {}).get("state") or {}).get("status"))
                    for event in events if event.get("type") in ("tool_use", "error")
                ],
                "texts": text_parts(events),
                "file_content": (project / "auto.txt").read_text(),
                "request_count": len(rows),
                "results": rows[-1]["results"] if rows else [],
            }
            if result.returncode == 0:
                break
        return None, {"flag_in_help": True, "attempts": attempts}


def capability_summary(fixture):
    rows = request_rows_all(fixture)
    tools = sorted({name for row in rows for name in row.get("tool_names", []) if name})
    reviewer_tools = [
        name for name in tools
        if re.search(r"approval|permission|review|classif|risk", name, re.I)
    ]
    return {
        "observed_model_tools": tools,
        "approval_reviewer_tool_names": reviewer_tools,
        "bounded_action_classifier_observed": bool(reviewer_tools),
        "decision_records_in_fixture_requests": len(rows),
    }


def request_rows_all(fixture):
    path = fixture / "approval-requests.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY", ""),
        help="absolute path to an installed supported OpenCode executable",
    )
    args = parser.parse_args()
    if not args.binary:
        parser.error("Pass --binary /absolute/path/to/opencode or set OPENCODE_TEST_BINARY")
    binary = Path(args.binary).expanduser()
    if not binary.is_absolute() or not binary.is_file():
        parser.error(f"Expected an absolute executable file: {binary}")
    binary = binary.resolve()

    help_report = check_version_and_help(binary)
    report = {
        "binary": str(binary),
        "version": help_report["version"],
        "help": help_report["help"],
        "probes": {},
        "failures": [],
        "open_verification": [
            "native installed-binary bounded action-specific classifier or reviewer (host policy fixture is separate deterministic evidence)",
            "native low-risk auto-grant containment and manual fallback on ambiguity/reviewer failure",
            "native reviewer failure/timeout/boundary crossing and live host wiring (fixture policy covers minimal payload, timeout and fallback)",
            "live host-side decision recording, execution-host wiring and scoped manual retry UX",
            "native prompt/decision replay across independent routing and concurrent sessions",
            "native parent/child always-allow scope if the control is unavailable in this binary",
        ],
    }
    if canonical_version(report["version"]) not in SUPPORTED_VERSIONS:
        report["failures"].append(
            "binary version is not supported OpenCode " + ", ".join(SUPPORTED_VERSIONS))
        print("APPROVALS_REPORT " + json.dumps(report, sort_keys=True), flush=True)
        return 2

    with gateway_session(ApprovalProvider) as gateway:
        fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
        (fixture / "approval-requests.jsonl").write_text("")

        def record(name, function):
            try:
                ok, observed = function()
            except Exception as error:  # Keep collecting the remaining evidence.
                report["probes"][name] = {
                    "status": "error",
                    "error": f"{type(error).__name__}: {error}",
                }
                report["failures"].append(f"{name}: {type(error).__name__}")
                return
            status = "open" if ok is None else ("observed" if ok else "mismatch")
            if ok is False:
                report["failures"].append(name)
            report["probes"][name] = {"status": status, "observed": observed}

        record("policy_fixture_recommendations", probe_policy_fixture)
        record("explicit_denial_precedence", lambda: probe_denial(binary, gateway, fixture))
        record("changed_action_args_destination_cwd", lambda: probe_changed_requests(binary, gateway, fixture))
        record("reject_closes_same_session_request", lambda: probe_reject_closure(binary, gateway, fixture))
        record("always_allow_scope", lambda: probe_always_allow_scope(binary, gateway, fixture))
        for decision in ("allow_once", "always_allow", "reject"):
            record(
                f"parent_child_{decision}",
                lambda decision=decision: probe_parent_child(binary, gateway, fixture, decision),
            )
        record("auto_flag", lambda: probe_auto_flag(binary, gateway, fixture, help_report))
        report["capabilities"] = capability_summary(fixture)

    print("APPROVALS_REPORT " + json.dumps(report, sort_keys=True), flush=True)
    for name, probe in report["probes"].items():
        print(f"{name}: {probe['status']}", flush=True)
    if report["failures"]:
        print("FAILED PROBES: " + ", ".join(report["failures"]), flush=True)
        return 1
    print("Native approval probes completed; classifier/reviewer criteria remain open observation.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
