"""Small companion for the native Claude subscription session.

Uses only the pinned native CLI at ~/.local/bin/claude.  It never reads or
exports credentials and never stores identities, tokens, paths, or raw CLI
messages.  State contains only status transitions and expiry estimates; quota
readout uses a separate private file written only by opt-in claude_quota
capture.
"""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import personal_calibration as pc

try:
    import claude_quota as cq
except ImportError:
    from . import claude_quota as cq

WARN_DAYS = 10
STATUS_TIMEOUT = 10
STATE_SCHEMA = 1
STATE_LIMIT = 16384
TRANSITIONS_LIMIT = 12
STATUSES = ("signed_in", "signed_out", "expired", "unresolved")
AUTH_ENV_VARS = (*pc.CLAUDE_ENV_VARS, "CLAUDE_CONFIG_DIR", "OPENCODE_GATEWAY_KEY")
DIAGNOSES = (
    "within_prior_expiry_window",
    "unexpected_early_logout",
    "after_prior_expiry_estimate",
    "prior_expiry_unknown",
)
REASONS = {
    "binary_missing": "native Claude CLI not found at ~/.local/bin/claude",
    "status_unavailable": "native status could not be read",
    "malformed_status": "native status output was malformed",
    "unsupported_auth": "native login is not a claude.ai subscription session",
    "expiry_missing": "native status did not include loginExpiresAt",
    "expiry_invalid": "native status loginExpiresAt was not a valid UTC timestamp",
}
TEXT_EXPIRY = re.compile(
    r"Sign-in ends:\s*between\s+(\d{4}-\d{2}-\d{2})\s+and\s+(\d{4}-\d{2}-\d{2})"
    r"\s*\(\s*([^)]+?)\s*\)"
)


def claude_binary(home=None):
    """Return the pinned native CLI path; do not search PATH."""
    return (Path.home() if home is None else Path(home)) / ".local/bin/claude"


def state_path(home=None, env=None):
    environ = os.environ if env is None else env
    base = environ.get("XDG_STATE_HOME")
    if not base or not Path(base).is_absolute():
        base = (Path.home() if home is None else Path(home)) / ".local/state"
    return Path(base) / "opencode" / "claude-session" / "state.json"


def quota_state_path(home=None, env=None, state=None, quota_state=None):
    if quota_state is not None:
        return Path(quota_state)
    if state is not None:
        return Path(state).parent / "quota.json"
    return cq.state_path(home=home, env=env)


def _quota_readout(home=None, env=None, state=None, quota_state=None, now=None):
    try:
        path = quota_state_path(home=home, env=env, state=state, quota_state=quota_state)
        return cq.readout(state=path, home=home, env=env, now=now)
    except Exception:
        try:
            return cq.unknown_readout()
        except Exception:
            return None


def clean_environment(env=None):
    clean = pc.claude_environment() if env is None else dict(env)
    for name in AUTH_ENV_VARS:
        clean.pop(name, None)
    return clean


