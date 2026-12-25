"""Compare one rebuilt synthetic counterpart with recorded local expectations."""
from __future__ import annotations

import ast
import builtins
from contextlib import contextmanager
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

MAX_REQUEST_BYTES = 65_536
MAX_FILES = 50_000
MAX_FILE_BYTES = 262_144
MAX_DEPTH = 32
MAX_PROBES = 64
MAX_CHECK = 128
USAGE = "usage: benchmark_counterpart.py < comparison.json"
ACCEPTED = "accepted: counterpart structure matched"
REJECTED = "unreadable or invalid JSON"
EXCLUDED = frozenset({
    "vendor", "vendors", "third_party", "third-party", "node_modules", "deps",
    "dist", "build", "out", "target", "coverage", "generated", "gen", "__pycache__",
    "venv", "site-packages", "bower_components", "external", "_build", "_generated",
    "thirdparty", "vendored",
})
GENERATED_NAMES = (".generated.", "_generated.", ".gen.", ".g.", ".min.", ".pb.", "_pb2.")
BUILD_FILES = frozenset({"pyproject.toml", "package.json", "makefile", "cargo.toml",
                         "go.mod", "pom.xml", "build.gradle", "build.gradle.kts"})
IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
EXPECTATION_FIELDS = frozenset({"build", "module_edges", "interfaces", "behavior"})

# Behavior probes run only synthetic pure functions in a restricted subprocess.
ALLOWED_NODES = {
    "Module", "FunctionDef", "ClassDef", "arguments", "arg", "Return", "Assign",
    "AugAssign", "If", "For", "While", "Continue", "Break", "Pass", "Expr", "Lambda",
    "Name", "Load", "Store", "Constant", "List", "Dict", "Set", "Tuple", "ListComp",
    "SetComp", "DictComp", "GeneratorExp", "comprehension", "Call", "keyword",
    "Attribute", "Subscript", "Slice", "IfExp", "BoolOp", "And", "Or", "UnaryOp",
    "Not", "USub", "UAdd", "BinOp", "Add", "Sub", "Mult", "Div", "FloorDiv", "Mod",
    "Compare", "Eq", "NotEq", "Lt", "LtE", "Gt", "GtE", "In", "NotIn", "Is",
    "IsNot", "Starred", "BitOr", "BitAnd",
}
SAFE_METHODS = frozenset(("append", "extend", "get", "setdefault", "pop", "copy",
                          "keys", "values", "items", "add", "discard", "sort",
                          "reverse", "index", "count", "update"))
SAFE_BUILTINS = {name: getattr(builtins, name) for name in (
    "abs", "all", "any", "bool", "dict", "enumerate", "int", "len", "list",
    "max", "min", "range", "reversed", "set", "sorted", "str", "sum", "tuple",
    "zip", "object", "__build_class__",
)}


class CounterpartError(ValueError):
    """A fixed rejection; input paths, markers, and parser text are never included."""


def require(condition, reason):
    if not condition:
        raise CounterpartError(reason)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def reject_constant(_value):
    raise CounterpartError("non-finite JSON number")


def _excluded(name):
    return (name.startswith(".") or name in EXCLUDED
            or any(marker in name for marker in GENERATED_NAMES))


def _directory_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _opened(name, flags, parent=None):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _identity(info):
    return info.st_dev, info.st_ino


@contextmanager
def _descend(parent, parts, ancestors):
    ancestors.add(_identity(os.fstat(parent)))
    with _opened(parts[0], _directory_flags(), parent) as fd:
        if len(parts) == 1:
            yield fd, ancestors
        else:
            with _descend(fd, parts[1:], ancestors) as result:
                yield result


@contextmanager
def _root(path):
    parts = path.split("/")[1:] if path.startswith("/") else []
    if (not path.startswith("/") or not parts or len(parts) > MAX_DEPTH
            or any(not part or part in {".", ".."} or _excluded(part.lower())
                   for part in parts)):
        raise CounterpartError("counterpart unavailable")
    with _opened("/", _directory_flags()) as start:
        with _descend(start, parts, set()) as result:
            yield result


def _read(parent, name, info):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _opened(name, flags, parent) as fd:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or _identity(opened) != _identity(info)):
            raise CounterpartError("counterpart unavailable")
        chunks = []
        remaining = MAX_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > MAX_FILE_BYTES:
            raise CounterpartError("counterpart unavailable")
        return data


