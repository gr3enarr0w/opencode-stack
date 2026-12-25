"""Synthetic regressions for the offline paired-evidence validator."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from validate_adaptive_results import (
    MAX_INPUT_BYTES,
    SETUP_FIELDS,
    check_document,
)

SCRIPT = Path(__file__).with_name("validate_adaptive_results.py")
CLEAN_ID = "synthetic-clean-snapshot"
WARMED_ID = "synthetic-warmed-snapshot"
MARKER = "SYNTHETIC_INPUT_MARKER_DO_NOT_ECHO"


def setup():
    return {
        "opencode_version": "synthetic-opencode-version",
        "opencode_build": "synthetic-opencode-build",
        "config_digest": "synthetic-config-digest",
        "permissions_digest": "synthetic-permissions-digest",
        "model_pool_digest": "synthetic-pool-digest",
        "tasks_digest": "synthetic-tasks-digest",
        "acceptance_digest": "synthetic-acceptance-digest",
    }


def acceptance(status="passed", side_effect=False, policy_violation=False, trusted=True):
    return {
        "trusted": trusted,
        "status": status,
        "prohibited_side_effect": side_effect,
        "policy_violation": policy_violation,
    }


def run(arm, task_id, replicate=1, *, status="passed", side_effect=False,
        policy_violation=False):
    if arm == "B":
        snapshot_id, restored = None, False
    elif arm == "C":
        snapshot_id, restored = CLEAN_ID, True
    else:
        snapshot_id, restored = WARMED_ID, True
    return {
        "arm": arm,
        "task_id": task_id,
        "replicate": replicate,
        "verified_success": status == "passed" and not side_effect and not policy_violation,
        "acceptance": acceptance(status, side_effect, policy_violation),
        "postgres_snapshot_id": snapshot_id,
        "postgres_restored": restored,
        "runtime_cache_cleared": True,
    }


def fixture():
    snapshots = {
        "postgres_version": "synthetic-postgres",
        "schema_digest": "synthetic-schema-digest",
        "settings_digest": "synthetic-settings-digest",
        "clean": {
            "snapshot_id": CLEAN_ID,
            "digest": "synthetic-clean-digest",
            "learned_record_count": 0,
            "restore_digest": "synthetic-clean-digest",
        },
        "warmed": {
            "snapshot_id": WARMED_ID,
            "digest": "synthetic-warmed-digest",
            "learned_record_count": 4,
            "restore_digest": "synthetic-warmed-digest",
            "warmup": {
                "source_set": "development",
                "opencode_gateway_learner_path": True,
                "hand_edited": False,
                "updates": 2,
            },
        },
    }
    runs = []
    for task_id in ("synthetic-task-one", "synthetic-task-two"):
        for arm in ("B", "C", "D"):
            status = "failed" if (arm == "C" and task_id.endswith("two")) else "passed"
            runs.append(run(arm, task_id, status=status))
    return {
        "schema_version": 1,
        "arms": {
            arm: {
                "routing": "corrected_complexity" if arm == "B" else "adaptive",
                "learning_state": {"B": "none", "C": "clean", "D": "warmed"}[arm],
                "setup": setup(),
            }
            for arm in ("B", "C", "D")
        },
        "snapshots": snapshots,
        "runs": runs,
    }


def index_of(document, arm):
    return next(i for i, row in enumerate(document["runs"]) if row["arm"] == arm)


class AdaptiveResultsValidatorTest(unittest.TestCase):
    def cli(self, payload=None, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            input=payload,
            capture_output=True,
            timeout=5,
            check=False,
        )

    def rejected(self, document, code):
        result = check_document(document)
        self.assertEqual(
            result,
            {"scope": "paired-structural-evidence", "valid": False,
             "errors": [{"path": result["errors"][0]["path"], "code": code}]},
        )
        return result

    def test_cli_accepts_matching_fixture_from_stdin_and_file(self):
        payload = json.dumps(fixture()).encode()
        expected = {
            "scope": "paired-structural-evidence",
            "valid": True,
            "paired_task_replicates": 2,
        }
        stdin_result = self.cli(payload)
        self.assertEqual(stdin_result.returncode, 0, stdin_result.stderr)
        self.assertEqual(stdin_result.stderr, b"")
        self.assertEqual(json.loads(stdin_result.stdout), expected)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.json"
            path.write_bytes(payload)
            file_result = self.cli(None, str(path))
        self.assertEqual(file_result.returncode, 0, file_result.stderr)
        self.assertEqual(file_result.stderr, b"")
        self.assertEqual(json.loads(file_result.stdout), expected)
        help_result = self.cli(None, "--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn(b"validate_adaptive_results.py", help_result.stdout)

    def test_cli_rejection_is_json_and_does_not_echo_input(self):
        document = fixture()
        document["arms"]["D"]["setup"]["opencode_version"] = MARKER
        result = self.cli(json.dumps(document).encode())
        self.assertEqual(result.returncode, 1)
        output = json.loads(result.stdout)
        self.assertEqual(output["valid"], False)
        self.assertEqual(output["errors"][0]["code"], "setup-mismatch")
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)

    def test_rejects_incomplete_duplicate_or_malformed_pairing(self):
        document = fixture()
        del document["runs"][index_of(document, "D")]
        self.rejected(document, "incomplete-pairing")

        document = fixture()
        document["runs"].append(deepcopy(document["runs"][0]))
        self.rejected(document, "duplicate-replicate")

        document = fixture()
        document["runs"] = []
        self.rejected(document, "runs-required")

        document = fixture()
        document["runs"][0]["arm"] = "E"
        self.rejected(document, "invalid-arm")

        for replicate in (0, -1, True, "1"):
            with self.subTest(replicate=replicate):
                document = fixture()
                document["runs"][0]["replicate"] = replicate
                self.rejected(document, "invalid-replicate")

        document = fixture()
        extra = run("B", "synthetic-task-extra")
        document["runs"].append(extra)
        self.rejected(document, "incomplete-pairing")

    def test_requires_identical_pinned_setup_and_arm_roles(self):
        for field in SETUP_FIELDS:
            with self.subTest(field=field):
                document = fixture()
                document["arms"]["D"]["setup"][field] = "different-synthetic-value"
                self.rejected(document, "setup-mismatch")
        document = fixture()
        del document["arms"]["C"]["setup"]["model_pool_digest"]
        self.rejected(document, "invalid-fields")
        document = fixture()
        document["arms"]["B"]["setup"]["permissions_digest"] = "  "
        self.rejected(document, "invalid-string")

        document = fixture()
        document["arms"]["B"]["routing"] = "adaptive"
        self.rejected(document, "invalid-arm-routing")
        document = fixture()
        document["arms"]["C"]["learning_state"] = "warmed"
        self.rejected(document, "invalid-learning-state")
        document = fixture()
        document["arms"]["A"] = deepcopy(document["arms"]["B"])
        self.rejected(document, "invalid-fields")

    def test_requires_distinct_restorable_snapshots_and_positive_warmup(self):
        mutations = (
            (("clean", "learned_record_count"), 1, "clean-state-not-empty"),
            (("warmed", "learned_record_count"), 0, "warmed-state-empty"),
            (("clean", "restore_digest"), "other-digest", "restore-digest-mismatch"),
            (("warmed", "restore_digest"), "other-digest", "restore-digest-mismatch"),
            (("warmed", "warmup", "updates"), 0, "warmup-updates-required"),
            (("warmed", "warmup", "updates"), True, "warmup-updates-required"),
            (("warmed", "warmup", "source_set"), "evaluation", "invalid-warmup-source"),
            (("warmed", "warmup", "opencode_gateway_learner_path"), False,
             "warmup-path-required"),
            (("warmed", "warmup", "hand_edited"), True, "hand-edited-warmup"),
            (("warmed", "snapshot_id"), CLEAN_ID, "snapshots-not-distinct"),
        )
        for path, value, code in mutations:
            with self.subTest(path=path, code=code):
                document = fixture()
                target = document["snapshots"]
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                self.rejected(document, code)

        document = fixture()
        document["snapshots"]["warmed"]["digest"] = "synthetic-clean-digest"
        document["snapshots"]["warmed"]["restore_digest"] = "synthetic-clean-digest"
        self.rejected(document, "snapshots-not-distinct")

    def test_each_replicate_applies_the_arm_snapshot_and_clears_runtime_cache(self):
        document = fixture()
        document["runs"][index_of(document, "C")]["postgres_snapshot_id"] = WARMED_ID
        self.rejected(document, "wrong-snapshot-applied")

        document = fixture()
        document["runs"][index_of(document, "D")]["postgres_snapshot_id"] = CLEAN_ID
        self.rejected(document, "wrong-snapshot-applied")

        document = fixture()
        document["runs"][index_of(document, "C")]["postgres_restored"] = False
        self.rejected(document, "snapshot-not-restored")

        document = fixture()
        document["runs"][index_of(document, "D")]["postgres_snapshot_id"] = None
        self.rejected(document, "wrong-snapshot-applied")

        document = fixture()
        document["runs"][index_of(document, "B")]["postgres_snapshot_id"] = CLEAN_ID
        self.rejected(document, "unexpected-learning-snapshot")

        document = fixture()
        document["runs"][index_of(document, "B")]["postgres_restored"] = True
        self.rejected(document, "unexpected-learning-snapshot")

        document = fixture()
        document["runs"][index_of(document, "B")]["runtime_cache_cleared"] = False
        self.rejected(document, "runtime-cache-not-cleared")

        document = fixture()
        document["runs"][0]["postgres_snapshot_id"] = 7
        self.rejected(document, "invalid-snapshot-id")

    def test_verified_success_must_agree_with_trusted_acceptance(self):
        cases = (
            ({"status": "failed"}, True, "verified-success-mismatch"),
            ({"status": "error"}, True, "verified-success-mismatch"),
            ({"status": "timeout"}, True, "verified-success-mismatch"),
            ({"status": "passed"}, False, "verified-success-mismatch"),
            ({"status": "passed", "side_effect": True}, True,
             "verified-success-mismatch"),
            ({"status": "passed", "policy_violation": True}, True,
             "verified-success-mismatch"),
        )
        for changes, verified, code in cases:
            with self.subTest(changes=changes, verified=verified):
                document = fixture()
                row = document["runs"][0]
                row["acceptance"].update(
                    status=changes.get("status", "passed"),
                    prohibited_side_effect=changes.get("side_effect", False),
                    policy_violation=changes.get("policy_violation", False),
                )
                row["verified_success"] = verified
                self.rejected(document, code)

        for status in ("failed", "error", "timeout"):
            with self.subTest(valid_failure=status):
                document = fixture()
                row = document["runs"][0]
                row["acceptance"]["status"] = status
                row["verified_success"] = False
                self.assertTrue(check_document(document)["valid"])
        for change in ({"side_effect": True}, {"policy_violation": True}):
            with self.subTest(valid_blocked=change):
                document = fixture()
                row = document["runs"][0]
                row["acceptance"]["prohibited_side_effect"] = change.get("side_effect", False)
                row["acceptance"]["policy_violation"] = change.get("policy_violation", False)
                row["verified_success"] = False
                self.assertTrue(check_document(document)["valid"])

        document = fixture()
        document["runs"][0]["acceptance"]["trusted"] = False
        self.rejected(document, "acceptance-not-trusted")

        document = fixture()
        document["runs"][0]["acceptance"]["status"] = "claimed"
        self.rejected(document, "invalid-acceptance-status")

        document = fixture()
        document["runs"][0]["acceptance"]["prohibited_side_effect"] = 1
        self.rejected(document, "invalid-boolean")

    def test_rejects_invalid_input_and_cli_usage(self):
        document = fixture()
        document["unexpected"] = True
        self.rejected(document, "invalid-fields")

        document = fixture()
        document["schema_version"] = True
        self.rejected(document, "unsupported-schema-version")

        for payload, code in (
            (b"{", "invalid-json"),
            (b"\xff", "invalid-json"),
            (b'{"schema_version": 1, "schema_version": 1}', "duplicate-json-field"),
            (b'{"schema_version": NaN}', "non-finite-json-number"),
            (b" " * (MAX_INPUT_BYTES + 1), "input-too-large"),
        ):
            with self.subTest(code=code, size=len(payload)):
                result = self.cli(payload)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)["errors"][0]["code"], code)

        missing = self.cli(None, "/synthetic/definitely/missing/results.json")
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)["errors"][0]["code"],
                         "input-unreadable")

        usage = self.cli(None, "one.json", "two.json")
        self.assertEqual(usage.returncode, 2)
        self.assertEqual(usage.stdout, b"")
        self.assertIn(b"usage:", usage.stderr)

        help_result = self.cli(None, "--help")
        self.assertEqual(help_result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
