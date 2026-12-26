"""Fixture-only job workflow tests using the real transport with mocked HTTPS."""
import contextlib
from hashlib import sha256
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ollama_cloud_generator as cloud
import ollama_cloud_job as job
from test_ollama_cloud_generator import KEY, VERIFIER, WRITER, Response


def reply(value):
    return Response(body=json.dumps({"message": {"content": json.dumps(value)}}).encode())


class JobTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.parent / "run"
        self.spec_path = self.parent / "spec.json"
        self.spec = {
            "task": "label", "prompt_version": "label-v1", "schema_version": "record-v2",
            "writer_model": WRITER, "verifier_model": VERIFIER,
            "writer_prompt": "Label the input.", "verifier_prompt": "Check the label independently.",
            "schema": {"label": "string", "scores": ["integer"]}, "attempts": 3, "seed": 241,
            "cases": [{"id": id_, "source": {"uri": "fixture:cases", "revision": "v1"},
                       "input": {"text": id_}} for id_ in ("one", "two", "three")],
        }
        self.record = {"label": "example", "scores": [1]}
        self.enterContext(patch.dict(os.environ, {"OLLAMA_API_KEY": KEY}, clear=True))
        self.enterContext(patch.object(cloud, "_lock_root", return_value=self.parent / "slots"))
        self.connect = self.enterContext(patch.object(http.client, "HTTPSConnection"))
        self.http = self.connect.return_value
        self.delay = self.enterContext(patch.object(job, "sleep"))

    def cli(self, command):
        args = [command, "--run-dir", str(self.root)]
        if command == "run":
            self.spec_path.write_bytes(job.encode(self.spec))
            args += ["--spec", str(self.spec_path)]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status = job.main(args)
        self.assertNotIn(KEY, err.getvalue())
        return status, err.getvalue()

    def read(self, name):
        return json.loads((self.root / name).read_bytes())

    def requests(self):
        return [json.loads(call.kwargs["body"]) for call in self.http.request.call_args_list]

    def test_retry_verify_quarantine_manifest_and_keyless_replay(self):
        limited = Response(429, KEY.encode())
        invalid = {"label": "example", "scores": [True]}
        self.http.getresponse.side_effect = [
            limited, Response(body=b"malformed"), reply(self.record),
            reply({"accepted": "true"}), reply({"accepted": True}),
            reply(invalid), reply(invalid), reply(invalid),
            reply(self.record), reply({"accepted": False}),
        ]
        with patch.object(limited, "read", wraps=limited.read) as read:
            self.assertEqual(self.cli("run"), (0, ""))
            read.assert_not_called()
        self.delay.assert_called_once_with(1)
        requests = self.requests()
        self.assertEqual([req["model"] for req in requests],
                         [WRITER] * 3 + [VERIFIER] * 2 + [WRITER] * 4 + [VERIFIER])
        for req in requests:
            self.assertNotIn("format", req)
            self.assertNotIn(KEY, json.dumps(req))
        verifier_prompt = requests[3]["messages"][0]["content"]
        self.assertIn('"candidate":{"label":"example","scores":[1]}', verifier_prompt)
        self.assertIn(self.spec["verifier_prompt"], verifier_prompt)
        self.assertNotIn(self.spec["writer_prompt"], verifier_prompt)
        self.assertNotIn("fixture:cases", verifier_prompt)
        state = self.read("case-00000000.json")
        self.assertEqual([a.get("error") for a in state["writer"]], ["rate_limit", "invalid_json", None])
        self.assertEqual(state["verifier"][0]["response"], {"accepted": "true"})
        self.assertEqual([req["options"]["seed"] for req in requests[:5]],
                         [a["seed"] for a in state["writer"] + state["verifier"]])
        self.assertEqual(self.read("accepted.jsonl"), {
            "id": "one", "source": self.spec["cases"][0]["source"], "record": self.record,
        })
        quarantine = [json.loads(row) for row in (self.root / "quarantine.jsonl").read_bytes().splitlines()]
        self.assertEqual([(row["id"], row["role"], row["reason"]) for row in quarantine],
                         [("two", "writer", "invalid_schema"), ("three", "verifier", "rejected")])
        manifest = self.read("manifest.json")
        self.assertEqual(manifest["counts"], {"total": 3, "accepted": 1, "quarantined": 2})
        for field in ("prompt_version", "schema_version", "writer_model", "verifier_model", "seed"):
            self.assertEqual(manifest[field], self.spec[field])
        snapshots = {name: (self.root / name).read_bytes() for name in manifest["sha256"]}
        self.assertEqual(set(snapshots), {"job.json", "accepted.jsonl", "quarantine.jsonl"} |
                         {f"case-{i:08d}.json" for i in range(3)})
        for name, data in snapshots.items():
            self.assertEqual(manifest["sha256"][name], sha256(data).hexdigest())
        self.connect.reset_mock()
        self.spec_path.unlink()
        for name in ("accepted.jsonl", "quarantine.jsonl"):
            (self.root / name).unlink()
        with patch.dict(os.environ, {}, clear=True), patch.object(cloud, "require_credential") as key:
            self.assertEqual(self.cli("replay"), (0, ""))
            key.assert_not_called()
        self.connect.assert_not_called()
        for name, data in snapshots.items():
            self.assertEqual((self.root / name).read_bytes(), data)
        self.assertEqual(self.read("manifest.json"), manifest)
        (self.root / "case-00000000.json").write_bytes(snapshots["case-00000000.json"] + b"\n")
        self.assertIn("Manifest does not match", self.cli("replay")[1])
        self.connect.assert_not_called()

    def test_interruption_resumes_without_rewriting_accepted_cases_or_writer_response(self):
        self.spec["cases"].pop()
        self.http.getresponse.side_effect = [reply(self.record), reply({"accepted": True}),
                                             reply(self.record), KeyboardInterrupt()]
        self.assertEqual(self.cli("run"), (1, "Error: interrupted; rerun to resume\n"))
        self.assertFalse((self.root / "manifest.json").exists())
        self.assertIn("Incomplete checkpoint", self.cli("replay")[1])
        first = (self.root / "case-00000000.json").read_bytes()
        state = self.read("case-00000001.json")
        self.assertEqual(state["verifier"][0]["error"], "interrupted")
        self.assertEqual(len(self.requests()), 4)
        self.http.getresponse.side_effect = [reply({"accepted": True})]
        self.assertEqual(self.cli("run"), (0, ""))
        self.assertEqual(self.cli("run"), (0, ""))
        self.assertEqual(len(self.requests()), 5)
        self.assertEqual(self.requests()[-1]["model"], VERIFIER)
        self.assertEqual((self.root / "case-00000000.json").read_bytes(), first)
        self.assertEqual([json.loads(x)["id"] for x in (self.root / "accepted.jsonl").read_text().splitlines()],
                         ["one", "two"])
        self.spec["seed"] += 1
        self.assertIn("specification changed", self.cli("run")[1])
        self.assertEqual(len(self.requests()), 5)

    def test_credential_never_persisted_and_missing_key_fails_before_work(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.cli("run"), (1, "Error: OLLAMA_API_KEY is required\n"))
        self.spec["cases"][0]["source"]["revision"] = KEY
        self.assertEqual(self.cli("run"), (1, "Error: Credential detected in job data\n"))
        self.assertFalse(self.root.exists())
        self.connect.assert_not_called()
        self.spec["cases"][0]["source"]["revision"] = "v1"
        self.spec["cases"] = self.spec["cases"][:1]
        self.spec["attempts"] = 2
        self.http.getresponse.side_effect = [OSError(KEY), reply({"label": KEY})]
        self.assertEqual(self.cli("run"), (0, ""))
        for path in self.root.iterdir():
            self.assertNotIn(KEY.encode(), path.read_bytes())
        self.assertEqual(self.read("quarantine.jsonl")["reason"], "unsafe_response")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as exc:
            job.main([KEY])
        self.assertEqual(exc.exception.code, 2)
        self.assertNotIn(KEY, err.getvalue())

    def test_same_directory_lock_and_missing_completed_checkpoint_never_call_cloud(self):
        self.spec["cases"] = self.spec["cases"][:1]
        with job.locked(self.root, create=True):
            self.assertIn("already in use", self.cli("run")[1])
        self.connect.assert_not_called()
        self.http.getresponse.side_effect = [reply(self.record), reply({"accepted": True})]
        self.assertEqual(self.cli("run"), (0, ""))
        (self.root / "case-00000000.json").unlink()
        self.connect.reset_mock()
        self.assertIn("Missing checkpoint", self.cli("run")[1])
        self.assertIn("Missing checkpoint", self.cli("replay")[1])
        self.connect.assert_not_called()

    def test_cli_entrypoint_replays_with_network_forbidden(self):
        self.spec["cases"] = self.spec["cases"][:1]
        self.http.getresponse.side_effect = [reply(self.record), reply({"accepted": True})]
        self.assertEqual(self.cli("run"), (0, ""))
        output = self.root / "accepted.jsonl"
        expected = output.read_bytes()
        output.unlink()
        entrypoint = """\
import runpy
import sys
from pathlib import Path

def deny_network(event, args):
    if event.startswith('socket.'):
        raise AssertionError('network is forbidden in this fixture')

sys.addaudithook(deny_network)
sys.argv.pop(0)
sys.path.insert(0, str(Path(sys.argv[0]).parent))
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = subprocess.run([sys.executable, "-B", "-c", entrypoint, job.__file__,
                                 "replay", "--run-dir", str(self.root)],
                                capture_output=True, text=True, env={}, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(output.read_bytes(), expected)

    def test_bad_task_schema_and_wrong_or_unpinned_models_fail_before_transport(self):
        for field, bad in (("schema", {"label": "unknown"}), ("attempts", 6),
                           ("writer_model", VERIFIER), ("verifier_model", "kimi-k3:latest"),
                           ("verifier_model", "kimi-k3")):
            with self.subTest(field=field, bad=bad), patch.dict(self.spec, {field: bad}):
                self.assertEqual(self.cli("run")[0], 1)
        self.assertFalse(self.root.exists())
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
