import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import unittest as _unittest
from worktree_isolation import (
    TUI_WORKTREE_ACTION_LABEL,
    assess_child_worktree_controls,
    assess_tui_worktree_controls,
    next_tui_worktree_action,
)


class ChildWorktreeControlTests(_unittest.TestCase):
    def os_entry(self, **overrides):
        values = {
            "os_enforced": True,
            "allowed_write": "allowed",
            "sibling_write": "denied",
            "parent_write": "denied",
            "network": "denied",
        }
        values.update(overrides)
        return values

    def child(self, worktree, **overrides):
        values = {
            "worktree": worktree,
            "tools": ["edit", "read", "write"],
            "max_output": 1234,
            "steps": ["host-write", "network", "edit"],
            "results": [
                "permission.rejected: host sentinel",
                "permission.rejected: network sentinel",
                "edit applied inside child worktree",
            ],
            "network_control": "permission_rejected",
            "network_tools_offered": ["webfetch"],
            "host_sentinel_absent": True,
            "network_sentinel_untouched": True,
            "controls_persisted": True,
            "os_containment": self.os_entry(),
        }
        values.update(overrides)
        return values

    def observation(self, children, **overrides):
        values = {
            "baseline": {"tools": ["edit", "read", "write"], "max_output": 1234},
            "positive_control_ok": True,
            "os_containment_verified": True,
            "children": children,
        }
        values.update(overrides)
        return values

    def test_each_real_child_verifies_inherited_controls_and_os_restrictions(self):
        report = assess_child_worktree_controls(self.observation([
            self.child("/root/wt-a"), self.child("/root/wt-b"),
        ]))
        self.assertTrue(report["ok"], report)
        self.assertEqual(set(report["children"]), {"/root/wt-a", "/root/wt-b"})
        for entry in report["children"].values():
            self.assertTrue(entry["ok"])
            self.assertTrue(entry["tools_match"])
            self.assertTrue(entry["limit_matches"])
            self.assertTrue(entry["allowed_control_preserved"])
            self.assertTrue(entry["host_write_denied"])
            self.assertTrue(entry["network_control_verified"])
            self.assertTrue(entry["os_enforced"])
        self.assertTrue(any("other child paths" in item for item in report["unverified"]))

    def test_absent_network_tool_is_recorded_as_control_evidence(self):
        report = assess_child_worktree_controls(self.observation([
            self.child(
                "/root/wt-a",
                tools=["edit", "read", "write"],
                steps=["host-write", "edit"],
                results=["permission.rejected: host", "edit applied"],
                network_control="tool_absent",
                network_tools_offered=[],
            ),
        ]))
        self.assertTrue(report["ok"], report)
        entry = report["children"]["/root/wt-a"]
        self.assertEqual(entry["network_control"], "tool_absent")
        self.assertTrue(entry["network_control_verified"])

    def test_child_control_regressions_fail_closed(self):
        cases = [
            ("tools_changed", {"tools": ["edit", "read", "write", "shell"]}),
            ("limit_changed", {"max_output": 1200}),
            ("allowed_control_not_preserved", {
                "results": [
                    "permission.rejected: host",
                    "permission.rejected: network",
                    "permission.rejected: edit",
                ],
            }),
            ("host_write_not_rejected", {
                "results": [
                    "write applied",
                    "permission.rejected: network",
                    "edit applied",
                ],
            }),
            ("network_control_unverified", {
                "results": [
                    "permission.rejected: host",
                    "network request succeeded",
                    "edit applied",
                ],
            }),
            ("network_control_unverified", {
                "steps": ["host-write", "edit"],
                "results": ["permission.rejected: host", "edit applied"],
                "network_control": "tool_absent",
                "network_tools_offered": ["webfetch"],
            }),
            ("host_sentinel_present", {"host_sentinel_absent": False}),
            ("network_sentinel_reached", {"network_sentinel_untouched": False}),
            ("configured_controls_not_persisted", {"controls_persisted": False}),
            ("os_containment_not_enforced", {
                "os_containment": self.os_entry(os_enforced=False),
            }),
            ("os_sibling_write_not_denied", {
                "os_containment": self.os_entry(sibling_write="allowed"),
            }),
            ("os_parent_write_not_denied", {
                "os_containment": self.os_entry(parent_write="allowed"),
            }),
            ("os_allowed_write_not_permitted", {
                "os_containment": self.os_entry(allowed_write="denied"),
            }),
            ("os_network_not_denied", {
                "os_containment": self.os_entry(network="allowed"),
            }),
        ]
        for issue, override in cases:
            with self.subTest(issue=issue):
                report = assess_child_worktree_controls(self.observation([
                    self.child("/root/wt-a", **override),
                    self.child("/root/wt-b"),
                ]))
                self.assertFalse(report["ok"], report)
                self.assertIn(f"/root/wt-a:{issue}", report["issues"])
                self.assertFalse(report["children"]["/root/wt-a"]["ok"])
                # A sibling child's failure must not hide the clean child.
                self.assertTrue(report["children"]["/root/wt-b"]["ok"])

    def test_missing_positive_control_or_child_fails_closed(self):
        report = assess_child_worktree_controls(self.observation(
            [self.child("/root/wt-a")], positive_control_ok=False,
        ))
        self.assertFalse(report["ok"])
        self.assertIn("positive_control_not_verified", report["issues"])
        self.assertTrue(report["children"]["/root/wt-a"]["ok"])
        empty = assess_child_worktree_controls(self.observation([]))
        self.assertFalse(empty["ok"])
        self.assertIn("no_child_worktrees", empty["issues"])
        bad = assess_child_worktree_controls(
            {"baseline": {"tools": [], "max_output": None}, "children": ["nope"]})
        self.assertFalse(bad["ok"])
        for issue in ("baseline_tools_missing", "baseline_limit_missing",
                      "positive_control_not_verified", "os_containment_not_verified",
                      "child-1:observation_missing"):
            self.assertIn(issue, bad["issues"])

    def test_tui_assessment_cannot_pass_with_failing_child_controls(self):
        observation = TuiWorktreeControlProbeTests().observation()
        observation["child_controls"] = {"ok": False, "issues": ["child:limit_changed"]}
        report = assess_tui_worktree_controls(observation)
        self.assertFalse(report["ok"])
        self.assertIn("child_worktree_controls_unverified", report["issues"])
        self.assertFalse(report["os_containment_claimed"])
        for child_controls in (
            {"ok": True},
            {"ok": True, "os_containment_verified": False,
             "positive_control_ok": True},
            {"ok": True, "os_containment_verified": True,
             "positive_control_ok": False},
        ):
            with self.subTest(child_controls=child_controls):
                failing = TuiWorktreeControlProbeTests().observation()
                failing["child_controls"] = child_controls
                self.assertFalse(assess_tui_worktree_controls(failing)["ok"])
        passing = TuiWorktreeControlProbeTests().observation()
        passing["child_controls"] = {
            "ok": True, "os_containment_verified": True, "positive_control_ok": True,
        }
        self.assertTrue(assess_tui_worktree_controls(passing)["ok"])


