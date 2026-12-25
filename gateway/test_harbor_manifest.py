"""Offline unit and CLI regressions for the public SWE-bench Verified Harbor manifest."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import unittest

if __package__:
    from . import harbor_manifest
else:
    import harbor_manifest

SCRIPT = Path(__file__).with_name("harbor_manifest.py")
MARKER = "SYNTHETIC_MARKER_210"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64


def selection():
    return {
        "release": "swe-bench-verified@release-2026-12-01",
        "task_ids": ["repo__project-1001", "repo__project-1002"],
        "selection_rule": "first_2_sorted_instance_ids",
        "image_digests": {
            "repo__project-1001": DIGEST_A,
            "repo__project-1002": DIGEST_B,
        },
        "replay_command": ["harbor", "run", "--release", "swe-bench-verified@release-2026-12-01"],
    }


def valid_verdicts(manifest):
    return {task_id: {"reference": "pass", "baseline": "fail"}
            for task_id in manifest["task_ids"]}


def valid_runs(manifest):
    return [{"manifest_sha256": manifest["manifest_sha256"],
             "verdicts": deepcopy(valid_verdicts(manifest))} for _ in range(2)]


class HarborManifestTest(unittest.TestCase):
    def cli(self, payload, *args):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=raw,
                              capture_output=True, timeout=15, check=False)

    def rejected(self, payload, reason, *args, status=1):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        result = self.cli(raw, *args)
        self.assertEqual(result.returncode, status)
        if status == 1:
            self.assertEqual(result.stdout, b"")
        self.assertIn(reason, result.stderr)
        self.assertNotIn(MARKER.encode(), result.stderr)

    def test_freeze_seals_all_selection_fields(self):
        frozen = harbor_manifest.freeze_manifest(selection())
        self.assertEqual(set(frozen), {
            "schema_version", "release", "task_ids", "selection_rule",
            "image_digests", "replay_command", "manifest_sha256",
        })
        self.assertEqual(frozen["schema_version"], 1)
        self.assertRegex(frozen["manifest_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(harbor_manifest.validate_manifest(frozen), frozen)

        reordered = {key: selection()[key] for key in reversed(selection())}
        reordered["image_digests"] = dict(reversed(list(selection()["image_digests"].items())))
        self.assertEqual(harbor_manifest.freeze_manifest(reordered)["manifest_sha256"],
                         frozen["manifest_sha256"])

        mutations = (
            lambda value: value.__setitem__("release", "swe-bench-verified@other"),
            lambda value: value.__setitem__("selection_rule", "first_2_by_difficulty"),
            lambda value: value.__setitem__("task_ids", list(reversed(value["task_ids"]))),
            lambda value: value["image_digests"].__setitem__("repo__project-1001", DIGEST_C),
            lambda value: value.__setitem__("replay_command", ["harbor", "run", "--dry-run"]),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                changed = selection()
                mutate(changed)
                changed_frozen = harbor_manifest.freeze_manifest(changed)
                self.assertNotEqual(changed_frozen["manifest_sha256"], frozen["manifest_sha256"])

    def test_freeze_rejects_missing_unknown_and_invalid_fields(self):
        for field in harbor_manifest.SELECTION_FIELDS:
            with self.subTest(missing=field):
                value = selection()
                del value[field]
                with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid selection fields"):
                    harbor_manifest.freeze_manifest(value)
        for index, value in enumerate(([], {**selection(), "extra": True},
                                       {**selection(), MARKER: True})):
            with self.subTest(invalid=index):
                with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid selection fields"):
                    harbor_manifest.freeze_manifest(value)

        for field, message in (("release", "invalid release"), ("selection_rule", "invalid selection rule")):
            for bad in ("", " padded", "line\nbreak", "x" * 257, 7):
                with self.subTest(field=field, bad=bad):
                    value = selection()
                    value[field] = bad
                    with self.assertRaisesRegex(harbor_manifest.ManifestError, message):
                        harbor_manifest.freeze_manifest(value)

        for bad in ([], ["repo__project-1001", "repo__project-1001"],
                    ["bad id"], [""], [1], [f"repo__project-{index:04d}" for index in range(26)]):
            with self.subTest(task_ids=bad):
                value = selection()
                value["task_ids"] = bad
                with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                            "invalid task IDs|invalid task ID|duplicate task ID"):
                    harbor_manifest.freeze_manifest(value)

        for mutation, message in (
            (lambda value: value["image_digests"].pop("repo__project-1002"),
             "image digests must cover each task ID"),
            (lambda value: value["image_digests"].__setitem__("repo__project-9999", DIGEST_C),
             "image digests must cover each task ID"),
            (lambda value: value["image_digests"].__setitem__("repo__project-1001", MARKER),
             "invalid image digest"),
            (lambda value: value["image_digests"].__setitem__("repo__project-1001", "sha256:" + "A" * 64),
             "invalid image digest"),
            (lambda value: value["image_digests"].__setitem__("repo__project-1001", "sha256:abc"),
             "invalid image digest"),
        ):
            value = selection()
            mutation(value)
            with self.assertRaisesRegex(harbor_manifest.ManifestError, message):
                harbor_manifest.freeze_manifest(value)

        for bad in ([], "harbor run", [""], ["harbor", 1], ["x"] * 65, ["x" * 257]):
            with self.subTest(replay_command=bad):
                value = selection()
                value["replay_command"] = bad
                with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid replay command"):
                    harbor_manifest.freeze_manifest(value)

    def test_manifest_rejects_mutations_and_bad_envelope(self):
        frozen = harbor_manifest.freeze_manifest(selection())
        mutations = (
            lambda value: value.__setitem__("release", "changed"),
            lambda value: value.__setitem__("selection_rule", "changed"),
            lambda value: value["task_ids"].append("repo__project-1003"),
            lambda value: value["image_digests"].__setitem__("repo__project-1001", DIGEST_C),
            lambda value: value["replay_command"].append("--changed"),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                changed = deepcopy(frozen)
                mutate(changed)
                with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                            "manifest digest mismatch|image digests must cover|"
                                            "invalid image digest"):
                    harbor_manifest.validate_manifest(changed)

        for version in (0, 2, True, "1"):
            changed = deepcopy(frozen)
            changed["schema_version"] = version
            with self.assertRaisesRegex(harbor_manifest.ManifestError, "unsupported schema version"):
                harbor_manifest.validate_manifest(changed)
        for digest in ("", "A" * 64, "0" * 63, 7):
            changed = deepcopy(frozen)
            changed["manifest_sha256"] = digest
            with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid manifest digest"):
                harbor_manifest.validate_manifest(changed)
        for changed in (
            {**frozen, "extra": True},
            {key: value for key, value in frozen.items() if key != "release"},
        ):
            with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid manifest fields"):
                harbor_manifest.validate_manifest(changed)

    def test_start_gate_refuses_changed_digest_before_runner(self):
        frozen = harbor_manifest.freeze_manifest(selection())
        first, second = frozen["task_ids"]
        observed = dict(frozen["image_digests"])
        calls = []

        def runner(manifest, task_id):
            calls.append((manifest["manifest_sha256"], task_id))
            return "started"

        self.assertEqual(harbor_manifest.start_task(frozen, first, observed, runner), "started")
        self.assertEqual(calls, [(frozen["manifest_sha256"], first)])

        changed = {**observed, first: DIGEST_C}
        calls.clear()
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    f"image digest mismatch for {first}"):
            harbor_manifest.start_task(frozen, first, changed, runner)
        self.assertEqual(calls, [])

        tampered = deepcopy(frozen)
        tampered["image_digests"][first] = DIGEST_C
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "manifest digest mismatch"):
            harbor_manifest.start_task(tampered, first,
                                       {**observed, first: DIGEST_C}, runner)
        self.assertEqual(calls, [])

        self.assertEqual(harbor_manifest.check_start(frozen, observed, second)["task_ids"],
                         [first, second])
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    f"image digest mismatch for {second}"):
            harbor_manifest.check_start(frozen, {second: DIGEST_C}, second)
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "missing observed image digest"):
            harbor_manifest.check_start(frozen, {}, second)
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "unknown task ID"):
            harbor_manifest.check_start(frozen, observed, "repo__project-9999")
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    "observed image digests must cover each task ID"):
            harbor_manifest.check_start(frozen, {first: DIGEST_A})
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    "observed image digests must cover each task ID"):
            harbor_manifest.check_start(frozen, {**observed, "repo__project-9999": DIGEST_B})
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid observed image digest"):
            harbor_manifest.check_start(frozen, {**observed, first: MARKER})

    def test_replay_requires_two_identical_reference_pass_and_baseline_fail(self):
        frozen = harbor_manifest.freeze_manifest(selection())
        report = harbor_manifest.verify_replays(frozen, valid_runs(frozen))
        self.assertEqual(report, {
            "status": "verified", "manifest_sha256": frozen["manifest_sha256"],
            "task_count": 2, "runs": 2, "reference": "pass", "baseline": "fail",
        })

        with self.assertRaisesRegex(harbor_manifest.ManifestError, "two replay runs required"):
            harbor_manifest.verify_replays(frozen, valid_runs(frozen)[:1])
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "two replay runs required"):
            harbor_manifest.verify_replays(frozen, valid_runs(frozen) * 2)

        run = valid_runs(frozen)
        run[1]["manifest_sha256"] = "0" * 64
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "replay manifest digest mismatch"):
            harbor_manifest.verify_replays(frozen, run)

        for field in ("reference", "baseline"):
            for value in ("fail" if field == "reference" else "pass",
                          "error", "timeout", None, "PASS"):
                with self.subTest(field=field, value=value):
                    runs = valid_runs(frozen)
                    runs[1]["verdicts"]["repo__project-1002"][field] = value
                    with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                                "invalid replay verdict|reference did not pass|"
                                                "baseline did not fail"):
                        harbor_manifest.verify_replays(frozen, runs)

        runs = valid_runs(frozen)
        del runs[0]["verdicts"]["repo__project-1002"]
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    "replay verdicts must cover each task ID"):
            harbor_manifest.verify_replays(frozen, runs)
        runs = valid_runs(frozen)
        runs[0]["verdicts"]["repo__project-9999"] = {"reference": "pass", "baseline": "fail"}
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    "replay verdicts must cover each task ID"):
            harbor_manifest.verify_replays(frozen, runs)
        runs = valid_runs(frozen)
        runs[0]["verdicts"]["repo__project-1001"]["log"] = MARKER
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid verdict fields"):
            harbor_manifest.verify_replays(frozen, runs)
        runs = valid_runs(frozen)
        runs[0]["extra"] = True
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "invalid replay run fields"):
            harbor_manifest.verify_replays(frozen, runs)

    def test_cli_freeze_verify_start_and_replay(self):
        frozen = harbor_manifest.freeze_manifest(selection())
        result = self.cli(selection(), "freeze")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(json.loads(result.stdout), frozen)

        result = self.cli(frozen, "verify")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(json.loads(result.stdout), {
            "status": "valid", "manifest_sha256": frozen["manifest_sha256"], "task_count": 2,
        })

        unchanged = self.cli({"manifest": frozen, "observed_images": frozen["image_digests"],
                              "task_id": None}, "start")
        self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
        self.assertEqual(json.loads(unchanged.stdout), {
            "status": "startable", "manifest_sha256": frozen["manifest_sha256"],
            "tasks": frozen["task_ids"],
        })
        single = self.cli({"manifest": frozen,
                           "observed_images": {"repo__project-1002": DIGEST_B},
                           "task_id": "repo__project-1002"}, "start")
        self.assertEqual(single.returncode, 0, single.stderr)
        self.assertEqual(json.loads(single.stdout)["tasks"], ["repo__project-1002"])

        changed = self.cli({"manifest": frozen,
                            "observed_images": {**frozen["image_digests"],
                                                "repo__project-1001": DIGEST_C},
                            "task_id": None}, "start")
        self.assertEqual(changed.returncode, 1)
        self.assertEqual(changed.stdout, b"")
        self.assertIn(b"rejected: image digest mismatch for repo__project-1001", changed.stderr)

        replay = self.cli({"manifest": frozen, "runs": valid_runs(frozen)}, "replay")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["status"], "verified")

        bad_replay = valid_runs(frozen)
        bad_replay[1]["verdicts"]["repo__project-1001"]["baseline"] = "pass"
        result = self.cli({"manifest": frozen, "runs": bad_replay}, "replay")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"rejected: baseline did not fail for repo__project-1001", result.stderr)

    def test_cli_rejects_tampered_malformed_and_oversized_inputs(self):
        frozen = harbor_manifest.freeze_manifest(selection())
        tampered = deepcopy(frozen)
        tampered["image_digests"]["repo__project-1001"] = DIGEST_C
        self.rejected(tampered, b"manifest digest mismatch", "verify")
        self.rejected({**selection(), "image_digests": {**selection()["image_digests"],
                                                         "repo__project-1001": MARKER}},
                      b"invalid image digest", "freeze")

        marker_selection = selection()
        marker_selection[MARKER] = True
        self.rejected(marker_selection, b"invalid selection fields", "freeze")
        self.rejected(f'{{"{MARKER}":0,"{MARKER}":1}}'.encode(), b"duplicate JSON field", "freeze")
        self.rejected(f'{{"{MARKER}":NaN}}'.encode(), b"non-finite JSON number", "freeze")
        self.rejected(f'{{"{MARKER}"'.encode(), b"unreadable or invalid JSON", "freeze")
        self.rejected(b"\xff", b"unreadable or invalid JSON", "freeze")
        self.rejected(json.dumps(selection()).encode() + b" " * harbor_manifest.MAX_INPUT_BYTES,
                      b"input exceeds size limit", "freeze")

        result = self.cli(b"", "unknown")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"usage:", result.stderr)
        result = self.cli(b"", "freeze", "extra")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"usage:", result.stderr)
        result = self.cli(b"", "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"usage:", result.stdout)


if __name__ == "__main__":
    unittest.main()
