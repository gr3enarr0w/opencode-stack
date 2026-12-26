"""Read-only Claude subscription quota tracking with opt-in local capture.

Accepts official Claude SDK ``RateLimitEvent`` data (``rate_limit_info`` with
``utilization`` as a fraction 0..1, snake_case ``rate_limit_type`` / camelCase
``rateLimitType`` of ``five_hour``, ``seven_day``, ``seven_day_opus`` or
``seven_day_sonnet``, and ``resets_at`` / ``resetsAt`` as Unix seconds) and
optional Claude Code statusline data (``rate_limits.five_hour`` /
``rate_limits.seven_day`` with ``used_percentage`` 0..100).  Missing or invalid
fields stay unknown (``None``) and are never treated as zero.  Each window
records its own observation time, and a window past its reset time is reported
unknown instead of current.

The module never reads credentials, never includes raw input in errors or
state, and writes state only from an explicit capture call.  State is a
private ``0600`` file in an owner-only directory, alongside the session state.
"""

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile

WINDOWS = ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")
STATUSLINE_WINDOWS = ("five_hour", "seven_day")
SOURCES = ("rate_limit_event", "statusline")
CLI_SOURCES = ("rate-limit-event", "rate_limit_event", "statusline")
STATE_SCHEMA = 1
STATE_LIMIT = 16384
CAPTURE_LIMIT = 1048576


def state_path(home=None, env=None):
    environ = os.environ if env is None else env
    base = environ.get("XDG_STATE_HOME")
    if not base or not Path(base).is_absolute():
        base = (Path.home() if home is None else Path(home)) / ".local/state"
    return Path(base) / "opencode" / "claude-session" / "quota.json"


def _field(value, name):
    if isinstance(value, Mapping):
        return value.get(name)
    try:
        return getattr(value, name, None)
    except Exception:
        return None


def _first_field(value, *names):
    for name in names:
        result = _field(value, name)
        if result is not None:
            return result
    return None


def _number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False


def _percent(value):
    if not _number(value) or value < 0 or value > 100:
        return None
    result = round(float(value), 6)
    return 0.0 if result == 0 else result


def _fraction_percent(value):
    if not _number(value) or value < 0 or value > 1:
        return None
    result = round(float(value) * 100.0, 6)
    return 0.0 if result == 0 else result


def _unix(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        try:
            if not math.isfinite(value) or value < 0:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        return int(value) if value.is_integer() else value
    return None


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


def parse_rate_limit_event(event):
    """Return normalized observations from one official RateLimitEvent, else None."""
    if event is None:
        return None
    kind = _field(event, "type")
    if kind != "rate_limit_event" and type(event).__name__ != "RateLimitEvent":
        return None
    info = _first_field(event, "rate_limit_info", "rateLimitInfo")
    if info is None:
        return None
    rate_type = _first_field(info, "rate_limit_type", "rateLimitType")
    if not isinstance(rate_type, str) or rate_type not in WINDOWS:
        return None
    return {
        rate_type: {
            "used_percent": _fraction_percent(_field(info, "utilization")),
            "resets_at": _unix(_first_field(info, "resets_at", "resetsAt")),
        }
    }


def parse_statusline(data):
    """Return supported observations from optional statusline data, else None."""
    if not isinstance(data, Mapping):
        return None
    limits = data.get("rate_limits")
    if not isinstance(limits, Mapping):
        return None
    observations = {}
    for window in STATUSLINE_WINDOWS:
        if window not in limits:
            continue
        row = limits[window]
        if not isinstance(row, Mapping):
            observations[window] = {"used_percent": None, "resets_at": None}
            continue
        observations[window] = {
            "used_percent": _percent(row.get("used_percentage")),
            "resets_at": _unix(row.get("resets_at")),
        }
    return observations


def _unknown_window():
    return {
        "used_percent": None,
        "resets_at": None,
        "source": None,
        "observed_at": None,
    }


def unknown_readout():
    return {
        "observed_at": None,
        "windows": {window: _unknown_window() for window in WINDOWS},
    }


def _sanitize_observation(row):
    if not isinstance(row, Mapping):
        return None
    source = row.get("source")
    observed = _parse_utc(row.get("observed_at"))
    return {
        "used_percent": _percent(row.get("used_percent")),
        "resets_at": _unix(row.get("resets_at")),
        "source": source if source in SOURCES else None,
        "observed_at": _iso_utc(observed) if observed is not None else None,
    }


def _current_window(row, moment):
    row = _sanitize_observation(row)
    if row is None:
        return _unknown_window()
    resets_at = row["resets_at"]
    if resets_at is not None and moment.timestamp() >= resets_at:
        return _unknown_window()
    return row


def _sanitize_state(data):
    if (not isinstance(data, Mapping)
            or type(data.get("schema")) is not int
            or data.get("schema") != STATE_SCHEMA):
        return {}
    state = {"schema": STATE_SCHEMA}
    observed = _parse_utc(data.get("observed_at"))
    if observed is not None:
        state["observed_at"] = _iso_utc(observed)
    raw_windows = data.get("windows")
    windows = {}
    if isinstance(raw_windows, Mapping):
        for window in WINDOWS:
            if window in raw_windows:
                row = _sanitize_observation(raw_windows[window])
                if row is not None:
                    windows[window] = row
    if windows:
        state["windows"] = windows
    return state


def _read_state(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or info.st_size > STATE_LIMIT):
        raise ValueError("unsafe quota state file")
    if info.st_size == 0:
        return {}
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(opened.st_mode)
                or opened.st_mode & 0o077):
            raise ValueError("unsafe quota state file")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None
            raw = stream.read(STATE_LIMIT + 1)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    if len(raw) > STATE_LIMIT:
        raise ValueError("oversized quota state file")
    try:
        return _sanitize_state(json.loads(raw))
    except ValueError:
        return {}