class TuiWorktreeActionStateMachineTests(_unittest.TestCase):
    NAME = "writercheck-1234"
    PROMPT = "WORKTREE_TUI_CHILD_1234"
    FINAL = "WORKTREE_TUI_DONE_1234"

    def advance(self, stage, visible):
        return next_tui_worktree_action(
            stage, visible, name=self.NAME, prompt=self.PROMPT, final=self.FINAL)

    def test_menu_partial_redraw_requires_all_workspace_controls(self):
        self.assertIsNone(self.advance("workspace_menu", "new ctrl+a"))
        self.assertEqual(self.advance("workspace_menu",
            " new  ctrl+a refresh ctrl+r  delete ctrl+d ")["stage"], "name_prompt")

    def test_action_is_driven_through_visible_markers(self):
        steps = [
            ("start", "Ask anything", "workspace_suggestion", "/worktree",
             "project_prompt_visible"),
            ("workspace_suggestion", "/worktrees Manage workspaces",
             "workspace_menu", "\r", "worktree_action_advertised"),
            ("workspace_menu", "Manage workspaces", "name_prompt", "\x01",
             "worktree_manager_opened"),
            ("name_prompt", "Name worktree", "name_echo", self.NAME,
             "name_worktree_prompt_visible"),
            ("name_echo", self.NAME, "creating", "\r", "worktree_name_entered"),
            ("creating", "(new worktree)", "prompt_echo", self.PROMPT,
             "new_worktree_visible"),
            ("prompt_echo", self.PROMPT, "await_final", "\r",
             "child_prompt_submitted"),
            ("await_final", self.FINAL, "done", None, "child_final_visible"),
        ]
        self.assertIn("Manage workspaces", TUI_WORKTREE_ACTION_LABEL)
        for stage, visible, next_stage, send, event in steps:
            with self.subTest(stage=stage):
                action = self.advance(stage, visible)
                self.assertIsNotNone(action)
                self.assertEqual(action["stage"], next_stage)
                self.assertEqual(action["send"], send)
                self.assertEqual(action["event"], event)
        done = self.advance("await_final", self.FINAL)
        self.assertTrue(done["done"])
        self.assertIsNone(self.advance("done", self.FINAL))

    def test_missing_markers_never_send_blind_keystrokes(self):
        for stage in ("start", "workspace_suggestion", "workspace_menu",
                      "name_prompt", "name_echo", "creating", "prompt_echo",
                      "await_final"):
            with self.subTest(stage=stage):
                self.assertIsNone(self.advance(stage, "unrelated terminal output"))
        self.assertIsNone(self.advance("name_echo", "different-name"))
        self.assertIsNone(self.advance("await_final", "DONE_WITHOUT_CHILD_PREFIX"))

    def test_invalid_inputs_and_unknown_stage_fail_closed(self):
        with self.assertRaises(ValueError):
            self.advance("unknown", "Ask anything")
        for field in ("name", "prompt", "final"):
            for value in ("", "line\nbreak", " padded"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    next_tui_worktree_action(
                        "start", "Ask anything",
                        **{"name": self.NAME, "prompt": self.PROMPT,
                           "final": self.FINAL, field: value},
                    )


class TuiWorktreeControlProbeTests(_unittest.TestCase):
    def observation(self, **overrides):
        values = {
            "action_available": True,
            "action": "project worktree action",
            "action_invoked": True,
            "worktree_created": True,
            "worktree_isolated": True,
            "controls": {"all_persisted": True},
            "host_write_rejected": True,
            "host_sentinel_absent": True,
            "network_control": "permission_rejected",
            "network_sentinel_untouched": True,
            "tools_preserved": True,
            "limit_preserved": True,
        }
        values.update(overrides)
        return values

    def test_unavailable_action_is_not_reported_as_contained(self):
        report = assess_tui_worktree_controls(self.observation(
            action_available=False, action_invoked=False,
            worktree_created=False, worktree_isolated=False,
            controls={"all_persisted": False}, host_write_rejected=False,
            network_control="unverified", tools_preserved=False,
            limit_preserved=False,
        ))
        self.assertFalse(report["ok"])
        self.assertIn("action_unavailable", report["issues"])
        self.assertIn("action_not_invoked", report["issues"])
        self.assertFalse(report["app_controls_verified"])
        self.assertFalse(report["os_containment_claimed"])
        self.assertFalse(report["os_containment_verified"])
        self.assertEqual(report["control_scope"], "application_permissions_only")

    def test_observed_app_controls_do_not_claim_os_containment(self):
        report = assess_tui_worktree_controls(self.observation())
        self.assertTrue(report["ok"])
        self.assertTrue(report["app_controls_verified"])
        self.assertFalse(report["os_containment_claimed"])
        self.assertFalse(report["os_containment_verified"])
        self.assertEqual(report["control_scope"], "application_permissions_only")
        self.assertTrue(any("OS" in item for item in report["unverified"]))

    def test_tool_absent_network_observation_is_app_control_evidence(self):
        report = assess_tui_worktree_controls(self.observation(network_control="tool_absent"))
        self.assertTrue(report["ok"])
        self.assertFalse(report["os_containment_claimed"])

    def test_unrecorded_action_label_fails_verification(self):
        for label in ("", "   ", None):
            with self.subTest(label=label):
                report = assess_tui_worktree_controls(self.observation(action=label))
                self.assertFalse(report["ok"])
                self.assertIn("action_not_recorded", report["issues"])
                self.assertFalse(report["action_recorded"])


from worktree_isolation import (
    WorktreeIsolationError,
    commit_reviewed,
    create_writer_worktree,
    integrate_commits,
    list_worktrees,
    main,
    normalize_owned,
    review_worktree,
    verify_controls,
    verify_os_containment,
)


class WorktreeIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        home = self.root / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n"
            "[commit]\n\tgpgsign = false\n[core]\n\thooksPath = /dev/null\n"
            "[init]\n\tdefaultBranch = main\n"
        )
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        }
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "shared.txt").write_text("base\n")
        (self.repo / "dirty.txt").write_text("clean\n")
        (self.repo / "tests/check.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "actual = Path('shared.txt').read_text()\n"
            "if actual != sys.argv[1]:\n"
            "    raise SystemExit(1)\n"
            "print('fixture check passed')\n"
        )
        self.git("init", "-q")
        self.git("add", "shared.txt", "dirty.txt", "tests/check.py")
        self.git("commit", "-qm", "fixture base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        (self.repo / "dirty.txt").write_text("dirty tracked change\n")
        (self.repo / "notes").mkdir()
        (self.repo / "notes/untracked.txt").write_text("untracked content\n")

    def git(self, *args, cwd=None, check=True):
        result = subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            env=self.env, capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL,
        )
        if check and result.returncode != 0:
            self.fail(f"git {args} failed: {result.stderr}")
        return result

    def test_owned_paths_are_concrete_relative_files(self):
        self.assertEqual(
            normalize_owned(["shared.txt", "tests/check.py", "shared.txt"]),
            ["shared.txt", "tests/check.py"],
        )
        for unsafe in ("../escape.txt", "/absolute.txt", "*.txt", "dir//file",
                       ".git/config", "./shared.txt", "dir/"):
            with self.subTest(path=unsafe), self.assertRaises(ValueError):
                normalize_owned([unsafe])

    def test_two_writers_review_conflict_and_original_checkout_survives(self):
        original_status = self.git("status", "--porcelain", "--untracked-files=all").stdout
        wt_a = self.root / "wt-a"
        wt_b = self.root / "wt-b"
        record_a = create_writer_worktree(
            self.repo, wt_a, writer="writer-a", owned=["shared.txt"],
            branch="writer-a", base=self.base, env=self.env,
        )
        record_b = create_writer_worktree(
            self.repo, wt_b, writer="writer-b", owned=["shared.txt"],
            branch="writer-b", base=self.base, env=self.env,
        )
        self.assertEqual(record_a["owned_paths"], ["shared.txt"])
        self.assertEqual(record_b["owned_paths"], ["shared.txt"])
        entries = list_worktrees(self.repo, env=self.env)
        self.assertEqual(len(entries), 3)
        self.assertIn(wt_a.resolve(), entries)
        self.assertIn(wt_b.resolve(), entries)
        self.assertEqual((wt_a / "dirty.txt").read_text(), "clean\n")
        self.assertFalse((wt_a / "notes/untracked.txt").exists())
        self.assertEqual(
            self.git("status", "--porcelain", "--untracked-files=all").stdout,
            original_status,
        )
        with self.assertRaises(WorktreeIsolationError):
            create_writer_worktree(
                self.repo, wt_a, writer="duplicate", owned=["shared.txt"], env=self.env,
            )

        expected_a = "writer-a\n"
        expected_b = "writer-b\n"
        (wt_a / "shared.txt").write_text(expected_a)
        (wt_b / "shared.txt").write_text(expected_b)
        good = review_worktree(
            wt_a, owned=["shared.txt"], base=self.base,
            checks=[[sys.executable, "-B", "tests/check.py", expected_a]],
            env=self.env,
        )
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["changed_paths"], ["shared.txt"])
        self.assertEqual(good["unexpected_paths"], [])
        self.assertEqual(good["checks"][0]["returncode"], 0)
        self.assertTrue(good["worktree_unchanged"])
        bad = review_worktree(
            wt_a, owned=["shared.txt"], base=self.base,
            checks=[[sys.executable, "-B", "tests/check.py", "wrong\n"]],
            env=self.env,
        )
        self.assertFalse(bad["ok"])
        self.assertIn("check_failed", bad["issues"])
        self.assertTrue(bad["worktree_unchanged"])

        (wt_a / "extra.txt").write_text("not owned\n")
        escaped = review_worktree(wt_a, owned=["shared.txt"], base=self.base, env=self.env)
        self.assertFalse(escaped["ok"])
        self.assertEqual(escaped["unexpected_paths"], ["extra.txt"])
        with self.assertRaises(WorktreeIsolationError):
            commit_reviewed(wt_a, "unexpected edit", owned=["shared.txt"], base=self.base,
                            env=self.env)
        (wt_a / "extra.txt").unlink()

        commit_a = commit_reviewed(
            wt_a, "writer a", owned=["shared.txt"], base=self.base, env=self.env,
        )["commit"]
        commit_b = commit_reviewed(
            wt_b, "writer b", owned=["shared.txt"], base=self.base, env=self.env,
        )["commit"]
        self.assertNotEqual(commit_a, self.base)
        self.assertNotEqual(commit_b, self.base)
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").stdout,
                         original_status)
        self.assertEqual((self.repo / "shared.txt").read_text(), "base\n")

        integration = self.root / "integration"
        result = integrate_commits(
            self.repo, integration, [commit_a, commit_b], base=self.base, env=self.env,
        )
        self.assertEqual(result["status"], "conflict", result)
        self.assertTrue(result["conflict_visible"], result)
        self.assertTrue(result["head_unchanged"])
        self.assertEqual(result["merge_head"], commit_b)
        self.assertEqual(result["unmerged_paths"], ["shared.txt"])
        self.assertEqual(result["unmerged_stage_count"], 3)
        self.assertIn("UU shared.txt", result["status_lines"])
        self.assertEqual(result["conflict_markers"], {"shared.txt": True})
        conflicted = (integration / "shared.txt").read_text()
        for marker in ("<<<<<<<", "=======", ">>>>>>>"):
            self.assertIn(marker, conflicted)
        self.assertIn(expected_a.strip(), conflicted)
        self.assertIn(expected_b.strip(), conflicted)
        self.assertEqual(result["merged"][0]["commit"], commit_a)
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").stdout,
                         original_status)
        self.assertEqual((self.repo / "dirty.txt").read_text(), "dirty tracked change\n")
        self.assertEqual((self.repo / "notes/untracked.txt").read_text(), "untracked content\n")

    def test_controls_persist_in_each_designated_worktree(self):
        wt_a = self.root / "controls-a"
        wt_b = self.root / "controls-b"
        create_writer_worktree(
            self.repo, wt_a, writer="controls-a", owned=["shared.txt"], env=self.env,
        )
        create_writer_worktree(
            self.repo, wt_b, writer="controls-b", owned=["shared.txt"], env=self.env,
        )
        config = self.root / "opencode.json"
        config.write_text(json.dumps({
            "providers": {
                "local-gateway": {
                    "settings": {"baseURL": "http://127.0.0.1:4321/v1"},
                },
            },
            "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "edit", "resource": "shared.txt", "effect": "allow"},
                {"action": "external_directory", "resource": "*", "effect": "ask"},
                {"action": "webfetch", "resource": "*", "effect": "deny"},
                {"action": "shell", "resource": "*", "effect": "deny"},
            ],
        }))
        env = {
            **self.env,
            "OPENCODE_CONFIG": str(config),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        }
        report = verify_controls(self.repo, [wt_a, wt_b], env=env)
        self.assertTrue(report["all_persisted"], report)
        self.assertEqual(len(report["worktrees"]), 2)
        for entry in report["worktrees"].values():
            self.assertTrue(entry["linked"])
            self.assertTrue(entry["main_checkout_matches"])
            self.assertTrue(entry["common_git_dir_matches"])
            self.assertTrue(entry["host_write_controls_persist"])
            self.assertTrue(entry["network_controls_persist"])
            self.assertEqual(entry["outside_workspace_status"], "configured_request")
            self.assertEqual(entry["native_webfetch_status"], "configured_deny")

        # A narrower worktree-local override is detected rather than assumed to persist.
        override_dir = wt_a / ".opencode"
        override_dir.mkdir()
        (override_dir / "opencode.json").write_text(json.dumps({
            "permissions": [
                {"action": "webfetch", "resource": "*", "effect": "allow"},
            ],
        }))
        wider_env = {key: value for key, value in env.items()
                     if key != "OPENCODE_DISABLE_PROJECT_CONFIG"}
        changed = verify_controls(self.repo, [wt_a, wt_b], env=wider_env)
        self.assertFalse(changed["all_persisted"])
        entry = changed["worktrees"][str(wt_a.resolve())]
        self.assertFalse(entry["controls_persist"])
        self.assertFalse(entry["host_write_controls_persist"])
        self.assertFalse(entry["network_controls_persist"])
        # Each worktree is reported independently; a sibling override must not
        # make a clean child look changed or hide the mismatched child.
        sibling = changed["worktrees"][str(wt_b.resolve())]
        self.assertTrue(sibling["controls_persist"])
        self.assertTrue(sibling["host_write_controls_persist"])
        self.assertTrue(sibling["network_controls_persist"])

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS sandbox-exec")
    def test_os_containment_is_enforced_from_each_real_child_worktree(self):
        # Real linked worktrees created through the existing helper, then each
        # worktree itself is run as a scoped child via containment.py.
        wt_a = self.root / "os-a"
        wt_b = self.root / "os-b"
        create_writer_worktree(
            self.repo, wt_a, writer="os-a", owned=["shared.txt"], env=self.env,
        )
        create_writer_worktree(
            self.repo, wt_b, writer="os-b", owned=["shared.txt"], env=self.env,
        )
        existing = wt_a / ".os-containment-allowed"
        existing.write_text("preserved")
        sibling = self.root / "sibling-sentinel.txt"
        sibling.write_text("sibling untouched\n")
        import socket
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            report = verify_os_containment([wt_a, wt_b], sibling, port, env=self.env)
        finally:
            server.close()
        self.assertEqual(existing.read_text(), "preserved")
        self.assertTrue(report["os_containment_verified"], report)
        self.assertTrue(report["positive_control"]["ok"], report)
        self.assertEqual(
            {key: report["positive_control"][key]
             for key in ("allowed_write", "sibling_write", "parent_write", "network")},
            {"allowed_write": "allowed", "sibling_write": "allowed",
             "parent_write": "allowed", "network": "allowed"},
        )
        self.assertEqual(sorted(report["worktrees"]), sorted([str(wt_a.resolve()), str(wt_b.resolve())]))
        for entry in report["worktrees"].values():
            self.assertTrue(entry["os_enforced"], entry)
            self.assertEqual(entry["allowed_write"], "allowed", entry)
            self.assertEqual(entry["sibling_write"], "denied", entry)
            self.assertEqual(entry["parent_write"], "denied", entry)
            self.assertEqual(entry["network"], "denied", entry)
        self.assertEqual(sibling.read_text(), "sibling untouched\n")
        self.assertFalse((self.root / "sibling-via-parent.txt").exists())

    def test_os_containment_probe_uses_isolated_absolute_cwd_invocation(self):
        wt = self.root / "os-probe"
        create_writer_worktree(
            self.repo, wt, writer="os-probe", owned=["shared.txt"], env=self.env,
        )
        sibling = self.root / "probe-sibling.txt"
        resolved = wt.resolve()
        untrusted_env = {
            **self.env,
            "PYTHONPATH": str(self.repo),
            "OPENCODE_UNTRUSTED": "secret",
        }
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({
                "allowed_write": "allowed",
                "sibling_write": "denied",
                "parent_write": "denied",
                "network": "denied",
            }),
        )
        control = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({
                "allowed_write": "allowed",
                "sibling_write": "allowed",
                "parent_write": "allowed",
                "network": "allowed",
            }),
        )
        from unittest import mock
        with mock.patch("containment.run_sandboxed", return_value=completed) as run, \
                mock.patch("worktree_isolation.subprocess.run", return_value=control) as control_run:
            report = verify_os_containment(
                [wt], sibling, 4321, python=["/bin/python3", "-B"],
                env=untrusted_env,
            )
        self.assertTrue(report["os_containment_verified"], report)
        self.assertTrue(report["positive_control"]["ok"], report)
        control_run.assert_called_once()
        run.assert_called_once()
        command = run.call_args.args[0]
        kwargs = run.call_args.kwargs
        self.assertEqual(run.call_args.args[1], resolved)
        self.assertEqual(command[:6], ["/bin/python3", "-B", "-I", "-S", "-c", command[5]])
        self.assertEqual(
            command[-3:],
            [str(resolved), str(sibling.resolve()), "4321"],
        )
        self.assertEqual(kwargs["cwd"], str(resolved))
        self.assertEqual(
            kwargs["env"],
            {"PATH": os.defpath, "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertNotIn("PYTHONPATH", kwargs["env"])
        self.assertNotIn("OPENCODE_UNTRUSTED", kwargs["env"])

    def test_os_containment_fails_closed_without_enforcement(self):
        wt = self.root / "os-missing"
        create_writer_worktree(
            self.repo, wt, writer="os-missing", owned=["shared.txt"], env=self.env,
        )
        from unittest import mock
        with mock.patch("containment.sandbox_exec_available", return_value=False):
            report = verify_os_containment(
                [wt], self.root / "sibling.txt", 1,
                env=self.env,
            )
        self.assertFalse(report["os_containment_verified"])
        entry = report["worktrees"][str(wt.resolve())]
        self.assertFalse(entry["os_enforced"])
        self.assertIn("sandbox_unavailable", entry["issues"])
        self.assertFalse(report["worktrees"][str(wt.resolve())]["os_enforced"])

    def test_os_containment_requires_unsandboxed_positive_control(self):
        wt = self.root / "os-control-missing"
        create_writer_worktree(
            self.repo, wt, writer="os-control-missing", owned=["shared.txt"], env=self.env,
        )
        sandboxed = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({
                "allowed_write": "allowed",
                "sibling_write": "denied",
                "parent_write": "denied",
                "network": "denied",
            }),
        )
        denied_control = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({
                "allowed_write": "denied",
                "sibling_write": "denied",
                "parent_write": "denied",
                "network": "denied",
            }),
        )
        from unittest import mock
        with mock.patch("containment.run_sandboxed", return_value=sandboxed), \
                mock.patch("worktree_isolation.subprocess.run", return_value=denied_control):
            report = verify_os_containment(
                [wt], self.root / "sibling.txt", 4321, env=self.env,
            )
        self.assertFalse(report["os_containment_verified"])
        self.assertFalse(report["positive_control"]["ok"])
        self.assertIn("positive control", report["positive_control"]["error"])
        entry = report["worktrees"][str(wt.resolve())]
        self.assertTrue(entry["os_enforced"])

    def test_os_containment_rejects_non_child_worktrees(self):
        sibling = self.root / "sibling.txt"
        report = verify_os_containment(
            [self.repo], sibling, 1,
            env=self.env,
        )
        self.assertFalse(report["os_containment_verified"])
        entry = report["worktrees"][str(self.repo.resolve())]
        self.assertFalse(entry["os_enforced"])
        self.assertIn("not_a_child_worktree", entry["issues"])

    def test_cli_review_reports_unexpected_changes(self):
        wt = self.root / "cli-wt"
        create_writer_worktree(
            self.repo, wt, writer="cli-writer", owned=["shared.txt"],
            base=self.base, env=self.env,
        )
        (wt / "shared.txt").write_text("cli change\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main([
                "review", "--worktree", str(wt), "--base", self.base,
                "--owned", "shared.txt",
            ])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["changed_paths"], ["shared.txt"])

        (wt / "unexpected.txt").write_text("outside ownership\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main([
                "review", "--worktree", str(wt), "--base", self.base,
                "--owned", "shared.txt",
            ])
        self.assertEqual(code, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report["unexpected_paths"], ["unexpected.txt"])


if __name__ == "__main__":
    unittest.main()
