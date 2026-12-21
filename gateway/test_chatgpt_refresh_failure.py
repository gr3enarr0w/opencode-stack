"""Pinned LiteLLM refresh failure characterization; no real credentials or network.

The authenticator discards the refresh response body before the worker error is
raised, so that error cannot distinguish revoked from expired refresh tokens.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from litellm.llms.chatgpt.authenticator import Authenticator
    from litellm.llms.chatgpt.common_utils import GetAccessTokenError, RefreshAccessTokenError
    from litellm.llms.chatgpt.chat.transformation import ChatGPTConfig
    from litellm.exceptions import AuthenticationError


class ChatGPTRefreshFailureTest(unittest.TestCase):
    def test_worker_refresh_failures_and_valid_token_control(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'auth.json'
            auth = Authenticator(auth_file=str(path))
            def record(expires):
                path.write_text(json.dumps({'access_token': 'synthetic-access',
                                            'refresh_token': 'synthetic-refresh', 'expires_at': expires}))
            request = httpx.Request('POST', 'https://synthetic.invalid/token')
            with patch('litellm.llms.chatgpt.authenticator.get_httpx_client') as client, \
                 patch.object(auth, '_login_device_code', side_effect=AssertionError('interactive login')) as login:
                for code in ('refresh_token_revoked', 'refresh_token_expired', 'invalid_client'):
                    with self.subTest(code=code):
                        record(0)
                        client.reset_mock()
                        client.return_value.post.return_value = httpx.Response(
                            401, request=request, json={'error': {'code': code}})
                        with self.assertRaises(RefreshAccessTokenError) as direct:
                            auth._refresh_tokens('synthetic-refresh')
                        self.assertEqual(direct.exception.status_code, 401)
                        self.assertNotIn(code, str(direct.exception))
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                            future = pool.submit(ChatGPTConfig._get_access_token_or_raise, auth, 'synthetic', 'chatgpt')
                            with self.assertRaises(AuthenticationError) as raised:
                                future.result()
                        self.assertEqual(client.return_value.post.call_count, 2)
                        self.assertIsInstance(raised.exception.__context__, GetAccessTokenError)
                        self.assertNotIn(code, str(raised.exception))
                        self.assertIn('cannot run inside', str(raised.exception))
                        self.assertEqual(json.loads(path.read_text())['refresh_token'], 'synthetic-refresh')
                client.reset_mock()
                record(4102444800)
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    self.assertEqual(pool.submit(auth.get_access_token).result(), 'synthetic-access')
                client.assert_not_called()
                login.assert_not_called()


if __name__ == '__main__':
    unittest.main()
