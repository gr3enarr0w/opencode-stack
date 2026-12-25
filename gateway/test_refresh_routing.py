"""Offline coverage for the refreshed provider config boundary."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import refresh_routing
    from .refresh_tiers import refresh
    from .test_replay_tiers import CAPTURED, RENEWAL, route, snapshot
else:
    import refresh_routing
    from refresh_tiers import refresh
    from test_replay_tiers import CAPTURED, RENEWAL, route, snapshot


def fixture():
    evidence = snapshot()
    evidence["roster"].pop()
    del evidence["paid_budget"]
    del evidence["aa"]["scores"]["model-c-3"]
    profiles = [dict(id="local", operator="fixture", account=evidence["account"], connected=True,
                     paid=False, endpoint="http://127.0.0.1:4000/v1"),
                dict(id="decider", operator="fixture", account="classifier", connected=True,
                     paid=False, endpoint="http://127.0.0.1:4000")]
    routes = [dict(alias=row["id"], model="openai/" + row["model"], profile="local")
              for row in evidence["roster"]]
    routes.append(dict(alias="decider", profile="decider", model="strands_decider/strands-decider:2b-nvfp4"))
    return evidence, dict(profiles=profiles, routes=routes, routing={"classifier": "decider"})


class RoutingTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "snapshot.json"
        self.assignments = self.root / "assignments.json"
        self.evidence, self.profile = fixture()
        self.write_delivery()

    def write_delivery(self):
        self.source.write_text(json.dumps(self.evidence), encoding="utf-8")

    def deliver(self, at=CAPTURED):
        self.write_delivery()
        return refresh(self.source, self.assignments, at)

    def generate(self, at=CAPTURED):
        return refresh_routing.generate(self.profile, self.source, self.assignments, at=at, environ={})

    def test_fixed_aliases_follow_outage_refresh_without_fallbacks(self):
        for winner, model in (("unlimited", "model-a-1"), ("included", "model-b-2")):
            self.deliver()
            gateway, client = self.generate()
            self.assertEqual({row["model_name"]: row["litellm_params"]["model"] for row in gateway["model_list"]},
                             dict.fromkeys((winner, "auto", "work"), "openai/" + model))
            self.assertEqual(gateway["router_settings"]["fallbacks"], [])
            self.assertEqual(set(client["providers"]["local-gateway"]["models"]), {winner, "auto", "work"})
            self.assertEqual(client["model"], "local-gateway/auto")
            self.evidence["roster"][0]["status"] = "outage"

    def test_dynamic_tiers_and_default_come_from_refresh(self):
        self.evidence["aa"]["scores"]["model-b-2"] = 60
        self.evidence["roster"][1]["price"]["usd_per_task"] = 0.10
        result = self.deliver()
        self.assertEqual(result["tiers"]["SIMPLE"], ["unlimited"])
        self.assertEqual(result["tiers"]["REASONING"], ["included"])
        gateway, client = self.generate()
        self.assertNotIn("decider", client["providers"]["local-gateway"]["models"])
        for row in gateway["model_list"]:
            if row["model_name"] in {"auto", "work"}:
                params = row["litellm_params"]
                self.assertEqual(params["model"], "auto_router/complexity_router")
                self.assertEqual(params["complexity_router_default_model"], "unlimited")
                self.assertEqual(params["complexity_router_config"]["tiers"], result["tiers"])
        self.profile["profiles"][1]["endpoint"] = "https://classifier.local/v1"
        with self.assertRaisesRegex(ValueError, "classifier must use a local endpoint"):
            self.generate()
        self.profile.pop("routing")
        with self.assertRaisesRegex(ValueError, "require a separate local classifier"):
            self.generate()

    def test_rejects_missing_stale_tampered_and_guarded_refreshes(self):
        with self.assertRaisesRegex(ValueError, "current accepted"):
            self.generate()
        self.deliver()
        saved = self.assignments.read_text()
        modified = json.loads(saved)
        modified["tiers"]["SIMPLE"] = ["included"]
        self.assignments.write_text(json.dumps(modified))
        with self.assertRaisesRegex(ValueError, "current accepted"):
            self.generate()
        self.assignments.write_text(saved)
        # Polling does not rewrite an accepted artifact for JSON-only formatting changes.
        self.source.write_text(json.dumps(self.evidence, indent=2))
        self.assertEqual(refresh(self.source, self.assignments, CAPTURED)["status"], "unchanged")
        self.generate()
        self.evidence["aa"]["version"] = "v2"
        self.write_delivery()
        with self.assertRaisesRegex(ValueError, "current accepted"):
            self.generate()
        del self.evidence["aa"]["scores"]["model-b-2"]
        self.assertEqual(self.deliver()["status"], "rejected")
        self.assertEqual(json.loads(self.assignments.read_text())["tiers"]["SIMPLE"], ["unlimited"])
        with self.assertRaisesRegex(ValueError, "current accepted"):
            self.generate()

    def test_replay_at_generation_rejects_expired_winner(self):
        self.evidence["aa"]["scores"]["model-b-2"] = 60
        self.deliver()
        with self.assertRaisesRegex(ValueError, "current accepted"):
            self.generate(RENEWAL)
        self.deliver(RENEWAL)
        self.generate(RENEWAL)

    def test_rejects_identity_mismatch_and_unsupported_routes(self):
        self.deliver()
        original = deepcopy(self.profile)
        for collection, updates, message in (
            ("profiles", {"account": "different-account"}, "account mismatch"),
            ("profiles", {"paid": True}, "explicitly non-paid"),
            ("profiles", {"paid": None}, "explicitly non-paid"),
            ("profiles", {"connected": False}, "connected"),
            ("routes", {"model": "openai/model-a-latest"}, "model mismatch"),
            ("routes", {"enabled": False}, "unsupported refreshed route"),
            ("routes", {"fallbacks": ["included"]}, "unsupported refreshed route"),
        ):
            with self.subTest(updates=updates):
                self.profile = deepcopy(original)
                self.profile[collection][0].update(updates)
                with self.assertRaisesRegex(ValueError, message):
                    self.generate()

    def test_new_roster_model_requires_a_matching_profile_update(self):
        self.deliver()
        self.evidence["roster"][0]["model"] = "model-a-2"
        self.evidence["aa"]["version"] = "v2"
        self.evidence["aa"]["scores"]["model-a-2"] = 70
        self.assertEqual(self.deliver()["tiers"]["SIMPLE"], ["unlimited"])
        with self.assertRaisesRegex(ValueError, "model mismatch"):
            self.generate()
        self.profile["routes"][0]["model"] = "openai/model-a-2"
        gateway, _ = self.generate()
        self.assertEqual({row["litellm_params"]["model"] for row in gateway["model_list"]}, {"openai/model-a-2"})

    def test_budgeted_paid_reserve_is_not_generated(self):
        self.evidence["roster"].append(route("paid", "model-c-3", "paid", 0.25))
        self.evidence["aa"]["scores"]["model-c-3"] = 90
        self.evidence["paid_budget"] = {"remaining_usd": 0.25, "valid_until": RENEWAL,
                                        "source": "fixture budget"}
        result = self.deliver()
        self.assertEqual(result["pool"], "nonpaid")
        self.assertNotIn("paid", result["excluded"])
        gateway, client = self.generate()
        self.assertEqual({row["model_name"] for row in gateway["model_list"]},
                         {"unlimited", "auto", "work"})
        self.assertEqual(set(client["providers"]["local-gateway"]["models"]),
                         {"unlimited", "auto", "work"})
        self.assertNotIn("openai/model-c-3",
                         {row["litellm_params"]["model"] for row in gateway["model_list"]})

    def test_rejects_paid_and_empty_tiers(self):
        self.evidence = snapshot()
        for row in self.evidence["roster"][:2]:
            row["status"] = "outage"
        self.deliver()
        with self.assertRaisesRegex(ValueError, "paid or unsupported"):
            self.generate()
        self.evidence["roster"][2]["status"] = "outage"
        self.deliver()
        with self.assertRaisesRegex(ValueError, "exactly one winner"):
            self.generate()

    def test_cli_publishes_neither_config_on_rejection(self):
        profile = self.root / "profiles.json"
        profile.write_text(json.dumps(self.profile))
        self.deliver()
        argv = ["refresh_routing.py", str(profile), str(self.root / "generated"),
                "--snapshot", str(self.source), "--assignments", str(self.assignments), "--at", CAPTURED]
        with patch("sys.argv", argv):
            refresh_routing.main()
        self.assertTrue((self.root / "generated" / "opencode.json").exists())
        self.assertTrue((self.root / "generated" / "litellm.json").exists())
        self.evidence["roster"][0]["status"] = "outage"
        self.write_delivery()
        argv[2] = str(self.root / "rejected")
        with patch("sys.argv", argv), self.assertRaises(SystemExit) as raised:
            refresh_routing.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse((self.root / "rejected").exists())


if __name__ == "__main__":
    unittest.main()
