import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mcp_profile import configure, provision
from provider_profiles import generate


class MCPProfileTests(unittest.TestCase):
    def setUp(self):
        self.connector = {"name": "docs", "url": "https://tools.example.org/mcp", "tools": ["read"]}
        self.args = ([{"id": "a", "operator": "local", "account": "test", "connected": True,
                      "endpoint": "http://127.0.0.1:1111/v1"}],
                     [{"alias": "chat", "profile": "a", "model": "openai/chat"}])

    def test_empty_and_scoped(self):
        gateway, client = generate(*self.args)
        self.assertEqual(gateway["mcp_servers"], {})
        self.assertTrue(gateway["general_settings"]["require_key_mcp_access_defined"])
        self.assertEqual(client["mcp"]["servers"], {})
        scoped, connected = generate(*self.args, connectors=[self.connector])
        self.assertEqual(gateway["model_list"], scoped["model_list"])
        self.assertFalse(scoped["mcp_servers"]["docs"]["allow_all_keys"])
        self.assertEqual(list(connected["mcp"]["servers"]), ["litellm_tools"])
        self.assertEqual(connected["permissions"][-1]["effect"], "ask")
        self.assertNotIn(self.connector["url"], json.dumps(connected))

    def test_reject_ambient_access_and_embedded_credentials(self):
        for changes in ({"tools": []}, {"tools": ["*"]}, {"url": "http://tools.example.org"},
                        {"url": "https://token@example.org"}, {"url": "https://example.org?key=token"},
                        {"headers": {"Authorization": "Bearer secret"}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                generate(*self.args, connectors=[dict(self.connector, **changes)])

    def test_mint_only_mcp_scope_in_private_exclusive_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LITELLM_MASTER_KEY="management"), \
                patch("mcp_profile.HTTPConnection") as connect:
            path = Path(tmp)/"tool-key"
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"key":"scoped"}'
            provision([self.connector], path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_text().strip(), "scoped")
            payload = json.loads(connect.return_value.request.call_args.args[2])
            self.assertEqual(payload["allowed_routes"], ["/mcp", "/mcp/"])
            self.assertEqual(list(payload["object_permission"]["mcp_tool_permissions"].values()), [["read"]])
            with self.assertRaises(FileExistsError):
                provision([self.connector], path)
            with self.assertRaises(ValueError):
                provision([], path)
            connect.return_value.request.assert_called_once()
