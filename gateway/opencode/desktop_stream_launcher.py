#!/usr/bin/env python3
"""Fail-closed launcher for isolated OpenCode Desktop verification."""

import argparse
import http.client
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import gateway_stream as gs
import test_gateway_stream_integration as fixture

BUNDLE = Path("/Applications/OpenCode.app")
BINARY = BUNDLE / "Contents/MacOS/OpenCode"
PLIST = BUNDLE / "Contents/Info.plist"
KEY = "OPENCODE_GATEWAY_KEY"
WAIT = 720
OBS_KEYS = {"streaming", "denied", "cancellation", "malformed_stream"}


class LauncherError(Exception):
    pass


def fail(message):
    raise LauncherError(message)


def under(path, root, *, directory=False):
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        fail("fixture path is unavailable")
    if resolved != root and root not in resolved.parents:
        fail("fixture path escapes root")
    if directory and not resolved.is_dir():
        fail("fixture directory is invalid")
    if not directory and not resolved.is_file():
        fail("fixture file is invalid")
    return resolved


def load_scenario(path, root):
    if not path.is_absolute():
        fail("scenario path is invalid")
    target = under(path, root)
    if target != root / "desktop-scenario.json":
        fail("scenario path is invalid")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        fail("scenario could not be read")
    if not isinstance(data, dict):
        fail("scenario is invalid")
    endpoint = data.get("endpoint")
    try:
        parsed = gs.parse_endpoint(endpoint)
    except (gs.ConfigError, ValueError, TypeError):
        fail("endpoint is invalid")
    if (parsed.get("canonical") != endpoint or parsed.get("scheme") != "http"
            or parsed.get("host") != "127.0.0.1"
            or not isinstance(parsed.get("port"), int)
            or not 1 <= parsed["port"] <= 65535
            or parsed.get("path") != "/v1"):
        fail("endpoint is invalid")
    if data.get("identity_header") != gs.IDENTITY_HEADER:
        fail("identity header is invalid")
    if data.get("server_identity") != fixture.IDENTITY:
        fail("server identity is invalid")
    if data.get("surface") != "desktop" or data.get("schema_version") != 1:
        fail("scenario schema is invalid")
    bounds = data.get("boundaries")
    if not isinstance(bounds, dict) or tuple(bounds.get("routes", ())) != tuple(gs.DESKTOP_DENIED_ROUTES):
        fail("boundary routes are invalid")
    if bounds.get("expected_status") != 404:
        fail("boundary status is invalid")
    if not isinstance(data.get("credential_ref"), str) or not data["credential_ref"].strip():
        fail("credential reference is invalid")
    signed = ("allowed", "denied", "cancellation", "malformed")
    shapes = {"allowed": {"model", "prompt", "final_text", "evidence_file", "evidence_sentinel", "tool"},
              "denied": {"model", "prompt"},
              "cancellation": {"model", "prompt", "first_text"},
              "malformed": {"model", "prompt"}}
    for name in signed:
        block = data.get(name)
        if not isinstance(block, dict) or set(block) != shapes[name]:
            fail("scenario block is invalid")
        for field in shapes[name]:
            if not isinstance(block[field], str) or not block[field]:
                fail("scenario field is invalid")
        if block["model"] != "auto":
            fail("scenario model is invalid")
    return data, parsed


def direct(parsed, token, path):
    conn = http.client.HTTPConnection(parsed["host"], parsed["port"], timeout=10)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + token,
                     "Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        raw = resp.read(gs.MAX_RESPONSE + 1)
        return resp.status, resp.getheader(gs.IDENTITY_HEADER), raw
    except (OSError, http.client.HTTPException, socket.timeout):
        fail("gateway probe failed")
    finally:
        conn.close()


