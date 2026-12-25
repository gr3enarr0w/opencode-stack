"""CLI and API regressions for the outbound description sanitizer."""
from copy import deepcopy
import json
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from benchmark_outbound import OutboundError, validate_description

SCRIPT = Path(__file__).with_name("benchmark_outbound.py")
RNG = random.Random(211)
MARKER = f"SYNTHETIC_MARKER_{RNG.getrandbits(64):016x}"


def shared():
    return {
        "size": "small",
        "language_mix": "python",
        "framework_mix": "server",
        "module_relationships": "relative_imports",
        "dependency_categories": "testing",
        "interface_shapes": "functions",
        "build_pattern": "build_metadata",
        "test_pattern": "test_sources",
    }


def local_only():
    return {**shared(), "test_share": "high", "source_size": "8_to_15",
            "source_layout": "nested"}


class BenchmarkOutboundTest(unittest.TestCase):
    def cli(self, payload, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=payload,
                              capture_output=True, timeout=5, check=False)

    def rejected(self, value, reason, *args, status=1, secret=None):
        payload = value if isinstance(value, bytes) else json.dumps(value).encode()
        result = self.cli(payload, *args)
        self.assertEqual(result.returncode, status)
        self.assertEqual(result.stdout, b"")
        self.assertIn(reason, result.stderr)
        self.assertNotIn(MARKER.encode(), result.stderr)
        self.assertNotIn(MARKER.encode(), result.stdout)
        if secret is not None:
            self.assertNotIn(secret.encode(), result.stderr + result.stdout)

    def test_accepts_only_exact_workload_band_objects(self):
        for description in (shared(), local_only()):
            with self.subTest(fields=len(description)):
                validate_description(deepcopy(description))
                result = self.cli(json.dumps(description).encode())
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"accepted: outbound description checks only\n")
                self.assertEqual(result.stderr, b"")

    def test_rejects_seeded_identifiers_and_non_band_values_anywhere(self):
        mutations = (
            ("extra key", lambda d: d.__setitem__(MARKER, "python")),
            ("seeded value", lambda d: d.__setitem__("language_mix", MARKER)),
            ("seeded suffix", lambda d: d.__setitem__("framework_mix", f"server-{MARKER}")),
            ("missing field", lambda d: d.pop("test_pattern")),
            ("local-only mixed into shared", lambda d: d.__setitem__("test_share", "high")),
            ("local field seeded", lambda d: d.__setitem__("source_size", MARKER)),
            ("non-string", lambda d: d.__setitem__("size", 1)),
            ("null", lambda d: d.__setitem__("size", None)),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                description = shared()
                mutate(description)
                with self.assertRaisesRegex(OutboundError, "invalid outbound"):
                    validate_description(deepcopy(description))
                self.rejected(description, b"invalid outbound")
        incomplete = local_only()
        del incomplete["source_layout"]
        self.rejected(incomplete, b"invalid outbound fields")
        extra = local_only()
        extra[MARKER] = "generalized"
        self.rejected(extra, b"invalid outbound fields")

    def test_rejects_values_outside_each_band_vocabulary(self):
        for factory in (shared, local_only):
            description = factory()
            for field in description:
                with self.subTest(fields=len(description), field=field):
                    invalid = factory()
                    invalid[field] = f"invalid_{MARKER}"
                    with self.assertRaisesRegex(OutboundError, f"invalid outbound band: {field}"):
                        validate_description(deepcopy(invalid))
                    self.rejected(invalid, f"invalid outbound band: {field}".encode())

    def test_checks_local_source_size_bands(self):
        for value in ("generalized", "under_8", "8_to_15", "16_to_31", "32768_to_65535"):
            with self.subTest(valid=value):
                description = local_only()
                description["source_size"] = value
                validate_description(description)
        for value in ("under_7", "7_to_15", "8_to_14", "16_to_32", "0_to_0",
                      "8_to_15 ", "08_to_15"):
            with self.subTest(invalid=value):
                description = local_only()
                description["source_size"] = value
                with self.assertRaisesRegex(OutboundError, "invalid outbound band: source_size"):
                    validate_description(description)
                self.rejected(description, b"invalid outbound band: source_size")

    def test_rejects_injected_credentials_without_echo(self):
        secrets = {
            "openai": "sk-proj-" + "A" * 24,
            "github": "ghp_" + "B" * 24,
            "bearer": "Authorization: Bearer " + "C" * 12,
            "private_key": "-----BEGIN PRIVATE KEY-----",
            "userinfo": "https://user:password@example.invalid/repo",
            "assignment": "api_key = " + "D" * 16,
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl",
        }
        for name, secret in secrets.items():
            with self.subTest(name=name):
                for description in (
                    {**shared(), "language_mix": secret},
                    {**shared(), MARKER: secret},
                ):
                    with self.assertRaisesRegex(OutboundError, "credential detected"):
                        validate_description(deepcopy(description))
                    self.rejected(description, b"credential detected", secret=secret)
        escaped = "sk-proj-" + "E" * 24
        raw = ('{"size": "' + escaped.replace("s", "\\u0073", 1) + '"}').encode()
        self.rejected(raw, b"credential detected", secret=escaped)

    def test_rejects_malformed_duplicate_nonfinite_and_oversized_json_without_echo(self):
        self.rejected(f'{{"{MARKER}":0,"{MARKER}":1}}'.encode(), b"duplicate JSON field")
        raw = json.dumps(shared()).encode()
        duplicate = raw.replace(b'"size": "small"', b'"size": "small", "size": "small"', 1)
        self.rejected(duplicate, b"duplicate JSON field")
        self.rejected(b'{"size": NaN}', b"non-finite JSON number")
        self.rejected(f'{{"{MARKER}"'.encode(), b"invalid JSON")
        self.rejected(b"\xff", b"invalid JSON")
        self.rejected(b"[]", b"invalid outbound description")
        self.rejected(b'"' + MARKER.encode() + b'"', b"invalid outbound description")
        self.rejected(raw + b" " * 8192, b"outbound description exceeds size limit")

    def test_help_and_no_path_argument(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = self.cli(b"", flag)
                self.assertEqual(result.returncode, 0)
                self.assertIn(b"usage:", result.stdout)
                self.assertEqual(result.stderr, b"")
        self.rejected(b"", b"usage:", f"/{MARKER}/description.json", status=2)

    def test_accepts_descriptions_emitted_by_workload_profile(self):
        from workload_profile import extract_workload
        with TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            roots = [base / f"{MARKER}_{index}" for index in range(2)]
            for root in roots:
                root.mkdir()
                for index in range(3):
                    (root / f"test_{index}.py").write_text(
                        "import flask\nimport pytest\n"
                        "from .item import value\n"
                        "def example():\n    return value\n",
                        encoding="utf-8",
                    )
            shared_doc = extract_workload([str(root) for root in roots])
            local_doc = extract_workload([str(root) for root in roots], local_only=True)
            for description in [shared_doc["workload"], *local_doc["workloads"]]:
                validate_description(deepcopy(description))
                result = self.cli(json.dumps(description).encode())
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                self.assertNotIn(MARKER.encode(), result.stdout)


if __name__ == "__main__":
    unittest.main()
