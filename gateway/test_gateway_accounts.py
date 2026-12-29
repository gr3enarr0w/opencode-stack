"""Fixture tests for per-account gateway discovery, scoping and allowances."""
from contextlib import redirect_stdout
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

import gateway_accounts
from gateway_accounts import (
    AccountError, AllowanceBook, InfisicalReader, InfisicalResolver, KeychainReader,
    NativeResolver, SecretMissing, SecretRevoked, SecretScopeDenied,
    SecretUnavailable, SecretValue, VaultOutage, cycle_bounds, parse_anchor,
    parse_zone, prepare,
)
from tooling_changes import affects_cli


SCRIPT = Path(__file__).with_name("gateway_accounts.py")
NOW = "2026-02-01T12:00:00Z"
ENV = {
    "LOCAL_API_KEY": "fixture-local-api-secret-0001",
    "RESTRICTED_API_KEY": "fixture-restricted-api-secret-0002",
    "OPENCODE_GATEWAY_KEY": "fixture-gateway-key-base-0003",
    "OPENCODE_LEAD_GATEWAY_KEY": "fixture-gateway-key-lead-0004",
    "OPENCODE_WORKER_GATEWAY_KEY": "fixture-gateway-key-worker-0005",
    "INFISICAL_ADMIN_TOKEN": "fixture-vault-admin-secret-0006",
}
KEYCHAIN = {"opencode-stack/claude-refresh": "fixture-refresh-token-0007"}
SECRETS = [*ENV.values(), *KEYCHAIN.values(), "fixture-rotated-1", "fixture-rotated-2",
           "fixture-infisical-provider-0008", "fixture-infisical-restricted-0009"]


def plan_fixture():
    return {
        "schema_version": 1,
        "profile": "local",
        "name": "fixture-accounts",
        "hosts": [{"id": "mac", "kind": "local"}],
        "services": {
            "client": {
                "host": "mac", "ownership": "managed",
                "version": "@opencode/cli@latest",
                "endpoint": "http://127.0.0.1:4412/v1",
                "provider": "local-gateway", "model": "local-gateway/auto",
                "gateway_key_ref": "env:OPENCODE_GATEWAY_KEY",
                "data_paths": [".config/opencode", ".local/state/opencode"],
            },
            "litellm": {
                "host": "mac", "ownership": "managed",
                "version": "litellm[proxy]==1.113.4",
                "endpoint": "http://127.0.0.1:4412/v1",
                "data_paths": [".config/rex/gateway/runtime"],
            },
            "classification": {
                "host": "mac", "ownership": "managed",
                "version": "strands-decider:2b-nvfp4",
                "endpoint": "http://127.0.0.1:11434/v1/systemone",
                "model": "strands-decider:2b-nvfp4",
                "data_paths": [".config/rex/gateway/runtime/classifier"],
            },
            "storage": {
                "host": "mac", "ownership": "managed", "version": "18.3",
                "data_paths": [".config/rex/gateway/runtime/postgres"],
            },
            "secrets": {
                "host": "mac", "ownership": "managed",
                "version": "service-references-v1", "backend": "keychain",
                "references": sorted([
                    "env:OPENCODE_GATEWAY_KEY", "env:OPENCODE_LEAD_GATEWAY_KEY",
                    "env:OPENCODE_WORKER_GATEWAY_KEY", "env:LOCAL_API_KEY",
                    "env:RESTRICTED_API_KEY",
                    "keychain:opencode-stack/database-url",
                    "keychain:opencode-stack/litellm-master-key",
                ]),
            },
            "accounting": {
                "host": "mac", "ownership": "managed", "version": "ledger-v1",
                "data_paths": [".config/rex/gateway/runtime/work-task-usage.jsonl"],
            },
        },
        "providers": [
            {"id": "local-ollama", "endpoint": "http://127.0.0.1:11434/v1",
             "paid": False, "credential_ref": None},
            {"id": "local-api", "endpoint": "http://127.0.0.1:11435/v1",
             "paid": True, "credential_ref": "env:LOCAL_API_KEY"},
        ],
    }


def catalog_fixture():
    limit = {"context": 128000, "output": 16000}
    return {
        "schema_version": 1,
        "secrets": {"backend": "native"},
        "accounts": [
            {
                "id": "personal", "operator": "fixture-operator",
                "allowed_providers": ["local-ollama", "local-api", "claude-native"],
                "credentials": [{"provider": "local-api", "ref": "env:LOCAL_API_KEY"}],
                "native_sign_in": {
                    "provider": "claude-native", "host": "mac", "status": "authorized",
                    "expires_at": "2027-01-01T00:00:00Z",
                    "refresh_token_ref": "keychain:opencode-stack/claude-refresh",
                },
                "allowance": {
                    "currency": "USD", "amount": "250.00", "cadence": "monthly",
                    "cycle_anchor": "2026-01-15T09:00:00",
                    "time_zone": "America/New_York", "spending_authorized": True,
                    "spent": "0.00",
                },
            },
            {
                "id": "restricted", "operator": "fixture-operator",
                "allowed_providers": ["local-api"],
                "credentials": [{"provider": "local-api", "ref": "env:RESTRICTED_API_KEY"}],
                "allowance": {
                    "currency": "EUR", "amount": "40.00", "cadence": "weekly",
                    "cycle_anchor": "2026-01-05T08:30:00",
                    "time_zone": "Asia/Tokyo", "spending_authorized": True,
                    "spent": "0.00",
                },
            },
        ],
        "routes": [
            {
                "alias": "local-free", "account": "personal", "kind": "local",
                "provider": "local-ollama", "model": "openai/local-chat",
                "paid": False, "verified_free": True,
                "capabilities": {"tools": True, "image": False, "limit": limit},
            },
            {
                "alias": "lead-chat", "account": "personal", "kind": "local",
                "provider": "local-ollama", "model": "openai/local-lead",
                "role": "lead", "paid": False, "verified_free": True,
                "capabilities": {"tools": True, "image": False, "limit": limit},
            },
            {
                "alias": "adviser-chat", "account": "personal", "kind": "local",
                "provider": "local-ollama", "model": "openai/local-adviser",
                "role": "adviser", "paid": False, "verified_free": True,
                "capabilities": {"tools": True, "image": False, "limit": limit},
            },
            {
                "alias": "api-chat", "account": "personal", "kind": "api",
                "provider": "local-api", "model": "openai/local-api",
                "paid": True, "verified_free": False,
                "capabilities": {"tools": True, "image": False, "limit": limit},
                "fallbacks": ["local-free"],
            },
            {
                "alias": "restricted-api", "account": "restricted", "kind": "api",
                "provider": "local-api", "model": "openai/restricted-api",
                "paid": True, "verified_free": False,
                "capabilities": {"tools": True, "image": False, "limit": limit},
                "fallbacks": ["local-free"],
            },
            {
                "alias": "subscription-claude", "account": "personal",
                "kind": "subscription", "provider": "claude-native",
                "model": "anthropic/claude-fixture",
                "endpoint": "https://subscriptions.fixture.internal/v1",
                "paid": False, "verified_free": True,
                "capabilities": {"tools": True, "image": False, "limit": limit},
            },
        ],
        "clients": [
            {
                "id": "lead", "role": "lead", "host": "mac",
                "gateway_key_ref": "env:OPENCODE_LEAD_GATEWAY_KEY",
                "models": ["auto", "lead-chat", "adviser-chat"],
            },
            {
                "id": "worker", "role": "worker", "host": "mac",
                "gateway_key_ref": "env:OPENCODE_WORKER_GATEWAY_KEY",
                "models": ["auto", "local-free"],
            },
        ],
    }


