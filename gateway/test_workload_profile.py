"""Extractor regressions using only seeded synthetic repositories."""
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from workload_profile import ProfileError, extract_workload

SCRIPT = Path(__file__).with_name("workload_profile.py")
RNG = random.Random(63)
MARKER = f"SYNTHETIC_MARKER_{RNG.getrandbits(64):016x}"


class WorkloadProfileTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.roots = [base / f"{MARKER}_{i}" for i in range(2)]
        for root in self.roots:
            root.mkdir()

    def put(self, root, name, text):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def cli(self, value, *args):
        payload = value if isinstance(value, bytes) else json.dumps(value).encode()
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=payload,
                              capture_output=True, timeout=5, check=False)

    def root_args(self):
        return [str(root) for root in self.roots]

    def test_shared_bands_and_no_source_or_identity_in_output(self):
        for index, root in enumerate(self.roots):
            for i in range(4):
                self.put(root, f"tests/test_{MARKER}_{i}.py", (
                    f"# https://{MARKER}.example/\n"
                    f"TOKEN = '{MARKER}'\n"
                    "import flask\nimport pytest\n"
                    f"from .{MARKER} import item\n"
                    f"def {MARKER}():\n    pass\n"
                    "raise RuntimeError('must not run')\n"
                ))
            for i in range(3):
                self.put(root, f"unit_{i}/pyproject.toml", f"unknown = '{MARKER}'\n")
                if index == 0:
                    self.put(root, f"one_sided_{i}.ts", "import React from 'react';\n")
            self.put(root, "rare.ts", "export class Rare {}\n")
            self.put(root, "unknown.extension", MARKER)
        expected = {
            "schema_version": 1,
            "workload": {
                "size": "small", "language_mix": "python", "framework_mix": "server",
                "module_relationships": "relative_imports", "dependency_categories": "testing",
                "interface_shapes": "functions", "build_pattern": "build_metadata",
                "test_pattern": "test_sources",
            },
        }
        result = self.cli(self.root_args())
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertNotIn(MARKER.encode(), result.stdout)
        self.assertEqual(result.stdout, (json.dumps(expected, sort_keys=True) + "\n").encode())
        self.assertEqual(self.cli(self.root_args()[::-1]).stdout, result.stdout)

    def test_local_only_descriptions_follow_source_order_without_raw_data(self):
        for i in range(3):
            self.put(self.roots[0], f"tests/case_{MARKER}_{i}.py", (
                "import flask\nimport pytest\n"
                f"from .{MARKER} import item\ndef {MARKER}():\n    pass\n"
            ))
            self.put(self.roots[0], f"{MARKER}_{i}/pyproject.toml", f"key = '{MARKER}'\n")
        for i in range(30):
            self.put(self.roots[1], f"{MARKER}_{i}.tsx", (
                f"import React from 'react';\nexport interface {MARKER} {{}}\n"
                f"// https://{MARKER}.example/\n"
            ))
        expected = {"schema_version": 1, "workloads": [
            {
                "size": "small", "language_mix": "python", "framework_mix": "server",
                "module_relationships": "relative_imports", "dependency_categories": "testing",
                "interface_shapes": "functions", "build_pattern": "build_metadata",
                "test_pattern": "test_sources", "test_share": "high",
                "source_size": "under_8", "source_layout": "nested",
            },
            {
                "size": "medium", "language_mix": "typescript", "framework_mix": "client",
                "module_relationships": "generalized", "dependency_categories": "generalized",
                "interface_shapes": "types", "build_pattern": "generalized",
                "test_pattern": "generalized", "test_share": "generalized",
                "source_size": "16_to_31", "source_layout": "root",
            },
        ]}
        roots = self.root_args()
        self.assertEqual(extract_workload(roots, local_only=True), expected)
        for paths, workloads in ((roots, expected["workloads"]),
                                 (roots[::-1], expected["workloads"][::-1])):
            result = self.cli(paths, "--local-only")
            self.assertEqual((result.returncode, result.stderr), (0, b""))
            self.assertNotIn(MARKER.encode(), result.stdout)
            self.assertEqual(json.loads(result.stdout), {"schema_version": 1, "workloads": workloads})
        self.assertEqual(set(extract_workload(roots)["workload"].values()), {"generalized"})

    def test_local_bands_distinguish_otherwise_matching_profiles(self):
        for index, root in enumerate(self.roots):
            for i in range(12 if index == 0 else 16):
                name = f"test_{i}.py" if i < 3 else f"file_{i}.py"
                if index == 1 or i < 3:
                    name = f"nested/deeper/{name}"
                self.put(root, name, "pass\n")
        roots = self.root_args()
        shared = extract_workload(roots)["workload"]
        left, right = extract_workload(roots, local_only=True)["workloads"]
        self.assertEqual(left, dict(shared, test_share="medium", source_size="8_to_15",
                                    source_layout="mixed"))
        self.assertEqual(right, dict(shared, test_share="low", source_size="16_to_31",
                                     source_layout="nested"))

    def test_local_test_share_boundaries(self):
        root = self.roots[0]
        for total, tests, share in (
            (4, 2, "generalized"),   # Enough proportion, not enough files.
            (31, 3, "generalized"),  # Enough files, under 10%.
            (30, 3, "low"),          # Exactly 10%.
            (13, 3, "low"),          # Just under 25%.
            (12, 3, "medium"),       # Exactly 25%.
            (7, 3, "medium"),        # Just under 50%.
            (6, 3, "high"),          # Exactly 50%.
        ):
            with self.subTest(total=total, tests=tests):
                for i in range(total):
                    name = f"case_{i}.spec.ts" if i < tests else f"file_{i}.ts"
                    self.put(root, name, "")
                first, _ = extract_workload(self.root_args(), local_only=True)["workloads"]
                self.assertEqual(first["test_share"], share)
                for path in root.iterdir():
                    path.unlink()

    def test_local_only_suppresses_below_either_threshold_per_source(self):
        for root, total in zip(self.roots, (30, 31)):
            for i in range(total):
                self.put(root, f"file_{i}.py", "import flask\n" if i < 3 else "pass\n")
            for i in range(2):
                self.put(root, f"folder_{i}/pyproject.toml", "")
        first, second = extract_workload(self.root_args(), local_only=True)["workloads"]
        self.assertEqual(first["framework_mix"], "server")  # Exactly 3 files and 10%.
        self.assertEqual(second["framework_mix"], "generalized")  # 3 files, under 10%.
        for bands in (first, second):
            self.assertEqual(bands["build_pattern"], "generalized")
        for i in range(2, 30):
            (self.roots[0] / f"file_{i}.py").unlink()
        first, _ = extract_workload(self.root_args(), local_only=True)["workloads"]
        self.assertEqual(set(first.values()), {"generalized"})  # Under 3, despite 100% support.

    def test_exclusions_do_not_contribute_to_bands(self):
        for i in range(3):
            self.put(self.roots[0].parent, f"outside/test_{i}.py", "import flask\n")
        outside = self.roots[0].parent / "outside"
        for root in self.roots:
            (root / "tests").symlink_to(outside, target_is_directory=True)
            for i in range(3):
                (root / f"test_link_{i}.py").symlink_to(outside / f"test_{i}.py")
                os.link(outside / f"test_{i}.py", root / f"hard_{i}.py")
                self.put(root, f"test_{i}.generated.py", "import flask\n")
                self.put(root, f"header_{i}.py", "# Code generated. DO NOT EDIT.\nimport flask\n")
                for directory in (".git", "vendor", "Generated", "node_modules", "dist"):
                    self.put(root, f"{directory}/test_{i}.py", "import flask\n")
            os.mkfifo(root / "pipe.py")
            self.put(root, "tests_binary/test_0.py", "\0")
            self.put(root, "tests_binary/test_1.py", "\0")
            self.put(root, "tests_binary/test_2.py", "\0")
        result = self.cli(self.root_args())
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(set(json.loads(result.stdout)["workload"].values()), {"generalized"})

        # Start just below a size boundary so even one skipped file cannot affect it.
        for root in self.roots:
            for i in range(7):
                self.put(root, f"file_{i}.py", "pass\n")
        result = self.cli(self.root_args(), "--local-only")
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        for bands in json.loads(result.stdout)["workloads"]:
            self.assertEqual(bands["source_size"], "under_8")
            self.assertEqual(bands["source_layout"], "root")
            self.assertEqual(bands["test_share"], "generalized")

    def test_generalizes_size_disagreement_and_multiple_shared_buckets(self):
        for index, root in enumerate(self.roots):
            for i in range(4 if index == 0 else 32):
                self.put(root, f"file_{i}.py", "pass\n")
            for i in range(4):
                self.put(root, f"file_{i}.ts", "export interface Example {}\n")
            for i in range(3):
                self.put(root, f"file_{i}.go", "package example\n")
        bands = extract_workload(self.root_args())["workload"]
        self.assertEqual(bands["size"], "generalized")
        self.assertEqual(bands["language_mix"], "mixed")
        self.assertEqual(bands["interface_shapes"], "types")
        for root in self.roots:
            (root / "file_0.ts").unlink()
        bands = extract_workload(self.root_args())["workload"]
        self.assertEqual(bands["language_mix"], "python")
        self.assertEqual(bands["interface_shapes"], "generalized")

    def test_rejects_invalid_inputs_without_echo(self):
        left, right = self.root_args()
        alias = self.roots[0].parent / "alias"
        alias.symlink_to(self.roots[0], target_is_directory=True)
        nested = self.roots[0] / "nested"
        nested.mkdir()
        for value in (
            [left, left], [left, str(nested)], [str(alias), right], [str(alias / "nested"), right],
            [left, f"{right}/{MARKER}"], [left, right, left], [left, None],
            {"roots": [left, right], MARKER: MARKER}, f'[{MARKER}'.encode(),
            MARKER.encode() * 8192, [left, f"{right}/\0{MARKER}"],
        ):
            for args in ((), ("--local-only",)):
                with self.subTest(value_type=type(value), args=args):
                    result = self.cli(value, *args)
                    self.assertEqual((result.returncode, result.stdout, result.stderr),
                                     (1, b"", b"rejected: workload description unavailable\n"))
        result = self.cli(b"", MARKER)
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertNotIn(MARKER.encode(), result.stderr)

    def test_local_only_reads_the_same_prefixes_as_shared_mode(self):
        for root in self.roots:
            self.put(root, "tests/case.py", "pass\n")
            self.put(root, "pyproject.toml", "")
            self.put(root, "notes.txt", MARKER)
        reads = []
        for local_only in (False, True):
            with patch("workload_profile.os.read", wraps=os.read) as read:
                extract_workload(self.root_args(), local_only=local_only)
            reads.append([call.args[1] for call in read.call_args_list])
        self.assertEqual(reads, [[16_384] * 4, [16_384] * 4])

    def test_entry_budget_and_io_errors_fail_closed(self):
        self.put(self.roots[0], "file.py", "pass\n")
        for local_only in (False, True):
            with self.subTest(local_only=local_only):
                with patch("workload_profile.MAX_ENTRIES", 0):
                    with self.assertRaisesRegex(ProfileError, "^rejected: workload description unavailable$"):
                        extract_workload(self.root_args(), local_only=local_only)
                with patch("workload_profile.os.read", side_effect=OSError(MARKER)):
                    with self.assertRaises(ProfileError) as caught:
                        extract_workload(self.root_args(), local_only=local_only)
                self.assertNotIn(MARKER, str(caught.exception))
                self.assertIsNone(caught.exception.__context__)


if __name__ == "__main__":
    unittest.main()
