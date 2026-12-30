"""Offline migration checks. The sample is installation-specific, never a global default."""

import copy
import unittest
from migration_parity import compare, project_client

LIMIT = dict(context=256000, input=256000, output=32000)
CLIENT = {
    "providers": {
        "local-gateway": {"models": {"auto": {"limit": LIMIT}}},
        "local-orchestrator": {
            "models": {
                name: {"limit": LIMIT} for name in ("gpt-6.2-sol", "gpt-6.3-astra")
            }
        },
    },
    "compaction": {"auto": True, "buffer": "30%"},
    "model": "local-gateway/auto",
}
POLICY = {
    "tiers": {
        "SIMPLE": "gpt-6-luna",
        "MEDIUM": "forge-medium",
        "COMPLEX": "gpt-6.2-sol",
        "REASONING": "gpt-6.3-astra",
    },
    "fallbacks": {
        "gpt-6-luna": "forge-medium",
        "forge-medium": "gpt-6.1-terra",
        "gpt-6.2-sol": "claude-sonnet-5-5",
        "gpt-6.3-astra": "claude-opus-5-5",
    },
    "medium": "opencode_go/deepseek-v4.1-flash",
    "effort": ["low", "medium", "high"],
    "worker": ["auto"],
    "lead": ["gpt-6.2-sol", "gpt-6.3-astra"],
    "output": dict.fromkeys(
        ["auto", "gpt-6-luna", "forge-medium", "gpt-6.2-sol", "gpt-6.3-astra"], 32000
    ),
}


class Migration(unittest.TestCase):
    def test_old_gateway(self):
        old = copy.deepcopy(POLICY)
        old["output"]["auto"] = 8192
        old["fallbacks"] = {}
        self.assertEqual(
            compare(CLIENT, POLICY, CLIENT, old),
            ["gateway.fallbacks", "gateway.output"],
        )

    def test_corrected_and_custom_policy(self):
        for limit in (32000, 16000):
            custom = copy.deepcopy(CLIENT)
            custom["providers"]["local-gateway"]["models"]["auto"]["limit"][
                "output"
            ] = limit
            self.assertEqual(compare(custom, POLICY, custom, POLICY), [])

    def test_redacted(self):
        client = copy.deepcopy(CLIENT)
        client["providers"]["local-gateway"]["settings"] = {"apiKey": "private-marker"}
        client["providers"]["local-gateway"]["models"]["work"] = {"limit": LIMIT}
        self.assertNotIn("private-marker", repr(project_client(client)))
        self.assertEqual(compare(CLIENT, POLICY, client, POLICY), ["client.worker"])
        old = copy.deepcopy(POLICY)
        for key in POLICY:
            with self.subTest(key=key):
                self.assertEqual(
                    compare(CLIENT, POLICY, CLIENT, {**old, key: "private-marker"}),
                    ["gateway." + key],
                )
