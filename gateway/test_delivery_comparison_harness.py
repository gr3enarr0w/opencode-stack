"""Offline regressions for the matched delivery comparison execution harness."""

import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from delivery_comparison_harness import (
    ArmOutcome,
    Check,
    CommandRunner,
    HarnessError,
    RunnerError,
    ScriptedPlan,
    ScriptedService,
    Task,
    run_comparison,
)
from validate_delivery_comparison import (
    EVIDENCE_KINDS,
    SCENARIOS,
    check_document,
)

SCRIPT = Path(__file__).with_name("delivery_comparison_harness.py")
ORIGINAL = "def average(values):\n    return 0\n"
PARTIAL = "def average(values):\n    return sum(values) / 2\n"
FIXED = "def average(values):\n    return sum(values) / len(values)\n"


def average_task(task_id="calc", scenario="routine_coding"):
    return Task(
        task_id=task_id,
        scenario=scenario,
        prompt=(
            "Make average(values) in calculator.py return the arithmetic mean "
            "of a non-empty list of numbers."
        ),
        files={"calculator.py": ORIGINAL},
        criteria=(
            Check(
                "mean",
                "import calculator\n"
                "assert calculator.average([2, 4]) == 3\n",
            ),
        ),
        held_out=(
            Check(
                "edges",
                "import calculator\n"
                "assert calculator.average([5]) == 5\n"
                "assert calculator.average([1, 2, 3, 6]) == 3\n",
            ),
        ),
    )


def average_plans(task_id="calc", direct=PARTIAL, orchestrated=FIXED):
    return {
        (task_id, "direct"): ScriptedPlan(
            {"calculator.py": direct},
            tier="MEDIUM",
            output_tokens=10,
            seconds=0.5,
        ),
        (task_id, "orchestrated"): ScriptedPlan(
            {"calculator.py": orchestrated},
            tier="MEDIUM",
            output_tokens=12,
            seconds=0.6,
        ),
    }


def write_executable(directory, source, name="runner"):
    path = Path(directory) / name
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(0o700)
    return path


class DefaultFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_comparison()

    def test_default_run_is_valid_explicit_and_private(self):
        result = self.result
        self.assertEqual(result["scope"], "matched-delivery-execution")
        self.assertEqual(result["evidence_kind"], "scripted_fixture")
        self.assertEqual(result["runner"], "scripted_fixture")
        self.assertEqual(result["harness_network_calls"], 0)
        validation = result["validation"]
        self.assertTrue(validation["valid"])
        self.assertEqual(check_document(result["evidence"]), validation)
        self.assertEqual(result["execution"]["tasks"], len(SCENARIOS))
        self.assertEqual(
            result["execution"]["outcomes"],
            {"present": len(SCENARIOS) * 2, "missing": 0, "blocked": 0},
        )
        self.assertEqual(result["execution"]["runner_errors"], 0)
        evidence = result["evidence"]
        self.assertEqual(evidence["schema_version"], 1)
        self.assertEqual(
            evidence["development_examples"], ["development/fixture-example"]
        )
        tasks = evidence["tasks"]
        self.assertEqual({task["scenario"] for task in tasks}, set(SCENARIOS))
        for task in tasks:
            with self.subTest(task=task["task_id"]):
                self.assertEqual(task["evidence_kind"], "scripted_fixture")
                self.assertEqual(task["prompt_mode"], "outcome_only")
                acceptance = task["acceptance"]
                self.assertTrue(acceptance["trusted"])
                self.assertTrue(acceptance["criteria"])
                self.assertTrue(acceptance["held_out_examples"])
                digests = {
                    task["starting_files_digest"],
                    task["prompt_digest"],
                    acceptance["digest"],
                }
                self.assertEqual(len(digests), 3)
                for digest in digests:
                    self.assertRegex(digest, "^[0-9a-f]{64}$")
                self.assertTrue(all(task["arms"][arm] is not None for arm in ("direct", "orchestrated")))
        self.assertFalse(
            any(
                "scenario_coverage"
                in validation["summaries"]["scripted_fixture"][scenario][
                    "unsupported_conclusions"
                ]
                for scenario in SCENARIOS
            )
        )
        serialized = json.dumps(result, sort_keys=True)
        for marker in (
            "Make average(values)",
            "def average(values)",
            "return sum(values)",
            "DEFAULT_LIMIT = 7",
            "parse_prefixed('a=1",
            "import calculator",
        ):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, serialized)

    def test_default_run_retains_first_pass_and_rejected_cases(self):
        result = self.result
        execution = {
            (item["task_id"], item["arm"]): item
            for item in result["executions"]
        }
        recovery = execution[("recovery-normalize", "direct")]
        self.assertEqual(recovery["first_pass"], "failed")
        self.assertEqual(recovery["final_acceptance"], "accepted")
        self.assertEqual(recovery["missed_defects"], 0)
        self.assertEqual(recovery["failed_checks"], [])
        self.assertEqual(recovery["first_pass_checks"]["criteria"]["failed"], 1)
        self.assertEqual(recovery["first_pass_checks"]["held_out"]["failed"], 1)
        self.assertEqual(recovery["final_checks"]["criteria"]["passed"], 1)
        self.assertEqual(recovery["final_checks"]["held_out"]["passed"], 1)

        rejection = execution[("rejection-scope", "direct")]
        self.assertEqual(rejection["first_pass"], "failed")
        self.assertEqual(rejection["final_acceptance"], "rejected")
        self.assertEqual(rejection["missed_defects"], 1)
        self.assertEqual(
            rejection["failed_checks"],
            ["rejection-scope/criterion/label-and-scope"],
        )

        validation = result["validation"]
        self.assertEqual(
            result["execution"]["retained_case_ids"],
            ["recovery-normalize", "rejection-scope"],
        )
        retained = {
            case["task_id"]: case for case in validation["retained_cases"]
        }
        self.assertEqual(set(retained), {"recovery-normalize", "rejection-scope"})
        recovery_codes = {
            issue["code"] for issue in retained["recovery-normalize"]["issues"]
        }
        self.assertEqual(recovery_codes, {"first-pass-failed"})
        rejection_codes = {
            issue["code"] for issue in retained["rejection-scope"]["issues"]
        }
        self.assertTrue(
            {
                "first-pass-failed",
                "final-acceptance-rejected",
                "missed-defects-observed",
            }
            <= rejection_codes
        )
        self.assertEqual(
            retained["rejection-scope"]["unsupported_conclusions"],
            ["final_acceptance", "first_pass_acceptance", "missed_defects"],
        )

    def test_default_summaries_preserve_metric_separation(self):
        summaries = self.result["validation"]["summaries"]
        self.assertEqual(set(summaries), set(EVIDENCE_KINDS))
        recovery = summaries["scripted_fixture"]["recovery"]["arms"]["direct"]
        self.assertEqual(recovery["first_pass"]["failed"], 1)
        self.assertEqual(recovery["final_acceptance"]["accepted"], 1)
        self.assertEqual(recovery["retries"], {"known_sum": 1})
        self.assertEqual(
            recovery["total_output"],
            {"known_sum": 20, "known_count": 1, "missing_count": 0},
        )
        self.assertEqual(
            recovery["latency_seconds_by_responsibility"],
            {
                "direct": {
                    "sample_count": 2,
                    "missing_count": 0,
                    "mean_seconds": 0.375,
                }
            },
        )

        routine = summaries["scripted_fixture"]["routine_coding"]["arms"][
            "orchestrated"
        ]
        self.assertEqual(
            routine["tier_distribution"],
            {"SIMPLE": 0, "MEDIUM": 20, "COMPLEX": 4, "REASONING": 0},
        )
        self.assertEqual(
            routine["total_output"],
            {"known_sum": 24, "known_count": 1, "missing_count": 0},
        )
        latency = routine["latency_seconds_by_responsibility"]
        self.assertEqual(set(latency), {"planning", "worker"})
        self.assertEqual(latency["planning"]["sample_count"], 1)
        self.assertAlmostEqual(latency["planning"]["mean_seconds"], 0.2)
        self.assertEqual(latency["worker"]["sample_count"], 1)
        self.assertAlmostEqual(latency["worker"]["mean_seconds"], 0.6)