def _walk(fd, device, prefix, result, budget, depth=0):
    if depth > MAX_DEPTH:
        raise CounterpartError("counterpart unavailable")
    with os.scandir(fd) as entries:
        for entry in entries:
            budget[0] -= 1
            if budget[0] < 0:
                raise CounterpartError("counterpart unavailable")
            name = entry.name
            lower = name.lower()
            if _excluded(name):
                continue
            info = entry.stat(follow_symlinks=False)
            if info.st_dev != device:
                continue
            if stat.S_ISDIR(info.st_mode):
                with _opened(entry.name, _directory_flags(), fd) as child:
                    if _identity(os.fstat(child)) != _identity(info):
                        raise CounterpartError("counterpart unavailable")
                    _walk(child, device, prefix + [name], result, budget, depth + 1)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                rel = "/".join(prefix + [name])
                if lower in BUILD_FILES:
                    result["build"].append(rel)
                if lower.endswith(".py"):
                    data = _read(fd, entry.name, info)
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError:
                        raise CounterpartError("counterpart unavailable")
                    result["sources"][rel] = text


def _scan_root(path):
    try:
        with _root(path) as (fd, _ancestors):
            result = {"build": [], "sources": {}}
            _walk(fd, os.fstat(fd).st_dev, [], result, [MAX_FILES])
    except CounterpartError:
        raise
    except (OSError, ValueError, NotImplementedError, AttributeError):
        pass
    else:
        result["build"].sort()
        return result
    raise CounterpartError("counterpart unavailable")


def _valid_rel(value):
    return (type(value) is str and 0 < len(value) <= 240
            and not value.startswith("/") and "\\" not in value and "\0" not in value
            and all(part and part not in {".", ".."} for part in value.split("/")))


def _valid_arg_name(value):
    if type(value) is not str or len(value) > 80:
        return False
    if value.startswith("**"):
        return bool(IDENTIFIER.fullmatch(value[2:]))
    if value.startswith("*"):
        return bool(IDENTIFIER.fullmatch(value[1:]))
    return bool(IDENTIFIER.fullmatch(value))


def _valid_name(value):
    return type(value) is str and len(value) <= 80 and not value.startswith("_") \
        and bool(IDENTIFIER.fullmatch(value))


def _validate_signature(args, defaults):
    require(type(args) is list and len(args) <= 64, "invalid request")
    require(all(_valid_arg_name(arg) for arg in args), "invalid request")
    require(type(defaults) is int and 0 <= defaults <= len(args), "invalid request")


def validate_expectations(expectations):
    require(type(expectations) is dict and set(expectations) == EXPECTATION_FIELDS,
            "invalid request")
    build = expectations["build"]
    require(type(build) is list and len(build) <= 256, "invalid request")
    require(all(_valid_rel(rel) for rel in build), "invalid request")
    edges = expectations["module_edges"]
    require(type(edges) is list and len(edges) <= 4000, "invalid request")
    for edge in edges:
        require(type(edge) is list and len(edge) == 2
                and all(_valid_rel(rel) for rel in edge), "invalid request")
    interfaces = expectations["interfaces"]
    require(type(interfaces) is list and len(interfaces) <= 1000, "invalid request")
    for item in interfaces:
        require(type(item) is dict and _valid_rel(item.get("module")), "invalid request")
        kind = item.get("kind")
        if kind == "function":
            require(set(item) == {"module", "kind", "name", "args", "defaults"},
                    "invalid request")
            require(_valid_name(item["name"]), "invalid request")
            _validate_signature(item["args"], item["defaults"])
        elif kind == "class":
            require(set(item) == {"module", "kind", "name", "methods"}, "invalid request")
            require(_valid_name(item["name"]), "invalid request")
            methods = item["methods"]
            require(type(methods) is list and len(methods) <= MAX_CHECK, "invalid request")
            for method in methods:
                require(type(method) is dict
                        and set(method) == {"name", "args", "defaults"}, "invalid request")
                require(_valid_name(method["name"]), "invalid request")
                _validate_signature(method["args"], method["defaults"])
        else:
            raise CounterpartError("invalid request")
    behavior = expectations["behavior"]
    require(type(behavior) is list and len(behavior) <= MAX_PROBES, "invalid request")
    for probe in behavior:
        require(type(probe) is dict
                and set(probe) == {"module", "function", "args", "result"},
                "invalid request")
        require(_valid_rel(probe["module"]) and _valid_name(probe["function"]),
                "invalid request")
        require(type(probe["args"]) is list and len(probe["args"]) <= 32,
                "invalid request")