def _utcnow(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return now.astimezone(timezone.utc)
    parsed = _parse_utc(now)
    if parsed is None:
        raise ValueError("now must be an ISO UTC timestamp")
    return parsed


def _parse_utc(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or "T" not in text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _iso_utc(value):
    value = value.astimezone(timezone.utc)
    base = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        base += "." + f"{value.microsecond:06d}".rstrip("0")
    return base + "Z"


def _parse_text_earlier(text, latest):
    if not isinstance(text, str):
        return None
    match = TEXT_EXPIRY.search(text)
    if not match:
        return None
    try:
        earlier_date = date.fromisoformat(match.group(1))
        later_date = date.fromisoformat(match.group(2))
    except ValueError:
        return None
    text_latest = _parse_utc(match.group(3))
    if text_latest is None or text_latest != latest:
        return None
    if later_date != latest.date() or earlier_date > later_date:
        return None
    earlier = datetime(earlier_date.year, earlier_date.month, earlier_date.day, tzinfo=timezone.utc)
    return earlier if earlier <= latest else None


def _run_status(runner, binary, env, extra=()):
    command = [str(binary), "auth", "status", *extra]
    try:
        return runner(command, env=env, capture_output=True, text=True, timeout=STATUS_TIMEOUT)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def _parse_status_json(proc):
    if proc is None or type(getattr(proc, "returncode", None)) is not int:
        return None
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or type(data.get("loggedIn")) is not bool:
        return None
    logged_in = data["loggedIn"]
    if logged_in is False:
        if proc.returncode == 0:
            return {"logged_in": False}
        if proc.returncode == 1 and data.get("authMethod") in (None, "none"):
            return {"logged_in": False}
        return None
    if proc.returncode != 0:
        return None
    return {
        "logged_in": True,
        "auth_method": data.get("authMethod"),
        "login_expires_at": data.get("loginExpiresAt"),
    }


def _base_result(now):
    return {
        "status": "unresolved",
        "reason": None,
        "observed_at": _iso_utc(now),
        "expires_earlier": None,
        "expires_latest": None,
        "warning": None,
        "diagnosis": None,
        "state_recorded": False,
    }


def check_session(binary=None, home=None, env=None, now=None, run=None):
    """Read native status without writing state or printing anything."""
    try:
        moment = _utcnow(now)
    except ValueError:
        moment = datetime.now(timezone.utc)
    result = _base_result(moment)
    if binary is None:
        path = claude_binary(home)
        try:
            usable = path.is_file() and os.access(path, os.X_OK)
        except OSError:
            usable = False
        if not usable:
            result["reason"] = "binary_missing"
            return result
    else:
        path = Path(binary)
    runner = subprocess.run if run is None else run
    clean = clean_environment(env)
    proc = _run_status(runner, path, clean)
    parsed = _parse_status_json(proc)
    if parsed is None:
        result["reason"] = "malformed_status" if proc is not None else "status_unavailable"
        return result
    if parsed["logged_in"] is False:
        result["status"] = "signed_out"
        return result
    if parsed["auth_method"] != "claude.ai":
        result["reason"] = "unsupported_auth"
        return result
    raw_latest = parsed["login_expires_at"]
    latest = _parse_utc(raw_latest)
    if latest is None:
        result["reason"] = "expiry_missing" if raw_latest in (None, "") else "expiry_invalid"
        return result
    earlier = None
    text_proc = _run_status(runner, path, clean, ("--text",))
    if text_proc is not None and getattr(text_proc, "returncode", None) == 0:
        earlier = _parse_text_earlier(getattr(text_proc, "stdout", None), latest)
    result["expires_latest"] = _iso_utc(latest)
    result["expires_earlier"] = _iso_utc(earlier) if earlier else None
    if moment >= latest:
        result["status"] = "expired"
        return result
    deadline = earlier or latest
    remaining = deadline - moment
    result["status"] = "signed_in"
    if remaining.total_seconds() <= WARN_DAYS * 86400:
        result["warning"] = "renew_now" if earlier and moment >= earlier else "expiring_soon"
    return result


def _sanitize_expiry(value):
    if not isinstance(value, dict):
        return None
    earlier = _parse_utc(value.get("expires_earlier"))
    latest = _parse_utc(value.get("expires_latest"))
    observed = _parse_utc(value.get("observed_at"))
    if latest is None or observed is None:
        return None
    if earlier is not None and earlier > latest:
        earlier = None
    return {
        "observed_at": _iso_utc(observed),
        "expires_earlier": _iso_utc(earlier) if earlier else None,
        "expires_latest": _iso_utc(latest),
    }


def _sanitize_state(data):
    if not isinstance(data, dict) or data.get("schema") != STATE_SCHEMA:
        return {}
    prior = {"schema": STATE_SCHEMA}
    if data.get("last_status") in STATUSES:
        prior["last_status"] = data["last_status"]
    observed = _parse_utc(data.get("last_observed_at"))
    if observed:
        prior["last_observed_at"] = _iso_utc(observed)
    expiry = _sanitize_expiry(data.get("last_known_expiry"))
    if expiry:
        prior["last_known_expiry"] = expiry
    logout = data.get("last_logout")
    if isinstance(logout, dict) and logout.get("diagnosis") in DIAGNOSES:
        at = _parse_utc(logout.get("at"))
        if at:
            prior["last_logout"] = {"at": _iso_utc(at), "diagnosis": logout["diagnosis"]}
    transitions = []
    raw_transitions = data.get("transitions")
    if isinstance(raw_transitions, list):
        for row in raw_transitions[-TRANSITIONS_LIMIT:]:
            if not isinstance(row, dict):
                continue
            at = _parse_utc(row.get("at"))
            if at is None or row.get("to") not in STATUSES:
                continue
            old = row.get("from")
            diagnosis = row.get("diagnosis")
            transitions.append({
                "at": _iso_utc(at),
                "from": old if old in STATUSES else None,
                "to": row["to"],
                "diagnosis": diagnosis if diagnosis in DIAGNOSES else None,
            })
    if transitions:
        prior["transitions"] = transitions
    return prior


def _read_state(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if path.is_symlink() or not path.is_file() or info.st_mode & 0o077 or info.st_size > STATE_LIMIT:
        raise ValueError("unsafe state file")
    if info.st_size == 0:
        return {}
    with open(path, "r", encoding="utf-8") as stream:
        raw = stream.read(STATE_LIMIT + 1)
    if len(raw) > STATE_LIMIT:
        raise ValueError("oversized state file")
    try:
        return _sanitize_state(json.loads(raw))
    except ValueError:
        return {}


def _write_state(path, state):
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("unsafe state directory")
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    payload = json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n"
    if len(payload.encode("utf-8")) > STATE_LIMIT:
        raise ValueError("state too large")
    fd, scratch = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(scratch, path)
    except Exception:
        try:
            os.unlink(scratch)
        except OSError:
            pass
        raise


def _diagnose(last_known, moment):
    if not last_known:
        return "prior_expiry_unknown"
    earlier = _parse_utc(last_known.get("expires_earlier"))
    latest = _parse_utc(last_known.get("expires_latest"))
    if latest is None:
        return "prior_expiry_unknown"
    if earlier is None:
        return "prior_expiry_unknown" if moment < latest else "after_prior_expiry_estimate"
    if moment < earlier:
        return "unexpected_early_logout"
    if moment <= latest:
        return "within_prior_expiry_window"
    return "after_prior_expiry_estimate"


def _next_state(prior, result, moment):
    observed = _iso_utc(moment)
    prior = _sanitize_state(prior)
    last_known = prior.get("last_known_expiry")
    last_logout = prior.get("last_logout")
    if result["status"] == "signed_in":
        last_known = {
            "observed_at": observed,
            "expires_earlier": result["expires_earlier"],
            "expires_latest": result["expires_latest"],
        }
        last_logout = None
        result["diagnosis"] = None
    elif result["status"] in ("signed_out", "expired"):
        if prior.get("last_status") not in ("signed_out", "expired") or not last_logout:
            last_logout = {"at": observed, "diagnosis": _diagnose(last_known, moment)}
        result["diagnosis"] = last_logout["diagnosis"]
    else:
        result["diagnosis"] = None
    previous = prior.get("last_status")
    transitions = list(prior.get("transitions") or [])
    if previous != result["status"]:
        transitions.append({
            "at": observed,
            "from": previous,
            "to": result["status"],
            "diagnosis": result.get("diagnosis"),
        })
        transitions = transitions[-TRANSITIONS_LIMIT:]
    state = {
        "schema": STATE_SCHEMA,
        "last_status": result["status"],
        "last_observed_at": observed,
        "last_known_expiry": last_known,
        "last_logout": last_logout,
        "transitions": transitions,
    }
    return state


def observe(binary=None, home=None, env=None, now=None, run=None, state=None, quota_state=None):
    """Check status, update private state, and return the safe result."""
    try:
        moment = _utcnow(now)
    except ValueError:
        moment = datetime.now(timezone.utc)
    result = check_session(binary=binary, home=home, env=env, now=moment, run=run)
    try:
        path = state_path(home=home, env=env) if state is None else Path(state)
        prior = _read_state(path)
        updated = _next_state(prior, result, moment)
        _write_state(path, updated)
        result["state_recorded"] = True
    except (OSError, ValueError, TypeError):
        result["state_recorded"] = False
    result["quota"] = _quota_readout(
        home=home, env=env, state=state, quota_state=quota_state, now=moment,
    )
    return result


def _diagnosis_text(result):
    diagnosis = result.get("diagnosis")
    if diagnosis == "within_prior_expiry_window":
        return "within the prior expiry window; cause not determined"
    if diagnosis == "unexpected_early_logout":
        return "unexpectedly early relative to the prior expiry estimate; cause not determined"
    if diagnosis == "after_prior_expiry_estimate":
        return "after the prior expiry estimate; not unexpectedly early; cause not determined"
    if diagnosis == "prior_expiry_unknown":
        return "prior expiry window unavailable; cause not determined"
    return ""


def format_result(result, quiet=False, show_quota=False):
    def quote(line):
        if not show_quota:
            return line
        try:
            quota = result.get("quota")
            if not isinstance(quota, dict):
                quota = cq.unknown_readout()
            summary = cq.format_readout(
                quota, quiet=quiet, prefix="quota." if quiet else "",
            )
        except Exception:
            summary = "quota=unknown" if quiet else "Claude quota: unknown."
        return line + " " + summary

    status = result.get("status", "unresolved")
    if quiet:
        parts = [f"status={status}"]
        if result.get("warning"):
            parts.append(f"warning={result['warning']}")
        if result.get("expires_earlier"):
            parts.append(f"renew_before={result['expires_earlier']}")
        if result.get("expires_latest"):
            parts.append(f"expires_latest={result['expires_latest']}")
        if result.get("diagnosis"):
            parts.append(f"diagnosis={result['diagnosis']}")
        if result.get("reason"):
            parts.append(f"reason={result['reason']}")
        if not result.get("state_recorded"):
            parts.append("state=unsaved")
        return quote(" ".join(parts))
    if status == "signed_in":
        earlier = result.get("expires_earlier")
        latest = result.get("expires_latest")
        if earlier:
            renew = f"renew before {earlier[:10]} (earlier estimate; latest {latest})"
        else:
            renew = f"renew before the latest estimate {latest} (earlier estimate unavailable)"
        if result.get("warning") == "renew_now":
            line = f"Claude session: signed in but within the expiry window; {renew}. Use does not extend the login."
        elif result.get("warning") == "expiring_soon":
            line = f"Claude session: renewal due within {WARN_DAYS} days; {renew}. Use does not extend the login."
        else:
            line = f"Claude session: signed in; {renew}."
        return quote(line if result.get("state_recorded") else line + " (state not recorded)")
    if status == "signed_out":
        detail = _diagnosis_text(result)
        line = "Claude session: signed out" + (f" ({detail})." if detail else ".")
        return quote(line if result.get("state_recorded") else line + " (state not recorded)")
    if status == "expired":
        line = (f"Claude session: expired (latest estimate {result.get('expires_latest')}); "
                "renew before the earlier date and sign in again.")
        return quote(line if result.get("state_recorded") else line + " (state not recorded)")
    reason = REASONS.get(result.get("reason"), "status unresolved")
    extra = "" if result.get("state_recorded") else "; state not recorded"
    return quote(f"Claude session: unresolved ({reason}{extra}).")


def exit_code(result):
    if result.get("status") == "unresolved":
        return 2
    if result.get("status") != "signed_in" or result.get("warning"):
        return 1
    return 0


def preflight(binary=None, home=None, env=None, now=None, run=None, state=None,
              stderr=None, quiet=False, quota_state=None):
    """Record status and warn on stderr; never raise into Auto preflight."""
    stream = sys.stderr if stderr is None else stderr
    try:
        result = observe(
            binary=binary, home=home, env=env, now=now, run=run,
            state=state, quota_state=quota_state,
        )
    except Exception:
        try:
            moment = _utcnow(now)
        except Exception:
            moment = datetime.now(timezone.utc)
        result = _base_result(moment)
        result["reason"] = "status_unavailable"
    try:
        if result.get("status") != "signed_in" or result.get("warning") or not result.get("state_recorded"):
            print(format_result(result, quiet=quiet), file=stream)
    except Exception:
        pass
    return result


def _run_login(runner, binary, env):
    command = [str(binary), "auth", "login", "--claudeai"]
    try:
        return runner(command, env=env, check=False)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def main(argv=None, *, run=None, binary=None, home=None, env=None, now=None,
         state=None, quota_state=None, stdout=None, stderr=None):
    parser = argparse.ArgumentParser(description="Check or renew the native Claude subscription session.")
    parser.add_argument("--quiet", action="store_true", help="emit one stable status line")
    parser.add_argument("--quota", action="store_true", help="include Claude subscription quota readout")
    subparsers = parser.add_subparsers(dest="command")
    for name in ("status", "login"):
        sub = subparsers.add_parser(name)
        sub.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS, help="emit one stable status line")
        sub.add_argument("--quota", action="store_true", default=argparse.SUPPRESS, help="include Claude subscription quota readout")
    args = parser.parse_args(argv)
    quiet = bool(getattr(args, "quiet", False))
    show_quota = bool(getattr(args, "quota", False))
    out = sys.stdout if stdout is None else stdout
    if args.command == "login":
        if binary is None:
            path = claude_binary(home)
            try:
                usable = path.is_file() and os.access(path, os.X_OK)
            except OSError:
                usable = False
        else:
            path, usable = Path(binary), True
        if not usable:
            result = observe(
                binary=binary, home=home, env=env, now=now, run=run,
                state=state, quota_state=quota_state,
            )
            print(format_result(result, quiet=quiet, show_quota=show_quota), file=out)
            return exit_code(result)
        login_runner = subprocess.run if run is None else run
        proc = _run_login(login_runner, path, clean_environment(env))
        result = observe(
            binary=path, home=home, env=env, now=now, run=run,
            state=state, quota_state=quota_state,
        )
        print(format_result(result, quiet=quiet, show_quota=show_quota), file=out)
        if proc is None or getattr(proc, "returncode", 1) != 0:
            return 1
        return exit_code(result)
    result = observe(
        binary=binary, home=home, env=env, now=now, run=run,
        state=state, quota_state=quota_state,
    )
    print(format_result(result, quiet=quiet, show_quota=show_quota), file=out)
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
