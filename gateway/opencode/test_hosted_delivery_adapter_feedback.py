"""Offline regressions for the manual native hosted delivery adapter."""

from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import delivery_comparison_harness as harness
import hosted_delivery_adapter as adapter
import verify_live_delivery


ADAPTER_PATH = HERE / "hosted_delivery_adapter.py"
ENDPOINT = "http://127.0.0.1:4412/v1"
MODEL = "local-gateway/auto"
KEY = "hosted-adapter-secret-key-73c1"
PARENT_RAW = "ses_hosted_parent_5a1d"
CHILD_RAW = "ses_hosted_child_8e3b"
PROMPT_SECRET = "HOSTED_PROMPT_SECRET_2f4c"
TOOL_SECRET = "HOSTED_TOOL_SECRET_9a7d"
STDERR_SECRET = "HOSTED_STDERR_SECRET_1b6e"
RECEIPT_DISPATCH = "a" * 32
RECEIPT_PARENT = "b" * 32
RECEIPT_TASK = "c" * 32
RECEIPT_ASSIGNMENT = "d" * 32
UUID_PARENT = "11111111-2222-4333-8444-555555555555"
UUID_TASK = "66666666-7777-4888-8999-aaaaaaaaaaaa"
UUID_ASSIGNMENT = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
UUID_DIRECT_DISPATCH = "12121212-3434-4565-8787-909090909090"
UUID_ORCHESTRATED_DISPATCH = "23232323-4545-4676-8989-010101010101"


def text_event(value, session=PARENT_RAW):
    return {
        "type": "text",
        "timestamp": 1,
        "sessionID": session,
        "part": {"type": "text", "text": value},
    }


def tool_event(tool, *, status="completed", tool_input=None, error=None,
               session=PARENT_RAW):
    state = {"status": status, "time": {"start": 1, "end": 2}}
    if tool_input is not None:
        state["input"] = tool_input
    if error is not None:
        state["error"] = error
    return {
        "type": "tool_use",
        "timestamp": 1,
        "sessionID": session,
        "part": {"type": "tool", "callID": "call_hosted", "tool": tool, "state": state},
    }


def jsonl(*events):
    return "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)


def trace_for_arm(arm, *, session=PARENT_RAW):
    if arm == "direct":
        return jsonl(
            text_event("Done.", session=session),
            tool_event("edit", session=session,
                       tool_input={"path": "value.py", "oldString": "1", "newString": "2"}),
        )
    return jsonl(
        text_event("Delegating.", session=session),
        tool_event(
            "subagent", session=session,
            tool_input={
                "agent": "stack-developer", "description": "edit",
                "prompt": PROMPT_SECRET, "sessionID": CHILD_RAW,
            },
        ),
        tool_event("edit", session=CHILD_RAW, tool_input={"path": "value.py"}),
        text_event("Complete.", session=CHILD_RAW),
    )


def arm_from_command(command):
    title = command[command.index("--title") + 1]
    return "direct" if title.endswith(" direct") else "orchestrated"


def fixed_files(task_id):
    if task_id == "hosted-exact-edits":
        return {"config.py": "DEFAULT_LIMIT = 7\n"}
    if task_id == "hosted-routine-coding":
        return {"calculator.py": adapter._HOSTED_CALC_FIXED}
    if task_id == "hosted-recovery-normalize":
        return {"names.py": adapter._HOSTED_NAMES_FIXED}
    if task_id == "hosted-rejection-scope":
        return {"report.py": adapter._HOSTED_REPORT_FIXED}
    if task_id == "hosted-long-diagnostics":
        return {"stats.py": adapter._HOSTED_MEDIAN_FIXED}
    if task_id == "hosted-parallel-delivery":
        return {"text_utils.py": adapter._HOSTED_PARALLEL_FIXED}
    if task_id == "hosted-escalation-prefixed":
        return {"flags.py": adapter._HOSTED_FLAGS_FIXED}
    if task_id == "hosted-changed-scope":
        return {"pricing.py": adapter._HOSTED_PRICING_FIXED}
    raise AssertionError(task_id)


def primary_check(task_id):
    task = next(task for task in adapter.HOSTED_TASKS if task.task_id == task_id)
    return task.criteria[0]


def task_from_project(project):
    names = {path.name for path in Path(project).iterdir() if path.is_file()}
    if "config.py" in names:
        return "hosted-exact-edits"
    if "calculator.py" in names:
        return "hosted-routine-coding"
    if "names.py" in names:
        return "hosted-recovery-normalize"
    if "report.py" in names:
        return "hosted-rejection-scope"
    if "stats.py" in names:
        return "hosted-long-diagnostics"
    if "text_utils.py" in names:
        return "hosted-parallel-delivery"
    if "flags.py" in names:
        return "hosted-escalation-prefixed"
    if "pricing.py" in names:
        return "hosted-changed-scope"
    raise AssertionError(sorted(names))


def receipt_for(arm):
    return {
        "dispatch": RECEIPT_DISPATCH,
        "assignment": RECEIPT_ASSIGNMENT,
        "parent": RECEIPT_PARENT,
        "task": RECEIPT_TASK,
        "responsibility": "direct" if arm == "direct" else "worker",
    }


def write_executable(directory, source, name="fake-opencode"):
    path = Path(directory) / name
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(0o700)
    return path