def _write_state(path, state):
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("unsafe quota state directory")
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    payload = json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n"
    if len(payload.encode("utf-8")) > STATE_LIMIT:
        raise ValueError("quota state too large")
    fd, scratch = tempfile.mkstemp(prefix=".quota-", dir=directory)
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


def readout(state=None, home=None, env=None, now=None):
    """Return a safe quota readout; missing, stale or unreadable state is unknown."""
    moment = _utcnow(now)
    path = state_path(home=home, env=env) if state is None else Path(state)
    try:
        saved = _read_state(path)
    except (OSError, ValueError, TypeError):
        saved = {}
    result = unknown_readout()
    observed = saved.get("observed_at")
    if isinstance(observed, str) and observed:
        result["observed_at"] = observed
    windows = saved.get("windows")
    if isinstance(windows, Mapping):
        for window in WINDOWS:
            row = windows.get(window)
            if isinstance(row, Mapping):
                result["windows"][window] = _current_window(row, moment)
    return result


def _merge_and_save(observations, source, *, state=None, home=None, env=None, now=None):
    if not observations:
        return None
    moment = _utcnow(now)
    stamp = _iso_utc(moment)
    path = state_path(home=home, env=env) if state is None else Path(state)
    prior = _read_state(path)
    windows = {}
    raw_windows = prior.get("windows")
    if isinstance(raw_windows, Mapping):
        for window in WINDOWS:
            row = raw_windows.get(window)
            if isinstance(row, Mapping):
                windows[window] = dict(row)
    changed = False
    for window in WINDOWS:
        if window not in observations:
            continue
        row = observations[window]
        if not isinstance(row, Mapping):
            continue
        windows[window] = {
            "used_percent": _percent(row.get("used_percent")),
            "resets_at": _unix(row.get("resets_at")),
            "source": source,
            "observed_at": stamp,
        }
        changed = True
    if not changed:
        return None
    prior_observed = _parse_utc(prior.get("observed_at"))
    observed = moment if prior_observed is None or moment >= prior_observed else prior_observed
    updated = {
        "schema": STATE_SCHEMA,
        "observed_at": _iso_utc(observed),
        "windows": windows,
    }
    _write_state(path, updated)
    return readout(state=path, now=moment)


def capture_statusline(data, *, state=None, home=None, env=None, now=None):
    """Opt-in capture of optional Claude Code statusline quota fields."""
    observations = parse_statusline(data)
    if not observations:
        return None
    return _merge_and_save(observations, "statusline", state=state, home=home, env=env, now=now)


def capture_rate_limit_event(event, *, state=None, home=None, env=None, now=None):
    """Opt-in capture of one official Claude SDK RateLimitEvent."""
    observations = parse_rate_limit_event(event)
    if not observations:
        return None
    return _merge_and_save(
        observations, "rate_limit_event", state=state, home=home, env=env, now=now,
    )


def capture_rate_limit_events(events, *, state=None, home=None, env=None, now=None):
    """Opt-in capture of an SDK message sequence, ignoring non-rate-limit events."""
    try:
        iterator = iter(events)
    except TypeError:
        return None
    merged = {}
    captured = 0
    for event in iterator:
        observations = parse_rate_limit_event(event)
        if not observations:
            continue
        captured += 1
        merged.update(observations)
    if not captured:
        return None
    return _merge_and_save(
        merged, "rate_limit_event", state=state, home=home, env=env, now=now,
    )


def _format_percent(value):
    if value is None:
        return "unknown"
    value = float(value)
    if value == 0:
        return "0%"
    return f"{value:.6f}".rstrip("0").rstrip(".") + "%"


