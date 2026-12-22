"""LiteLLM assignment classifier for the generated Auto route."""
from urllib.parse import urlsplit

from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.core_helpers import get_metadata_variable_name_from_kwargs
from litellm.router_strategy.complexity_router.jev_classifier import (
    RouterJevClassifierClient, build_jev_request,
)

from assignment_rubric import CRITERIA, INSTRUCTIONS


class Stamp(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if data.get("model") in ("auto", "work"):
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
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(part["text"] for part in content if isinstance(part, dict)
                            and part.get("type") in ("text", "input_text")
                            and isinstance(part.get("text"), str))
    if not isinstance(content, str) or not content.strip():
        return None
    # Retain instructions on either side of pasted output.
    return content if len(content) <= 2400 else content[:1198] + "\n…\n" + content[-1198:]


class AssignmentClassifier:
    async def classify(self, context):
        from litellm.proxy.proxy_server import llm_router

        turns = (m for m in reversed(context.raw_messages) if m.get("role") == "user")
        current = assignment(next(turns, {}))
        if not current or llm_router is None:
            return None
        name = local_deployment(llm_router)
        if not name:
            return None
        client = RouterJevClassifierClient(llm_router, name)
        metadata = context.metadata
        kwargs = {"metadata": metadata, "litellm_trace_id": metadata.get("trace_id"),
                  "proxy_server_request": {"body": {"litellm_call_id": metadata.get("auto_call_id")}}}

        request = build_jev_request(current, None, name, INSTRUCTIONS, CRITERIA)
        response = await client.evaluate(request, timeout_s=10, request_kwargs=kwargs)
        choice = response.answers["tier"].choice
        return choice if choice in CRITERIA else None


stamp = Stamp()
classifier = AssignmentClassifier()
