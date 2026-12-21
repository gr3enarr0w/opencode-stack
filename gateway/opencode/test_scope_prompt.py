"""Exercise a child edit in the native terminal with a user permission prompt."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time

from test_cli_ux import ANSI, gateway_session
from test_development_agents_integration import DevelopmentProvider, PARENT, SUCCESS, FAILURE, install, client_config


def check(gateway, allow, alias="auto", *, write_path="candidate.json", offer_source_dir=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        for name in ["home", "project", "config/opencode", "data", "cache", "state"]:
            (root / name).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", project], check=True)
        config = client_config(gateway["OPENCODE_FIXTURE_GATEWAY"])
        models = config["providers"]["local-gateway"]["models"]
        models[alias] = {**models["auto"], "name": alias}
        config["permissions"] = [{"action": "*", "resource": "*", "effect": "deny"}]
        conf = root / "config/opencode/opencode.json"
        conf.write_text(json.dumps(config))
        env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "TERM": "xterm-256color",
               "OPENCODE_CONFIG": str(conf), "OPENCODE_GATEWAY_KEY": gateway["OPENCODE_FIXTURE_KEY"],
               "OPENCODE_DISABLE_FREE_MODELS": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true",
               "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true"}
        env.update({f"XDG_{n.upper()}_HOME": str(root / n) for n in ("config", "data", "cache", "state")})
        target = project / write_path
        original = None
        if offer_source_dir is None:
            install(project, dict(developer_files=[write_path], test_files=[], checks=[]),
                    "install", interactive=True, gateway_alias=alias)
        else:
            target.parent.mkdir(parents=True)
            original = b"value = 1\n"
            target.write_bytes(original)
            subprocess.run(["git", "add", "--", write_path], cwd=project, check=True)
            installer = Path(__file__).resolve().parents[1] / "install_development_agents.py"
            subprocess.run([sys.executable, str(installer), "install", "--project", ".",
                            "--offer-source-dir", offer_source_dir], cwd=project, check=True)
        fixture = Path(gateway["OPENCODE_FIXTURE_DIR"])
        expected = "fixture-deep" if alias == "deep" else "fixture-light"
        (fixture / "assignment").write_text(json.dumps({
            "role": "stack-developer", "prompted": True, "expected_model": expected,
            "write_path": write_path,
        }))
        def assert_unchanged(message):
            if original is None:
                assert not target.exists(), message
            else:
                assert target.read_bytes() == original, message

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 120, 0, 0))
        proc = subprocess.Popen([os.environ["OPENCODE_TEST_BINARY"], "mini", "--standalone", "--agent",
                                 "stack-orchestrator", "--prompt", PARENT],
                                cwd=project, env=env, stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        try:
            raw = b""
            answered = False
            rejected = False
            prompt_markers = (write_path.encode(), b"Allow once", b"Reject")
            outcome = (SUCCESS if allow else FAILURE).encode()
            end = time.monotonic() + 35
            while time.monotonic() < end:
                if not select.select([master], [], [], 0.2)[0]:
                    if proc.poll() is not None:
                        break
                    continue
                chunk = os.read(master, 65536)
                if not chunk:
                    break
                raw += chunk
                if b"\x1b[6n" in chunk:
                    os.write(master, b"\x1b[1;1R")
                visible = ANSI.sub(b"", raw)
                if not answered and all(s in visible for s in prompt_markers):
                    assert_unchanged("Child wrote before the user's decision")
                    os.write(master, b"\r" if allow else b"\x1b")
                    answered = True
                if answered and not allow and not rejected and b"Reject permission" in visible:
                    os.write(master, b"\r")
                    rejected = True
                if answered and outcome in visible:
                    break
            assert answered, "Expected an edit request in Mini"
            assert outcome in ANSI.sub(b"", raw), "Parent did not report the expected decision"
            if allow:
                assert target.read_bytes() == b"{}\n"
            else:
                assert_unchanged("Rejected edit reached disk")
        finally:
            proc.terminate()
            os.close(master)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    with gateway_session(DevelopmentProvider) as session:
        check(session, False)
        check(session, True)
        check(session, True, "deep")
        check(session, False, write_path="src/candidate.py", offer_source_dir="src")
        check(session, True, write_path="src/candidate.py", offer_source_dir="src")
    print("OpenCode Mini respected denial and one-time approval of a delegated edit.")