def probe(scenario, parsed, token):
    status, ident, raw = direct(parsed, token, "/v1/models")
    if status != 200 or ident != scenario["server_identity"] or len(raw) > gs.MAX_RESPONSE:
        fail("gateway identity probe failed")
    try:
        data = json.loads(raw.decode("utf-8")).get("data")
    except (UnicodeDecodeError, ValueError, AttributeError):
        fail("models probe failed")
    if (not isinstance(data, list) or len(data) != 1
            or not isinstance(data[0], dict) or data[0].get("id") != "auto"):
        fail("models probe mismatch")
    statuses = {}
    for route in gs.DESKTOP_DENIED_ROUTES:
        code, got, _ = direct(parsed, token, route)
        if got != scenario["server_identity"] or code != 404:
            fail("boundary probe failed")
        statuses[route] = code
    return statuses


def desktop_running():
    try:
        done = subprocess.run(["/bin/ps", "-axo", "comm="], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        fail("process inspection failed")
    if done.returncode != 0:
        fail("process inspection failed")
    return any(os.path.basename(line.strip()) == "OpenCode" for line in done.stdout.splitlines() if line.strip())


def app_version():
    if not BINARY.is_file() or not os.access(BINARY, os.X_OK):
        fail("installed app missing")
    try:
        with PLIST.open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        fail("app metadata unavailable")
    name, version = info.get("CFBundleName"), info.get("CFBundleShortVersionString")
    if not isinstance(name, str) or not name.strip() or not isinstance(version, str) or not version.strip():
        fail("app metadata invalid")
    return name.strip(), version.strip()


def write_instructions(root, scenario):
    payload = {"project": str(root / "project"),
               "prompts": {k: {"model": scenario[k]["model"], "prompt": scenario[k]["prompt"]}
                           for k in ("allowed", "denied", "cancellation", "malformed")},
               "steps": 4}
    target = root / "instructions.json"
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            json.dump(payload, handle)
    except Exception:
        if fd is not None:
            os.close(fd)
        try:
            target.unlink()
        except OSError:
            pass
        raise


def wait(root, child):
    target = root / "observations.json"
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if child.poll() is not None:
            fail("desktop exited early")
        if target.exists():
            return under(target, root)
        time.sleep(1)
    fail("timed out waiting for observations")


def check_effective_picker(config, provider):
    if not isinstance(config, dict):
        fail("effective picker invalid")
    try:
        models = config["providers"][provider]["models"]
        agents = config["agents"]
    except (KeyError, TypeError):
        fail("effective picker invalid")
    if (not isinstance(models, dict) or set(models) != {"auto"}
            or not isinstance(models["auto"], dict)
            or models["auto"].get("name") != "Auto"
            or config.get("model") != f"{provider}/auto"
            or config.get("small_model") != f"{provider}/auto"):
        fail("effective model picker mismatch")
    if (config.get("default_agent") != "orchestrator"
            or not isinstance(agents, dict)
            or agents.get("orchestrator") != {"mode": "primary"}):
        fail("effective agent picker mismatch")


def report_from(root, scenario, token, statuses, name, version, expected_config):
    path = under(root / "observations.json", root)
    if path.stat().st_mode & 0o077:
        fail("observations are not private")
    try:
        obs = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        fail("observations invalid")
    if not isinstance(obs, dict) or set(obs) != OBS_KEYS:
        fail("observations invalid")
    rendered = json.dumps(obs, sort_keys=True)
    if token in rendered:
        fail("observations leak credentials")
    if json.loads(under(root / "config/opencode/opencode.json", root).read_text()) != expected_config:
        fail("fixture config changed")
    report = {"schema_version": 1, "surface": "desktop",
              "client": {"name": name, "version": version, "kind": "desktop"},
              "identity": {"expected": scenario["server_identity"], "verified": True},
              "streaming": obs["streaming"], "denied": obs["denied"],
              "cancellation": obs["cancellation"], "malformed_stream": obs["malformed_stream"],
              "boundaries": {"statuses": statuses, "unreachable": True}}
    try:
        gs.validate_desktop_verification(report, expected_identity=fixture.IDENTITY,
            allowed_model="auto", denied_model="auto",
            final_text=scenario["allowed"]["final_text"], tool_name="read")
    except (gs.DesktopClientError, ValueError, TypeError, KeyError):
        fail("verification invalid")
    return report


def run(path):
    cwd = Path.cwd().resolve()
    root = cwd.parent.resolve()
    if root.name != "desktop-client" or cwd != root / "project":
        fail("fixture root invalid")
    scenario, parsed = load_scenario(path, root)
    expected_env = {"HOME": str(root / "home"),
                    "OPENCODE_CONFIG": str(root / "config/opencode/opencode.json"),
                    "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
                    "XDG_CACHE_HOME": str(root / "cache"), "XDG_STATE_HOME": str(root / "state")}
    for k, v in expected_env.items():
        if os.environ.get(k) != v:
            fail("environment invalid")
    for folder in ("home", "config/opencode", "data", "cache", "state", "project"):
        under(root / folder, root, directory=True)
    plan = fixture.local_plan(endpoint=parsed["canonical"])
    check_home = root / "check-home"
    check_home.mkdir(mode=0o700)
    plan["services"]["client"]["adopt"] = True
    preview = fixture.install_plan.preview(plan, check_home)
    prepared = gs.prepare_clients(preview, server_identity=fixture.IDENTITY)
    if scenario["credential_ref"] != prepared["credential_ref"]:
        fail("credential reference mismatch")
    expected_config = fixture.prepared_client_config(prepared, "desktop", "auto")
    check_effective_picker(expected_config, prepared["provider"])
    config_path = under(root / "config/opencode/opencode.json", root)
    try:
        if json.loads(config_path.read_text(encoding="utf-8")) != expected_config:
            fail("fixture config mismatch")
    except (OSError, ValueError):
        fail("fixture config unreadable")
    token = os.environ.get(KEY)
    if not isinstance(token, str) or not gs.TOKEN.fullmatch(token):
        fail("credential missing")
    isolation = {
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    }
    if any(os.environ.get(k) != v for k, v in isolation.items()):
        fail("fixture isolation flags missing")
    statuses = probe(scenario, parsed, token)
    if desktop_running():
        fail("desktop already running")
    name, version = app_version()
    # The normal managed service survives quitting the UI. Never attach a
    # fixture to it or stop it. Use the isolated XDG service configuration.
    service_config = root / "config/opencode/service.json"
    port = fixture.free_port()
    if port == 49374:
        fail("reserved service port")
    with service_config.open("x", encoding="utf-8") as handle:
        json.dump({"port": port}, handle)
    write_instructions(root, scenario)
    env = {**expected_env, **isolation, KEY: token, "PATH": os.environ["PATH"],
           "LANG": "en_US.UTF-8", "CFFIXED_USER_HOME": str(root / "home")}
    try:
        child = subprocess.Popen([str(BINARY), str(cwd)], cwd=str(cwd), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    except OSError:
        fail("launch failed")
    try:
        wait(root, child)
        if child.poll() is not None:
            fail("desktop exited early")
        return report_from(root, scenario, token, statuses, name, version, expected_config)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        if (service_config.is_file() and not service_config.is_symlink()
                and json.loads(service_config.read_text()).get("port") == port):
            # The bundled CLI manages only the isolated service lifecycle.
            # All observed model turns must come from the GUI.
            subprocess.run([str(BUNDLE / "Contents/Resources/opencode-cli"),
                            "service", "stop"], cwd=cwd, env=env, timeout=20,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True)


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--gateway-stream-verify", required=True)
    try:
        args = parser.parse_args()
    except SystemExit:
        print("launcher: invalid invocation", file=sys.stderr)
        return 2
    try:
        report = run(Path(args.gateway_stream_verify))
    except LauncherError as error:
        print("launcher:", error, file=sys.stderr)
        return 1
    except Exception:
        print("launcher: unexpected failure", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
