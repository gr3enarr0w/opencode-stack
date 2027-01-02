"""Exercise the durable admission boundary without a provider or credentials."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    from .owned_provider import Receipts, STATUS_ENV, configure
    from .owned_provider_binding import OwnedBodyBinding, bound_request, request_digest
except ImportError:
    from owned_provider import Receipts, STATUS_ENV, configure
    from owned_provider_binding import OwnedBodyBinding, bound_request, request_digest


class OwnedProviderReceiptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "owned.sqlite3"
        self.receipts = Receipts(self.path)

    def test_uncertain_attempt_blocks_new_and_duplicate_requests_after_restart(self):
        operation, first, following = "a" * 32, "b" * 64, "c" * 64
        self.assertTrue(self.receipts.reserve(operation, first))
        self.assertTrue(self.receipts.claim(operation, first, "attempt", "d" * 64, "model", 300))
        self.assertTrue(self.receipts.advance("attempt", "claimed", "running"))
        restored = Receipts(self.path)
        self.assertFalse(restored.settled(operation))
        self.assertFalse(restored.reserve(operation, first))
        self.assertFalse(restored.reserve(operation, following))
        self.assertFalse(restored.advance("attempt", "claimed", "running"))
        self.assertTrue(restored.advance("attempt", "running", "settled"))
        self.assertTrue(restored.settled(operation))
        self.assertFalse(restored.reserve(operation, first))
        self.assertTrue(restored.reserve(operation, following))
        self.assertFalse(restored.claim(operation, following, "attempt-2", "e" * 64, "model", 300))
        self.assertFalse(restored.claim(operation, following, "attempt-2", "d" * 64, "other-model", 300))
        self.assertTrue(restored.claim(operation, following, "attempt-2", "d" * 64, "model", 600))
        self.assertEqual(restored.grant(operation), ("d" * 64, "model", 300))

    def test_parallel_admission_takes_one_receipt_for_an_operation(self):
        operation = "a" * 32
        with ThreadPoolExecutor(max_workers=4) as pool:
            accepted = list(pool.map(lambda n: self.receipts.reserve(operation, f"{n:064x}"), range(12)))
        self.assertEqual(accepted.count(True), 1)

    def test_private_store_rejects_symlink(self):
        alias = self.path.with_suffix(".link")
        alias.symlink_to(self.path)
        with self.assertRaises(OSError):
            Receipts(alias)

    def test_go_affinity_uses_the_gateway_session_as_the_provider_session(self):
        from litellm.llms.opencode.common_utils import go_headers

        operation = "a" * 32
        headers = go_headers({}, {"litellm_session_id": operation}, "fixture-key", "glm-5.3-flash")
        self.assertEqual(headers["x-opencode-session"], operation)

    def test_existing_yaml_launch_keeps_routes_and_registers_the_guard_once(self):
        root = self.path.parent.resolve()
        source, enabled = root / "stock.yaml", root / "enabled.yaml"
        source.write_text("model_list:\n  - model_name: approved\nlitellm_settings:\n  callbacks: [other.guard]\n")
        with patch.dict(os.environ, {STATUS_ENV: str(root / "provider.sock")}):
            configure(source, enabled)
            configure(enabled, enabled)
        profile = json.loads(enabled.read_text())
        self.assertEqual(profile["model_list"], [{"model_name": "approved"}])
        self.assertEqual(profile["litellm_settings"]["callbacks"], ["other.guard", "owned_provider.guard"])
        self.assertIs(profile["general_settings"]["fail_closed_budget_enforcement"], True)


class OwnedProviderBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_binding_checks_the_actual_bytes_and_clears_request_context(self):
        path = b"/v1/chat/completions"
        original = b'{"messages": []}'
        digest = request_digest(b"POST", path, original)
        operation = "a" * 32
        observed = []
        scope = {"type": "http", "method": "POST", "raw_path": path,
                 "headers": [(b"x-opencode-owned-operation", operation.encode()),
                             (b"x-opencode-owned-request", digest.encode())]}

        async def app(_scope, receive, _send):
            observed.append((bound_request.get(), (await receive())["body"]))

        async def send(message):
            observed.append(message["status"] if message["type"] == "http.response.start" else "denied")

        def receive_for(body):
            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}
            return receive

        handler = OwnedBodyBinding(app)
        await handler(scope, receive_for(original), send)
        await handler(scope, receive_for(b'{"messages":[{}]}'), send)
        self.assertEqual(observed, [((operation, digest), original), 409, "denied"])
        self.assertIsNone(bound_request.get())
