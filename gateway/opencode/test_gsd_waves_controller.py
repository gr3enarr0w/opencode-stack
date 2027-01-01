"""Offline regressions for the GSD CLI scenario controller."""
import unittest
import io
import json
from unittest.mock import Mock, patch

from test_gsd_waves_integration import APPROVED_PROMPT, GSDWaveProvider, KEY, drive_orchestrator, pending_form


class FormControllerTest(unittest.TestCase):
    def test_drives_all_verdicts_and_waits_for_result(self):
        replies = []
        def api(path, data=None):
            if data is not None:
                replies.append((path, data))
                return None
            count = min(len(replies) + 1, 4)
            return [{"id": f"form_{i}"} for i in range(count)]
        finished = Mock(side_effect=lambda: len(replies) == 4)
        answered = drive_orchestrator(api, "/session", finished, sleep=lambda _: None)
        self.assertEqual(answered, {f"form_{i}" for i in range(4)})
        self.assertEqual([path for path, _ in replies],
                         [f"/session/form/form_{i}/reply" for i in range(4)])
        self.assertTrue(all(data == {"answer": {"verdict": "accepted"}}
                            for _, data in replies))

    def test_timeout_does_not_claim_completion(self):
        with self.assertRaisesRegex(AssertionError, "timed out"):
            drive_orchestrator(lambda _: [], "/session", lambda: False, timeout=0)

    def test_selects_later_form_after_first_is_answered(self):
        snapshot = [{"id": "form_first"}, {"id": "form_second"}]
        self.assertEqual(pending_form(lambda _: snapshot, "/session", {"form_first"}), "form_second")
        self.assertIsNone(pending_form(lambda _: snapshot, "/session", {"form_first", "form_second"}))


class ProviderControllerTest(unittest.TestCase):
    def provider(self, payload):
        raw = json.dumps(payload).encode()
        provider = object.__new__(GSDWaveProvider)
        provider.path = "/v1/chat/completions"
        provider.headers = {"Authorization": "Bearer " + KEY, "Content-Length": str(len(raw))}
        provider.rfile = io.BytesIO(raw)
        provider.answer = Mock()
        provider.tool = Mock()
        return provider

    def test_consumed_tool_result_is_observed_when_no_tools_remain(self):
        payload = {"model": "fixture-light", "tools": [], "messages": [
            {"role": "assistant", "tool_calls": [{"function": {"name": "execute_approved_phased_plan"}}]},
            {"role": "tool", "content": 'dispatch: {"denied": ["denied"]}'},
        ]}
        provider = self.provider(payload)
        with patch.object(GSDWaveProvider, "orchestrator_calls", 1), \
                patch.object(GSDWaveProvider, "orchestrator_result", ""):
            provider.do_POST()
            self.assertIn('"denied"', GSDWaveProvider.orchestrator_result)
        provider.answer.assert_called_once_with(payload, "Fixture orchestration complete 1")

    def test_earlier_tool_result_does_not_satisfy_restarted_turn(self):
        tool = "execute_approved_phased_plan"
        payload = {"model": "fixture-light", "tools": [{"function": {"name": tool}}], "messages": [
            {"role": "user", "content": APPROVED_PROMPT},
            {"role": "assistant", "tool_calls": [{"function": {"name": tool}}]},
            {"role": "tool", "content": "prior result"},
            {"role": "assistant", "content": "Fixture orchestration complete 1"},
            {"role": "user", "content": APPROVED_PROMPT},
        ]}
        provider = self.provider(payload)
        with patch.object(GSDWaveProvider, "orchestrator_calls", 1), \
                patch.object(GSDWaveProvider, "orchestrator_result", ""):
            provider.do_POST()
            self.assertEqual(GSDWaveProvider.orchestrator_calls, 2)
            self.assertEqual(GSDWaveProvider.orchestrator_result, "")
        provider.answer.assert_not_called()
        provider.tool.assert_called_once_with(payload, ["prior result"], tool, {})


if __name__ == "__main__":
    unittest.main()
