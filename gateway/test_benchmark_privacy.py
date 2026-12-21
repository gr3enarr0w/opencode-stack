"""CLI regressions for the local manifest gate, using synthetic inputs only."""
from copy import deepcopy
import json
from pathlib import Path
import random
import subprocess
import sys
import unittest

SCRIPT = Path(__file__).with_name("benchmark_privacy.py")
RNG = random.Random(63)
MARKER = f"SYNTHETIC_MARKER_{RNG.getrandbits(64):016x}"


def fixture():
    profile = {"task_kind": "debug", "files_touched": "one", "lines_changed": "up_to_20"}
    run = {
        "independent_of_author": True,
        "synthetic_only": True,
        "automated": True,
        "test_origin": "generated_only",
        "completed_without_errors": True,
        "regression_checks": 3,
        "acceptance_checks": 3,
        "results": {
            "baseline": {"outcome": "behavior_failure", "regression_pass": 3, "acceptance_pass": 1},
            "reference": {"outcome": "pass", "regression_pass": 3, "acceptance_pass": 3},
            "alternative": {"outcome": "pass", "regression_pass": 3, "acceptance_pass": 3},
            "defective": {"outcome": "behavior_failure", "regression_pass": 2, "acceptance_pass": 3},
        },
    }
    return {
        "schema_version": 1,
        "profiles": {"workload": profile, "counterpart": profile.copy()},
        "verification": {
            "distinct_reviewers": True,
            "same_suite_and_variants": True,
            "same_case_outcomes": True,
            "runs": [run, deepcopy(run)],
        },
    }


class BenchmarkPrivacyTest(unittest.TestCase):
    def cli(self, payload, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=payload,
                              capture_output=True, timeout=5, check=False)

    def rejected(self, manifest, reason, *args, status=1):
        payload = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
        result = self.cli(payload, *args)
        self.assertEqual(result.returncode, status)
        self.assertEqual(result.stdout, b"")
        self.assertIn(reason, result.stderr)
        self.assertNotIn(MARKER.encode(), result.stderr)

    def test_accepts_only_manifest_and_prints_fixed_result(self):
        result = self.cli(json.dumps(fixture()).encode())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"accepted: manifest checks only\n")
        self.assertEqual(result.stderr, b"")

    def test_rejects_unsafe_keys_and_values_at_any_level(self):
        mutations = (
            ((), "repository", f"/{MARKER}/project", b"invalid manifest fields"),
            (("profiles", "workload"), MARKER, "one", b"invalid profile fields"),
            (("profiles", "counterpart"), "task_kind", MARKER, b"invalid profile band"),
            (("verification",), "reviewer_name", MARKER, b"invalid verification fields"),
            (("verification", "runs", 1), "token", MARKER, b"invalid verification record fields"),
            (("verification", "runs", 0, "results", "reference"), "outcome", MARKER,
             b"unexpected reference result"),
            (("verification", "runs", 0, "results", "alternative"), "log", MARKER,
             b"invalid alternative result fields"),
        )
        for path, key, value, reason in mutations:
            with self.subTest(path=path, key=key):
                manifest = fixture()
                obj = manifest
                for step in path:
                    obj = obj[step]
                obj[key] = value
                self.rejected(manifest, reason)

    def test_requires_two_matching_profiles(self):
        manifest = fixture()
        manifest["profiles"]["counterpart"]["files_touched"] = "two_to_five"
        self.rejected(manifest, b"profile bands do not match")
        del manifest["profiles"]["counterpart"]
        self.rejected(manifest, b"two profiles required")

    def test_requires_two_independent_automated_records(self):
        for field in ("distinct_reviewers", "same_suite_and_variants", "same_case_outcomes"):
            with self.subTest(field=field):
                manifest = fixture()
                manifest["verification"][field] = False
                self.rejected(manifest, b"required")
        for key, value in (("independent_of_author", False), ("synthetic_only", False),
                           ("automated", 1), ("test_origin", "hand_written"),
                           ("completed_without_errors", False)):
            with self.subTest(key=key):
                manifest = fixture()
                manifest["verification"]["runs"][1][key] = value
                self.rejected(manifest, b"required")
        for count in (0, 1, 3):
            with self.subTest(count=count):
                manifest = fixture()
                runs = manifest["verification"]["runs"]
                manifest["verification"]["runs"] = (runs * 2)[:count]
                self.rejected(manifest, b"two verification records required")

    def test_checks_each_variant_in_both_records(self):
        for index in (0, 1):
            for variant, field, value in (
                ("baseline", "regression_pass", 2),
                ("baseline", "acceptance_pass", 3),
                ("reference", "acceptance_pass", 2),
                ("alternative", "regression_pass", 2),
                ("defective", "regression_pass", 3),
                ("defective", "outcome", "patch_timeout"),
                ("defective", "outcome", "invalid_patch"),
            ):
                with self.subTest(index=index, variant=variant, field=field, value=value):
                    manifest = fixture()
                    manifest["verification"]["runs"][index]["results"][variant][field] = value
                    self.rejected(manifest, f"unexpected {variant} result".encode())
            manifest = fixture()
            del manifest["verification"]["runs"][index]["results"]["alternative"]
            self.rejected(manifest, b"all four variant results required")

    def test_rejects_differing_runs_even_when_both_pass_policy(self):
        manifest = fixture()
        manifest["verification"]["runs"][1]["results"]["baseline"]["acceptance_pass"] = 2
        self.rejected(manifest, b"verification records disagree")

    def test_rejects_invalid_numeric_types_and_ranges(self):
        for value in (True, 3.0, "3", 0, 33):
            with self.subTest(value=value):
                manifest = fixture()
                manifest["verification"]["runs"][0]["acceptance_checks"] = value
                self.rejected(manifest, b"invalid check totals")
        for value in (True, 3.0, -1, 4):
            with self.subTest(value=value):
                manifest = fixture()
                manifest["verification"]["runs"][0]["results"]["reference"]["regression_pass"] = value
                self.rejected(manifest, b"invalid reference pass counts")
        for value in (True, 1.0, 2):
            with self.subTest(version=value):
                manifest = fixture()
                manifest["schema_version"] = value
                self.rejected(manifest, b"unsupported schema version")

    def test_rejects_ambiguous_malformed_and_oversized_json_without_echoing(self):
        self.rejected(f'{{"{MARKER}":0,"{MARKER}":1}}'.encode(), b"duplicate JSON field")
        raw = json.dumps(fixture()).encode()
        duplicate = raw.replace(b'"regression_pass": 3', b'"regression_pass": 0, "regression_pass": 3', 1)
        self.rejected(duplicate, b"duplicate JSON field")
        self.rejected(b'{"schema_version":NaN}', b"non-finite JSON number")
        self.rejected(f'{{"{MARKER}"'.encode(), b"invalid JSON")
        self.rejected(b"\xff", b"invalid JSON")
        self.rejected(raw + b" " * 8192, b"manifest exceeds size limit")

    def test_does_not_accept_a_path_argument(self):
        self.rejected(b"", b"usage:", f"/{MARKER}/manifest.json", status=2)


if __name__ == "__main__":
    unittest.main()
