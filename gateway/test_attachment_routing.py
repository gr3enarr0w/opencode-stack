"""Regression tests for keeping image history on eligible deployments."""

from importlib.util import find_spec
from types import SimpleNamespace
import unittest

if find_spec("litellm") is None:
    raise unittest.SkipTest("Run attachment routing tests with the installed LiteLLM venv")

from fastapi import HTTPException
from attachment_routing import INKLING, MUSE, attachment_routing


class AttachmentRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def route(self, models, data):
        return await attachment_routing.async_pre_call_hook(SimpleNamespace(models=models), None, data, None)

    def image_request(self, model):
        return {
            "model": model,
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="}}]},
                {"role": "user", "content": "Describe the earlier screenshot."},
            ],
        }

    async def test_text_keeps_the_standard_router(self):
        self.assertIsNone(await self.route(["work", MUSE, INKLING], {
            "model": "work", "messages": [{"role": "user", "content": "Text only."}],
        }))

    async def test_work_and_free_replay_use_only_verified_vision_routes(self):
        for alias in ("work", "auto", MUSE):
            request = self.image_request(alias)
            routed = await self.route(["work", MUSE, INKLING], request)
            self.assertEqual(routed["model"], MUSE)
            self.assertEqual(routed["fallbacks"], [{MUSE: [INKLING]}])
            self.assertEqual(routed["context_window_fallbacks"], [])
            self.assertEqual(routed["content_policy_fallbacks"], [])
            self.assertIs(routed["messages"], request["messages"])

    async def test_gateway_does_not_grant_unscoped_image_deployments(self):
        for alias in ("work", "auto"):
            with self.assertRaises(HTTPException) as error:
                await self.route([alias], self.image_request(alias))
            self.assertEqual(error.exception.status_code, 403)
        routed = await self.route(["work", MUSE], self.image_request("work"))
        self.assertEqual(routed["fallbacks"], [])