class AcceptanceAndOutcomeTests(unittest.TestCase):
    def test_held_out_failure_is_recorded_separately_from_criteria(self):
        result = run_comparison(
            tasks=[average_task()],
            runner=ScriptedService(average_plans()),
        )
        self.assertTrue(result["validation"]["valid"])
        task = result["evidence"]["tasks"][0]
        self.assertEqual(task["acceptance"]["criteria"], ["calc/criterion/mean"])
        self.assertEqual(task["acceptance"]["held_out_examples"], ["calc/held-out/edges"])
        execution = {
            (item["task_id"], item["arm"]): item
            for item in result["executions"]
        }
        direct = execution[("calc", "direct")]
        self.assertEqual(direct["first_pass"], "failed")
        self.assertEqual(direct["final_acceptance"], "rejected")
        self.assertEqual(direct["missed_defects"], 1)
        self.assertEqual(direct["failed_checks"], ["calc/held-out/edges"])
        self.assertEqual(
            direct["final_checks"],
            {
                "criteria": {"total": 1, "passed": 1, "failed": 0, "timeout": 0},
                "held_out": {"total": 1, "passed": 0, "failed": 1, "timeout": 0},
            },
        )
        orchestrated = execution[("calc", "orchestrated")]
        self.assertEqual(orchestrated["first_pass"], "passed")
        self.assertEqual(orchestrated["final_acceptance"], "accepted")
        self.assertEqual(orchestrated["missed_defects"], 0)
        self.assertEqual(orchestrated["failed_checks"], [])
        retained = result["validation"]["retained_cases"]
        self.assertEqual([case["task_id"] for case in retained], ["calc"])

    def test_blocked_missing_and_invalid_outcomes_remain_visible(self):
        tasks = [average_task("blocked-task"), average_task("missing-task")]
        seen = []

        def runner(request):
            seen.append(
                (
                    request.task_id,
                    request.arm,
                    request.workspace.is_dir(),
                    (request.workspace / "calculator.py").read_text(encoding="utf-8"),
                    set(request.starting_files),
                    str(request.workspace),
                )
            )
            if request.task_id == "blocked-task" and request.arm == "direct":
                return ArmOutcome(blocked=True)
            if request.task_id == "blocked-task":
                return ArmOutcome(changes={"calculator.py": FIXED})
            if request.task_id == "missing-task" and request.arm == "direct":
                raise RunnerError("runner_timeout")
            return object()

        result = run_comparison(tasks=tasks, runner=runner)
        self.assertEqual(
            result["execution"]["outcomes"],
            {"present": 1, "missing": 2, "blocked": 1},
        )
        self.assertEqual(result["execution"]["runner_errors"], 2)
        self.assertTrue(result["validation"]["valid"])
        self.assertEqual(result["validation"]["paired_tasks"], 1)
        self.assertEqual(
            {(item[0], item[1]) for item in seen},
            {
                ("blocked-task", "direct"),
                ("blocked-task", "orchestrated"),
                ("missing-task", "direct"),
                ("missing-task", "orchestrated"),
            },
        )
        for _, _, exists, content, starting, path in seen:
            self.assertTrue(exists)
            self.assertEqual(content, ORIGINAL)
            self.assertEqual(starting, {"calculator.py"})
            self.assertFalse(Path(path).exists())
        self.assertEqual(len({item[5] for item in seen}), 4)

        by_key = {
            (item["task_id"], item["arm"]): item
            for item in result["executions"]
        }
        blocked_direct = by_key[("blocked-task", "direct")]
        self.assertEqual(blocked_direct["outcome"], "blocked")
        self.assertIsNone(blocked_direct["first_pass_checks"])
        self.assertIsNone(blocked_direct["missed_defects"])
        self.assertIsNone(blocked_direct["error"])
        self.assertEqual(by_key[("missing-task", "direct")]["error"], "runner_timeout")
        self.assertEqual(by_key[("missing-task", "orchestrated")]["error"], "runner_invalid")
        self.assertEqual(by_key[("blocked-task", "orchestrated")]["final_acceptance"], "accepted")
        missing_task = next(
            task for task in result["evidence"]["tasks"] if task["task_id"] == "missing-task"
        )
        self.assertIsNone(missing_task["arms"]["direct"])
        self.assertIsNone(missing_task["arms"]["orchestrated"])
        retained = {
            case["task_id"]: case
            for case in result["validation"]["retained_cases"]
        }
        self.assertIn("blocked-task", retained)
        self.assertIn("missing-task", retained)
        blocked_report = next(
            task for task in result["validation"]["tasks"] if task["task_id"] == "blocked-task"
        )
        blocked_codes = {
            issue["code"] for issue in blocked_report["arms"]["direct"]["issues"]
        }
        self.assertTrue(
            {
                "first-pass-blocked",
                "final-acceptance-blocked",
                "missing-missed-defects",
                "missing-accounting",
            }
            <= blocked_codes
        )
        missing_report = next(
            task for task in result["validation"]["tasks"] if task["task_id"] == "missing-task"
        )
        self.assertFalse(missing_report["paired"])
        self.assertEqual(
            missing_report["arms"]["direct"]["issues"],
            [{"code": "missing-outcome"}],
        )

    def test_invalid_changes_and_accounting_become_retained_missing_outcomes(self):
        def path_runner(request):
            return ArmOutcome(changes={"../escape.py": "bad"})

        path_result = run_comparison(tasks=[average_task()], runner=path_runner)
        self.assertTrue(path_result["validation"]["valid"])
        self.assertEqual(path_result["execution"]["outcomes"]["missing"], 2)
        self.assertEqual(
            [item["error"] for item in path_result["executions"]],
            ["invalid_changes", "invalid_changes"],
        )
        self.assertFalse(path_result["validation"]["paired_tasks"])

        def accounting_runner(request):
            return ArmOutcome(
                changes={},
                receipts=(),
                usage=({"response_time_seconds": -1},),
            )

        accounting_result = run_comparison(
            tasks=[average_task()], runner=accounting_runner
        )
        self.assertTrue(accounting_result["validation"]["valid"])
        self.assertEqual(accounting_result["execution"]["outcomes"]["missing"], 2)
        self.assertEqual(
            [item["error"] for item in accounting_result["executions"]],
            ["invalid_accounting", "invalid_accounting"],
        )

    def test_check_timeout_is_retained_as_failure(self):
        task = Task(
            task_id="slow",
            scenario="routine_coding",
            prompt="Leave value.py returning 1 without editing files.",
            files={"value.py": "VALUE = 1\n"},
            criteria=(
                Check("value", "import value\nassert value.VALUE == 1\n"),
            ),
            held_out=(
                Check("slow", "import time\ntime.sleep(5)\n"),
            ),
        )

        def runner(request):
            if request.arm == "direct":
                return ArmOutcome(changes={})
            return ArmOutcome(blocked=True)

        result = run_comparison(tasks=[task], runner=runner, check_timeout=1)
        direct = result["executions"][0]
        self.assertEqual(direct["arm"], "direct")
        self.assertEqual(direct["final_acceptance"], "rejected")
        self.assertEqual(direct["missed_defects"], 1)
        self.assertEqual(direct["failed_checks"], ["slow/held-out/slow"])
        self.assertEqual(
            direct["final_checks"]["held_out"],
            {"total": 1, "passed": 0, "failed": 0, "timeout": 1},
        )
        self.assertEqual(direct["final_checks"]["criteria"]["passed"], 1)
        self.assertTrue(result["validation"]["valid"])


