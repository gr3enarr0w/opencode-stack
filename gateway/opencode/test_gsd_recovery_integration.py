"""Exercise GSD recovery through a real OpenCode CLI and isolated fixtures.

The fixture provider only talks to the loopback LiteLLM proxy created by
``gateway_session``. Every HOME/XDG/config path is disposable, project files
are local fixtures, and the personal-profile Forge publisher is a callback that
returns a synthetic PR URL without any network call.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from test_cli_ux import KEY, Provider, gateway_session, user_text  # noqa: E402
import approvals  # noqa: E402
import gsd_recovery  # noqa: E402


OBSERVED = []


def _tool_schemas(data):
    result = {}
    for tool in data.get("tools") or []:
        function = tool.get("function") or {}
        if isinstance(function.get("name"), str):
            result[function["name"]] = function
    return result


def _path_key(function):
    properties = ((function.get("parameters") or {}).get("properties") or {})
    if "filePath" in properties:
        return "filePath"
    if "path" in properties:
        return "path"
    return "filePath"


class RecoveryProvider(Provider):
    """Scripted loopback provider for quick fixes, failing tests and repairs."""

    def stream(self, model, delta, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part, reason in ((delta, None), ({}, finish)):
            chunk = {
                "id": "chatcmpl-gsd-recovery",
                "object": "chat.completion.chunk",
                "model": model,
                "created": 1,
                "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def tool_call(self, model, name, args):
        delta = {
            "role": "assistant",
            "tool_calls": [{
                "index": 0,
                "id": "call_gsd_fixture",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }],
        }
        return self.stream(model, delta, "tool_calls")

    def do_POST(self):
        if self.path == "/v1/systemone":
            return super().do_POST()
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer " + KEY
            or data.get("model") not in ("fixture-light", "fixture-deep")
        ):
            return self.send_error(403)
        messages = data.get("messages") or []
        users = [
            (index, user_text(row.get("content")).strip())
            for index, row in enumerate(messages) if row.get("role") == "user"
        ]
        if not users:
            return self.stream(data["model"], {"role": "assistant", "content": "Fixture title"}, "stop")
        user_index, prompt = users[-1]
        tools = _tool_schemas(data)
        outputs = [
            row for row in messages[user_index + 1:]
            if row.get("role") == "tool"
        ]
        OBSERVED.append((prompt, sorted(tools), len(outputs)))
        model = data["model"]
        if prompt in ("Apply quick fix", "Apply personal quick fix"):
            if not outputs and "write" in tools:
                content = "fixed by opencode\n" if prompt == "Apply quick fix" else "personal fix\n"
                key = _path_key(tools["write"])
                return self.tool_call(model, "write", {key: "src/app.py", "content": content})
            marker = "QUICK-FIX-APPLIED" if prompt == "Apply quick fix" else "PERSONAL-FIX-APPLIED"
            return self.stream(model, {"role": "assistant", "content": marker}, "stop")
        if prompt == "Implement beta":
            if not outputs and "write" in tools:
                key = _path_key(tools["write"])
                return self.tool_call(model, "write", {key: "src/beta.py", "content": "beta done\n"})
            return self.stream(model, {"role": "assistant", "content": "BETA-APPLIED"}, "stop")
        if prompt == "Run failing regression":
            if not outputs:
                shell = "shell" if "shell" in tools else "bash" if "bash" in tools else None
                if shell is None:
                    return self.send_error(409)
                properties = ((tools[shell].get("parameters") or {}).get("properties") or {})
                command_key = "command" if "command" in properties else "cmd"
                args = {command_key: f"{sys.executable} -I -B tests/check.py"}
                if "description" in properties:
                    args["description"] = "Run isolated fixture regression"
                return self.tool_call(model, shell, args)
            return self.stream(model, {"role": "assistant", "content": "REGRESSION-FAILED"}, "stop")
        if prompt == "Repair regression":
            if not outputs and "write" in tools:
                key = _path_key(tools["write"])
                return self.tool_call(model, "write", {key: "src/alpha.py", "content": "good value\n"})
            return self.stream(model, {"role": "assistant", "content": "REPAIR-APPLIED"}, "stop")
        return self.stream(model, {"role": "assistant", "content": "Fixture title"}, "stop")


def quick_plan():
    return {
        "requirements": [{"id": "R1", "text": "quick fix is verified"}],
        "phases": [{
            "id": "phase-1",
            "tasks": [{
                "id": "fix",
                "objective": "fix the app value",
                "requirements": ["R1"],
                "reads": [],
                "writes": ["src/app.py"],
                "checks": ["regression passes"],
            }],
        }],
    }


def multi_plan():
    return {
        "requirements": [
            {"id": "R1", "text": "implement both isolated pieces"},
            {"id": "R2", "text": "verify the combined delivery"},
        ],
        "phases": [
            {
                "id": "phase-1",
                "tasks": [
                    {
                        "id": "alpha",
                        "objective": "repair the failing alpha value",
                        "requirements": ["R1"],
                        "reads": ["src/input.txt"],
                        "writes": ["src/alpha.py"],
                        "checks": ["alpha regression"],
                    },
                    {
                        "id": "beta",
                        "objective": "implement the beta output",
                        "requirements": ["R1"],
                        "reads": ["src/input.txt"],
                        "writes": ["src/beta.py"],
                        "checks": ["beta regression"],
                    },
                ],
            },
            {
                "id": "phase-2",
                "tasks": [{
                    "id": "join",
                    "objective": "review the combined result",
                    "requirements": ["R2"],
                    "reads": ["src/alpha.py", "src/beta.py"],
                    "writes": [],
                    "depends_on": ["alpha", "beta"],
                    "checks": ["combined regression"],
                }],
            },
        ],
    }


def write_project(project: Path, *, personal=False):
    (project / "src").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "src/input.txt").write_text("input\n")
    (project / "src/app.py").write_text("old personal\n" if personal else "old\n")
    (project / "src/alpha.py").write_text("bad value\n")
    (project / "src/beta.py").write_text("beta\n")
    (project / "notes.txt").write_text("unrelated user note\n")
    (project / "tests/check.py").write_text(
        "from pathlib import Path\n"
        "value = Path('src/alpha.py').read_text().strip()\n"
        "if value != 'good value':\n"
        "    print('FAILED')\n"
        "    raise SystemExit(1)\n"
        "print('PASSED')\n"
    )


def run(binary):
    OBSERVED.clear()
    with tempfile.TemporaryDirectory(prefix="opencode-gsd-recovery-") as tmp:
        root = Path(tmp)
        for name in ("home", "config/opencode", "data", "cache", "state"):
            (root / name).mkdir(parents=True)
        work_project = root / "work-project"
        personal_project = root / "personal-project"
        write_project(work_project)
        write_project(personal_project, personal=True)
        state_dir = root / "recovery-state"
        state_dir.mkdir(mode=0o700)

        def config_for(endpoint):
            config = json.loads((HERE / "opencode.json").read_text())
            config["plugins"] = []
            config["instructions"] = []
            config["model"] = "local-gateway/light"
            provider = config["providers"]["local-gateway"]
            provider["models"]["light"] = provider["models"]["work"]
            provider["settings"] = {
                "baseURL": endpoint,
                "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
            }
            config["permissions"] = [{"action": "*", "resource": "*", "effect": "allow"}]
            return config

        with gateway_session(RecoveryProvider) as gateway:
            config_path = root / "config/opencode/opencode.json"
            config_path.write_text(json.dumps(config_for(gateway["OPENCODE_FIXTURE_GATEWAY"])))
            env = {
                "PATH": os.environ["PATH"],
                "HOME": str(root / "home"),
                "OPENCODE_CONFIG": str(config_path),
                "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
                "OPENCODE_DISABLE_FREE_MODELS": "1",
                "OPENCODE_DISABLE_MODELS_FETCH": "1",
            }
            for name in ("config", "data", "cache", "state"):
                env[f"XDG_{name.upper()}_HOME"] = str(root / name)

            def opencode(project, prompt, marker):
                result = subprocess.run(
                    [str(binary), "run", "--standalone", prompt],
                    cwd=project, env=env, text=True, capture_output=True,
                    timeout=60, stdin=subprocess.DEVNULL,
                )
                assert result.returncode == 0, (prompt, result.stderr, result.stdout)
                assert marker in result.stdout + result.stderr, (
                    prompt, marker, result.stdout[-1000:], result.stderr[-1000:],
                )
                return result.stdout

            # 1. Work profile quick fix through real OpenCode, persisted and
            #    reopened, with an unrelated edit preserved.
            work = gsd_recovery.open_project_store(
                state_dir, work_project, profile="work"
            )
            quick = work.create_delivery(
                quick_plan(), ["src/app.py"], owner="operator", authorized=True,
                branch="feature/work-quick", head="111111111111",
                requires_review=False,
            )
            quick_id = quick["delivery_id"]
            token = work.claim_task(quick_id, "fix", owner="operator", authorized=True)
            opencode(work_project, "Apply quick fix", "QUICK-FIX-APPLIED")
            assert (work_project / "src/app.py").read_text() == "fixed by opencode\n"
            work.complete_task(
                quick_id, "fix", token,
                {"status": "completed", "checks": {"regression passes": "passed"}},
                owner="operator", authorized=True,
            )
            assert work.accept_task(
                quick_id, "fix", owner="operator", authorized=True
            ).accepted
            report = work.revalidate(
                quick_id, owner="operator", authorized=True,
                branch="feature/work-quick", head="111111111111",
            )
            assert report.changed_files == () and report.invalidated == (), report
            assert report.preserved == ("fix",), report
            assert (work_project / "notes.txt").read_text() == "unrelated user note\n"
            handoff = work.prepare_handoff(
                quick_id, title="Work quick fix", owner="operator", authorized=True,
                risks=["Work profile has no Forge connection"],
                links=["https://github.com/gr3enarr0w/opencode-stack/issues/455"],
            )
            assert "#91 tracker reconciliation required after merge" in handoff["body"]
            pushed = []
            offline = work.publish_handoff(
                quick_id, owner="operator", authorized=True,
                broker=approvals.ApprovalBroker(approvals.Containment(str(work_project))),
                session_id="work-session", request_id="work-publish",
                forge=lambda payload: pushed.append(payload),
                remote="acme/work",
            )
            assert offline.status == "blocked"
            assert offline.reason == "forge-disabled-in-work-profile"
            assert pushed == []
            reopened = gsd_recovery.open_project_store(
                state_dir, work_project, profile="work"
            )
            assert reopened.delivery_acceptance(
                quick_id, owner="operator", authorized=True
            ).accepted

            # 2. Multi-phase delivery with a real failing test, one repair, a
            #    store restart between failure and repair, and dependency gating.
            multi = reopened.create_delivery(
                multi_plan(), ["src/input.txt", "src/alpha.py", "src/beta.py"],
                owner="operator", authorized=True, branch="feature/work-multi",
                head="222222222222", requires_review=True,
            )
            multi_id = multi["delivery_id"]
            assert reopened.ready_tasks(
                multi_id, owner="operator", authorized=True
            ) == ("alpha", "beta")
            alpha_token = reopened.claim_task(
                multi_id, "alpha", owner="operator", authorized=True
            )
            opencode(work_project, "Run failing regression", "REGRESSION-FAILED")
            assert (work_project / "src/alpha.py").read_text() == "bad value\n"
            failed_check = subprocess.run(
                [sys.executable, "-I", "-B", "tests/check.py"],
                cwd=work_project, text=True, capture_output=True, timeout=20,
            )
            assert failed_check.returncode != 0 and "FAILED" in failed_check.stdout
            reopened.complete_task(
                multi_id, "alpha", alpha_token,
                {
                    "status": "failed",
                    "checks": {"alpha regression": "failed"},
                    "failed_checks": ["alpha regression"],
                },
                owner="operator", authorized=True,
            )
            assert not reopened.accept_task(
                multi_id, "alpha", owner="operator", authorized=True
            ).accepted
            repaired = reopened.repair_task(
                multi_id, "alpha", owner="operator", authorized=True
            )
            alpha = next(row for row in repaired["tasks"] if row["id"] == "alpha")
            assert alpha["task"]["repair_attempt"] == 1 and alpha["status"] == "pending"
            # Simulate closing the TUI before the targeted repair runs.
            reopened = gsd_recovery.open_project_store(
                state_dir, work_project, profile="work"
            )
            alpha_status = gsd_recovery.resumable_handoff_status(
                reopened, multi_id, owner="operator", authorized=True
            )
            assert alpha_status["read_only"] is True
            assert alpha_status["dispatch_tasks"] == ("alpha", "beta"), alpha_status
            assert alpha_status["recovering_tasks"] == (), alpha_status
            alpha_token = reopened.claim_task(
                multi_id, "alpha", owner="operator", authorized=True
            )
            observed_before_status = tuple(OBSERVED)
            active_status = gsd_recovery.resumable_handoff_status(
                reopened, multi_id, owner="operator", authorized=True
            )
            assert active_status["read_only"] is True
            assert active_status["dispatch_tasks"] == ("beta",), active_status
            assert active_status["recovering_tasks"] == ("alpha",), active_status
            assert active_status["next_action"] == "recover-task", active_status
            active_tasks = {row["id"]: row for row in active_status["tasks"]}
            assert active_tasks["alpha"]["dispatchable"] is False, active_status
            assert active_tasks["beta"]["status"] == "pending", active_status

            # Polling reports eligibility without claiming work or calling the provider.
            repeated_status = gsd_recovery.resumable_handoff_status(
                reopened, multi_id, owner="operator", authorized=True
            )
            assert repeated_status == active_status, repeated_status
            assert tuple(OBSERVED) == observed_before_status
            opencode(work_project, "Repair regression", "REPAIR-APPLIED")
            assert (work_project / "src/alpha.py").read_text() == "good value\n"
            passed_check = subprocess.run(
                [sys.executable, "-I", "-B", "tests/check.py"],
                cwd=work_project, text=True, capture_output=True, timeout=20,
            )
            assert passed_check.returncode == 0 and "PASSED" in passed_check.stdout
            reopened.complete_task(
                multi_id, "alpha", alpha_token,
                {"status": "completed", "checks": {"alpha regression": "passed"}},
                owner="operator", authorized=True,
            )
            assert reopened.accept_task(
                multi_id, "alpha", owner="operator", authorized=True
            ).accepted

            beta_token = reopened.claim_task(
                multi_id, "beta", owner="operator", authorized=True
            )
            opencode(work_project, "Implement beta", "BETA-APPLIED")
            assert (work_project / "src/beta.py").read_text() == "beta done\n"
            reopened.complete_task(
                multi_id, "beta", beta_token,
                {"status": "completed", "checks": {"beta regression": "passed"}},
                owner="operator", authorized=True,
            )
            assert reopened.accept_task(
                multi_id, "beta", owner="operator", authorized=True
            ).accepted
            assert reopened.ready_tasks(
                multi_id, owner="operator", authorized=True
            ) == ("join",)
            join_token = reopened.claim_task(
                multi_id, "join", owner="operator", authorized=True
            )
            reopened.complete_task(
                multi_id, "join", join_token,
                {"status": "completed", "checks": {"combined regression": "passed"}},
                owner="operator", authorized=True,
            )
            assert reopened.accept_task(
                multi_id, "join", owner="operator", authorized=True
            ).accepted
            reopened.record_review(
                multi_id, reviewer="independent-reviewer", status="approved",
                owner="operator", authorized=True,
            )
            assert reopened.delivery_acceptance(
                multi_id, owner="operator", authorized=True
            ).accepted
            assert any(prompt == "Run failing regression" for prompt, _, _ in OBSERVED)
            assert any(prompt == "Repair regression" for prompt, _, _ in OBSERVED)

            # 3. Personal profile quick fix with a scoped once approval and
            #    replay-safe synthetic PR publication.
            personal = gsd_recovery.open_project_store(
                state_dir, personal_project, profile="personal"
            )
            personal_delivery = personal.create_delivery(
                quick_plan(), ["src/app.py"], owner="operator", authorized=True,
                branch="feature/personal-quick", head="333333333333",
                requires_review=True,
            )
            personal_id = personal_delivery["delivery_id"]
            token = personal.claim_task(
                personal_id, "fix", owner="operator", authorized=True
            )
            opencode(personal_project, "Apply personal quick fix", "PERSONAL-FIX-APPLIED")
            assert (personal_project / "src/app.py").read_text() == "personal fix\n"
            personal.complete_task(
                personal_id, "fix", token,
                {"status": "completed", "checks": {"regression passes": "passed"}},
                owner="operator", authorized=True,
            )
            assert personal.accept_task(
                personal_id, "fix", owner="operator", authorized=True
            ).accepted
            personal.record_review(
                personal_id, reviewer="independent-reviewer", status="approved",
                owner="operator", authorized=True,
            )
            personal.prepare_handoff(
                personal_id, title="Personal profile quick fix", owner="operator",
                authorized=True, risks=[],
                links=["https://github.com/acme/personal/issues/455"],
            )
            broker = approvals.ApprovalBroker(
                approvals.Containment(str(personal_project))
            )
            published = []
            def publish(payload):
                published.append(payload)
                return {
                    "number": 11,
                    "url": "https://github.com/acme/personal/pull/11",
                }
            waiting = personal.publish_handoff(
                personal_id, owner="operator", authorized=True, broker=broker,
                session_id="personal-session", request_id="personal-publish",
                forge=publish, remote="acme/personal",
            )
            assert waiting.status == "approval_required", waiting
            resolved = broker.resolve(waiting.approval["decision_id"], "allow_once")
            assert resolved.scope == "once"
            result = personal.publish_handoff(
                personal_id, owner="operator", authorized=True, broker=broker,
                session_id="personal-session", request_id="personal-publish",
                forge=publish, remote="acme/personal",
            )
            assert result.status == "published" and result.pr["number"] == 11, result
            replay = personal.publish_handoff(
                personal_id, owner="operator", authorized=True, broker=broker,
                session_id="personal-session", request_id="personal-publish-replay",
                forge=publish, remote="acme/personal",
            )
            assert replay.status == "already_published" and len(published) == 1
            personal = gsd_recovery.open_project_store(
                state_dir, personal_project, profile="personal"
            )
            saved = personal.get_delivery(
                personal_id, owner="operator", authorized=True
            )
            assert saved["publication"]["state"] == "published"
            assert saved["publication"]["pr"]["number"] == 11
            published_status = gsd_recovery.resumable_handoff_status(
                personal, personal_id, owner="operator", authorized=True
            )
            assert published_status["read_only"] is True
            assert published_status["publication_state"] == "published"
            assert published_status["dispatch_tasks"] == ()
            assert published_status["next_action"] == "already-published"
            assert (personal_project / "notes.txt").read_text() == "unrelated user note\n"

            # 4. Interrupted handoff publication is durable across a store
            #    restart and requires reconciliation before replay.
            interrupted = personal.create_delivery(
                quick_plan(), ["src/app.py"], owner="operator", authorized=True,
                branch="feature/personal-interrupted", head="444444444444",
                requires_review=False,
            )
            interrupted_id = interrupted["delivery_id"]
            token = personal.claim_task(
                interrupted_id, "fix", owner="operator", authorized=True
            )
            personal.complete_task(
                interrupted_id, "fix", token,
                {"status": "completed", "checks": {"regression passes": "passed"}},
                owner="operator", authorized=True,
            )
            assert personal.accept_task(
                interrupted_id, "fix", owner="operator", authorized=True
            ).accepted
            personal.prepare_handoff(
                interrupted_id, title="Interrupted personal handoff",
                owner="operator", authorized=True, risks=[],
                links=["https://github.com/acme/personal/issues/455"],
            )
            allowed_broker = approvals.ApprovalBroker(
                approvals.Containment(str(personal_project)),
                [{"action": "shell", "resource": "gh pr create", "effect": "allow"}],
            )
            interrupted_calls = []
            def interrupted_publish(payload):
                interrupted_calls.append(payload)
                raise RuntimeError("simulated interruption after publication")
            try:
                personal.publish_handoff(
                    interrupted_id, owner="operator", authorized=True,
                    broker=allowed_broker, session_id="interrupted-session",
                    request_id="interrupted-publish", forge=interrupted_publish,
                    remote="acme/personal",
                )
                raise AssertionError("expected interrupted publication")
            except RuntimeError:
                pass
            assert len(interrupted_calls) == 1
            personal = gsd_recovery.open_project_store(
                state_dir, personal_project, profile="personal"
            )
            blocked = personal.publish_handoff(
                interrupted_id, owner="operator", authorized=True,
                broker=allowed_broker, session_id="interrupted-session",
                request_id="interrupted-publish", forge=interrupted_publish,
                remote="acme/personal",
            )
            assert blocked.status == "blocked", blocked
            assert blocked.reason == "publication-in-flight-reconcile", blocked
            assert len(interrupted_calls) == 1
            personal.reconcile_effect(
                interrupted_id, "handoff:publish",
                {"number": 12, "url": "https://github.com/acme/personal/pull/12"},
                owner="operator", authorized=True,
            )
            personal = gsd_recovery.open_project_store(
                state_dir, personal_project, profile="personal"
            )
            recovered = personal.publish_handoff(
                interrupted_id, owner="operator", authorized=True,
                broker=allowed_broker, session_id="interrupted-session",
                request_id="interrupted-replay", forge=interrupted_publish,
                remote="acme/personal",
            )
            assert recovered.status == "already_published", recovered
            assert recovered.pr["number"] == 12, recovered
            assert len(interrupted_calls) == 1
            saved_interrupted = personal.get_delivery(
                interrupted_id, owner="operator", authorized=True
            )
            assert saved_interrupted["publication"]["state"] == "published"
            assert saved_interrupted["publication"]["pr"]["number"] == 12
            assert (personal_project / "notes.txt").read_text() == "unrelated user note\n"

        # The temporary gateway credential never enters recovery state files.
        token_bytes = gateway["OPENCODE_FIXTURE_KEY"].encode()
        for database in state_dir.glob("*.sqlite3"):
            assert token_bytes not in database.read_bytes()
        assert OBSERVED, "The real OpenCode binary did not call the fixture provider"
        assert any(
            prompt == "Apply quick fix" and "write" in tools
            for prompt, tools, _ in OBSERVED
        ), OBSERVED
        assert any(
            prompt == "Run failing regression" and ({"shell", "bash"} & set(tools))
            for prompt, tools, _ in OBSERVED
        ), OBSERVED
    print(
        "Verified GSD recovery: real OpenCode quick fix, interrupted multi-phase "
        "failed test/repair/restart, offline work profile, personal publication "
        "replay and interrupted handoff reconciliation",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        default=os.environ.get("OPENCODE_TEST_BINARY") or shutil.which("opencode"),
    )
    args = parser.parse_args()
    if not args.binary or not Path(args.binary).is_file():
        parser.error("Supply --binary /path/to/opencode or set OPENCODE_TEST_BINARY")
    run(Path(args.binary).resolve())


if __name__ == "__main__":
    main()
