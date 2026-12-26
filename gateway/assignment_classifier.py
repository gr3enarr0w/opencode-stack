"""LiteLLM assignment classifier for the generated Auto route."""
from collections import OrderedDict
from hashlib import sha256
from time import monotonic
import json
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree

from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.core_helpers import get_metadata_variable_name_from_kwargs
from litellm.router_strategy.complexity_router.jev_classifier import (
    RouterJevClassifierClient, build_jev_request,
)

from assignment_rubric import CRITERIA, question


_TAG = "background-result"
_OPEN = "<" + _TAG
_CLOSE = "</" + _TAG + ">"
_TOOL_PREFIX = "The subagent is working in the background (sessionID: "
_SESSION_ID = re.compile(r"ses_[A-Za-z0-9_-]+")
_SPACE = " \t\r\n"


def message_text(message):
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(part["text"] for part in content if isinstance(part, dict)
                            and part.get("type") in ("text", "input_text")
                            and isinstance(part.get("text"), str))
    return content if isinstance(content, str) else None


def native_session(value):
    return isinstance(value, str) and _SESSION_ID.fullmatch(value) is not None


def background_tool_session(text):
    if not isinstance(text, str) or not text.startswith(_TOOL_PREFIX):
        return None
    rest = text[len(_TOOL_PREFIX):]
    end = rest.find(").")
    if end < 0:
        return None
    session = rest[:end]
    return session if native_session(session) else None


def wrapper_text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return None
    texts = []
    for part in content:
        if (not isinstance(part, dict) or part.get("type") not in ("text", "input_text")
                or not isinstance(part.get("text"), str)):
            return None
        texts.append(part["text"])
    return "\n".join(texts)


def wrapper_session(message):
    text = wrapper_text(message)
    if text is None:
        return None
    text = text.strip()
    if not text.startswith(_OPEN) or not text.endswith(_CLOSE):
        return None
    after = text[len(_OPEN):]
    if not after or after[0] not in _SPACE + ">":
        return None
    tag_end = text.find(">")
    if tag_end < len(_OPEN) or text[:tag_end + 1].endswith("/>"):
        return None
    opening = text[:tag_end + 1]
    try:
        root = ElementTree.fromstring(opening + _CLOSE)
    except ElementTree.ParseError:
        return None
    if root.tag != _TAG:
        return None
    body = text[tag_end + 1:-len(_CLOSE)]
    if _OPEN in body or _CLOSE in body:
        return None
    if root.attrib.get("kind") != "subagent" or root.attrib.get("state") != "completed":
        return None
    session = root.attrib.get("sessionID")
    return session if native_session(session) else None


def assignment_messages(messages):
    """Return user assignments, omitting only consumed native subagent results."""
    return _assignment_history(messages)[0]


def _assignment_history(messages):
    if not isinstance(messages, list):
        return [], False
    pending, outstanding, assigned = set(), {}, []
    last_consumed = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            calls = message.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                name = function.get("name") if isinstance(function, dict) else call.get("name")
                call_id = call.get("id")
                if name == "subagent" and isinstance(call_id, str) and call_id:
                    pending.add(call_id)
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                continue
            session = background_tool_session(message_text(message))
            if session:
                pending.discard(call_id)
                outstanding[session] = outstanding.get(session, 0) + 1
        elif role == "user":
            session = wrapper_session(message)
            last_consumed = bool(session and outstanding.get(session, 0) > 0)
            if last_consumed:
                outstanding[session] -= 1
                if not outstanding[session]:
                    del outstanding[session]
                continue
            assigned.append(message)
    return assigned, last_consumed


def scope_pin(data):
    """Separate overlapping assignments while preserving a turn across tool results."""
    request = data.get("proxy_server_request")
    if not isinstance(request, dict) or not isinstance(request.get("headers"), dict):
        return
    header = "x-stack-assignment"
    headers = {k: v for k, v in request["headers"].items() if k.lower() != header}
    request["headers"] = headers
    session = next((v for k, v in headers.items() if k.lower() == "x-opencode-session-id"), None)
    messages = data.get("messages")
    if not isinstance(session, str) or not session.strip() or not isinstance(messages, list):
        return
    users = [m.get("content") for m in assignment_messages(messages)]
    if users:
        identity = json.dumps([session, users], sort_keys=True, separators=(",", ":"))
        headers[header] = sha256(identity.encode()).hexdigest()


