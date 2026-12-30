"""Exercise one OpenCode binary against isolated terminal and plugin fixtures."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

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


def run(binary, *, live=False):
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
    for name in ("routing", "recovery", "gsd_recovery", "tier_refresh", "delegation", "development_agents", "trial", "mcp",
                 "allowance", "paid_fallback", "auto_cache_recovery", "lsp", "decision_review", "prompt_prefix",
                 "context_usage", "question", "role_developer", "containment", "extension_trust", "secrets", "steering", "compaction", "code_mode", "engram_form", "attention", "worktree_isolation", "index_comparison", "prompt_selection", "prompt_preparation", "approvals", "gsd_install", "gsd_intake", "gateway_stream", "team_dispatch", "remote_tasks", "gsd_waves", "gateway_accounts", "rollback", "run_pause"):
        args = [sys.executable, "-B", HERE / f"test_{name}_integration.py"]
        if name == "engram_form" and not live:
            args.append("--fixture-services")
        if name in ("auto_cache_recovery", "attention", "worktree_isolation", "index_comparison", "approvals", "lsp", "compaction", "gsd_install", "gsd_intake", "gateway_stream", "team_dispatch", "remote_tasks", "gsd_waves", "gateway_accounts", "prompt_preparation"):
            args.extend(["--binary", binary])
        subprocess.run(args, check=True, env=env,
                       timeout=300 if name == "prompt_preparation" else 240)
    for scenario in ("--interrupted-recovery", "--interrupted-verification", "--interrupted-consultation"):
        subprocess.run([sys.executable, "-B", HERE / "test_development_agents_integration.py",
                        scenario], check=True, env=env, timeout=120)
    subprocess.run([sys.executable, "-B", HERE / "test_scope_prompt.py"], check=True, env=env, timeout=150)
    subprocess.run([sys.executable, "-B", HERE.parent / "prompt_preparation_cli.py",
                    "--binary", binary], check=True, env=env, timeout=300)
    subprocess.run([sys.executable, "-B", HERE / "test_skill_router_integration.py"],
                   check=True, env=env, timeout=240)
    subprocess.run([sys.executable, "-B", HERE / "test_tracker_reconciliation_integration.py", "--binary", binary],
                   check=True, env=env, timeout=240)
    subprocess.run([sys.executable, "-B", HERE / "test_background_jobs_integration.py", "--binary", binary,
                    "--suite"], check=True, env=env, timeout=200)
    subprocess.run([sys.executable, "-B", HERE / "test_transcript_export_integration.py",
                    "--binary", binary], check=True, env=env, timeout=240)
    subprocess.run([sys.executable, "-B", HERE / "test_session_handoff_integration.py",
                    "--suite", "--binary", binary], check=True, env=env, timeout=240)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=default_binary())
    parser.add_argument("--live", action="store_true", help="Require actual local Engram and Strands")
    args = parser.parse_args()
    if not args.binary:
        parser.error("Supply --binary /path/to/opencode")
    run(Path(args.binary).absolute(), live=args.live)
