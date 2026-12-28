"""Fixture tests for per-account gateway discovery, scoping and allowances."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import gateway_accounts
from gateway_accounts import (
    AccountError, AllowanceBook, InfisicalResolver, NativeResolver,
    SecretRevoked, SecretScopeDenied, SecretValue, VaultOutage,
    cycle_bounds, parse_anchor, parse_zone, prepare,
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
