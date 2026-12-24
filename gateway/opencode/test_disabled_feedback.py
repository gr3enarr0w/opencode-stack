"""Regression for disabled consult policy avoiding the Claude SDK fallback."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import claude_sdk
import dispatch

EVENT = {"kind": "new_interaction", "question": "which format?", "evidence": "two formats"}
ITEM = {
    "id": "a1", "objective": "finish task", "reads": ["src.py"], "writes": ["out.py"],
    "depends_on": [], "decisions": ["seed decision"], "evidence": ["seed evidence"],
}


class DisabledConsultPolicyTests(unittest.TestCase):
    def test_disabled_consult_policy_does_not_call_sdk_after_account_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "home"
            private = home / ".config/rex/gateway-private"
            private.mkdir(parents=True)
            routes = private / "claude-routes.json"
            routes.write_text(json.dumps({"consult": ["auto"]}))
            routes.chmod(0o600)
            for alias in (None, "auto"):
                with self.subTest(alias=alias), \
                        patch.dict(os.environ, {"HOME": str(home)}), \
                        patch.object(dispatch, "_run",
                                     side_effect=dispatch.AccountRecoveryRequired("recovery")) as run, \
                        patch.object(claude_sdk, "consult") as consult, \
                        patch.object(claude_sdk, "request") as request:
                    with self.assertRaises(dispatch.AccountRecoveryRequired):
                        dispatch._consult(Path(folder), ITEM, dict(EVENT), "COMPLEX", alias)
                run.assert_called_once()
                consult.assert_not_called()
                request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
