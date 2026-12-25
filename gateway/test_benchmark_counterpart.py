"""Local structural comparison regressions using synthetic counterparts only."""
from copy import deepcopy
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import mock
import unittest

from benchmark_counterpart import CounterpartError, compare

SCRIPT = Path(__file__).with_name("benchmark_counterpart.py")
RNG = random.Random(211)
MARKER = f"SYNTHETIC_MARKER_{RNG.getrandbits(64):016x}"

CALC = '''def add(left, right):
    return left + right


def scale(value, factor=2):
    return value * factor


class Accumulator:
    def total(self, items):
        return sum(items)
'''

USER = "from calc import add\n\n\ndef run(values):\n    return add(values[0], values[1])\n"


def expectations():
    return {
        "build": ["pyproject.toml"],
        "module_edges": [["user.py", "calc.py"]],
        "interfaces": [
            {"module": "calc.py", "kind": "class", "name": "Accumulator",
             "methods": [{"name": "total", "args": ["self", "items"], "defaults": 0}]},
            {"module": "calc.py", "kind": "function", "name": "add",
             "args": ["left", "right"], "defaults": 0},
            {"module": "calc.py", "kind": "function", "name": "scale",
             "args": ["value", "factor"], "defaults": 1},
            {"module": "user.py", "kind": "function", "name": "run",
             "args": ["values"], "defaults": 0},
        ],
        "behavior": [
            {"module": "calc.py", "function": "add", "args": [2, 3], "result": 5},
            {"module": "calc.py", "function": "scale", "args": [4], "result": 8},
            {"module": "calc.py", "function": "scale", "args": [4, 3], "result": 12},
        ],
    }


class BenchmarkCounterpartTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / f"{MARKER}_counterpart"
        self.root.mkdir()
        self.write("pyproject.toml", '[project]\nname = "synthetic"\n')
        self.write("calc.py", CALC)
        self.write("user.py", USER)

    def write(self, name, text, root=None):
        path = (root or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def request(self, root=None, exp=None):
        return {"root": str(root or self.root),
                "expectations": deepcopy(exp if exp is not None else expectations())}

    def cli(self, payload, *args):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=payload,
                              capture_output=True, timeout=15, check=False)

    def rejected(self, value, reason, *args, status=1):
        result = self.cli(value, *args)
        self.assertEqual(result.returncode, status)
        self.assertEqual(result.stdout, b"")
        self.assertIn(reason, result.stderr)
        self.assertNotIn(MARKER.encode(), result.stderr + result.stdout)
        return result

    def test_accepts_matching_counterpart_without_writing_or_echoing(self):
        snapshot = {path.relative_to(self.root).as_posix(): path.read_bytes()
                    for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(compare(str(self.root), expectations()),
                         {"build": 1, "module_edges": 1, "interfaces": 4, "behavior": 3})
        result = self.cli(self.request())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"accepted: counterpart structure matched\n")
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(MARKER.encode(), result.stdout + result.stderr)
        after = {path.relative_to(self.root).as_posix(): path.read_bytes()
                 for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(after, snapshot)

    def test_scan_root_closes_directory_descriptors(self):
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

        exp = expectations()
        exp["behavior"] = []
        missing = self.base / f"{MARKER}_absent"
        with mock.patch.object(os, "open", tracking_open), \
                mock.patch.object(os, "close", tracking_close):
            self.assertEqual(compare(str(self.root), exp)["build"], 1)
            self.assertTrue(opened)
            self.assertEqual(sorted(opened), sorted(closed))
            opened.clear()
            closed.clear()
            with self.assertRaisesRegex(CounterpartError, "counterpart unavailable"):
                compare(str(missing), exp)
            self.assertTrue(opened)
            self.assertEqual(sorted(opened), sorted(closed))

    def test_comparison_ignores_expectation_list_order(self):
        exp = expectations()
        exp["build"].reverse()
        exp["module_edges"].reverse()
        next(item for item in exp["interfaces"]
             if item["kind"] == "class")["methods"].reverse()
        exp["interfaces"].reverse()
        exp["behavior"].reverse()
        self.assertEqual(compare(str(self.root), exp)["build"], 1)

    def test_scan_does_not_execute_project_code(self):
        self.write("user.py", USER + f'\nraise RuntimeError("{MARKER}")\n')
        result = self.cli(self.request())
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertNotIn(MARKER.encode(), result.stdout)

    def test_rejects_broken_interfaces(self):
        for old, new in (
            ("def add(left, right):", "def add(left):"),
            ("def scale(value, factor=2):", "def scale(value, factor=2, extra=0):"),
            ("def total(self, items):", "def total(self, items, extra=0):"),
            ("def scale(value, factor=2):", "def _scale(value, factor=2):"),
        ):
            with self.subTest(new=new):
                self.write("calc.py", CALC.replace(old, new))
                with self.assertRaisesRegex(CounterpartError, "interface mismatch"):
                    compare(str(self.root), expectations())
                self.rejected(self.request(), b"interface mismatch")

    def test_rejects_changed_module_edges(self):
        self.write("user.py", "def run(values):\n    return values[0]\n")
        self.rejected(self.request(), b"module edges mismatch")
        self.write("user.py", USER)
        self.write("other.py", "pass\n")
        self.write("calc.py", "import other\n" + CALC)
        self.rejected(self.request(), b"module edges mismatch")

    def test_resolves_relative_and_package_import_edges(self):
        for index, import_line in enumerate(("from . import calc", "from .calc import add")):
            with self.subTest(import_line=import_line):
                root = self.base / f"{MARKER}_{index}"
                root.mkdir()
                self.write("pkg/__init__.py", "", root)
                self.write("pkg/calc.py", "def add(left, right):\n    return left + right\n", root)
                self.write("pkg/user.py", import_line + "\n", root)
                exp = {
                    "build": [],
                    "module_edges": [["pkg/user.py", "pkg/calc.py"]],
                    "interfaces": [
                        {"module": "pkg/calc.py", "kind": "function", "name": "add",
                         "args": ["left", "right"], "defaults": 0},
                    ],
                    "behavior": [],
                }
                self.assertEqual(compare(str(root), exp)["module_edges"], 1)

    def test_rejects_build_metadata_and_syntax_changes(self):
        (self.root / "pyproject.toml").unlink()
        self.rejected(self.request(), b"build mismatch")
        self.write("pyproject.toml", "")
        self.write("package.json", "{}\n")
        self.rejected(self.request(), b"build mismatch")
        (self.root / "package.json").unlink()
        self.write("Makefile", "all:\n\t@true\n")
        self.rejected(self.request(), b"build mismatch")
        (self.root / "Makefile").unlink()
        self.write("calc.py", "def broken(:\n")
        self.rejected(self.request(), b"build mismatch")

    def test_rejects_behavior_mismatch(self):
        self.write("calc.py", CALC.replace("return left + right", "return left - right"))
        self.rejected(self.request(), b"behavior mismatch")
        self.write("calc.py", CALC.replace("return left + right", "return left / 0"))
        self.rejected(self.request(), b"behavior mismatch")

    def test_behavior_probe_rejects_imports_and_escaping_paths(self):
        self.write("calc.py", "import os\n" + CALC)
        self.rejected(self.request(), b"behavior mismatch")
        self.write("calc.py", CALC)
        exp = expectations()
        exp["behavior"] = [{"module": f"../{MARKER}.py", "function": "add",
                            "args": [1, 2], "result": 3}]
        self.rejected(self.request(exp=exp), b"invalid request")

    def test_rejects_invalid_and_unsafe_requests_without_echo(self):
        request = self.request()
        bad = deepcopy(request)
        bad[MARKER] = 1
        cases = (
            (bad, b"invalid request"),
            ({"root": request["root"]}, b"invalid request"),
            ({"root": "relative/path", "expectations": expectations()}, b"counterpart unavailable"),
            ({"root": str(self.base / f"{MARKER}_missing"),
              "expectations": expectations()}, b"counterpart unavailable"),
        )
        alias = self.base / f"{MARKER}_alias"
        alias.symlink_to(self.root, target_is_directory=True)
        cases += (({"root": str(alias), "expectations": expectations()},
                   b"counterpart unavailable"),)
        for key, value in (
            ("build", [f"../{MARKER}"]),
            ("module_edges", [["calc.py"]]),
            ("interfaces", [{"module": "calc.py", "kind": "unknown", "name": "add"}]),
            ("behavior", [{"module": "calc.py", "function": "_add",
                           "args": [], "result": 0}]),
        ):
            bad = expectations()
            bad[key] = value
            cases += (({"root": request["root"], "expectations": bad}, b"invalid request"),)
        for value, reason in cases:
            with self.subTest(reason=reason):
                self.rejected(value, reason)
        self.rejected(b'{"root": NaN}', b"non-finite JSON number")
        self.rejected(b'{"root": "/a", "root": "/b"}', b"duplicate JSON field")
        self.rejected(f'{{"{MARKER}"'.encode(), b"invalid JSON")
        self.rejected(json.dumps(request).encode() + b" " * 65536,
                      b"exceeds size limit")
        self.rejected(b"", b"usage:", f"/{MARKER}/request.json", status=2)

    def test_help(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = self.cli(b"", flag)
                self.assertEqual(result.returncode, 0)
                self.assertIn(b"usage:", result.stdout)
                self.assertEqual(result.stderr, b"")


if __name__ == "__main__":
    unittest.main()
