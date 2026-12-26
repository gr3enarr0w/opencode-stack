"""Standalone, single-request JSON generation for training-data jobs (POSIX)."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
from time import monotonic, sleep

_SLOT_COUNT = 3
_SLOT_WAIT_SECONDS = 120
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MODEL_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]*:[A-Za-z0-9][A-Za-z0-9_.-]*")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


class GenerationError(Exception):
    """A safe-to-report failure without request or response details."""

    def __init__(self, message, code="request_error"):
        super().__init__(message)
        self.code = code


def parse_json(data):
    """Read JSON without silently discarding duplicate keys or accepting NaN."""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    def invalid(_):
        raise ValueError("Invalid JSON constant")

    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid)


def _lock_root():
    # Fixed per user, independent of job directories, TMPDIR and runtime Auto.
    return Path("/tmp") / f"ollama-cloud-generator-v1-{os.geteuid()}"


def _open_slot_file(directory, index):
    name = f"slot-{index}"
    flags = os.O_RDWR | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=directory)
    except FileNotFoundError:
        pass
    try:
        return os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    except FileExistsError:
        # Another caller created this slot. Lock its inode, not a replacement.
        return os.open(name, flags, dir_fd=directory)


def _claim_slot(directory):
    deadline = monotonic() + _SLOT_WAIT_SECONDS
    while True:
        for index in range(_SLOT_COUNT):
            fd = _open_slot_file(directory, index)
            held = False
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                return fd
            except BlockingIOError:
                pass
            finally:
                if not held:
                    os.close(fd)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise GenerationError("Timed out waiting for a shared Ollama Cloud request slot")
        sleep(min(0.05, remaining))


def _open_lock_directory(root):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(root, flags)
    except FileNotFoundError:
        pass
    try:
        os.mkdir(root, mode=0o700)
    except FileExistsError:
        # A concurrent initializer won. Validate the opened directory, not a path stat.
        pass
    return os.open(root, flags)


@contextmanager
def _request_slot():
    try:
        directory = _open_lock_directory(_lock_root())
        try:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise GenerationError("Ollama Cloud request slots require a private directory")
            fd = _claim_slot(directory)
        finally:
            os.close(directory)
    except OSError:
        pass
    else:
        try:
            yield
        finally:
            # Keep the slot files: replacing an inode would split the lock pool.
            os.close(fd)
        return
    raise GenerationError("Could not open shared Ollama Cloud request slots")


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse diagnostics can echo arbitrary arguments, including misplaced secrets.
        self.exit(2, "Error: invalid arguments (see --help)\n")


def require_credential():
    key = os.environ.get("OLLAMA_API_KEY", "")
    if not key:
        raise GenerationError("OLLAMA_API_KEY is required")
    if not _BEARER.fullmatch(key):
        raise GenerationError("OLLAMA_API_KEY is not a valid bearer credential")
    return key


def _post(payload, key):
    try:
        with closing(http.client.HTTPSConnection("ollama.com", timeout=60)) as connection:
            connection.set_debuglevel(0)
            connection.request("POST", "/api/chat", body=payload, headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            })
            with closing(connection.getresponse()) as response:
                if response.status == 429:
                    raise GenerationError("Ollama Cloud rate limit (HTTP 429)", "rate_limit")
                if response.status != 200:
                    raise GenerationError(f"Ollama Cloud returned HTTP {response.status}")
                body = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise GenerationError("Ollama Cloud response is too large")
                return body
    except (OSError, http.client.HTTPException):
        pass
    raise GenerationError("Ollama Cloud request failed")


def _decode(body, key):
    try:
        content = parse_json(body)["message"]["content"]
        if not isinstance(content, str):
            raise TypeError
        result = parse_json(content)
        # Catch credential echoes after unescaping and reject non-UTF-8 data.
        normalized = json.dumps(result, ensure_ascii=False, allow_nan=False)
        normalized.encode("utf-8")
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    else:
        if key in normalized:
            raise GenerationError("Ollama Cloud returned the credential instead of safe data", "unsafe_response")
        if not isinstance(result, dict):
            raise GenerationError("Ollama Cloud content must be a JSON object", "invalid_json")
        return result
    raise GenerationError("Ollama Cloud returned invalid JSON or an invalid chat response", "invalid_json")


def validate_model_tag(model):
    if (not isinstance(model, str) or not _MODEL_TAG.fullmatch(model)
            or model.rsplit(":", 1)[1].lower() == "latest"):
        raise GenerationError("An explicit model tag other than latest is required")


def generate(model, prompt, *, seed=None):
    """Return one JSON object; callers own model roles, task validation and retries."""
    key = require_credential()
    validate_model_tag(model)
    content = f"Return only one valid JSON object, with no Markdown or surrounding text.\n\n{prompt}"
    if key in content or key in model:
        raise GenerationError("Do not include the credential in the model tag or prompt")
    request = {
        "model": model, "stream": False,
        "messages": [{"role": "user", "content": content}],
    }
    if seed is not None:
        if type(seed) is not int or not 0 <= seed < 2**31:
            raise GenerationError("Seed must be a nonnegative 31-bit integer")
        request["options"] = {"seed": seed}
    payload = json.dumps(request).encode()
    with _request_slot():
        body = _post(payload, key)
    return _decode(body, key)


def main(argv=None):
    parser = SafeParser(description=__doc__)
    parser.add_argument("--model", required=True, help="explicit Cloud model tag (not latest)")
    args = parser.parse_args(argv)
    try:
        require_credential()  # Fail without waiting for stdin if the credential is missing.
        result = generate(args.model, sys.stdin.read())
    except GenerationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyboardInterrupt):
        print("Error: could not read the prompt", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
