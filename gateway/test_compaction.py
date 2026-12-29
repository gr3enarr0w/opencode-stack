"""Offline regressions for compaction diagnostics and the scripted probe."""

from __future__ import annotations

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

GATEWAY = Path(__file__).resolve().parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

try:
    from . import compaction
except ImportError:
    import compaction

try:
    from .opencode import test_compaction_integration as probe
except ImportError:
    from opencode import test_compaction_integration as probe


def valid_config():
    return {
        "model": "local-gateway/auto",
        "providers": {
            "local-gateway": {
                "models": {
                    "auto": {
                        "name": "Auto",
                        "limit": {
                            "context": 256000,
                            "input": 256000,
                            "output": 32000,
                        },
                    },
                    "work": {
                        "name": "Work",
                        "limit": {
                            "context": 128000,
                            "input": 128000,
                            "output": 32000,
                        },
                    },
                },
            },
        },
        "compaction": {
            "auto": True,
            "buffer": "30%",
            "keep": {"tokens": 12000},
        },
    }


class AuditTests(unittest.TestCase):
    def test_buffer_parser_accepts_only_percent_reserves(self):
        self.assertEqual(compaction.parse_buffer_percent("30%"), 30)
        self.assertEqual(compaction.parse_buffer_percent(" 0% "), 0)
        for value in ("100%", "101%", "-1%", "30", "30.5%", 30, None, "1%extra"):
            with self.subTest(value=value):
                self.assertIsNone(compaction.parse_buffer_percent(value))

    def test_generated_style_256k_config_reports_trigger_and_fit(self):
        report = compaction.audit(valid_config())
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["compaction"]["auto"], True)
        self.assertEqual(report["compaction"]["buffer"], "30%")
        self.assertEqual(report["compaction"]["keep_tokens"], 12000)
        auto = report["models"]["auto"]
        self.assertEqual(auto["configured_limit"], {
            "context": 256000, "input": 256000, "output": 32000,
        })
        self.assertEqual(auto["effective_input"], 256000)
        self.assertEqual(auto["buffer_trigger"], 179200)
        self.assertEqual(auto["fit_ceiling"], 224000)
        self.assertEqual(auto["effective_trigger"], 179200)
        work = report["models"]["work"]
        self.assertEqual(work["buffer_trigger"], 89600)
        self.assertEqual(work["fit_ceiling"], 96000)
        self.assertEqual(work["effective_trigger"], 89600)
        self.assertEqual(report["retained_budget"]["legacy_keys"], [])

    def test_missing_context_limit_is_reported_without_guessing_trigger(self):
        config = valid_config()
        del config["providers"]["local-gateway"]["models"]["auto"]["limit"]["context"]
        report = compaction.audit(config)
        self.assertFalse(report["ok"])
        self.assertIn("models.auto.missing_context_limit", report["problems"])
        auto = report["models"]["auto"]
        self.assertEqual(auto["configured_limit"]["context"], None)
        self.assertEqual(auto["configured_limit"]["input"], 256000)
        self.assertIsNone(auto["effective_input"])
        self.assertIsNone(auto["buffer_trigger"])
        self.assertIsNone(auto["effective_trigger"])
        self.assertIsNone(auto["fit_ceiling"])
        self.assertEqual(report["retained_budget"]["buffer_percent"], 30)

    def test_missing_limit_object_and_invalid_limits_fail_closed(self):
        config = valid_config()
        del config["providers"]["local-gateway"]["models"]["auto"]["limit"]
        report = compaction.audit(config)
        self.assertIn("models.auto.missing_limit", report["problems"])
        self.assertEqual(report["models"]["auto"]["configured_limit"], {
            "context": None, "input": None, "output": None,
        })
        config = valid_config()
        config["providers"]["local-gateway"]["models"]["auto"]["limit"] = {
            "context": 256000, "input": True, "output": 0,
        }
        report = compaction.audit(config)
        self.assertIn("models.auto.invalid_input_limit", report["problems"])
        self.assertIn("models.auto.invalid_output_limit", report["problems"])
        self.assertIsNone(report["models"]["auto"]["effective_trigger"])

    def test_input_cap_and_output_reserve_affect_ceiling(self):
        config = valid_config()
        limit = config["providers"]["local-gateway"]["models"]["auto"]["limit"]
        limit.update(input=300000, output=32000)
        report = compaction.audit(config)
        auto = report["models"]["auto"]
        self.assertTrue(auto["input_capped_to_context"])
        self.assertIn("models.auto.input_exceeds_context", report["problems"])
        self.assertEqual(auto["effective_input"], 256000)
        self.assertEqual(auto["effective_trigger"], 179200)

        limit.update(input=256000, output=256000)
        report = compaction.audit(config)
        auto = report["models"]["auto"]
        self.assertIn("models.auto.output_not_below_context", report["problems"])
        self.assertIsNone(auto["fit_ceiling"])
        self.assertIsNone(auto["effective_trigger"])

        limit.update(output=32000, input=100000)
        report = compaction.audit(config)
        self.assertTrue(report["ok"], report["problems"])
        auto = report["models"]["auto"]
        self.assertEqual(auto["buffer_trigger"], 70000)
        self.assertEqual(auto["fit_ceiling"], 100000)
        self.assertEqual(auto["effective_trigger"], 70000)

        # The reply reserve binds only when context minus output is smaller.
        limit.update(context=110000, output=42000)
        report = compaction.audit(config)
        self.assertTrue(report["ok"], report["problems"])
        auto = report["models"]["auto"]
        self.assertEqual(auto["buffer_trigger"], 70000)
        self.assertEqual(auto["fit_ceiling"], 68000)
        self.assertEqual(auto["effective_trigger"], 68000)

    def test_missing_or_invalid_compaction_settings_are_reported(self):
        config = valid_config()
        del config["compaction"]
        report = compaction.audit(config)
        self.assertFalse(report["ok"])
        self.assertIn("missing_compaction", report["problems"])
        self.assertEqual(report["compaction"]["auto_state"], "missing")
        self.assertIsNone(report["compaction"]["auto"])

        for bad in ("100%", "30", 30, None):
            config = valid_config()
            config["compaction"]["buffer"] = bad
            report = compaction.audit(config)
            self.assertIn("invalid_buffer", report["problems"])
            self.assertFalse(report["ok"])

        config = valid_config()
        config["compaction"]["auto"] = "yes"
        config["compaction"]["keep"] = {"tokens": 0}
        report = compaction.audit(config)
        self.assertIn("invalid_auto", report["problems"])
        self.assertIn("invalid_keep_tokens", report["problems"])

    def test_legacy_keys_are_preserved_as_data_but_not_assumed_enforced(self):
        config = valid_config()
        config["compaction"]["tail_turns"] = 4
        config["compaction"]["prune"] = False
        config["compaction"]["future_key"] = {"token": "SECRET-VALUE"}
        report = compaction.audit(config)
        self.assertTrue(report["ok"], report["problems"])
        legacy = report["compaction"]["legacy"]
        self.assertEqual(legacy["tail_turns"]["value"], 4)
        self.assertTrue(legacy["tail_turns"]["valid"])
        self.assertEqual(legacy["tail_turns"]["runtime_effect"], "not_probed")
        self.assertIs(legacy["prune"]["value"], False)
        self.assertTrue(legacy["prune"]["valid"])
        self.assertEqual(legacy["prune"]["runtime_effect"], "not_probed")
        self.assertEqual(report["retained_budget"]["tail_turns"], 4)
        self.assertIs(report["retained_budget"]["prune"], False)
        self.assertEqual(report["retained_budget"]["legacy_keys"], ["tail_turns", "prune"])
        self.assertEqual(report["retained_budget"]["unknown_keys"], ["future_key"])
        self.assertNotIn("SECRET-VALUE", json.dumps(report))

        config["compaction"].update(tail_turns=-1, prune="no")
        report = compaction.audit(config)
        self.assertIn("invalid_tail_turns", report["problems"])
        self.assertIn("invalid_prune", report["problems"])
        self.assertIsNone(report["retained_budget"]["tail_turns"])
        self.assertIsNone(report["retained_budget"]["prune"])

    def test_malformed_config_rejected_or_reported(self):
        with self.assertRaises(ValueError):
            compaction.audit([])
        report = compaction.audit({"compaction": []})
        self.assertIn("invalid_compaction", report["problems"])
        self.assertIn("missing_local_gateway_models", report["problems"])

    def test_tracked_template_and_generated_profile_have_expected_controls(self):
        tracked = json.loads((Path(__file__).parent / "opencode/opencode.json").read_text())
        report = compaction.audit(tracked)
        self.assertTrue(report["ok"], report["problems"])
        self.assertTrue(report["compaction"]["auto"])
        self.assertEqual(report["compaction"]["buffer"], "20%")
        self.assertEqual(report["compaction"]["keep_tokens"], 12000)
        self.assertEqual(report["models"]["auto"]["effective_trigger"], 45875)

        generated = probe.generated_client("http://127.0.0.1:1/v1", "fixture-key")
        report = compaction.audit(generated)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["compaction"]["buffer"], "30%")
        self.assertTrue(report["compaction"]["auto"])
        self.assertEqual(report["models"]["auto"]["configured_limit"], {
            "context": 256000, "input": 256000, "output": 32000,
        })
        self.assertEqual(report["models"]["auto"]["effective_trigger"], 179200)


