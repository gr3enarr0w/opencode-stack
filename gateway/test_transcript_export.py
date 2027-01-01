import io
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout

if __package__:
    from . import transcript_export as exporter
else:
    import transcript_export as exporter


TOKEN = secrets.token_hex(4)
FAKE_CREDENTIAL = "sk-proj-FAKE" + TOKEN + "000000000000000000000000000000"
USER_CODE = "fixture_user_code_" + TOKEN
FINAL_CODE = "fixture_final_code_" + TOKEN
TOOL_READ = "TOOL-READ-" + TOKEN
TOOL_WRITE = "TOOL-WRITE-" + TOKEN
CHILD_BRIEF = "CHILD-BRIEF-" + TOKEN
CHILD_REPLY = "CHILD-REPLY-" + TOKEN
CHILD_TOOL_READ = "CHILD-TOOL-READ-" + TOKEN
CHILD_CODE = "fixture_child_code_" + TOKEN


class SessionSelectorTests(unittest.TestCase):
    def test_non_store_sources_cannot_silently_ignore_session_selector(self):
        for source in ({"id": "other"}, [{"id": "other"}], io.StringIO('{}')):
            with self.subTest(source=type(source).__name__):
                with self.assertRaisesRegex(exporter.TranscriptExportError, "requires a local SQLite"):
                    exporter.load_transcript(source, session_id="expected")

        for editor in (False, True):
            with self.subTest(editor=editor), tempfile.TemporaryDirectory() as tmp:
                destination = Path(tmp) / "export.md"
                stderr = io.StringIO()
                with patch("sys.stdin", io.StringIO('{}')), redirect_stderr(stderr):
                    args = ["-", str(destination), "--session-id", "expected"]
                    if editor:
                        args.append("--editor")
                    self.assertEqual(exporter.main(args), 2)
                self.assertIn("requires a local SQLite", stderr.getvalue())
                self.assertFalse(destination.exists())


def fixture_transcript():
    return {
        "session": {"id": "ses_parent", "title": "Transcript export fixture"},
        "messages": [
            {
                "role": "user",
                "parts": [{
                    "type": "text",
                    "text": (
                        "Build " + CHILD_BRIEF + "\n\n"
                        "```python\nprint('" + USER_CODE + "')\n```\n\n"
                        "Fixture credential: " + FAKE_CREDENTIAL
                    ),
                }],
            },
            {
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": "fixture-input.txt"},
                        "output": (
                            TOOL_READ + "\ncredential=" + FAKE_CREDENTIAL
                            + "\n```sh\necho fixture-tool-code\n```\n"
                        ),
                    },
                }, {
                    "type": "tool",
                    "tool": "write",
                    "state": {
                        "status": "completed",
                        "input": {
                            "filePath": "exported-note.txt",
                            "content": TOOL_WRITE,
                        },
                        "output": "Wrote file",
                    },
                }],
            },
            {
                "role": "assistant",
                "parts": [{
                    "type": "text",
                    "text": (
                        "Parent summary\n\n```python\nprint('" + FINAL_CODE + "')\n```\n"
                        "Fixture credential: " + FAKE_CREDENTIAL
                    ),
                }],
            },
        ],
        "children": [{
            "session": {"id": "ses_child", "parentID": "ses_parent", "title": "Helper"},
            "messages": [{
                "role": "user",
                "parts": [{
                    "type": "text",
                    "text": "Child task " + CHILD_BRIEF,
                }],
            }, {
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": "fixture-child-input.txt"},
                        "output": (
                            CHILD_TOOL_READ + "\ncredential=" + FAKE_CREDENTIAL
                            + "\n```sh\necho fixture-child-tool-code\n```\n"
                        ),
                    },
                }, {
                    "type": "text",
                    "text": (
                        CHILD_REPLY + "\n\n```python\nprint('" + CHILD_CODE
                        + "')\n# credential=" + FAKE_CREDENTIAL + "\n```\n"
                    ),
                }],
            }],
        }],
    }


class RenderTests(unittest.TestCase):
    def test_markdown_preserves_code_tool_output_and_child_activity(self):
        rendered = exporter.render_markdown(fixture_transcript())
        for marker in (
            USER_CODE, FINAL_CODE, TOOL_READ, TOOL_WRITE, CHILD_BRIEF,
            CHILD_REPLY, CHILD_TOOL_READ, CHILD_CODE, FAKE_CREDENTIAL,
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, rendered)
        self.assertIn("```python", rendered)
        self.assertIn("print('" + USER_CODE + "')", rendered)
        self.assertIn("echo fixture-tool-code", rendered)
        self.assertIn("echo fixture-child-tool-code", rendered)
        self.assertIn("print('" + CHILD_CODE + "')", rendered)
        self.assertIn("ses_child", rendered)
        self.assertIn("Child Session", rendered)
        self.assertIn("credential=" + FAKE_CREDENTIAL, rendered)

    def test_old_info_parts_shape_and_nested_fence_survive(self):
        nested = {"type": "text", "text": "```js\nconsole.log('" + FINAL_CODE + "')\n```"}
        rendered = exporter.render_markdown({
            "info": {"id": "ses_old", "title": "Old shape"},
            "messages": [{
                "info": {"role": "assistant"},
                "parts": [nested, {
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "output": "```sh\necho " + TOOL_READ + "\n```",
                    },
                }],
            }],
        })
        self.assertIn("ses_old", rendered)
        self.assertIn(FINAL_CODE, rendered)
        self.assertIn(TOOL_READ, rendered)
        # The outer fence is longer than the inner triple backticks.
        self.assertIn("````", rendered)

    def test_arbitrary_tool_data_preserved_and_structured_text_narrowly_rendered(self):
        transcript = {
            "session": {"id": "ses_parts", "title": "Nested content fixture"},
            "messages": [{
                "role": "assistant",
                "parts": [
                    {
                        "type": "tool",
                        "tool": "report",
                        "state": {
                            "status": "completed",
                            "input": {
                                "type": "report",
                                "code": "REPORT-" + TOKEN,
                            },
                        },
                    },
                    {
                        "type": "tool",
                        "tool": "nested",
                        "state": {
                            "status": "completed",
                            "input": {"parts": [{
                                "type": "text",
                                "text": "PARTS-" + TOKEN,
                            }]},
                        },
                    },
                    {
                        "type": "tool",
                        "tool": "mixed",
                        "state": {
                            "status": "completed",
                            "input": [
                                {"type": "text", "text": "TEXT-" + TOKEN},
                                {"count": "COUNT-" + TOKEN},
                                {"type": "text", "metadata": "META-" + TOKEN},
                            ],
                        },
                    },
                    {
                        "type": "tool",
                        "tool": "fenced",
                        "state": {
                            "status": "completed",
                            "output": (
                                "```sh\necho FENCE-" + TOKEN + "\n"
                                "credential=" + FAKE_CREDENTIAL + "\n```"
                            ),
                        },
                    },
                    {
                        "type": "tool",
                        "tool": "unknown",
                        "state": {
                            "status": "completed",
                            "output": {
                                "type": "report",
                                "code": "UNKNOWN-" + TOKEN,
                                "credential": FAKE_CREDENTIAL,
                            },
                        },
                    },
                    {
                        "type": "tool",
                        "tool": "opaque",
                        "state": {
                            "status": "completed",
                            "output": [{"type": "report", "code": "LIST-" + TOKEN}],
                        },
                    },
                ],
            }],
        }
        rendered = exporter.render_markdown(transcript, sanitize=True)
        for marker in (
            "REPORT-" + TOKEN, "PARTS-" + TOKEN, "TEXT-" + TOKEN,
            "COUNT-" + TOKEN, "META-" + TOKEN, "FENCE-" + TOKEN, "UNKNOWN-" + TOKEN,
            "LIST-" + TOKEN,
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, rendered)
        self.assertIn('"type": "report"', rendered)
        self.assertIn('"count": "COUNT-' + TOKEN + '"', rendered)
        self.assertIn("```sh\necho FENCE-" + TOKEN, rendered)
        self.assertNotIn(FAKE_CREDENTIAL, rendered)
        self.assertIn(exporter.REDACTED, rendered)

    def test_json_output_is_valid_and_jsonl_input_is_accepted(self):
        rows = [
            {"role": "user", "content": "hello " + TOOL_READ},
            {"role": "assistant", "content": "reply"},
        ]
        data = exporter.parse_transcript(
            "\n".join(json.dumps(row) for row in rows)
        )
        self.assertEqual(data, rows)
        rendered = exporter.render(data, format="json")
        self.assertEqual(json.loads(rendered), rows)

    def test_raw_markdown_passthrough_keeps_content(self):
        raw = "# Notes\n\n```python\nprint('" + USER_CODE + "')\n```\n"
        self.assertEqual(exporter.render_markdown(raw), raw)
        self.assertIn(exporter.REDACTED, exporter.render_markdown(
            raw + "\ncredential=" + FAKE_CREDENTIAL, sanitize=True,
        ))