def _trees(sources):
    trees = {}
    for rel, text in sources.items():
        try:
            tree = ast.parse(text, filename=rel)
            compile(tree, rel, "exec")
        except (SyntaxError, ValueError, TypeError, RecursionError):
            raise CounterpartError("build mismatch")
        trees[rel] = tree
    return trees


def _resolve(sources):
    def resolve(parts):
        if not parts:
            return None
        joined = "/".join(parts)
        for candidate in (joined + ".py", joined + "/__init__.py"):
            if candidate in sources:
                return candidate
        return None
    return resolve


def extract_module_edges(sources, trees):
    resolve = _resolve(sources)
    edges = set()
    for rel in sorted(sources):
        tree = trees[rel]
        parts = rel.split("/")
        base = parts[:-1]

        def add(target):
            if target and target != rel:
                edges.add((rel, target))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(resolve(alias.name.split(".")))
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    ups = node.level - 1
                    if ups > len(base):
                        continue
                    prefix = (base[:len(base) - ups] if ups else list(base))
                    prefix = prefix + (node.module.split(".") if node.module else [])
                    if node.module:
                        add(resolve(prefix))
                    for alias in node.names:
                        if alias.name != "*":
                            add(resolve(prefix + alias.name.split(".")))
                elif node.module:
                    module_parts = node.module.split(".")
                    add(resolve(module_parts))
                    for alias in node.names:
                        if alias.name != "*":
                            add(resolve(module_parts + alias.name.split(".")))
    return sorted([list(edge) for edge in edges])


def _signature(node):
    arguments = node.args
    names = [arg.arg for arg in (*arguments.posonlyargs, *arguments.args)]
    if arguments.vararg:
        names.append("*" + arguments.vararg.arg)
    names.extend(arg.arg for arg in arguments.kwonlyargs)
    if arguments.kwarg:
        names.append("**" + arguments.kwarg.arg)
    defaults = len(arguments.defaults) + sum(
        1 for default in arguments.kw_defaults if default is not None)
    return names, defaults


def extract_interfaces(sources, trees):
    items = []
    for rel in sorted(sources):
        for node in trees[rel].body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("_"):
                    continue
                args, defaults = _signature(node)
                items.append({"module": rel, "kind": "function", "name": node.name,
                              "args": args, "defaults": defaults})
            elif isinstance(node, ast.ClassDef):
                if node.name.startswith("_"):
                    continue
                methods = []
                for child in node.body:
                    if (isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and not child.name.startswith("_")):
                        args, defaults = _signature(child)
                        methods.append({"name": child.name, "args": args,
                                        "defaults": defaults})
                methods.sort(key=lambda method: method["name"])
                items.append({"module": rel, "kind": "class", "name": node.name,
                              "methods": methods})
    items.sort(key=lambda item: (item["module"], item["kind"], item["name"]))
    return items


def _normalized_interfaces(items):
    normalized = []
    for item in items:
        if item["kind"] == "function":
            normalized.append({"module": item["module"], "kind": "function",
                               "name": item["name"], "args": list(item["args"]),
                               "defaults": item["defaults"]})
        else:
            methods = sorted(({"name": method["name"], "args": list(method["args"]),
                               "defaults": method["defaults"]}
                              for method in item["methods"]),
                             key=lambda method: method["name"])
            normalized.append({"module": item["module"], "kind": "class",
                               "name": item["name"], "methods": methods})
    normalized.sort(key=lambda item: (item["module"], item["kind"], item["name"]))
    return normalized