class Stamp(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if data.get("model") in ("auto", "work"):
            scope_pin(data)
            field = get_metadata_variable_name_from_kwargs(data)
            data.setdefault(field, {})["auto_call_id"] = data.get("litellm_call_id")
        return data


def local_deployment(router):
    registry = router.registry()
    routes = registry.deployments(model_name="auto")
    if not routes or len(routes) != 1:
        return None
    name = routes[0]["model_info"].get("assignment_classifier")
    if not isinstance(name, str) or not name:
        return None
    targets = registry.deployments(model_name=name)
    if not targets or len(targets) != 1:
        return None
    target = targets[0]
    params = target["litellm_params"]
    endpoint = urlsplit(params.get("api_base") or "")
    if (target["model_info"].get("mode") == "decisions"
            and params["model"].startswith("strands_decider/")
            and endpoint.scheme in ("http", "https")
            and endpoint.hostname in ("127.0.0.1", "localhost", "::1")):
        return name
    return None


def assignment(message):
    content = message_text(message)
    if not isinstance(content, str) or not content.strip():
        return None
    # Retain instructions on either side of pasted output.
    return content if len(content) <= 2400 else content[:1198] + "\n…\n" + content[-1198:]


def _tier_key(metadata, history):
    owner = metadata.get("user_api_key_hash")
    headers = metadata.get("headers")
    session = headers.get("x-opencode-session-id") if isinstance(headers, dict) else None
    if not isinstance(owner, str) or not owner.strip() or not native_session(session) or not history:
        return None
    try:
        encoded = json.dumps(history, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    return owner, session, sha256(encoded.encode()).digest()


class AssignmentClassifier:
    def __init__(self):
        self._prior_tiers = OrderedDict()

    async def classify(self, context):
        from litellm.proxy.proxy_server import llm_router

        history, last_consumed = _assignment_history(context.raw_messages)
        metadata = context.metadata
        key = _tier_key(metadata, history)
        if key is not None:
            prior = self._prior_tiers.pop(key, None)
            if last_consumed and prior is not None and monotonic() < prior[0]:
                self._prior_tiers[key] = prior
                return prior[1]

        turns = iter(reversed(history))
        current = assignment(next(turns, {}))
        if not current or llm_router is None:
            return None
        name = local_deployment(llm_router)
        if not name:
            return None
        client = RouterJevClassifierClient(llm_router, name)
        kwargs = {"metadata": metadata, "litellm_trace_id": metadata.get("trace_id"),
                  "proxy_server_request": {"body": {"litellm_call_id": metadata.get("auto_call_id")}}}

        async def choose(state, *, resume):
            rubric = question(resume)
            request = build_jev_request(state, None, name, rubric["instructions"], rubric["criteria"])
            response = await client.evaluate(request, timeout_s=10, request_kwargs=kwargs)
            return response.answers["tier"].choice

        choice = await choose(current, resume=True)
        if choice in CRITERIA and key is not None and not last_consumed:
            self._prior_tiers[key] = (monotonic() + 120, choice)
            if len(self._prior_tiers) > 256:
                self._prior_tiers.popitem(last=False)
        if choice == "RESUME":
            # The supplied transcript is the only source of prior work. Never
            # guess between multiple assignments or recursively follow a chain.
            previous = assignment(next(turns, {}))
            if not previous or next(turns, None) is not None:
                return "MEDIUM"
            choice = await choose(previous, resume=False)
        # An unknown or abstained choice is an uncertain assignment, not an
        # outage. Default it to MEDIUM while preserving recognized tiers.
        return choice if choice in CRITERIA else "MEDIUM"


stamp = Stamp()
classifier = AssignmentClassifier()