class ContinuityGuardTests(unittest.TestCase):
    def checkpoint(self):
        return {
            "goal": " preserve delivery ",
            "constraints": "keep order",
            "active_jobs": "verify job",
            "next_action": "return JSON",
        }

    def test_complete_wire_evidence_continues_without_recovery(self):
        decision = compaction.continuity_decision(
            None, {field: True for field in compaction.CONTINUITY_FIELDS}
        )
        self.assertEqual(decision["action"], "continue")
        self.assertTrue(decision["safe_to_continue"])
        self.assertEqual(decision["missing"], [])
        self.assertIsNone(decision["recovery_prompt"])
        self.assertTrue(decision["fields"][
            compaction.CONTINUITY_FIELDS[0]
        ])

    def test_missing_fields_recover_only_from_complete_checkpoint(self):
        observed = {field: True for field in compaction.CONTINUITY_FIELDS}
        observed["constraints"] = False
        observed["next_action"] = False
        decision = compaction.continuity_decision(
            self.checkpoint(), observed
        )
        self.assertEqual(decision["action"], "recover")
        self.assertFalse(decision["safe_to_continue"])
        self.assertEqual(decision["missing"], ["constraints", "next_action"])
        self.assertTrue(decision["checkpoint_valid"])
        prompt = decision["recovery_prompt"]
        self.assertIn(compaction.CONTINUITY_PROMPT_HEADER, prompt)
        for field, value in self.checkpoint().items():
            self.assertIn(value.strip(), prompt)
        for label in ("Goal:", "Constraints:", "Active jobs:", "Next step:"):
            self.assertIn(label, prompt)

    def test_missing_or_incomplete_checkpoint_stops_safely(self):
        observed = dict.fromkeys(compaction.CONTINUITY_FIELDS, True)
        observed["goal"] = False
        for checkpoint in (
            None,
            [],
            {},
            {"goal": "only goal"},
            {"goal": "g", "constraints": " ", "active_jobs": "a",
             "next_action": "n"},
            {"goal": "g", "constraints": 3, "active_jobs": "a",
             "next_action": "n"},
        ):
            with self.subTest(checkpoint=checkpoint):
                decision = compaction.continuity_decision(checkpoint, observed)
                self.assertEqual(decision["action"], "stop")
                self.assertFalse(decision["safe_to_continue"])
                self.assertFalse(decision["checkpoint_valid"])
                self.assertIsNone(decision["recovery_prompt"])
                self.assertTrue(decision["checkpoint_problems"])

    def test_observed_must_be_booleans_and_checkpoint_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            compaction.continuity_decision(self.checkpoint(), [])
        decision = compaction.continuity_decision(
            self.checkpoint(), {"goal": "yes", "constraints": True,
                                "active_jobs": True, "next_action": True},
        )
        self.assertEqual(decision["action"], "recover")
        self.assertEqual(decision["missing"], ["goal"])
        with self.assertRaises(ValueError):
            compaction.build_recovery_prompt({"goal": "g"})

    def test_cli_continuity_reports_continue_recover_and_stop(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "evidence.json"
            evidence.write_text(json.dumps({
                "checkpoint": self.checkpoint(),
                "observed": {field: True for field in compaction.CONTINUITY_FIELDS},
            }))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = compaction.main(["continuity", str(evidence)])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(json.loads(out.getvalue())["action"], "continue")

            evidence.write_text(json.dumps({
                "checkpoint": self.checkpoint(),
                "observed": {"goal": True},
            }))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = compaction.main(["continuity", str(evidence)])
            self.assertEqual(code, 1, err.getvalue())
            report = json.loads(out.getvalue())
            self.assertEqual(report["action"], "recover")
            self.assertIn("keep order", report["recovery_prompt"])

            evidence.write_text(json.dumps({
                "checkpoint": {"goal": "only"},
                "observed": {"goal": True},
            }))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = compaction.main(["continuity", str(evidence)])
            self.assertEqual(code, 1, err.getvalue())
            report = json.loads(out.getvalue())
            self.assertEqual(report["action"], "stop")
            self.assertIsNone(report["recovery_prompt"])

            evidence.write_text(json.dumps({
                "checkpoint": self.checkpoint(),
                "observed": "bad",
            }))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = compaction.main(["continuity", str(evidence)])
            self.assertEqual(code, 2)
            self.assertIn("compaction:", err.getvalue())


class MigrationAuditTests(unittest.TestCase):
    def test_merge_audit_reports_conflicts_and_retains_legacy_budget(self):
        defaults = valid_config()
        defaults["compaction"].pop("keep")
        existing = {
            "compaction": {
                "auto": True,
                "buffer": "20%",
                "keep": {"tokens": 12000},
                "tail_turns": 4,
                "prune": False,
            }
        }
        before = copy.deepcopy(existing)
        report = compaction.migration_audit(defaults, existing)
        self.assertEqual(existing, before)
        self.assertFalse(report["ok"])
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["migration"]["conflicts"], [{
            "path": "compaction.buffer",
            "current": "20%",
            "expected": "30%",
        }])
        self.assertEqual(report["migration"]["retained_legacy_settings"], [
            "tail_turns", "prune",
        ])
        self.assertEqual(report["retained_budget"]["buffer"], "20%")
        self.assertEqual(report["retained_budget"]["keep_tokens"], 12000)
        self.assertEqual(report["retained_budget"]["tail_turns"], 4)
        self.assertIs(report["retained_budget"]["prune"], False)
        self.assertEqual(report["compaction"]["legacy"]["tail_turns"]["runtime_effect"],
                         "not_probed")

    def test_merge_audit_accepts_conflict_free_budget(self):
        report = compaction.migration_audit(valid_config(), {})
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["migration"]["conflicts"], [])

    def test_migration_audit_rejects_non_objects(self):
        with self.assertRaises(ValueError):
            compaction.migration_audit([], {})
        with self.assertRaises(ValueError):
            compaction.migration_audit({}, [])