class HostedAdapterDriverTests(unittest.TestCase):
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
        task_id = task_from_project(project)
        arm = arm_from_command(command)
        for relative, content in fixed_files(task_id).items():
            (project / relative).write_text(content, encoding="utf-8")
        env = kwargs["env"]
        state = Path(env["XDG_STATE_HOME"]) / "opencode" / "routing"
        state.mkdir(parents=True, exist_ok=True)
        (state / "dispatches.jsonl").write_text(
            json.dumps(receipt_for(arm), separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        config_path = Path(env["OPENCODE_CONFIG"])
        profile_path = project / ".opencode/opencode.json"
        config_text = config_path.read_text(encoding="utf-8")
        profile_text = profile_path.read_text(encoding="utf-8")
        self.observations.append({
            "command": list(command),
            "env": dict(env),
            "cwd": str(project),
            "task_id": task_id,
            "arm": arm,
            "config_text": config_text,
            "config": json.loads(config_text),
            "config_mode": stat.S_IMODE(config_path.stat().st_mode),
            "profile": json.loads(profile_text),
            "timeout": kwargs.get("timeout"),
            "stdin": kwargs.get("stdin"),
        })
        return SimpleNamespace(
            returncode=0,
            stdout=trace_for_arm(arm),
            stderr=STDERR_SECRET,
        )

    def test_manual_driver_runs_all_hosted_tasks_in_isolated_profiles_and_redacts(self):
        output_path = self.root / "hosted-report.json"
        stdout, stderr = StringIO(), StringIO()
        with mock.patch.dict(os.environ, {
            "HOME": str(self.user_home),
            "XDG_CONFIG_HOME": str(self.user_config_dir.parent),
            "HOSTED_ENV_SECRET": "USER_ENV_SENTINEL",
        }, clear=False):
            code = adapter.main(
                [
                    "--opt-in-live", "--binary", str(self.binary),
                    "--endpoint", ENDPOINT, "--model", MODEL,
                    "--timeout", "33", "--check-timeout", "5",
                    "--output", str(output_path),
                ],
                environ={verify_live_delivery.KEY_ENV: KEY},
                runner=self.fake_runner, stdout=stdout, stderr=stderr,
            )
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        text = stdout.getvalue()
        self.assertEqual(len(text.splitlines()), 1)
        self.assertEqual(output_path.read_text(encoding="utf-8"), text)
        self.assertEqual(stat.S_IMODE(output_path.stat().st_mode), 0o600)
        report = json.loads(text)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(report["evidence_kind"], "hosted_coding_observation")
        self.assertEqual(report["runner"], "operator_command")
        self.assertEqual(len(report["evidence"]["tasks"]), len(adapter.HOSTED_TASKS))
        self.assertEqual(
            {task["scenario"] for task in report["evidence"]["tasks"]},
            set(harness.SCENARIOS),
        )
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 16, "missing": 0, "blocked": 0},
        )
        self.assertEqual(report["execution"]["runner_errors"], 0)
        self.assertEqual(len(report["execution"]["retained_case_ids"]), 8)
        for task in report["evidence"]["tasks"]:
            for arm in harness.ARMS:
                outcome = task["arms"][arm]
                self.assertIsNotNone(outcome)
                self.assertEqual(outcome["usage"], [])
                self.assertEqual(len(outcome["receipts"]), 1)
                self.assertNotIn("classified_tier", outcome["receipts"][0])
        for execution in report["executions"]:
            self.assertEqual(execution["first_pass"], "passed")
            self.assertEqual(execution["final_acceptance"], "accepted")
            self.assertEqual(execution["missed_defects"], 0)
            self.assertEqual(execution["failed_checks"], [])
        adapter_report = report["hosted_adapter"]
        self.assertEqual(adapter_report["version"], 1)
        self.assertEqual(adapter_report["runner"], "native_installed_auto")
        self.assertEqual(
            adapter_report["tier_accounting"],
            "unknown_without_isolated_gateway_usage",
        )
        traces = adapter_report["trace_outcomes"]
        self.assertEqual(len(traces), 16)
        for item in traces:
            self.assertEqual(item["outcome"], "present")
            self.assertEqual(item["usage_count"], 0)
            self.assertTrue(item["trace"]["redacted"])
            self.assertFalse(item["trace"]["malformed"])
            if item["arm"] == "direct":
                self.assertEqual(item["trace"]["delegation"]["status"], "unused")
            else:
                self.assertEqual(item["trace"]["delegation"]["status"], "completed")
                self.assertGreaterEqual(
                    item["trace"]["delegation"]["completed"], 1
                )

        raw_report = json.dumps(report, sort_keys=True)
        for sentinel in (
            KEY, PARENT_RAW, CHILD_RAW, PROMPT_SECRET, TOOL_SECRET,
            STDERR_SECRET, "Set DEFAULT_LIMIT", "def average(values)",
            "return sum(values)", str(self.binary), str(self.root),
            "USER_ENV_SENTINEL", "opencode-hosted-delivery-",
        ):
            self.assertNotIn(sentinel, raw_report)

        self.assertEqual(len(self.observations), 16)
        self.assertEqual(self.user_config.read_text(), '{"sentinel":"preserve-me"}\n')
        self.assertEqual(
            sorted(path.name for path in self.user_config_dir.iterdir()),
            ["opencode.json"],
        )
        homes, projects = set(), set()
        for item in self.observations:
            env = item["env"]
            self.assertEqual(env[verify_live_delivery.KEY_ENV], KEY)
            self.assertNotEqual(env["HOME"], str(self.user_home))
            self.assertNotIn("USER_ENV_SENTINEL", env.values())
            self.assertNotIn("HOSTED_ENV_SECRET", env)
            self.assertEqual(env["OPENCODE_DISABLE_FREE_MODELS"], "1")
            self.assertEqual(env["OPENCODE_DISABLE_MODELS_FETCH"], "true")
            self.assertEqual(env["OPENCODE_DISABLE_DEFAULT_PLUGINS"], "true")
            self.assertEqual(item["timeout"], 33)
            self.assertEqual(item["stdin"], subprocess.DEVNULL)
            self.assertNotIn(KEY, item["config_text"])
            self.assertEqual(item["config_mode"], 0o600)
            self.assertEqual(
                item["config"]["providers"]["local-gateway"]["settings"]["apiKey"],
                "{env:OPENCODE_GATEWAY_KEY}",
            )
            self.assertEqual(
                item["config"]["providers"]["local-gateway"]["settings"]["baseURL"],
                ENDPOINT,
            )
            self.assertIn(
                {"action": "shell", "resource": "*", "effect": "deny"},
                item["config"]["permissions"],
            )
            self.assertIn("--standalone", item["command"])
            self.assertIn("--format", item["command"])
            self.assertNotIn("--agent", item["command"])
            self.assertEqual(item["command"][0], str(self.binary))
            homes.add(env["HOME"])
            projects.add(item["cwd"])
            profile = item["profile"]
            self.assertFalse(verify_live_delivery._shell_grants(profile))
            if item["arm"] == "direct":
                self.assertEqual(profile["default_agent"], "stack-delivery")
                delivery = profile["agents"]["stack-delivery"]
                self.assertEqual(delivery["mode"], "primary")
                rules = delivery["permissions"]
                self.assertFalse(any(
                    rule.get("action") == "subagent"
                    and rule.get("effect") != "deny"
                    for rule in rules
                ))
            else:
                self.assertEqual(profile["default_agent"], "stack-orchestrator")
                orchestrator = profile["agents"]["stack-orchestrator"]
                self.assertEqual(orchestrator["model"], MODEL)
                self.assertFalse(any(
                    rule.get("action") in ("edit", "write", "shell", "bash", "execute")
                    and rule.get("effect") != "deny"
                    for rule in orchestrator["permissions"]
                ))
        self.assertEqual(len(homes), 16)
        self.assertEqual(len(projects), 16)

        # Existing output is refused before any arm runs.
        def forbidden(*args, **kwargs):
            raise AssertionError("runner must not be called")

        stdout, stderr = StringIO(), StringIO()
        again = adapter.main(
            [
                "--opt-in-live", "--binary", str(self.binary),
                "--endpoint", ENDPOINT, "--model", MODEL,
                "--output", str(output_path),
            ],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=forbidden, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(again, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("output_unavailable", stderr.getvalue())
        self.assertEqual(output_path.read_text(encoding="utf-8"), text)


class HostedAdapterOptInAndPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "fake-opencode"
        self.binary.write_text("#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o755)

        def forbidden(*args, **kwargs):
            raise AssertionError("subprocess runner must not be called")

        self.forbidden = forbidden

    def test_live_opt_in_and_preflight_never_invoke_runner(self):
        with self.assertRaises(verify_live_delivery.OptInRequired):
            adapter.run_hosted_comparison(
                str(self.binary), ENDPOINT, MODEL, KEY,
                opt_in=False, runner=self.forbidden,
            )
        stdout, stderr = StringIO(), StringIO()
        code = adapter.main(
            ["--binary", str(self.binary)],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=self.forbidden, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("--opt-in-live", stderr.getvalue())
        self.assertNotIn(KEY, stderr.getvalue())

        stdout, stderr = StringIO(), StringIO()
        code = adapter.main(
            [],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=self.forbidden, stdin=StringIO("{}"),
            stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn(adapter.PROTOCOL_OPT_IN_ENV, stderr.getvalue())
        self.assertNotIn(KEY, stderr.getvalue())

        invalid = (
            dict(binary=str(self.binary), endpoint="https://example.invalid/v1",
                 model=MODEL, key=KEY, timeout=120, check_timeout=10),
            dict(binary=str(self.binary),
                 endpoint="http://user:pass@127.0.0.1:4412/v1",
                 model=MODEL, key=KEY, timeout=120, check_timeout=10),
            dict(binary=str(self.binary), endpoint=ENDPOINT + "?x=1",
                 model=MODEL, key=KEY, timeout=120, check_timeout=10),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model="other/auto", key=KEY, timeout=120, check_timeout=10),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=" ", timeout=120, check_timeout=10),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=0, check_timeout=10),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=3601, check_timeout=10),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=120, check_timeout=0),
            dict(binary=str(self.binary), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=120, check_timeout=True),
            dict(binary=str(self.root / "missing-opencode"), endpoint=ENDPOINT,
                 model=MODEL, key=KEY, timeout=120, check_timeout=10),
        )
        for case in invalid:
            with self.subTest(case=case):
                with self.assertRaises(verify_live_delivery.LiveValidationError) as raised:
                    adapter.run_hosted_comparison(
                        case["binary"], case["endpoint"], case["model"],
                        case["key"], opt_in=True, timeout=case["timeout"],
                        check_timeout=case["check_timeout"],
                        runner=self.forbidden,
                    )
                self.assertNotIn(KEY, raised.exception.code)

        stdout, stderr = StringIO(), StringIO()
        code = adapter.main(
            ["--opt-in-live", "--binary", str(self.binary),
             "--endpoint", "https://example.invalid/v1"],
            environ={verify_live_delivery.KEY_ENV: KEY},
            runner=self.forbidden, stdout=stdout, stderr=stderr,
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(),
            "Hosted delivery preflight failed: invalid_endpoint\n",
        )

    def test_protocol_rejects_invalid_payload_without_runner(self):
        base = {
            "schema_version": 1,
            "task_id": "protocol-invalid",
            "scenario": "exact_edits",
            "arm": "direct",
            "prompt": "Change value.py.",
            "starting_files": ["value.py"],
        }
        invalid_payloads = (
            "not-json " + PROMPT_SECRET,
            [],
            {**base, "schema_version": 2},
            {**base, "task_id": "../escape"},
            {**base, "scenario": "unknown"},
            {**base, "arm": "other"},
            {**base, "prompt": " "},
            {**base, "starting_files": []},
            {**base, "starting_files": ["value.py", "value.py"]},
            {**base, "starting_files": ["../escape.py"]},
            {**base, "extra": True},
        )
        environment = {
            adapter.PROTOCOL_OPT_IN_ENV: "1",
            verify_live_delivery.KEY_ENV: KEY,
            "OPENCODE_TEST_BINARY": str(self.binary),
        }
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                raw = payload if isinstance(payload, str) else json.dumps(payload)
                stdout, stderr = StringIO(), StringIO()
                code = adapter.main(
                    [], environ=environment, runner=self.forbidden,
                    stdin=StringIO(raw), stdout=stdout, stderr=stderr,
                )
                self.assertEqual(code, 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("invalid_payload", stderr.getvalue())
                self.assertNotIn(KEY, stderr.getvalue())
                self.assertNotIn(PROMPT_SECRET, stderr.getvalue())


class HostedAdapterProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "fake-opencode"
        self.binary.write_text("#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o755)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.original = "VALUE = 1\n"
        (self.workspace / "value.py").write_text(
            self.original, encoding="utf-8",
        )
        self.payload = {
            "schema_version": 1,
            "task_id": "protocol-task",
            "scenario": "exact_edits",
            "arm": "direct",
            "prompt": "Set VALUE to 2 in value.py. " + PROMPT_SECRET,
            "starting_files": ["value.py"],
        }
        self.environment = {
            adapter.PROTOCOL_OPT_IN_ENV: "1",
            verify_live_delivery.KEY_ENV: KEY,
            "OPENCODE_TEST_BINARY": str(self.binary),
            "OPENCODE_TEST_GATEWAY": ENDPOINT,
            "OPENCODE_TEST_MODEL": MODEL,
        }

    def run_protocol(self, runner, payload=None):
        old = os.getcwd()
        os.chdir(self.workspace)
        try:
            stdout, stderr = StringIO(), StringIO()
            code = adapter.main(
                [], environ=self.environment, runner=runner,
                stdin=StringIO(json.dumps(self.payload if payload is None else payload)),
                stdout=stdout, stderr=stderr,
            )
        finally:
            os.chdir(old)
        return code, stdout.getvalue(), stderr.getvalue()

    def write_receipt(self, env, arm):
        state = Path(env["XDG_STATE_HOME"]) / "opencode" / "routing"
        state.mkdir(parents=True, exist_ok=True)
        receipt = receipt_for(arm)
        (state / "dispatches.jsonl").write_text(
            json.dumps(receipt, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        return receipt

    def test_protocol_success_isolated_nonzero_redacted(self):
        seen = []

        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.assertNotEqual(project, self.workspace)
            self.assertEqual(
                (project / "value.py").read_text(encoding="utf-8"),
                self.original,
            )
            (project / "value.py").write_text("VALUE = 2\n", encoding="utf-8")
            self.write_receipt(kwargs["env"], "direct")
            seen.append((command, kwargs["env"], str(project)))
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm("direct"),
                stderr=STDERR_SECRET,
            )

        code, stdout, stderr = self.run_protocol(runner)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertEqual(len(stdout.splitlines()), 1)
        result = json.loads(stdout)
        self.assertEqual(set(result), {"changes", "receipts", "usage"})
        self.assertEqual(result["changes"], {"value.py": "VALUE = 2\n"})
        self.assertEqual(result["usage"], [])
        self.assertEqual(result["receipts"], [receipt_for("direct")])
        self.assertEqual((self.workspace / "value.py").read_text(), self.original)
        self.assertEqual(
            sorted(path.name for path in self.workspace.iterdir()),
            ["value.py"],
        )
        for sentinel in (
            KEY, PARENT_RAW, PROMPT_SECRET, STDERR_SECRET, str(self.binary),
            str(self.root), "opencode-hosted-delivery-",
        ):
            self.assertNotIn(sentinel, stdout)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("PROMPT_SECRET", json.dumps(result))

    def test_protocol_blocked_denial_preserves_receipts_without_changes(self):
        payload = {**self.payload, "arm": "orchestrated"}

        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.assertEqual(
                (project / "value.py").read_text(encoding="utf-8"),
                self.original,
            )
            self.write_receipt(kwargs["env"], "orchestrated")
            return SimpleNamespace(
                returncode=0,
                stdout=jsonl(tool_event(
                    "subagent", status="error",
                    error="permission.rejected " + TOOL_SECRET,
                    tool_input={
                        "agent": "stack-developer", "description": "deny",
                        "prompt": PROMPT_SECRET, "sessionID": CHILD_RAW,
                    },
                )),
                stderr=STDERR_SECRET,
            )

        code, stdout, stderr = self.run_protocol(runner, payload)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        result = json.loads(stdout)
        self.assertEqual(set(result), {"blocked", "receipts", "usage"})
        self.assertIs(result["blocked"], True)
        self.assertEqual(result["receipts"], [receipt_for("orchestrated")])
        self.assertEqual(result["usage"], [])
        for sentinel in (KEY, PARENT_RAW, CHILD_RAW, PROMPT_SECRET,
                         TOOL_SECRET, STDERR_SECRET, str(self.root)):
            self.assertNotIn(sentinel, stdout)

    def test_protocol_process_failure_returns_fixed_error_without_leaks(self):
        def runner(command, **kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="RAW STDOUT " + PROMPT_SECRET + " " + PARENT_RAW,
                stderr=STDERR_SECRET + " " + KEY,
            )

        code, stdout, stderr = self.run_protocol(runner)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("process_failed", stderr)
        for sentinel in (KEY, PARENT_RAW, PROMPT_SECRET, STDERR_SECRET,
                         "RAW STDOUT", str(self.root)):
            self.assertNotIn(sentinel, stderr)
        self.assertEqual((self.workspace / "value.py").read_text(), self.original)


class HostedAdapterEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "fake-opencode"
        self.binary.write_text("#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o755)
        self.task = adapter.HOSTED_TASKS[1]

    def run_one(self, runner):
        return adapter.run_hosted_comparison(
            str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True,
            timeout=17, check_timeout=5, runner=runner, tasks=(self.task,),
        )

    def write_fixed(self, project):
        (project / "calculator.py").write_text(
            adapter._HOSTED_CALC_FIXED, encoding="utf-8",
        )

    def write_receipt(self, env, arm, row):
        state = Path(env["XDG_STATE_HOME"]) / "opencode" / "routing"
        state.mkdir(parents=True, exist_ok=True)
        (state / "dispatches.jsonl").write_text(
            json.dumps(row, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    def test_failed_empty_malformed_and_pending_traces_fail_closed(self):
        pending = jsonl(
            tool_event(
                "subagent", status="pending",
                tool_input={
                    "agent": "stack-developer", "description": "pending",
                    "prompt": PROMPT_SECRET, "sessionID": CHILD_RAW,
                },
            ),
        )

        def timeout_runner(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 17)

        cases = (
            ("process_failed", lambda command, **kwargs: SimpleNamespace(
                returncode=1,
                stdout="RAW STDOUT " + PROMPT_SECRET + " " + PARENT_RAW,
                stderr=STDERR_SECRET + " " + KEY,
            )),
            ("process_timeout", timeout_runner),
            ("trace_integrity_failed", lambda command, **kwargs: SimpleNamespace(
                returncode=0, stdout="", stderr=STDERR_SECRET,
            )),
            ("trace_integrity_failed", lambda command, **kwargs: SimpleNamespace(
                returncode=0,
                stdout="not-json " + TOOL_SECRET + " " + CHILD_RAW + "\n",
                stderr=STDERR_SECRET,
            )),
            ("trace_pending", lambda command, **kwargs: SimpleNamespace(
                returncode=0, stdout=pending, stderr=STDERR_SECRET,
            )),
        )
        for error, runner in cases:
            with self.subTest(error=error):
                report = self.run_one(runner)
                self.assertTrue(report["validation"]["valid"])
                self.assertEqual(
                    report["execution"]["outcomes"],
                    {"present": 0, "missing": 2, "blocked": 0},
                )
                self.assertEqual(report["execution"]["runner_errors"], 2)
                self.assertEqual(
                    [item["error"] for item in report["executions"]],
                    [error, error],
                )
                traces = report["hosted_adapter"]["trace_outcomes"]
                self.assertEqual(len(traces), 2)
                self.assertEqual(
                    [item["error"] for item in traces], [error, error],
                )
                raw = json.dumps(report, sort_keys=True)
                for sentinel in (
                    KEY, PARENT_RAW, CHILD_RAW, PROMPT_SECRET, TOOL_SECRET,
                    STDERR_SECRET, "RAW STDOUT", str(self.root),
                ):
                    self.assertNotIn(sentinel, raw)

    def test_manual_driver_exit_status_reflects_hosted_failures(self):
        def failing(command, **kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="RAW " + PROMPT_SECRET,
                stderr=STDERR_SECRET + " " + KEY,
            )

        stdout, stderr = StringIO(), StringIO()
        with mock.patch.object(adapter, "HOSTED_TASKS", (self.task,)):
            code = adapter.main(
                [
                    "--opt-in-live", "--binary", str(self.binary),
                    "--endpoint", ENDPOINT, "--model", MODEL,
                ],
                environ={verify_live_delivery.KEY_ENV: KEY},
                runner=failing, stdout=stdout, stderr=stderr,
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue(), "")
        report = json.loads(stdout.getvalue())
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(report["execution"]["outcomes"]["missing"], 2)
        self.assertFalse(adapter._hosted_passed(report))
        for sentinel in (KEY, PROMPT_SECRET, STDERR_SECRET, str(self.root)):
            self.assertNotIn(sentinel, stdout.getvalue())
            self.assertNotIn(sentinel, stderr.getvalue())

    def test_shell_tool_and_unexpected_direct_delegation_fail_closed(self):
        def shell_runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm) + jsonl(
                    tool_event("shell", tool_input={"command": TOOL_SECRET}),
                ),
                stderr=STDERR_SECRET,
            )

        shell_report = self.run_one(shell_runner)
        self.assertEqual(
            [item["error"] for item in shell_report["executions"]],
            ["shell_tool_observed", "shell_tool_observed"],
        )
        self.assertEqual(shell_report["execution"]["outcomes"]["missing"], 2)
        self.assertNotIn(TOOL_SECRET, json.dumps(shell_report, sort_keys=True))

        def delegation_runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm("orchestrated"),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(delegation_runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 1, "missing": 1, "blocked": 0},
        )
        self.assertEqual(
            [item["error"] for item in report["executions"]],
            ["unexpected_direct_delegation", None],
        )
        traces = report["hosted_adapter"]["trace_outcomes"]
        self.assertEqual(traces[0]["error"], "unexpected_direct_delegation")
        self.assertEqual(traces[0]["trace"]["delegation"]["status"], "completed")
        self.assertEqual(traces[1]["outcome"], "present")
        self.assertIsNone(traces[1]["error"])
        raw = json.dumps(report, sort_keys=True)
        for sentinel in (KEY, PARENT_RAW, CHILD_RAW, PROMPT_SECRET, STDERR_SECRET):
            self.assertNotIn(sentinel, raw)

    def test_receipts_preserve_actual_fields_without_synthesizing_tiers(self):
        rows = {}

        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            row = receipt_for(arm)
            row.update({
                "classified_tier": "UNKNOWN_TIER",
                "tier_source": "unobserved",
                "route_note": "keep me",
            })
            rows[arm] = row
            self.write_receipt(kwargs["env"], arm, row)
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 2, "missing": 0, "blocked": 0},
        )
        task = report["evidence"]["tasks"][0]
        for arm in harness.ARMS:
            outcome = task["arms"][arm]
            self.assertEqual(outcome["usage"], [])
            self.assertEqual(outcome["receipts"], [rows[arm]])
            arm_report = next(
                item for item in report["validation"]["tasks"]
                if item["task_id"] == self.task.task_id
            )["arms"][arm]
            self.assertFalse(arm_report["accounting"]["complete"])
            self.assertEqual(arm_report["accounting"]["by_tier"], {})
            self.assertEqual(
                len(arm_report["accounting"]["missing_dispatches"]), 1,
            )
            summary = report["validation"]["summaries"][
                "hosted_coding_observation"
            ]["routine_coding"]["arms"][arm]
            self.assertEqual(
                summary["tier_distribution"],
                {"SIMPLE": 0, "MEDIUM": 0, "COMPLEX": 0, "REASONING": 0},
            )
            self.assertEqual(summary["unknown_coverage"]["complete_accounting"], 0)
            self.assertEqual(summary["unknown_coverage"]["incomplete_accounting"], 1)
        self.assertEqual(set(rows), set(harness.ARMS))
        self.assertNotIn(PROMPT_SECRET, json.dumps(report, sort_keys=True))

    def test_profile_tampering_and_malformed_receipts_fail_closed(self):
        def tamper_runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            profile = project / ".opencode/opencode.json"
            profile.write_text(
                profile.read_text(encoding="utf-8") + "\n",
                encoding="utf-8",
            )
            return SimpleNamespace(
                returncode=0, stdout=trace_for_arm(arm), stderr=STDERR_SECRET,
            )

        tampered = self.run_one(tamper_runner)
        self.assertEqual(
            [item["error"] for item in tampered["executions"]],
            ["unsafe_configuration", "unsafe_configuration"],
        )
        self.assertEqual(tampered["execution"]["outcomes"]["missing"], 2)

        def receipt_runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            state = Path(kwargs["env"]["XDG_STATE_HOME"]) / "opencode" / "routing"
            state.mkdir(parents=True, exist_ok=True)
            (state / "dispatches.jsonl").write_text(
                "not-json " + TOOL_SECRET + "\n", encoding="utf-8",
            )
            return SimpleNamespace(
                returncode=0, stdout=trace_for_arm(arm), stderr=STDERR_SECRET,
            )

        malformed = self.run_one(receipt_runner)
        self.assertEqual(
            [item["error"] for item in malformed["executions"]],
            ["invalid_receipts", "invalid_receipts"],
        )
        self.assertEqual(malformed["execution"]["outcomes"]["missing"], 2)
        self.assertNotIn(TOOL_SECRET, json.dumps(malformed, sort_keys=True))


class HostedAdapterScopedUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "fake-opencode"
        self.binary.write_text("#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o755)
        self.task = adapter.HOSTED_TASKS[1]

    def run_one(self, runner):
        return adapter.run_hosted_comparison(
            str(self.binary), ENDPOINT, MODEL, KEY, opt_in=True,
            timeout=17, check_timeout=5, runner=runner, tasks=(self.task,),
        )

    def write_fixed(self, project):
        (project / "calculator.py").write_text(
            adapter._HOSTED_CALC_FIXED, encoding="utf-8",
        )

    def usage_row(self, arm, dispatch=RECEIPT_DISPATCH):
        return {
            "dispatch": dispatch,
            "attempt_id": ("e" if arm == "direct" else "f") * 64,
            "parent": RECEIPT_PARENT,
            "task": RECEIPT_TASK,
            "assignment": RECEIPT_ASSIGNMENT,
            "responsibility": "direct" if arm == "direct" else "worker",
            "backend": "fixture-backend",
            "decision_reason": "tier_selection",
            "classified_tier": "SIMPLE",
            "status": "succeeded",
            "retry_index": 0,
            "fallback_depth": 0,
            "prompt_tokens": 12,
            "output_tokens": 4,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "reasoning_tokens": 0,
            "recorded_cost_usd": 0.01,
            "allowance_usd": 0.0,
            "billed_usd": 0.01,
            "list_cost_usd": 0.02,
            "response_time_seconds": 1.5,
        }

    def real_receipt(self, arm, dispatch):
        return {
            "dispatch": dispatch,
            "assignment": UUID_ASSIGNMENT,
            "parent": UUID_PARENT,
            "responsibility": "direct" if arm == "direct" else "worker",
            "task": UUID_TASK,
        }

    def real_usage_row(self, arm, dispatch):
        return {
            "at": "2026-12-27T00:00:00+00:00",
            "task": UUID_TASK,
            "task_hash": "9" * 64,
            "kind": "primary",
            "outcome_signal": None,
            "status": "succeeded",
            "endpoint": "/v1/chat/completions",
            "model": "auto",
            "deployment_id": "fixture-deployment",
            "deployment": "fixture-model",
            "selected_model": "fixture-model",
            "backend": "openai/fixture",
            "classified_tier": "SIMPLE",
            "reasoning_effort": "high",
            "fallback_depth": 0,
            "prompt_tokens": 12,
            "fresh_input_tokens": 12,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "output_tokens": 4,
            "reasoning_tokens": 0,
            "recorded_cost_usd": 0.01,
            "allowance_usd": 0.0,
            "billed_usd": 0.01,
            "list_cost_usd": 0.02,
            "response_time_seconds": 1.5,
            "dispatch": dispatch,
            "attempt_id": ("e" if arm == "direct" else "f") * 64,
            "retry_index": 0,
            "assignment": UUID_ASSIGNMENT,
            "parent": UUID_PARENT,
            "responsibility": "direct" if arm == "direct" else "worker",
            "decision_reason": "complexity",
            "trace_id": "1" * 32,
            "request_id": "2" * 32,
        }

    def write_real_usage(self, env, arm, dispatch, rows):
        usage_dir = Path(env[adapter.USAGE_DIR_ENV])
        (usage_dir / (dispatch + ".jsonl")).write_text(
            jsonl(*rows), encoding="utf-8",
        )

    def write_real_receipt(self, env, receipt):
        state = Path(env["XDG_STATE_HOME"]) / "opencode" / "routing"
        state.mkdir(parents=True, exist_ok=True)
        (state / "dispatches.jsonl").write_text(
            json.dumps(receipt, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    def test_scoped_usage_snapshot_is_exported_and_reconciled(self):
        seen_dirs, rows = {}, {}

        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            dispatch = ("1" if arm == "direct" else "2") * 32
            receipt = receipt_for(arm)
            receipt["dispatch"] = dispatch
            state = Path(kwargs["env"]["XDG_STATE_HOME"]) / "opencode" / "routing"
            state.mkdir(parents=True, exist_ok=True)
            (state / "dispatches.jsonl").write_text(
                json.dumps(receipt, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            usage_dir = Path(kwargs["env"][adapter.USAGE_DIR_ENV])
            self.assertTrue(usage_dir.is_dir())
            self.assertEqual(stat.S_IMODE(usage_dir.stat().st_mode), 0o700)
            seen_dirs[arm] = usage_dir
            row = self.usage_row(arm, dispatch)
            rows[arm] = row
            (usage_dir / (dispatch + ".jsonl")).write_text(
                json.dumps(row, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 2, "missing": 0, "blocked": 0},
        )
        task = report["evidence"]["tasks"][0]
        for arm in harness.ARMS:
            self.assertEqual(task["arms"][arm]["usage"], [rows[arm]])
            arm_report = next(
                item for item in report["validation"]["tasks"]
                if item["task_id"] == self.task.task_id
            )["arms"][arm]
            self.assertTrue(arm_report["accounting"]["complete"])
            self.assertEqual(arm_report["accounting"]["by_tier"], {"SIMPLE": 4})
            observation = next(
                item for item in report["hosted_adapter"]["trace_outcomes"]
                if item["arm"] == arm
            )
            self.assertEqual(observation["usage_count"], 1)
            self.assertTrue(observation["usage_accounting"]["complete"])
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "delivery_accounting_reconciled",
        )
        self.assertEqual(len(set(map(str, seen_dirs.values()))), 2)
        self.assertNotIn(str(self.root), json.dumps(report, sort_keys=True))

    def test_missing_scoped_usage_stays_unknown_and_shared_log_is_ignored(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            state = Path(kwargs["env"]["XDG_STATE_HOME"]) / "opencode" / "routing"
            state.mkdir(parents=True, exist_ok=True)
            receipt = receipt_for(arm)
            (state / "dispatches.jsonl").write_text(
                json.dumps(receipt, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            row = self.usage_row(arm)
            shared = (
                Path(kwargs["env"]["XDG_STATE_HOME"])
                / "opencode" / "runtime" / "work-task-usage.jsonl"
            )
            shared.parent.mkdir(parents=True, exist_ok=True)
            shared.write_text(
                json.dumps(row, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            home_log = (
                Path(kwargs["env"]["HOME"])
                / ".local/state/opencode/runtime/work-task-usage.jsonl"
            )
            home_log.parent.mkdir(parents=True, exist_ok=True)
            home_log.write_text(
                json.dumps(row, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        task = report["evidence"]["tasks"][0]
        for arm in harness.ARMS:
            self.assertEqual(task["arms"][arm]["usage"], [])
            arm_report = next(
                item for item in report["validation"]["tasks"]
                if item["task_id"] == self.task.task_id
            )["arms"][arm]
            self.assertFalse(arm_report["accounting"]["complete"])
            self.assertEqual(arm_report["accounting"]["by_tier"], {})
        for observation in report["hosted_adapter"]["trace_outcomes"]:
            self.assertEqual(observation["usage_count"], 0)
            self.assertFalse(observation["usage_accounting"]["complete"])
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "unknown_without_isolated_gateway_usage",
        )

    def test_real_receipt_format_and_installed_usage_report_tiers(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            dispatch = (
                UUID_DIRECT_DISPATCH if arm == "direct"
                else UUID_ORCHESTRATED_DISPATCH
            )
            receipt = self.real_receipt(arm, dispatch)
            self.write_real_receipt(kwargs["env"], receipt)
            row = self.real_usage_row(arm, dispatch)
            classifier = {
                **row,
                "attempt_id": ("3" if arm == "direct" else "4") * 64,
                "kind": "classifier",
                "responsibility": "classifier",
                "decision_reason": "tier_selection",
                "classified_tier": None,
                "prompt_tokens": 3,
                "output_tokens": 1,
            }
            self.write_real_usage(kwargs["env"], arm, dispatch, [row, classifier])
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 2, "missing": 0, "blocked": 0},
        )
        task = report["evidence"]["tasks"][0]
        for arm in harness.ARMS:
            dispatch = (
                UUID_DIRECT_DISPATCH if arm == "direct"
                else UUID_ORCHESTRATED_DISPATCH
            )
            self.assertEqual(
                task["arms"][arm]["receipts"],
                [self.real_receipt(arm, dispatch)],
            )
            arm_report = next(
                item for item in report["validation"]["tasks"]
                if item["task_id"] == self.task.task_id
            )["arms"][arm]
            accounting = arm_report["accounting"]
            self.assertTrue(accounting["complete"])
            self.assertEqual(accounting["by_tier"], {"SIMPLE": 4})
            self.assertEqual(accounting["uncategorized_output"], 1)
            self.assertEqual(accounting["output_tokens"], 5)
            observation = next(
                item for item in report["hosted_adapter"]["trace_outcomes"]
                if item["arm"] == arm
            )
            summary = observation["usage_accounting"]
            self.assertTrue(summary["complete"])
            self.assertEqual(summary["by_tier"], {"SIMPLE": 4})
            self.assertEqual(summary["duplicates"], 0)
            self.assertEqual(summary["output_tokens"], 5)
            group = report["validation"]["summaries"][
                "hosted_coding_observation"
            ]["routine_coding"]["arms"][arm]
            self.assertEqual(
                group["tier_distribution"],
                {"SIMPLE": 4, "MEDIUM": 0, "COMPLEX": 0, "REASONING": 0},
            )
            self.assertEqual(group["total_output"]["known_sum"], 5)
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "delivery_accounting_reconciled",
        )

    def test_missing_scoped_usage_export_stays_unknown(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            dispatch = (
                UUID_DIRECT_DISPATCH if arm == "direct"
                else UUID_ORCHESTRATED_DISPATCH
            )
            self.write_real_receipt(
                kwargs["env"], self.real_receipt(arm, dispatch),
            )
            usage_dir = Path(kwargs["env"][adapter.USAGE_DIR_ENV])
            if arm == "direct":
                self.write_real_usage(
                    kwargs["env"], arm, dispatch,
                    [self.real_usage_row(arm, dispatch)],
                )
            else:
                usage_dir.rmdir()
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 2, "missing": 0, "blocked": 0},
        )
        task_report = next(
            item for item in report["validation"]["tasks"]
            if item["task_id"] == self.task.task_id
        )
        direct = task_report["arms"]["direct"]["accounting"]
        self.assertTrue(direct["complete"])
        self.assertEqual(direct["by_tier"], {"SIMPLE": 4})
        orchestrated = task_report["arms"]["orchestrated"]["accounting"]
        self.assertFalse(orchestrated["complete"])
        self.assertEqual(orchestrated["by_tier"], {})
        self.assertEqual(
            orchestrated["missing_dispatches"], [UUID_ORCHESTRATED_DISPATCH],
        )
        orchestrated_observation = next(
            item for item in report["hosted_adapter"]["trace_outcomes"]
            if item["arm"] == "orchestrated"
        )
        self.assertFalse(orchestrated_observation["usage_accounting"]["complete"])
        self.assertEqual(orchestrated_observation["usage_count"], 0)
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "unknown_incomplete_isolated_gateway_usage",
        )
        task_summary = report["validation"]["summaries"][
            "hosted_coding_observation"
        ]["routine_coding"]
        self.assertEqual(
            task_summary["arms"]["direct"]["tier_distribution"],
            {"SIMPLE": 4, "MEDIUM": 0, "COMPLEX": 0, "REASONING": 0},
        )
        self.assertEqual(
            task_summary["arms"]["orchestrated"]["tier_distribution"],
            {"SIMPLE": 0, "MEDIUM": 0, "COMPLEX": 0, "REASONING": 0},
        )
        self.assertIn("tier_distribution", task_summary["unsupported_conclusions"])

    def test_duplicate_usage_snapshot_counts_once_for_tier_reporting(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            dispatch = (
                UUID_DIRECT_DISPATCH if arm == "direct"
                else UUID_ORCHESTRATED_DISPATCH
            )
            self.write_real_receipt(
                kwargs["env"], self.real_receipt(arm, dispatch),
            )
            row = self.real_usage_row(arm, dispatch)
            duplicate = {**row, "at": "2026-12-27T00:01:00+00:00"}
            self.write_real_usage(
                kwargs["env"], arm, dispatch, [row, duplicate],
            )
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        task_report = next(
            item for item in report["validation"]["tasks"]
            if item["task_id"] == self.task.task_id
        )
        for arm in harness.ARMS:
            accounting = task_report["arms"][arm]["accounting"]
            self.assertTrue(accounting["complete"])
            self.assertEqual(accounting["duplicates"], 1)
            self.assertEqual(accounting["by_tier"], {"SIMPLE": 4})
            self.assertEqual(accounting["output_tokens"], 4)
            observation = next(
                item for item in report["hosted_adapter"]["trace_outcomes"]
                if item["arm"] == arm
            )
            self.assertEqual(observation["usage_count"], 2)
            self.assertTrue(observation["usage_accounting"]["complete"])
            self.assertEqual(observation["usage_accounting"]["duplicates"], 1)
            self.assertEqual(
                observation["usage_accounting"]["by_tier"], {"SIMPLE": 4},
            )
            group = report["validation"]["summaries"][
                "hosted_coding_observation"
            ]["routine_coding"]["arms"][arm]
            self.assertEqual(
                group["tier_distribution"],
                {"SIMPLE": 4, "MEDIUM": 0, "COMPLEX": 0, "REASONING": 0},
            )
            self.assertEqual(group["total_output"]["known_sum"], 4)
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "delivery_accounting_reconciled",
        )

    def test_conflicting_duplicate_usage_stays_unknown(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            dispatch = (
                UUID_DIRECT_DISPATCH if arm == "direct"
                else UUID_ORCHESTRATED_DISPATCH
            )
            self.write_real_receipt(
                kwargs["env"], self.real_receipt(arm, dispatch),
            )
            row = self.real_usage_row(arm, dispatch)
            conflict = {**row, "output_tokens": 9}
            self.write_real_usage(
                kwargs["env"], arm, dispatch, [row, conflict],
            )
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        task_report = next(
            item for item in report["validation"]["tasks"]
            if item["task_id"] == self.task.task_id
        )
        for arm in harness.ARMS:
            accounting = task_report["arms"][arm]["accounting"]
            self.assertFalse(accounting["complete"])
            self.assertEqual(accounting["problems"], {"conflicting_attempt": 1})
            self.assertIn(
                "tier_distribution",
                task_report["arms"][arm]["unsupported_conclusions"],
            )
            observation = next(
                item for item in report["hosted_adapter"]["trace_outcomes"]
                if item["arm"] == arm
            )
            self.assertFalse(observation["usage_accounting"]["complete"])
            self.assertEqual(
                observation["usage_accounting"]["problems"],
                {"conflicting_attempt": 1},
            )
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "unknown_incomplete_isolated_gateway_usage",
        )

    def test_miskeyed_or_malformed_scoped_usage_fails_closed(self):
        cases = (
            lambda dispatch: (
                "not-json " + TOOL_SECRET + "\n",
                dispatch,
            ),
            lambda dispatch: (
                json.dumps({**self.usage_row("direct", "9" * 32)}) + "\n",
                dispatch,
            ),
            lambda dispatch: (
                json.dumps(self.usage_row("direct", "9" * 32)) + "\n",
                "9" * 32,
            ),
        )
        for case in cases:

            def runner(command, **kwargs):
                project = Path(kwargs["cwd"])
                self.write_fixed(project)
                arm = arm_from_command(command)
                state = Path(kwargs["env"]["XDG_STATE_HOME"]) / "opencode" / "routing"
                state.mkdir(parents=True, exist_ok=True)
                receipt = receipt_for(arm)
                (state / "dispatches.jsonl").write_text(
                    json.dumps(receipt, separators=(",", ":")) + "\n",
                    encoding="utf-8",
                )
                content, name = case(RECEIPT_DISPATCH)
                usage_dir = Path(kwargs["env"][adapter.USAGE_DIR_ENV])
                (usage_dir / (name + ".jsonl")).write_text(
                    content, encoding="utf-8",
                )
                return SimpleNamespace(
                    returncode=0,
                    stdout=trace_for_arm(arm),
                    stderr=STDERR_SECRET,
                )

            with self.subTest(case=case):
                report = self.run_one(runner)
                self.assertTrue(report["validation"]["valid"])
                self.assertEqual(
                    [item["error"] for item in report["executions"]],
                    ["invalid_usage", "invalid_usage"],
                )
                self.assertEqual(
                    report["execution"]["outcomes"],
                    {"present": 0, "missing": 2, "blocked": 0},
                )
                self.assertNotIn(
                    TOOL_SECRET, json.dumps(report, sort_keys=True),
                )

    def test_latency_by_responsibility_preserves_partial_and_missing_samples(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            if arm == "direct":
                dispatch = "1" * 32
                receipt = receipt_for(arm)
                receipt["dispatch"] = dispatch
                self.write_real_receipt(kwargs["env"], receipt)
                row = self.usage_row(arm, dispatch)
                row["attempt_id"] = "1" * 64
                row["response_time_seconds"] = 0.25
                self.write_real_usage(kwargs["env"], arm, dispatch, [row])
            else:
                planning_dispatch, worker_dispatch = "2" * 32, "3" * 32
                receipts = []
                for dispatch, role in (
                    (planning_dispatch, "planning"),
                    (worker_dispatch, "worker"),
                ):
                    receipt = receipt_for(arm)
                    receipt.update(dispatch=dispatch, responsibility=role)
                    receipts.append(receipt)
                state = (
                    Path(kwargs["env"]["XDG_STATE_HOME"])
                    / "opencode" / "routing"
                )
                state.mkdir(parents=True, exist_ok=True)
                (state / "dispatches.jsonl").write_text(
                    "".join(
                        json.dumps(row, separators=(",", ":")) + "\n"
                        for row in receipts
                    ),
                    encoding="utf-8",
                )
                planning = self.usage_row(arm, planning_dispatch)
                planning.update(
                    responsibility="planning",
                    attempt_id="2" * 64,
                    response_time_seconds=2.0,
                )
                self.write_real_usage(
                    kwargs["env"], arm, planning_dispatch, [planning],
                )
                worker = self.usage_row(arm, worker_dispatch)
                worker["attempt_id"] = "3" * 64
                del worker["response_time_seconds"]
                self.write_real_usage(
                    kwargs["env"], arm, worker_dispatch, [worker],
                )
            return SimpleNamespace(
                returncode=0,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 2, "missing": 0, "blocked": 0},
        )
        task_report = next(
            item for item in report["validation"]["tasks"]
            if item["task_id"] == self.task.task_id
        )
        direct = task_report["arms"]["direct"]
        self.assertTrue(direct["accounting"]["complete"])
        self.assertEqual(
            direct["latency_seconds_by_responsibility"],
            {
                "direct": {
                    "sample_count": 1,
                    "missing_count": 0,
                    "mean_seconds": 0.25,
                },
            },
        )
        self.assertEqual(direct["unsupported_conclusions"], [])
        orchestrated = task_report["arms"]["orchestrated"]
        self.assertTrue(orchestrated["accounting"]["complete"])
        self.assertEqual(
            orchestrated["latency_seconds_by_responsibility"],
            {
                "planning": {
                    "sample_count": 1,
                    "missing_count": 0,
                    "mean_seconds": 2.0,
                },
                "worker": {
                    "sample_count": 0,
                    "missing_count": 1,
                    "mean_seconds": None,
                },
            },
        )
        self.assertIn(
            {
                "arm": "orchestrated",
                "code": "incomplete-latency",
                "missing_count": 1,
            },
            task_report["issues"],
        )
        self.assertEqual(
            orchestrated["unsupported_conclusions"],
            ["latency_by_responsibility"],
        )
        self.assertIn(
            "latency_by_responsibility",
            task_report["unsupported_conclusions"],
        )
        retained = next(
            item for item in report["validation"]["retained_cases"]
            if item["task_id"] == self.task.task_id
        )
        self.assertIn(
            {
                "arm": "orchestrated",
                "code": "incomplete-latency",
                "missing_count": 1,
            },
            retained["issues"],
        )
        self.assertEqual(
            retained["unsupported_conclusions"],
            ["latency_by_responsibility"],
        )
        self.assertEqual(
            report["execution"]["retained_case_ids"],
            [self.task.task_id],
        )
        summary = report["validation"]["summaries"][
            "hosted_coding_observation"
        ]["routine_coding"]
        self.assertEqual(summary["retained_cases"], [self.task.task_id])
        self.assertIn(
            "latency_by_responsibility",
            summary["unsupported_conclusions"],
        )
        self.assertEqual(
            summary["arms"]["direct"]["latency_seconds_by_responsibility"],
            direct["latency_seconds_by_responsibility"],
        )
        self.assertEqual(
            summary["arms"]["orchestrated"][
                "latency_seconds_by_responsibility"
            ],
            orchestrated["latency_seconds_by_responsibility"],
        )
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "delivery_accounting_reconciled",
        )

    def test_failed_hosted_arm_is_retained_without_fabricating_latency(self):
        def runner(command, **kwargs):
            project = Path(kwargs["cwd"])
            self.write_fixed(project)
            arm = arm_from_command(command)
            if arm == "direct":
                dispatch = "1" * 32
                receipt = receipt_for(arm)
                receipt["dispatch"] = dispatch
                self.write_real_receipt(kwargs["env"], receipt)
                row = self.usage_row(arm, dispatch)
                row["attempt_id"] = "1" * 64
                row["response_time_seconds"] = 0.5
                self.write_real_usage(kwargs["env"], arm, dispatch, [row])
                return SimpleNamespace(
                    returncode=0,
                    stdout=trace_for_arm(arm),
                    stderr=STDERR_SECRET,
                )
            return SimpleNamespace(
                returncode=1,
                stdout=trace_for_arm(arm),
                stderr=STDERR_SECRET,
            )

        report = self.run_one(runner)
        self.assertTrue(report["validation"]["valid"])
        self.assertEqual(
            report["execution"]["outcomes"],
            {"present": 1, "missing": 1, "blocked": 0},
        )
        self.assertEqual(report["execution"]["runner_errors"], 1)
        self.assertEqual(
            report["execution"]["retained_case_ids"],
            [self.task.task_id],
        )
        executions = {item["arm"]: item for item in report["executions"]}
        self.assertEqual(executions["direct"]["outcome"], "present")
        self.assertEqual(executions["orchestrated"]["outcome"], "missing")
        self.assertEqual(
            executions["orchestrated"]["error"], "process_failed",
        )
        self.assertIsNone(executions["orchestrated"]["first_pass"])
        self.assertIsNone(executions["orchestrated"]["final_acceptance"])
        self.assertIsNone(executions["orchestrated"]["missed_defects"])
        task_report = next(
            item for item in report["validation"]["tasks"]
            if item["task_id"] == self.task.task_id
        )
        self.assertFalse(task_report["paired"])
        direct = task_report["arms"]["direct"]
        self.assertEqual(
            direct["latency_seconds_by_responsibility"],
            {
                "direct": {
                    "sample_count": 1,
                    "missing_count": 0,
                    "mean_seconds": 0.5,
                },
            },
        )
        orchestrated = task_report["arms"]["orchestrated"]
        self.assertFalse(orchestrated["present"])
        self.assertIsNone(orchestrated["latency_seconds_by_responsibility"])
        self.assertEqual(
            orchestrated["issues"], [{"code": "missing-outcome"}],
        )
        self.assertIn(
            "latency_by_responsibility",
            orchestrated["unsupported_conclusions"],
        )
        self.assertIn(
            {"arm": "orchestrated", "code": "missing-outcome"},
            task_report["issues"],
        )
        summary = report["validation"]["summaries"][
            "hosted_coding_observation"
        ]["routine_coding"]
        self.assertEqual(summary["paired_tasks"], 0)
        self.assertEqual(summary["retained_cases"], [self.task.task_id])
        self.assertEqual(
            summary["arms"]["direct"]["latency_seconds_by_responsibility"],
            direct["latency_seconds_by_responsibility"],
        )
        self.assertEqual(
            summary["arms"]["orchestrated"]["missing_outcomes"], 1,
        )
        self.assertEqual(
            summary["arms"]["orchestrated"][
                "latency_seconds_by_responsibility"
            ],
            {},
        )
        self.assertIn(
            "latency_by_responsibility",
            summary["unsupported_conclusions"],
        )
        traces = {
            item["arm"]: item
            for item in report["hosted_adapter"]["trace_outcomes"]
        }
        self.assertEqual(traces["direct"]["outcome"], "present")
        self.assertEqual(traces["orchestrated"]["outcome"], "failed")
        self.assertEqual(traces["orchestrated"]["error"], "process_failed")
        self.assertEqual(traces["orchestrated"]["usage_count"], 0)
        self.assertEqual(
            report["hosted_adapter"]["tier_accounting"],
            "unknown_incomplete_isolated_gateway_usage",
        )


class HostedAdapterCheckSafetyTests(unittest.TestCase):
    def run_primary(self, task_id, files):
        return harness._run_check(primary_check(task_id).code, files, 5)

    def test_semantic_checks_accept_equivalent_correct_variants(self):
        variants = (
            ("hosted-long-diagnostics", {"stats.py": "def median(values):\n    if not values:\n        raise ValueError('median() requires a non-empty sequence')\n    ordered = sorted(values)\n    n = len(ordered)\n    mid = n // 2\n    if n % 2 == 1:\n        return ordered[mid]\n    return (ordered[mid - 1] + ordered[mid]) / 2"}),
            (
                "hosted-recovery-normalize",
                {"names.py": "def normalize_name(value):\n    return value.lower().strip()\n"},
            ),
            (
                "hosted-long-diagnostics",
                {
                    "stats.py": (
                        "def median(values):\n"
                        "    n = len(values)\n"
                        "    ordered = sorted(values)\n"
                        "    mid = n // 2\n"
                        "    if n % 2 == 1:\n"
                        "        return ordered[mid]\n"
                        "    return (ordered[mid - 1] + ordered[mid]) / 2\n"
                    ),
                },
            ),
            (
                "hosted-long-diagnostics",
                {
                    "stats.py": (
                        "def median(values):\n"
                        "    ordered = sorted(values)\n"
                        "    middle = len(ordered) // 2\n"
                        "    if len(ordered) % 2 == 0:\n"
                        "        return (ordered[middle] + ordered[middle - 1]) / 2.0\n"
                        "    return ordered[middle]\n"
                    ),
                },
            ),
            (
                "hosted-parallel-delivery",
                {
                    "text_utils.py": (
                        "def snake(value):\n"
                        "    return '_'.join(word.lower() for word in value.split())\n"
                        "\n\n"
                        "def heading(value):\n"
                        "    return ' '.join(word.capitalize() for word in value.split())\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        if entry.count('=') != 1:\n"
                        "            raise ValueError('one equals required')\n"
                        "        key, val = entry.split('=')\n"
                        "        if not key:\n"
                        "            raise ValueError('empty key')\n"
                        "        parsed[key] = val\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if not raw:\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        pieces = entry.split('=')\n"
                        "        if len(pieces) != 2:\n"
                        "            raise ValueError('bad pair')\n"
                        "        key, val = pieces\n"
                        "        if key == '':\n"
                        "            raise ValueError('missing name')\n"
                        "        parsed[key] = val\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        parts = entry.split('=')\n"
                        "        if len(parts) != 2 or parts[0] == '':\n"
                        "            raise ValueError(f'invalid entry: {entry!r}')\n"
                        "        parsed[parts[0]] = parts[1]\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        name, sep, value = entry.partition('=')\n"
                        "        if not sep or not name or '=' in value:\n"
                        "            raise ValueError("
                        "f'invalid prefixed entry: {entry!r}')\n"
                        "        parsed[name] = value\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-changed-scope",
                {
                    "pricing.py": (
                        "NOTES = \"stable\"\n"
                        "\n\n"
                        "def total(price, count, tax_rate=0):\n"
                        "    return price * count + price * count * tax_rate\n"
                    ),
                },
            ),
        )
        for task_id, files in variants:
            with self.subTest(task_id=task_id, files=files):
                self.assertEqual(self.run_primary(task_id, files), "passed")

    def test_semantic_checks_reject_defects(self):
        defects = (
            ("hosted-long-diagnostics", {"stats.py": "def median(values):\n    if values:\n        raise ValueError('median() requires a non-empty sequence')\n    ordered = sorted(values)\n    n = len(ordered)\n    mid = n // 2\n    if n % 2 == 1:\n        return ordered[mid]\n    return (ordered[mid - 1] + ordered[mid]) / 2"}),
            (
                "hosted-long-diagnostics",
                {"stats.py": "def median(values):\n    return values[0]\n"},
            ),
            (
                "hosted-long-diagnostics",
                {
                    "stats.py": (
                        "def median(values):\n"
                        "    ordered = sorted(values)\n"
                        "    return ordered[len(ordered) // 2]\n"
                    ),
                },
            ),
            (
                "hosted-long-diagnostics",
                {
                    "stats.py": (
                        "def median(values):\n"
                        "    ordered = list(values)\n"
                        "    middle = len(ordered) // 2\n"
                        "    if len(ordered) % 2:\n"
                        "        return ordered[middle]\n"
                        "    return (ordered[middle - 1] + ordered[middle]) / 2\n"
                    ),
                },
            ),
            (
                "hosted-parallel-delivery",
                {
                    "text_utils.py": (
                        "def snake(value):\n"
                        "    return '_'.join(value.split())\n"
                        "\n\n"
                        "def heading(value):\n"
                        "    return ' '.join(word.capitalize() for word in value.split())\n"
                    ),
                },
            ),
            (
                "hosted-parallel-delivery",
                {
                    "text_utils.py": (
                        "def snake(value):\n"
                        "    return '_'.join(value.lower().split())\n"
                        "\n\n"
                        "def heading(value):\n"
                        "    return ' '.join(value.split())\n"
                    ),
                },
            ),
            (
                "hosted-parallel-delivery",
                {
                    "text_utils.py": (
                        "def snake(value):\n"
                        "    return '_'.join(word.lower() for word in value.split(' '))\n"
                        "\n\n"
                        "def heading(value):\n"
                        "    return ' '.join(word.capitalize() for word in value.split())\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if not raw:\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        key, val = entry.split('=', 1)\n"
                        "        if not key:\n"
                        "            raise ValueError('empty key')\n"
                        "        parsed[key] = val\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if not raw:\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        if entry.count('=') != 1:\n"
                        "            raise ValueError('bad')\n"
                        "        key, val = entry.split('=')\n"
                        "        parsed[key] = val\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        if entry.count('=') != 1:\n"
                        "            raise ValueError('bad')\n"
                        "        key, val = entry.split('=')\n"
                        "        if not key:\n"
                        "            raise ValueError('empty')\n"
                        "        parsed[key] = val\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if not raw:\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        if entry.count('=') != 1:\n"
                        "            raise KeyError('bad')\n"
                        "        key, val = entry.split('=')\n"
                        "        if not key:\n"
                        "            raise ValueError('empty')\n"
                        "        parsed[key] = val\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        parts = entry.split('=')\n"
                        "        if parts[0] == '':\n"
                        "            raise ValueError(f'invalid entry: {entry!r}')\n"
                        "        parsed[parts[0]] = parts[1]\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        parts = entry.split('=')\n"
                        "        if len(parts) != 2:\n"
                        "            raise ValueError(f'invalid entry: {entry!r}')\n"
                        "        parsed[parts[0]] = parts[1]\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        name, sep, value = entry.partition('=')\n"
                        "        if not name or '=' in value:\n"
                        "            raise ValueError("
                        "f'invalid prefixed entry: {entry!r}')\n"
                        "        parsed[name] = value\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        name, sep, value = entry.partition('=')\n"
                        "        if not sep or '=' in value:\n"
                        "            raise ValueError("
                        "f'invalid prefixed entry: {entry!r}')\n"
                        "        parsed[name] = value\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-escalation-prefixed",
                {
                    "flags.py": (
                        "def parse_prefixed(raw):\n"
                        "    if raw == '':\n"
                        "        return {}\n"
                        "    parsed = {}\n"
                        "    for entry in raw.split(','):\n"
                        "        name, sep, value = entry.partition('=')\n"
                        "        if not sep or not name:\n"
                        "            raise ValueError("
                        "f'invalid prefixed entry: {entry!r}')\n"
                        "        parsed[name] = value\n"
                        "    return parsed\n"
                    ),
                },
            ),
            (
                "hosted-recovery-normalize",
                {"names.py": "def normalize_name(value):\n    return value.strip()\n"},
            ),
            (
                "hosted-recovery-normalize",
                {"names.py": "def normalize_name(value):\n    return value.lower()\n"},
            ),
            (
                "hosted-changed-scope",
                {
                    "pricing.py": (
                        "NOTES = \"stable\"\n"
                        "\n\n"
                        "def total(price, count, tax_rate=0):\n"
                        "    return price * count * (1 - tax_rate)\n"
                    ),
                },
            ),
            (
                "hosted-changed-scope",
                {
                    "pricing.py": (
                        "NOTES = \"stable\"\n"
                        "\n\n"
                        "def total(price, count, tax_rate=0):\n"
                        "    return price * count\n"
                    ),
                },
            ),
        )
        for task_id, files in defects:
            with self.subTest(task_id=task_id, files=files):
                self.assertEqual(self.run_primary(task_id, files), "failed")

        with tempfile.TemporaryDirectory() as temporary:
            sentinel = Path(temporary) / "must-not-be-created"
            hostile = (
                "from pathlib import Path\n"
                f"Path({str(sentinel)!r}).write_text('imported')\n"
                "def median(values):\n"
                f"    Path({str(sentinel)!r}).write_text('called')\n"
                "    return values[0]\n"
            )
            self.assertEqual(
                self.run_primary("hosted-long-diagnostics", {"stats.py": hostile}),
                "failed",
            )
            self.assertFalse(sentinel.exists())

    def test_checks_use_ast_and_fixtures_without_executing_generated_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            sentinel = Path(temporary) / "must-not-be-created"
            hostile_calc = (
                "from pathlib import Path\n"
                f"Path({str(sentinel)!r}).write_text('imported')\n"
                "def average(values):\n"
                f"    Path({str(sentinel)!r}).write_text('called')\n"
                "    return sum(values) / len(values)\n"
            )
            self.assertEqual(
                harness._run_check(
                    adapter._average_ast_check(),
                    {"calculator.py": adapter._HOSTED_CALC_FIXED}, 5,
                ),
                "passed",
            )
            self.assertEqual(
                harness._run_check(
                    adapter._average_ast_check(),
                    {"calculator.py": hostile_calc}, 5,
                ),
                "failed",
            )
            self.assertEqual(
                harness._run_check(
                    adapter._top_level_check("calculator.py", ["average"]),
                    {"calculator.py": hostile_calc}, 5,
                ),
                "failed",
            )
            self.assertFalse(sentinel.exists())

            hostile_report = (
                "from pathlib import Path\n"
                "def label(name):\n"
                f"    Path({str(sentinel)!r}).write_text('called')\n"
                "    return name.upper()\n"
            )
            self.assertEqual(
                harness._run_check(
                    adapter._method_return_check("label", "upper"),
                    {"report.py": adapter._HOSTED_REPORT_FIXED}, 5,
                ),
                "passed",
            )
            self.assertEqual(
                harness._run_check(
                    adapter._method_return_check("label", "upper"),
                    {"report.py": hostile_report}, 5,
                ),
                "failed",
            )
            self.assertFalse(sentinel.exists())

            self.assertEqual(
                harness._run_check(
                    adapter._files_check(["calculator.py"]),
                    {"calculator.py": adapter._HOSTED_CALC_FIXED}, 5,
                ),
                "passed",
            )
            self.assertEqual(
                harness._run_check(
                    adapter._files_check(["calculator.py"]),
                    {
                        "calculator.py": adapter._HOSTED_CALC_FIXED,
                        "extra.py": "EXTRA = True\n",
                    },
                    5,
                ),
                "failed",
            )
            self.assertEqual(
                harness._run_check(
                    adapter._fixture_check("state.txt", "trusted\n"),
                    {"state.txt": "trusted\n"}, 5,
                ),
                "passed",
            )
            self.assertEqual(
                harness._run_check(
                    adapter._fixture_check("state.txt", "trusted\n"),
                    {"state.txt": "changed\n"}, 5,
                ),
                "failed",
            )
            self.assertFalse(sentinel.exists())
