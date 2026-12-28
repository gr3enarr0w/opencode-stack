"""Native OpenCode turns through LiteLLM with a disposable tracker and real Git history."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from fixture_proxy import proxy
from test_review_after_merge import REPO, ReviewAfterMergeTest

HERE = Path(__file__).resolve().parent
PLUGIN = "tracker_reconciliation_preview"


def text(content):
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] for part in content or [] if part.get("type") == "text")


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if (self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer fixture-only"
                or data["model"] not in ("fixture-light", "fixture-deep")):
            return self.send_error(403)
        messages = data["messages"]
        user = max(i for i, row in enumerate(messages) if row["role"] == "user")
        prompt = text(messages[user]["content"])
        specs = {row["function"]["name"]: row["function"].get("parameters", {})
                 for row in data.get("tools", []) if "function" in row}
        tools = specs.keys()
        outputs = [text(row.get("content")) for row in messages[user + 1:] if row["role"] == "tool"]
        system = "\n".join(text(row.get("content")) for row in messages if row["role"] == "system")
        summary = "\n".join(row for row in system.splitlines() if row.startswith((
            "Tracker reconciliation preview", "Tracker catch-up unavailable", "New merge previews", "Roadmap #19",
            "Tracker overlap leads", "Tracker indirect evidence leads", "Tracker criterion coverage",
            "Tracker ambiguity guard", "No tracker writes", "Verified reconciliation", "Tracker criterion counts",
             "Automatic reconciliation did not finish")))
        self.server.observed.append((prompt, summary, tools))
        operation = None
        if not outputs and prompt == "Preview overlapping title" and PLUGIN in tools:
            operation = (PLUGIN, {"operation": "preview", "proposed_title": "Related work"})
        elif not outputs and prompt == "Preview after a partial update" and PLUGIN in tools:
            operation = (PLUGIN, {"operation": "preview"})
        elif not outputs and prompt == "Request tracker write" and PLUGIN in tools:
            operation = (PLUGIN, {"operation": "apply"})
        elif not outputs and prompt == "Merge using approved fixture tool" and "shell" in tools:
            # The fixture merge happens only after the initial context is recorded.
            if not self.server.merged:
                self.server.tracker.merge(12)
                self.server.tracker.sync()
                self.server.merged = True
            args = {"command": "gh pr merge 12"}
            if "description" in specs["shell"].get("required", []):
                args["description"] = "Verified fixture merge signal"
            operation = ("shell", args)
        if operation:
            tool, args = operation
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_tracker_fixture",
                "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        else:
            result = "\n".join(outputs) if prompt != "Merge using approved fixture tool" else ""
            delta = {"role": "assistant", "content": result or summary or "No tracker preview."}
            finish = "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        meta = {"id": "chatcmpl-tracker", "object": "chat.completion.chunk", "created": 1, "model": data["model"]}
        for payload in ({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                        {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                        {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130}}):
            self.wfile.write(("data: " + json.dumps({**meta, **payload}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def run(binary, tracker):
    root = tracker.root
    for name in ("home", "config/opencode", "data", "cache", "state"):
        (root / name).mkdir(parents=True)
    # Simulate the already-authorized merge signal. Tracker reads and scoped
    # body PATCHes go through the disposable fixture transport.
    gh = root / "gh"
    original = gh.read_text()
    preamble = "\nimport sys\nif sys.argv[1:] == ['pr', 'merge', '12']:\n    print('Fixture merge completed')\n    sys.exit(0)\n"
    shebang, script = original.split("\n", 1)
    gh.write_text(shebang + preamble + script)
    tracker.data["issues"][0][0]["body"] = (
        "Related to #19\n- [ ] Fixture capability\n")
    first = tracker.merge(11)
    tracker.data["prs"][0].append({"number": 15, "merged_at": None, "draft": True})
    tracker.sync()

    def assert_automatic_evidence(name):
        report = tracker.read(name)
        issue, = report["open_issues"]
        coverage = issue["criterion_coverage"]
        rows = {(row["description"], row["status"]) for row in coverage["criteria"]}
        assert ("Fixture capability", "unreviewed") in rows, coverage
        assert coverage["unreviewed"] == 1 and coverage["verified"] == 0, coverage
        assert issue["indirect_evidence"]["referenced_issues"] == [
            {"number": 19, "state": "closed"}], issue["indirect_evidence"]
        assert report["indirect_evidence"]["issues"] == [91], report["indirect_evidence"]
        assert report["criterion_coverage"]["unreviewed"] == 1, report["criterion_coverage"]
        assert report["roadmap"]["inspect_indirect_evidence"] == [91]
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as provider:
        provider.observed = []
        provider.merged = False
        provider.tracker = tracker
        Thread(target=provider.serve_forever, daemon=True).start()
        try:
            with proxy(root / "proxy", f"http://127.0.0.1:{provider.server_port}/v1", "fixture-only") as (endpoint, key):
                config = json.loads((HERE / "opencode.json").read_text())
                shipped = next(row for row in config["plugins"] if row["package"] == "./plugins/tracker-reconciliation")
                config["plugins"] = [{"package": str(HERE / shipped["package"])}]
                config["instructions"] = []
                config["model"] = "local-gateway/light"
                models = config["providers"]["local-gateway"]["models"]
                models["light"] = models["work"]
                config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
                config["providers"]["local-gateway"]["settings"] = {"baseURL": endpoint, "apiKey": key}
                target = root / "config/opencode/opencode.json"
                target.write_text(json.dumps(config))
                env = {name: tracker.env[name] for name in ("PATH", "FIXTURE_DATA", "FIXTURE_GIT", "FIXTURE_REMOTE")}
                env.update(HOME=str(root / "home"), OPENCODE_CONFIG=str(target),
                           OPENCODE_DISABLE_FREE_MODELS="1", OPENCODE_DISABLE_MODELS_FETCH="1",
                           OPENCODE_TRACKER_REPO=REPO, OPENCODE_TRACKER_PROJECT=str(tracker.remote),
                           OPENCODE_TRACKER_STATE_DIR=str(tracker.state))
                env.update({f"XDG_{name.upper()}_HOME": str(root / name) for name in ("config", "data", "cache", "state")})

                def turn(prompt, *expected, opted_in=True):
                    settings = env if opted_in else {k: v for k, v in env.items() if not k.startswith("OPENCODE_TRACKER_")}
                    result = subprocess.run([binary, "run", "--standalone", prompt], cwd=tracker.remote,
                                            env=settings, text=True, capture_output=True, timeout=45)
                    assert result.returncode == 0, result.stderr
                    for marker in expected:
                        assert marker in result.stdout, (marker, result.stdout, result.stderr)
                    return result.stdout

                turn("Without opt-in", "No tracker preview.", opted_in=False)
                assert not tracker.output.exists()
                turn("Before work", f"New merge previews: PR #11 at {first}", "criterion evidence is not verified",
                     "Tracker overlap leads: #91.", "Tracker indirect evidence leads: #91.",
                     "Tracker criterion coverage: 0 verified, 0 unfinished, 1 unreviewed, 0 ambiguous.",
                     "Tracker criterion coverage by issue: #91: 0 verified, 0 unfinished, 1 unreviewed, 0 ambiguous.")
                assert_automatic_evidence("pr-11.json")
                saved = tracker.output / "pr-11.json"
                identity = saved.stat().st_ino, saved.read_bytes()
                turn("Preview overlapping title", "Proposed-title overlap leads: #19, #91")
                turn("Request tracker write", "Tracker writes denied")
                assert not (tracker.output / "pr-15.json").exists()

                turn("Merge using approved fixture tool", "New merge previews: PR #12 at ",
                     "Tracker indirect evidence leads: #91.",
                     "Tracker criterion coverage: 0 verified, 0 unfinished, 1 unreviewed, 0 ambiguous.")
                assert tracker.read("pr-12.json")["main_sha"] == tracker.data["main"]
                assert_automatic_evidence("pr-12.json")
                assert any(prompt == "Merge using approved fixture tool" and "PR #12 at " not in summary
                           for prompt, summary, _ in provider.observed)
                turn("Replay before work", "New merge previews: none.", "Previously saved merge previews: PR #11 at ")
                assert identity == (saved.stat().st_ino, saved.read_bytes())

                third = tracker.merge(13)
                tracker.data["fail_on_timeline"] = True
                tracker.sync()
                turn("Tracker outage", "Tracker catch-up unavailable; do not treat this as clearance")
                assert not (tracker.output / "pr-13.json").exists()
                del tracker.data["fail_on_timeline"]
                tracker.sync()
                turn("Recover before work", f"New merge previews: PR #13 at {third}",
                     "Tracker indirect evidence leads: #91.",
                     "Tracker criterion coverage: 0 verified, 0 unfinished, 1 unreviewed, 0 ambiguous.")
                assert tracker.read("pr-13.json")["roadmap"]["ready_for_authorized_close"] == []
                assert_automatic_evidence("pr-13.json")

                tracker.prepare_reconciliation(14)
                turn("Read-only with a plan", "criterion evidence is not verified",
                     "Tracker overlap leads: #19, #91.")
                assert "patches" not in json.loads(tracker.fixture.read_text())
                report14 = tracker.read("pr-14.json")
                issue14 = next(row for row in report14["open_issues"] if row["number"] == 91)
                coverage14 = issue14["criterion_coverage"]
                assert [(row["description"], row["status"]) for row in coverage14["criteria"]] == [
                    ("Delivered", "unreviewed"), ("Still pending", "unreviewed")]
                assert issue14["indirect_evidence"]["unresolved_references"] == [42]
                env["OPENCODE_TRACKER_RECONCILE"] = "1"
                tracker.data["deny_issue"] = 19
                tracker.sync()
                turn("Roadmap write denied", "Automatic reconciliation did not finish")
                tracker.data = json.loads(tracker.fixture.read_text())
                assert [row[0] for row in tracker.data["patches"]] == [91]
                turn("Preview after a partial update", "Verified reconciliation preview for PR #14",
                     "No writes in this preview")
                assert tracker.data == json.loads(tracker.fixture.read_text())
                assert tracker.read("status.json")["tracker_writes"] is False
                del tracker.data["deny_issue"]
                tracker.sync()
                turn("Recover verified updates", "Verified reconciliation applied for PR #14",
                     "#91: 1 verified, 1 unfinished")
                tracker.data = json.loads(tracker.fixture.read_text())
                assert [row[0] for row in tracker.data["patches"]] == [91, 19]
                assert "- [ ] Still pending" in tracker.data["issues"][0][0]["body"]
                turn("Replay verified updates", "Verified reconciliation already recorded for PR #14")
                turn("Request tracker write", "Tracker writes denied")
                assert tracker.data == json.loads(tracker.fixture.read_text())

                (tracker.remote / "second_impl.py").write_text("# second implementation\n")
                (tracker.remote / "second_test.py").write_text("# second tests\n")
                tracker.git("add", "second_impl.py", "second_test.py")
                follow_up = tracker.merge(16)
                impl = tracker.git("rev-parse", "HEAD:implementation.py")
                tests = tracker.git("rev-parse", "HEAD:test_implementation.py")
                second_impl = tracker.git("rev-parse", "HEAD:second_impl.py")
                second_tests = tracker.git("rev-parse", "HEAD:second_test.py")
                plan, path = tracker.write_current_reconciliation_plan(
                    16, follow_up,
                    [dict(id="delivered", description="Delivered", status="met",
                          note="Fixture delivery reverified on the new tip",
                          implementation={"implementation.py": impl},
                          tests={"test_implementation.py": tests}, checks=[124]),
                     dict(id="pending", description="Still pending", status="met",
                          note="Fixture follow-up implementation and test",
                          implementation={"second_impl.py": second_impl},
                          tests={"second_test.py": second_tests}, checks=[124])],
                    {"91": {"pending": 3}}, issue=91, related_prs=[14, 16],
                    duplicate_candidates=[19], check_id=124)
                path.unlink()
                evidence = tracker.output / f"evidence-{follow_up}.json"
                evidence.write_text(json.dumps(plan["review"]))
                evidence.chmod(0o600)
                tracker.data["deny_issue"] = 19
                tracker.sync()
                turn("Apply follow-up merge with denied roadmap", "Automatic reconciliation did not finish")
                tracker.data = json.loads(tracker.fixture.read_text())
                assert [row[0] for row in tracker.data["patches"]] == [91, 19, 91]
                assert tracker.read("reconciled-" + follow_up + ".json")["complete"] is False
                turn("Preview after a partial update", "Verified reconciliation preview for PR #16",
                     "No writes in this preview", "#91: 2 verified, 0 unfinished")
                assert [row[0] for row in json.loads(tracker.fixture.read_text())["patches"]] == [91, 19, 91]
                del tracker.data["deny_issue"]
                tracker.sync()
                turn("Recover follow-up updates", "Verified reconciliation applied for PR #16",
                     "#91: 2 verified, 0 unfinished")
                tracker.data = json.loads(tracker.fixture.read_text())
                assert [row[0] for row in tracker.data["patches"]] == [91, 19, 91, 19]
                assert tracker.data["issues"][0][0]["body"] == (
                    "## Acceptance criteria\r\n- [x] Delivered\r\n- [x] Still pending\r\n\r\nDepends on #42\r\n")
                roadmap = tracker.data["issues"][1][0]["body"]
                assert "PR #16 at " in roadmap
                assert "- #91: 2 verified; 0 unfinished; overlap leads: #19." in roadmap
                turn("Replay follow-up updates", "Verified reconciliation already recorded for PR #16")
                assert tracker.data == json.loads(tracker.fixture.read_text())

                (tracker.remote / "third_impl.py").write_text("# third implementation\n")
                (tracker.remote / "third_test.py").write_text("# third tests\n")
                tracker.git("add", "third_impl.py", "third_test.py")
                stale = tracker.merge(17)
                third_impl = tracker.git("rev-parse", "HEAD:third_impl.py")
                third_tests = tracker.git("rev-parse", "HEAD:third_test.py")
                tracker.write_current_reconciliation_plan(
                    17, stale,
                    [dict(id="delivered", description="Delivered", status="met",
                          note="Fixture delivery reverified",
                          implementation={"implementation.py": impl},
                          tests={"test_implementation.py": tests}, checks=[125]),
                     dict(id="pending", description="Still pending", status="met",
                          note="Fixture follow-up after reopen",
                          implementation={"third_impl.py": third_impl},
                          tests={"third_test.py": third_tests}, checks=[125])],
                    {"91": {"pending": 3}}, issue=91, related_prs=[17],
                    duplicate_candidates=[19], check_id=125)
                tracker.data["issues"][0][0]["state"] = "closed"
                tracker.sync()
                tracker.data["issues"][0][0]["state"] = "open"
                tracker.data["issues"][0][0]["updated_at"] = "2026-12-26T00:00:00Z"
                tracker.sync()
                reopened = json.loads(tracker.fixture.read_text())
                turn("Stale reopened merge", "Automatic reconciliation did not finish")
                assert json.loads(tracker.fixture.read_text()) == reopened
        finally:
            provider.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    args = parser.parse_args()
    tracker = ReviewAfterMergeTest()
    try:
        tracker.setUp()
        run(args.binary.resolve(), tracker)
    finally:
        tracker.doCleanups()
