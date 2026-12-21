"""Offline CLI regressions for the matched context replay harness."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).with_name("context_replay.py")
POLICIES = ("baseline-dcp", "fixed", "adaptive")


class ContextReplayCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def cli(self, *args, error=None):
        result = subprocess.run([sys.executable, str(CLI), *map(str, args)],
                                capture_output=True, text=True, timeout=10)
        if error is not None:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertIn(error, result.stderr)
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def save(self, name, data):
        path = self.directory / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_policy_replay_tracks_reserves_and_executes_fixture_checks(self):
        report = self.cli("run")
        self.assertIn("synthetic offline", report["manifest"]["data"])
        policies = report["policies"]
        baseline, fixed, adaptive = (policies[name] for name in POLICIES)
        self.assertEqual(baseline["turns"][2]["retained_blocks"],
                         ["preserve insertion order", "repeat profile read with diagnostics"])
        self.assertEqual(baseline["turns"][3]["retained_blocks"],
                         ["dispatch summary", "inspect archived dispatch logs"])
        self.assertEqual(baseline["turns"][3]["retained_constraints"], ["limit", "order"])
        zero_budget = self.cli("run", "--fixed-history-tokens", 0)["policies"]["fixed"]
        self.assertEqual(zero_budget["turns"][3]["retained_constraints"], [])
        handoff = baseline["turns"][4]
        self.assertEqual(handoff["event"], "handoff")
        self.assertEqual(handoff["dispatch"], "fallback")
        self.assertEqual(handoff["context_tokens"], 126)
        self.assertEqual(handoff["reserved_total_tokens"], 182)
        self.assertEqual(handoff["overflow_tokens_by_route"], {"primary": 0, "fallback": 32})
        self.assertEqual(adaptive["turns"][4]["history_budget_tokens"], 54)
        self.assertFalse(adaptive["turns"][4]["dispatch_overflow"])
        self.assertTrue(fixed["turns"][4]["dispatch_overflow"])
        self.assertIsNone(baseline["turns"][5]["executable_check"])
        self.assertEqual(adaptive["turns"][5]["executable_check"], {"passed": 2, "total": 3, "success": False})
        self.assertEqual(adaptive["turns"][-1]["retained_constraints"], ["credit", "fee", "floor"])
        self.assertEqual(adaptive["turns"][-1]["executable_check"], {"passed": 3, "total": 3, "success": True})
        self.assertFalse(fixed["turns"][-1]["executable_check"]["success"])
        for policy in policies.values():
            self.assertEqual(policy["summary"]["turns"], 12)
            self.assertIsNone(policy["summary"]["known_measured_cost_usd_micros"])

    def test_compare_round_trip_and_reject_unmatched_reports(self):
        runs = [self.cli("run", "--policy", policy) for policy in POLICIES]
        paths = [self.save(policy, run) for policy, run in zip(POLICIES, runs)]
        self.assertEqual(self.cli("compare", *reversed(paths)), self.cli("run"))
        self.cli("compare", paths[0], paths[0], paths[2], error="one report per policy")
        different = self.cli("run", "--policy", "adaptive", "--fixed-history-tokens", 65)
        self.cli("compare", *paths[:2], self.save("different", different), error="unmatched replay manifests")
        runs[2]["turns"][0]["output_reserve_tokens"] += 1
        self.cli("compare", *paths[:2], self.save("bad-turn", runs[2]), error="unmatched turns")
        runs[0]["manifest"]["route_limits"]["fallback"] += 1
        self.cli("compare", self.save("bad-route", runs[0]), *paths[1:], error="unmatched replay manifests")
        self.cli("run", "--fixed-history-tokens", -1, error="nonnegative integer")

    def test_costs_distinguish_zero_unknown_and_paired_coverage(self):
        policies = self.cli("run")["policies"]
        costs = {policies[name]["turns"][0]["request_sha256"]: index
                 for index, name in enumerate(POLICIES)}
        extra = policies["adaptive"]["turns"][1]["request_sha256"]
        costs[extra] = 11
        report = self.cli("run", "--costs", self.save("costs", costs))
        self.assertEqual(report["paired_cost_turns"], [{"fixture": "dispatch-preview", "turn": 1}])
        for index, name in enumerate(POLICIES):
            summary = report["policies"][name]["summary"]
            self.assertEqual(summary["paired_measured_cost_usd_micros"], index)
            self.assertIsNone(summary["complete_measured_cost_usd_micros"])
        self.assertEqual(report["policies"]["adaptive"]["summary"]["known_measured_cost_usd_micros"], 13)
        paths = []
        for name in POLICIES:
            policy_costs = {row["request_sha256"]: costs[row["request_sha256"]]
                            for row in policies[name]["turns"] if row["request_sha256"] in costs}
            run = self.cli("run", "--policy", name, "--costs", self.save(f"{name}-costs", policy_costs))
            paths.append(self.save(name, run))
        self.assertEqual(self.cli("compare", *paths), report)
        blocked = policies["baseline-dcp"]["turns"][4]["request_sha256"]
        self.cli("run", "--costs", self.save("blocked", {blocked: 1}), error="unmatched or blocked")
        self.cli("run", "--costs", self.save("stale", {"stale": 1}), error="unmatched or blocked")
        self.cli("run", "--costs", self.save("invalid", {extra: True}), error="nonnegative integer USD micros")


if __name__ == "__main__":
    unittest.main()