class SummaryAccountingTests(unittest.TestCase):
    def record(self, stage, prompt, completion, **extra):
        row = {
            "stage": stage,
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            },
        }
        row.update(extra)
        return row

    def test_counts_used_abandoned_and_background_summary_usage(self):
        records = [
            self.record("primary", 100, 10),
            self.record("summary", 200, 20, used=True, unused=False),
            self.record("compaction", 300, 30, used=False, unused=True, background=True),
            self.record("background", 50, 5, background=True),
        ]
        report = compaction.summary_accounting(records)
        self.assertTrue(report["complete"], report)
        self.assertEqual(report["all_calls"]["calls"], 4)
        self.assertEqual(report["all_calls"]["tokens"], {
            "input": 650, "output": 65, "total": 715,
        })
        summary = report["summary"]
        self.assertEqual(summary["calls"], 2)
        self.assertEqual(summary["tokens"], {
            "input": 500, "output": 50, "total": 550,
        })
        self.assertEqual(summary["used_calls"], 1)
        self.assertEqual(summary["used"]["tokens"]["total"], 220)
        self.assertEqual(summary["abandoned_calls"], 1)
        self.assertEqual(summary["abandoned"]["tokens"]["total"], 330)
        self.assertEqual(summary["background_calls"], 1)
        self.assertEqual(summary["background"]["tokens"]["total"], 330)
        self.assertEqual(summary["background_abandoned_calls"], 1)
        self.assertEqual(summary["background_abandoned"]["tokens"]["total"], 330)
        self.assertEqual(summary["missing_background_metadata_calls"], 1)
        self.assertEqual(report["background"]["calls"], 2)
        self.assertEqual(report["background"]["requests"]["tokens"]["total"], 385)

        records[1]["background"] = False
        foreground = compaction.summary_accounting(records)
        self.assertEqual(foreground["summary"]["missing_background_metadata_calls"], 0)
        self.assertEqual(foreground["summary"]["background"], summary["background"])

    def test_conflicting_reuse_evidence_stays_unknown_and_incomplete(self):
        records = [
            self.record("summary", 200, 20, used=True, unused=True),
            self.record("summary", 100, 10, used=None, unused=None),
        ]
        report = compaction.summary_accounting(records)
        self.assertFalse(report["complete"])
        self.assertEqual(report["problems"]["conflicting_reuse_evidence"], 1)
        self.assertEqual(report["summary"]["unknown_reuse_calls"], 2)
        self.assertEqual(report["summary"]["unknown_reuse"]["tokens"]["total"], 330)

    def test_missing_usage_withholds_totals_but_keeps_known_subtotals(self):
        records = [
            self.record("summary", 200, 20, used=True),
            {"stage": "summary", "usage": None, "unused": True},
        ]
        report = compaction.summary_accounting(records)
        self.assertFalse(report["complete"])
        self.assertEqual(report["summary"]["calls"], 2)
        self.assertEqual(report["summary"]["missing_usage_calls"], 1)
        self.assertIsNone(report["summary"]["tokens"])
        self.assertEqual(report["summary"]["known_tokens"]["total"], 220)
        self.assertEqual(report["summary"]["abandoned_calls"], 1)
        self.assertIsNone(report["summary"]["abandoned"]["tokens"])
        self.assertEqual(report["summary"]["abandoned"]["known_tokens"], {
            "input": 0, "output": 0, "total": 0,
        })

    def test_inconsistent_total_and_invalid_records_are_not_complete(self):
        row = self.record("summary", 10, 5, used=True)
        row["usage"]["total_tokens"] = 99
        report = compaction.summary_accounting([row, "not-an-object"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["problems"]["invalid_records"], 1)
        self.assertEqual(report["problems"]["inconsistent_total_usage"], 1)
        self.assertEqual(report["summary"]["inconsistent_total_calls"], 1)
        self.assertEqual(report["summary"]["known_tokens"]["total"], 15)

    def test_accepts_mapping_with_calls_or_upstream_and_flat_usage(self):
        payload = {"calls": [
            {"stage": "summary", "input_tokens": 12, "output_tokens": 3, "used": True},
        ]}
        report = compaction.summary_accounting(payload)
        self.assertTrue(report["complete"])
        self.assertEqual(report["summary"]["tokens"], {
            "input": 12, "output": 3, "total": 15,
        })
        with self.assertRaises(ValueError):
            compaction.summary_accounting({"calls": "bad"})


class CommandLineTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = compaction.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_audit_cli_exit_codes_and_redaction(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.json"
            config = valid_config()
            config["compaction"]["future_secret"] = "DO-NOT-PRINT"
            good.write_text(json.dumps(config))
            code, out, err = self.run_cli(["audit", str(good)])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["ok"])
            self.assertNotIn("DO-NOT-PRINT", out)

            bad = root / "bad.json"
            config = valid_config()
            del config["providers"]["local-gateway"]["models"]["auto"]["limit"]
            bad.write_text(json.dumps(config))
            code, out, _ = self.run_cli(["audit", str(bad)])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])

            malformed = root / "malformed.json"
            malformed.write_text("{")
            code, _, err = self.run_cli(["audit", str(malformed)])
            self.assertEqual(code, 2)
            self.assertIn("compaction:", err)

    def test_migrate_and_accounting_cli_reports(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            defaults = root / "defaults.json"
            defaults.write_text(json.dumps(valid_config()))
            existing = root / "existing.json"
            existing.write_text(json.dumps({
                "compaction": {
                    "auto": True, "buffer": "20%",
                    "tail_turns": 3, "prune": True,
                }
            }))
            code, out, _ = self.run_cli([
                "migrate", "--defaults", str(defaults), "--existing", str(existing),
            ])
            self.assertEqual(code, 1)
            report = json.loads(out)
            self.assertFalse(report["ok"])
            self.assertEqual(report["retained_budget"]["buffer"], "20%")
            self.assertEqual(report["retained_budget"]["legacy_keys"], [
                "tail_turns", "prune",
            ])

            calls = root / "calls.jsonl"
            calls.write_text("\n".join(json.dumps(row) for row in (
                {"stage": "summary", "prompt_tokens": 10, "completion_tokens": 2,
                 "total_tokens": 12, "used": True},
                {"stage": "summary", "prompt_tokens": 20, "completion_tokens": 3,
                 "total_tokens": 23, "unused": True, "background": True},
            )) + "\n")
            code, out, err = self.run_cli(["accounting", str(calls)])
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertEqual(report["summary"]["abandoned"]["tokens"]["total"], 23)

            incomplete = root / "incomplete.json"
            incomplete.write_text(json.dumps([
                {"stage": "summary", "usage": None, "unused": True}
            ]))
            code, out, _ = self.run_cli(["accounting", str(incomplete)])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["complete"])