class SanitizationTests(unittest.TestCase):
    def test_sanitize_removes_credential_in_all_surfaces_but_keeps_details(self):
        original = exporter.render_markdown(fixture_transcript())
        sanitized = exporter.render_markdown(fixture_transcript(), sanitize=True)
        self.assertEqual(original.count(FAKE_CREDENTIAL), 5)
        self.assertNotIn(FAKE_CREDENTIAL, sanitized)
        self.assertNotIn("sk-proj-FAKE", sanitized)
        self.assertIn(exporter.REDACTED, sanitized)
        for marker in (
            USER_CODE, FINAL_CODE, TOOL_READ, TOOL_WRITE, CHILD_BRIEF,
            CHILD_REPLY, CHILD_TOOL_READ, CHILD_CODE, "echo fixture-tool-code",
            "echo fixture-child-tool-code",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, sanitized)
        self.assertEqual(sanitized.count("```"), original.count("```"))
        # The child code block keeps its fence while the credential value
        # inside the code block is replaced.
        self.assertIn("print('" + CHILD_CODE + "')", sanitized)
        self.assertIn("# credential=" + exporter.REDACTED, sanitized)

    def test_nested_child_sessions_keep_fenced_code_and_redact_credentials(self):
        transcript = {
            "session": {"id": "ses_root", "title": "Nested child fixture"},
            "messages": [{
                "role": "user",
                "parts": [{"type": "text", "text": "Root task " + CHILD_BRIEF}],
            }],
            "children": [{
                "session": {
                    "id": "ses_child", "parentID": "ses_root", "title": "Child",
                },
                "messages": [{
                    "role": "assistant",
                    "parts": [{
                        "type": "text",
                        "text": (
                            "Child reply " + CHILD_REPLY + "\n\n"
                            "```python\nprint('" + CHILD_CODE + "')\n"
                            "# credential=" + FAKE_CREDENTIAL + "\n```\n"
                        ),
                    }],
                }],
                "children": [{
                    "session": {
                        "id": "ses_grandchild",
                        "parentID": "ses_child",
                        "title": "Nested helper",
                    },
                    "messages": [{
                        "role": "assistant",
                        "parts": [{
                            "type": "tool",
                            "tool": "read",
                            "state": {
                                "status": "completed",
                                "output": (
                                    CHILD_TOOL_READ + "\ncredential="
                                    + FAKE_CREDENTIAL
                                    + "\n```sh\necho nested-tool-code\n```\n"
                                ),
                            },
                        }],
                    }],
                }],
            }],
        }
        rendered = exporter.render_markdown(transcript, sanitize=True)
        self.assertIn("ses_grandchild", rendered)
        self.assertIn("Nested helper", rendered)
        self.assertIn(CHILD_REPLY, rendered)
        self.assertIn("print('" + CHILD_CODE + "')", rendered)
        self.assertIn(CHILD_TOOL_READ, rendered)
        self.assertIn("echo nested-tool-code", rendered)
        self.assertIn("# credential=" + exporter.REDACTED, rendered)
        self.assertIn("credential=" + exporter.REDACTED, rendered)
        self.assertNotIn(FAKE_CREDENTIAL, rendered)
        self.assertIn("````", rendered)

    def test_redact_text_covers_common_credential_shapes(self):
        values = [
            FAKE_CREDENTIAL,
            "ghp_" + "a" * 20,
            "AKIA" + "B" * 16,
            "Bearer " + "tok" + "en" * 4,
            "password: fixture-password",
            "authorization: Basic dXNlcjpwYXNz",
        ]
        for value in values:
            with self.subTest(value=value[:20]):
                redacted = exporter.redact_text("before " + value + " after")
                self.assertIn("before ", redacted)
                self.assertIn(" after", redacted)
                self.assertNotIn(value, redacted)
        pem = "-----BEGIN PRIVATE KEY-----\nfixture-body\n-----END PRIVATE KEY-----"
        self.assertNotIn("fixture-body", exporter.redact_text(pem))

    def test_stack_gateway_credentials_are_redacted_by_name(self):
        gateway_key = "fixture-gateway-" + TOKEN
        orchestrator_key = "fixture-orchestrator-" + TOKEN
        output = (
            "```sh\nexport OPENCODE_GATEWAY_KEY=\"" + gateway_key + "\"\n"
            "OPENCODE_ORCHESTRATOR_KEY=" + orchestrator_key + "\n"
            "OPENCODE_GATEWAY_KEY_ID=fixture-id\n```\n"
        )
        cleaned = exporter.sanitize_data({
            "tool_output": output,
            "OPENCODE_GATEWAY_KEY": gateway_key,
            "OPENCODE_ORCHESTRATOR_KEY": orchestrator_key,
        })
        self.assertEqual(cleaned, {
            "tool_output": output.replace(gateway_key, exporter.REDACTED).replace(
                orchestrator_key, exporter.REDACTED,
            ),
            "OPENCODE_GATEWAY_KEY": exporter.REDACTED,
            "OPENCODE_ORCHESTRATOR_KEY": exporter.REDACTED,
        })

    def test_structured_sensitive_fields_redacted_without_dropping_structure(self):
        cleaned = exporter.sanitize_data({
            "apiKey": FAKE_CREDENTIAL,
            "authorization": "Bearer " + FAKE_CREDENTIAL,
            "messages": [{"text": "keep " + FINAL_CODE}],
            "token_count": 42,
        })
        self.assertEqual(cleaned["apiKey"], exporter.REDACTED)
        self.assertEqual(cleaned["authorization"], exporter.REDACTED)
        self.assertEqual(cleaned["token_count"], 42)
        self.assertIn(FINAL_CODE, cleaned["messages"][0]["text"])
        self.assertNotIn(FAKE_CREDENTIAL, json.dumps(cleaned))

    def test_rendered_json_and_nested_sensitive_values_are_redacted(self):
        plain = "fixture-plain-secret-" + TOKEN
        transcript = {
            "session": {"id": "ses_plain", "title": "Plain credential fixture"},
            "messages": [{
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"apiKey": {"nested": {"value": plain}}},
                        "output": '{"credential": "' + plain + '"}',
                    },
                }],
            }],
        }
        markdown = exporter.render_markdown(transcript, sanitize=True)
        self.assertNotIn(plain, markdown)
        self.assertIn(
            '{"credential": "' + exporter.REDACTED + '"}', markdown,
        )
        self.assertIn(exporter.REDACTED, markdown)
        self.assertIn('"value": "' + exporter.REDACTED + '"', markdown)

        rendered_json = exporter.render_json(transcript, sanitize=True)
        self.assertNotIn(plain, rendered_json)
        payload = json.loads(rendered_json)
        tool_input = payload["messages"][0]["parts"][0]["state"]["input"]
        self.assertEqual(
            tool_input["apiKey"], {"nested": {"value": exporter.REDACTED}},
        )
        self.assertIn(exporter.REDACTED, rendered_json)
        self.assertEqual(payload["session"]["id"], "ses_plain")

        quoted = {
            "role": "user",
            "content": (
                'credential="' + plain + '" and \'password\': \''
                + plain + "'"
            ),
        }
        cleaned = exporter.sanitize_data(quoted)
        self.assertNotIn(plain, cleaned["content"])
        self.assertIn('credential="' + exporter.REDACTED + '"', cleaned["content"])
        self.assertIn("'password': '" + exporter.REDACTED + "'", cleaned["content"])

        # Non-sensitive nested structures are still preserved.
        preserved = exporter.sanitize_data({"metadata": {"note": plain}})
        self.assertEqual(preserved, {"metadata": {"note": plain}})
        self.assertEqual(
            exporter.redact_text("authorization=" + plain + " keep"),
            "authorization=" + exporter.REDACTED + " keep",
        )
        self.assertEqual(
            exporter.redact_text("password=" + plain + " keep"),
            "password=" + exporter.REDACTED + " keep",
        )

    def test_nested_json_encoded_tool_arguments_redact_synthetic_api_key(self):
        nested = {"credential": "sensitive field " + FAKE_CREDENTIAL,
                  "description": "keep " + FAKE_CREDENTIAL + " tail"}
        encoded = json.dumps(nested)
        transcript = {
            "session": {"id": "ses_nested_json", "title": "Nested args fixture"},
            "messages": [{
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {
                            "command": json.dumps({"apiKey": "arbitrary-test-key-sealed"}),
                            "nested": {"arguments": encoded},
                        },
                    },
                }],
            }],
        }
        for rendered in (
            exporter.render_markdown(transcript, sanitize=True),
            exporter.render_json(transcript, sanitize=True),
        ):
            self.assertNotIn(FAKE_CREDENTIAL, rendered)
            self.assertIn(exporter.REDACTED, rendered)
            self.assertNotIn("arbitrary-test-key-sealed", rendered)
            self.assertIn("keep ", rendered)
            self.assertIn(" tail", rendered)
        cleaned = exporter.sanitize_data(transcript)
        self.assertEqual(
            json.loads(cleaned["messages"][0]["parts"][0]["state"]["input"]["command"]),
            {"apiKey": exporter.REDACTED},
        )
        self.assertEqual(
            json.loads(
                cleaned["messages"][0]["parts"][0]["state"]["input"]["nested"]["arguments"]
            ),
            {"credential": exporter.REDACTED,
             "description": "keep " + exporter.REDACTED + " tail"},
        )
        # The raw opt-in still preserves the original content verbatim.
        self.assertIn(
            FAKE_CREDENTIAL,
            exporter.render_json(transcript, sanitize=False),
        )


class LocalTranscriptPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def child_transcript(self, *, child_id="ses_local_child", parent_id="ses_parent"):
        child_output = "CHILD-TOOL-OUTPUT-" + TOKEN
        child_code = "print('" + CHILD_CODE + "')"
        return {
            "session": {
                "id": child_id,
                "parentID": parent_id,
                "title": "Explicit local child",
            },
            "messages": [{
                "role": "assistant",
                "parts": [
                    {
                        "type": "tool",
                        "tool": "read",
                        "state": {
                            "status": "completed",
                            "output": (
                                child_output + "\n"
                                "```sh\necho " + child_output + "\n```\n"
                                "credential=" + FAKE_CREDENTIAL
                            ),
                        },
                    },
                    {
                        "type": "text",
                        "text": (
                            CHILD_REPLY + "\n```python\n" + child_code
                            + "\n# credential=" + FAKE_CREDENTIAL + "\n```"
                        ),
                    },
                ],
            }],
        }

    def test_local_transcript_includes_explicit_child_tool_output_and_code(self):
        child = self.child_transcript()
        rendered = exporter.export_local_transcript(
            fixture_transcript(), child,
            parent_id="ses_parent", child_id="ses_local_child",
        )
        self.assertIn("CHILD-TOOL-OUTPUT-" + TOKEN, rendered)
        self.assertIn("echo CHILD-TOOL-OUTPUT-" + TOKEN, rendered)
        self.assertIn("print('" + CHILD_CODE + "')", rendered)
        self.assertIn("ses_local_child", rendered)
        self.assertIn("parent: ses_parent", rendered)
        self.assertNotIn(FAKE_CREDENTIAL, rendered)
        self.assertIn(exporter.REDACTED, rendered)
        self.assertIn("```", rendered)

    def test_local_transcript_binds_child_ids_and_rejects_mismatch(self):
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_local_transcript(
                fixture_transcript(), self.child_transcript(parent_id="ses_other"),
                parent_id="ses_parent", child_id="ses_local_child",
            )
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_local_transcript(
                fixture_transcript(), self.child_transcript(),
                parent_id="ses_other",
            )
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_local_transcript(
                fixture_transcript(), self.child_transcript(),
                parent_id="ses_parent", child_id="ses_other",
            )
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_local_transcript(
                fixture_transcript(), {"session": {"id": "ses_no_parent"}},
            )

    def test_incomplete_native_binding_refuses_output_and_preserves_fallback(self):
        parent = {"info": {"id": "ses_parent"}, "messages": [
            {"info": {"role": "user"}, "parts": [{"type": "text", "text": "parent"}]}
        ], "children": [self.child_transcript()]}
        destination = self.root / "existing.md"
        destination.write_text("sentinel")
        for messages in (None, [], [{"info": {"role": "assistant"}, "parts": []}]):
            child = {"info": {"id": "ses_local_child", "parentID": "ses_parent"}}
            if messages is not None:
                child["messages"] = messages
            with self.subTest(messages=messages), self.assertRaisesRegex(
                exporter.TranscriptExportError, "child transcript has no message content"
            ):
                exporter.export_local_transcript(parent, child, destination, force=True)
            self.assertEqual(destination.read_text(), "sentinel")
        # A nonempty native parts list can still contain only placeholders.
        # It must not replace the complete embedded child, even with force.
        placeholder = {"info": {"id": "ses_local_child", "parentID": "ses_parent"},
                       "messages": [{"parts": [{}]}]}
        with self.assertRaisesRegex(exporter.TranscriptExportError, "child transcript has no message content"):
            exporter.export_local_transcript(parent, placeholder, destination, force=True)
        self.assertEqual(destination.read_text(), "sentinel")
        lifecycle = {"info": {"id": "ses_local_child", "parentID": "ses_parent"},
                     "messages": [{"parts": [
                         {"type": "step-start", "id": "part_start"},
                         {"type": "step-finish", "reason": "stop"},
                     ]}]}
        with self.assertRaisesRegex(exporter.TranscriptExportError, "child transcript has no message content"):
            exporter.export_local_transcript(parent, lifecycle, destination, force=True)
        self.assertEqual(destination.read_text(), "sentinel")
        lifecycle["messages"] = [{"part": {"type": "step-start", "id": "part_start"}}]
        with self.assertRaisesRegex(exporter.TranscriptExportError, "child transcript has no message content"):
            exporter.export_local_transcript(parent, lifecycle, destination, force=True)
        self.assertEqual(destination.read_text(), "sentinel")
        fallback = exporter.export_local_transcript(parent)
        self.assertIn("CHILD-TOOL-OUTPUT-" + TOKEN, fallback)
        self.assertNotIn(FAKE_CREDENTIAL, fallback)

    def test_incomplete_native_parent_is_rejected_before_binding(self):
        parent = {"info": {"id": "ses_parent"}, "messages": []}
        with self.assertRaisesRegex(exporter.TranscriptExportError, "parent transcript has no message content"):
            exporter.export_local_transcript(parent, self.child_transcript())

    def test_local_transcript_default_redacts_and_refuses_overwrite(self):
        destination = self.root / "protected.md"
        exporter.export_local_transcript(
            fixture_transcript(), self.child_transcript(), destination,
        )
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        written = destination.read_text(encoding="utf-8")
        self.assertNotIn(FAKE_CREDENTIAL, written)
        self.assertIn("CHILD-TOOL-OUTPUT-" + TOKEN, written)
        sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        with self.assertRaises(exporter.OverwriteBlocked):
            exporter.export_local_transcript(
                fixture_transcript(), self.child_transcript(), destination,
            )
        self.assertEqual(destination.read_bytes(), sentinel)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        exporter.export_local_transcript(
            fixture_transcript(), self.child_transcript(), destination,
            force=True,
        )
        self.assertIn("CHILD-TOOL-OUTPUT-" + TOKEN, destination.read_text())
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_local_transcript_supports_multiple_children_and_raw_opt_out(self):
        second = self.child_transcript(child_id="ses_local_second")
        second["messages"][0]["parts"][0]["state"]["output"] = (
            "SECOND-CHILD-OUTPUT-" + TOKEN
        )
        rendered = exporter.export_local_transcript(
            fixture_transcript(), children=[self.child_transcript(), second],
            parent_id="ses_parent", sanitize=False,
        )
        self.assertIn("CHILD-TOOL-OUTPUT-" + TOKEN, rendered)
        self.assertIn("SECOND-CHILD-OUTPUT-" + TOKEN, rendered)
        self.assertIn(FAKE_CREDENTIAL, rendered)
        self.assertIn("ses_local_child", rendered)
        self.assertIn("ses_local_second", rendered)


