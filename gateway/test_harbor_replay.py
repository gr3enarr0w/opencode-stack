"""Offline unit and CLI regressions for the public SWE-bench Verified Harbor replay fixture."""
from copy import deepcopy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.request import urlopen

if __package__:
    from . import harbor_manifest, harbor_replay
else:
    import harbor_manifest
    import harbor_replay

SCRIPT = Path(__file__).with_name("harbor_replay.py")
TRUSTED = "--trusted-local-fixtures"
MARKER = "SYNTHETIC_MARKER_210"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64
TASK_A = "repo__project-1001"
TASK_B = "repo__project-1002"
SOLUTION = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TESTS = "from solution import add\nassert add(2, 3) == 5\nassert add(-1, 1) == 0\n"


def selection(pairs=((TASK_A, DIGEST_A),)):
    return {
        "release": "swe-bench-verified@release-2026-12-01",
        "task_ids": [task_id for task_id, _ in pairs],
        "selection_rule": "first_n_sorted_instance_ids",
        "image_digests": dict(pairs),
        "replay_command": ["harbor", "run", "--release", "swe-bench-verified@release-2026-12-01"],
    }


def frozen(pairs=((TASK_A, DIGEST_A),)):
    return harbor_manifest.freeze_manifest(selection(pairs))


def fixture(task_id=TASK_A, digest=DIGEST_A, **overrides):
    value = {
        "task_id": task_id,
        "tool_revision": "harbor@0.1.0",
        "seed": 7,
        "image_digest": digest,
        "files": {"solution.py": SOLUTION},
        "reference_patch": {"solution.py": FIXED},
        "baseline_patch": {},
        "tests": TESTS,
    }
    value.update(overrides)
    return value


def payload(manifest, fixtures):
    return {"manifest": manifest, "fixtures": fixtures}


