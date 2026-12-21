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
         "hosted_probe.py": "hosted"}[Path(args[1]).name] if name == "python" else "offline"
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
if stage == os.getenv("FAKE_MUTATE"):
    Path("changed").touch()
if stage == os.getenv("FAKE_FAIL"):
    raise SystemExit(17)
'''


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

    def test_hosted_failure_is_not_retried(self):
        report = record(self.root, {**self.env, "FAKE_FAIL": "hosted"}, hosted=True)
        self.assertEqual(self.calls(), ["offline", "cli", "live", "hosted"])
        self.assertEqual(report["exit_code"], 17)
        self.assertEqual(report["first_failure"], "hosted")


if __name__ == "__main__":
    unittest.main()
