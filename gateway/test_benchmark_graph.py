"""Opaque upstream graph provenance adapter regressions (synthetic only)."""
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import mock
import unittest

import benchmark_graph
from benchmark_graph import GraphError, save_request

SCRIPT = Path(__file__).with_name("benchmark_graph.py")
RNG = random.Random(211)
MARKER = f"SYNTHETIC_MARKER_{RNG.getrandbits(64):016x}"
SOURCE = "https://github.com/microsoft/RPG-ZeroRepo"
REVISION = "a" * 40
OPAQUE = b"\x00\xff" + MARKER.encode() + b"{{not-json-or-ast"


def digest(data):
    return sha256(data).hexdigest()


def ledger(fields=(), edges=(), applied=None):
    fields = [dict(item) for item in fields]
    edges = [dict(item) for item in edges]
    if applied is None:
        applied = bool(fields or edges)
    return {"applied": applied, "transformed_fields": fields, "dropped_edges": edges}


def expected_record(ledger_value=None, sha=None, size=None, revision=REVISION):
    if ledger_value is None:
        ledger_value = ledger()
    return {
        "schema_version": 1,
        "upstream_execution": "pending",
        "outbound_payload": False,
        "upstream": {
            "project": "microsoft/RPG-ZeroRepo",
            "component": "RPG-Encoder",
            "source": SOURCE,
            "revision": revision,
        },
        "graph": {
            "format": "opaque",
            "sha256": sha or digest(OPAQUE),
            "bytes": len(OPAQUE) if size is None else size,
        },
        "translation_ledger": ledger_value,
    }


class BenchmarkGraphTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.graph = self.base / f"{MARKER}_graph.bin"
        self.graph.write_bytes(OPAQUE)
        self.output = self.base / f"{MARKER}_analysis"
        self.output.mkdir()

    def request(self, **updates):
        request = {
            "graph": str(self.graph),
            "output": str(self.output),
            "source": SOURCE,
            "revision": REVISION,
            "graph_sha256": digest(OPAQUE),
            "translation": ledger(),
        }
        request.update(updates)
        return request

    def cli(self, payload, *args):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=payload,
                              capture_output=True, timeout=15, check=False)

    def rejected(self, value, reason, *args, status=1, secret=None):
        result = self.cli(value, *args)
        self.assertEqual(result.returncode, status)
        self.assertEqual(result.stdout, b"")
        self.assertIn(reason, result.stderr)
        self.assertNotIn(MARKER.encode(), result.stderr + result.stdout)
        if secret is not None:
            self.assertNotIn(secret.encode(), result.stderr + result.stdout)
        return result

    def provenance_path(self):
        return self.output / "graph-provenance.json"

    def test_records_provenance_for_opaque_bytes_without_parsing_or_copying(self):
        before = self.graph.read_bytes()
        self.assertEqual(save_request(self.request()), expected_record())
        result = self.cli(self.request())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"saved: upstream graph provenance\n")
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)
        provenance = self.provenance_path()
        payload = provenance.read_bytes()
        expected_payload = (json.dumps(expected_record(), sort_keys=True,
                                       separators=(",", ":")) + "\n").encode()
        self.assertEqual(payload, expected_payload)
        self.assertNotIn(MARKER.encode(), payload)
        self.assertEqual(json.loads(payload.decode("utf-8")), expected_record())
        self.assertEqual(self.graph.read_bytes(), before)
        self.assertEqual([path.name for path in self.output.iterdir()],
                         ["graph-provenance.json"])

        second = self.cli(self.request())
        self.assertEqual(second.returncode, 0)
        self.assertEqual(provenance.read_bytes(), payload)
        self.assertEqual(self.graph.read_bytes(), before)

    def test_records_explicit_translation_ledger(self):
        ledger_value = ledger(
            fields=[{"field": "module_path",
                     "transformation": "normalised to relative path"}],
            edges=[{"relationship": "pkg.left -> pkg.right",
                    "reason": "external module relationship"}],
        )
        request = self.request(translation=ledger_value)
        record = save_request(request)
        self.assertEqual(record["translation_ledger"], ledger_value)
        result = self.cli(request)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(json.loads(self.provenance_path().read_text(encoding="utf-8")),
                         expected_record(ledger_value))
        self.assertNotIn(MARKER.encode(), self.provenance_path().read_bytes())

    def test_refuses_incomplete_or_inconsistent_translation_evidence(self):
        field_ok = {"field": "module_path", "transformation": "normalised"}
        edge_ok = {"relationship": "left -> right", "reason": "dropped"}
        cases = (
            ("applied with no entries", ledger(applied=True)),
            ("fields without applied", ledger(fields=[field_ok], applied=False)),
            ("edges without applied", ledger(edges=[edge_ok], applied=False)),
            ("field missing transformation", ledger(fields=[{"field": "x"}])),
            ("field extra key", ledger(fields=[{**field_ok, "extra": "x"}])),
            ("field empty", ledger(fields=[{"field": "", "transformation": "x"}])),
            ("field padded", ledger(fields=[{"field": " x", "transformation": "x"}])),
            ("field too long", ledger(fields=[{"field": "x" * 121,
                                               "transformation": "x"}])),
            ("transformation empty", ledger(fields=[{"field": "x",
                                                     "transformation": ""}])),
            ("edge missing reason", ledger(edges=[{"relationship": "x"}])),
            ("edge extra key", ledger(edges=[{**edge_ok, "extra": "x"}])),
            ("relationship empty", ledger(edges=[{"relationship": "",
                                                  "reason": "x"}])),
            ("reason padded", ledger(edges=[{"relationship": "x",
                                             "reason": "x "}])),
            ("duplicate field", ledger(fields=[field_ok,
                                               {**field_ok, "transformation": "other"}])),
            ("duplicate edge", ledger(edges=[edge_ok,
                                             {**edge_ok, "reason": "other"}])),
        )
        for name, translation in cases:
            with self.subTest(name=name):
                self.rejected(self.request(translation=translation),
                              b"incomplete evidence")
                self.assertFalse(self.provenance_path().exists())
        too_many = ledger(fields=[{"field": f"field_{index}", "transformation": "x"}
                                  for index in range(1025)])
        with self.assertRaisesRegex(GraphError, "incomplete evidence"):
            save_request(self.request(translation=too_many))
        for translation in (
            {"applied": False, "transformed_fields": []},
            {"applied": "false", "transformed_fields": [], "dropped_edges": []},
            {"applied": False, "transformed_fields": {}, "dropped_edges": []},
        ):
            with self.subTest(translation=translation):
                self.rejected(self.request(translation=translation),
                              b"invalid request")

    def test_refuses_unpinned_source_and_invalid_digests(self):
        cases = (
            ({"source": "https://example.invalid/fork"},
             b"unpinned upstream source"),
            ({"revision": "main"}, b"unpinned upstream source"),
            ({"revision": "A" * 40}, b"unpinned upstream source"),
            ({"revision": "a" * 39}, b"unpinned upstream source"),
            ({"graph_sha256": "A" * 64}, b"invalid request"),
            ({"graph_sha256": "0" * 64}, b"graph digest mismatch"),
        )
        for updates, reason in cases:
            with self.subTest(updates=updates):
                self.rejected(self.request(**updates), reason)
                self.assertFalse(self.provenance_path().exists())
        tampered = self.request()
        self.graph.write_bytes(OPAQUE + b"tampered")
        self.rejected(tampered, b"graph digest mismatch")
        empty = self.base / f"{MARKER}_empty.bin"
        empty.write_bytes(b"")
        self.rejected(self.request(graph=str(empty), graph_sha256=digest(b"")),
                      b"incomplete evidence")
        self.assertFalse(self.provenance_path().exists())

    def test_rejects_credentials_without_echo(self):
        secrets = (
            "sk-proj-" + "A" * 24,
            "ghp_" + "B" * 24,
            "Authorization: Bearer " + "C" * 12,
            "-----BEGIN PRIVATE KEY-----",
            "https://user:password@example.invalid/repo",
            "api_key = " + "D" * 16,
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl",
        )
        for secret in secrets:
            with self.subTest(secret=secret[:8]):
                for translation in (
                    ledger(fields=[{"field": secret, "transformation": "x"}]),
                    ledger(fields=[{"field": "x", "transformation": secret}]),
                    ledger(edges=[{"relationship": secret, "reason": "x"}]),
                    ledger(edges=[{"relationship": "x", "reason": secret}]),
                ):
                    with self.assertRaisesRegex(GraphError, "credential detected"):
                        save_request(self.request(translation=translation))
                    self.rejected(self.request(translation=translation),
                                  b"credential detected", secret=secret)
                self.rejected(self.request(source=secret), b"credential detected",
                              secret=secret)
        self.assertFalse(self.provenance_path().exists())

    def test_rejects_unsafe_paths_and_unavailable_graph(self):
        self.rejected(self.request(graph="relative/graph.bin"), b"invalid request")
        self.rejected(self.request(output=f"{self.base}/../{MARKER}"),
                      b"invalid request")
        self.rejected(self.request(graph=f"{self.base}/./{MARKER}"),
                      b"invalid request")
        self.rejected(self.request(graph=123), b"invalid request")
        self.rejected(self.request(output=""), b"invalid request")

        missing = self.base / f"{MARKER}_missing"
        self.rejected(self.request(graph=str(missing)), b"graph unavailable")
        self.rejected(self.request(graph=str(self.output)), b"graph unavailable")
        graph_alias = self.base / f"{MARKER}_graph_alias.bin"
        graph_alias.symlink_to(self.graph)
        self.rejected(self.request(graph=str(graph_alias)), b"graph unavailable")
        graph_hard = self.base / f"{MARKER}_graph_hard.bin"
        os.link(self.graph, graph_hard)
        self.rejected(self.request(graph=str(graph_hard)), b"graph unavailable")
        graph_hard.unlink()
        directory_alias = self.base / f"{MARKER}_alias"
        directory_alias.symlink_to(self.base, target_is_directory=True)
        self.rejected(
            self.request(graph=str(directory_alias / self.graph.name)),
            b"graph unavailable")
        output_alias = self.base / f"{MARKER}_output_alias"
        output_alias.symlink_to(self.output, target_is_directory=True)
        self.rejected(self.request(output=str(output_alias)),
                      b"output unavailable")
        self.rejected(self.request(output=str(missing)), b"output unavailable")
        not_dir = self.base / f"{MARKER}_file"
        not_dir.write_text("x", encoding="utf-8")
        self.rejected(self.request(output=str(not_dir)), b"output unavailable")

        same = self.output / "graph-provenance.json"
        same.write_bytes(OPAQUE)
        self.rejected(self.request(graph=str(same), output=str(self.output)),
                      b"output unavailable")
        self.assertEqual(same.read_bytes(), OPAQUE)
        same.unlink()
        with mock.patch.object(benchmark_graph, "MAX_GRAPH_BYTES", 4):
            with self.assertRaisesRegex(GraphError, "graph unavailable"):
                save_request(self.request())
        self.assertFalse(self.provenance_path().exists())

    def test_refuses_unsafe_destination_and_preserves_leftover_temp(self):
        target = self.base / f"{MARKER}_target.json"
        target.write_text("keep", encoding="utf-8")
        provenance = self.provenance_path()
        provenance.symlink_to(target)
        self.rejected(self.request(), b"output unavailable")
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")
        self.assertTrue(provenance.is_symlink())
        provenance.unlink()

        os.link(target, provenance)
        self.rejected(self.request(), b"output unavailable")
        self.assertEqual(provenance.read_text(encoding="utf-8"), "keep")
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")
        provenance.unlink()

        provenance.mkdir()
        self.rejected(self.request(), b"output unavailable")
        provenance.rmdir()

        temp_path = self.output / ".graph-provenance.json.tmp"
        temp_path.write_text("leftover", encoding="utf-8")
        self.rejected(self.request(), b"output unavailable")
        self.assertEqual(temp_path.read_text(encoding="utf-8"), "leftover")
        temp_path.unlink()

        result = self.cli(self.request())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(provenance.read_text(encoding="utf-8")),
                         expected_record())

    def test_opens_and_closes_descriptors_on_success_and_failure(self):
        opened = []
        closed = []
        real_open = os.open
        real_close = os.close

        def tracking_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        def tracking_close(fd):
            closed.append(fd)
            return real_close(fd)

        missing = self.base / f"{MARKER}_absent"
        with mock.patch.object(os, "open", tracking_open), \
                mock.patch.object(os, "close", tracking_close):
            self.assertEqual(save_request(self.request()), expected_record())
            self.assertTrue(opened)
            self.assertEqual(sorted(opened), sorted(closed))
            opened.clear()
            closed.clear()
            with self.assertRaisesRegex(GraphError, "graph unavailable"):
                save_request(self.request(graph=str(missing)))
            self.assertTrue(opened)
            self.assertEqual(sorted(opened), sorted(closed))
            opened.clear()
            closed.clear()
            with self.assertRaisesRegex(GraphError, "output unavailable"):
                save_request(self.request(output=str(missing)))
            self.assertTrue(opened)
            self.assertEqual(sorted(opened), sorted(closed))

    def test_rejects_bad_json_oversize_and_unexpected_arguments(self):
        request = self.request()
        self.rejected(b'{"source": NaN}', b"non-finite JSON number")
        self.rejected(f'{{"{MARKER}":0,"{MARKER}":1}}'.encode(),
                      b"duplicate JSON field")
        self.rejected(f'{{"{MARKER}"'.encode(), b"invalid JSON")
        self.rejected(b"\xff", b"invalid JSON")
        raw = json.dumps(request).encode()
        self.rejected(raw + b" " * 65536, b"request exceeds size limit")
        self.rejected(b"[]", b"invalid request")
        self.rejected(b"", b"unreadable or invalid JSON")
        incomplete = self.request()
        del incomplete["translation"]
        self.rejected(incomplete, b"invalid request")
        extra = self.request()
        extra[MARKER] = "x"
        self.rejected(extra, b"invalid request")
        self.rejected(b"", b"usage:", f"/{MARKER}/request.json", status=2)

    def test_help_marks_upstream_execution_pending(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = self.cli(b"", flag)
                self.assertEqual(result.returncode, 0)
                self.assertIn(b"usage:", result.stdout)
                self.assertIn(b"execution is pending", result.stdout)
                self.assertEqual(result.stderr, b"")
                self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
