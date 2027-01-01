"""Fixture regressions for the opt-in bounded team dispatch helper."""

import json
import os
import queue
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import worktree_isolation
from team_dispatch import (
    Assignment,
    ChildOutcome,
    DispatchRequest,
    InvalidDispatch,
    OwnershipConflict,
    TeamDispatchError,
    TeamNotOptedIn,
    _BoundedWorker,
    _ChildPlan,
    _TokenAdmission,
    _native_request,
    _native_supervise,
    _stream_usage,
    compare_to_solo_baseline,
    dispatch,
    select_mode,
    summarize_tui_navigation,
)
from tooling_changes import affects_cli


class BoundedNativeTeamTests(unittest.TestCase):
    @staticmethod
    def stream(prompt, completion):
        return (
            "data: " + json.dumps({"usage": {"prompt_tokens": prompt,
                                              "completion_tokens": completion}})
            + "\n\ndata: [DONE]\n\n"
        ).encode()

    def test_budget_is_reserved_before_a_request_can_leave(self):
        budget = _TokenAdmission(budget=125, input_limit=100, output_limit=30)
        request = {"max_tokens": 20}
        self.assertTrue(budget.reserve(request))
        self.assertEqual(request["max_tokens"], 20)
        self.assertEqual(budget.remaining, 5)
        self.assertFalse(budget.reserve({}))
        budget.settle(self.stream(100, 18))
        self.assertEqual(budget.tokens, 118)
        self.assertEqual(budget.remaining, 7)
        self.assertFalse(budget.reserve({}))

    def test_remaining_completion_capacity_clamps_gateway_request(self):
        budget = _TokenAdmission(budget=110, input_limit=100, output_limit=30)
        request = {}
        self.assertTrue(budget.reserve(request))
        self.assertEqual(request["max_tokens"], 10)
        self.assertEqual(request["stream_options"], {"include_usage": True})
        with self.assertRaisesRegex(InvalidDispatch, "exceeded"):
            budget.settle(self.stream(100, 11))
        self.assertEqual(budget.reserved, 110)
        self.assertFalse(budget.reserve({}))

    def test_oversized_or_nontext_input_never_reaches_gateway(self):
        plan = _ChildPlan(Assignment("alpha", "explore", "read"), 10, 1200, None, None)
        worker = _BoundedWorker(plan, time.monotonic() + 10, {"port": 1}, 2, 1100, 100)
        oversized = {"messages": [{"role": "user", "content": "long " * 30}]}
        with patch("team_dispatch.http.client.HTTPConnection") as connect:
            self.assertEqual(worker.forward(oversized), (403, b""))
            self.assertEqual(worker.status, "budget_exceeded")
            connect.assert_not_called()
        worker = _BoundedWorker(plan, time.monotonic() + 10, {"port": 1}, 2, 1100, 100)
        image = {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]}
        with patch("team_dispatch.http.client.HTTPConnection") as connect:
            with self.assertRaisesRegex(InvalidDispatch, "binary or image"):
                worker.forward(image)
            connect.assert_not_called()

    def test_local_gateway_receives_single_attempt_instructions(self):
        plan = _ChildPlan(Assignment("alpha", "explore", "read"), 10, 3000, None, None)
        route = {"port": 1234, "alias": "auto", "authorization": "Bearer fixture-value"}
        worker = _BoundedWorker(plan, time.monotonic() + 10, route, 4321, 2400, 100)
        with patch("team_dispatch.http.client.HTTPConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "text/event-stream"
            response.read1.side_effect = [self.stream(100, 10), b""]
            status, _body = worker.forward({"messages": [{"role": "user", "content": "read"}],
                                            "num_retries": 3, "disable_fallbacks": False})
            self.assertEqual(status, 200)
            sent = json.loads(connection.request.call_args.kwargs["body"])
            self.assertEqual(sent["num_retries"], 0)
            self.assertIs(sent["disable_fallbacks"], True)

    def test_parent_eof_denies_launch_before_process_or_provider_setup(self):
        plan = {
            "kind": "parallel_investigation", "objective": "Read two files",
            "max_seconds": 10, "max_tokens": 200, "input_token_limit": 50, "max_output_tokens": 25,
            "assignments": [
                {"owner": "alpha", "objective": "Read one", "reads": ["first.txt"]},
                {"owner": "beta", "objective": "Read two", "reads": ["second.txt"]},
            ],
        }
        closed = threading.Event()
        closed.set()
        with patch("team_dispatch.containment.sandbox_exec_available") as check:
            with self.assertRaisesRegex(InvalidDispatch, "closed before team launch"):
                _native_supervise({"plan": plan}, queue.Queue(), lambda _: None, closed)
            check.assert_not_called()

    def test_usage_requires_a_complete_stream(self):
        with self.assertRaisesRegex(InvalidDispatch, "usage unavailable"):
            _stream_usage(b"data: [DONE]\n")
        with self.assertRaisesRegex(InvalidDispatch, "usage unavailable"):
            _stream_usage(self.stream(100, 10).split(b"data: [DONE]")[0])

    def test_plan_rejects_overlapping_writer_ownership_and_overallocated_budget(self):
        config = {
            "kind": "parallel_writers", "objective": "Update isolated files",
            "max_seconds": 10, "max_tokens": 200, "input_token_limit": 50, "max_output_tokens": 25,
            "assignments": [
                {"owner": "alpha", "objective": "Update one", "writes": ["first.txt"], "token_budget": 110},
                {"owner": "beta", "objective": "Update two", "writes": ["first.txt"], "token_budget": 110},
            ],
        }
        with self.assertRaises(OwnershipConflict):
            _native_request(config)
        config["assignments"][1]["writes"] = ["second.txt"]
        with self.assertRaisesRegex(InvalidDispatch, "owner token budgets exceed"):
            _native_request(config)


class TeamDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_small_fixture_fix_stays_solo_and_launches_no_team(self):
        calls = []

        def transport(request):
            calls.append(request)
            return {"output": "small fix done", "tokens": 9, "rework": 0}

        request = DispatchRequest(
            "small_fix",
            "small fixture fix",
            (
                Assignment(
                    "solo", "general", "fix fixture.txt",
                    writes=("fixture.txt",),
                ),
            ),
        )
        for opt_in in (False, True):
            with self.subTest(opt_in=opt_in):
                result = dispatch(
                    request, transport=transport, opt_in=opt_in,
                    max_seconds=2, max_tokens=100,
                    repo=self.root,
                )
                self.assertEqual(result.mode, "solo")
                self.assertFalse(result.team_launched)
                self.assertEqual(result.status, "completed")
                self.assertEqual(result.reconciled["completed_owners"], ["solo"])
                self.assertIn("small fix done", result.reconciled["output"])
                self.assertEqual(result.metrics["child_count"], 1)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0].worktree)
        self.assertEqual(calls[0].workdir, self.root)

    def test_parallel_dispatch_requires_explicit_opt_in(self):
        request = DispatchRequest(
            "parallel_investigation",
            "two read-only areas",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        with self.assertRaises(TeamNotOptedIn):
            select_mode(request)
        calls = []

        def transport(request):
            calls.append(request.owner)
            return "should not run"

        with self.assertRaises(TeamNotOptedIn):
            dispatch(request, transport=transport)
        self.assertEqual(calls, [])

    def test_parallel_investigation_has_named_owners_limits_and_one_result(self):
        barrier = threading.Barrier(2)
        intervals = {}
        lock = threading.Lock()
        seen = []

        def transport(request):
            barrier.wait(timeout=2)
            started = time.monotonic()
            time.sleep(0.06)
            finished = time.monotonic()
            with lock:
                intervals[request.owner] = (started, finished)
                seen.append(request)
            tokens = 20 if request.owner == "alpha" else 30
            rework = 1 if request.owner == "beta" else 0
            return {
                "output": f"{request.owner} found evidence",
                "tokens": tokens,
                "rework": rework,
                "session_id": f"ses_{request.owner}",
            }

        request = DispatchRequest(
            "parallel_investigation",
            "inspect two independent areas",
            (
                Assignment(
                    "alpha", "explore", "inspect alpha", reads=("a.txt",),
                    token_budget=50,
                ),
                Assignment(
                    "beta", "explore", "inspect beta", reads=("b.txt",),
                    token_budget=50,
                ),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100,
        )
        self.assertEqual(result.mode, "team")
        self.assertTrue(result.team_launched)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.reconciled["completed_owners"], ["alpha", "beta"])
        self.assertIn("[alpha] alpha found evidence", result.reconciled["output"])
        self.assertIn("[beta] beta found evidence", result.reconciled["output"])
        self.assertEqual(result.metrics["tokens"], 50)
        self.assertEqual(result.metrics["rework"], 1)
        self.assertEqual(result.metrics["child_count"], 2)
        self.assertEqual(
            [child.session_id for child in result.children],
            ["ses_alpha", "ses_beta"],
        )
        self.assertEqual({item.owner for item in seen}, {"alpha", "beta"})
        self.assertTrue(all(item.timeout_seconds == 2 for item in seen))
        self.assertTrue(all(item.token_budget == 50 for item in seen))
        alpha, beta = intervals["alpha"], intervals["beta"]
        self.assertLess(max(alpha[0], beta[0]), min(alpha[1], beta[1]))

    def test_timeout_cancels_children_and_bounds_wall_clock(self):
        cancelled = {}
        calls = []

        def transport(request):
            calls.append(request.owner)
            cancelled[request.owner] = request.cancel.wait(2.0)
            return {"output": "late result", "tokens": 1}

        request = DispatchRequest(
            "parallel_investigation",
            "bounded investigation",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        started = time.monotonic()
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=0.05, max_tokens=100,
            cancel_grace_seconds=0.3,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(result.stop_reason, "timed_out")
        self.assertEqual(
            sorted(result.reconciled["timed_out_owners"]), ["alpha", "beta"]
        )
        self.assertEqual(result.reconciled["output"], "")
        self.assertEqual(sorted(calls), ["alpha", "beta"])
        self.assertEqual(cancelled, {"alpha": True, "beta": True})

    def test_timeout_reports_transport_threads_still_running(self):
        release = threading.Event()
        entered = threading.Barrier(2)

        def transport(request):
            entered.wait(timeout=2)
            release.wait(2)
            return {"output": "late", "tokens": 1}

        request = DispatchRequest(
            "parallel_investigation", "inspect", (
                Assignment("alpha", "explore", "one", reads=("a.txt",)),
                Assignment("beta", "explore", "two", reads=("b.txt",)),
            ),
        )
        try:
            result = dispatch(request, transport=transport, opt_in=True,
                              max_seconds=0.1, max_tokens=100,
                              cancel_grace_seconds=0.01)
            self.assertEqual(result.status, "timed_out")
            self.assertEqual(result.reconciled["output"], "")
            self.assertEqual(result.reconciled["live_transport_owners"], ["alpha", "beta"])
            self.assertTrue(all(child.as_dict()["transport_thread_alive_at_return"]
                                for child in result.children))
        finally:
            release.set()

    def test_budget_overrun_cancels_sibling_and_keeps_within_limit(self):
        cancelled = {}

        def transport(request):
            if request.owner == "alpha":
                return {"output": "over budget", "tokens": 70}
            cancelled[request.owner] = request.cancel.wait(2.0)
            return {"output": "late sibling", "tokens": 1}

        request = DispatchRequest(
            "parallel_investigation",
            "bounded investigation",
            (
                Assignment(
                    "alpha", "explore", "inspect alpha", reads=("a.txt",),
                    token_budget=60,
                ),
                Assignment(
                    "beta", "explore", "inspect beta", reads=("b.txt",),
                    token_budget=40,
                ),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100, cancel_grace_seconds=0.3,
        )
        self.assertEqual(result.status, "budget_exceeded")
        self.assertEqual(result.stop_reason, "budget_exceeded")
        by_owner = {child.owner: child for child in result.children}
        self.assertEqual(by_owner["alpha"].status, "budget_exceeded")
        self.assertEqual(by_owner["alpha"].tokens, 70)
        self.assertEqual(by_owner["beta"].status, "cancelled")
        self.assertEqual(result.reconciled["budget_exceeded_owners"], ["alpha"])
        self.assertEqual(result.reconciled["cancelled_owners"], ["beta"])
        self.assertEqual(result.reconciled["output"], "")
        self.assertEqual(cancelled, {"beta": True})

    def test_preset_cancellation_launches_no_work_or_worktrees(self):
        event = threading.Event()
        event.set()
        calls = []

        def transport(request):
            calls.append(request.owner)
            return "never"

        request = DispatchRequest(
            "parallel_investigation",
            "cancelled investigation",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100, cancel_event=event,
        )
        self.assertEqual(result.status, "cancelled")
        self.assertFalse(result.team_launched)
        self.assertEqual(
            sorted(result.reconciled["cancelled_owners"]), ["alpha", "beta"]
        )
        self.assertEqual(calls, [])

    def test_late_completion_after_external_cancel_is_not_accepted(self):
        event = threading.Event()
        finished = threading.Event()

        def transport(request):
            event.set()
            finished.set()
            return {"output": "late completion", "tokens": 1}

        request = DispatchRequest(
            "parallel_investigation",
            "late completion",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100, cancel_event=event,
            cancel_grace_seconds=0.2,
        )
        self.assertTrue(finished.is_set())
        child = result.children[0]
        self.assertEqual(child.status, "cancelled")
        self.assertEqual(child.tokens, 0)
        self.assertEqual(result.reconciled["output"], "")
        self.assertEqual(
            sorted(result.reconciled["cancelled_owners"]), ["alpha", "beta"]
        )

    def test_conflicting_ownership_is_rejected_before_worktrees_or_transport(self):
        request = DispatchRequest(
            "parallel_writers",
            "conflicting writers",
            (
                Assignment("alpha", "general", "write shared", writes=("shared.txt",)),
                Assignment("beta", "general", "write shared too", writes=("Shared.txt",)),
            ),
        )
        calls = []

        def factory(*args, **kwargs):
            calls.append("factory")
            raise AssertionError("worktree factory must not run")

        def transport(request):
            calls.append("transport")
            return "never"

        with self.assertRaises(OwnershipConflict):
            dispatch(
                request, transport=transport, opt_in=True,
                max_seconds=2, max_tokens=100, repo=self.root,
                worktree_root=self.root / "wt", worktree_factory=factory,
            )
        self.assertEqual(calls, [])

        read_conflict = DispatchRequest(
            "parallel_writers",
            "writer overlaps another read",
            (
                Assignment(
                    "alpha", "general", "write alpha", reads=("shared.txt",),
                    writes=("a.txt",),
                ),
                Assignment("beta", "general", "write shared", writes=("shared.txt",)),
            ),
        )
        with self.assertRaises(OwnershipConflict):
            select_mode(read_conflict, opt_in=True)

    def test_runtime_ownership_violation_cancels_sibling(self):
        cancelled = {}

        def transport(request):
            if request.owner == "alpha":
                return {
                    "output": "wrote wrong file",
                    "tokens": 5,
                    "changed_paths": ["outside.txt"],
                }
            cancelled[request.owner] = request.cancel.wait(2.0)
            return {"output": "late sibling", "tokens": 1}

        request = DispatchRequest(
            "parallel_investigation",
            "read-only investigation",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100, cancel_grace_seconds=0.3,
        )
        self.assertEqual(result.status, "failed")
        by_owner = {child.owner: child for child in result.children}
        self.assertEqual(by_owner["alpha"].status, "failed")
        self.assertIn("read-only owner changed path", by_owner["alpha"].error)
        self.assertEqual(by_owner["beta"].status, "cancelled")
        self.assertEqual(cancelled, {"beta": True})
        self.assertEqual(result.reconciled["output"], "")

    def test_parallel_writers_use_separate_worktrees_and_disjoint_ownership(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "base.txt").write_text("base\n")
        (repo / "dirty.txt").write_text("dirty\n")
        worktree_root = self.root / "worktrees"
        factory_calls = []
        transport_calls = []

        def factory(repo_arg, destination, *, writer, owned, base, env):
            factory_calls.append({
                "repo": Path(repo_arg),
                "destination": Path(destination),
                "writer": writer,
                "owned": list(owned),
                "base": base,
                "env": env,
            })
            destination.mkdir(parents=True)
            return {
                "writer": writer,
                "path": str(destination),
                "owned_paths": list(owned),
                "base_commit": base,
                "worktree": True,
            }

        def transport(request):
            transport_calls.append(request)
            target = request.workdir / request.writes[0]
            target.write_text(request.owner + "\n")
            return {
                "output": f"wrote {request.writes[0]}",
                "tokens": 10,
                "rework": 0,
                "changed_paths": list(request.writes),
            }

        request = DispatchRequest(
            "parallel_writers",
            "isolated edits",
            (
                Assignment(
                    "alpha", "general", "edit a.txt",
                    reads=("base.txt",), writes=("a.txt",),
                ),
                Assignment(
                    "beta", "general", "edit b.txt",
                    reads=("base.txt",), writes=("b.txt",),
                ),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100, repo=repo,
            worktree_root=worktree_root, base="fixture-base",
            env={"FIXTURE": "1"}, worktree_factory=factory,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(factory_calls), 2)
        self.assertEqual(
            {call["writer"] for call in factory_calls}, {"alpha", "beta"}
        )
        destinations = [call["destination"] for call in factory_calls]
        self.assertEqual(len(set(destinations)), 2)
        self.assertTrue(all(call["destination"].parent == worktree_root
                            for call in factory_calls))
        self.assertTrue(all(call["base"] == "fixture-base"
                            for call in factory_calls))
        self.assertTrue(all(call["env"] == {"FIXTURE": "1"}
                            for call in factory_calls))
        workdirs = {call.workdir for call in transport_calls}
        self.assertEqual(len(workdirs), 2)
        self.assertEqual(
            {
                (call.workdir / call.writes[0]).read_text()
                for call in transport_calls
            },
            {"alpha\n", "beta\n"},
        )
        self.assertFalse((repo / "a.txt").exists())
        self.assertFalse((repo / "b.txt").exists())
        self.assertEqual((repo / "base.txt").read_text(), "base\n")
        self.assertEqual(
            result.reconciled["writer_changes"]["alpha"]["changed_paths"],
            ["a.txt"],
        )
        self.assertEqual(
            result.reconciled["writer_changes"]["beta"]["changed_paths"],
            ["b.txt"],
        )
        self.assertEqual(
            result.reconciled["changed_paths"],
            {"alpha": ["a.txt"], "beta": ["b.txt"]},
        )

    def test_failed_worktree_setup_launches_no_transport(self):
        repo = self.root / "repo"
        repo.mkdir()
        calls = []

        def factory(*args, **kwargs):
            calls.append("factory")
            raise RuntimeError("git fixture unavailable")

        def transport(request):
            calls.append("transport")
            return "never"

        request = DispatchRequest(
            "parallel_writers",
            "isolated edits",
            (
                Assignment("alpha", "general", "edit a.txt", writes=("a.txt",)),
                Assignment("beta", "general", "edit b.txt", writes=("b.txt",)),
            ),
        )
        with self.assertRaisesRegex(TeamDispatchError, "isolated worktree"):
            dispatch(
                request, transport=transport, opt_in=True,
                max_seconds=2, max_tokens=100, repo=repo,
                worktree_root=self.root / "wt", worktree_factory=factory,
            )
        self.assertEqual(calls, ["factory"])

    def test_real_worktree_fixture_supports_review_and_clean_integration(self):
        home = self.root / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n"
            "[commit]\n\tgpgsign = false\n[core]\n\thooksPath = /dev/null\n"
            "[init]\n\tdefaultBranch = main\n"
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        }
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "base.txt").write_text("base\n")
        (repo / "dirty.txt").write_text("clean\n")
        profile_bytes = (
            b'{"default_agent": "orchestrator", "permissions": '
            b'[{"action": "compress", "resource": "*", "effect": "allow"}], '
            b'"agents": {"general": {"model": "local-gateway/auto"}, '
            b'"explore": {"model": "local-gateway/auto"}}}\n'
        )
        (repo / "opencode.json").write_bytes(profile_bytes)

        def git(*args, cwd=None, check=True):
            result = subprocess.run(
                ["git", "-C", str(cwd or repo), *args],
                env=env, capture_output=True, text=True, timeout=30,
                stdin=subprocess.DEVNULL,
            )
            if check and result.returncode != 0:
                self.fail(f"git {args} failed: {result.stderr}")
            return result

        git("init", "-q")
        git("add", "base.txt", "dirty.txt", "opencode.json")
        git("commit", "-qm", "fixture base")
        base = git("rev-parse", "HEAD").stdout.strip()
        (repo / "dirty.txt").write_text("dirty tracked change\n")
        original_status = git(
            "status", "--porcelain", "--untracked-files=all",
        ).stdout

        def transport(request):
            target = request.workdir / request.writes[0]
            target.write_text(request.owner + " change\n")
            return ChildOutcome(
                output=f"{request.owner} completed",
                tokens=12,
                changed_paths=request.writes,
            )

        request = DispatchRequest(
            "parallel_writers",
            "real worktree fixture",
            (
                Assignment("alpha", "general", "edit a.txt", writes=("a.txt",)),
                Assignment("beta", "general", "edit b.txt", writes=("b.txt",)),
            ),
        )
        worktree_root = self.root / "worktrees"
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=5, max_tokens=100, repo=repo,
            worktree_root=worktree_root, base=base, env=env,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(
            git("status", "--porcelain", "--untracked-files=all").stdout,
            original_status,
        )
        self.assertEqual((repo / "dirty.txt").read_text(), "dirty tracked change\n")
        self.assertEqual((repo / "opencode.json").read_bytes(), profile_bytes)
        entries = worktree_isolation.list_worktrees(repo, env=env)
        self.assertEqual(len(entries), 3)
        commits = {}
        for child in result.children:
            path = Path(child.workdir)
            self.assertIn(path.resolve(), entries)
            review = worktree_isolation.review_worktree(
                path, owned=child.changed_paths, base=base, env=env,
            )
            self.assertTrue(review["ok"], review)
            self.assertEqual(
                review["changed_paths"],
                [child.changed_paths[0]],
            )
            commits[child.owner] = worktree_isolation.commit_reviewed(
                path, f"{child.owner} change",
                owned=child.changed_paths, base=base, env=env,
            )["commit"]
        integration = self.root / "integration"
        merged = worktree_isolation.integrate_commits(
            repo, integration, [commits["alpha"], commits["beta"]],
            base=base, env=env,
        )
        self.assertEqual(merged["status"], "merged", merged)
        self.assertEqual((integration / "a.txt").read_text(), "alpha change\n")
        self.assertEqual((integration / "b.txt").read_text(), "beta change\n")

    def test_baseline_comparison_records_time_tokens_and_rework(self):
        def team_transport(request):
            time.sleep(0.03)
            return {
                "output": f"{request.owner} result",
                "tokens": 25,
                "rework": 1 if request.owner == "beta" else 0,
            }

        team_request = DispatchRequest(
            "parallel_investigation",
            "two owners",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        team = dispatch(
            team_request, transport=team_transport, opt_in=True,
            max_seconds=2, max_tokens=100,
        )

        def solo_transport(request):
            time.sleep(0.01)
            return {"output": "solo result", "tokens": 15, "rework": 0}

        solo_request = DispatchRequest(
            "small_fix",
            "solo baseline",
            (Assignment("solo", "explore", "inspect both areas"),),
        )
        solo = dispatch(
            solo_request, transport=solo_transport,
            max_seconds=2, max_tokens=100,
        )
        comparison = compare_to_solo_baseline(team, solo)
        self.assertEqual(comparison["team"]["tokens"], 50)
        self.assertEqual(comparison["solo"]["tokens"], 15)
        self.assertEqual(comparison["delta"]["tokens"], 35)
        self.assertEqual(comparison["team"]["rework"], 1)
        self.assertEqual(comparison["delta"]["rework"], 1)
        self.assertEqual(
            comparison["delta"]["elapsed_ms"],
            team.metrics["elapsed_ms"] - solo.metrics["elapsed_ms"],
        )
        self.assertEqual(comparison["team"]["child_count"], 2)
        self.assertEqual(comparison["solo"]["child_count"], 1)
        self.assertEqual(comparison["solo_source"], "supplied baseline")
        self.assertIn("metrics", team.as_dict())

    def test_transport_failure_keeps_sibling_result_and_reports_partial(self):
        def transport(request):
            if request.owner == "alpha":
                raise RuntimeError("simulated transport failure")
            return {"output": "beta evidence", "tokens": 7}

        request = DispatchRequest(
            "parallel_investigation",
            "one failing owner",
            (
                Assignment("alpha", "explore", "inspect alpha", reads=("a.txt",)),
                Assignment("beta", "explore", "inspect beta", reads=("b.txt",)),
            ),
        )
        result = dispatch(
            request, transport=transport, opt_in=True,
            max_seconds=2, max_tokens=100,
        )
        self.assertEqual(result.status, "partial")
        by_owner = {child.owner: child for child in result.children}
        self.assertEqual(by_owner["alpha"].status, "failed")
        self.assertIn("simulated transport failure", by_owner["alpha"].error)
        self.assertEqual(by_owner["beta"].status, "completed")
        self.assertIn("beta evidence", result.reconciled["output"])
        self.assertEqual(result.reconciled["failed_owners"], ["alpha"])

    def test_validation_rejects_bad_requests_budgets_and_results(self):
        with self.assertRaises(InvalidDispatch):
            Assignment("../escape", "explore", "bad owner")
        with self.assertRaises(InvalidDispatch):
            Assignment("alpha", "explore", "bad path", reads=("../escape.txt",))
        with self.assertRaises(InvalidDispatch):
            DispatchRequest(
                "parallel_investigation",
                "duplicate owners",
                (
                    Assignment("alpha", "explore", "one", reads=("a.txt",)),
                    Assignment("alpha", "explore", "two", reads=("b.txt",)),
                ),
            )
        with self.assertRaises(InvalidDispatch):
            DispatchRequest(
                "parallel_investigation",
                "writer in read-only investigation",
                (
                    Assignment("alpha", "general", "one", writes=("a.txt",)),
                    Assignment("beta", "explore", "two", reads=("b.txt",)),
                ),
            )
        with self.assertRaises(InvalidDispatch):
            DispatchRequest(
                "parallel_writers",
                "reader in writer request",
                (
                    Assignment("alpha", "general", "one", writes=("a.txt",)),
                    Assignment("beta", "explore", "two", reads=("b.txt",)),
                ),
            )
        mixed_budget = DispatchRequest(
            "parallel_investigation",
            "mixed budgets",
            (
                Assignment(
                    "alpha", "explore", "one", reads=("a.txt",), token_budget=10,
                ),
                Assignment("beta", "explore", "two", reads=("b.txt",)),
            ),
        )
        with self.assertRaisesRegex(InvalidDispatch, "every owner or on none"):
            dispatch(
                mixed_budget, transport=lambda request: "x",
                opt_in=True, max_seconds=2, max_tokens=100,
            )
        too_large = DispatchRequest(
            "parallel_investigation",
            "budgets exceed total",
            (
                Assignment(
                    "alpha", "explore", "one", reads=("a.txt",), token_budget=80,
                ),
                Assignment(
                    "beta", "explore", "two", reads=("b.txt",), token_budget=50,
                ),
            ),
        )
        with self.assertRaisesRegex(InvalidDispatch, "exceed max_tokens"):
            dispatch(
                too_large, transport=lambda request: "x",
                opt_in=True, max_seconds=2, max_tokens=100,
            )

        def bad_result(request):
            return {"output": "x", "tokens": -1}

        request = DispatchRequest(
            "parallel_investigation",
            "bad result",
            (
                Assignment("alpha", "explore", "one", reads=("a.txt",)),
                Assignment("beta", "explore", "two", reads=("b.txt",)),
            ),
        )
        result = dispatch(
            request, transport=bad_result, opt_in=True,
            max_seconds=2, max_tokens=100,
        )
        self.assertEqual(result.status, "failed")
        self.assertTrue(
            all(child.status == "failed" for child in result.children)
        )

    def test_tui_navigation_summary_reports_observed_evidence_only(self):
        rendered = (
            "TEAM_PROBE tui effective profile reply\n"
            "\x1b[2J\r\n"
            "Session  Parent orchestrator session\n"
            "No child session, team, peer or board controls exposed\n"
        )
        observed = summarize_tui_navigation(
            rendered,
            parent_session_ids=["ses_parent_1"],
            child_session_ids=[],
        )
        self.assertTrue(observed["parent_visible"])
        self.assertFalse(observed["child_visible"])
        self.assertFalse(observed["child_navigation_driven"])
        self.assertFalse(observed["team_visibility_driven"])
        self.assertFalse(observed["team_visibility_observed"])
        self.assertIn("child session", observed["matched_terms"])
        self.assertIn("team", observed["matched_terms"])
        self.assertEqual(observed["parent_session_ids"], ["ses_parent_1"])
        self.assertIn("No child session, team, peer or board controls exposed", observed["excerpt"])

    def test_tui_navigation_does_not_infer_team_controls_from_child_navigation(self):
        rendered = (
            "Session list\n"
            "  ses_child_1  Child session\n"
            "  ses_child_2  Child session\n"
        )
        observed = summarize_tui_navigation(
            rendered,
            parent_session_ids=["ses_parent_1"],
            child_session_ids=["ses_child_1", "ses_child_2"],
        )
        self.assertTrue(observed["child_visible"])
        self.assertTrue(observed["child_navigation_driven"])
        self.assertFalse(observed["team_visibility_driven"])
        self.assertEqual(observed["child_session_ids"], ["ses_child_1", "ses_child_2"])

    def test_tui_navigation_credits_only_observed_parent_child_team_evidence(self):
        rendered = (
            "Parent session ses_parent_1\n"
            "Switch session to child session ses_child_1\n"
            "Team owner board visible\n"
        )
        observed = summarize_tui_navigation(
            rendered,
            parent_session_ids=["ses_parent_1"],
            child_session_ids=["ses_child_1"],
        )
        self.assertTrue(observed["parent_visible"])
        self.assertTrue(observed["child_visible"])
        self.assertTrue(observed["team_visibility_observed"])
        self.assertTrue(observed["navigation_controls_observed"])
        self.assertTrue(observed["child_navigation_driven"])
        self.assertTrue(observed["team_visibility_driven"])

    def test_tui_navigation_requires_bound_owner_and_worktree_in_visible_views(self):
        bindings = {
            "ses_parent": {
                "owner": "orchestrator",
                "worktree": "/fixture/worktrees/right-owner",
            },
            "ses_child": {
                "owner": "alpha",
                "worktree": "/fixture/worktrees/right-owner",
            },
        }
        parent_view = (
            "Parent session owner: orchestrator\n"
            "Worktree: /fixture/worktrees/right-owner\n"
            "Completed result alpha evidence\n"
        )
        child_view = (
            "Child session owner: alpha\n"
            "Worktree: /fixture/worktrees/right-owner\n"
            "Alpha result visible\n"
        )
        observed = summarize_tui_navigation(
            parent_view,
            parent_session_ids=["ses_parent"],
            child_session_ids=["ses_child"],
            session_bindings=bindings,
            visible_states=[
                {"session_id": "ses_parent", "text": parent_view},
                {"session_id": "ses_child", "text": child_view},
            ],
        )
        self.assertTrue(observed["parent_visible"])
        self.assertTrue(observed["child_visible"])
        self.assertTrue(observed["team_visibility_observed"])
        self.assertTrue(observed["child_navigation_driven"])
        self.assertTrue(observed["team_visibility_driven"])
        self.assertEqual(
            {item["session_id"] for item in observed["ownership_matches"]},
            {"ses_parent", "ses_child"},
        )

    def test_tui_navigation_rejects_wrong_owner_or_worktree_in_child_view(self):
        bindings = {
            "ses_parent": {
                "owner": "orchestrator",
                "worktree": "/fixture/worktrees/right-owner",
            },
            "ses_child": {
                "owner": "alpha",
                "worktree": "/fixture/worktrees/right-owner",
            },
        }
        parent_view = (
            "Parent session owner: orchestrator\n"
            "Worktree: /fixture/worktrees/right-owner\n"
        )
        wrong_owner = (
            "Child session owner: beta\n"
            "Worktree: /fixture/worktrees/right-owner\n"
        )
        observed = summarize_tui_navigation(
            parent_view,
            parent_session_ids=["ses_parent"],
            child_session_ids=["ses_child"],
            session_bindings=bindings,
            visible_states=[
                {"session_id": "ses_parent", "text": parent_view},
                {"session_id": "ses_child", "text": wrong_owner},
            ],
        )
        self.assertTrue(observed["parent_visible"])
        self.assertFalse(observed["child_visible"])
        self.assertFalse(observed["child_navigation_driven"])
        self.assertFalse(observed["team_visibility_driven"])
        self.assertEqual(
            [item["session_id"] for item in observed["ownership_matches"]],
            ["ses_parent"],
        )

        wrong_worktree = (
            "Child session owner: alpha\n"
            "Worktree: /fixture/worktrees/wrong-owner\n"
        )
        observed_wrong_worktree = summarize_tui_navigation(
            parent_view,
            parent_session_ids=["ses_parent"],
            child_session_ids=["ses_child"],
            session_bindings=bindings,
            visible_states=[
                {"session_id": "ses_parent", "text": parent_view},
                {"session_id": "ses_child", "text": wrong_worktree},
            ],
        )
        self.assertFalse(observed_wrong_worktree["child_visible"])
        self.assertFalse(observed_wrong_worktree["team_visibility_driven"])

    def test_tui_navigation_accepts_only_matching_receipts(self):
        bindings = {
            "ses_parent": {
                "owner": "orchestrator",
                "worktree": "/fixture/worktrees/right-owner",
            },
            "ses_child": {
                "owner": "alpha",
                "worktree": "/fixture/worktrees/right-owner",
            },
        }
        matched = summarize_tui_navigation(
            "Parent session child session\n",
            parent_session_ids=["ses_parent"],
            child_session_ids=["ses_child"],
            session_bindings=bindings,
            matched_receipts=[
                {
                    "session_id": "ses_parent",
                    "visible_state": {
                        "text": "Parent session owner: orchestrator\n"
                                "Worktree: /fixture/worktrees/right-owner",
                    },
                },
                {
                    "session_id": "ses_child",
                    "visible_state": {
                        "text": "Child session owner: alpha\n"
                                "Worktree: /fixture/worktrees/right-owner",
                    },
                },
            ],
        )
        self.assertTrue(matched["child_navigation_driven"])
        self.assertTrue(matched["team_visibility_driven"])
        self.assertEqual(
            [item["session_id"] for item in matched["ownership_matches"]],
            ["ses_parent", "ses_child"],
        )

        mismatched = summarize_tui_navigation(
            "Parent session child session\n",
            parent_session_ids=["ses_parent"],
            child_session_ids=["ses_child"],
            session_bindings=bindings,
            matched_receipts=[
                {
                    "session_id": "ses_parent",
                    "visible_state": {
                        "text": "Parent session owner: orchestrator\n"
                                "Worktree: /fixture/worktrees/right-owner",
                    },
                },
                {
                    "session_id": "ses_child",
                    "visible_state": {
                        "text": "Child session owner: beta\n"
                                "Worktree: /fixture/worktrees/right-owner",
                    },
                },
            ],
        )
        self.assertFalse(mismatched["child_visible"])
        self.assertFalse(mismatched["child_navigation_driven"])
        self.assertFalse(mismatched["team_visibility_driven"])
        self.assertEqual([match["session_id"] for match in mismatched["ownership_matches"]], ["ses_parent"])

        missing_child = summarize_tui_navigation(
            "Parent session child session\n",
            parent_session_ids=["ses_parent"],
            child_session_ids=["ses_child"],
            session_bindings=bindings,
            matched_receipts=[{
                "session_id": "ses_parent",
                "visible_state": {
                    "text": "Parent session owner: orchestrator\n"
                            "Worktree: /fixture/worktrees/right-owner",
                },
            }],
        )
        self.assertFalse(missing_child["child_visible"])
        self.assertFalse(missing_child["team_visibility_driven"])

    def test_tui_navigation_rejects_empty_observation(self):
        observed = summarize_tui_navigation(
            "",
            parent_session_ids=["ses_parent_1"],
            child_session_ids=["ses_child_1"],
        )
        self.assertFalse(observed["parent_visible"])
        self.assertFalse(observed["child_visible"])
        self.assertFalse(observed["child_navigation_driven"])
        self.assertFalse(observed["team_visibility_driven"])
        self.assertEqual(observed["matched_terms"], [])

    def test_changed_paths_select_cli_regressions(self):
        for path in (
            "gateway/team_dispatch.py",
            "gateway/test_team_dispatch.py",
            "gateway/opencode/test_team_dispatch_integration.py",
            "docs/team_dispatch.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(affects_cli(path))


if __name__ == "__main__":
    unittest.main()
