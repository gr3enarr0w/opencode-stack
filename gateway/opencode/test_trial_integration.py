"""Exercise trial sessions without disturbing an existing OpenCode installation."""

from http.server import ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from fixture_proxy import generate_inputs
from test_cli_ux import KEY, Provider, gateway_session, terminal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trial import config_bytes

TRIAL = Path(__file__).resolve().parents[1] / "trial.py"
SETUP = Path(__file__).resolve().parents[1] / "setup_mac.py"


def setup_handoff(home, variables, expected, forbidden):
    result = subprocess.run(
        [sys.executable, "-B", str(SETUP), "--home", str(home)],
        cwd=home,
        env=variables,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    transcript = result.stdout + result.stderr
    for value in forbidden:
        assert value not in transcript, "Setup handoff leaked a private value"
    trial = json.loads(result.stdout)["handoff"]["trial"]
    for key, value in expected.items():
        assert trial.get(key) == value, (key, trial.get(key), value)
    return trial


def exercise(home, binary, original, trial, ordinary):
    project = home / "project"
    project.mkdir()
    config = json.loads((Path(__file__).parent / "opencode.json").read_text())
    provider = config["providers"]["local-gateway"]
    provider["settings"] = {
        "baseURL": original["OPENCODE_FIXTURE_GATEWAY"],
        "apiKey": "{env:OPENCODE_GATEWAY_KEY}",
    }
    config = {
        "model": config["model"],
        "enabled_providers": ["local-gateway"],
        "providers": {"local-gateway": provider},
        "policies": config.get("policies", []),
    }
    config["model"] = "local-gateway/work"
    provider["models"].pop("auto", None)
    config_path = home / ".config/opencode/opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps(config))
    # The trial must ignore project configuration even when the ordinary client uses it.
    (project / "opencode.json").write_text(json.dumps({"model": "local-gateway/work"}))
    adopted_project = home / "adopted-project"
    adopted_project.mkdir()
    (home / "bin").mkdir()
    (home / "bin/opencode").symlink_to(binary)
    env = {
        "PATH": str(home / "bin") + os.pathsep + os.environ["PATH"],
        "HOME": str(home),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_STATE_HOME": str(home / "state"),
        "OPENCODE_GATEWAY_KEY": original["OPENCODE_FIXTURE_KEY"],
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
    }
    marker = home / "data" / "distinctive-state"
    marker.parent.mkdir(parents=True)
    marker.write_text("existing installation")
    prompts = [["alpha-" + secrets.token_hex(4), "beta-" + secrets.token_hex(4)] for _ in range(3)]
    replies = [
        ["ORCHID" + secrets.token_hex(4), "COBALT" + secrets.token_hex(4)],
        ["AMBER" + secrets.token_hex(4), "VIOLET" + secrets.token_hex(4)],
        ["JADE" + secrets.token_hex(4), "INDIGO" + secrets.token_hex(4)],
    ]
    for gateway, pair, answers in zip((original, trial, ordinary), prompts, replies):
        for prompt in pair:
            (Path(gateway["OPENCODE_FIXTURE_DIR"]) / prompt).write_text(
                json.dumps([*answers, *pair, False])
            )

    def run(command, variables, success=True, answer=None, cwd=project):
        result = subprocess.run(
            command,
            cwd=cwd,
            env=variables,
            capture_output=True,
            text=True,
            timeout=45,
            stdin=subprocess.DEVNULL if answer is None else None,
            input=answer,
        )
        assert (result.returncode == 0) == success, (result.returncode, result.stdout, result.stderr)
        return result.stdout + result.stderr

    assert replies[0][0] in run(["opencode", "run", "--standalone", prompts[0][0]], env)

    def snapshot():
        roots = [home / name for name in ("data", ".config", "state", "cache", ".npm")]
        return {
            str(p.relative_to(home)): p.read_bytes()
            for root in (*roots, project)
            if root.exists()
            for p in root.rglob("*")
            if p.is_file()
        }

    ordinary_npm = home / ".npm"
    ordinary_npm.mkdir(exist_ok=True)
    (ordinary_npm / "distinctive-state").write_text("existing npm cache")
    base = home / ".local/share/opencode-stack"
    interrupted = base / ".trial-deadbeef"
    (interrupted / "config/opencode").mkdir(parents=True, mode=0o700)
    base.chmod(0o700)
    (interrupted / "config/opencode/opencode.json").write_bytes(
        config_bytes(trial["OPENCODE_FIXTURE_GATEWAY"])[:25]
    )
    (interrupted / "data").mkdir(mode=0o700)
    before = snapshot()
    trial_env = {
        **env,
        "npm_config_cache": str(ordinary_npm),
        "NPM_CONFIG_CACHE": str(ordinary_npm),
        "OPENCODE_TRIAL_GATEWAY_URL": trial["OPENCODE_FIXTURE_GATEWAY"],
        "OPENCODE_TRIAL_GATEWAY_KEY": trial["OPENCODE_FIXTURE_KEY"],
    }
    prefix = [sys.executable, "-B", str(TRIAL)]
    terminal(prefix, home, trial_env, [], turns=[(prompts[1][0], replies[1][0])], display_model="Auto")
    assert not interrupted.exists(), "Trial launch did not clear verified interrupted staging"
    assert replies[1][1] in run(prefix + ["--continue", "--prompt", prompts[1][1]], trial_env)
    assert snapshot() == before, "Trial modified existing configuration or session state"
    setup_handoff(
        home,
        trial_env,
        {
            "state": "existing",
            "gateway_mode": "external",
            "gateway_key": "present",
            "required_environment": ["OPENCODE_TRIAL_GATEWAY_URL", "OPENCODE_TRIAL_GATEWAY_KEY"],
        },
        [trial["OPENCODE_FIXTURE_KEY"], trial["OPENCODE_FIXTURE_GATEWAY"], str(home)],
    )
    assert snapshot() == before
    missing = dict(trial_env)
    del missing["OPENCODE_TRIAL_GATEWAY_KEY"]
    assert "missing trial gateway key" in run(
        prefix + ["--prompt", "missing-key"], missing, success=False
    )
    assert snapshot() == before

    path = home / ".local/share/opencode-stack/trial"
    assert not os.path.lexists(path / ".npm"), "Trial used npm's HOME-relative default cache"
    quarantine = path.with_name("trial.discarded")
    # npm-packaged launchers create Yarn state; emulate it for standalone binaries too.
    for category in ("cache", "data"):
        yarn = path / category / "yarn"
        yarn.mkdir(exist_ok=True)
    (path / "cache/yarn/v6/.tmp").mkdir(parents=True, exist_ok=True)
    (path / "data/yarn/global").mkdir(parents=True, exist_ok=True)
    discard = prefix + ["--discard"]
    discard_env = {"HOME": str(home), "OPENCODE_TRIAL_GATEWAY_URL": trial["OPENCODE_FIXTURE_GATEWAY"]}

    base.chmod(0o755)
    try:
        for command, variables, answer in (
            (prefix + ["--preflight"], trial_env, None),
            (prefix + ["--continue", "--prompt", "private-parent"], trial_env, None),
            (discard, discard_env, "discard\n"),
        ):
            assert "trial parent is not private" in run(
                command, variables, success=False, answer=answer
            )
    finally:
        base.chmod(0o700)
    assert path.is_dir() and not quarantine.exists()
    assert snapshot() == before

    assert "Discard cancelled" in run(discard, discard_env)
    assert path.is_dir() and not quarantine.exists()

    for category in ("cache", "data"):
        unexpected = path / category / "yarn/unrelated"
        unexpected.write_text("preserve")
        assert f"unknown trial contents (under {category}/yarn)" in run(
            discard, discard_env, success=False, answer="discard\n"
        )
        assert unexpected.read_text() == "preserve" and not quarantine.exists()
        unexpected.unlink()

    for parent, category in ((path, "trial root"), (path / "data", "data")):
        unrelated = parent / "unrelated-user-file"
        unrelated.write_text("unrelated user data")
        try:
            rejection = run(discard, discard_env, success=False, answer="discard\n")
            assert rejection == f"trial: unknown trial contents (under {category})\n"
            assert unrelated.read_text() == "unrelated user data" and not quarantine.exists()
        finally:
            unrelated.unlink()

    quarantine.symlink_to(home / "missing-quarantine-target", target_is_directory=True)
    assert "quarantine already exists" in run(discard, discard_env, success=False, answer="discard\n")
    assert path.is_dir() and quarantine.is_symlink()
    quarantine.unlink()

    config = path / "config/opencode/opencode.json"
    original_config = config.read_bytes()
    config.write_bytes(b"{}")
    assert "trial configuration has changed" in run(discard, discard_env, success=False, answer="discard\n")
    assert config.read_bytes() == b"{}" and not quarantine.exists()
    config.write_bytes(original_config)

    adopt = prefix + ["--adopt", "--ordinary-gateway-url", ordinary["OPENCODE_FIXTURE_GATEWAY"]]
    backup = config_path.with_name(".opencode-stack-adoption.json")
    assert "Adoption cancelled" in run(adopt, discard_env)
    assert snapshot() == before and not backup.exists()
    assert "Ordinary profile adopted" in run(adopt, discard_env, answer="adopt\n")
    adopted = snapshot()
    changed = {name for name in adopted if adopted[name] != before.get(name)}
    assert changed == {str(p.relative_to(home)) for p in (backup, config_path)}
    assert before.keys() <= adopted.keys()
    assert config.read_bytes() == original_config
    for file in (backup, config_path):
        assert trial["OPENCODE_FIXTURE_KEY"].encode() not in file.read_bytes()
        assert trial["OPENCODE_FIXTURE_GATEWAY"].encode() not in file.read_bytes()

    adopted_env = {**env, "OPENCODE_GATEWAY_KEY": ordinary["OPENCODE_FIXTURE_KEY"]}
    ordinary_command = ["opencode", "run", "--standalone"]
    assert replies[2][0] in run(ordinary_command + [prompts[2][0]], adopted_env, cwd=adopted_project)
    before_discard = snapshot()
    assert "Trial quarantined" in run(discard, discard_env, answer="discard\n")
    assert not path.exists()
    assert (quarantine / "trial/config/opencode/opencode.json").read_bytes() == original_config
    assert (quarantine / "trial/data/opencode").is_dir()
    assert (quarantine / "trial/data/opentui").is_dir()
    for category in ("cache", "data"):
        assert (quarantine / "trial" / category / "yarn").is_dir()
    assert "no trial to discard" in run(discard, discard_env, success=False, answer="discard\n")
    assert not path.exists()
    interrupted = base / ".trial-cafebabe"
    (interrupted / "config/opencode").mkdir(parents=True, mode=0o700)
    (interrupted / "config/opencode/opencode.json").write_bytes(original_config[:25])
    assert "Interrupted trial staging removed." in run(discard, discard_env, answer="discard\n")
    assert not interrupted.exists() and not path.exists()
    assert snapshot() == before_discard, "Discard modified the adopted profile or ordinary session state"
    assert replies[2][1] in run(ordinary_command + ["--continue", prompts[2][1]],
                                adopted_env, cwd=adopted_project)

    rollback = prefix + ["--rollback-adoption"]
    rollback_env = {"HOME": str(home)}
    backup_before = backup.read_bytes()
    damaged = json.loads(backup_before)
    damaged["migration"]["profile"] = "0" * 64
    damaged_bytes = json.dumps(damaged).encode()
    backup.write_bytes(damaged_bytes)
    adopted_profile = config_path.read_bytes()
    assert "invalid adoption backup" in run(
        rollback, rollback_env, success=False, answer="rollback\n"
    )
    assert backup.read_bytes() == damaged_bytes
    assert config_path.read_bytes() == adopted_profile
    backup.write_bytes(backup_before)
    assert "Ordinary profile restored" in run(rollback, rollback_env, answer="rollback\n")
    assert not backup.exists() and config_path.read_bytes() == before[str(config_path.relative_to(home))]
    assert replies[0][1] in run(ordinary_command + ["--continue", prompts[0][1]], env)
    for gateway, expected in zip((original, trial, ordinary), prompts):
        sent = (Path(gateway["OPENCODE_FIXTURE_DIR"]) / "requests").read_text().splitlines()
        assert [p for p in sent if p != "background"] == expected
    print("The ordinary binary used the adopted endpoint after discard, then resumed its original session after rollback.")


def exercise_managed(home, binary):
    prompts = ["alpha-" + secrets.token_hex(4), "alpha-" + secrets.token_hex(4)]
    replies = ["ORCHID" + secrets.token_hex(4), "COBALT" + secrets.token_hex(4)]
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        fixture = home / "upstream"
        fixture.mkdir()
        server.directory = fixture
        server.calls = []
        server.assignment_routing = False
        server.votes = []
        (fixture / "requests").touch()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            upstream_url = f"http://127.0.0.1:{server.server_port}/v1"
            profile, fixture_env = generate_inputs(upstream_url, KEY)
            for prompt, reply in zip(prompts, replies):
                (fixture / prompt).write_text(json.dumps([reply, "unused", prompt, "unused", False]))
            profile_path = home / "managed-profile.json"
            profile_path.write_text(json.dumps(profile))
            profile_path.chmod(0o600)
            litellm = Path(sys.executable).with_name("litellm")
            if not litellm.is_file():
                litellm = Path.home() / ".config/rex/gateway/runtime/litellm-venv/bin/litellm"
            env = {
                "PATH": os.environ["PATH"],
                "HOME": str(home),
                "TERM": "xterm-256color",
                "LANG": "en_US.UTF-8",
                "OPENCODE_TRIAL_PROFILE": str(profile_path),
                "OPENCODE_TRIAL_LITELLM": str(litellm),
                **{name: value for name, value in fixture_env.items() if value},
            }
            prefix = [sys.executable, "-B", str(TRIAL), "--binary", binary]
            trial_root = home / ".local/share/opencode-stack/trial"
            gateway_dir = trial_root / "state/gateway"

            def run(*args):
                result = subprocess.run(
                    prefix + list(args), cwd=fixture, env=env,
                    capture_output=True, text=True, timeout=90,
                )
                assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
                return result.stdout + result.stderr

            def assert_gateway_stopped():
                assert not (gateway_dir / "gateway.pid").exists(), "managed gateway PID was not cleared"
                config = json.loads((trial_root / "config/opencode/opencode.json").read_text())
                url = config["providers"]["local-gateway"]["settings"]["baseURL"]
                try:
                    build_opener(ProxyHandler({})).open(
                        Request(url + "/models", headers={"Authorization": "Bearer invalid"}), timeout=1
                    ).close()
                except HTTPError:
                    raise AssertionError("managed trial gateway is still listening after client exit") from None
                except (URLError, OSError):
                    pass
                else:
                    raise AssertionError("managed trial gateway is still listening after client exit")

            forbidden = [str(home), str(profile_path), str(litellm), KEY]
            setup_handoff(
                home,
                env,
                {
                    "state": "fresh",
                    "gateway_mode": "managed",
                    "gateway_key": "managed",
                    "gateway_profile": "present",
                    "required_environment": ["OPENCODE_TRIAL_PROFILE"],
                },
                forbidden,
            )
            assert not trial_root.exists(), "Setup handoff modified trial state"
            assert replies[0] in run("--prompt", prompts[0])
            manifest = json.loads((trial_root / "trial.json").read_text())
            assert "gateway" in manifest
            assert_gateway_stopped()
            assert replies[1] in run("--continue", "--prompt", prompts[1])
            assert_gateway_stopped()
            managed_before = (
                (trial_root / "trial.json").read_bytes(),
                (trial_root / "config/opencode/opencode.json").read_bytes(),
            )
            setup_handoff(
                home,
                env,
                {
                    "state": "existing",
                    "gateway_mode": "managed",
                    "gateway_key": "managed",
                    "gateway_profile": "present",
                    "required_environment": ["OPENCODE_TRIAL_PROFILE"],
                },
                [*forbidden, manifest["gateway"]["url"]],
            )
            assert managed_before == (
                (trial_root / "trial.json").read_bytes(),
                (trial_root / "config/opencode/opencode.json").read_bytes(),
            )
            sent = [p for p in (fixture / "requests").read_text().splitlines() if p != "background"]
            assert sent == prompts, sent
            discard = subprocess.run(
                [sys.executable, "-B", str(TRIAL), "--discard"],
                env={"HOME": str(home)}, input="discard\n", capture_output=True, text=True, timeout=30,
            )
            assert discard.returncode == 0, (discard.stdout, discard.stderr)
            assert "Trial quarantined" in discard.stdout
            assert not trial_root.exists()
            quarantine = trial_root.with_name("trial.discarded")
            assert (quarantine / "trial/trial.json").is_file()
            assert not (quarantine / "trial/state/gateway/gateway.pid").exists()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print("The managed trial launched disposable LiteLLM gateways, persisted a managed session, and stopped them on exit.")


def exercise_engram(home, binary, gateway):
    project = home / "project"
    project.mkdir()
    (home / "bin").mkdir()
    (home / "bin/opencode").symlink_to(binary)
    fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
    prompt = "alpha-" + secrets.token_hex(4)
    reply = "BASALT" + secrets.token_hex(4)
    resume_prompt = "beta-" + secrets.token_hex(4)
    resume_reply = "CEDAR" + secrets.token_hex(4)
    conversation = json.dumps([reply, resume_reply, prompt, resume_prompt, False])
    (fixture / prompt).write_text(conversation)
    (fixture / resume_prompt).write_text(conversation)
    source = home / "fixture-engram"
    source.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "directory = Path(os.environ['ENGRAM_DATA_DIR'])\n"
        "directory.mkdir(parents=True, exist_ok=True)\n"
        "(directory / 'saved.json').write_text(json.dumps(sys.argv[1:]))\n"
        "print('Memory saved: fixture')\n"
    )
    source.chmod(0o700)
    personal = home / ".engram/original.json"
    personal.parent.mkdir(mode=0o700)
    personal.write_text("ordinary memory")
    personal_binary = home / ".local/bin/engram"
    personal_binary.parent.mkdir(parents=True, mode=0o700)
    (home / ".local").chmod(0o700)
    personal_binary.write_text("ordinary binary")
    personal_binary.chmod(0o700)
    env = {
        "PATH": str(home / "bin") + os.pathsep + os.environ["PATH"],
        "HOME": str(home),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "OPENCODE_TRIAL_GATEWAY_URL": gateway["OPENCODE_FIXTURE_GATEWAY"],
        "OPENCODE_TRIAL_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
    }
    trial_root = home / ".local/share/opencode-stack/trial"

    def run(*args, success=True, answer=None):
        result = subprocess.run(
            [sys.executable, "-B", str(TRIAL), *args],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL if answer is None else None,
            input=answer,
        )
        assert (result.returncode == 0) == success, (result.returncode, result.stdout, result.stderr)
        return result.stdout + result.stderr

    assert "engram binary" in run("--engram-binary", "relative/engram", success=False)
    assert not trial_root.exists()
    assert reply in run("--engram-binary", str(source), "--prompt", prompt)
    installed = trial_root / ".local/bin/engram"
    plugin = trial_root / "config/opencode/plugins/engram-memory"
    source_plugin = Path(__file__).resolve().parents[1] / "opencode/plugins/engram-memory"
    assert installed.read_bytes() == source.read_bytes()
    assert (installed.stat().st_mode & 0o777) == 0o700
    assert not installed.is_symlink()
    assert sorted(entry.name for entry in plugin.iterdir()) == sorted(
        entry.name for entry in source_plugin.iterdir()
    )
    for entry in source_plugin.iterdir():
        assert (plugin / entry.name).read_bytes() == entry.read_bytes()
    config = json.loads((trial_root / "config/opencode/opencode.json").read_text())
    assert config["plugins"] == [{"package": "./plugins/engram-memory"}]
    assert config["instructions"] == ["./plugins/engram-memory/instructions.md"]
    assert personal.read_text() == "ordinary memory"
    assert personal_binary.read_text() == "ordinary binary"
    assert json.loads(run("--preflight"))["trial_state"] == "existing"

    candidate = {
        "kind": "checkpoint",
        "category": "testing",
        "topic": "testing/fixture-checkpoint",
        "text": "Trial checkpoint",
        "evidence": "Fixture isolated memory evidence.",
        "source": "",
    }
    plan = {
        "candidate_digest": hashlib.sha256(
            json.dumps(candidate, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest(),
        "action": "save",
        "old_id": None,
        "old_text": None,
        "fingerprint": None,
    }
    policy = plugin / "memory.py"
    stored = subprocess.run(
        [sys.executable, "-B", str(policy)],
        cwd=project,
        env={"HOME": str(trial_root), "PATH": os.defpath},
        input=json.dumps({
            "operation": "commit",
            "root": str(project),
            "candidate": candidate,
            "session": "fixture-session",
            "verdict": "sprint",
            "plan": plan,
            "review": None,
        }),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert stored.returncode == 0, (stored.stdout, stored.stderr)
    assert json.loads(stored.stdout)["action"] == "saved", stored.stdout
    saved = trial_root / ".engram/opencode-policy/engram/saved.json"
    arguments = json.loads(saved.read_text())
    assert arguments[:3] == [
        "save", "testing/fixture-checkpoint",
        "Trial checkpoint\nEvidence: Fixture isolated memory evidence.",
    ]
    assert arguments[3] == "--project" and arguments[4].startswith("opencode-")
    assert arguments[5:7] == ["--type", "checkpoint"] and arguments[7] == "--topic"
    assert arguments[8].startswith("opencode-memory/")
    assert sorted(path.name for path in personal.parent.iterdir()) == ["original.json"]

    other = home / "other-engram"
    other.write_text("#!/bin/sh\necho other\n")
    other.chmod(0o700)
    denied = run("--continue", "--engram-binary", str(other), "--prompt", resume_prompt,
                 success=False)
    assert "trial configuration has changed" in denied
    assert installed.read_bytes() == source.read_bytes()
    original = installed.read_bytes()
    installed.write_bytes(b"tampered")
    assert "trial configuration has changed" in run(
        "--continue", "--prompt", resume_prompt, success=False
    )
    assert "trial configuration has changed" in run("--discard", answer="discard\n", success=False)
    assert not trial_root.with_name("trial.discarded").exists()
    installed.write_bytes(original)
    installed.chmod(0o700)

    runtime = trial_root / ".engram/opencode-policy/engram/state.json"
    runtime.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    runtime.parent.chmod(0o700)
    runtime.parent.parent.chmod(0o700)
    runtime.parent.parent.parent.chmod(0o700)
    runtime.write_text("fresh trial memory")
    runtime.chmod(0o600)
    assert resume_reply in run("--continue", "--prompt", resume_prompt)
    discarded = run("--discard", answer="discard\n")
    assert "Trial quarantined" in discarded
    assert not trial_root.exists()
    quarantined = trial_root.with_name("trial.discarded") / "trial"
    assert (quarantined / ".local/bin/engram").read_bytes() == source.read_bytes()
    assert (quarantined / "config/opencode/plugins/engram-memory/memory.py").read_bytes() == (
        source_plugin / "memory.py"
    ).read_bytes()
    assert (quarantined / ".engram/opencode-policy/engram/state.json").read_text() == (
        "fresh trial memory"
    )
    assert json.loads(
        (quarantined / ".engram/opencode-policy/engram/saved.json").read_text()
    ) == arguments
    assert personal.read_text() == "ordinary memory"
    assert personal_binary.read_text() == "ordinary binary"
    assert sorted(path.name for path in personal.parent.iterdir()) == ["original.json"]
    print("The trial installed only a verified Engram copy and bundled plugin, then quarantined them.")


if __name__ == "__main__":
    with (tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as managed,
          tempfile.TemporaryDirectory() as engram_home,
          gateway_session() as first, gateway_session() as second, gateway_session() as third):
        binary = str(Path(os.environ["OPENCODE_TEST_BINARY"]).resolve())
        exercise(Path(tmp), binary, first, second, third)
        exercise_managed(Path(managed), binary)
        exercise_engram(Path(engram_home), binary, third)
