"""Executable bridge from the isolated candidate to the agent-prompt graph.

Run this file with the operator-configured isolated graph Python environment.
It reads one bounded request object from stdin, invokes the prepared #399
preparation session, and writes only the validated response object to stdout.
There is no interpreter, package or service default.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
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
GUIDANCE_VERSIONS = ("1",)
GUIDANCE_FIELDS = frozenset({
    "version", "technique", "techniques", "goal", "overrides",
    "request_digest", "format_guidance", "sequencing_guidance",
    "guidance_digest",
})
GUIDANCE_TECHNIQUES = frozenset({
    "zero_shot", "few_shot", "chain_of_thought", "decomposition",
    "rag_via_delegation", "react_plan_execute",
})
MAX_GUIDANCE_ITEMS = 8
MAX_GUIDANCE_ITEM_CHARS = 200
MAX_GUIDANCE_TOTAL_CHARS = 2400
MAX_TECHNIQUE_STACK = 4
MAX_GOAL_CHARS = 8000
MAX_OVERRIDE_ITEMS = 32
MAX_OVERRIDE_ITEM_CHARS = 2000
MAX_OVERRIDES_TOTAL_CHARS = 16000
MAX_TEMPLATE_COUNT = 99
MAX_LENGTH_COUNT = 9999
SAFE_OUTPUT_FORMATS = frozenset({
    "markdown", "json", "yaml", "csv", "tsv", "html", "xml", "text",
    "plain text", "freeform text", "structured json", "code", "table",
    "list", "bullet list", "bullet points", "numbered list", "prose",
    "report", "outline", "summary",
})
SAFE_LENGTH_HINTS = frozenset({
    "short", "brief", "concise", "detailed", "comprehensive", "one line",
    "one paragraph", "one page",
})
_FORMAT_STATIC_ADVICE = frozenset({
    "Match the requested output schema in the final result.",
    "Deliver the result in the requested output format.",
    "Respect the requested length constraint.",
    "State the result directly and completely, without unrequested padding.",
    "Mirror the structure and tone of the supplied examples before adding new content.",
    "Keep every section aligned with the supplied example pattern.",
    "Describe the target style or pattern explicitly and state the expected output shape.",
    "Name the concrete example needed to mirror the requested format.",
    "State the final conclusion clearly at the end while keeping the output in the requested format.",
    "Answer each sub-question separately, then provide one synthesized result.",
    "Keep each sub-question's answer clearly distinguishable before the synthesis.",
    "Split the request into explicit parts and answer each part separately before synthesizing.",
    "Keep each part's boundary clear in the final result.",
    "Ground every factual claim in retrieved sources and include citations in the requested format.",
    "Present a short ordered plan, then the observed results and final answer in the requested format.",
})
_SEQUENCING_STATIC_ADVICE = frozenset({
    "Complete the deliverable in a single pass and call out any blocking gap explicitly.",
    "Review the supplied examples first, extract their format, then apply that format to the current request.",
    "Obtain or request a concrete example before mirroring its format; do not invent one.",
    "Resolve the request in logical intermediate steps, check each step, then commit to the final conclusion.",
    "Work through the sub-questions in the order given and preserve their dependency order.",
    "Synthesize the sub-results only after every sub-question is addressed.",
    "Identify the independent parts and their order or dependencies before answering, then synthesize the results.",
    "Retrieve current or external evidence first, then compose the answer from the cited findings.",
    "Run one evidence-gathering step at a time, re-plan when findings change, and stop once the answer is supported.",
})
_LENGTH_HINT_RE = re.compile(
    r"^(?:(up to|at most|under|no more than|max|maximum)\s+)?"
    r"([1-9]\d{0,3})\s+"
    r"(words?|sentences?|paragraphs?|bullets?|items?|pages?|lines?|tokens?)$"
)
_LENGTH_RANGE_RE = re.compile(
    r"^([1-9]\d{0,3})\s*-\s*([1-9]\d{0,3})\s+"
    r"(words?|sentences?|paragraphs?|bullets?|items?|pages?|lines?|tokens?)$"
)
_DECOMP_FORMAT_COUNT_RE = re.compile(
    r"^Answer each of the ([1-9]\d*) sub-questions separately, "
    r"then provide one synthesized result\.$"
)
_DECOMP_SEQUENCING_COUNT_RE = re.compile(
    r"^Work through the ([1-9]\d*) sub-questions in the order given "
    r"and preserve their dependency order\.$"
)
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
    for override in request["project_overrides"]:
        require(override in value["constraints"],
                "result constraints must preserve project overrides")
    return value


def _valid_digest(value):
    if type(value) is not str or not value.startswith("sha256:"):
        return False
    hex_part = value[len("sha256:"):]
    return len(hex_part) == 64 and all(char in "0123456789abcdef" for char in hex_part)


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _request_digest(request):
    payload = {
        "id": request["id"],
        "user_text": request["user_text"],
        "project_overrides": list(request["project_overrides"]),
    }
    return "sha256:" + hashlib.sha256(
        _canonical_json(payload).encode("utf-8")
    ).hexdigest()


def _guidance_digest(guidance):
    content = {
        field: guidance[field]
        for field in sorted(GUIDANCE_FIELDS - {"guidance_digest"})
    }
    return "sha256:" + hashlib.sha256(
        _canonical_json(content).encode("utf-8")
    ).hexdigest()


def _safe_length_hint(value):
    if type(value) is not str:
        return None
    if any(ord(char) < 32 for char in value):
        return None
    candidate = " ".join(value.split()).lower()
    if not candidate or len(candidate) > 60:
        return None
    if candidate in SAFE_LENGTH_HINTS:
        return candidate
    match = _LENGTH_RANGE_RE.fullmatch(candidate)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        unit = match.group(3)
        if 1 <= low < high <= MAX_LENGTH_COUNT and unit.endswith("s"):
            return f"{low}-{high} {unit}"
        return None
    match = _LENGTH_HINT_RE.fullmatch(candidate)
    if match:
        directive, raw_count, unit = match.group(1), match.group(2), match.group(3)
        count = int(raw_count)
        if not 1 <= count <= MAX_LENGTH_COUNT:
            return None
        if count == 1 and unit.endswith("s"):
            return None
        if count > 1 and not unit.endswith("s"):
            return None
        prefix = f"{directive} " if directive else ""
        return f"{prefix}{count} {unit}"
    return None


def _format_advice_is_allowed(text):
    prefix = "Deliver the result in the requested "
    if text.startswith(prefix) and text.endswith(" format."):
        label = text[len(prefix):-len(" format.")]
        return label in SAFE_OUTPUT_FORMATS
    prefix = "Respect the requested length hint: "
    if text.startswith(prefix) and text.endswith("."):
        hint = text[len(prefix):-1]
        return _safe_length_hint(hint) == hint
    match = _DECOMP_FORMAT_COUNT_RE.fullmatch(text)
    if match:
        count = int(match.group(1))
        return 2 <= count <= MAX_TEMPLATE_COUNT
    return False


def _sequencing_advice_is_allowed(text):
    match = _DECOMP_SEQUENCING_COUNT_RE.fullmatch(text)
    if match:
        count = int(match.group(1))
        return 2 <= count <= MAX_TEMPLATE_COUNT
    return False


def _guidance_advice(value, field):
    require(type(value) is list and 0 < len(value) <= MAX_GUIDANCE_ITEMS,
            f"invalid guidance {field}")
    clean = []
    for item in value:
        require(type(item) is str and 0 < len(item.strip())
                and len(item) <= MAX_GUIDANCE_ITEM_CHARS,
                f"invalid guidance {field}")
        require(all(ord(char) >= 32 for char in item),
                f"invalid guidance {field}")
        if field == "format_guidance":
            allowed = (item in _FORMAT_STATIC_ADVICE
                       or _format_advice_is_allowed(item))
        else:
            allowed = (item in _SEQUENCING_STATIC_ADVICE
                       or _sequencing_advice_is_allowed(item))
        require(allowed, f"invalid guidance {field}")
        clean.append(item)
    return clean


def validate_guidance(value, request, response, expected_version):
    require(type(value) is dict and set(value) == GUIDANCE_FIELDS,
            "guidance must have exactly the shown fields")
    version = value["version"]
    require(type(version) is str and version in GUIDANCE_VERSIONS
            and version == expected_version,
            "unsupported or stale guidance version")
    technique = value["technique"]
    require(type(technique) is str and technique in GUIDANCE_TECHNIQUES,
            "invalid guidance technique")
    techniques = value["techniques"]
    require(type(techniques) is list and 0 < len(techniques) <= MAX_TECHNIQUE_STACK,
            "invalid guidance techniques")
    clean_techniques = []
    for item in techniques:
        require(type(item) is str and item in GUIDANCE_TECHNIQUES
                and item not in clean_techniques,
                "invalid guidance techniques")
        clean_techniques.append(item)
    require(clean_techniques[0] == technique,
            "invalid guidance technique order")
    goal = value["goal"]
    require(_valid_text(goal, MAX_GOAL_CHARS), "invalid guidance goal")
    require(goal == response["intent"], "guidance goal must match response intent")
    overrides = value["overrides"]
    require(type(overrides) is list and len(overrides) <= MAX_OVERRIDE_ITEMS,
            "invalid guidance overrides")
    clean_overrides = []
    total_overrides = 0
    for item in overrides:
        require(_valid_text(item, MAX_OVERRIDE_ITEM_CHARS),
                "invalid guidance overrides")
        total_overrides += len(item)
        clean_overrides.append(item)
    require(total_overrides <= MAX_OVERRIDES_TOTAL_CHARS,
            "guidance overrides exceed size limit")
    require(clean_overrides == list(request["project_overrides"]),
            "guidance overrides must match request overrides")
    request_digest = value["request_digest"]
    require(_valid_digest(request_digest), "invalid guidance request digest")
    require(request_digest == _request_digest(request),
            "stale or mismatched guidance request digest")
    format_guidance = _guidance_advice(value["format_guidance"], "format_guidance")
    sequencing_guidance = _guidance_advice(
        value["sequencing_guidance"], "sequencing_guidance")
    total_advice = sum(len(item) for item in (*format_guidance, *sequencing_guidance))
    require(total_advice <= MAX_GUIDANCE_TOTAL_CHARS,
            "guidance advice exceeds size limit")
    guidance_digest = value["guidance_digest"]
    require(_valid_digest(guidance_digest), "invalid guidance digest")
    normalized = {
        "version": version,
        "technique": technique,
        "techniques": clean_techniques,
        "goal": goal,
        "overrides": clean_overrides,
        "request_digest": request_digest,
        "format_guidance": format_guidance,
        "sequencing_guidance": sequencing_guidance,
        "guidance_digest": guidance_digest,
    }
    require(guidance_digest == _guidance_digest(normalized),
            "stale or mismatched guidance digest")
    return normalized


def _extract_response(result, request, guidance_version=None):
    status = getattr(result, "status", None)
    require(isinstance(status, str) and status in ("prepared", "clarify"),
            "unsupported preparation status")
    preserved = getattr(result, "request", None)
    if preserved is not None:
        require(validate_request(preserved) == request,
                "preparation result request must match request")
    response = getattr(result, "response", None)
    require(type(response) is dict, "preparation response must be an object")
    validated = validate_response(response, request)
    guidance = getattr(result, "guidance", None)
    if status == "clarify":
        require(guidance is None, "clarification result must not include guidance")
        return validated
    if guidance is not None and validated["material_missing_information"]:
        raise BridgeError("clarification result must not include guidance")
    if guidance is None:
        return validated
    require(guidance_version is not None, "unexpected guidance from legacy service")
    checked = validate_guidance(guidance, request, validated, guidance_version)
    output = dict(validated)
    output["guidance"] = checked
    return output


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


def _negotiated_versions(preparation):
    advertised = getattr(preparation, "SUPPORTED_GUIDANCE_VERSIONS", None)
    if advertised is None:
        return list(GUIDANCE_VERSIONS)
    try:
        supported = set(advertised)
    except TypeError:
        return []
    return [version for version in GUIDANCE_VERSIONS if version in supported]


def _run_preparation(preparation, request):
    session_class = preparation.PreparationSession
    candidates = _negotiated_versions(preparation) + [None]
    for version in candidates:
        try:
            if version is None:
                session = session_class(timeout_seconds=GRAPH_TIMEOUT_SECONDS)
            else:
                session = session_class(
                    timeout_seconds=GRAPH_TIMEOUT_SECONDS,
                    guidance_version=version,
                )
        except TypeError as error:
            if version is not None and "guidance_version" in str(error):
                continue
            raise
        result = session.prepare(request)
        return _extract_response(result, request, version)
    raise BridgeError("preparation session unavailable")


def run(request):
    with _isolated_graph_environment() as isolation, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            from agent_prompt.core import preparation
            response = _run_preparation(preparation, request)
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
