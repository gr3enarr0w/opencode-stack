"""Route image-bearing work to the verified EnMaaS vision deployments."""

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.prompt_templates.common_utils import request_contains_image_content

from work_routing import INKLING, MUSE


class AttachmentRouting(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if data.get("model") not in {"work", "auto", MUSE} or not request_contains_image_content(data.get("messages")):
            return None

        scoped = user_api_key_dict.models
        if scoped and MUSE not in scoped:
            raise HTTPException(status_code=403, detail="The current key cannot access the image attachment route")
        use_inkling = not scoped or INKLING in scoped
        return {
            **data,
            "model": MUSE,
            "fallbacks": [{MUSE: [INKLING]}] if use_inkling else [],
            "context_window_fallbacks": [],
            "content_policy_fallbacks": [],
        }


attachment_routing = AttachmentRouting()