class SessionStoreTests(unittest.TestCase):
    """Exercise the supported secure export against a local SQLite store."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write_store(self, path=None):
        import sqlite3
        path = path or (self.root / "opencode.db")
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, "
                "title TEXT, time_created INTEGER, time_updated INTEGER)"
            )
            conn.execute(
                "CREATE TABLE session_message (id TEXT PRIMARY KEY, "
                "session_id TEXT, role TEXT, time_created INTEGER, data TEXT)"
            )
            conn.execute(
                "CREATE TABLE session_part (id TEXT PRIMARY KEY, "
                "session_id TEXT, message_id TEXT, type TEXT, data TEXT)"
            )
            conn.executemany(
                "INSERT INTO session VALUES (?, ?, ?, ?, ?)", (
                    ("ses_store_parent", None, "Store fixture", 1, 10),
                    ("ses_store_child", "ses_store_parent", "Store child", 2, 20),
                ),
            )
            conn.executemany(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)", (
                    ("msg_p_user", "ses_store_parent", "user", 3,
                     json.dumps({"role": "user"})),
                    ("msg_p_assistant", "ses_store_parent", "assistant", 4,
                     json.dumps({"role": "assistant"})),
                    ("msg_c_assistant", "ses_store_child", "assistant", 5,
                     json.dumps({"role": "assistant"})),
                ),
            )
            conn.executemany(
                "INSERT INTO session_part VALUES (?, ?, ?, ?, ?)", (
                    ("prt_p_user", "ses_store_parent", "msg_p_user", "text",
                     json.dumps({
                         "type": "text",
                         "messageID": "msg_p_user",
                         "text": (
                             "Store prompt " + CHILD_BRIEF + "\n\n"
                             "```python\nprint('" + USER_CODE + "')\n```\n"
                             "credential=" + FAKE_CREDENTIAL
                         ),
                     })),
                    ("prt_p_tool", "ses_store_parent", "msg_p_assistant", "tool",
                     json.dumps({
                         "type": "tool",
                         "messageID": "msg_p_assistant",
                         "tool": "read",
                         "state": {
                             "status": "completed",
                             "input": {"filePath": "fixture-input.txt"},
                             "output": (
                                 TOOL_READ + "\ncredential=" + FAKE_CREDENTIAL
                                 + "\n```sh\necho store-tool-code\n```\n"
                             ),
                         },
                     })),
                    ("prt_p_final", "ses_store_parent", "msg_p_assistant", "text",
                     json.dumps({
                         "type": "text",
                         "messageID": "msg_p_assistant",
                         "text": (
                             "Store parent final\n\n```python\nprint('"
                             + FINAL_CODE + "')\n```\n"
                             "credential=" + FAKE_CREDENTIAL
                         ),
                     })),
                    ("prt_c_final", "ses_store_child", "msg_c_assistant", "text",
                     json.dumps({
                         "type": "text",
                         "messageID": "msg_c_assistant",
                         "text": (
                             CHILD_REPLY + "\n\n```python\nprint('"
                             + CHILD_CODE + "')\n"
                             "# credential=" + FAKE_CREDENTIAL + "\n```"
                         ),
                     })),
                ),
            )
            conn.commit()
        path.chmod(0o600)
        return path

    def test_store_transcript_includes_child_code_tools_redacts_and_blocks_overwrite(self):
        store = self.write_store()
        destination = self.root / "store-export.md"
        exporter.export_local_transcript(
            store, destination=destination, session_id="ses_store_parent",
        )
        written = destination.read_text(encoding="utf-8")
        for marker in (
            USER_CODE, FINAL_CODE, TOOL_READ, CHILD_BRIEF, CHILD_REPLY,
            CHILD_CODE, "echo store-tool-code",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, written)
        self.assertIn("ses_store_child", written)
        self.assertIn("parent: ses_store_parent", written)
        self.assertNotIn(FAKE_CREDENTIAL, written)
        self.assertIn(exporter.REDACTED, written)
        self.assertIn("```python", written)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(store.stat().st_mode & 0o777, 0o600)

        sentinel = b"STORE FIXTURE SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        with self.assertRaises(exporter.OverwriteBlocked):
            exporter.export_local_transcript(
                store, destination=destination, session_id="ses_store_parent",
            )
        self.assertEqual(destination.read_bytes(), sentinel)

        # The store is a single bound child source for an explicit JSON parent.
        parent = fixture_transcript()
        parent.pop("children")
        parent["session"]["id"] = "ses_store_parent"
        rendered = exporter.export_local_transcript(
            parent,
            children=[store],
            parent_id="ses_store_parent",
            child_id="ses_store_child",
        )
        self.assertIn(CHILD_REPLY, rendered)
        self.assertNotIn(FAKE_CREDENTIAL, rendered)

    def test_store_json_export_and_editor_route_receive_redacted_content(self):
        store = self.write_store()
        rendered_json = exporter.export_transcript(
            store, session_id="ses_store_parent",
            format="json", sanitize=True,
        )
        payload = json.loads(rendered_json)
        self.assertEqual(payload["id"], "ses_store_parent")
        self.assertTrue(payload["children"])
        self.assertEqual(
            payload["children"][0]["id"], "ses_store_child",
        )
        self.assertNotIn(FAKE_CREDENTIAL, rendered_json)

        capture = self.root / "store-editor.md"
        stub = self.root / "store-editor.sh"
        stub.write_text(
            "#!/bin/sh\nset -eu\ncp \"$1\" \"$CAPTURE.tmp\"\nmv \"$CAPTURE.tmp\" \"$CAPTURE\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        path = exporter.export_to_editor(
            store,
            session_id="ses_store_parent",
            directory=str(self.root),
            editor=str(stub),
            env={"PATH": os.environ.get("PATH", ""), "CAPTURE": str(capture)},
        )
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        received = capture.read_text(encoding="utf-8")
        self.assertIn(CHILD_CODE, received)
        self.assertIn(TOOL_READ, received)
        self.assertNotIn(FAKE_CREDENTIAL, received)

    def test_store_symlink_and_missing_session_are_refused(self):
        store = self.write_store()
        link = self.root / "link.db"
        link.symlink_to(store)
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_transcript(link, session_id="ses_store_parent")
        self.assertTrue(link.is_symlink())
        link_stem = self.root / "link-stem"
        link_stem.symlink_to(store)
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_local_transcript(
                link_stem, session_id="ses_store_parent",
            )
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_transcript(store, session_id="ses_missing")

    def test_legacy_message_and_part_tables_are_read(self):
        import sqlite3
        path = self.root / "legacy.db"
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, "
                "time_created INTEGER, time_updated INTEGER)"
            )
            conn.execute(
                "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, "
                "role TEXT, time_created INTEGER, data TEXT)"
            )
            conn.execute(
                "CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, "
                "message_id TEXT, type TEXT, data TEXT)"
            )
            conn.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?)",
                ("ses_legacy", None, 1, 2),
            )
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                ("msg_legacy", "ses_legacy", "assistant", 3,
                 json.dumps({"role": "assistant", "parts": [{
                     "type": "text",
                     "text": "Legacy reply " + FINAL_CODE,
                 }]})),
            )
            conn.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
                ("prt_legacy", "ses_legacy", "msg_legacy", "tool",
                 json.dumps({
                     "type": "tool", "tool": "read",
                     "state": {"status": "completed", "output": TOOL_READ},
                 })),
            )
        rendered = exporter.export_transcript(
            path, session_id="ses_legacy", sanitize=True,
        )
        self.assertIn(FINAL_CODE, rendered)
        self.assertIn(TOOL_READ, rendered)


class WriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_existing_destination_is_blocked_until_force(self):
        destination = self.root / "transcript.md"
        sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        with self.assertRaises(exporter.OverwriteBlocked) as caught:
            exporter.export_transcript(
                fixture_transcript(), destination, format="markdown",
            )
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual(destination.read_bytes(), sentinel)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

        result = exporter.export_transcript(
            fixture_transcript(), destination, format="markdown",
            sanitize=True, force=True,
        )
        self.assertEqual(result, str(destination))
        written = destination.read_text()
        self.assertIn(FINAL_CODE, written)
        self.assertNotIn(FAKE_CREDENTIAL, written)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_new_destination_is_private_and_fresh_export_is_not_replaced(self):
        destination = self.root / "fresh.md"
        exporter.export_transcript(fixture_transcript(), destination)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        first = destination.read_bytes()
        with self.assertRaises(exporter.OverwriteBlocked):
            exporter.export_transcript(fixture_transcript(), destination)
        self.assertEqual(destination.read_bytes(), first)

    def test_confirm_alias_allows_overwrite_and_symlink_is_refused(self):
        target = self.root / "target.md"
        target.write_text("old\n")
        exporter.write_export(target, "new\n", confirm=True)
        self.assertEqual(target.read_text(), "new\n")
        link = self.root / "link.md"
        link.symlink_to(target)
        target.write_text("keep\n")
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.write_export(link, "bad\n", force=True)
        self.assertEqual(target.read_text(), "keep\n")
        self.assertTrue(link.is_symlink())

    def test_no_destination_returns_rendered_text(self):
        rendered = exporter.export_transcript(fixture_transcript(), format="json")
        self.assertEqual(json.loads(rendered)["session"]["id"], "ses_parent")


class EditorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_export_to_editor_is_sanitized_private_and_never_calls_clipboard(self):
        capture = self.root / "editor-capture.md"
        clipboard_marker = self.root / "clipboard-called"
        stub = self.root / "editor.sh"
        stub.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "cp \"$1\" \"$EDITOR_CAPTURE.tmp\"\n"
            "mv \"$EDITOR_CAPTURE.tmp\" \"$EDITOR_CAPTURE\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        shim_dir = self.root / "bin"
        shim_dir.mkdir()
        for name in ("pbcopy", "xclip", "xsel", "wl-copy"):
            shim = shim_dir / name
            shim.write_text(
                "#!/bin/sh\ntouch \"$CLIPBOARD_MARKER\"\n", encoding="utf-8",
            )
            shim.chmod(0o700)
        env = {
            "PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", ""),
            "EDITOR_CAPTURE": str(capture),
            "CLIPBOARD_MARKER": str(clipboard_marker),
        }
        path = exporter.export_to_editor(
            fixture_transcript(),
            editor=str(stub),
            directory=str(self.root),
            env=env,
        )
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        written = capture.read_text(encoding="utf-8")
        for marker in (
            USER_CODE, FINAL_CODE, TOOL_READ, TOOL_WRITE, CHILD_BRIEF,
            CHILD_REPLY, CHILD_TOOL_READ, CHILD_CODE, "echo fixture-child-tool-code",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, written)
        self.assertIn("print('" + CHILD_CODE + "')", written)
        self.assertIn(exporter.REDACTED, written)
        self.assertNotIn(FAKE_CREDENTIAL, written)
        self.assertFalse(clipboard_marker.exists())

    def test_editor_export_refuses_existing_destination_without_launching_editor(self):
        destination = self.root / "existing.md"
        sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        launch_marker = self.root / "editor-launched"
        stub = self.root / "editor.sh"
        stub.write_text(
            "#!/bin/sh\ntouch \"$LAUNCH_MARKER\"\n", encoding="utf-8",
        )
        stub.chmod(0o700)
        with self.assertRaises(exporter.OverwriteBlocked):
            exporter.export_to_editor(
                fixture_transcript(),
                destination,
                editor=str(stub),
                env={"LAUNCH_MARKER": str(launch_marker)},
            )
        self.assertEqual(destination.read_bytes(), sentinel)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertFalse(launch_marker.exists())

    def test_editor_export_binds_explicit_child_inputs_and_rejects_mismatch(self):
        capture = self.root / "bound-child-capture.md"
        path_capture = self.root / "bound-child-path.txt"
        launch_marker = self.root / "bound-child-launched"
        stub = self.root / "bound-child-editor.sh"
        stub.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "touch \"$LAUNCH_MARKER\"\n"
            "printf '%s\\n' \"$1\" > \"$PATH_CAPTURE.tmp\"\n"
            "mv \"$PATH_CAPTURE.tmp\" \"$PATH_CAPTURE\"\n"
            "cp \"$1\" \"$CAPTURE.tmp\"\n"
            "mv \"$CAPTURE.tmp\" \"$CAPTURE\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "CAPTURE": str(capture),
            "PATH_CAPTURE": str(path_capture),
            "LAUNCH_MARKER": str(launch_marker),
        }
        # A parent transcript that carries no embedded child at all: the child
        # must arrive through the explicit bound input on the editor path.
        parent_only = fixture_transcript()
        parent_only.pop("children")
        child = {
            "session": {
                "id": "ses_child_bound",
                "parentID": "ses_parent",
                "title": "Bound local child",
            },
            "messages": [{
                "role": "assistant",
                "parts": [{
                    "type": "text",
                    "text": (
                        "BOUND-CHILD-REPLY-" + TOKEN + "\n\n"
                        "```python\nprint('bound_child_code_" + TOKEN + "')\n"
                        "# credential=" + FAKE_CREDENTIAL + "\n```"
                    ),
                }, {
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "output": (
                            "BOUND-CHILD-TOOL-" + TOKEN + "\n\n"
                            "```sh\necho bound-child-tool\n```"
                        ),
                    },
                }],
            }],
        }

        # Mismatched IDs (parent and child) must fail before any file is
        # written and without launching the editor.
        for kwargs in (
            {"parent_id": "ses_other", "child_id": "ses_child_bound"},
            {"parent_id": "ses_parent", "child_id": "ses_other"},
        ):
            with self.subTest(kwargs=kwargs):
                destination = self.root / ("mismatch-" + kwargs["child_id"] + ".md")
                with self.assertRaises(exporter.TranscriptExportError):
                    exporter.export_to_editor(
                        parent_only,
                        destination,
                        editor=str(stub),
                        child_source=child,
                        env=env,
                        **kwargs,
                    )
                self.assertFalse(destination.exists())
                self.assertFalse(launch_marker.exists())

        incomplete = {"info": {"id": "ses_child_bound", "parentID": "ses_parent"},
                      "messages": [{"parts": [{}]}]}
        incomplete_destination = self.root / "incomplete-editor.md"
        with self.assertRaisesRegex(exporter.TranscriptExportError, "child transcript has no message content"):
            exporter.export_to_editor(parent_only, incomplete_destination,
                                      editor=str(stub), child_source=incomplete, env=env)
        self.assertFalse(incomplete_destination.exists())
        self.assertFalse(launch_marker.exists())

        destination = self.root / "bound-editor-export.md"
        path = exporter.export_to_editor(
            parent_only,
            destination,
            editor=str(stub),
            child_source=child,
            parent_id="ses_parent",
            child_id="ses_child_bound",
            env=env,
        )
        self.assertEqual(path, str(destination))
        self.assertEqual(
            path_capture.read_text(encoding="utf-8").strip(), path,
        )
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        received = capture.read_text(encoding="utf-8")
        self.assertEqual(received, Path(path).read_text(encoding="utf-8"))
        self.assertIn("BOUND-CHILD-REPLY-" + TOKEN, received)
        self.assertIn("print('bound_child_code_" + TOKEN + "')", received)
        self.assertIn("BOUND-CHILD-TOOL-" + TOKEN, received)
        self.assertIn("echo bound-child-tool", received)
        self.assertIn("ses_child_bound", received)
        self.assertIn("parent: ses_parent", received)
        self.assertIn(FINAL_CODE, received)
        self.assertNotIn(FAKE_CREDENTIAL, received)
        self.assertIn("# credential=" + exporter.REDACTED, received)

        # Overwrite refusal covers the bound editor path and leaves the fixture
        # untouched; explicit confirmation recovers.
        sentinel = b"BOUND EDITOR FIXTURE SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        with self.assertRaises(exporter.OverwriteBlocked):
            exporter.export_to_editor(
                parent_only,
                destination,
                editor=str(stub),
                child_source=child,
                parent_id="ses_parent",
                child_id="ses_child_bound",
                env=env,
            )
        self.assertEqual(destination.read_bytes(), sentinel)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        exporter.export_to_editor(
            parent_only,
            destination,
            editor=str(stub),
            child_source=child,
            parent_id="ses_parent",
            child_id="ses_child_bound",
            confirm=True,
            env=env,
        )
        self.assertIn("BOUND-CHILD-REPLY-" + TOKEN, destination.read_text())
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_editor_export_uses_disposable_profile_editor_environment(self):
        capture = self.root / "captured.md"
        path_capture = self.root / "captured-path.txt"
        stub = self.root / "profile-editor.sh"
        stub.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "printf '%s\\n' \"$1\" > \"$PATH_CAPTURE.tmp\"\n"
            "mv \"$PATH_CAPTURE.tmp\" \"$PATH_CAPTURE\"\n"
            "cp \"$1\" \"$CAPTURE.tmp\"\n"
            "mv \"$CAPTURE.tmp\" \"$CAPTURE\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "EDITOR": str(stub),
            "VISUAL": str(self.root / "ignored-visual.sh"),
            "CAPTURE": str(capture),
            "PATH_CAPTURE": str(path_capture),
        }
        path = exporter.export_to_editor(
            fixture_transcript(),
            directory=str(self.root),
            env=env,
        )
        self.assertEqual(path_capture.read_text(encoding="utf-8").strip(), path)
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        written = capture.read_text(encoding="utf-8")
        for marker in (
            USER_CODE, TOOL_READ, TOOL_WRITE, CHILD_BRIEF, CHILD_REPLY,
            CHILD_TOOL_READ, CHILD_CODE,
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, written)
        self.assertNotIn(FAKE_CREDENTIAL, written)
        self.assertIn("credential=" + exporter.REDACTED, written)
        self.assertIn("# credential=" + exporter.REDACTED, written)

    def test_editor_export_prefers_visual_when_editor_missing_and_fails_closed(self):
        capture = self.root / "visual-capture.md"
        stub = self.root / "visual.sh"
        stub.write_text(
            "#!/bin/sh\nset -eu\ncp \"$1\" \"$CAPTURE.tmp\"\nmv \"$CAPTURE.tmp\" \"$CAPTURE\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        path = exporter.export_to_editor(
            fixture_transcript(),
            directory=str(self.root),
            env={
                "PATH": os.environ.get("PATH", ""),
                "VISUAL": str(stub),
                "CAPTURE": str(capture),
            },
        )
        self.assertTrue(capture.is_file())
        self.assertIn(CHILD_CODE, capture.read_text(encoding="utf-8"))
        with self.assertRaises(exporter.TranscriptExportError):
            exporter.export_to_editor(
                fixture_transcript(),
                directory=str(self.root),
                env={"PATH": os.environ.get("PATH", "")},
            )
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "fixture.json"
        self.source.write_text(json.dumps(fixture_transcript()))

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = exporter.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_exports_sanitized_markdown_and_json_to_stdout(self):
        code, stdout, stderr = self.run_cli(
            str(self.source), "--format", "markdown", "--sanitize",
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn(FINAL_CODE, stdout)
        self.assertIn(CHILD_REPLY, stdout)
        self.assertNotIn(FAKE_CREDENTIAL, stdout)
        code, stdout, stderr = self.run_cli(
            "export", str(self.source), "--format", "json", "--sanitize",
        )
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["session"]["id"], "ses_parent")
        self.assertNotIn(FAKE_CREDENTIAL, stdout)

    def test_cli_sanitizes_by_default_and_requires_unsafe_raw_opt_out(self):
        code, stdout, stderr = self.run_cli(str(self.source))
        self.assertEqual(code, 0, stderr)
        self.assertIn(FINAL_CODE, stdout)
        self.assertNotIn(FAKE_CREDENTIAL, stdout)
        code, stdout, stderr = self.run_cli(str(self.source), "--unsafe-raw")
        self.assertEqual(code, 0, stderr)
        self.assertIn(FAKE_CREDENTIAL, stdout)
        with self.assertRaises(SystemExit) as error:
            with redirect_stderr(io.StringIO()):
                exporter.main([str(self.source), "--sanitize", "--unsafe-raw"])
        self.assertEqual(error.exception.code, 2)

    def test_cli_refuses_existing_destination_and_force_recovers(self):
        destination = self.root / "existing.md"
        sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        code, stdout, stderr = self.run_cli(
            str(self.source), str(destination), "--sanitize",
        )
        self.assertEqual(code, 3)
        self.assertIn("already exists", stderr)
        self.assertIn("--force", stderr)
        self.assertEqual(destination.read_bytes(), sentinel)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(stdout, "")

        code, _, stderr = self.run_cli(
            str(self.source), "--output", str(destination), "--force",
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertIn(TOOL_READ, destination.read_text())

        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        code, _, stderr = self.run_cli(
            str(self.source), "--output", str(destination), "--confirm",
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertIn(CHILD_CODE, destination.read_text())

    def test_cli_local_child_transcript_preserves_output_redacts_and_refuses_overwrite(self):
        child = self.root / "child.json"
        child.write_text(json.dumps({
            "session": {
                "id": "ses_cli_child",
                "parentID": "ses_parent",
                "title": "CLI local child",
            },
            "messages": [{
                "role": "assistant",
                "parts": [{
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "output": (
                            "CHILD-CLI-TOOL-" + TOKEN + "\n"
                            "```sh\necho CHILD-CLI-TOOL\n```\n"
                            "credential=" + FAKE_CREDENTIAL
                        ),
                    },
                }],
            }],
        }), encoding="utf-8")
        destination = self.root / "local-protected.md"
        code, _, _ = self.run_cli(
            str(self.source), str(destination),
            "--local-child", str(child), "--local-child", str(child),
            "--parent-id", "ses_parent", "--child-id", "ses_wrong",
        )
        self.assertNotEqual(code, 0)
        self.assertFalse(destination.exists())
        code, stdout, stderr = self.run_cli(
            str(self.source), str(destination),
            "--local-child", str(child),
            "--parent-id", "ses_parent",
            "--child-id", "ses_cli_child",
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.strip(), str(destination))
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        written = destination.read_text(encoding="utf-8")
        self.assertIn("CHILD-CLI-TOOL-" + TOKEN, written)
        self.assertIn("echo CHILD-CLI-TOOL", written)
        self.assertIn("ses_cli_child", written)
        self.assertNotIn(FAKE_CREDENTIAL, written)
        self.assertIn(exporter.REDACTED, written)

        sentinel = b"LOCAL FIXTURE EXPORT SENTINEL\n"
        destination.write_bytes(sentinel)
        destination.chmod(0o600)
        code, stdout, stderr = self.run_cli(
            str(self.source), str(destination),
            "--local-child", str(child),
            "--parent-id", "ses_parent",
        )
        self.assertEqual(code, 3)
        self.assertIn("already exists", stderr)
        self.assertEqual(destination.read_bytes(), sentinel)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(stdout, "")

        code, _, stderr = self.run_cli(
            str(self.source), str(self.root / "bad.md"),
            "--local-child", str(child), "--child-id", "ses_wrong",
        )
        self.assertEqual(code, 2)
        self.assertIn("transcript-export:", stderr)
        code, _, stderr = self.run_cli(
            str(self.source), "--child-id", "ses_cli_child",
        )
        self.assertEqual(code, 2)
        self.assertIn("--local-child", stderr)

    def test_cli_editor_receives_bound_child_redacted_export_and_refuses_overwrite(self):
        child = self.root / "editor-child.json"
        child.write_text(json.dumps({
            "session": {
                "id": "ses_editor_child",
                "parentID": "ses_parent",
                "title": "Editor child fixture",
            },
            "messages": [{
                "role": "assistant",
                "parts": [{
                    "type": "text",
                    "text": (
                        "EDITOR-CHILD-REPLY-" + TOKEN + "\n\n"
                        "```python\nprint('editor_child_code_" + TOKEN + "')\n"
                        "# credential=" + FAKE_CREDENTIAL + "\n```"
                    ),
                }, {
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "output": "EDITOR-CHILD-TOOL-" + TOKEN,
                    },
                }],
            }],
        }), encoding="utf-8")
        parent_only = fixture_transcript()
        parent_only.pop("children")
        parent_only_path = self.root / "parent-only.json"
        parent_only_path.write_text(json.dumps(parent_only), encoding="utf-8")

        received = self.root / "received-editor.md"
        path_capture = self.root / "received-editor-path.txt"
        launch_marker = self.root / "editor-invoked"
        stub = self.root / "cli-editor.sh"
        stub.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "touch \"$LAUNCH_MARKER\"\n"
            "printf '%s\\n' \"$1\" > \"$PATH_CAPTURE.tmp\"\n"
            "mv \"$PATH_CAPTURE.tmp\" \"$PATH_CAPTURE\"\n"
            "cp \"$1\" \"$CAPTURE.tmp\"\n"
            "mv \"$CAPTURE.tmp\" \"$CAPTURE\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        destination = self.root / "cli-editor-export.md"
        saved_environment = {
            name: os.environ.get(name)
            for name in ("EDITOR", "VISUAL", "PATH")
        }
        os.environ["EDITOR"] = str(stub)
        os.environ["VISUAL"] = ""
        os.environ["PATH"] = os.environ.get("PATH", "")
        os.environ["CAPTURE"] = str(received)
        os.environ["PATH_CAPTURE"] = str(path_capture)
        os.environ["LAUNCH_MARKER"] = str(launch_marker)
        try:
            code, stdout, stderr = self.run_cli(
                str(parent_only_path), str(destination), "--editor",
                "--local-child", str(child),
                "--parent-id", "ses_parent",
                "--child-id", "ses_editor_child",
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stdout.strip(), str(destination))
            self.assertFalse(stderr.strip())
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                path_capture.read_text(encoding="utf-8").strip(),
                str(destination),
            )
            editor_text = received.read_text(encoding="utf-8")
            self.assertEqual(editor_text, destination.read_text(encoding="utf-8"))
            self.assertIn("EDITOR-CHILD-REPLY-" + TOKEN, editor_text)
            self.assertIn("print('editor_child_code_" + TOKEN + "')", editor_text)
            self.assertIn("EDITOR-CHILD-TOOL-" + TOKEN, editor_text)
            self.assertIn(FINAL_CODE, editor_text)
            self.assertIn("ses_editor_child", editor_text)
            self.assertNotIn(FAKE_CREDENTIAL, editor_text)
            self.assertIn("# credential=" + exporter.REDACTED, editor_text)

            sentinel = b"CLI EDITOR FIXTURE SENTINEL\n"
            destination.write_bytes(sentinel)
            destination.chmod(0o600)
            launch_marker.unlink()
            code, stdout, stderr = self.run_cli(
                str(parent_only_path), str(destination), "--editor",
                "--local-child", str(child),
                "--parent-id", "ses_parent",
                "--child-id", "ses_editor_child",
            )
            self.assertEqual(code, 3)
            self.assertIn("already exists", stderr)
            self.assertEqual(stdout, "")
            self.assertEqual(destination.read_bytes(), sentinel)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            self.assertFalse(launch_marker.exists())

            code, _, stderr = self.run_cli(
                str(parent_only_path), str(destination), "--editor",
                "--local-child", str(child),
                "--parent-id", "ses_parent",
                "--child-id", "ses_editor_child",
                "--force",
            )
            self.assertEqual(code, 0, stderr)
            self.assertTrue(launch_marker.exists())
            self.assertIn(
                "EDITOR-CHILD-REPLY-" + TOKEN, destination.read_text(),
            )
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

            mismatch_destination = self.root / "editor-mismatch.md"
            launch_marker.unlink()
            code, stdout, stderr = self.run_cli(
                str(parent_only_path), str(mismatch_destination), "--editor",
                "--local-child", str(child),
                "--child-id", "ses_wrong",
            )
            self.assertEqual(code, 2)
            self.assertIn("transcript-export:", stderr)
            self.assertEqual(stdout, "")
            self.assertFalse(mismatch_destination.exists())
            self.assertFalse(launch_marker.exists())
        finally:
            for name, value in saved_environment.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            for name in ("CAPTURE", "PATH_CAPTURE", "LAUNCH_MARKER"):
                os.environ.pop(name, None)

    def test_cli_reports_missing_input_without_traceback(self):
        code, _, stderr = self.run_cli(str(self.root / "missing.json"))
        self.assertEqual(code, 2)
        self.assertIn("transcript-export:", stderr)
        self.assertNotIn("Traceback", stderr)


if __name__ == "__main__":
    unittest.main()
