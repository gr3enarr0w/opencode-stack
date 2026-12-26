"""Exercise the recorder with disposable commands, never real services."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from . import verification_record
else:
    import verification_record

record = verification_record.record

FAKE = r'''
import json
import os
from pathlib import Path
import sys

name = Path(sys.argv[0]).name
args = sys.argv[1:]
settings = ("OPENCODE_TEST_GATEWAY", "OPENCODE_TEST_MODEL", "OPENCODE_TEST_KEY")
key = "scoped-secret-27"
endpoint = "https://private.example/v1"
model = "private-paid-alias"
if "hosted_probe.py" not in " ".join(args):
    assert not any(setting in os.environ for setting in settings)
if name == "git":
    if args[0] == "rev-parse":
        print("a" * 40)
        print("b" * 40)
    elif os.getenv("FAKE_DIRTY") or Path("changed").exists():
        print("?? private-filename")
    raise SystemExit(0)
if args == ["--version"]:
    version = {"python": "Python 3.12.5", "node": "v22.11.0", "opencode": "1.2.3",
               "engram": "1.0.0"}[name]
    print(version if name != os.getenv("FAKE_NOISY_VERSION") else f"{version}\n{key}")
    raise SystemExit(0)
if name == "python" and args[:2] == ["-B", "-c"]:
    if "default_binary" in args[2]:
        print("bin/opencode")
    else:
        print(os.getenv("FAKE_LITELLM", "1.113.4"))
    raise SystemExit(0)

stage = {"cli_regressions.py": "cli", "test_engram_form_integration.py": "live",
         "diagnose_mini.py": "overlap", "hosted_probe.py": "hosted"}[Path(args[1]).name] if name == "python" else "offline"
if stage == "offline":
    assert name == "test.sh" and not args
if stage != "offline":
    assert os.environ["OPENCODE_TEST_BINARY"] == str(Path.cwd() / "bin/opencode")
if stage == "live":
    assert not args[2:]
    assert os.environ["ENGRAM_TEST_BINARY"] == str(Path.cwd() / "bin/engram")
if stage == "hosted":
    assert os.environ[settings[2]] == key and not any(s in os.environ for s in settings[:2])
    assert args[2:] == ["--endpoint", endpoint, "--model", model, "--key-env", settings[2],
                       "--binary", os.environ["OPENCODE_TEST_BINARY"]]
with Path("calls").open("a") as log:
    log.write(json.dumps(stage) + "\n")
print(key, endpoint, model, "private child output")
print(key, endpoint, model, "private error output", file=sys.stderr)
if stage == "overlap":
    assert args[2:] == ["--overlap-suites", "--binary", os.environ["OPENCODE_TEST_BINARY"]]
    case = os.getenv("FAKE_OVERLAP")
    for suite in (1, 2):
        if suite == 1 and case == "missing":
            continue
        sessions = [dict(session=i, mode=mode, exit=0, visible_turns_verified=True, output=key)
                    for i, mode in enumerate(["interactive"] * 4 + ["mini", "mini-stream"], 1)]
        code = 0
        if suite == 1:
            if case == "duplicate":
                sessions[-1] = sessions[-2]
            if case == "unverified":
                sessions[-1]["visible_turns_verified"] = False
            if case == "skipped":
                sessions[-1]["exit"] = "skipped"
            if case == "timeout":
                code = "timeout"
                sessions = sessions[:2]
            if case in ("failure", "missing-reply"):
                code = 17
                frame = dict.fromkeys(("started_ms", "elapsed_ms", "reads", "eof", "raw_bytes",
                                       "stripped_bytes", "raw_hits", "stripped_hits", "prior_summaries",
                                       "later_summaries", "rows", "columns", "turn"), 1)
                frame["private"] = "private frame text"
                sessions[-1].update(exit=17, visible_turns_verified=False, frame=frame)
                if case == "missing-reply":
                    frame.update(elapsed_ms=45_001, reads=2, eof=0, raw_bytes=20, stripped_bytes=12,
                                 raw_hits=0, stripped_hits=0, prior_summaries=0, later_summaries=0,
                                 rows=36, columns=120, read_tail=[[50, 8], [44_990, 12]],
                                 screen_reply_seen=True)
                    sessions[-1].update(missing_reply=True, received=True, committed=True)
                else:
                    sessions[-1]["missing_summary"] = True
        print(json.dumps(dict(group="overlap-suites", suite=suite, exit=code, sessions=sessions,
                              elapsed_s=1.25, private_path=os.getcwd())))
    print(json.dumps(dict(group="overlap-suites", summary=True)))
if stage == os.getenv("FAKE_MUTATE"):
    Path("changed").touch()
if stage == os.getenv("FAKE_FAIL"):
    raise SystemExit(17)
'''


class OverlapRecordCheckTest(unittest.TestCase):
    def setUp(self):
        snapshot = {"head": "a" * 40, "head_tree": "b" * 40, "dirty": False}
        passed = verification_record.outcome("passed", code=0)
        self.report = {
            "schema_version": 1, "exit_code": 0, "first_failure": None,
            "tree": {"before": dict(snapshot), "after": dict(snapshot)},
            "versions": {"opencode": "2.6.7"},
            "stages": {"tree": passed, "tree_check": passed, "cli_overlap": {
                **passed, "first_failed_suite": None,
                "runs": [dict(passed, suite=i, sessions=[
                    {"session": j, "mode": mode, "exit_code": 0, "visible_turns_verified": True,
                     "missing_reply": False, "missing_summary": False}
                    for j, mode in enumerate(verification_record.SUITE_MODES, 1)
                ]) for i in (1, 2)],
            }},
        }

    def test_complete_record_is_limited_to_diagnostic_overlap(self):
        result = verification_record.check_overlap_record(self.report)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["not_established"], [
            "full_suite_live_overlap", "hosted_provider", "intermittent_failure_cause", "release_signoff",
        ])

    def test_successful_suites_do_not_fill_missing_metadata(self):
        self.report["versions"]["opencode"] = None
        self.report["tree"]["after"].pop("head_tree")
        result = verification_record.check_overlap_record(self.report)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["gaps"], ["tree_identity_unrecorded", "opencode_version_unrecorded"])

    def test_dirty_or_changed_tree_is_not_bound_to_a_revision(self):
        self.report["tree"]["before"]["dirty"] = True
        self.report["tree"]["after"]["dirty"] = True
        self.report["tree"]["after"]["head"] = "c" * 40
        self.assertEqual(verification_record.check_overlap_record(self.report)["gaps"],
                         ["tree_dirty", "tree_identity_changed"])

    def test_passing_status_alone_does_not_establish_both_suite_outcomes(self):
        stage = self.report["stages"]["cli_overlap"]
        stage["runs"][1]["suite"] = 1
        self.assertEqual(verification_record.check_overlap_record(self.report)["gaps"],
                         ["overlap_suites_not_verified"])

    def test_non_overlap_record_is_not_upgraded_by_live_or_hosted_outcomes(self):
        stages = self.report["stages"]
        stages["cli_concurrent"] = stages.pop("cli_overlap")
        stages["live_engram_strands"] = stages["hosted"] = verification_record.outcome("passed", code=0)
        self.assertEqual(verification_record.check_overlap_record(self.report)["gaps"],
                         ["overlap_suites_not_verified"])

    def test_session_evidence_cannot_be_omitted_from_a_passing_suite(self):
        sessions = self.report["stages"]["cli_overlap"]["runs"][0]["sessions"]
        sessions[-1]["visible_turns_verified"] = False
        self.assertEqual(verification_record.check_overlap_record(self.report)["gaps"],
                         ["overlap_suites_not_verified"])

    def test_failed_record_is_not_upgraded_by_passing_suite_rows(self):
        self.report["exit_code"] = 17
        self.assertEqual(verification_record.check_overlap_record(self.report)["gaps"],
                         ["record_not_passed"])

    def test_unsupported_schema_is_an_input_error(self):
        for value in (None, [], {"schema_version": True}, {"schema_version": 2}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                verification_record.check_overlap_record(value)


class VerificationRecordTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for path in [*(bin_dir / name for name in ("git", "python", "node", "opencode", "engram")),
                     self.root / "test.sh"]:
            path.write_text(f"#!{sys.executable}\n{FAKE}", encoding="ascii")
            path.chmod(0o700)
        (self.root / "gateway").mkdir()
        (self.root / "gateway/provider_profiles.py").touch()
        self.env = {
            "PATH": str(bin_dir), "HOME": str(self.root), "OPENCODE_STACK_TEST_PYTHON": "python",
            "OPENCODE_TEST_GATEWAY": "https://private.example/v1", "OPENCODE_TEST_MODEL": "private-paid-alias",
            "OPENCODE_TEST_KEY": "scoped-secret-27",
        }

    def calls(self):
        log = self.root / "calls"
        return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []

    def test_local_default_does_not_use_hosted_settings(self):
        report = record(self.root, self.env)
        self.assertEqual(self.calls(), ["offline", "cli", "live"])
        self.assertEqual(report["exit_code"], 0)
        self.assertIsNone(report["first_failure"])
        self.assertEqual(report["stages"]["hosted"]["reason"], "not_requested")
        self.assertEqual(report["tree"]["before"], report["tree"]["after"])
        self.assertEqual(report["tree"]["before"], {"head": "a" * 40, "head_tree": "b" * 40, "dirty": False})
        self.assertEqual(report["versions"], {"python": "3.12.5", "litellm": "1.113.4", "node": "22.11.0",
                                             "opencode": "1.2.3", "engram": "1.0.0"})

    def test_hosted_is_called_once_and_report_omits_private_values(self):
        report = record(self.root, {**self.env, "FAKE_DIRTY": "1"}, hosted=True)
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(self.calls(), ["offline", "cli", "live", "hosted"])
        self.assertTrue(report["tree"]["before"]["dirty"])
        evidence = json.dumps(report)
        for value in (*self.env.values(), "private-filename", "private child output", "private error output"):
            if value != "python":
                self.assertNotIn(value, evidence)

    def test_preserves_failure_even_when_final_tree_check_fails(self):
        report = record(self.root, {**self.env, "FAKE_FAIL": "cli", "FAKE_MUTATE": "cli"}, hosted=True)
        self.assertEqual(self.calls(), ["offline", "cli"])
        self.assertEqual(report["exit_code"], 17)
        self.assertEqual(report["first_failure"], "cli_concurrent")
        self.assertEqual(report["stages"]["cli_concurrent"]["status"], "failed")
        self.assertEqual(report["stages"]["live_engram_strands"]["status"], "skipped")
        self.assertEqual(report["stages"]["hosted"]["reason"], "blocked_by_earlier_stage")
        self.assertEqual(report["stages"]["tree_check"]["reason"], "tree_state_changed")

    def test_unrecognized_version_output_is_not_retained(self):
        report = record(self.root, {**self.env, "FAKE_NOISY_VERSION": "opencode"})
        self.assertEqual(report["exit_code"], 0)
        self.assertIsNone(report["versions"]["opencode"])
        self.assertNotIn(self.env["OPENCODE_TEST_KEY"], json.dumps(report))

    def test_missing_profile_generator_blocks_cli(self):
        (self.root / "gateway/provider_profiles.py").unlink()
        report = record(self.root, self.env)
        self.assertEqual(self.calls(), ["offline"])
        self.assertEqual(report["first_failure"], "cli_concurrent")
        self.assertEqual(report["stages"]["cli_concurrent"]["missing"], ["provider_profile_generator"])
        self.assertEqual(report["stages"]["hosted"]["reason"], "not_requested")

    def test_live_failure_is_not_a_missing_dependency_or_a_skip(self):
        report = record(self.root, {**self.env, "FAKE_FAIL": "live"}, hosted=True)
        self.assertEqual(self.calls(), ["offline", "cli", "live"])
        self.assertEqual(report["exit_code"], 17)
        self.assertEqual(report["first_failure"], "live_engram_strands")
        self.assertEqual(report["stages"]["live_engram_strands"]["status"], "failed")
        self.assertEqual(report["stages"]["hosted"]["reason"], "blocked_by_earlier_stage")

    def test_missing_engram_blocks_hosted(self):
        (self.root / "bin/engram").unlink()
        report = record(self.root, self.env, hosted=True)
        self.assertEqual(self.calls(), ["offline", "cli"])
        self.assertEqual(report["exit_code"], 2)
        self.assertEqual(report["first_failure"], "live_engram_strands")
        stage = report["stages"]["live_engram_strands"]
        self.assertEqual(stage["status"], "missing_dependency")
        self.assertEqual(stage["missing"], ["engram"])

    def test_wrong_litellm_pin_stops_before_offline_suite(self):
        report = record(self.root, {**self.env, "FAKE_LITELLM": "1.0.0"})
        self.assertEqual(self.calls(), [])
        self.assertEqual(report["stages"]["offline"]["missing"], ["pinned_litellm"])
        self.assertEqual(report["versions"]["litellm"], "1.0.0")

    def test_missing_hosted_key_does_not_attempt_request(self):
        report = record(self.root, {**self.env, "OPENCODE_TEST_KEY": ""}, hosted=True)
        self.assertEqual(self.calls(), ["offline", "cli", "live"])
        self.assertEqual(report["exit_code"], 2)
        self.assertEqual(report["stages"]["hosted"]["missing"], ["OPENCODE_TEST_KEY"])

    def test_command_writes_only_json_and_returns_first_failure(self):
        script = self.root / "gateway/verification_record.py"
        shutil.copyfile(verification_record.__file__, script)
        result = subprocess.run(
            [sys.executable, "-B", script], env={**self.env, "FAKE_FAIL": "offline"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 17)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["first_failure"], "offline")
        self.assertEqual(report["exit_code"], result.returncode)
        self.assertEqual(self.calls(), ["offline"])

    def test_overlap_opt_in_records_both_suites_without_hosted_settings(self):
        script = self.root / "gateway/verification_record.py"
        shutil.copyfile(verification_record.__file__, script)
        result = subprocess.run(
            [sys.executable, "-B", script, "--overlap-suites"], env=self.env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(self.calls(), ["overlap"])
        self.assertEqual(report["stages"]["hosted"]["reason"], "not_requested")
        self.assertIsNone(report["first_failure"])
        runs = report["stages"]["cli_overlap"]["runs"]
        self.assertEqual([(r["suite"], r["status"], r["elapsed_ms"]) for r in runs],
                         [(1, "passed", 1250), (2, "passed", 1250)])
        for run in runs:
            self.assertEqual([s["session"] for s in run["sessions"]], list(range(1, 7)))
            self.assertTrue(all(s["visible_turns_verified"] for s in run["sessions"]))
        for private in (str(self.root), self.env["OPENCODE_TEST_KEY"], "private child output"):
            self.assertNotIn(private, result.stdout)

        saved = self.root / "overlap.json"
        check = [sys.executable, "-B", script, "--check-overlap-record", saved]
        for expected, gaps in ((0, []), (1, ["opencode_version_unrecorded"])):
            with self.subTest(exit_code=expected):
                saved.write_text(json.dumps(report), encoding="utf-8")
                result = subprocess.run(check, env=self.env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stderr, "")
                checked = json.loads(result.stdout)
                self.assertEqual(checked["exit_code"], expected)
                self.assertEqual(checked["gaps"], gaps)
                self.assertIn("release_signoff", checked["not_established"])
                report["versions"]["opencode"] = None
        saved.write_text("malformed private input", encoding="utf-8")
        result = subprocess.run(check, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("malformed private input", result.stderr)
        self.assertEqual(self.calls(), ["overlap"])

    def test_overlap_rejects_missing_duplicate_or_skipped_evidence_even_on_zero_exit(self):
        for case, reason in (("missing", "missing_suite_evidence"), ("duplicate", "incomplete_session_evidence"),
                             ("unverified", "session_not_verified"), ("skipped", "session_not_verified"),
                             ("timeout", "suite_timeout")):
            with self.subTest(case=case):
                (self.root / "calls").unlink(missing_ok=True)
                report = record(self.root, {**self.env, "FAKE_OVERLAP": case}, overlap_suites=True)
                self.assertEqual(self.calls(), ["overlap"])
                self.assertEqual(report["exit_code"], 1)
                self.assertEqual(report["first_failure"], "cli_overlap")
                stage = report["stages"]["cli_overlap"]
                self.assertEqual(stage["reason"], "overlap_evidence_failed")
                self.assertEqual(stage["runs"][0]["reason"], reason)
                self.assertEqual(stage["runs"][1]["status"], "passed")

    def test_overlap_projection_retains_redacted_read_tail(self):
        frame = dict(started_ms=1, elapsed_ms=45_001, reads=2, eof=0, raw_bytes=20,
                     stripped_bytes=12, raw_hits=0, stripped_hits=0, prior_summaries=0,
                     later_summaries=0, rows=36, columns=120, turn=1)
        tail = [[50, 8], [44_990, 12]]

        def project(**extras):
            row = dict(group="overlap-suites", suite=1, exit=1, sessions=[
                dict(session=5, mode="mini", exit=1, frame=dict(frame, **extras)),
            ])
            return verification_record.overlap_runs(json.dumps(row).encode())[0]["sessions"][0]["frame"]

        self.assertEqual(project(read_tail=tail, screen_reply_seen=True, private="private PTY text"),
                         dict(frame, read_tail=tail, screen_reply_seen=True))
        self.assertEqual(project(screen_reply_seen=False), dict(frame, screen_reply_seen=False))
        self.assertEqual(project(screen_reply_seen="private PTY text"), frame)
        self.assertEqual(project(), frame)
        for invalid in (
            [[50, 8], [44_990, "private PTY text"]],  # Non-numeric payload.
            [[50, 8], [45_002, 12]],  # Read after the recorded wait.
            [[50, 8], [44_990, 11]],  # Sizes do not account for all bytes read.
        ):
            with self.subTest(tail=invalid):
                self.assertEqual(project(read_tail=invalid), frame)

    def test_overlap_cli_retains_screen_replay_without_passing_failed_turn(self):
        script = self.root / "gateway/verification_record.py"
        shutil.copyfile(verification_record.__file__, script)
        result = subprocess.run(
            [sys.executable, "-B", script, "--overlap-suites"],
            env={**self.env, "FAKE_OVERLAP": "missing-reply", "FAKE_FAIL": "overlap"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 17)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.calls(), ["overlap"])
        report = json.loads(result.stdout)
        self.assertEqual(report["first_failure"], "cli_overlap")
        failed, peer = report["stages"]["cli_overlap"]["runs"]
        self.assertEqual((failed["status"], peer["status"]), ("failed", "passed"))
        session = failed["sessions"][-1]
        self.assertEqual((session["mode"], session["exit_code"]), ("mini-stream", 17))
        self.assertTrue(session["received"] and session["committed"] and session["missing_reply"])
        self.assertFalse(session["visible_turns_verified"])
        self.assertNotIn("private frame text", result.stdout)
        self.assertEqual(session["frame"].get("read_tail"), [[50, 8], [44_990, 12]])
        self.assertIs(session["frame"].get("screen_reply_seen"), True)

    def test_overlap_keeps_native_failure_and_peer_after_failed_tree_check(self):
        report = record(self.root, {**self.env, "FAKE_OVERLAP": "failure", "FAKE_FAIL": "overlap",
                                   "FAKE_MUTATE": "overlap"}, overlap_suites=True)
        self.assertEqual(self.calls(), ["overlap"])
        self.assertEqual(report["first_failure"], "cli_overlap")
        self.assertEqual(report["exit_code"], 17)
        self.assertEqual(report["stages"]["tree_check"]["reason"], "tree_state_changed")
        stage = report["stages"]["cli_overlap"]
        self.assertEqual(stage["first_failed_suite"], 1)
        first, peer = stage["runs"]
        self.assertEqual(first["exit_code"], 17)
        self.assertTrue(first["sessions"][-1]["missing_summary"])
        self.assertEqual(first["sessions"][-1]["frame"]["turn"], 1)
        self.assertNotIn("private frame text", json.dumps(report))
        self.assertEqual(peer["status"], "passed")

    def test_native_overlap_interface_isolates_and_overlaps_suite_workers(self):
        # Use the actual diagnostic orchestrator with a stand-in for the native suite.
        source = Path(verification_record.__file__).with_name("opencode") / "diagnose_mini.py"
        driver = self.root / source.name
        shutil.copyfile(source, driver)
        ready_dir = self.root / "suite-readiness"
        ready_dir.mkdir()
        self.addCleanup(shutil.rmtree, ready_dir)
        (self.root / "test_cli_ux.py").write_text(
            "MINI_READ_TAIL = 8\nPTY_READ_SIZE = 65536\ndef gateway_session(): pass\n"
        )
        (self.root / "test_parallel_cli.py").write_text('''
import os
from pathlib import Path
import time

root = Path.cwd()
assert Path(os.environ["TMPDIR"]) == root
for key in "HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME".split():
    assert Path(os.environ[key]) == root / key.lower()
    assert not list(Path(os.environ[key]).iterdir())
assert "OPENCODE_FIXTURE_GATEWAY" not in os.environ
assert "OPENCODE_TEST_KEY" not in os.environ
# Neither worker can pass until both distinct working directories have arrived.
ready = Path(__file__).parent / "suite-readiness"
(ready / (root.name + ".ready")).touch()
for _ in range(250):
    if len(list(ready.glob("*.ready"))) == 2:
        break
    time.sleep(0.02)
else:
    raise SystemExit("suite workers did not overlap")
for index in range(1, 7):
    print(f"Session {index}: exit 0\\nPASS: LiteLLM light and deep tiers")
''')
        result = subprocess.run(
            [sys.executable, "-B", driver, "--overlap-suites", "--binary", self.root / "bin/opencode"],
            env={**self.env, "TMPDIR": str(self.root), "OPENCODE_FIXTURE_GATEWAY": "inherited"},
            capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([run["status"] for run in verification_record.overlap_runs(result.stdout)],
                         ["passed", "passed"])
        self.assertEqual(len(list(ready_dir.glob("opencode-suite-*.ready"))), 2)
        self.assertEqual(list(self.root.glob("opencode-suite-*")), [])

    def test_overlap_and_hosted_are_mutually_exclusive(self):
        with self.assertRaises(ValueError):
            record(self.root, self.env, hosted=True, overlap_suites=True)
        self.assertEqual(self.calls(), [])

    def test_hosted_failure_is_not_retried(self):
        report = record(self.root, {**self.env, "FAKE_FAIL": "hosted"}, hosted=True)
        self.assertEqual(self.calls(), ["offline", "cli", "live", "hosted"])
        self.assertEqual(report["exit_code"], 17)
        self.assertEqual(report["first_failure"], "hosted")


if __name__ == "__main__":
    unittest.main()
