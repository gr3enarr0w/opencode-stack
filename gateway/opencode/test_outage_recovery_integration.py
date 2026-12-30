"""Authenticated loopback outage scenario for both GatewayClient surfaces."""
import hashlib
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gateway_stream as gs
from outage_recovery import OutageConflict, OutageRecovery
from test_gateway_stream import IDENTITY, ScriptedUpstream, default_script
from tooling_changes import affects_cli


class OutageRecoveryIntegration(unittest.TestCase):
    def test_scenario_is_selected(self):
        self.assertTrue(affects_cli("gateway/opencode/test_outage_recovery_integration.py"))

    def test_reopen_reconcile_and_explicit_resume(self):
        for surface in gs.CLIENT_SURFACES:
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as tmp:
                self.scenario(surface, Path(tmp))

    def scenario(self, surface, root):
        upstream = ScriptedUpstream(default_script).start()
        self.addCleanup(upstream.stop)
        adapter = gs.GatewayAdapter(gs.HttpUpstream(upstream.endpoint), identity=IDENTITY).start()
        self.addCleanup(adapter.stop)
        issued = adapter.issue("lead", surface)
        journal = root / "outage.sqlite"
        body = {"model": "auto", "messages": [{"role": "user", "content": "fixture"}]}
        history = root / "session.json"
        history.write_text(json.dumps(body["messages"]), encoding="utf-8")
        history_bytes = history.read_bytes()
        scratch = root / "scratch.txt"
        writes = []

        def client(recovery, credential=issued, **changes):
            return gs.GatewayClient(
                changes.get("endpoint", adapter.endpoint), credential.token,
                expected_identity=changes.get("identity", IDENTITY), surface=surface,
                recovery=recovery,
            )

        with OutageRecovery(journal, enabled=True) as recovery:
            session = client(recovery)
            recovery.prepare("unsent", client=session, body=body)
            recovery.prepare("stop-early", client=session, body=body)
            early = session.cancel("stop-early")
            self.assertEqual((early.state, early.work, early.attempts), ("cancelled", "unsent", 0))
            self.assertEqual(recovery.disconnect("unsent", "before_dispatch").work, "unsent")
            self.assertEqual(len(upstream.requests), 0)
            with self.assertRaises(gs.GatewayClientError):
                session.stream_chat(dict(body, stream=True, messages=[
                    {"role": "user", "content": "missing-done"},
                ]), request_id="partial")
            self.assertEqual(recovery.report("partial").work, "uncertain")
            for turn, applied in (("confirmed", True), ("unknown", False)):
                recovery.prepare(turn, client=session, body=body)
                action_id = turn + ":call_1"
                data = b"first tool edit"
                digest = hashlib.sha256(data).hexdigest()
                session.begin_tool_action(turn, action_id, digest=digest, kind="edit")
                if applied:
                    scratch.write_bytes(data)
                    writes.append(action_id)
                session.complete_tool_action(action_id, applied=applied, digest=digest)
                cut = recovery.disconnect(turn, "after_tool_action")
                self.assertEqual((cut.work, cut.acknowledgement),
                                 ("completed" if applied else "uncertain", "pending"))
            recovery.prepare("response", client=session, body=body)
            response, payload = session.resume("response")
            self.assertIn("choices", payload)
            self.assertEqual((response.work, response.acknowledgement), ("completed", "pending"))
            recovery.disconnect("response", "before_acknowledgement")
            for turn in ("revoked", "identity", "endpoint", "account", "provider", "grant"):
                recovery.prepare(turn, client=session, body=body)

        scratch.write_bytes(b"newer local edit")
        scratch_digest = hashlib.sha256(scratch.read_bytes()).digest()
        endpoint = adapter.endpoint
        adapter.stop()
        with OutageRecovery(journal, enabled=True) as recovery:
            offline = client(recovery, endpoint=endpoint)
            with self.assertRaises(ConnectionError):
                offline.reconcile("unsent")
            self.assertEqual(recovery.report("unsent").route_status, "unreachable")
            with patch.object(socket, "socket", side_effect=AssertionError("remote access disabled")):
                recovery.prepare("local", kind="local", target=scratch, content_digest="fixture")
                recovery.record_tool_action("local", "local:edit", digest="fixture", kind="local")
                recovery.disconnect("local", "after_tool_action")
                self.assertEqual(recovery.acknowledge("local").state, "completed")
        adapter.start()
        self.assertEqual(adapter.endpoint, endpoint)

        with OutageRecovery(journal, enabled=True) as recovery:
            session = client(recovery)
            self.assertEqual(session.reconcile("stop-early").state, "cancelled")
            sends = len(upstream.requests)
            self.assertEqual(sends, 2)
            with patch.object(session, "models", wraps=session.models) as discovery:
                self.assertEqual(session.reconcile("unknown").next_action, "reconcile")
                discovery.assert_called_once_with()
            for turn in ("unknown", "partial", "stop-early"):
                with self.assertRaises(OutageConflict):
                    session.resume(turn)
            with self.assertRaises(OutageConflict):
                session.acknowledge("unknown")
            for turn in ("confirmed", "response"):
                self.assertEqual(session.reconcile(turn).next_action, "acknowledge")
                self.assertEqual(session.acknowledge(turn).state, "completed")
            self.assertEqual(len(upstream.requests), sends)
            for turn, alternate, kwargs in (
                ("identity", client(recovery, identity="different"), {}),
                ("endpoint", client(recovery, endpoint=upstream.endpoint), {}),
                ("account", session, {"account": "different"}),
                ("provider", session, {"provider": "direct-paid"}),
                ("grant", client(recovery, adapter.issue("worker", surface)), {}),
            ):
                with self.assertRaises(PermissionError):
                    alternate.resume(turn, **kwargs)
                self.assertEqual(recovery.report(turn).route_status, "denied")
            self.assertEqual(len(upstream.requests), sends)
            self.assertEqual(session.reconcile("unsent").next_action, "resume")
            resumed, payload = session.resume("unsent")
            self.assertEqual((resumed.work, resumed.acknowledgement, resumed.attempts),
                             ("completed", "pending", 1))
            self.assertIn("choices", payload)
            session.acknowledge("unsent")
            with self.assertRaises(OutageConflict):
                session.resume("unsent")
            adapter.store.revoke(issued.id)
            with self.assertRaises(PermissionError):
                session.resume("revoked")
            self.assertEqual(recovery.report("revoked").route_status, "denied")
            self.assertEqual(len(upstream.requests), sends + 1)
            ledger = adapter.ledger.rows()
            self.assertEqual(len(ledger), sends + 1)
            self.assertEqual(len({row["attempt_id"] for row in ledger}), sends + 1)
            self.assertEqual(sum(row["status"] == "completed" for row in ledger), 2)
            self.assertEqual(writes, ["confirmed:call_1"])
            self.assertEqual(hashlib.sha256(scratch.read_bytes()).digest(), scratch_digest)
            self.assertEqual(history.read_bytes(), history_bytes)
