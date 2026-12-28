"""Executable bridge from the isolated candidate to the agent-prompt graph.

Run this file with the operator-configured isolated graph Python environment.
It reads one bounded request object from stdin, invokes the prepared #399
preparation session, and writes only the validated response object to stdout.
There is no interpreter, package or service default.
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import warnings

MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TEXT = 200_000
MAX_ITEMS = 128
GRAPH_TIMEOUT_SECONDS = 95
REQUEST_KEYS = ("id", "user_text", "project_overrides")
RESULT_KEYS = (
    "id", "intent", "material_missing_information", "constraints",
    "assumptions", "task_boundaries", "acceptance_criteria",
)
LIST_FIELDS = RESULT_KEYS[2:]
_MISSING = object()


class BridgeError(ValueError):
    """A fixed rejection; request text, paths and parser text are never included."""


def require(condition, reason):
    if not condition:
        raise BridgeError(reason)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate JSON field")
        obj[key] = value
    return obj


def reject_constant(_value):
    raise BridgeError("non-finite JSON number")


def _valid_text(value, limit=MAX_TEXT):
    return (type(value) is str and 0 < len(value) <= limit
            and bool(value.strip()))


def _string_list(value, field):
    require(type(value) is list and len(value) <= MAX_ITEMS,
            f"invalid result {field}")
    require(all(_valid_text(item) for item in value), f"invalid result {field}")
    return value


def validate_request(value):
    require(type(value) is dict and set(value) == set(REQUEST_KEYS),
            "request must have exactly the shown fields")
    identifier = value["id"]
    require(_valid_text(identifier, 512), "invalid request id")
    require(all(ord(char) >= 0x20 and ord(char) != 0x7f for char in identifier),
            "invalid request id")
    require(_valid_text(value["user_text"]), "invalid user_text")
    overrides = value["project_overrides"]
    require(type(overrides) is list and len(overrides) <= MAX_ITEMS,
            "invalid project_overrides")
    require(all(_valid_text(item) for item in overrides),
            "invalid project_overrides")
    return {
        "id": identifier,
        "user_text": value["user_text"],
        "project_overrides": list(overrides),
    }


def validate_response(value, request):
    require(type(value) is dict and set(value) == set(RESULT_KEYS),
            "result must have exactly the shown fields")
    require(value["id"] == request["id"], "result id must match request id")
    require(_valid_text(value["intent"]), "invalid result intent")
    for field in LIST_FIELDS:
        _string_list(value[field], field)
    return value


def _extract_response(result, request):
    status = getattr(result, "status", None)
    require(isinstance(status, str) and status in ("prepared", "clarify"),
            "unsupported preparation status")
    response = getattr(result, "response", None)
    require(type(response) is dict, "preparation response must be an object")
    return validate_response(response, request)


def read_request(stream):
    data = stream.read(MAX_REQUEST_BYTES + 1)
    if isinstance(data, str):
        data = data.encode("utf-8")
    require(len(data) <= MAX_REQUEST_BYTES, "request exceeds size limit")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BridgeError("unreadable or invalid JSON") from None
    try:
        value = json.loads(text, object_pairs_hook=unique_object,
                           parse_constant=reject_constant)
    except BridgeError:
        raise
    except (ValueError, RecursionError):
        raise BridgeError("unreadable or invalid JSON") from None
    return validate_request(value)


@contextlib.contextmanager
def _isolated_graph_environment():
    state = {"logged": False, "output": b""}
    original_cwd = os.getcwd()
    original_path = list(sys.path)
    original_bytecode = sys.dont_write_bytecode
    original_call_handlers = logging.Logger.callHandlers
    original_disable = logging.root.manager.disable
    logger_levels = []
    env_changes = {}
    temp = None
    capture = None
    saved_fd1 = saved_fd2 = None
    wrappers = []
    original_stdout = original_stderr = None
    try:
        temp = tempfile.TemporaryDirectory(prefix="prompt-preparation-bridge-")
        root = Path(temp.name)
        os.chmod(root, 0o700)
        dirs = {}
        for name in ("home", "config", "data", "cache", "state", "runtime",
                     "tmp", "memory"):
            dirs[name] = root / name
            dirs[name].mkdir(mode=0o700)

        cwd_real = os.path.realpath(original_cwd)
        script_real = os.path.realpath(str(Path(__file__).resolve().parent))
        filtered = []
        for entry in sys.path:
            if not isinstance(entry, str) or not entry or not os.path.isabs(entry):
                continue
            real = os.path.realpath(entry)
            if real in (cwd_real, script_real):
                continue
            filtered.append(entry)
        sys.path[:] = filtered

        overrides = {
            "HOME": str(dirs["home"]),
            "XDG_CONFIG_HOME": str(dirs["config"]),
            "XDG_DATA_HOME": str(dirs["data"]),
            "XDG_CACHE_HOME": str(dirs["cache"]),
            "XDG_STATE_HOME": str(dirs["state"]),
            "XDG_RUNTIME_DIR": str(dirs["runtime"]),
            "TMPDIR": str(dirs["tmp"]),
            "TMP": str(dirs["tmp"]),
            "TEMP": str(dirs["tmp"]),
            "PYTHONPATH": None,
            "PYTHONSTARTUP": None,
            "PYTHONINSPECT": None,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHON_DOTENV_DISABLED": "1",
            "DOTENV_DISABLE": "1",
            "AGENT_PROMPT_DISABLE_DOTENV": "1",
            "AGENT_PROMPT_DISABLE_TRACING": "1",
            "AGENT_PROMPT_DISABLE_MEMORY": "1",
            "AGENT_PROMPT_DISABLE_LOGGING": "1",
            "ORCHESTRATOR_LOG_INTENT_MEMORY": "false",
            "ORCHESTRATOR_LOG_CLARIFICATION_OUTCOMES": "false",
            "ORCHESTRATOR_LOG_ROUTING_DECISIONS": "false",
            "ORCHESTRATOR_LOG_STUB_PROMPTS_TO_DATASET": "false",
            "AGENT_PROMPT_MEMORY_DIR": str(dirs["memory"]),
            "ENGRAM_HOME": str(dirs["memory"]),
            "ENGRAM_DIR": str(dirs["memory"]),
            "DO_NOT_TRACK": "1",
            "OTEL_SDK_DISABLED": "true",
            "OTEL_TRACES_EXPORTER": "none",
            "OTEL_METRICS_EXPORTER": "none",
            "OTEL_LOGS_EXPORTER": "none",
            "LANGCHAIN_TRACING": "false",
            "LANGCHAIN_TRACING_V2": "false",
            "LANGSMITH_TRACING": "false",
            "LANGFUSE_ENABLED": "false",
            "LANGFUSE_TRACING_ENABLED": "false",
            "LANGFUSE_PUBLIC_KEY": None,
            "LANGFUSE_SECRET_KEY": None,
            "SENTRY_ENABLED": "false",
            "SENTRY_DSN": None,
        }
        for key, value in overrides.items():
            env_changes[key] = os.environ.get(key, _MISSING)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

        sys.dont_write_bytecode = True
        os.chdir(root)
        for logger in [logging.root, *logging.root.manager.loggerDict.values()]:
            if isinstance(logger, logging.Logger):
                logger_levels.append((logger, logger.level))
                logger.setLevel(logging.DEBUG)
        logging.disable(logging.NOTSET)

        def deny_handlers(logger, record):
            if record.levelno >= logging.ERROR:
                state["logged"] = True

        logging.Logger.callHandlers = deny_handlers

        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        original_stdout, original_stderr = sys.stdout, sys.stderr
        capture = tempfile.TemporaryFile()
        saved_fd1, saved_fd2 = os.dup(1), os.dup(2)
        os.dup2(capture.fileno(), 1)
        os.dup2(capture.fileno(), 2)
        for stream_name, duplicate in (("stdout", os.dup(1)), ("stderr", os.dup(2))):
            wrapper = io.TextIOWrapper(
                os.fdopen(duplicate, "wb", buffering=0),
                encoding="utf-8", errors="backslashreplace", write_through=True,
            )
            wrappers.append(wrapper)
            setattr(sys, stream_name, wrapper)
        yield state
    finally:
        for wrapper in wrappers:
            try:
                wrapper.flush()
            except Exception:
                pass
        if original_stdout is not None:
            sys.stdout = original_stdout
        if original_stderr is not None:
            sys.stderr = original_stderr
        if saved_fd1 is not None:
            try:
                os.dup2(saved_fd1, 1)
            except OSError:
                pass
            os.close(saved_fd1)
        if saved_fd2 is not None:
            try:
                os.dup2(saved_fd2, 2)
            except OSError:
                pass
            os.close(saved_fd2)
        for wrapper in wrappers:
            try:
                wrapper.close()
            except Exception:
                pass
        if capture is not None:
            try:
                capture.seek(0)
                state["output"] = capture.read()
            except Exception:
                state["output"] = b"capture unavailable"
            capture.close()
        logging.Logger.callHandlers = original_call_handlers
        logging.disable(original_disable)
        for logger, level in logger_levels:
            logger.setLevel(level)
        sys.path[:] = original_path
        sys.dont_write_bytecode = original_bytecode
        for key, value in env_changes.items():
            if value is _MISSING:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        try:
            os.chdir(original_cwd)
        except OSError:
            pass
        if temp is not None:
            temp.cleanup()


def run(request):
    with _isolated_graph_environment() as isolation, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            from agent_prompt.core.preparation import PreparationSession
            result = PreparationSession(
                timeout_seconds=GRAPH_TIMEOUT_SECONDS,
            ).prepare(request)
            response = _extract_response(result, request)
        except BridgeError:
            raise
        except BaseException:
            raise BridgeError("preparation failed") from None
    if isolation["logged"] or isolation["output"]:
        raise BridgeError("preparation emitted output or logs")
    return response


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        sys.stderr.write("usage: prompt_preparation_bridge.py < request.json\n")
        return 2
    try:
        request = read_request(getattr(sys.stdin, "buffer", sys.stdin))
        response = run(request)
        encoded = json.dumps(response, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise BridgeError("preparation response exceeds size limit")
    except BridgeError as error:
        sys.stderr.write(f"rejected: {error}\n")
        return 1
    except BaseException:
        sys.stderr.write("rejected: preparation failed\n")
        return 1
    sys.stdout.write(encoded)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