def build(plan=None, catalog=None, *, resolver=None, now=NOW):
    resolver = resolver or NativeResolver(ENV, KEYCHAIN)
    return prepare(
        plan or plan_fixture(), catalog or catalog_fixture(), Path("/fixture"),
        resolver=resolver, now=now,
    )


class DiscoveryAndGrantTests(unittest.TestCase):
    def test_discovers_subscription_api_and_local_with_single_auto_and_separate_grants(self):
        result = build()
        self.assertEqual(result["status"], "ready")
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(
            {route["kind"] for route in routes.values()},
            {"subscription", "api", "local"},
        )
        self.assertTrue(all(route["status"] == "available" for route in routes.values()))
        self.assertEqual(routes["api-chat"]["credential"]["service"], "litellm")
        self.assertEqual(routes["api-chat"]["credential"]["host"], "mac")
        self.assertEqual(routes["api-chat"]["credential"]["state"], "resolved")
        self.assertEqual(routes["subscription-claude"]["credential"]["state"], "native_host_local")
        self.assertEqual(routes["local-free"]["credential"]["state"], "not_required")
        self.assertEqual(routes["api-chat"]["fallbacks"], ["local-free"])

        self.assertTrue(result["auto"]["configured"])
        self.assertTrue(result["auto"]["routing"])
        self.assertNotIn("lead-chat", result["auto"]["targets"])
        self.assertNotIn("adviser-chat", result["auto"]["targets"])
        autos = [
            row for row in result["gateway"]["model_list"]
            if row["model_name"] == "auto"
        ]
        self.assertEqual(len(autos), 1)

        grants = result["grants"]
        self.assertEqual(grants["lead"]["role"], "lead")
        self.assertEqual(grants["worker"]["role"], "worker")
        self.assertNotEqual(
            grants["lead"]["gateway_key_ref"], grants["worker"]["gateway_key_ref"]
        )
        self.assertIn("lead-chat", grants["lead"]["models"])
        self.assertNotIn("lead-chat", grants["worker"]["models"])

        lead = result["clients"]["lead"]
        worker = result["clients"]["worker"]
        self.assertEqual(set(lead["providers"]), {"local-gateway", "local-orchestrator"})
        self.assertEqual(set(worker["providers"]), {"local-gateway"})
        self.assertEqual(set(lead["providers"]["local-orchestrator"]["models"]),
                         {"lead-chat", "adviser-chat"})
        self.assertEqual(set(worker["providers"]["local-gateway"]["models"]),
                         {"auto", "local-free"})
        self.assertEqual(lead["agents"]["orchestrator"]["model"],
                         "local-orchestrator/lead-chat")
        self.assertEqual(worker["agents"]["orchestrator"]["model"],
                         "local-gateway/auto")
        self.assertEqual(
            lead["providers"]["local-gateway"]["settings"]["baseURL"],
            "http://127.0.0.1:4412/v1",
        )
        self.assertEqual(
            worker["providers"]["local-gateway"]["env"],
            ["OPENCODE_WORKER_GATEWAY_KEY"],
        )
        for profile in (lead, worker):
            self.assertEqual(profile["policies"][0]["effect"], "deny")
            self.assertEqual(profile["policies"][0]["resource"], "*")
            for provider in profile["providers"].values():
                self.assertEqual(provider["settings"]["baseURL"], "http://127.0.0.1:4412/v1")

    def test_provider_restriction_filters_retries_and_unavailable_routes_are_not_used(self):
        result = build()
        blocked = {
            (item["source"], item["target"]): item["reason"]
            for item in result["blocked_retries"]
        }
        self.assertEqual(
            blocked[("restricted-api", "local-free")],
            "provider_restriction_on_retry",
        )
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["restricted-api"]["fallbacks"], [])
        self.assertEqual(routes["api-chat"]["fallbacks"], ["local-free"])

        catalog = catalog_fixture()
        catalog["routes"][0]["supported"] = False
        catalog["routes"][3]["expires_at"] = "2026-01-01T00:00:00Z"
        catalog["accounts"][0]["native_sign_in"]["status"] = "expired"
        degraded = build(catalog=catalog)
        routes = {route["alias"]: route for route in degraded["routes"]}
        self.assertEqual(routes["local-free"]["status"], "unavailable")
        self.assertIn("route_unsupported", routes["local-free"]["reasons"])
        self.assertIn("route_expired", routes["api-chat"]["reasons"])
        self.assertIn("native_sign_in_expired", routes["subscription-claude"]["reasons"])
        self.assertNotIn("local-free", degraded["auto"]["targets"])
        self.assertNotIn("api-chat", degraded["auto"]["targets"])
        self.assertNotIn("subscription-claude", degraded["auto"]["targets"])
        model_names = {row["model_name"] for row in degraded["gateway"]["model_list"]}
        self.assertNotIn("local-free", model_names)
        self.assertNotIn("api-chat", model_names)
        self.assertNotIn("subscription-claude", model_names)
        # Restricted account's paid route is still eligible on its own allowance.
        self.assertEqual(routes["restricted-api"]["status"], "available")

    def test_native_sign_in_host_expiry_unsupported_and_client_scope_are_enforced(self):
        catalog = catalog_fixture()
        catalog["accounts"][0]["native_sign_in"]["host"] = "remote-host"
        with self.assertRaisesRegex(AccountError, "native host is unknown"):
            build(catalog=catalog)

        catalog = catalog_fixture()
        catalog["accounts"][0]["native_sign_in"]["status"] = "unsupported"
        result = build(catalog=catalog)
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertIn("native_sign_in_unsupported", routes["subscription-claude"]["reasons"])

        catalog = catalog_fixture()
        catalog["clients"][1]["models"] = ["auto", "lead-chat"]
        with self.assertRaisesRegex(AccountError, "cannot include lead"):
            build(catalog=catalog)

        catalog = catalog_fixture()
        catalog["clients"][1]["gateway_key_ref"] = "env:OPENCODE_LEAD_GATEWAY_KEY"
        with self.assertRaisesRegex(AccountError, "separate scoped gateway key"):
            build(catalog=catalog)

        catalog = catalog_fixture()
        catalog["clients"][1]["gateway_key_ref"] = "env:LOCAL_API_KEY"
        with self.assertRaisesRegex(AccountError, "must be distinct from provider"):
            build(catalog=catalog)

        catalog = catalog_fixture()
        catalog["accounts"][0]["native_sign_in"]["refresh_token_ref"] = (
            "env:OPENCODE_WORKER_GATEWAY_KEY"
        )
        with self.assertRaisesRegex(AccountError, "must be distinct from provider"):
            build(catalog=catalog)

    def test_lead_grants_scope_plugins_and_paid_plan_providers_cannot_be_overridden(self):
        catalog = catalog_fixture()
        catalog["clients"][0]["models"] = ["auto", "lead-chat"]
        result = build(catalog=catalog)
        lead = result["clients"]["lead"]
        self.assertEqual(result["grants"]["lead"]["models"], ["auto", "lead-chat"])
        self.assertEqual(
            set(lead["providers"]["local-orchestrator"]["models"]), {"lead-chat"}
        )
        options = lead["plugins"][0]["options"]
        self.assertEqual(options["leadModel"], "local-orchestrator/lead-chat")
        self.assertNotIn("adviserModel", options)

        catalog = catalog_fixture()
        catalog["routes"][3]["paid"] = False
        with self.assertRaisesRegex(AccountError, "paid placement plan provider"):
            build(catalog=catalog)

    def test_redacts_secrets_from_profiles_payloads_and_diagnostics(self):
        result = build()
        serialized = json.dumps(result, sort_keys=True)
        for secret in SECRETS:
            self.assertNotIn(secret, serialized)
        self.assertNotIn("refresh_token", serialized)
        self.assertNotIn("admin_token", serialized)
        for profile in result["clients"].values():
            text = json.dumps(profile, sort_keys=True)
            for secret in SECRETS:
                self.assertNotIn(secret, text)
            self.assertNotIn("refresh", text)
            self.assertNotIn("vault", text.lower())

    def test_client_and_route_validation_fail_closed(self):
        catalog = catalog_fixture()
        catalog["clients"][0]["models"] = ["auto", "missing-model"]
        with self.assertRaisesRegex(AccountError, "unavailable model"):
            build(catalog=catalog)

        catalog = catalog_fixture()
        catalog["routes"][0]["fallbacks"] = ["local-free"]
        with self.assertRaisesRegex(AccountError, "fall back to itself"):
            build(catalog=catalog)

        catalog = catalog_fixture()
        catalog["accounts"][0]["allowance"]["cadence"] = "hourly"
        with self.assertRaisesRegex(AccountError, "cadence"):
            build(catalog=catalog)