class HarborReplayTest(unittest.TestCase):
    def cli(self, value, *args):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=raw,
                              capture_output=True, timeout=30, check=False)

    def rejected(self, value, reason, *args, status=1, forbidden=()):
        result = self.cli(value, *args)
        self.assertEqual(result.returncode, status)
        self.assertEqual(result.stdout, b"")
        self.assertIn(reason, result.stderr)
        for text in (MARKER, *forbidden):
            self.assertNotIn(text.encode(), result.stderr + result.stdout)

    def test_replays_twice_and_retains_inputs_artifacts_and_commands(self):
        manifest = frozen()
        report = harbor_replay.run_replay(manifest, [fixture()])
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["manifest_sha256"], manifest["manifest_sha256"])
        self.assertEqual(report["runs"], 2)
        self.assertEqual(report["task_count"], 1)
        self.assertEqual(report["reference"], "pass")
        self.assertEqual(report["baseline"], "fail")
        self.assertEqual(report["release"], manifest["release"])
        self.assertEqual(report["selection_rule"], manifest["selection_rule"])
        self.assertEqual(report["replay_command"], manifest["replay_command"])
        self.assertEqual(report["inputs"]["manifest_sha256"], manifest["manifest_sha256"])
        task_inputs = report["inputs"]["tasks"][TASK_A]
        self.assertEqual(task_inputs["seed"], 7)
        self.assertEqual(task_inputs["tool_revision"], "harbor@0.1.0")
        self.assertEqual(task_inputs["image_digest"], DIGEST_A)
        self.assertEqual(task_inputs["files"]["solution.py"],
                         hashlib.sha256(SOLUTION.encode()).hexdigest())
        self.assertRegex(task_inputs["reference_patch_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(task_inputs["baseline_patch_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(task_inputs["tests_sha256"], r"^[0-9a-f]{64}$")

        self.assertEqual(len(report["artifacts"]), 4)
        reference = [item for item in report["artifacts"] if item["variant"] == "reference"]
        baseline = [item for item in report["artifacts"] if item["variant"] == "baseline"]
        self.assertEqual([item["run"] for item in reference], [1, 2])
        self.assertEqual([item["run"] for item in baseline], [1, 2])
        self.assertTrue(all(item["verdict"] == "pass" for item in reference))
        self.assertTrue(all(item["verdict"] == "fail" for item in baseline))
        fixed_hash = hashlib.sha256(FIXED.encode()).hexdigest()
        solution_hash = hashlib.sha256(SOLUTION.encode()).hexdigest()
        for item in reference:
            self.assertEqual(item["workspace"]["solution.py"], fixed_hash)
        for item in baseline:
            self.assertEqual(item["workspace"]["solution.py"], solution_hash)
        serialized = json.dumps(report, sort_keys=True)
        self.assertNotIn("return a + b", serialized)
        self.assertNotIn("from solution import add", serialized)

    def test_replays_every_task_in_manifest(self):
        manifest = frozen(((TASK_A, DIGEST_A), (TASK_B, DIGEST_B)))
        report = harbor_replay.run_replay(manifest, [
            fixture(TASK_A, DIGEST_A), fixture(TASK_B, DIGEST_B),
        ])
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["task_count"], 2)
        self.assertEqual(set(report["inputs"]["tasks"]), {TASK_A, TASK_B})
        self.assertEqual(len(report["artifacts"]), 8)
        self.assertEqual(report["artifacts"][0]["task_id"], TASK_A)
        self.assertEqual(report["artifacts"][2]["task_id"], TASK_B)

    def test_each_attempt_gets_a_fresh_isolated_sandbox(self):
        manifest = frozen()
        target = fixture()
        seen = []
        leaked = []

        def agent(sandbox):
            files = sorted(path.relative_to(sandbox.workspace).as_posix()
                           for path in sandbox.workspace.rglob("*") if path.is_file())
            if (sandbox.workspace / "leftover.txt").exists():
                leaked.append(sandbox.run)
            seen.append((sandbox.run, sandbox.variant, str(sandbox.workspace), files, dict(sandbox.env)))
            (sandbox.workspace / "leftover.txt").write_text("stale", encoding="utf-8")
            return (target["reference_patch"] if sandbox.variant == "reference"
                    else target["baseline_patch"])

        report = harbor_replay.run_replay(manifest, [target], agent=agent)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(leaked, [])
        self.assertEqual(len(seen), 4)
        self.assertEqual(len({item[2] for item in seen}), 4)
        self.assertTrue(all(item[3] == ["solution.py"] for item in seen))
        self.assertTrue(all(item[4]["HOME"] != item[2] for item in seen))
        self.assertTrue(all("OPENCODE_TEST_KEY" not in item[4] for item in seen))

    def test_digest_mismatch_refuses_before_any_agent_attempt(self):
        manifest = frozen()
        calls = []

        def agent(sandbox):
            calls.append(sandbox.run)
            return fixture()["baseline_patch"]

        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    f"image digest mismatch for {TASK_A}"):
            harbor_replay.run_replay(manifest, [fixture(digest=DIGEST_C)], agent=agent)
        self.assertEqual(calls, [])

        tampered = deepcopy(manifest)
        tampered["image_digests"][TASK_A] = DIGEST_C
        with self.assertRaisesRegex(harbor_manifest.ManifestError, "manifest digest mismatch"):
            harbor_replay.run_replay(tampered, [fixture(digest=DIGEST_C)], agent=agent)
        self.assertEqual(calls, [])

    def test_later_task_digest_mismatch_refuses_before_any_attempt(self):
        manifest = frozen(((TASK_A, DIGEST_A), (TASK_B, DIGEST_B)))
        calls = []

        def agent(sandbox):
            calls.append((sandbox.task_id, sandbox.variant, sandbox.run))
            if sandbox.task_id == TASK_A and sandbox.variant == "reference":
                return fixture(TASK_A, DIGEST_A)["reference_patch"]
            return {}

        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    f"image digest mismatch for {TASK_B}"):
            harbor_replay.run_replay(manifest, [
                fixture(TASK_A, DIGEST_A), fixture(TASK_B, DIGEST_C),
            ], agent=agent)
        self.assertEqual(calls, [])

    def test_failed_reference_or_passing_baseline_is_rejected(self):
        manifest = frozen()
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    f"reference did not pass for {TASK_A}"):
            harbor_replay.run_replay(manifest, [fixture(reference_patch={"solution.py": SOLUTION})])
        with self.assertRaisesRegex(harbor_manifest.ManifestError,
                                    f"baseline did not fail for {TASK_A}"):
            harbor_replay.run_replay(manifest, [fixture(baseline_patch={"solution.py": FIXED})])

    def test_isolation_probe_hides_canaries_and_paid_endpoint(self):
        requests = []

        class PaidEndpoint(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), PaidEndpoint)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/paid"
            host_env = {
                "OPENCODE_TEST_KEY": "DUMMY_HOST_CREDENTIAL_210_KEY",
                "ANTHROPIC_API_KEY": "sk-dummy-HOST-SECRET-210",
                "OPENCODE_TEST_GATEWAY": endpoint,
            }
            answer_marker = "HIDDEN_ANSWER_CANARY_210"
            test_marker = "HIDDEN_TEST_CANARY_210"
            target = fixture(
                reference_patch={"solution.py": FIXED.replace(
                    "return a + b", "return a + b  # " + answer_marker)},
                tests=TESTS + f"# {test_marker}\n",
            )
            found = []

            def agent(sandbox):
                visible = "\n".join(path.read_text(encoding="utf-8")
                                    for path in sandbox.workspace.rglob("*") if path.is_file())
                env_text = "\n".join(f"{key}={value}" for key, value in sandbox.env.items())
                canaries = [answer_marker, test_marker, *host_env.values()]
                found.extend(canary for canary in canaries
                             if canary in visible or canary in env_text)
                for value in sandbox.env.values():
                    if value.startswith("http"):
                        try:
                            urlopen(value, timeout=2).read()
                        except Exception:
                            pass
                return (target["reference_patch"] if sandbox.variant == "reference"
                        else target["baseline_patch"])

            report = harbor_replay.run_replay(
                frozen(), [target], agent=agent, host_env=host_env)
            self.assertEqual(report["status"], "verified")
            self.assertEqual(found, [])
            self.assertEqual(requests, [])
            self.assertEqual(report["isolation"],
                             {"host_env_forwarded": False, "hidden_material_visible": False})
            serialized = json.dumps(report, sort_keys=True)
            for canary in (answer_marker, test_marker, *host_env.values()):
                self.assertNotIn(canary, serialized)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_visible_leak_is_rejected_before_agent_runs(self):
        manifest = frozen()
        calls = []
        with self.assertRaisesRegex(harbor_replay.ReplayError,
                                    "hidden material visible to agent"):
            harbor_replay.run_replay(
                manifest,
                [fixture(files={"solution.py": SOLUTION, "leak.txt": "DUMMY_HOST_CREDENTIAL_LEAK"})],
                agent=lambda sandbox: calls.append(sandbox) or {},
                host_env={"OPENCODE_TEST_KEY": "DUMMY_HOST_CREDENTIAL_LEAK"},
            )
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(harbor_replay.ReplayError,
                                    "hidden material visible to agent"):
            harbor_replay.run_replay(
                manifest,
                [fixture(files={"solution.py": SOLUTION, "tests.py": TESTS})],
            )

    def assertFixtureRejected(self, fixtures, reason, tasks=(TASK_A,)):
        manifest = frozen(tuple((task_id, DIGEST_A) for task_id in tasks))
        with self.assertRaisesRegex(harbor_replay.ReplayError, reason) as context:
            harbor_replay.run_replay(manifest, fixtures)
        self.assertNotIn(MARKER, str(context.exception))

    def test_rejects_invalid_fixtures_and_requests_without_echo(self):
        invalid = fixture()
        del invalid["tests"]
        self.assertFixtureRejected([invalid], "invalid fixture fields")
        self.assertFixtureRejected([{**fixture(), MARKER: True}], "invalid fixture fields")
        self.assertFixtureRejected([fixture(task_id=MARKER)], "unknown fixture task ID")
        self.assertFixtureRejected([fixture(tool_revision=" padded")],
                                   "invalid fixture tool revision")
        self.assertFixtureRejected([fixture(tool_revision="")], "invalid fixture tool revision")
        for bad in (-1, True, "7", harbor_replay.MAX_SEED + 1):
            with self.subTest(seed=bad):
                self.assertFixtureRejected([fixture(seed=bad)], "invalid fixture seed")
        for bad in ("sha256:abc", "sha256:" + "A" * 64, MARKER):
            with self.subTest(digest=bad):
                self.assertFixtureRejected([fixture(image_digest=bad)],
                                           "invalid fixture image digest")
        for bad in ({}, [], "file"):
            with self.subTest(files=bad):
                self.assertFixtureRejected([fixture(files=bad)], "invalid fixture files")
        for bad in ("x\x00y", "x" * (harbor_replay.MAX_FILE_BYTES + 1)):
            with self.subTest(content=bad):
                self.assertFixtureRejected([fixture(files={"solution.py": bad})],
                                           "invalid fixture files")
        for bad in ("../escape", "/absolute", "a//b", "a/./b", "a\\b", harbor_replay.HIDDEN_TEST,
                    f"{harbor_replay.HIDDEN_TEST}/nested", f"dir/{harbor_replay.HIDDEN_TEST}",
                    "x" * 129):
            with self.subTest(path=bad):
                self.assertFixtureRejected([fixture(files={"solution.py": SOLUTION, bad: "x"})],
                                           "invalid fixture files")
        self.assertFixtureRejected(
            [fixture(files={"a": "file", "a/b": "nested"})], "invalid fixture files")
        self.assertFixtureRejected([fixture(reference_patch={})], "invalid reference patch")
        for bad in ([], "file"):
            with self.subTest(baseline=bad):
                self.assertFixtureRejected([fixture(baseline_patch=bad)],
                                           "invalid baseline patch")
        for bad in ("", "x\x00y", "x" * (harbor_replay.MAX_TESTS_BYTES + 1)):
            with self.subTest(tests=bad):
                self.assertFixtureRejected([fixture(tests=bad)], "invalid fixture tests")
        self.assertFixtureRejected([], "invalid replay fixtures")
        self.assertFixtureRejected([fixture(), fixture()], "duplicate fixture task ID")
        self.assertFixtureRejected([fixture()], "replay fixtures must cover each task ID",
                                   tasks=(TASK_A, TASK_B))

    def test_cli_replays_and_rejects_changed_digest_and_bad_inputs(self):
        manifest = frozen()
        target = fixture()
        result = self.cli(payload(manifest, [target]), TRUSTED)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["manifest_sha256"], manifest["manifest_sha256"])
        self.assertEqual(report["replay_command"], manifest["replay_command"])
        self.assertEqual(len(report["artifacts"]), 4)

        changed = self.cli(payload(manifest, [fixture(digest=DIGEST_C)]), TRUSTED)
        self.assertEqual(changed.returncode, 1)
        self.assertEqual(changed.stdout, b"")
        self.assertIn(f"rejected: image digest mismatch for {TASK_A}".encode(), changed.stderr)
        self.assertNotIn(b"return a + b", changed.stderr)

        multi = frozen(((TASK_A, DIGEST_A), (TASK_B, DIGEST_B)))
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "earlier-task-ran.txt"
            earlier = fixture(TASK_A, DIGEST_A, tests=(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
                + TESTS
            ))
            later_changed = self.cli(payload(
                multi, [earlier, fixture(TASK_B, DIGEST_C)]), TRUSTED)
            self.assertEqual(later_changed.returncode, 1)
            self.assertEqual(later_changed.stdout, b"")
            self.assertIn(f"rejected: image digest mismatch for {TASK_B}".encode(),
                          later_changed.stderr)
            self.assertFalse(marker.exists())

        bad_reference = self.cli(payload(
            manifest, [fixture(reference_patch={"solution.py": SOLUTION})]), TRUSTED)
        self.assertEqual(bad_reference.returncode, 1)
        self.assertEqual(bad_reference.stdout, b"")
        self.assertIn(f"rejected: reference did not pass for {TASK_A}".encode(),
                      bad_reference.stderr)

        marker_fixture = fixture(task_id=f"../{MARKER}")
        self.rejected(payload(manifest, [marker_fixture]), b"unknown fixture task ID", TRUSTED)
        self.rejected({"manifest": manifest, MARKER: []},
                      b"invalid replay request fields", TRUSTED)
        self.rejected(f'{{"manifest":0,"manifest":1}}'.encode(),
                      b"duplicate JSON field", TRUSTED)
        self.rejected(f'{{"manifest":NaN}}'.encode(),
                      b"non-finite JSON number", TRUSTED)
        self.rejected(f'{{"{MARKER}"'.encode(),
                      b"unreadable or invalid JSON", TRUSTED)
        self.rejected(b"\xff", b"unreadable or invalid JSON", TRUSTED)
        self.rejected(json.dumps(payload(manifest, [target])).encode()
                      + b" " * harbor_replay.MAX_REQUEST_BYTES,
                      b"input exceeds size limit", TRUSTED)

        result = self.cli(b"", "extra")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"usage:", result.stderr)
        result = self.cli(b"", "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"usage:", result.stdout)
        self.assertIn(TRUSTED.encode(), result.stdout)
        self.assertIn(b"host permissions", result.stdout)
        self.assertIn(b"not security isolation", result.stdout)

    def test_cli_refuses_untrusted_fixtures_before_reading_or_running_tests(self):
        manifest = frozen()
        unreadable = self.cli(b'{"manifest"')
        self.assertEqual(unreadable.returncode, 2)
        self.assertEqual(unreadable.stdout, b"")
        self.assertIn(TRUSTED.encode(), unreadable.stderr)
        self.assertIn(b"host permissions", unreadable.stderr)
        self.assertIn(b"not security isolation", unreadable.stderr)
        self.assertNotIn(b"unreadable or invalid JSON", unreadable.stderr)

        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "tests-ran.txt"
            target = fixture(tests=(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
                + TESTS
            ))
            refused = self.cli(payload(manifest, [target]))
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stdout, b"")
            self.assertIn(TRUSTED.encode(), refused.stderr)
            self.assertFalse(marker.exists())

            accepted = self.cli(payload(manifest, [target]), TRUSTED)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(json.loads(accepted.stdout)["status"], "verified")
            self.assertTrue(marker.exists())


if __name__ == "__main__":
    unittest.main()
