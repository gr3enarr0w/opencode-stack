"""Offline regressions for the live context fixture's protocol and assertions."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from opencode import test_context_session as session


def message(role, content):
    return {"role": role, "content": content}


class ContextSessionTests(unittest.TestCase):
    def setUp(self):
        self.scenario = session.Scenario("test")
        self.history = [message("user", self.scenario.start), message("tool", self.scenario.limit)]

    def request(self, case, messages, tools=None):
        return self.scenario.response(case, {"messages": messages, "tools": tools}, "/fixture/profile.txt")

    def test_client_loads_proxy_profile_from_sibling_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            proxy = root / "proxy"
            proxy.mkdir()
            (proxy / "opencode.json").write_text(json.dumps({"providers": {"local-gateway": {
                "settings": {"baseURL": "http://192.0.2.1/v1", "apiKey": "unused"},
                "models": {"work": {"id": "work"}},
            }}}))
            endpoint = "http://127.0.0.1:12345/v1"
            opts = session.client(root / "compacted", endpoint, "fixture-key", "compacted", self.scenario)
            config = json.loads(Path(opts["env"]["OPENCODE_CONFIG"]).read_text())
            self.assertEqual(opts["stdin"], subprocess.DEVNULL)
            self.assertEqual(config["providers"]["local-gateway"]["settings"], {
                "baseURL": endpoint, "apiKey": "{env:OPENCODE_GATEWAY_KEY}", "includeUsage": True,
            })
            self.assertEqual(opts["env"]["OPENCODE_GATEWAY_KEY"], "fixture-key")
            self.assertNotIn(proxy, opts["cwd"].parents)

    def test_read_uses_native_schema_and_tool_result(self):
        read = {"function": {"name": "read", "parameters": {"properties": {"filePath": {}}}}}
        row, delta, finish = self.request("uncompacted", self.history[:1], [read])
        self.assertEqual((row["stage"], finish), ("read", "tool_calls"))
        self.assertEqual(delta["tool_calls"][0]["function"]["arguments"], '{"filePath": "/fixture/profile.txt"}')
        row, _, _ = self.request("uncompacted", self.history, [read])
        self.assertEqual(row["stage"], "read-result")
        self.assertTrue(row["raw_limit"])

    def test_summary_cannot_invent_a_missing_tool_constraint(self):
        summary_request = [*self.history[:1], message("user", session.CHECKPOINT),
                           message("user", "Provide a detailed prompt for continuing our conversation.")]
        row, delta, _ = self.request("compacted", summary_request)
        self.assertEqual(row["stage"], "summary")
        self.assertIn(self.scenario.order, delta["content"])
        self.assertNotIn(self.scenario.limit, delta["content"])

    def test_native_summary_uses_template_and_replays_as_user(self):
        summary_request = [*self.history, message("user", session.CHECKPOINT),
                           message("user", "Summarize this conversation.")]
        row, delta, finish = self.request("compacted", summary_request)
        self.assertEqual((row["stage"], finish), ("summary", "stop"))
        summary = delta["content"]
        self.assertTrue(summary.startswith("## Objective\n"))
        self.assertEqual([line for line in summary.splitlines() if line.startswith("#")], [
            "## Objective", "## Requirements", "## Decisions", "## Work State",
            "### Completed", "### Active", "### Blocked", "## Next Move",
            "## Relevant Files", "## Important Context",
        ])
        self.assertIn(f"## Objective\n{self.scenario.summary}\n", summary)
        self.assertIn(f"## Requirements\n- {self.scenario.order}\n- {self.scenario.limit}\n", summary)
        self.assertNotIn(self.scenario.padding, summary)

        resume = message("user", session.RESUME)
        for role in ("user", "assistant", "system"):
            with self.subTest(role=role):
                carried = message(role, [{"type": "text", "text": f"Conversation summary:\n\n{summary}"}])
                row, _, _ = self.request("compacted", [carried, resume])
                retained = role == "user"
                self.assertEqual(row["stage"], "resume")
                self.assertIs(row["handoff"], retained)
                self.assertEqual(row["retained"], {"order": retained, "limit": retained})
                self.assertFalse(any(row[key] for key in ("raw_order", "raw_limit", "raw_history")))

        misplaced = summary.replace(f"- {self.scenario.limit}\n", "") + f"\n- {self.scenario.limit}"
        row, _, _ = self.request("compacted", [message("user", misplaced), resume])
        self.assertTrue(row["handoff"])
        self.assertEqual(row["retained"], {"order": True, "limit": False})

    def fixture_run(self, case):
        calls = []

        def record(turn, messages, tools=None):
            row, delta, _ = self.request(case, messages, tools)
            calls.append(dict(row, turn=turn))
            return delta.get("content")

        read = {"function": {"name": "read", "parameters": {"properties": {"filePath": {}}}}}
        record("read", self.history[:1], [read])
        read_answer = record("read", self.history, [read])
        history = [*self.history, message("assistant", read_answer), message("user", session.CHECKPOINT)]
        ack = record("checkpoint", history, [read])
        history.append(message("assistant", ack))
        if case in ("compacted", "lost-constraint"):
            summary_prompt = message("user", "Summarize this conversation.")
            record("checkpoint", [*history, summary_prompt])
            summary = record("settle", [*history, message("user", session.SETTLE), summary_prompt])
            history = [message("user", f"Conversation summary:\n\n{summary}"),
                       message("user", "Continue from the summary.")]
        else:
            history.append(message("user", session.SETTLE))
        paused = record("settle", history, [read])
        history.append(message("assistant", paused))
        answer = record("resume", [*history, message("user", session.RESUME)], [read])

        def events(*items):
            return [dict(e, sessionID="ses_fixture") for e in items]

        resume_events = (events({"type": "error", "error": session.BUDGET_ERROR}) if answer is None
                         else events({"type": "text", "part": {"text": answer}}, step(100)))
        turns = [
            session.turn_result(events({"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}}), 0, 0),
            session.turn_result(events(step(session.CHECKPOINT_INPUT)), 0, 0),
            session.turn_result(events(step(100)), 0, 0),
            session.turn_result(resume_events, 0, 0),
        ]
        return calls, turns, history

    def test_matched_reports_require_resume_evidence(self):
        for case in session.CASES:
            with self.subTest(case=case):
                compact = case in ("compacted", "lost-constraint")
                calls, turns, history = self.fixture_run(case)
                row = calls[-1]
                report = session.evaluate(case, calls, turns)
                self.assertTrue(report["passed"], report["checks"])
                self.assertEqual(report["executable_success"], {"lost-constraint": False, "overflow": None}.get(case, True))
                self.assertFalse(session.evaluate(case, calls[:-1], turns)["passed"])
                self.assertFalse(session.evaluate(case, calls, [*turns[:-1], dict(turns[-1], sessions=["ses_other"])])["passed"])
                broken = dict(turns[-1], text="not JSON", fixture_budget_error=False)
                self.assertFalse(session.evaluate(case, calls, [*turns[:-1], broken])["passed"])
                no_usage = [turns[0], dict(turns[1], usage=[]), *turns[2:]]
                self.assertFalse(session.evaluate(case, calls, no_usage)["checks"]["checkpoint_usage"])
                if compact:
                    for raw in (message("user", self.scenario.order), message("tool", self.scenario.limit)):
                        leaked, _, _ = self.request(case, [*history, raw, message("user", session.RESUME)])
                        self.assertTrue(leaked["handoff"])
                        self.assertFalse(leaked["raw_history"])
                        checks = session.evaluate(case, [*calls[:-1], dict(leaked, turn="resume")], turns)["checks"]
                        self.assertTrue(checks["request_sequence"])
                        self.assertFalse(checks["retention"])
                    leaked, _, _ = self.request(case, [*history, message("user", self.scenario.padding),
                                                       message("user", session.RESUME)])
                    self.assertTrue(leaked["raw_history"])
                    checks = session.evaluate(case, [*calls[:-1], dict(leaked, turn="resume")], turns)["checks"]
                    self.assertTrue(checks["request_sequence"])
                    self.assertFalse(checks["retention"])
                else:
                    for key in ("raw_history", "raw_order", "raw_limit"):
                        incomplete = dict(row)
                        del incomplete[key]
                        self.assertFalse(session.evaluate(case, [*calls[:-1], incomplete], turns)["checks"]["retention"])

    def test_request_sequence_rejects_duplicate_model_calls(self):
        for case, stage in (("compacted", "background"), ("compacted", "summary"), ("overflow", "resume")):
            with self.subTest(case=case, stage=stage):
                calls, turns, _ = self.fixture_run(case)
                self.assertTrue(session.evaluate(case, calls, turns)["passed"])
                i = next(i for i, row in enumerate(calls) if row["stage"] == stage)
                duplicate = [*calls[:i], dict(calls[i]), *calls[i:]]
                report = session.evaluate(case, duplicate, turns)
                self.assertFalse(report["checks"]["request_sequence"])
                self.assertFalse(report["passed"])

    def test_summary_in_wrong_turn_does_not_prove_compaction(self):
        calls, turns, _ = self.fixture_run("compacted")
        calls[3] = dict(calls[3], turn="settle")
        checks = session.evaluate("compacted", calls, turns)["checks"]
        self.assertFalse(checks["request_sequence"])
        self.assertFalse(checks["compacted_before_resume"])

    def test_overflow_requires_explicit_budget_rejection(self):
        calls, turns, _ = self.fixture_run("overflow")
        for changes in ({"fixture_budget_error": False}, {"usage": [step(100)["part"]["tokens"]]}):
            with self.subTest(changes=changes):
                checks = session.evaluate("overflow", calls, [*turns[:-1], dict(turns[-1], **changes)])["checks"]
                self.assertTrue(checks["request_sequence"])
                self.assertFalse(checks["completion"])
        checks = session.evaluate("overflow", [*calls[:-1], dict(calls[-1], status=200)], turns)["checks"]
        self.assertTrue(checks["request_sequence"])
        self.assertFalse(checks["completion"])

    def test_comparison_uses_only_verified_matched_resumes(self):
        def case(name, size, passed=True):
            return {"case": name, "passed": passed, "upstream": [
                {"stage": "resume", "message_bytes": size, "tool_schema_bytes": 20},
            ]}

        baseline, candidate = case("uncompacted", 200), case("compacted", 80)
        comparison = session.compare_resume([baseline, candidate])
        self.assertEqual(comparison["compacted_minus_baseline_message_bytes"], -120)
        self.assertEqual(comparison["compacted_minus_baseline_tool_schema_bytes"], 0)
        self.assertIsNone(session.compare_resume([baseline, dict(candidate, passed=False)]))

    def test_previews_use_both_constraints_and_strict_types(self):
        self.assertTrue(session.executable_check('{"order":"insertion","limit":2}'))
        for answer in ('{"order":"insertion","limit":true}', '{"order":"sorted","limit":2}',
                       '{"order":"insertion","limit":1}', 'null', ''):
            with self.subTest(answer=answer):
                self.assertFalse(session.executable_check(answer))


class LiveContextSessionTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("OPENCODE_CONTEXT_TEST_BINARY"), "requires the local OpenCode/LiteLLM fixture")
    def test_real_binary(self):
        binary = Path(os.environ["OPENCODE_CONTEXT_TEST_BINARY"]).expanduser().absolute()
        report = session.experiment(binary)
        for case in report["cases"]:
            with self.subTest(case=case["case"]):
                self.assertTrue(case["passed"], case)


def step(input_tokens):
    return {"type": "step_finish", "part": {"tokens": {"input": input_tokens, "output": 10}}}


if __name__ == "__main__":
    unittest.main()
