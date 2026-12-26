"""Run or replay a versioned Ollama Cloud training-data job (Python 3.11+, POSIX)."""
import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
from time import sleep

import ollama_cloud_generator as cloud

VERSION = 1
TYPES = {"string": str, "integer": int, "boolean": bool, "null": type(None)}
VERDICT = {"accepted": "boolean"}
ERRORS = {"request_error", "rate_limit", "invalid_json", "unsafe_response", "interrupted"}


class JobError(Exception):
    """A fixed, safe diagnostic for the CLI."""


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode("utf-8")


def digest(data):
    return sha256(data).hexdigest()


def valid_shape(shape):
    if isinstance(shape, dict):
        return all(name and valid_shape(child) for name, child in shape.items())
    if isinstance(shape, list):
        return len(shape) == 1 and valid_shape(shape[0])
    return isinstance(shape, str) and shape in TYPES


def matches(shape, value):
    if isinstance(shape, dict):
        return (isinstance(value, dict) and value.keys() == shape.keys()
                and all(matches(child, value[name]) for name, child in shape.items()))
    if isinstance(shape, list):
        return isinstance(value, list) and all(matches(shape[0], item) for item in value)
    return type(value) is TYPES[shape]


def text(value):
    return isinstance(value, str) and bool(value.strip())


def validate(spec):
    required = {"task", "prompt_version", "schema_version", "writer_model", "verifier_model",
                "writer_prompt", "verifier_prompt", "schema", "seed", "attempts", "cases"}
    if not isinstance(spec, dict) or spec.keys() != required:
        raise JobError("Invalid job specification fields")
    if spec["task"] not in ("generate", "augment", "label", "verify"):
        raise JobError("Unsupported job task")
    for field in ("prompt_version", "schema_version", "writer_prompt", "verifier_prompt"):
        if not text(spec[field]):
            raise JobError("Prompt instructions and versions must be nonempty strings")
    for role, family in (("writer", "deepseek"), ("verifier", "kimi-k3")):
        model = spec[f"{role}_model"]
        cloud.validate_model_tag(model)
        name = model.split(":", 1)[0].rsplit("/", 1)[-1].lower()
        if name != family and not name.startswith(family + "-"):
            raise JobError("Use a DeepSeek writer and an independent Kimi K3 verifier")
    if not isinstance(spec["schema"], dict) or not valid_shape(spec["schema"]):
        raise JobError("Invalid task schema")
    if (type(spec["seed"]) is not int or not 0 <= spec["seed"] < 2**31
            or type(spec["attempts"]) is not int or not 1 <= spec["attempts"] <= 5):
        raise JobError("Use a nonnegative 31-bit seed and 1 to 5 attempts per role")
    ids = set()
    if not isinstance(spec["cases"], list) or not spec["cases"]:
        raise JobError("Provide a nonempty list of cases")
    for case in spec["cases"]:
        if (not isinstance(case, dict) or case.keys() != {"id", "source", "input"}
                or not text(case["id"]) or case["id"] in ids
                or not matches({"uri": "string", "revision": "string"}, case["source"])
                or not all(map(text, case["source"].values()))):
            raise JobError("Cases require unique IDs, input, and source URI and revision")
        ids.add(case["id"])


@contextmanager
def locked(root, create):
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise JobError("Run directory must be private (mode 0700) and not a symlink")
    fd = os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobError("Run directory is already in use") from None
        yield
    finally:
        os.close(fd)