class OptInAndRunnerTests(unittest.TestCase):
    def test_live_evidence_requires_explicit_opt_in_and_command_runner(self):
        task = average_task()
        service = ScriptedService(average_plans())
        for kind in ("live_local_service", "hosted_coding_observation"):
            with self.subTest(kind=kind):
                with self.assertRaises(HarnessError) as caught:
                    run_comparison(tasks=[task], runner=service, evidence_kind=kind)
                self.assertEqual(caught.exception.code, "live_opt_in_required")
                with self.assertRaises(HarnessError) as caught:
                    run_comparison(tasks=[task], evidence_kind=kind, opt_in_live=True)
                self.assertEqual(caught.exception.code, "runner_required")
                with self.assertRaises(HarnessError) as caught:
                    run_comparison(
                        tasks=[task],
                        runner=service,
                        evidence_kind=kind,
                        opt_in_live=True,
                    )
                self.assertEqual(caught.exception.code, "invalid_runner")
        with self.assertRaises(HarnessError) as caught:
            run_comparison(tasks=[task], runner=service, evidence_kind="live")
        self.assertEqual(caught.exception.code, "invalid_evidence_kind")

    def test_live_local_and_hosted_evidence_kinds_stay_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = write_executable(
                tmp,
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({\n"
                "    'changes': {'calculator.py': 'def average(values):\\n"
                "    return sum(values) / len(values)\\n'},\n"
                "    'receipts': [],\n"
                "    'usage': [],\n"
                "}))\n",
            )
            for kind in ("live_local_service", "hosted_coding_observation"):
                with self.subTest(kind=kind):
                    result = run_comparison(
                        tasks=[average_task()],
                        runner=CommandRunner(script, timeout=10),
                        evidence_kind=kind,
                        opt_in_live=True,
                        check_timeout=5,
                    )
                    self.assertTrue(result["validation"]["valid"])
                    self.assertEqual(result["evidence_kind"], kind)
                    self.assertEqual(result["runner"], "operator_command")
                    self.assertEqual(
                        result["evidence"]["tasks"][0]["evidence_kind"], kind
                    )
                    group = result["validation"]["summaries"][kind]["routine_coding"]
                    self.assertEqual(group["tasks"], 1)
                    self.assertEqual(group["paired_tasks"], 1)
                    for other in EVIDENCE_KINDS:
                        if other != kind:
                            self.assertEqual(
                                result["validation"]["summaries"][other][
                                    "routine_coding"
                                ]["tasks"],
                                0,
                            )

    def test_command_runner_uses_isolated_environment_and_passed_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = write_executable(
                root,
                "import json, os, sys\n"
                "payload = json.loads(sys.stdin.read())\n"
                f"base = {str(root)!r}\n"
                "with open(os.path.join(base, 'runner-' + payload['arm'] + '.json'),\n"
                "          'w', encoding='utf-8') as handle:\n"
                "    json.dump({'payload': payload, 'env': dict(os.environ),\n"
                "               'cwd': os.getcwd()}, handle)\n"
                "print(json.dumps({\n"
                "    'changes': {'notes.py': 'VALUE = 2\\n'},\n"
                "    'receipts': [],\n"
                "    'usage': [],\n"
                "}))\n",
            )
            task = Task(
                task_id="runner-task",
                scenario="exact_edits",
                prompt="Set VALUE in notes.py to 2.",
                files={"notes.py": "VALUE = 1\n"},
                criteria=(
                    Check("value", "import notes\nassert notes.VALUE == 2\n"),
                ),
                held_out=(
                    Check("type", "import notes\nassert type(notes.VALUE) is int\n"),
                ),
            )
            runner = CommandRunner(
                script,
                pass_env=("HARNESS_EXTRA",),
                timeout=10,
                environ={
                    "PATH": "/usr/bin:/bin",
                    "HARNESS_EXTRA": "forwarded",
                    "HOST_SECRET_CANARY": "DO_NOT_FORWARD",
                },
            )
            result = run_comparison(tasks=[task], runner=runner, check_timeout=5)
            self.assertTrue(result["validation"]["valid"])
            self.assertEqual(result["execution"]["outcomes"]["present"], 2)
            direct = json.loads(
                (root / "runner-direct.json").read_text(encoding="utf-8")
            )
            orchestrated = json.loads(
                (root / "runner-orchestrated.json").read_text(encoding="utf-8")
            )
            for data, arm in ((direct, "direct"), (orchestrated, "orchestrated")):
                with self.subTest(arm=arm):
                    env = data["env"]
                    payload = data["payload"]
                    expected = {
                        "PATH",
                        "HOME",
                        "TMPDIR",
                        "LANG",
                        "LC_ALL",
                        "HARNESS_EXTRA",
                    }
                    self.assertLessEqual(expected, set(env))
                    self.assertLessEqual(
                        set(env), expected | {"__PYVENV_LAUNCHER__"} | ({"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set())
                    )
                    self.assertEqual(env["PATH"], "/usr/bin:/bin")
                    self.assertEqual(env["HARNESS_EXTRA"], "forwarded")
                    self.assertEqual(env["LANG"], "C")
                    self.assertEqual(env["LC_ALL"], "C")
                    self.assertNotIn("HOST_SECRET_CANARY", env)
                    workspace = Path(data["cwd"]).resolve()
                    home = Path(env["HOME"]).resolve()
                    temp = Path(env["TMPDIR"]).resolve()
                    self.assertEqual(home, workspace.parent / "runner-home")
                    self.assertEqual(temp, workspace.parent / "runner-temp")
                    self.assertFalse(workspace.exists())
                    self.assertEqual(payload["task_id"], "runner-task")
                    self.assertEqual(payload["arm"], arm)
                    self.assertEqual(payload["prompt"], task.prompt)
                    self.assertEqual(payload["starting_files"], ["notes.py"])
                    self.assertNotIn("VALUE = 1", json.dumps(payload))
            self.assertNotEqual(direct["cwd"], orchestrated["cwd"])

    def test_command_runner_rejects_missing_environment_and_invalid_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = write_executable(
                root,
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'changes': {}, 'receipts': [], 'usage': []}))\n",
            )
            runner = CommandRunner(
                script,
                pass_env=("DELIVERY_HARNESS_ABSENT",),
                environ={"PATH": "/usr/bin:/bin"},
            )
            result = run_comparison(tasks=[average_task()], runner=runner)
            self.assertTrue(result["validation"]["valid"])
            self.assertEqual(result["execution"]["outcomes"]["missing"], 2)
            self.assertEqual(
                [item["error"] for item in result["executions"]],
                ["environment_unavailable", "environment_unavailable"],
            )
            for command in ("relative/runner", str(root / "absent")):
                with self.subTest(command=command):
                    with self.assertRaises(HarnessError) as caught:
                        CommandRunner(command)
                    self.assertEqual(caught.exception.code, "runner_unavailable")
            with self.assertRaises(HarnessError) as caught:
                CommandRunner(script, timeout=0)
            self.assertEqual(caught.exception.code, "invalid_runner_timeout")

    def test_task_validation_rejects_unsafe_paths_and_overlap(self):
        base = average_task()
        runner = lambda request: ArmOutcome(changes={})
        for files in (
            {"../escape.py": "x"},
            {"/absolute.py": "x"},
            {"_delivery_check.py": "x"},
            {"nested/_delivery_check.py": "x"},
        ):
            task = Task(
                task_id="unsafe",
                scenario="routine_coding",
                prompt=base.prompt,
                files=files,
                criteria=base.criteria,
                held_out=base.held_out,
            )
            with self.subTest(files=files):
                with self.assertRaises(HarnessError) as caught:
                    run_comparison(tasks=[task], runner=runner)
                self.assertEqual(caught.exception.code, "invalid_starting_files")
        with self.assertRaises(HarnessError) as caught:
            run_comparison(tasks=[base, base], runner=runner)
        self.assertEqual(caught.exception.code, "duplicate_task_id")
        with self.assertRaises(HarnessError) as caught:
            run_comparison(
                tasks=[base],
                runner=runner,
                development_examples=["calc/criterion/mean"],
            )
        self.assertEqual(caught.exception.code, "development_overlap")
        with self.assertRaises(HarnessError) as caught:
            run_comparison(tasks=[], runner=runner)
        self.assertEqual(caught.exception.code, "tasks_required")
        with self.assertRaises(HarnessError) as caught:
            run_comparison(tasks=[base], runner=runner, check_timeout=0)
        self.assertEqual(caught.exception.code, "invalid_check_timeout")


class CliTests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            capture_output=True,
            timeout=90,
            check=False,
        )

    def test_default_cli_writes_private_report_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "report.json"
            completed = self.cli("--output", str(output))
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads(completed.stdout)
            self.assertTrue(report["validation"]["valid"])
            self.assertEqual(report["evidence_kind"], "scripted_fixture")
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            self.assertEqual(
                output.read_text(encoding="utf-8"),
                completed.stdout.decode("utf-8"),
            )
            self.assertNotIn(b"Make average(values)", completed.stdout)
            self.assertNotIn(b"def average(values)", completed.stdout)
            before = output.read_bytes()
            again = self.cli("--output", str(output))
            self.assertEqual(again.returncode, 2)
            self.assertEqual(again.stdout, b"")
            self.assertIn(b"output_unavailable", again.stderr)
            self.assertEqual(output.read_bytes(), before)

    def test_cli_refuses_live_modes_without_opt_in_or_runner(self):
        for args, reason in (
            (("--opt-in-live",), b"unexpected_live_option"),
            (("--runner", "/bin/true"), b"unexpected_live_option"),
            (("--live-local",), b"live_opt_in_required"),
            (("--hosted",), b"live_opt_in_required"),
            (("--live-local", "--opt-in-live"), b"runner_unavailable"),
            (
                ("--hosted", "--opt-in-live", "--runner", "/nonexistent/runner"),
                b"runner_unavailable",
            ),
            (("--check-timeout", "0"), b"check timeout out of range"),
        ):
            with self.subTest(args=args):
                completed = self.cli(*args)
                self.assertEqual(completed.returncode, 2)
                self.assertEqual(completed.stdout, b"")
                self.assertIn(reason, completed.stderr)

    def test_cli_live_mode_requires_operator_command_and_labels_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = write_executable(
                tmp,
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'changes': {}, 'receipts': [], 'usage': []}))\n",
            )
            completed = self.cli(
                "--hosted", "--opt-in-live", "--runner", str(script)
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads(completed.stdout)
            self.assertTrue(report["validation"]["valid"])
            self.assertEqual(report["evidence_kind"], "hosted_coding_observation")
            self.assertEqual(report["runner"], "operator_command")
            self.assertTrue(
                all(
                    task["evidence_kind"] == "hosted_coding_observation"
                    for task in report["evidence"]["tasks"]
                )
            )
            self.assertNotIn(b"Make average(values)", completed.stdout)
            self.assertNotIn(b"def average(values)", completed.stdout)


if __name__ == "__main__":
    unittest.main()