def _format_reset(value):
    reset = _unix(value)
    return "unknown" if reset is None else str(reset)


def format_readout(result, quiet=False, prefix=""):
    windows = result.get("windows") if isinstance(result, Mapping) else None
    if not isinstance(windows, Mapping):
        windows = {}
    observed = result.get("observed_at") if isinstance(result, Mapping) else None
    observed = observed if isinstance(observed, str) and observed else "unknown"
    if quiet:
        parts = []
        for window in WINDOWS:
            row = windows.get(window)
            row = row if isinstance(row, Mapping) else {}
            parts.append(f"{prefix}{window}={_format_percent(row.get('used_percent'))}")
            parts.append(
                f"{prefix}{window}.resets_at={_format_reset(row.get('resets_at'))}"
            )
            window_observed = row.get("observed_at")
            if not isinstance(window_observed, str) or not window_observed:
                window_observed = "unknown"
            parts.append(f"{prefix}{window}.observed_at={window_observed}")
        parts.append(f"{prefix}observed_at={observed}")
        return " ".join(parts)
    parts = []
    for window in WINDOWS:
        row = windows.get(window)
        row = row if isinstance(row, Mapping) else {}
        percent = _format_percent(row.get("used_percent"))
        if percent == "unknown":
            parts.append(f"{window}=unknown")
        else:
            parts.append(
                f"{window}={percent} (resets_at={_format_reset(row.get('resets_at'))})"
            )
    return f"Claude quota: {', '.join(parts)}."


def format_statusline(result):
    """Return one short statusline-safe line from a quota readout."""
    windows = result.get("windows") if isinstance(result, Mapping) else None
    if not isinstance(windows, Mapping):
        windows = {}
    parts = []
    for window, label in (("five_hour", "5h"), ("seven_day", "7d")):
        row = windows.get(window)
        row = row if isinstance(row, Mapping) else {}
        parts.append(f"{label} {_format_percent(row.get('used_percent'))}")
    return "Claude " + " | ".join(parts)


def _read_capture_text(path, stream):
    if path is None or str(path) == "-":
        raw = stream.read(CAPTURE_LIMIT + 1)
    else:
        with open(Path(path), "r", encoding="utf-8") as handle:
            raw = handle.read(CAPTURE_LIMIT + 1)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if len(raw) > CAPTURE_LIMIT:
        raise ValueError("capture input too large")
    return raw


def _load_events(text):
    try:
        value = json.loads(text)
    except ValueError:
        events = []
        for line in text.splitlines():
            if not line.strip():
                continue
            events.append(json.loads(line))
        return events
    if isinstance(value, list):
        return value
    return [value]


def main(argv=None, *, stdin=None, stdout=None, stderr=None, state=None,
         home=None, env=None, now=None):
    parser = argparse.ArgumentParser(
        description="Read or explicitly capture Claude subscription quota observations.",
    )
    parser.add_argument("--quiet", action="store_true", help="emit one stable status line")
    subparsers = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("status", "read stored quota; missing is unknown"),
        ("capture", "write one opt-in quota observation"),
        ("statusline", "read statusline JSON from stdin and print a short quota line"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS,
                         help="emit one stable status line")
        if name == "capture":
            sub.add_argument("--source", choices=CLI_SOURCES, required=True)
            sub.add_argument("--input", type=Path, default=None,
                             help="JSON input file; default reads stdin")
    args = parser.parse_args(argv)
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    quiet = bool(getattr(args, "quiet", False))
    if args.command == "statusline":
        result = None
        try:
            text = _read_capture_text(None, sys.stdin if stdin is None else stdin)
            result = capture_statusline(
                json.loads(text), state=state, home=home, env=env, now=now,
            )
        except Exception:
            result = None
        if result is None:
            try:
                result = readout(state=state, home=home, env=env, now=now)
            except Exception:
                result = unknown_readout()
        print(format_statusline(result), file=out)
        return 0
    if args.command == "capture":
        try:
            text = _read_capture_text(args.input, sys.stdin if stdin is None else stdin)
            if args.source == "statusline":
                result = capture_statusline(
                    json.loads(text), state=state, home=home, env=env, now=now,
                )
            else:
                result = capture_rate_limit_events(
                    _load_events(text), state=state, home=home, env=env, now=now,
                )
        except (OSError, ValueError, TypeError, UnicodeError):
            print("Claude quota: capture failed; state not written.", file=err)
            return 1
        if result is None:
            print("Claude quota: no supported quota observation; state not written.", file=err)
            return 1
        print(format_readout(result, quiet=quiet), file=out)
        return 0
    result = readout(state=state, home=home, env=env, now=now)
    print(format_readout(result, quiet=quiet), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