def save(path, data):
    temp = path.with_name(f".{path.name}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def load(data, key=None):
    if key is not None and key.encode() in data:
        raise JobError("Credential detected in job data")
    value = cloud.parse_json(data)
    normalized = encode(value)
    if key is not None and key.encode() in normalized:
        raise JobError("Credential detected in job data")
    return value


def attempt_seed(spec, case, role, index):
    data = encode([spec["seed"], case["id"], role, index])
    return int(digest(data)[:8], 16) & (2**31 - 1)


def stage(spec, case, history, role):
    """Reduce saved attempts to pending, successful, or a final failure code."""
    schema = spec["schema"] if role == "writer" else VERDICT
    last = None
    if not isinstance(history, list) or len(history) > spec["attempts"]:
        raise JobError("Invalid checkpoint")
    for index, entry in enumerate(history):
        if (not isinstance(entry, dict) or type(entry.get("seed")) is not int
                or entry["seed"] != attempt_seed(spec, case, role, index) or last == "valid"):
            raise JobError("Invalid checkpoint")
        if entry.keys() == {"seed", "response"} and isinstance(entry["response"], dict):
            last = "valid" if matches(schema, entry["response"]) else "invalid_schema"
        elif (entry.keys() == {"seed", "error"} and isinstance(entry["error"], str)
              and entry["error"] in ERRORS):
            last = entry["error"]
        else:
            raise JobError("Invalid checkpoint")
    if last == "valid":
        return "valid"
    return last if len(history) == spec["attempts"] else "pending"


def fill(spec, case, path, state, role):
    history = state[role]
    status = stage(spec, case, history, role)
    if status != "pending":
        return status
    context = {"task": spec["task"], "schema": spec["schema"], "input": case["input"]}
    if role == "verifier":
        context["candidate"] = state["writer"][-1]["response"]
        context["verdict_schema"] = VERDICT
        constraint = 'Judge the candidate against the task, schema and input. Return {"accepted":true} or {"accepted":false}.'
    else:
        constraint = "Produce a record matching the task schema. Every field is required; no extra fields."
    prompt = f"{spec[f'{role}_prompt']}\n\n{constraint}\n\n{encode(context).decode('utf-8')}"
    while status == "pending":
        seed = attempt_seed(spec, case, role, len(history))
        # Charge the attempt before sending it: an interrupted request may have reached Cloud.
        history.append({"seed": seed, "error": "interrupted"})
        save(path, encode(state))
        try:
            response = cloud.generate(spec[f"{role}_model"], prompt, seed=seed)
        except cloud.GenerationError as exc:
            code = exc.code if exc.code in ERRORS else "request_error"
            history[-1] = {"seed": seed, "error": code}
        else:
            history[-1] = {"seed": seed, "response": response}
        save(path, encode(state))
        status = stage(spec, case, history, role)
        if status == "pending" and history[-1].get("error") in {"rate_limit", "request_error"}:
            sleep(2 ** (len(history) - 1))
    return status


def exports(root, bundle, *, online, key=None):
    spec = bundle["spec"]
    hashes = {"job.json": digest((root / "job.json").read_bytes())}
    accepted, quarantine = [], []
    for index, case in enumerate(spec["cases"]):
        path = root / f"case-{index:08d}.json"
        state = {"writer": [], "verifier": []}
        if path.exists():
            state = load(path.read_bytes(), key)
        elif not online:
            raise JobError("Missing checkpoint; replay requires a completed run")
        if not isinstance(state, dict) or state.keys() != {"writer", "verifier"}:
            raise JobError("Invalid checkpoint")
        writer = stage(spec, case, state["writer"], "writer")
        verifier = stage(spec, case, state["verifier"], "verifier")
        if writer != "valid" and state["verifier"]:
            raise JobError("Invalid checkpoint stage order")
        if online:
            writer = fill(spec, case, path, state, "writer")
            if writer == "valid":
                verifier = fill(spec, case, path, state, "verifier")
        if writer == "pending" or (writer == "valid" and verifier == "pending"):
            raise JobError("Incomplete checkpoint; resume the run before replay")
        row = {"id": case["id"], "source": case["source"]}
        if writer == "valid" and verifier == "valid" and state["verifier"][-1]["response"]["accepted"]:
            accepted.append({**row, "record": state["writer"][-1]["response"]})
        else:
            role = "verifier" if writer == "valid" else "writer"
            reason = ("rejected" if verifier == "valid" else verifier) if role == "verifier" else writer
            quarantine.append({**row, "role": role, "reason": reason})
        hashes[path.name] = digest(path.read_bytes())
    outputs = {"accepted.jsonl": b"".join(map(encode, accepted)),
               "quarantine.jsonl": b"".join(map(encode, quarantine))}
    hashes.update({name: digest(data) for name, data in outputs.items()})
    manifest = {"version": VERSION, "counts": {"total": len(spec["cases"]),
                "accepted": len(accepted), "quarantined": len(quarantine)}, "sha256": hashes}
    manifest.update({field: spec[field] for field in ("task", "prompt_version", "schema_version",
                                                     "writer_model", "verifier_model", "seed")})
    manifest_bytes = encode(manifest)
    path = root / "manifest.json"
    if (not online or path.exists()) and path.read_bytes() != manifest_bytes:
        raise JobError("Manifest does not match saved responses and reproduced exports")
    for name, data in outputs.items():
        save(root / name, data)
    if online:
        save(path, manifest_bytes)


def run(root, spec_path):
    key = cloud.require_credential()
    spec = load(spec_path.read_bytes(), key)
    validate(spec)
    bundle = {"version": VERSION, "spec": spec}
    with locked(root, create=True):
        path = root / "job.json"
        if path.exists():
            if path.read_bytes() != encode(bundle):
                raise JobError("Job specification changed; use a new run directory")
        else:
            if any(child.name not in {".lock", ".job.json.tmp"} for child in root.iterdir()):
                raise JobError("Start with a dedicated, empty run directory")
            save(path, encode(bundle))
        # A finished run is immutable; even a missing checkpoint must not trigger calls.
        exports(root, bundle, online=not (root / "manifest.json").exists(), key=key)


def replay(root):
    with locked(root, create=False):
        bundle = load((root / "job.json").read_bytes())
        if (not isinstance(bundle, dict) or bundle.keys() != {"version", "spec"}
                or bundle["version"] != VERSION):
            raise JobError("Unsupported checkpoint format")
        validate(bundle["spec"])
        exports(root, bundle, online=False)


def main(argv=None):
    parser = cloud.SafeParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("run")
    start.add_argument("--spec", type=Path, required=True)
    start.add_argument("--run-dir", type=Path, required=True)
    sub.add_parser("replay").add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            run(args.run_dir, args.spec)
        else:
            replay(args.run_dir)
    except KeyboardInterrupt:
        print("Error: interrupted; rerun to resume", file=sys.stderr)
    except (JobError, cloud.GenerationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except (OSError, ValueError, RecursionError):
        print("Error: could not read or write valid job data", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