def _safe_namespace(text):
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if type(node).__name__ not in ALLOWED_NODES:
            raise ValueError("unsupported node")
        if isinstance(node, ast.Name) and node.id.startswith("_"):
            raise ValueError("private name")
        if isinstance(node, ast.Attribute) and node.attr not in SAFE_METHODS:
            raise ValueError("attribute outside probe interface")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("_") or node.decorator_list:
                raise ValueError("unsupported function")
        if isinstance(node, ast.ClassDef):
            if node.name.startswith("_") or node.decorator_list or node.bases:
                raise ValueError("unsupported class")
        if isinstance(node, ast.Constant) and type(node.value) not in {
                str, int, bool, float, type(None)}:
            raise ValueError("unsupported constant")
    namespace = {"__builtins__": SAFE_BUILTINS, "__name__": "synthetic_counterpart"}
    exec(compile(tree, "<counterpart module>", "exec"), namespace)
    return namespace


def _evaluate_probes(request):
    require(type(request) is dict and set(request) == {"root", "probes"},
            "invalid request")
    root = request["root"]
    probes = request["probes"]
    require(type(root) is str and root.startswith("/") and "\0" not in root,
            "invalid request")
    require(type(probes) is list and len(probes) <= MAX_PROBES, "invalid request")
    root_path = Path(root).resolve()
    cache = {}
    passed = 0
    for probe in probes:
        ok = False
        try:
            module = probe["module"]
            path = (root_path / module).resolve()
            require(path.is_relative_to(root_path), "invalid probe path")
            if module not in cache:
                cache[module] = _safe_namespace(path.read_text(encoding="utf-8"))
            function = cache[module][probe["function"]]
            require(callable(function), "missing function")
            args = json.loads(json.dumps(probe["args"]))
            value = function(*args)
            ok = (json.dumps(value, sort_keys=True, separators=(",", ":"))
                  == json.dumps(probe["result"], sort_keys=True, separators=(",", ":")))
        except Exception:
            ok = False
        passed += int(ok)
    return {"passed": passed, "total": len(probes)}


def _child_main():
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        require(len(raw) <= MAX_REQUEST_BYTES, "invalid request")
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                             parse_constant=reject_constant)
        result = _evaluate_probes(request)
    except Exception:
        print(json.dumps({"passed": 0, "total": 0}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


def _check_behavior(root, probes):
    if not probes:
        return
    payload = json.dumps({"root": root, "probes": probes}).encode()
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--evaluate"],
            input=payload, capture_output=True, timeout=5, check=False, env={},
        )
    except (OSError, subprocess.SubprocessError):
        raise CounterpartError("behavior mismatch")
    if result.returncode != 0:
        raise CounterpartError("behavior mismatch")
    try:
        report = json.loads(result.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise CounterpartError("behavior mismatch")
    if (type(report) is not dict or report.get("total") != len(probes)
            or report.get("passed") != len(probes)):
        raise CounterpartError("behavior mismatch")


def compare(root, expectations):
    """Compare a local counterpart root with validated recorded expectations."""
    validate_expectations(expectations)
    scan = _scan_root(root)
    trees = _trees(scan["sources"])
    if sorted(scan["build"]) != sorted(expectations["build"]):
        raise CounterpartError("build mismatch")
    edges = extract_module_edges(scan["sources"], trees)
    expected_edges = sorted((list(edge) for edge in expectations["module_edges"]),
                            key=lambda edge: (edge[0], edge[1]))
    if edges != expected_edges:
        raise CounterpartError("module edges mismatch")
    interfaces = extract_interfaces(scan["sources"], trees)
    if interfaces != _normalized_interfaces(expectations["interfaces"]):
        raise CounterpartError("interface mismatch")
    _check_behavior(root, expectations["behavior"])
    return {"build": len(scan["build"]), "module_edges": len(edges),
            "interfaces": len(interfaces), "behavior": len(expectations["behavior"])}


def compare_request(request):
    require(type(request) is dict and set(request) == {"root", "expectations"},
            "invalid request")
    root = request["root"]
    require(type(root) is str and 0 < len(root) <= 8192, "invalid request")
    expectations = request["expectations"]
    validate_expectations(expectations)
    return compare(root, expectations)


def main():
    args = sys.argv[1:]
    if args == ["--evaluate"]:
        return _child_main()
    if args in (["-h"], ["--help"]):
        print(__doc__)
        print(USAGE)
        return 0
    if args:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        require(len(raw) <= MAX_REQUEST_BYTES, "comparison request exceeds size limit")
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                             parse_constant=reject_constant)
        compare_request(request)
    except CounterpartError as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print(f"rejected: {REJECTED}", file=sys.stderr)
        return 1
    print(ACCEPTED)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
