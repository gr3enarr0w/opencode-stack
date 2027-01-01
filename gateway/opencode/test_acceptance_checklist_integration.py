#!/usr/bin/env python3
"""Observe #560 in an installed OpenCode TUI using isolated synthetic services."""

import argparse
import json
from pathlib import Path
import pwd
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
GATEWAY = HERE.parent
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

from test_acceptance_checklist import Fixture, REPO
from test_gsd_intake_integration import Provider, binary_path, prepare_fixture
from test_session_handoff_integration import PtyClient

PROMPT = "Read the frozen acceptance checklist status for this disposable project."
STALE = "Check the same frozen acceptance checklist after the source issue edit."
STATUS_REPLY = "Checklist: alpha and beta passed. Desktop remains unverified."
STALE_REPLY = "Checklist: source revision changed. Scope decision required."


def fixture_tracker(root, issue, env):
    """The real tracker adapter sees an exact synthetic GitHub GET, with all writes refused."""
    fixture = root / "issue.json"
    fixture.write_text(json.dumps(issue))
    bin_dir = root / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"if sys.argv[1:] == {['api', '--hostname', 'github.com', '--method', 'GET', '-H', 'Accept: application/vnd.github+json', '-H', 'X-GitHub-Api-Version: 2022-11-28', f'repos/{REPO}/issues/{issue["number"]}']!r}:\n"
        f"    print(open({str(fixture)!r}).read())\n"
        "else:\n"
        "    print('synthetic tracker denied request', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
    )
    gh.chmod(0o700)
    env.update(PATH=str(bin_dir) + os.pathsep + env["PATH"],
               OPENCODE_TRACKER_REPO=REPO, OPENCODE_TRACKER_RECONCILE="1")
    return fixture


def observe(binary, project, env, prompt, expected):
    client = PtyClient([str(binary), "--standalone", "--auto"], project, env)
    try:
        assert client.wait(lambda screen: "Auto" in screen or "Orchestrator" in screen, 30), client.visible()[-1800:]
        client.submit(prompt)
        assert client.wait(lambda screen: expected in screen, 45), client.visible()[-3500:]
    finally:
        client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary")
    args = parser.parse_args(argv)
    binary = Path(binary_path(args.binary)).resolve()
    with tempfile.TemporaryDirectory(prefix="opencode-checklist-") as directory, \
            ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        root = Path(directory).resolve()
        _, _, env = prepare_fixture(root, server.server_port)
        fixture = Fixture(root)
        issue_file = fixture_tracker(root, fixture.issue, env)
        version = subprocess.run([str(binary), "--version"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, check=True, timeout=15, text=True).stdout.strip()
        parsed = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
        assert parsed and tuple(map(int, parsed.groups())) >= (2, 7, 0), version

        # This is a trusted synthetic BMAD review for the fixture. It deliberately
        # lacks the Desktop requirement even though code and terminal checks passed.
        with patch("test_acceptance_checklist.OWNER", pwd.getpwuid(os.getuid()).pw_name):
            fixture.checklist_id = fixture.store().freeze_acceptance(
                fixture.frozen, owner=pwd.getpwuid(os.getuid()).pw_name, authorized=True,
            )
            (fixture.project / "src/alpha.py").write_text("alpha = 7\n")
            (fixture.project / "src/beta.py").write_text("beta = 7\n")
            revision = fixture.commit("synthetic delivery candidate")
            fixture.record(fixture.review([
                (0, "alpha-test", "pass", "alpha returned seven"),
                (1, "beta-test", "pass", "beta returned seven"),
                (2, "tui", "pass", "synthetic terminal observation"),
            ]))
        command = shlex.join([sys.executable, "-B", str(HERE / "opencode_stack.py"), "acceptance",
                              "--project", str(fixture.project), "--state-dir", str(fixture.state),
                              "status", fixture.checklist_id])
        server.scenarios = {
            PROMPT: {
                "name": "current", "done": STATUS_REPLY,
                "steps": [{"name": "status", "command": command,
                           "expect": ['"status": "pass"', '"status": "unverified"',
                                      '"missing": ["desktop"]', revision]}],
            },
            STALE: {
                "name": "stale", "done": STALE_REPLY,
                "steps": [{"name": "changed_issue", "command": command,
                           "expect": ["issue revision or original criteria changed"]}],
            },
        }
        server.actions, server.records, server.observations, server.errors = [], [], [], []
        threading.Thread(target=server.serve_forever, daemon=True).start()

        observe(binary, fixture.project, env, PROMPT, STATUS_REPLY)
        issue_file.write_text(json.dumps(dict(fixture.issue, body=fixture.issue["body"] + "\nnew scope\n")))
        observe(binary, fixture.project, env, STALE, STALE_REPLY)
        assert not server.errors, server.errors
        assert [row["step"] for row in server.observations] == ["status", "changed_issue"], server.observations
        print("ACCEPTANCE_560 " + json.dumps({
            "binary": str(binary), "version": version, "fixture_revision": revision,
            "surface": "installed_tui", "services": ["loopback scripted model", "synthetic read-only tracker"],
            "desktop": "unverified", "changed_issue": "blocked",
        }, sort_keys=True))


if __name__ == "__main__":
    main()
