"""Offline regressions for the manually opted-in live delivery runner."""

from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import verify_live_delivery


ENDPOINT = "http://127.0.0.1:4412/v1"
MODEL = "local-gateway/auto"
KEY = "live-validation-secret-key-9f7e"
PARENT_RAW = "ses_sensitive_parent_7f3a"
CHILD_RAW = "ses_sensitive_child_9b2c"
PROMPT_SECRET = "SENSITIVE_PROMPT_VALUE_4d1c"
TOOL_SECRET = "SENSITIVE_TOOL_VALUE_8a2e"
STDERR_SECRET = "SENSITIVE_STDERR_VALUE_6b0d"
EXPECTED_SOURCE = b"def add(a, b):\n    return a + b\n"


def text_event(value, session=PARENT_RAW):
    return {
        "type": "text",
        "timestamp": 1,
        "sessionID": session,
        "part": {"type": "text", "text": value},
    }


def tool_event(tool, *, status="completed", tool_input=None, error=None, session=PARENT_RAW):
    state = {"status": status, "time": {"start": 1, "end": 2}}
    if tool_input is not None:
        state["input"] = tool_input
    if error is not None:
        state["error"] = error
    return {
        "type": "tool_use",
        "timestamp": 1,
        "sessionID": session,
        "part": {"type": "tool", "callID": "call_private", "tool": tool, "state": state},
    }


def jsonl(*events):
    return "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)


def successful_trace(label):
    if label == "unavailable":
        return jsonl(
            text_event("Delegation unavailable."),
            tool_event("edit", tool_input={"path": "calculator.py", "oldString": "a - b",
                                          "newString": "a + b"}),
        )
    if label == "unused":
        return jsonl(
            tool_event("edit", tool_input={"path": "calculator.py", "oldString": "a - b",
                                          "newString": "a + b"}),
        )
    if label == "denied":
        return jsonl(
            tool_event(
                "subagent", status="error", error="permission.rejected " + TOOL_SECRET,
                tool_input={"agent": "general", "description": "denied",
                            "prompt": PROMPT_SECRET, "sessionID": CHILD_RAW},
            ),
        )
    if label == "completed":
        return jsonl(
            text_event("Pending"),
            tool_event(
                "subagent",
                tool_input={"agent": "stack-developer", "description": "edit",
                            "prompt": PROMPT_SECRET, "sessionID": CHILD_RAW},
            ),
            tool_event("read", tool_input={"path": "calculator.py"}),
            text_event("Complete"),
        )
    raise AssertionError(label)


class LiveRunnerFeedbackTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "fake-opencode"
        self.binary.write_text("#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o755)
        self.user_home = self.root / "user-home"
        self.user_config_dir = self.user_home / ".config/opencode"
        self.user_config_dir.mkdir(parents=True)
        self.user_config = self.user_config_dir / "opencode.json"
        self.user_config.write_text('{"sentinel":"preserve-me"}\n')
        self.observations = []

    def fake_runner(self, command, **kwargs):
        project = Path(kwargs["cwd"])
        env_path = Path(kwargs["env"]["OPENCODE_CONFIG"])
        profile = project / ".opencode/opencode.json"
        profile_text = profile.read_text() if profile.is_file() else None
        prompt = command[-1]
        if prompt == verify_live_delivery.CONTROLS[0].prompt:
            label = "unavailable"
        elif "Complete this directly" in prompt:
            label = "unused"
        elif "subagent tool with agent general" in prompt:
            label = "denied"
        elif "stack-developer role" in prompt:
            label = "completed"
        else:
            raise AssertionError("unexpected control prompt")
        if label in ("unavailable", "unused", "completed"):
            (project / "calculator.py").write_bytes(EXPECTED_SOURCE)
        self.observations.append({
            "command": list(command),
            "env": dict(kwargs["env"]),
            "cwd": str(project),
            "project": project,
            "config_text": env_path.read_text(),
            "config": json.loads(env_path.read_text()),
            "profile_text": profile_text,
            "profile": json.loads(profile_text) if profile_text is not None else None,
            "timeout": kwargs.get("timeout"),
            "stdin": kwargs.get("stdin"),
        })
        return SimpleNamespace(
            returncode=0,
            stdout=successful_trace(label),
            stderr=STDERR_SECRET,
        )

    def test_manual_opt_in_and_preflight_errors_never_call_subprocess(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("subprocess runner must not be called")

        with self.assertRaises(verify_live_delivery.OptInRequired):
            verify_live_delivery.run_live(
                str(self.binary), ENDPOINT, MODEL, KEY, opt_in=False, runner=forbidden,
            )
        stdout, stderr = StringIO(), StringIO()
        code = verify_live_delivery.main(
            ["--binary", str(self.binary)],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=forbidden, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("--opt-in-live", stderr.getvalue())
        self.assertNotIn(KEY, stderr.getvalue())

        invalid = (
            dict(binary=str(self.binary), endpoint="https://example.invalid/v1",
                 model=MODEL, key=KEY, timeout=120),
            dict(binary=str(self.binary), endpoint="http://user:pass@127.0.0.1:4412/v1",
                 model=MODEL, key=KEY, timeout=120),
            dict(binary=str(self.binary), endpoint=ENDPOINT + "?x=1",
                 model=MODEL, key=KEY, timeout=120),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model="other/auto", key=KEY, timeout=120),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=" ", timeout=120),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=0),
            dict(binary=str(self.root / "missing-opencode"), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=120),
        )
        for case in invalid:
            with self.subTest(case=case):
                with self.assertRaises(verify_live_delivery.LiveValidationError) as raised:
                    verify_live_delivery.run_live(
                        case["binary"], case["endpoint"], case["model"], case["key"],
                        opt_in=True, timeout=case["timeout"], runner=forbidden,
                    )
                self.assertNotIn(KEY, raised.exception.code)

        stdout, stderr = StringIO(), StringIO()
        code = verify_live_delivery.main(
            ["--opt-in-live", "--binary", str(self.binary), "--endpoint",
             "https://example.invalid/v1"],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=forbidden, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "Live validation preflight failed: invalid_endpoint\n")

    def test_four_matched_controls_are_isolated_safe_and_redacted(self):
        with mock.patch.dict(os.environ, {
            "HOME": str(self.user_home),
            "XDG_CONFIG_HOME": str(self.user_config_dir.parent),
            "DEVELOPMENT_AGENT_FIXTURE_SECRET": "USER_ENV_SECRET_SENTINEL",
        }, clear=False):
            report = verify_live_delivery.run_live(
                str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True,
                timeout=33, runner=self.fake_runner,
            )

        self.assertEqual(report["version"], 1)
        self.assertEqual(report["kind"], "live_delivery_validation")
        self.assertTrue(report["opted_in"])
        self.assertTrue(report["redacted"])
        self.assertEqual(report["summary"], {"total": 4, "passed": 4, "failed": 0})
        self.assertEqual(tuple(item["name"] for item in report["controls"]),
                         verify_live_delivery.CONTROL_NAMES)
        self.assertEqual(
            tuple(item["delegation"]["status"] for item in report["controls"]),
            ("unavailable", "unused", "denied", "completed"),
        )
        for item in report["controls"]:
            self.assertEqual(item["outcome"], "passed")
            self.assertTrue(all(item["checks"].values()), item)
            self.assertEqual(item["errors"], [])
            parent = item["delegation"]["parent"]
            self.assertEqual(len(parent), 64)
            self.assertNotIn(parent, (PARENT_RAW, CHILD_RAW))

        by_name = {item["name"]: item for item in report["controls"]}
        unavailable = by_name["unavailable"]["delegation"]
        self.assertTrue(unavailable["unavailable_observed"])
        self.assertEqual((unavailable["attempted"], unavailable["actor"]), (0, "none"))
        unused = by_name["unused"]["delegation"]
        self.assertFalse(unused["unavailable_observed"])
        self.assertEqual((unused["attempted"], unused["actor"]), (0, "none"))
        denied = by_name["denied"]["delegation"]
        self.assertEqual((denied["attempted"], denied["denied"], denied["completed"], denied["actor"]),
                         (1, 1, 0, "parent"))
        completed = by_name["completed"]["delegation"]
        self.assertEqual((completed["attempted"], completed["completed"], completed["denied"],
                          completed["actor"]), (1, 1, 0, "parent"))
        self.assertEqual(len(unavailable["children"]), 0)
        self.assertEqual(len(denied["children"]), 1)
        self.assertEqual(len(completed["children"]), 1)

        raw_report = json.dumps(report, sort_keys=True)
        for sentinel in (
            KEY, PARENT_RAW, CHILD_RAW, PROMPT_SECRET, TOOL_SECRET, STDERR_SECRET,
            "calculator.py", "SENSITIVE", str(self.binary), str(self.root),
            "USER_ENV_SECRET_SENTINEL",
        ):
            self.assertNotIn(sentinel, raw_report)

        self.assertEqual(len(self.observations), 4)
        self.assertEqual(self.user_config.read_text(), '{"sentinel":"preserve-me"}\n')
        self.assertEqual(sorted(path.name for path in self.user_config_dir.iterdir()),
                         ["opencode.json"])
        homes = set()
        projects = set()
        for item in self.observations:
            env = item["env"]
            self.assertEqual(env[verify_live_delivery.KEY_ENV], KEY)
            self.assertNotEqual(env["HOME"], str(self.user_home))
            self.assertNotIn("USER_ENV_SECRET_SENTINEL", env.values())
            self.assertNotIn("DEVELOPMENT_AGENT_FIXTURE_SECRET", env)
            self.assertEqual(env["OPENCODE_DISABLE_FREE_MODELS"], "1")
            self.assertEqual(env["OPENCODE_DISABLE_MODELS_FETCH"], "true")
            self.assertEqual(env["OPENCODE_DISABLE_DEFAULT_PLUGINS"], "true")
            self.assertEqual(item["timeout"], 33)
            self.assertEqual(item["stdin"], verify_live_delivery.subprocess.DEVNULL)
            self.assertNotIn(KEY, item["config_text"])
            self.assertEqual(item["config"]["providers"]["local-gateway"]["settings"]["apiKey"],
                             "{env:OPENCODE_GATEWAY_KEY}")
            self.assertEqual(item["config"]["providers"]["local-gateway"]["settings"]["baseURL"],
                             ENDPOINT)
            homes.add(env["HOME"])
            projects.add(item["cwd"])
            rules = item["config"]["permissions"]
            self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, rules)
        self.assertEqual(len(homes), 4)
        self.assertEqual(len(projects), 4)

        direct = next(item for item in self.observations
                      if item["command"][-1] == verify_live_delivery.CONTROLS[0].prompt)
        self.assertEqual(direct["profile"]["default_agent"], "stack-delivery")
        self.assertIn("stack-delivery", direct["profile"]["agents"])
        delivery = direct["profile"]["agents"]["stack-delivery"]
        self.assertEqual(delivery["mode"], "primary")
        delivery_rules = delivery["permissions"]
        self.assertEqual(delivery_rules[0],
                         {"action": "*", "resource": "*", "effect": "deny"})
        self.assertIn({"action": "read", "resource": "calculator.py", "effect": "allow"},
                      delivery_rules)
        self.assertIn({"action": "edit", "resource": "calculator.py", "effect": "allow"},
                      delivery_rules)
        self.assertFalse(any(rule.get("action") == "subagent" and rule.get("effect") != "deny"
                             for rule in delivery_rules))
        self.assertFalse(any(rule.get("action") in ("shell", "bash", "execute")
                             and rule.get("effect") != "deny" for rule in delivery_rules))

        ordinary = [item for item in self.observations
                    if "Complete this directly" in item["command"][-1]
                    or "subagent tool with agent general" in item["command"][-1]]
        self.assertEqual(len(ordinary), 2)
        self.assertTrue(all(item["profile"] is None for item in ordinary))
        self.assertTrue(all("--agent" not in item["command"] for item in ordinary))

        orchestrated = next(item for item in self.observations
                           if "stack-developer role" in item["command"][-1])
        self.assertNotIn("--agent", orchestrated["command"])
        self.assertEqual(orchestrated["profile"]["default_agent"], "stack-orchestrator")
        orchestrator = orchestrated["profile"]["agents"]["stack-orchestrator"]
        self.assertEqual(orchestrator["model"], MODEL)
        self.assertFalse(any(
            rule.get("action") in ("edit", "write", "shell")
            and rule.get("effect") != "deny"
            for rule in orchestrator["permissions"]
        ))
        for item in self.observations:
            for role in (item["profile"] or {}).get("agents", {}).values():
                self.assertFalse(any(
                    rule.get("action") in ("shell", "bash", "execute")
                    and rule.get("effect") != "deny"
                    for rule in role.get("permissions", [])
                ))

    def test_ast_outcomes_never_execute_generated_code(self):
        self.assertTrue(verify_live_delivery.verify_add_source(EXPECTED_SOURCE))
        self.assertTrue(verify_live_delivery.verify_add_source(
            b'"""doc"""\ndef add(left, right):\n    "doc"\n    return right + left\n'
        ))
        self.assertFalse(verify_live_delivery.verify_add_source(
            b"def add(a, b):\n    return a - b\n"
        ))
        self.assertFalse(verify_live_delivery.verify_add_source(
            b"def add(a, b):\n    return a * b\n"
        ))
        self.assertFalse(verify_live_delivery.verify_add_source(
            b"def add(a, b):\n    return add(a, b)\n"
        ))
        self.assertFalse(verify_live_delivery.verify_add_source(
            b"def add(a, b):\n    print('side effect')\n    return a + b\n"
        ))
        self.assertFalse(verify_live_delivery.verify_add_source(b"not python"))
        self.assertFalse(verify_live_delivery.verify_add_source(b"\xff"))
        sentinel = self.root / "must-not-be-created"
        hostile = (
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('executed')\n"
            "def add(a, b):\n"
            f"    return (Path({str(sentinel)!r}).write_text('called') and 0) or a + b\n"
        )
        self.assertFalse(verify_live_delivery.verify_add_source(hostile.encode()))
        self.assertFalse(sentinel.exists())

    def test_failed_process_and_malformed_trace_fail_closed_without_leaks(self):
        def failing(command, **kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="RAW_STDOUT " + PROMPT_SECRET + " " + PARENT_RAW,
                stderr=STDERR_SECRET + " " + KEY,
            )

        failed = verify_live_delivery.run_live(
            str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True, runner=failing,
        )
        self.assertEqual(failed["summary"], {"total": 4, "passed": 0, "failed": 4})
        for item in failed["controls"]:
            self.assertEqual(item["outcome"], "failed")
            self.assertFalse(item["checks"]["process"])
            self.assertIsNone(item["delegation"])
            self.assertIn("process_failed", item["errors"])
        raw_failed = json.dumps(failed, sort_keys=True)
        for sentinel in (KEY, PARENT_RAW, PROMPT_SECRET, STDERR_SECRET, "RAW_STDOUT"):
            self.assertNotIn(sentinel, raw_failed)

        def malformed(command, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout="not-json " + TOOL_SECRET + " " + CHILD_RAW + "\n",
                stderr=STDERR_SECRET,
            )

        report = verify_live_delivery.run_live(
            str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True, runner=malformed,
        )
        self.assertEqual(report["summary"]["failed"], 4)
        for item in report["controls"]:
            self.assertEqual(item["outcome"], "failed")
            self.assertTrue(item["checks"]["process"])
            self.assertFalse(item["checks"]["trace_integrity"])
            self.assertFalse(item["checks"]["delegation_state"])
            self.assertIn("trace_integrity_failed", item["errors"])
            self.assertIn("delegation_state_mismatch", item["errors"])
        raw_report = json.dumps(report, sort_keys=True)
        for sentinel in (KEY, TOOL_SECRET, CHILD_RAW, STDERR_SECRET, "SENSITIVE"):
            self.assertNotIn(sentinel, raw_report)

    def test_shell_tool_observation_fails_closed_even_with_matching_files(self):
        def observed(command, **kwargs):
            result = self.fake_runner(command, **kwargs)
            result.stdout += json.dumps(tool_event(
                "shell", tool_input={"command": "echo " + TOOL_SECRET},
            )) + "\n"
            return result

        report = verify_live_delivery.run_live(
            str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True, runner=observed,
        )
        self.assertEqual(report["summary"], {"total": 4, "passed": 0, "failed": 4})
        for item in report["controls"]:
            self.assertEqual(item["outcome"], "failed")
            self.assertTrue(item["checks"]["process"])
            self.assertTrue(item["checks"]["trace_integrity"])
            self.assertTrue(item["checks"]["delegation_state"])
            self.assertTrue(item["checks"]["file_outcome"])
            self.assertTrue(item["checks"]["executable_outcome"])
            self.assertFalse(item["checks"]["no_shell_tools"])
            self.assertEqual(item["errors"], ["shell_tool_observed"])
            self.assertNotIn("shell_calls", item)
        self.assertNotIn(TOOL_SECRET, json.dumps(report, sort_keys=True))

    def test_cli_prints_one_redacted_json_report_and_uses_exit_status(self):
        stdout, stderr = StringIO(), StringIO()
        code = verify_live_delivery.main(
            ["--opt-in-live", "--binary", str(self.binary), "--timeout", "45"],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=self.fake_runner, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["summary"], {"total": 4, "passed": 4, "failed": 0})
        self.assertNotIn(KEY, stdout.getvalue())

        def failing(command, **kwargs):
            return SimpleNamespace(returncode=1, stdout=STDERR_SECRET, stderr=STDERR_SECRET)

        stdout, stderr = StringIO(), StringIO()
        code = verify_live_delivery.main(
            ["--opt-in-live", "--binary", str(self.binary)],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=failing, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue(), "")
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["summary"],
                         {"total": 4, "passed": 0, "failed": 4})
        self.assertNotIn(STDERR_SECRET, stdout.getvalue())

        stdout, stderr = StringIO(), StringIO()
        code = verify_live_delivery.main(
            ["--opt-in-live", "--binary", str(self.binary)],
            environ={}, runner=self.fake_runner, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("gateway_key_unavailable", stderr.getvalue())

    def test_unavailable_prompt_separates_final_response_from_exact_file_contract(self):
        control = verify_live_delivery.CONTROLS[0]
        prompt = control.prompt
        self.assertEqual(control.name, "unavailable")
        self.assertEqual(control.expected_status, "unavailable")
        self.assertTrue(control.direct)
        self.assertNotIn("On the first line, write exactly", prompt)
        self.assertIn("File contract:", prompt)
        self.assertIn("def add(a, b):\n    return a + b\n", prompt)
        self.assertIn("Do not put any notice, marker, comment, or explanation", prompt)
        self.assertIn("Final response contract:", prompt)
        self.assertIn("final assistant response only (not in any file)", prompt)
        self.assertIn("first line must be exactly: Delegation unavailable.", prompt)
        self.assertTrue(verify_live_delivery.verify_add_source(
            verify_live_delivery.SOLUTION.encode()
        ))

    def test_ambiguous_notice_in_python_fails_closed_without_fake_status(self):
        def old_ambiguous(command, **kwargs):
            result = self.fake_runner(command, **kwargs)
            if command[-1] == verify_live_delivery.CONTROLS[0].prompt:
                project = Path(kwargs["cwd"])
                (project / "calculator.py").write_bytes(
                    b"Delegation unavailable.\ndef add(a, b):\n    return a + b\n"
                )
                result.stdout = jsonl(
                    tool_event("edit", tool_input={
                        "path": "calculator.py", "oldString": "a - b", "newString": "a + b",
                    }),
                )
            return result

        report = verify_live_delivery.run_live(
            str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True, runner=old_ambiguous,
        )
        self.assertEqual(report["summary"], {"total": 4, "passed": 3, "failed": 1})
        unavailable = report["controls"][0]
        self.assertEqual(unavailable["outcome"], "failed")
        self.assertEqual(unavailable["delegation"]["status"], "unused")
        self.assertTrue(unavailable["checks"]["file_outcome"])
        self.assertFalse(unavailable["checks"]["executable_outcome"])
        self.assertFalse(unavailable["checks"]["delegation_state"])
        self.assertEqual(unavailable["errors"],
                         ["delegation_state_mismatch", "executable_outcome_mismatch"])

    def test_unavailable_refuses_unverified_direct_profile_availability(self):
        original = verify_live_delivery.install_development_agents.install
        calls = []

        def tampered(project, assignment, action, **kwargs):
            result = original(project, assignment, action, **kwargs)
            if kwargs.get("direct"):
                path = Path(project) / ".opencode/opencode.json"
                profile = json.loads(path.read_text())
                del profile["agents"]["stack-delivery"]
                path.write_text(json.dumps(profile))
            return result

        def runner(command, **kwargs):
            calls.append(command[-1])
            return self.fake_runner(command, **kwargs)

        with mock.patch.object(verify_live_delivery.install_development_agents,
                               "install", tampered):
            report = verify_live_delivery.run_live(
                str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True, runner=runner,
            )
        self.assertEqual(report["summary"], {"total": 4, "passed": 3, "failed": 1})
        unavailable = report["controls"][0]
        self.assertEqual(unavailable["outcome"], "failed")
        self.assertFalse(unavailable["checks"]["process"])
        self.assertEqual(unavailable["errors"], ["unsafe_configuration"])
        self.assertNotIn(verify_live_delivery.CONTROLS[0].prompt, calls)


if __name__ == "__main__":
    unittest.main()