class CredentialResolutionTests(unittest.TestCase):
    def infisical_catalog(self):
        catalog = catalog_fixture()
        catalog["secrets"] = {
            "backend": "infisical",
            "admin_token_ref": "env:INFISICAL_ADMIN_TOKEN",
        }
        catalog["accounts"][0]["credentials"] = [
            {"provider": "local-api", "ref": "infisical:providers/personal#key"}
        ]
        catalog["accounts"][1]["credentials"] = [
            {"provider": "local-api", "ref": "infisical:providers/restricted#key"}
        ]
        return catalog

    def test_native_references_are_scoped_and_rotatable(self):
        resolver = NativeResolver(ENV, KEYCHAIN)
        secret = resolver.resolve("env:LOCAL_API_KEY", service="litellm", host="mac")
        self.assertIsInstance(secret, SecretValue)
        self.assertEqual(secret.value, ENV["LOCAL_API_KEY"])
        self.assertEqual(secret.service, "litellm")
        self.assertNotIn(ENV["LOCAL_API_KEY"], repr(secret))
        self.assertIn("***", repr(secret))
        with self.assertRaises(SecretScopeDenied):
            resolver.resolve("env:LOCAL_API_KEY", service="client", host="mac")
        with self.assertRaisesRegex(AccountError, "credential_missing"):
            resolver.resolve("env:MISSING_KEY", service="litellm", host="mac")

        rotated = NativeResolver(
            {"LOCAL_API_KEY": {"value": "fixture-rotated-new", "revision": 2}}
        ).resolve("env:LOCAL_API_KEY", service="litellm", host="mac")
        self.assertEqual(rotated.revision, 2)
        self.assertEqual(rotated.value, "fixture-rotated-new")

        revoked = NativeResolver(
            {}, {"opencode-stack/key": {"state": "revoked"}}
        )
        with self.assertRaises(SecretRevoked):
            revoked.resolve("keychain:opencode-stack/key", service="litellm", host="mac")

    def test_native_route_credentials_rotate_and_revoke_without_exposing_values(self):
        catalog = catalog_fixture()
        catalog["accounts"][0]["credentials"] = [
            {"provider": "local-api", "ref": "keychain:opencode-stack/provider-key"}
        ]
        keychain = {
            "opencode-stack/provider-key": {
                "value": "fixture-rotated-1", "revision": 1,
            }
        }
        result = build(catalog=catalog, resolver=NativeResolver(ENV, keychain))
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["api-chat"]["credential"]["state"], "resolved")
        self.assertEqual(routes["api-chat"]["credential"]["revision"], 1)
        self.assertNotIn("fixture-rotated-1", json.dumps(result, sort_keys=True))

        keychain["opencode-stack/provider-key"] = {
            "value": "fixture-rotated-2", "revision": 2,
        }
        rotated = build(catalog=catalog, resolver=NativeResolver(ENV, keychain))
        routes = {route["alias"]: route for route in rotated["routes"]}
        self.assertEqual(routes["api-chat"]["credential"]["revision"], 2)
        self.assertNotIn("fixture-rotated-2", json.dumps(rotated, sort_keys=True))

        keychain["opencode-stack/provider-key"] = {"state": "revoked"}
        revoked = build(catalog=catalog, resolver=NativeResolver(ENV, keychain))
        routes = {route["alias"]: route for route in revoked["routes"]}
        self.assertEqual(routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_revoked", routes["api-chat"]["reasons"])
        self.assertEqual(routes["local-free"]["status"], "available")
        self.assertEqual(routes["restricted-api"]["status"], "available")

    def test_infisical_resolves_at_gateway_with_rotation_revocation_and_outage(self):
        catalog = self.infisical_catalog()
        store = {
            ("providers/personal", "key"): {
                "value": "fixture-infisical-provider-0008", "revision": 1,
            },
            ("providers/restricted", "key"): {
                "value": "fixture-infisical-restricted-0009", "revision": 4,
            },
        }
        resolver = InfisicalResolver(
            lambda path, field: store[(path, field)],
            admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV,
        )
        result = build(catalog=catalog, resolver=resolver)
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["api-chat"]["credential"]["state"], "resolved")
        self.assertEqual(routes["api-chat"]["credential"]["revision"], 1)
        self.assertEqual(routes["api-chat"]["credential"]["service"], "litellm")
        self.assertEqual(routes["api-chat"]["credential"]["host"], "mac")
        self.assertEqual(routes["restricted-api"]["credential"]["revision"], 4)
        serialized = json.dumps(result, sort_keys=True)
        for secret in SECRETS:
            self.assertNotIn(secret, serialized)

        # Rotation changes the resolved revision and never exposes either value.
        store[("providers/personal", "key")] = {
            "value": "fixture-rotated-2", "revision": 2,
        }
        rotated = build(catalog=catalog, resolver=resolver)
        routes = {route["alias"]: route for route in rotated["routes"]}
        self.assertEqual(routes["api-chat"]["credential"]["revision"], 2)
        text = json.dumps(rotated, sort_keys=True)
        self.assertNotIn("fixture-rotated-2", text)
        self.assertNotIn("fixture-infisical-provider-0008", text)

        store[("providers/personal", "key")] = {"state": "revoked"}
        revoked = build(catalog=catalog, resolver=resolver)
        routes = {route["alias"]: route for route in revoked["routes"]}
        self.assertEqual(routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_revoked", routes["api-chat"]["reasons"])
        self.assertEqual(routes["local-free"]["status"], "available")
        self.assertEqual(routes["restricted-api"]["status"], "available")
        self.assertNotIn("api-chat", revoked["auto"]["targets"])

        def outage(_path, _field):
            raise ConnectionError("fixture transport outage")

        outage_resolver = InfisicalResolver(
            outage, admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV,
        )
        failed = build(catalog=catalog, resolver=outage_resolver)
        routes = {route["alias"]: route for route in failed["routes"]}
        self.assertEqual(routes["api-chat"]["status"], "unavailable")
        self.assertIn("vault_outage", routes["api-chat"]["reasons"])
        self.assertIn("vault_outage", routes["restricted-api"]["reasons"])
        self.assertEqual(routes["local-free"]["status"], "available")
        self.assertEqual(failed["status"], "ready")
        names = {row["model_name"] for row in failed["gateway"]["model_list"]}
        self.assertNotIn("api-chat", names)
        self.assertNotIn("restricted-api", names)

    def test_infisical_requires_admin_and_denies_admin_reuse(self):
        catalog = self.infisical_catalog()
        with self.assertRaisesRegex(AccountError, "Infisical backend requires"):
            build(catalog=catalog)
        with self.assertRaisesRegex(AccountError, "Infisical backend requires"):
            build(catalog=catalog, resolver=NativeResolver(ENV, KEYCHAIN))
        fetch = lambda _path, _field: {"value": "fixture-infisical-provider-0008"}
        missing_admin = InfisicalResolver(
            fetch, admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ={},
        )
        result = build(catalog=catalog, resolver=missing_admin)
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertIn("vault_outage", routes["api-chat"]["reasons"])

        reused = self.infisical_catalog()
        reused["accounts"][0]["credentials"][0]["ref"] = "env:INFISICAL_ADMIN_TOKEN"
        with self.assertRaisesRegex(AccountError, "vault admin token must be distinct"):
            build(catalog=reused, resolver=InfisicalResolver(
                fetch, admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV,
            ))
        reused_refresh = self.infisical_catalog()
        reused_refresh["accounts"][0]["native_sign_in"]["refresh_token_ref"] = (
            "env:INFISICAL_ADMIN_TOKEN"
        )
        with self.assertRaisesRegex(AccountError, "vault admin token must be distinct"):
            build(catalog=reused_refresh, resolver=InfisicalResolver(
                fetch, admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV,
            ))
        resolver = InfisicalResolver(
            fetch, admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV,
        )
        with self.assertRaises(SecretScopeDenied):
            resolver.resolve(
                "env:INFISICAL_ADMIN_TOKEN", service="litellm", host="mac"
            )


class RuntimeReaderTests(unittest.TestCase):
    def test_keychain_reader_synthetic_transport_scoping_rotation_and_unavailable(self):
        secret = "fixture-keychain-reader-secret-0101"
        rotated_secret = "fixture-keychain-reader-rotated-0102"
        store = {"opencode-stack/provider-key": {"value": secret}}
        calls = []

        def runner(argv):
            calls.append(list(argv))
            service = argv[argv.index("-s") + 1]
            item = store.get(service)
            if item is None:
                return subprocess.CompletedProcess(
                    argv, 44, stdout="",
                    stderr="security: SecKeychainSearchCopyNext: The specified item "
                           "could not be found in the keychain.",
                )
            if item.get("state") == "locked":
                return subprocess.CompletedProcess(
                    argv, 36, stdout="",
                    stderr="security: SecKeychainSearchCopyNext: The user interaction "
                           "is not allowed.",
                )
            return subprocess.CompletedProcess(argv, 0, stdout=item["value"] + "\n", stderr="")

        reader = KeychainReader(
            runner=runner, account="fixture-account",
            keychain_path="/fixture/home/Library/Keychains/login.keychain-db",
            home="/fixture/home",
        )
        catalog = catalog_fixture()
        catalog["accounts"][0]["credentials"] = [
            {"provider": "local-api", "ref": "keychain:opencode-stack/provider-key"}
        ]
        result = build(catalog=catalog, resolver=NativeResolver(ENV, reader))
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["api-chat"]["status"], "available")
        self.assertEqual(routes["api-chat"]["credential"]["state"], "resolved")
        self.assertEqual(routes["api-chat"]["credential"]["service"], "litellm")
        self.assertEqual(routes["api-chat"]["credential"]["host"], "mac")
        self.assertNotIn(secret, json.dumps(result, sort_keys=True))
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertIn("find-generic-password", argv)
        self.assertIn("-w", argv)
        self.assertEqual(argv[argv.index("-a") + 1], "fixture-account")
        self.assertEqual(argv[argv.index("-s") + 1], "opencode-stack/provider-key")
        self.assertEqual(argv[-1], "/fixture/home/Library/Keychains/login.keychain-db")
        self.assertNotIn(secret, " ".join(argv))

        with self.assertRaises(SecretScopeDenied):
            reader.resolve(
                "keychain:opencode-stack/provider-key", service="client", host="mac",
            )
        self.assertEqual(len(calls), 1)

        store["opencode-stack/provider-key"] = {"value": rotated_secret}
        rotated = reader.resolve(
            "keychain:opencode-stack/provider-key", service="litellm", host="mac",
        )
        self.assertEqual(rotated.value, rotated_secret)
        self.assertNotIn(rotated_secret, repr(rotated))
        rotated_result = build(catalog=catalog, resolver=NativeResolver(ENV, reader))
        self.assertNotIn(rotated_secret, json.dumps(rotated_result, sort_keys=True))
        self.assertEqual(len(calls), 3)

        store["opencode-stack/provider-key"] = {"state": "locked"}
        with self.assertRaises(SecretUnavailable):
            reader.resolve(
                "keychain:opencode-stack/provider-key", service="litellm", host="mac",
            )
        failed = build(catalog=catalog, resolver=NativeResolver(ENV, reader))
        failed_routes = {route["alias"]: route for route in failed["routes"]}
        self.assertEqual(failed_routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_unavailable", failed_routes["api-chat"]["reasons"])
        self.assertEqual(failed_routes["local-free"]["status"], "available")
        self.assertEqual(failed["status"], "ready")
        self.assertNotIn(rotated_secret, json.dumps(failed, sort_keys=True))

        del store["opencode-stack/provider-key"]
        with self.assertRaises(SecretMissing):
            reader.resolve(
                "keychain:opencode-stack/provider-key", service="litellm", host="mac",
            )
        missing = build(catalog=catalog, resolver=NativeResolver(ENV, reader))
        missing_routes = {route["alias"]: route for route in missing["routes"]}
        self.assertEqual(missing_routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_missing", missing_routes["api-chat"]["reasons"])
        self.assertEqual(missing_routes["local-free"]["status"], "available")

        def failing(_argv):
            raise TimeoutError(f"fixture runner timeout containing {secret}")

        failing_reader = KeychainReader(
            runner=failing, account="fixture-account", keychain_path="/fixture/keychain",
        )
        with self.assertRaises(SecretUnavailable) as caught:
            failing_reader.resolve(
                "keychain:opencode-stack/provider-key", service="litellm", host="mac",
            )
        self.assertNotIn(secret, str(caught.exception))

    def test_keychain_reader_is_opt_in_for_cli_and_wiring_uses_configured_location(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path = root / "plan.json"
            catalog_path = root / "catalog.json"
            plan_path.write_text(json.dumps(plan_fixture()), encoding="utf-8")
            catalog = catalog_fixture()
            catalog["accounts"][0]["credentials"] = [
                {"provider": "local-api", "ref": "keychain:opencode-stack/provider-key"}
            ]
            catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
            environment = {
                "HOME": str(root), "PATH": os.environ.get("PATH", ""),
                "RESTRICTED_API_KEY": ENV["RESTRICTED_API_KEY"],
            }
            base_args = [
                sys.executable, "-B", str(SCRIPT),
                "--plan", str(plan_path), "--catalog", str(catalog_path),
                "--home", str(root), "--at", NOW,
            ]
            default = subprocess.run(
                base_args, cwd=str(SCRIPT.parent), env=environment,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(default.returncode, 0, default.stderr)
            output = json.loads(default.stdout)
            routes = {route["alias"]: route for route in output["routes"]}
            self.assertEqual(routes["api-chat"]["status"], "unavailable")
            self.assertIn("credential_missing", routes["api-chat"]["reasons"])
            self.assertEqual(routes["local-free"]["status"], "available")

            refused = subprocess.run(
                [*base_args, "--keychain-path", str(root / "login.keychain-db")],
                cwd=str(SCRIPT.parent), env=environment,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stdout, "")
            self.assertIn("require --opt-in-keychain", refused.stderr)

            fake_secret = "fixture-cli-keychain-secret-0103"
            created = []

            class FakeKeychainReader:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.calls = []
                    created.append(self)

                def __call__(self, name):
                    self.calls.append(name)
                    return {"value": fake_secret, "revision": 7}

            with mock.patch.object(gateway_accounts, "KeychainReader", FakeKeychainReader), \
                    mock.patch.dict(os.environ, {
                        "RESTRICTED_API_KEY": ENV["RESTRICTED_API_KEY"],
                    }), redirect_stdout(io.StringIO()) as captured:
                code = gateway_accounts.main([
                    "--plan", str(plan_path), "--catalog", str(catalog_path),
                    "--home", str(root), "--at", NOW, "--opt-in-keychain",
                    "--keychain-account", "fixture-account",
                    "--keychain-path", "/fixture/login.keychain-db",
                ])
            self.assertEqual(code, 0)
            self.assertNotIn(fake_secret, captured.getvalue())
            wired = json.loads(captured.getvalue())
            wired_routes = {route["alias"]: route for route in wired["routes"]}
            self.assertEqual(wired_routes["api-chat"]["credential"]["state"], "resolved")
            self.assertEqual(wired_routes["api-chat"]["credential"]["revision"], 7)
            self.assertEqual(created[0].kwargs, {
                "account": "fixture-account",
                "keychain_path": "/fixture/login.keychain-db",
            })
            self.assertEqual(created[0].calls, ["opencode-stack/provider-key"])

    def test_infisical_reader_synthetic_transport_scoping_rotation_and_outage(self):
        provider_secret = "fixture-infisical-reader-provider-0201"
        restricted_secret = "fixture-infisical-reader-restricted-0202"
        rotated_secret = "fixture-rotated-reader-0203"
        store = {
            ("providers/personal", "key"): {"value": provider_secret, "version": 1},
            ("providers/restricted", "key"): {"value": restricted_secret, "version": 4},
        }
        calls = []
        mode = {}

        def request(url, headers, timeout):
            calls.append({"url": url, "headers": dict(headers), "timeout": timeout})
            if mode.get("kind") == "timeout":
                raise TimeoutError(f"fixture timeout containing {provider_secret}")
            if mode.get("kind") == "status":
                return mode["status"], b"{}"
            parsed = urlsplit(url)
            field = unquote(parsed.path.rsplit("/", 1)[-1])
            query = parse_qs(parsed.query)
            path = query["secretPath"][0].lstrip("/")
            item = store.get((path, field))
            if item is None:
                return 404, b"{}"
            if item.get("state") == "revoked":
                return 200, json.dumps({
                    "secret": {"state": "revoked"},
                }).encode("utf-8")
            return 200, json.dumps({
                "secret": {
                    "secretKey": field, "secretValue": item["value"],
                    "version": item["version"],
                },
            }).encode("utf-8")

        environ = dict(ENV)
        reader = InfisicalReader(
            base_url="https://vault.fixture.internal/", project_id="fixture-project",
            environment="staging", admin_token_ref="env:INFISICAL_ADMIN_TOKEN",
            environ=environ, request=request, timeout=7.5,
        )
        resolver = InfisicalResolver(reader)
        catalog = CredentialResolutionTests.infisical_catalog(self)
        result = build(catalog=catalog, resolver=resolver)
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["api-chat"]["credential"]["state"], "resolved")
        self.assertEqual(routes["api-chat"]["credential"]["service"], "litellm")
        self.assertEqual(routes["api-chat"]["credential"]["host"], "mac")
        self.assertEqual(routes["api-chat"]["credential"]["revision"], 1)
        self.assertEqual(routes["restricted-api"]["credential"]["revision"], 4)
        serialized = json.dumps(result, sort_keys=True)
        for secret in [*SECRETS, provider_secret, restricted_secret, rotated_secret]:
            self.assertNotIn(secret, serialized)
        self.assertEqual(len(calls), 2)
        for call in calls:
            parsed = urlsplit(call["url"])
            query = parse_qs(parsed.query)
            self.assertEqual(parsed.netloc, "vault.fixture.internal")
            self.assertEqual(query["workspaceId"], ["fixture-project"])
            self.assertEqual(query["environment"], ["staging"])
            self.assertTrue(query["secretPath"][0].startswith("/providers/"))
            self.assertEqual(call["timeout"], 7.5)
            self.assertEqual(
                call["headers"]["Authorization"],
                "Bearer " + ENV["INFISICAL_ADMIN_TOKEN"],
            )
            self.assertNotIn(ENV["INFISICAL_ADMIN_TOKEN"], call["url"])
            self.assertNotIn(provider_secret, call["url"])
            self.assertNotIn(restricted_secret, call["url"])

        with self.assertRaises(SecretScopeDenied):
            reader.resolve("infisical:providers/personal#key", service="client", host="mac")
        with self.assertRaises(SecretScopeDenied):
            reader.resolve(
                "infisical:providers/personal#key", service="litellm", host="",
            )
        with self.assertRaises(SecretScopeDenied):
            reader.resolve(
                "env:INFISICAL_ADMIN_TOKEN", service="litellm", host="mac",
            )
        with self.assertRaises(SecretScopeDenied):
            reader.fetch("providers/personal", "key", service="client", host="mac")

        store[("providers/personal", "key")] = {
            "value": rotated_secret, "version": 2,
        }
        rotated = resolver.resolve(
            "infisical:providers/personal#key", service="litellm", host="mac",
        )
        self.assertEqual(rotated.value, rotated_secret)
        self.assertEqual(rotated.revision, 2)
        self.assertNotIn(rotated_secret, repr(rotated))
        rotated_result = build(catalog=catalog, resolver=resolver)
        rotated_routes = {route["alias"]: route for route in rotated_result["routes"]}
        self.assertEqual(rotated_routes["api-chat"]["credential"]["revision"], 2)
        self.assertNotIn(rotated_secret, json.dumps(rotated_result, sort_keys=True))

        rotated_environ = dict(ENV)
        rotated_environ["INFISICAL_ADMIN_TOKEN"] = "fixture-vault-admin-rotated-0204"
        rotated_admin_calls = []

        def rotated_request(url, headers, timeout):
            rotated_admin_calls.append((url, dict(headers)))
            return 200, json.dumps({
                "secret": {"secretValue": "fixture-infisical-other-0205", "version": 1},
            }).encode("utf-8")

        rotated_admin = InfisicalResolver(InfisicalReader(
            base_url="https://vault.fixture.internal", project_id="fixture-project",
            environment="staging", admin_token_ref="env:INFISICAL_ADMIN_TOKEN",
            environ=rotated_environ, request=rotated_request,
        ))
        secret = rotated_admin.resolve(
            "infisical:providers/personal#key", service="litellm", host="mac",
        )
        self.assertEqual(secret.revision, 1)
        self.assertEqual(
            rotated_admin_calls[0][1]["Authorization"],
            "Bearer fixture-vault-admin-rotated-0204",
        )
        self.assertNotIn("fixture-vault-admin-rotated-0204", rotated_admin_calls[0][0])

        store[("providers/personal", "key")] = {"state": "revoked"}
        revoked = build(catalog=catalog, resolver=resolver)
        revoked_routes = {route["alias"]: route for route in revoked["routes"]}
        self.assertEqual(revoked_routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_revoked", revoked_routes["api-chat"]["reasons"])
        self.assertEqual(revoked_routes["local-free"]["status"], "available")
        self.assertEqual(revoked_routes["restricted-api"]["status"], "available")

        mode["kind"] = "status"
        mode["status"] = 410
        expired = build(catalog=catalog, resolver=resolver)
        expired_routes = {route["alias"]: route for route in expired["routes"]}
        self.assertIn("credential_revoked", expired_routes["api-chat"]["reasons"])

        mode.clear()
        del store[("providers/personal", "key")]
        missing = build(catalog=catalog, resolver=resolver)
        missing_routes = {route["alias"]: route for route in missing["routes"]}
        self.assertEqual(missing_routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_missing", missing_routes["api-chat"]["reasons"])

        mode.clear()
        mode["kind"] = "timeout"
        failed = build(catalog=catalog, resolver=resolver)
        failed_routes = {route["alias"]: route for route in failed["routes"]}
        self.assertEqual(failed_routes["api-chat"]["status"], "unavailable")
        self.assertIn("vault_outage", failed_routes["api-chat"]["reasons"])
        self.assertIn("vault_outage", failed_routes["restricted-api"]["reasons"])
        self.assertEqual(failed_routes["local-free"]["status"], "available")
        self.assertEqual(failed["status"], "ready")
        failed_text = json.dumps(failed, sort_keys=True)
        self.assertNotIn(provider_secret, failed_text)
        self.assertNotIn(ENV["INFISICAL_ADMIN_TOKEN"], failed_text)
        self.assertNotIn("fixture timeout containing", failed_text)

        mode["kind"] = "status"
        mode["status"] = 503
        outage = build(catalog=catalog, resolver=resolver)
        outage_routes = {route["alias"]: route for route in outage["routes"]}
        self.assertIn("vault_outage", outage_routes["api-chat"]["reasons"])
        self.assertEqual(outage_routes["local-free"]["status"], "available")

    def test_infisical_reader_rejects_unsafe_configuration_and_admin_value_reuse(self):
        with self.assertRaisesRegex(AccountError, "base URL is invalid"):
            InfisicalReader(
                base_url="https://fixture-user:fixture-pass@vault.fixture.internal",
                project_id="fixture-project", environment="staging",
                admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV,
            )
        with self.assertRaisesRegex(AccountError, "admin token must use"):
            InfisicalReader(
                base_url="https://vault.fixture.internal", project_id="fixture-project",
                environment="staging",
                admin_token_ref="infisical:admin/token#value", environ=ENV,
            )

        same_value_env = dict(ENV)
        same_value_env["ROUTE_SAME_AS_ADMIN"] = ENV["INFISICAL_ADMIN_TOKEN"]
        catalog = CredentialResolutionTests.infisical_catalog(self)
        catalog["accounts"][0]["credentials"] = [
            {"provider": "local-api", "ref": "env:ROUTE_SAME_AS_ADMIN"}
        ]

        def request(_url, _headers, _timeout):
            return 200, json.dumps({
                "secret": {
                    "secretValue": ENV["INFISICAL_ADMIN_TOKEN"], "version": 1,
                },
            }).encode("utf-8")

        reader = InfisicalReader(
            base_url="https://vault.fixture.internal", project_id="fixture-project",
            environment="staging", admin_token_ref="env:INFISICAL_ADMIN_TOKEN",
            environ=same_value_env, request=request,
        )
        resolver = InfisicalResolver(reader)
        with self.assertRaises(SecretScopeDenied):
            resolver.resolve(
                "infisical:providers/personal#key", service="litellm", host="mac",
            )
        # A route credential ref with the same resolved value as the admin token is denied.
        catalog["accounts"][0]["credentials"] = [
            {"provider": "local-api", "ref": "infisical:providers/personal#key"}
        ]
        result = build(catalog=catalog, resolver=resolver)
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["api-chat"]["status"], "unavailable")
        self.assertIn("credential_scope_denied", routes["api-chat"]["reasons"])
        self.assertEqual(routes["local-free"]["status"], "available")
        self.assertNotIn(ENV["INFISICAL_ADMIN_TOKEN"], json.dumps(result, sort_keys=True))

    def test_keychain_reader_uses_real_subprocess_boundary_without_machine_state(self):
        secret = "fixture-subprocess-keychain-secret-0301"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store_path = root / "store.json"
            store_path.write_text(json.dumps({
                "opencode-stack/provider-key": secret,
            }), encoding="utf-8")
            script = root / "fake-security.py"
            script.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "store = json.loads(Path(sys.argv[1]).read_text())\n"
                "args = sys.argv[2:]\n"
                "Path(sys.argv[1] + '.argv').write_text(json.dumps(args))\n"
                "service = args[args.index('-s') + 1]\n"
                "item = store.get(service)\n"
                "if item is None:\n"
                "    print('security: SecKeychainSearchCopyNext: The specified item '\n"
                "          'could not be found in the keychain.', file=sys.stderr)\n"
                "    raise SystemExit(44)\n"
                "if item == 'locked':\n"
                "    raise SystemExit(36)\n"
                "sys.stdout.write(item + '\\n')\n",
                encoding="utf-8",
            )
            reader = KeychainReader(
                command=[sys.executable, "-B", str(script), str(store_path)],
                account="fixture-account",
                keychain_path="/fixture/home/Library/Keychains/login.keychain-db",
                timeout=5,
            )
            resolved = reader.resolve(
                "keychain:opencode-stack/provider-key", service="litellm", host="mac",
            )
            self.assertEqual(resolved.value, secret)
            self.assertNotIn(secret, repr(resolved))
            argv = json.loads(Path(str(store_path) + ".argv").read_text())
            self.assertIn("find-generic-password", argv)
            self.assertIn("-w", argv)
            self.assertEqual(argv[argv.index("-a") + 1], "fixture-account")
            self.assertEqual(argv[argv.index("-s") + 1], "opencode-stack/provider-key")
            self.assertEqual(
                argv[-1], "/fixture/home/Library/Keychains/login.keychain-db",
            )
            self.assertNotIn(secret, " ".join(argv))

            store_path.write_text("{}", encoding="utf-8")
            with self.assertRaises(SecretMissing):
                reader.resolve(
                    "keychain:opencode-stack/provider-key", service="litellm", host="mac",
                )

            store_path.write_text(json.dumps({
                "opencode-stack/provider-key": "locked",
            }), encoding="utf-8")
            with self.assertRaises(SecretUnavailable) as caught:
                reader.resolve(
                    "keychain:opencode-stack/provider-key", service="litellm", host="mac",
                )
            self.assertNotIsInstance(caught.exception, SecretMissing)
            self.assertNotIn(secret, str(caught.exception))

    def test_infisical_reader_default_http_transport_scoping_rotation_revocation_and_outage(self):
        provider_secret = "fixture-http-provider-0401"
        restricted_secret = "fixture-http-restricted-0402"
        rotated_secret = "fixture-http-rotated-0403"
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urlsplit(self.path)
                calls.append({"url": self.path, "headers": dict(self.headers)})
                if not parsed.path.startswith("/api/v3/secrets/raw/"):
                    return self.send_error(404)
                if self.headers.get("Authorization") != (
                    "Bearer " + ENV["INFISICAL_ADMIN_TOKEN"]
                ):
                    return self.send_error(401)
                query = parse_qs(parsed.query)
                if (
                    query.get("workspaceId") != ["fixture-project"]
                    or query.get("environment") != ["staging"]
                ):
                    return self.send_error(400)
                field = unquote(parsed.path.rsplit("/", 1)[-1])
                path = query.get("secretPath", [""])[0].lstrip("/")
                item = self.server.store.get((path, field))
                if item is None:
                    return self.send_error(404)
                if item.get("state") == "outage":
                    return self.send_error(503)
                if item.get("state") == "revoked":
                    return self.send_error(410)
                body = json.dumps({
                    "secret": {
                        "secretKey": field,
                        "secretValue": item["value"],
                        "version": item["version"],
                    },
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.store = {
            ("providers/personal", "key"): {
                "value": provider_secret, "version": 1,
            },
            ("providers/restricted", "key"): {
                "value": restricted_secret, "version": 4,
            },
        }
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            reader = InfisicalReader(
                base_url=f"http://127.0.0.1:{server.server_port}",
                project_id="fixture-project", environment="staging",
                admin_token_ref="env:INFISICAL_ADMIN_TOKEN", environ=ENV, timeout=5,
            )
            resolver = InfisicalResolver(reader)
            catalog = CredentialResolutionTests.infisical_catalog(self)
            result = build(catalog=catalog, resolver=resolver)
            routes = {route["alias"]: route for route in result["routes"]}
            self.assertEqual(routes["api-chat"]["credential"]["state"], "resolved")
            self.assertEqual(routes["api-chat"]["credential"]["revision"], 1)
            self.assertEqual(routes["restricted-api"]["credential"]["revision"], 4)
            self.assertEqual(len(calls), 2)
            serialized = json.dumps(result, sort_keys=True)
            for secret in (provider_secret, restricted_secret, ENV["INFISICAL_ADMIN_TOKEN"]):
                self.assertNotIn(secret, serialized)
            for call in calls:
                self.assertEqual(
                    call["headers"]["Authorization"],
                    "Bearer " + ENV["INFISICAL_ADMIN_TOKEN"],
                )
                self.assertNotIn(ENV["INFISICAL_ADMIN_TOKEN"], call["url"])
                self.assertNotIn(provider_secret, call["url"])
                self.assertNotIn(restricted_secret, call["url"])

            before = len(calls)
            with self.assertRaises(SecretScopeDenied):
                reader.resolve(
                    "infisical:providers/personal#key", service="client", host="mac",
                )
            self.assertEqual(len(calls), before)

            server.store[("providers/personal", "key")] = {
                "value": rotated_secret, "version": 2,
            }
            rotated = build(catalog=catalog, resolver=resolver)
            rotated_routes = {route["alias"]: route for route in rotated["routes"]}
            self.assertEqual(rotated_routes["api-chat"]["credential"]["revision"], 2)
            rotated_text = json.dumps(rotated, sort_keys=True)
            self.assertNotIn(rotated_secret, rotated_text)
            self.assertNotIn(provider_secret, rotated_text)

            server.store[("providers/personal", "key")] = {"state": "revoked"}
            revoked = build(catalog=catalog, resolver=resolver)
            revoked_routes = {route["alias"]: route for route in revoked["routes"]}
            self.assertEqual(revoked_routes["api-chat"]["status"], "unavailable")
            self.assertIn("credential_revoked", revoked_routes["api-chat"]["reasons"])
            self.assertEqual(revoked_routes["local-free"]["status"], "available")
            self.assertEqual(revoked_routes["restricted-api"]["status"], "available")
            self.assertNotIn(provider_secret, json.dumps(revoked, sort_keys=True))

            server.store[("providers/personal", "key")] = {"state": "outage"}
            server.store[("providers/restricted", "key")] = {"state": "outage"}
            outage = build(catalog=catalog, resolver=resolver)
            outage_routes = {route["alias"]: route for route in outage["routes"]}
            self.assertEqual(outage_routes["api-chat"]["status"], "unavailable")
            self.assertIn("vault_outage", outage_routes["api-chat"]["reasons"])
            self.assertIn("vault_outage", outage_routes["restricted-api"]["reasons"])
            self.assertEqual(outage_routes["local-free"]["status"], "available")
            self.assertEqual(outage["status"], "ready")

            server.store[("providers/personal", "key")] = {
                "value": provider_secret, "version": 1,
            }
            del server.store[("providers/restricted", "key")]
            missing = build(catalog=catalog, resolver=resolver)
            missing_routes = {route["alias"]: route for route in missing["routes"]}
            self.assertEqual(missing_routes["api-chat"]["status"], "available")
            self.assertEqual(missing_routes["restricted-api"]["status"], "unavailable")
            self.assertIn("credential_missing", missing_routes["restricted-api"]["reasons"])
        finally:
            server.shutdown()
            server.server_close()


class AllowanceTests(unittest.TestCase):
    def test_different_schedules_currencies_and_cycle_bounds(self):
        result = build()
        personal = result["allowances"]["personal"]
        restricted = result["allowances"]["restricted"]
        self.assertEqual(personal["currency"], "USD")
        self.assertEqual(personal["amount"], "250")
        self.assertEqual(personal["cadence"], "monthly")
        self.assertEqual(personal["time_zone"], "America/New_York")
        self.assertEqual(personal["cycle_start"], "2026-01-15T14:00:00Z")
        self.assertEqual(personal["cycle_end"], "2026-02-15T14:00:00Z")
        self.assertEqual(restricted["currency"], "EUR")
        self.assertEqual(restricted["amount"], "40")
        self.assertEqual(restricted["cadence"], "weekly")
        self.assertEqual(restricted["time_zone"], "Asia/Tokyo")
        self.assertEqual(restricted["cycle_start"], "2026-01-25T23:30:00Z")
        self.assertEqual(restricted["cycle_end"], "2026-02-01T23:30:00Z")
        self.assertEqual(
            [cycle_bounds(
                "daily", parse_anchor("2026-01-01T00:00:00", "anchor"),
                parse_zone("UTC", "zone"), gateway_accounts.instant(NOW, "now"),
            )[0]],
            [gateway_accounts.instant("2026-02-01T00:00:00Z", "expected")],
        )

    def test_exhaustion_and_unauthorized_spending_keep_verified_free_routes(self):
        catalog = catalog_fixture()
        catalog["accounts"][0]["allowance"]["spent"] = "250.00"
        exhausted = build(catalog=catalog)
        routes = {route["alias"]: route for route in exhausted["routes"]}
        self.assertEqual(routes["api-chat"]["status"], "unavailable")
        self.assertIn("allowance_exhausted", routes["api-chat"]["reasons"])
        for alias in ("local-free", "lead-chat", "adviser-chat", "subscription-claude"):
            self.assertEqual(routes[alias]["status"], "available")
        self.assertEqual(routes["restricted-api"]["status"], "available")
        self.assertNotIn("api-chat", exhausted["auto"]["targets"])
        self.assertIn("local-free", exhausted["auto"]["targets"])
        self.assertEqual(exhausted["allowances"]["personal"]["remaining"], "0")
        self.assertTrue(exhausted["allowances"]["personal"]["exhausted"])

        catalog = catalog_fixture()
        catalog["accounts"][0]["allowance"]["spending_authorized"] = False
        blocked = build(catalog=catalog)
        routes = {route["alias"]: route for route in blocked["routes"]}
        self.assertIn("spending_not_authorized", routes["api-chat"]["reasons"])
        self.assertEqual(routes["local-free"]["status"], "available")

        catalog = catalog_fixture()
        del catalog["accounts"][0]["allowance"]
        unconfigured = build(catalog=catalog)
        routes = {route["alias"]: route for route in unconfigured["routes"]}
        self.assertIn("spending_not_authorized", routes["api-chat"]["reasons"])
        self.assertEqual(routes["local-free"]["status"], "available")
        self.assertEqual(unconfigured["allowances"]["personal"], {"configured": False})

    def test_charge_denies_cross_account_substitution_and_resets_next_cycle(self):
        catalog = catalog_fixture()
        accounts = gateway_accounts._normalize_accounts(catalog["accounts"], {
            "hosts": [{"id": "mac"}],
        })
        book = AllowanceBook(list(accounts.values()), now=NOW)
        receipt = book.spend(
            "personal", route_account="personal", route_alias="api-chat",
            amount="10.25", currency="USD",
        )
        self.assertTrue(receipt["allowed"])
        self.assertEqual(receipt["charged"], "10.25")
        self.assertEqual(receipt["remaining"], "239.75")
        with self.assertRaisesRegex(AccountError, "cross-account substitution"):
            book.authorize(
                "personal", route_account="restricted", route_alias="restricted-api",
                amount="1", currency="USD",
            )
        with self.assertRaisesRegex(AccountError, "currency_mismatch"):
            book.authorize(
                "restricted", route_account="restricted", route_alias="restricted-api",
                amount="1", currency="USD",
            )
        with self.assertRaisesRegex(AccountError, "allowance_exhausted"):
            book.authorize(
                "restricted", route_account="restricted", route_alias="restricted-api",
                amount="40.01", currency="EUR",
            )
        free = book.authorize(
            "personal", route_account="personal", route_alias="local-free",
            amount="999", paid=True, verified_free=True,
        )
        self.assertTrue(free["allowed"])
        self.assertFalse(free["paid"])
        self.assertEqual(free["charged"], "0")
        next_cycle = book.balance("personal", at="2026-02-20T12:00:00Z")
        self.assertEqual(next_cycle["cycle_start"], "2026-02-15T14:00:00Z")
        self.assertEqual(next_cycle["remaining"], "250")
        self.assertFalse(next_cycle["exhausted"])

    def test_cross_account_retry_is_blocked(self):
        catalog = catalog_fixture()
        catalog["routes"][3]["fallbacks"] = ["restricted-api", "local-free"]
        result = build(catalog=catalog)
        blocked = {(item["source"], item["target"]): item["reason"]
                   for item in result["blocked_retries"]}
        self.assertEqual(blocked[("api-chat", "restricted-api")], "cross_account_retry")
        routes = {route["alias"]: route for route in result["routes"]}
        self.assertEqual(routes["api-chat"]["fallbacks"], ["local-free"])

    def test_cross_account_credential_reuse_is_denied(self):
        catalog = catalog_fixture()
        catalog["accounts"][1]["credentials"] = [
            {"provider": "local-api", "ref": "env:LOCAL_API_KEY"}
        ]
        with self.assertRaisesRegex(AccountError, "credential reuse across accounts"):
            build(catalog=catalog)

    def test_cli_and_tooling_registration(self):
        self.assertTrue(affects_cli("gateway/gateway_accounts.py"))
        self.assertTrue(affects_cli("gateway/test_gateway_accounts.py"))
        self.assertTrue(affects_cli(
            "gateway/opencode/test_gateway_accounts_integration.py"
        ))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path = root / "plan.json"
            catalog_path = root / "catalog.json"
            plan_path.write_text(json.dumps(plan_fixture()), encoding="utf-8")
            catalog_path.write_text(json.dumps(catalog_fixture()), encoding="utf-8")
            environment = {
                "HOME": str(root), "PATH": os.environ.get("PATH", ""),
                "LOCAL_API_KEY": ENV["LOCAL_API_KEY"],
                "RESTRICTED_API_KEY": ENV["RESTRICTED_API_KEY"],
            }
            result = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT),
                    "--plan", str(plan_path), "--catalog", str(catalog_path),
                    "--home", str(root), "--at", NOW,
                ],
                cwd=str(SCRIPT.parent), env=environment,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output["status"], "ready")
            self.assertEqual(result.stderr, "")
            for secret in (ENV["LOCAL_API_KEY"], ENV["RESTRICTED_API_KEY"]):
                self.assertNotIn(secret, result.stdout)

            reuse = catalog_fixture()
            reuse["accounts"][1]["credentials"] = [
                {"provider": "local-api", "ref": "env:LOCAL_API_KEY"}
            ]
            catalog_path.write_text(json.dumps(reuse), encoding="utf-8")
            leaked = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT),
                    "--plan", str(plan_path), "--catalog", str(catalog_path),
                    "--home", str(root), "--at", NOW,
                ],
                cwd=str(SCRIPT.parent), env=environment,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(leaked.returncode, 2)
            self.assertEqual(leaked.stdout, "")
            self.assertIn("credential reuse across accounts", leaked.stderr)
            for secret in (ENV["LOCAL_API_KEY"], ENV["RESTRICTED_API_KEY"]):
                self.assertNotIn(secret, leaked.stderr)

            catalog_path.write_text(
                json.dumps(self._infisical_cli_catalog()), encoding="utf-8"
            )
            refused = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT),
                    "--plan", str(plan_path), "--catalog", str(catalog_path),
                    "--home", str(root), "--at", NOW,
                ],
                cwd=str(SCRIPT.parent), env=environment,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(refused.returncode, 2)
            self.assertIn("Infisical backend requires", refused.stderr)
            self.assertNotIn(ENV["INFISICAL_ADMIN_TOKEN"], refused.stderr)
            self.assertEqual(refused.stdout, "")

            broken = root / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            invalid = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT),
                    "--plan", str(broken), "--catalog", str(catalog_path),
                    "--home", str(root), "--at", NOW,
                ],
                cwd=str(SCRIPT.parent), env=environment,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(invalid.returncode, 2)
            self.assertEqual(invalid.stdout, "")

    def _infisical_cli_catalog(self):
        catalog = catalog_fixture()
        catalog["secrets"] = {
            "backend": "infisical",
            "admin_token_ref": "env:INFISICAL_ADMIN_TOKEN",
        }
        return catalog


if __name__ == "__main__":
    unittest.main()
