"""Exercise one OpenCode binary against isolated terminal and plugin fixtures."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from .test_cli_ux import gateway_session
else:
    from test_cli_ux import gateway_session

HERE = Path(__file__).resolve().parent


def default_binary():
    if os.environ.get("OPENCODE_TEST_BINARY"):
        return os.environ["OPENCODE_TEST_BINARY"]
    for path in (Path.home() / ".local/bin/opencode",
                 Path.home() / ".config/rex/gateway/runtime/opencode/node_modules/.bin/opencode"):
        if path.is_file():
            return str(path)
    return shutil.which("opencode")


def run_parallel(jobs, env, workers):
    """Run isolated processes only. Emit grouped output and fail on any error."""
    if not 1 <= workers <= 8:
        raise ValueError("expected 1 to 8 workers")

    def execute(job):
        argv, timeout = job
        with tempfile.TemporaryFile() as log:
            error = None
            try:
                subprocess.run(argv, check=True, timeout=timeout, env=env,
                               stdout=log, stderr=subprocess.STDOUT)
            except (OSError, subprocess.SubprocessError) as exc:
                error = str(exc)
            log.seek(0)
            return log.read().decode(errors="replace"), error

    failed = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for (argv, _), (output, error) in zip(jobs, pool.map(execute, jobs)):
            print(output, end="", flush=True)
            if error:
                failed.append(f"{argv}: {error}")
    if failed:
        raise RuntimeError("Sign-off failed\n" + "\n".join(failed))


def run(binary, *, live=False, workers=None, signoff=False):
    generator = HERE.parent / "provider_profiles.py"
    if not generator.is_file():
        raise FileNotFoundError(f"Required provider profile generator missing: {generator}")
    env = {**os.environ, "OPENCODE_TEST_BINARY": str(binary)}
    # The child fixtures run OpenCode in a fresh home and pass only fixture settings.
    env.pop("PYTHONOPTIMIZE", None)
    with gateway_session(effort_routing=True) as gateway_env:
        subprocess.run([sys.executable, "-B", HERE / "test_cli_ux.py", "--binary", binary,
                        "--mode", "run", "--generated", "--effort-routing"],
                       check=True, env={**env, **gateway_env}, timeout=120)
    with gateway_session() as gateway_env:
        cli_env = {**env, **gateway_env}
        for mode in ("run", "mini", "mini-stream", "tui"):
            subprocess.run([sys.executable, "-B", HERE / "test_cli_ux.py", "--binary", binary,
                            "--mode", mode], check=True, env=cli_env, timeout=120)
        print("Checking fresh and migrated OpenCode profiles", flush=True)
        subprocess.run([sys.executable, "-B", HERE / "test_cli_ux.py", "--binary", binary,
                        "--mode", "run", "--generated"], check=True, env=cli_env, timeout=120)
        subprocess.run([sys.executable, "-B", HERE / "test_cli_ux.py", "--binary", binary,
                        "--mode", "tui", "--generated"], check=True, env=cli_env, timeout=120)
        parallel = [sys.executable, "-B", HERE / "test_parallel_cli.py", "--binary", binary]
        subprocess.run(parallel, check=True, env=cli_env, timeout=200)
        # The outage probe opens the shared classifier circuit. Keep it last
        # so migrated sessions cannot hit its fallback during the cooldown.
        subprocess.run([sys.executable, "-B", HERE / "test_cli_ux.py", "--binary", binary,
                        "--mode", "probe"], check=True, env=cli_env, timeout=120)
    with gateway_session(assignment_routing=True) as gateway_env:
        for mode in ("run", "probe"):
            subprocess.run([sys.executable, "-B", HERE / "test_cli_ux.py", "--binary", binary,
                            "--mode", mode], check=True, env={**env, **gateway_env}, stdin=subprocess.DEVNULL, timeout=120)

    # The gateway probes above share a circuit breaker and must stay ordered.
    jobs = []

    def scenario(argv, timeout):
        if workers is None:
            subprocess.run(argv, check=True, env=env, timeout=timeout)
        else:
            jobs.append((argv, timeout))

    scenario([sys.executable, "-B", HERE.parent / "forge/probe_go_affinity.py", binary], 90)
    for name in ("routing", "recovery", "gsd_recovery", "tier_refresh", "delegation", "development_agents", "trial", "mcp",
                 "allowance", "paid_fallback", "auto_cache_recovery", "lsp", "decision_review", "prompt_prefix",
                 "context_usage", "question", "role_developer", "containment", "extension_trust", "secrets", "steering", "compaction", "code_mode", "engram_form", "attention", "worktree_isolation", "index_comparison", "prompt_selection", "prompt_preparation", "approvals", "gsd_install", "gsd_intake", "gateway_stream", "team_dispatch", "remote_tasks", "gsd_waves", "gateway_accounts", "rollback", "run_pause"):
        args = [sys.executable, "-B", HERE / f"test_{name}_integration.py"]
        if name == "engram_form" and signoff:
            scenario(args.copy(), 240)  # Live check in addition to the isolated fixture.
        if name == "engram_form" and not live:
            args.append("--fixture-services")
        if name == "extension_trust":
            args.append("--stack-acceptance")
        if name in ("auto_cache_recovery", "attention", "worktree_isolation", "index_comparison", "approvals", "lsp", "compaction", "gsd_install", "gsd_intake", "gateway_stream", "team_dispatch", "remote_tasks", "gsd_waves", "gateway_accounts", "prompt_preparation"):
            args.extend(["--binary", binary])
        if name == "run_pause":
            args.extend(["--binary", binary])
        scenario(args, 300 if name == "prompt_preparation" else 240)
    if sys.platform == "darwin":
        scenario([sys.executable, "-B", HERE / "test_containment_integration.py",
                  "--binary", binary, "--launcher-acceptance"], 210)
    scenario([sys.executable, "-B", HERE / "test_owned_provider_integration.py", "--binary", binary], 180)
    for interruption in ("--interrupted-recovery", "--interrupted-verification", "--interrupted-consultation"):
        scenario([sys.executable, "-B", HERE / "test_development_agents_integration.py",
                  interruption], 120)
    scenario([sys.executable, "-B", HERE / "test_scope_prompt.py"], 150)
    scenario([sys.executable, "-B", HERE.parent / "prompt_preparation_cli.py",
                    "--binary", binary], 300)
    scenario([sys.executable, "-B", HERE / "test_skill_router_integration.py"], 240)
    scenario([sys.executable, "-B", HERE / "test_tracker_reconciliation_integration.py", "--binary", binary], 240)
    scenario([sys.executable, "-B", HERE / "test_acceptance_checklist_integration.py", "--binary", binary], 240)
    scenario([sys.executable, "-B", HERE / "test_update_journal_integration.py"], 120)
    scenario([sys.executable, "-B", HERE.parent / "test_upgrade_rollback.py",
              "UpgradeRollbackTests.test_installer_forge_system_release_failed_discovery_reconnect_and_restore"], 120)
    scenario([sys.executable, "-B", HERE / "test_background_jobs_integration.py", "--binary", binary,
                    "--suite"], 200)
    scenario([sys.executable, "-B", HERE / "test_transcript_export_integration.py",
                    "--binary", binary], 240)
    scenario([sys.executable, "-B", HERE / "test_session_handoff_integration.py",
                    "--suite", "--binary", binary], 240)
    scenario([sys.executable, "-B", HERE / "test_session_handoff_integration.py",
                    "--require-interactive-fork", "--binary", binary], 240)
    if workers is not None:
        run_parallel(jobs, env, workers)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--signoff", action="store_true",
                      help="Combine fixture and local live checks")
    mode.add_argument("--live", action="store_true", help="Require actual local Engram and Strands")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode")
    limit = os.environ.get("OPENCODE_TEST_WORKERS") or ("4" if args.signoff else None)
    if limit is not None and limit not in tuple("12345678"):
        parser.error("OPENCODE_TEST_WORKERS must be 1 to 8")
    run(Path(args.binary).absolute(), live=args.live, signoff=args.signoff,
        workers=int(limit) if limit else None)
