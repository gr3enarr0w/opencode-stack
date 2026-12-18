"""Offline regressions for the live classifier and UI diagnostics."""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from opencode import test_engram_form_integration as forms


class StrandsDiagnostics(unittest.TestCase):
    payload = {"model": "test-model", "questions": {"relation": {}}}

    def test_missing_service_and_model(self):
        for error, message in (
            (URLError("refused"), "service unavailable"),
            (HTTPError(forms.SYSTEM_ONE, 404, "missing", {}, None), "model test-model missing"),
            (HTTPError(forms.SYSTEM_ONE, 503, "busy", {}, None), "HTTP 503"),
        ):
            with self.subTest(error=error), patch.object(forms, "build_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaisesRegex(RuntimeError, message):
                    forms.live_answers(self.payload)

    def test_invalid_and_uncertain_decisions(self):
        for result in ({}, {"choice": "unrelated"}, {"choice": "contradiction", "abstain": True},
                       {"choice": "contradiction", "low_confidence": True}):
            with self.subTest(result=result), patch.object(forms, "build_opener") as opener:
                data = json.dumps({"answers": {"relation": result}}).encode()
                opener.return_value.open.return_value = io.BytesIO(data)
                with self.assertRaisesRegex(AssertionError, "Strands classifier"):
                    forms.live_answers(self.payload)

    def test_ui_timeout_names_the_missing_form(self):
        with self.assertRaisesRegex(AssertionError, "OpenCode form 'Resolve'"):
            forms.poll(lambda: None, seconds=0, stage="OpenCode form 'Resolve'")