class ProbeHelperTests(unittest.TestCase):
    def test_direct_probe_imports_sibling_context_session(self):
        script = GATEWAY / "opencode/test_compaction_integration.py"
        self.assertEqual(
            Path(probe.text.__globals__["__file__"]).resolve(),
            GATEWAY / "opencode/test_context_session.py",
        )
        direct = """
import importlib.util
import json
from pathlib import Path
import sys

script = Path(sys.argv[1])
# Direct script execution adds GATEWAY ahead of this directory, so the
# gateway/test_context_session.py unit test shadows the sibling helper.
sys.path[:0] = [str(script.parent.parent), str(script.parent)]
spec = importlib.util.spec_from_file_location("direct_compaction_probe", script)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
turn = module.turn_result([
    {"type": "text", "part": {"text": "done"}, "sessionID": "ses_fixture"},
    {"type": "step_finish", "part": {"tokens": {"input": 7, "output": 2}}},
], 0, 1.5)
print(json.dumps({
    "helper_file": module.text.__globals__.get("__file__"),
    "text": module.text({"content": [{"type": "text", "text": "ok"}]}),
    "sessions": turn["sessions"],
    "turn_text": turn["text"],
    "usage": turn["usage"],
    "exit": turn["exit"],
}))
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", direct, str(script)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(
            Path(report["helper_file"]).resolve(),
            GATEWAY / "opencode/test_context_session.py",
        )
        self.assertEqual(report["text"], "ok")
        self.assertEqual(report["sessions"], ["ses_fixture"])
        self.assertEqual(report["turn_text"], "done")
        self.assertEqual(report["usage"], [{"input": 7, "output": 2}])
        self.assertEqual(report["exit"], 0)

    def test_migration_probe_accepts_existing_opencode_config_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "home/.config/opencode").mkdir(parents=True)
            report = probe.migration_probe(root)
        self.assertEqual(report["exit"], 0)
        self.assertTrue(report["conflict_stdout"])
        self.assertTrue(report["conflict_path"])
        self.assertEqual(report["audit"]["retained_budget"]["buffer"], "20%")
        self.assertEqual(report["audit"]["retained_budget"]["keep_tokens"], 12000)
        self.assertEqual(report["audit"]["retained_budget"]["tail_turns"], 4)
        self.assertIs(report["audit"]["retained_budget"]["prune"], False)
        self.assertEqual(
            [conflict["path"] for conflict in report["pure_migration"]["conflicts"]],
            [
                "compaction.buffer",
                "providers.local-gateway.models.auto.limit.context",
            ],
        )

    def test_generated_and_degraded_configs_report_expected_gaps(self):
        client = probe.generated_client("http://127.0.0.1:1/v1", "fixture-key")
        report = compaction.audit(client)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["compaction"]["buffer"], probe.BUFFER)
        self.assertEqual(report["models"]["auto"]["effective_trigger"], probe.TRIGGER)
        self.assertLess(report["models"]["auto"]["effective_trigger"],
                        report["models"]["auto"]["fit_ceiling"])
        self.assertLess(probe.THRESHOLD_USAGE, probe.FIT_CEILING)
        self.assertGreater(probe.THRESHOLD_USAGE, probe.TRIGGER)

        missing = compaction.audit(probe.missing_limit_config(client))
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["problems"], [
            "models.auto.missing_limit", "models.fixture.missing_limit",
            "models.work.missing_limit",
        ])
        for alias in ("auto", "fixture", "work"):
            with self.subTest(alias=alias):
                self.assertIsNone(missing["models"][alias]["effective_trigger"])

        missing_context = compaction.audit(probe.missing_context_limit_config(client))
        self.assertFalse(missing_context["ok"])
        self.assertEqual(missing_context["problems"], [
            "models.auto.missing_context_limit",
            "models.fixture.missing_context_limit",
            "models.work.missing_context_limit",
        ])
        for alias in ("auto", "fixture", "work"):
            with self.subTest(alias=alias, field="context"):
                model = missing_context["models"][alias]
                self.assertIsNone(model["configured_limit"]["context"])
                self.assertEqual(model["configured_limit"]["input"], probe.INPUT)
                self.assertEqual(model["configured_limit"]["output"], probe.OUTPUT)
                self.assertIsNone(model["effective_trigger"])
        self.assertEqual(compaction.audit(client), report)

        legacy = probe.legacy_behavior_config(client)
        report = compaction.audit(legacy)
        self.assertTrue(report["ok"])
        self.assertEqual(report["retained_budget"]["tail_turns"], 4)
        self.assertIs(report["retained_budget"]["prune"], True)

    def test_summary_builder_and_recovery_parser_survive_handoff(self):
        values = probe.task_values("fixture-nonce")
        prompt = probe.checkpoint_prompt("fixture-nonce")
        raw, handoff = probe.inspect_request(
            [{"role": "user", "content": prompt}], values
        )
        self.assertEqual(raw, {field: True for field in probe.FIELDS})
        self.assertEqual(handoff, {field: False for field in probe.FIELDS})

        marker = "HANDOFF-test-1"
        summary = probe.build_summary(values, raw, marker)
        self.assertIn("## Objective", summary)
        self.assertIn("### Active", summary)
        for role in ("user", "assistant", "system"):
            with self.subTest(role=role):
                recovered = probe.recovery_answer(
                    [{"role": role, "content": [{"type": "text", "text": summary}]},
                     {"role": "user", "content": probe.resume_prompt("fixture-nonce")}],
                    values, [marker],
                )
                self.assertEqual(recovered["scope"], "handoff")
                self.assertEqual(recovered["fields"], {field: True for field in probe.FIELDS})
                self.assertEqual(recovered["handoff"], {field: True for field in probe.FIELDS})
                self.assertEqual(recovered["recovered"], values)

    def test_summary_omission_is_detected_as_missing_field(self):
        values = probe.task_values("fixture-nonce")
        observed = {field: True for field in probe.FIELDS}
        observed["constraints"] = False
        marker = "HANDOFF-test-2"
        summary = probe.build_summary(values, observed, marker)
        recovered = probe.recovery_answer(
            [{"role": "user", "content": summary}], values, [marker]
        )
        self.assertEqual(recovered["handoff"]["constraints"], False)
        self.assertEqual(recovered["fields"]["constraints"], False)
        self.assertNotIn("constraints", recovered["recovered"])

    def test_summary_request_detection_is_specific(self):
        for prompt in (
            "Provide a detailed prompt for continuing our conversation.",
            "Summarize the conversation so far.",
            "Create a continuation summary.",
            "Compact the session context now.",
        ):
            self.assertTrue(probe.is_summary_request([
                {"role": "user", "content": prompt},
            ]), prompt)
        for messages in (
            [{"role": "user", "content": probe.checkpoint_prompt("n")}],
            [{"role": "user", "content": probe.resume_prompt("n")}],
            [{"role": "system", "content": "Fixture system"}, {
                "role": "user", "content": probe.settle_prompt("n"),
            }],
        ):
            self.assertFalse(probe.is_summary_request(messages))

    def test_replayed_marker_without_task_fields_does_not_recover_state(self):
        values = probe.task_values("fixture-nonce")
        marker = "HANDOFF-test-3"
        summary = probe.build_summary(values, {}, marker)
        recovered = probe.recovery_answer([
            {"role": "user", "content": summary},
            {"role": "user", "content": probe.resume_prompt("fixture-nonce")},
        ], values, [marker])
        self.assertEqual(recovered["fields"], dict.fromkeys(probe.FIELDS, False))
        self.assertEqual(recovered["recovered"], {})

    def test_length_rejection_summary_cannot_recover_fields_only_seen_before_400(self):
        nonce = "fixture-nonce"
        values = probe.task_values(nonce)
        checkpoint = ("user", probe.checkpoint_prompt(nonce))
        resume = ("user", probe.resume_prompt(nonce))
        rejected_input = [
            checkpoint,
            ("assistant", probe.CHECKPOINT_ACK),
            ("user", probe.settle_prompt(nonce)),
            ("assistant", probe.PAUSE_ACK),
            resume,
        ]
        rejected_evidence = probe.request_evidence(rejected_input, values)
        self.assertEqual(rejected_evidence, {
            "input_fields": dict.fromkeys(probe.FIELDS, True),
            "checkpoint_prompt_roles": ["user"],
        })

        instruction = ("user", "Provide a detailed prompt for continuing our conversation.")
        marker = "HANDOFF-test-4"
        for retained in (False, True):
            with self.subTest(checkpoint_retained=retained):
                summary_input = ([checkpoint] if retained else []) + [resume, instruction]
                fields = dict.fromkeys(probe.FIELDS, retained)
                evidence = probe.request_evidence(summary_input, values)
                self.assertEqual(evidence, {
                    "input_fields": fields,
                    "checkpoint_prompt_roles": ["user"] if retained else [],
                })
                summary = probe.build_summary(values, evidence["input_fields"], marker)
                retry_input = [("user", summary), resume]
                self.assertIn(marker, summary)
                self.assertEqual(probe.request_evidence(retry_input, values), {
                    "input_fields": fields,
                    "checkpoint_prompt_roles": [],
                })
                recovered = probe.recovery_answer([
                    {"role": role, "content": body} for role, body in retry_input
                ], values, [marker])
                self.assertEqual(recovered["fields"], fields)
                self.assertEqual(recovered["recovered"], values if retained else {})

    def test_guarded_recovery_uses_durable_checkpoint_on_wire_without_faking(self):
        values = probe.task_values("fixture-nonce")
        checkpoint = {field: values[field] for field in probe.FIELDS}
        missing = dict.fromkeys(probe.FIELDS, False)
        raw_retry = probe.request_evidence([
            ("user", "Provide a detailed prompt for continuing our conversation."),
            ("user", probe.resume_prompt("fixture-nonce")),
        ], values)
        self.assertEqual(raw_retry["input_fields"], missing)
        decision = compaction.continuity_decision(
            checkpoint, raw_retry["input_fields"]
        )
        self.assertEqual(decision["action"], "recover")
        prompt = decision["recovery_prompt"]
        recovery_evidence = probe.request_evidence([("user", prompt)], values)
        self.assertEqual(
            recovery_evidence["input_fields"],
            dict.fromkeys(probe.FIELDS, True),
        )
        recovered = probe.recovery_answer(
            [{"role": "user", "content": prompt}], values
        )
        self.assertEqual(recovered["recovered"], values)
        self.assertEqual(recovered["fields"], dict.fromkeys(probe.FIELDS, True))
        self.assertEqual(
            compaction.continuity_decision(
                checkpoint, recovery_evidence["input_fields"]
            )["action"],
            "continue",
        )

        stopped = compaction.continuity_decision(None, raw_retry["input_fields"])
        self.assertEqual(stopped["action"], "stop")
        self.assertFalse(stopped["safe_to_continue"])
        self.assertIsNone(stopped["recovery_prompt"])

    def test_guard_continuity_sends_recovery_only_when_request_exposes_fields(self):
        values = probe.task_values("fixture-nonce")
        checkpoint = {field: values[field] for field in probe.FIELDS}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkpoint_path = root / "checkpoint.json"
            probe.write_durable_checkpoint(checkpoint_path, values)
            missing = dict.fromkeys(probe.FIELDS, False)
            present = dict.fromkeys(probe.FIELDS, True)

            state = probe.FixtureState("fixture-token")
            state.calls = [{
                "index": 3, "stage": "resume", "status": 200,
                "input_fields": missing,
            }]
            sent = []

            def recovering_runner(binary, opts, session, prompt):
                sent.append(prompt)
                state.calls.append({
                    "index": 4, "stage": "recovery", "status": 200,
                    "input_fields": dict.fromkeys(probe.FIELDS, True),
                })
                answer = probe.recovery_answer([
                    {"role": "user", "content": prompt},
                ], values)
                return {
                    "exit": 0, "errors": 0, "sessions": ["ses_fixture"],
                    "usage": [], "text": json.dumps(answer),
                }

            result = probe.guard_continuity(
                None, {}, ["--session", "ses_fixture"], state, checkpoint_path,
                runner=recovering_runner,
                resume_answer={"recovered_matches": False},
            )
            self.assertEqual(result["action"], "recovered")
            self.assertTrue(result["recovered"])
            self.assertTrue(result["safe_to_continue"])
            self.assertTrue(result["sent_recovery_turn"])
            self.assertEqual(result["recovery_request_fields"], present)
            self.assertTrue(result["recovery_answer"]["recovered_matches"])
            self.assertEqual(len(sent), 1)
            self.assertIn(checkpoint["constraints"], sent[0])

            # A claimed recovery answer is rejected if the request lacked fields.
            state_bad = probe.FixtureState("fixture-token")
            state_bad.calls = [{
                "index": 3, "stage": "resume", "status": 200,
                "input_fields": missing,
            }]

            def lying_runner(binary, opts, session, prompt):
                state_bad.calls.append({
                    "index": 4, "stage": "recovery", "status": 200,
                    "input_fields": missing,
                })
                return {
                    "exit": 0, "errors": 0, "sessions": ["ses_fixture"],
                    "usage": [],
                    "text": json.dumps({
                        "scope": "handoff",
                        "fields": present,
                        "recovered": values,
                    }),
                }

            rejected = probe.guard_continuity(
                None, {}, ["--session", "ses_fixture"], state_bad,
                checkpoint_path, runner=lying_runner,
                resume_answer={"recovered_matches": False},
            )
            self.assertEqual(rejected["action"], "stop")
            self.assertTrue(rejected["safe_stop"])
            self.assertFalse(rejected["recovered"])
            self.assertFalse(rejected["safe_to_continue"])

            # Missing durable checkpoint stops before invoking the runner.
            calls = []

            def forbidden_runner(*args):
                calls.append(args)
                raise AssertionError("runner must not be called for safe stop")

            stopped = probe.guard_continuity(
                None, {}, ["--session", "ses_fixture"], state,
                root / "missing-checkpoint.json", runner=forbidden_runner,
                resume_answer={"recovered_matches": False},
            )
            self.assertEqual(stopped["action"], "stop")
            self.assertTrue(stopped["safe_stop"])
            self.assertFalse(stopped["sent_recovery_turn"])
            self.assertEqual(calls, [])

    def test_raw_native_strict_recovered_and_safe_stop_case_checks(self):
        present = dict.fromkeys(probe.FIELDS, True)
        missing = dict.fromkeys(probe.FIELDS, False)
        rejected = {"stage": "resume-rejected", "status": 400, "index": 3,
                    "input_fields": present}
        summary = {"stage": "summary", "status": 200, "index": 4,
                   "input_fields": missing}
        resumed = {"stage": "resume", "status": 200, "index": 5,
                   "input_fields": missing}
        clean_turns = [{"exit": 0, "errors": 0} for _ in range(3)]
        raw = {
            "turns": clean_turns,
            "answer": {"fields": missing, "recovered_matches": False},
            "calls": [rejected, summary, resumed],
            "accounting": {"complete": True},
        }
        self.assertTrue(probe.raw_length_rejection_passed(raw))
        self.assertFalse(probe.raw_length_rejection_passed(dict(
            raw, calls=[rejected, dict(summary, input_fields=present), resumed],
        )))
        self.assertFalse(probe.raw_length_rejection_passed(dict(
            raw, answer={"fields": present, "recovered_matches": True},
        )))

        recovery = {"stage": "recovery", "status": 200, "index": 6,
                    "input_fields": present}
        strict = {
            "turns": [{"exit": 0, "errors": 0} for _ in range(4)],
            "answer": {"fields": missing, "recovered_matches": False},
            "calls": [rejected, summary, resumed, recovery],
            "accounting": {"complete": True},
            "guard": {
                "decision": {"action": "recover", "missing": list(probe.FIELDS)},
                "action": "recovered",
                "recovered": True,
                "safe_to_continue": True,
                "recovery_request_fields": present,
                "recovery_answer": {
                    "fields": present, "recovered_matches": True,
                },
            },
        }
        self.assertTrue(probe.guarded_recovery_passed(strict))
        self.assertFalse(probe.guarded_recovery_passed(dict(
            strict, answer={"fields": present, "recovered_matches": True},
        )))
        self.assertFalse(probe.guarded_recovery_passed(dict(
            strict, guard=dict(strict["guard"], action="stop"),
        )))
        self.assertFalse(probe.guarded_recovery_passed(dict(
            strict, guard=dict(strict["guard"], safe_to_continue=False),
        )))
        self.assertFalse(probe.guarded_recovery_passed(dict(
            strict, guard=dict(
                strict["guard"], recovery_request_fields=missing,
            ),
        )))

        safe_stop = {
            "turns": clean_turns,
            "answer": {"fields": missing, "recovered_matches": False},
            "calls": [rejected, summary, resumed],
            "accounting": {"complete": True},
            "guard": {
                "decision": {"action": "stop"},
                "action": "stop",
                "safe_stop": True,
                "safe_to_continue": False,
                "sent_recovery_turn": False,
            },
        }
        self.assertTrue(probe.guarded_safe_stop_passed(safe_stop))
        self.assertFalse(probe.guarded_safe_stop_passed(dict(
            safe_stop, guard=dict(
                safe_stop["guard"], sent_recovery_turn=True,
            ),
        )))
        self.assertFalse(probe.guarded_safe_stop_passed(dict(
            safe_stop, calls=[rejected, summary, resumed, recovery],
        )))

    def test_missing_context_limit_case_checks_audit_without_guessing(self):
        client = probe.generated_client("http://127.0.0.1:1/v1", "fixture-key")
        audit = compaction.audit(probe.missing_context_limit_config(client))
        case = {
            "config_audit": audit,
            "turns": [{"exit": 0, "errors": 0}],
            "answer": {
                "recovered_matches": True,
                "fields": dict.fromkeys(probe.FIELDS, True),
            },
            "accounting": {"complete": True},
        }
        self.assertTrue(probe.missing_context_limit_passed(case))
        self.assertFalse(probe.missing_context_limit_passed(dict(
            case, config_audit=dict(audit, ok=True),
        )))
        guessed = copy.deepcopy(audit)
        guessed["models"]["auto"]["effective_trigger"] = 123
        self.assertFalse(probe.missing_context_limit_passed(dict(
            case, config_audit=guessed,
        )))
        self.assertFalse(probe.missing_context_limit_passed(dict(
            case, accounting={"complete": False},
        )))

    def test_length_rejection_requires_rejection_then_full_recovery(self):
        fields = dict.fromkeys(probe.FIELDS, True)
        rejected = {"stage": "resume-rejected", "status": 400, "index": 3,
                    "input_fields": fields}
        resumed = {"stage": "resume", "status": 200, "index": 5}
        complete = {
            "turns": [{"exit": 0, "errors": 0}],
            "answer": {"fields": fields, "recovered_matches": True},
            "calls": [rejected, resumed],
            "accounting": {"complete": True},
        }
        self.assertTrue(probe.length_rejection_passed(complete))
        self.assertFalse(probe.length_rejection_passed(dict(complete, calls=[resumed])))
        self.assertFalse(probe.length_rejection_passed(dict(complete, calls=[rejected])))
        self.assertFalse(probe.length_rejection_passed(dict(
            complete, calls=[dict(resumed, index=2), rejected],
        )))
        self.assertFalse(probe.length_rejection_passed(dict(
            complete, calls=[dict(rejected, input_fields=dict(fields, constraints=False)), resumed],
        )))
        self.assertFalse(probe.length_rejection_passed(dict(
            complete, answer={"fields": dict(fields, constraints=False), "recovered_matches": False},
        )))

    def test_summary_marker_reuse_reports_roles_but_not_request_text(self):
        state = probe.FixtureState("fixture-token")
        marker = "HANDOFF-test-1"
        state.calls = [
            {"stage": "summary", "summary_marker": marker, "_message_texts": []},
            {"stage": "continuation", "_message_texts": [("user", "HANDOFF-test-10")]},
            {"stage": "resume", "_message_texts": [("assistant", f"Summary: {marker}")]},
        ]
        probe.annotate_summary_usage(state)
        summary, continuation, resume = probe.public_calls(state)
        self.assertTrue(summary["used"])
        self.assertFalse(summary["unused"])
        self.assertEqual(continuation["replayed_summary_markers"], {})
        self.assertEqual(resume["replayed_summary_markers"], {marker: ["assistant"]})
        self.assertNotIn("_message_texts", resume)

    def test_recovery_answer_keeps_raw_scope_without_handoff(self):
        values = probe.task_values("fixture-nonce")
        answer = probe.recovery_answer([
            {"role": "user", "content": probe.checkpoint_prompt("fixture-nonce")},
            {"role": "user", "content": probe.resume_prompt("fixture-nonce")},
        ], values)
        self.assertEqual(answer["scope"], "raw")
        self.assertEqual(answer["handoff"], {field: False for field in probe.FIELDS})
        self.assertEqual(answer["fields"], {field: True for field in probe.FIELDS})


class TuiProbeCheckTests(unittest.TestCase):
    def generated_audit(self):
        return compaction.audit(
            probe.generated_client("http://127.0.0.1:1/v1", "fixture-key")
        )

    def test_tui_automatic_case_requires_buffer_crossing_handoff_and_accounting(self):
        present = dict.fromkeys(probe.FIELDS, True)
        records = [
            {"stage": "checkpoint", "usage": probe.commit_tokens(200000, 16)},
            {"stage": "summary", "usage": probe.commit_tokens(14000, 700),
             "used": True, "unused": False},
            {"stage": "resume", "usage": probe.commit_tokens(24000, 80)},
        ]
        case = {
            "config_audit": self.generated_audit(),
            "interface": "tui",
            "checkpoint_marker_visible": True,
            "result_marker_visible": True,
            "summary_calls": 1,
            "used_summary_calls": 1,
            "abandoned_summary_calls": 0,
            "accounting": compaction.summary_accounting(records),
            "answer": {
                "scope": "handoff",
                "fields": present,
                "handoff": present,
                "raw": dict.fromkeys(probe.FIELDS, False),
                "recovered_matches": True,
            },
            "length_rejections": 0,
        }
        self.assertTrue(probe.tui_automatic_passed(case))
        wrong_buffer = copy.deepcopy(case["config_audit"])
        wrong_buffer["compaction"]["buffer"] = "20%"
        checks = (
            ("buffer", dict(case, config_audit=wrong_buffer)),
            ("marker", dict(case, result_marker_visible=False)),
            ("summary", dict(case, used_summary_calls=0)),
            ("scope", dict(case, answer=dict(case["answer"], scope="raw"))),
            ("field", dict(case, answer=dict(
                case["answer"],
                fields=dict(present, constraints=False),
                recovered_matches=False,
            ))),
            ("rejection", dict(case, length_rejections=1)),
            ("accounting", dict(
                case, accounting=dict(case["accounting"], complete=False),
            )),
        )
        for label, mutated in checks:
            with self.subTest(label=label):
                self.assertFalse(probe.tui_automatic_passed(mutated))

    def test_tui_abandoned_case_counts_unreused_summary_tokens(self):
        present = dict.fromkeys(probe.FIELDS, True)
        records = [
            {"stage": "checkpoint", "usage": probe.commit_tokens(200000, 16)},
            {"stage": "summary", "usage": probe.commit_tokens(14000, 700),
             "used": False, "unused": True},
        ]
        case = {
            "config_audit": self.generated_audit(),
            "interface": "tui",
            "checkpoint_marker_visible": True,
            "triggered_without_next_prompt": True,
            "summary_calls": 1,
            "used_summary_calls": 0,
            "abandoned_summary_calls": 1,
            "calls": [
                {"stage": "checkpoint", "status": 200, "input_fields": present},
                {"stage": "summary", "status": 200, "input_fields": present},
            ],
            "accounting": compaction.summary_accounting(records),
            "length_rejections": 0,
        }
        self.assertTrue(probe.tui_abandoned_summary_passed(case))
        missing_field_calls = copy.deepcopy(case["calls"])
        missing_field_calls[1]["input_fields"]["constraints"] = False
        checks = (
            ("used", dict(case, used_summary_calls=1)),
            ("abandoned", dict(case, abandoned_summary_calls=0)),
            ("background", dict(case, triggered_without_next_prompt=False)),
            ("summary_fields", dict(case, calls=missing_field_calls)),
            ("resume", dict(case, calls=case["calls"] + [
                {"stage": "resume", "status": 200, "input_fields": present},
            ])),
            ("accounting", dict(
                case, accounting=dict(case["accounting"], complete=False),
            )),
        )
        for label, mutated in checks:
            with self.subTest(label=label):
                self.assertFalse(probe.tui_abandoned_summary_passed(mutated))

    def test_unreplayed_summary_is_abandoned_with_known_fixture_tokens(self):
        state = probe.FixtureState("fixture-token")
        state.calls = [
            {
                "index": 1, "stage": "checkpoint", "status": 200,
                "usage": probe.commit_tokens(200000, 16),
                "summary_marker": None,
                "_message_texts": [("user", "checkpoint")],
            },
            {
                "index": 2, "stage": "summary", "status": 200,
                "usage": probe.commit_tokens(14000, 700),
                "summary_marker": "HANDOFF-fixture-2",
                "_message_texts": [("user", "Provide a detailed prompt.")],
            },
        ]
        probe.annotate_summary_usage(state)
        accounting = compaction.summary_accounting(probe.accounting_records(state))
        self.assertTrue(accounting["complete"])
        self.assertEqual(accounting["summary"]["calls"], 1)
        self.assertEqual(accounting["summary"]["used_calls"], 0)
        self.assertEqual(accounting["summary"]["abandoned_calls"], 1)
        self.assertEqual(accounting["summary"]["abandoned"]["tokens"], {
            "input": 14000, "output": 700, "total": 14700,
        })
        self.assertEqual(probe.tui_result_marker("n"), "TUI-RESULT-n")
        self.assertTrue(probe.is_prompt("  prompt\n", "prompt"))
        self.assertFalse(probe.is_prompt("title: prompt", "prompt"))

    def test_title_requests_are_not_task_continuations(self):
        title = [{
            "role": "system",
            "content": "Generate a short title for this conversation.",
        }]
        self.assertTrue(probe.is_title_request(title, []))
        self.assertTrue(probe.is_title_request([{
            "role": "system",
            "content": "Summarize the conversation and return a short title.",
        }], []))
        self.assertFalse(probe.is_title_request(title, [{"type": "function"}]))
        self.assertFalse(probe.is_title_request([
            {"role": "user", "content": probe.checkpoint_prompt("n")},
        ], []))


if __name__ == "__main__":
    unittest.main()
