"""Read redacted OpenCode Go quota usage without making inference requests.

By default the command reads a saved JSON fixture or stdin.  The single
manual ``--live`` flag performs one GET against the official usage endpoint
using ``OPENCODE_API_KEY`` from the environment only.  Redirects and
environment proxies are disabled, and credentials are never included in
output or error messages.

The provider's ``rolling`` meter is the five-hour window.  Each meter reports
only a whole-number used/remaining percentage, its reset time, status, state,
source, and observation timestamps; estimated or reported dollar amounts are
never requested or printed.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

URL = "https://opencode.ai/inference/go/v1/usage"
WINDOWS = ("rolling", "weekly", "monthly")
WINDOW_LABELS = {"rolling": "5-hour", "weekly": "weekly", "monthly": "monthly"}
PROVIDER_STATUSES = ("ok", "rate-limited")
DEFAULT_MAX_AGE_SECONDS = 300
MAX_RESPONSE_BYTES = 64 * 1024
REQUEST_TIMEOUT_SECONDS = 10

UTC_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z\Z", re.ASCII
)

ERROR_MESSAGES = {
    "input_missing": "Fixture input is unavailable.",
    "invalid_api_key": "OpenCode rejected the API key for OpenCode Go usage (HTTP 401).",
    "invalid_json": "Input was not valid UTF-8 JSON.",
    "invalid_observation": "The observed timestamp is invalid or is in the future.",
    "invalid_usage": "OpenCode Go returned an invalid usage structure.",
    "missing_api_key": "OPENCODE_API_KEY is not set; --live requires the environment variable.",
    "network_error": "Could not reach the OpenCode Go usage endpoint.",
    "no_go_subscription": "OpenCode Go is not available for this key (HTTP 403).",
    "observation_stale": "The observation is older than max_age_seconds; refresh it before relying on it.",
    "quota_expired": "One or more quota windows have already reset; refresh the observation.",
    "redirect_blocked": "The usage endpoint returned a redirect; redirects are disabled.",
    "response_too_large": "The usage response exceeded the size limit.",
    "usage_incomplete": "One or more quota windows are missing.",
    "usage_missing": "OpenCode Go usage response did not include usage.",
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def load_json(text):
    """Parse JSON while rejecting duplicate object keys."""
    try:
        return json.loads(text, object_pairs_hook=_unique_object)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid JSON") from None


def parse_utc(value, field="timestamp"):
    """Parse a strict UTC ISO-8601 timestamp ending in Z."""
    if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
        raise ValueError(f"{field} must be a UTC ISO-8601 timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except (ValueError, OverflowError):
        raise ValueError(f"{field} must be a valid UTC ISO-8601 timestamp ending in Z") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must be a UTC ISO-8601 timestamp ending in Z")
    return parsed.astimezone(timezone.utc)


def format_utc(value):
    """Format an aware datetime as UTC ISO-8601 with a trailing Z."""
    value = value.astimezone(timezone.utc)
    if value.microsecond:
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _utcnow():
    return datetime.now(timezone.utc)


def _time_arg(value, field):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(f"{field} must be timezone-aware")
        return value.astimezone(timezone.utc)
    return parse_utc(value, field)


def _message(error):
    if error is None:
        return None
    if error == "http_error":
        return "OpenCode Go usage request failed with an HTTP error."
    return ERROR_MESSAGES.get(error, "OpenCode Go usage could not be read.")


def _meter(window, state="ok"):
    return {
        "window": WINDOW_LABELS[window],
        "state": state,
        "status": None,
        "used_percent": None,
        "remaining_percent": None,
        "resets_at": None,
        "issues": [],
    }


def _build_report(*, source, observed, moment, max_age_seconds, state, error,
                  http_status, issues, usage, message=None):
    return {
        "redacted": True,
        "source": source,
        "observed_at": format_utc(observed) if observed is not None else None,
        "evaluated_at": format_utc(moment),
        "max_age_seconds": max_age_seconds,
        "state": state,
        "error": error,
        "http_status": http_status,
        "message": _message(error) if message is None else message,
        "issues": issues,
        "usage": usage,
    }


def _unavailable_usage(issue, state="missing"):
    usage = {}
    for window in WINDOWS:
        row = _meter(window, state=state)
        row["issues"] = [issue]
        usage[window] = row
    return usage


def _failed_report(*, source, moment, max_age_seconds, state, error,
                   http_status=None, issue=None, observed=None, message=None):
    usage = _unavailable_usage(issue or error, "invalid" if state == "invalid" else "missing")
    return _build_report(
        source=source,
        observed=moment if observed is None else observed,
        moment=moment,
        max_age_seconds=max_age_seconds,
        state=state,
        error=error,
        http_status=http_status,
        issues=[issue or error],
        usage=usage,
        message=message,
    )


def _observation_from_payload(payload):
    """Return (present, datetime or None, valid) from fixture metadata."""
    values = []
    for key in ("observedAt", "observed_at"):
        if key in payload:
            values.append(payload[key])
    if not values:
        return False, None, True
    try:
        parsed = [parse_utc(value, "observed timestamp") for value in values]
    except ValueError:
        return True, None, False
    if any(value != parsed[0] for value in parsed[1:]):
        return True, None, False
    return True, parsed[0], True


def _window_report(window, raw, moment, observed, observed_ok, stale):
    row = _meter(window)
    if raw is None:
        row["state"] = "missing"
        row["issues"] = ["missing"]
        return row
    if not isinstance(raw, dict):
        row["state"] = "invalid"
        row["issues"] = ["invalid_window"]
        return row

    issues = []
    invalid = False
    missing = False

    if "status" not in raw:
        missing = True
        issues.append("missing_status")
    else:
        status = raw["status"]
        if isinstance(status, str) and status in PROVIDER_STATUSES:
            row["status"] = status
        else:
            invalid = True
            issues.append("invalid_status")

    if "percent" not in raw:
        missing = True
        issues.append("missing_percent")
    else:
        percent = raw["percent"]
        if type(percent) is int and 0 <= percent <= 100:
            row["used_percent"] = percent
            row["remaining_percent"] = 100 - percent
        else:
            invalid = True
            issues.append("invalid_percent")

    reset = None
    if "resetsAt" not in raw:
        missing = True
        issues.append("missing_resets_at")
    else:
        try:
            reset = parse_utc(raw["resetsAt"], "resetsAt")
        except ValueError:
            invalid = True
            issues.append("invalid_resets_at")
        else:
            row["resets_at"] = raw["resetsAt"]

    if invalid:
        row["state"] = "invalid"
    elif missing:
        row["state"] = "missing"
    else:
        state = "ok"
        if reset <= moment:
            state = "expired"
            issues.append("expired")
        if stale:
            issues.append("stale")
            if state == "ok":
                state = "stale"
        if not observed_ok:
            state = "invalid"
            issues.append("invalid_observation")
        row["state"] = state
    row["issues"] = issues
    return row


def report(payload, *, source="fixture", observed_at=None, now=None,
           max_age_seconds=DEFAULT_MAX_AGE_SECONDS):
    """Normalize a usage payload into a redacted report.

    ``payload`` is untrusted JSON; malformed input becomes an ``invalid`` or
    ``missing`` report instead of raising.  Caller-supplied ``observed_at``,
    ``now``, and ``max_age_seconds`` are validated as programming inputs.
    """
    if type(max_age_seconds) is not int or max_age_seconds < 0:
        raise ValueError("max_age_seconds must be a nonnegative integer")
    moment = _utcnow() if now is None else _time_arg(now, "now")
    explicit_observed = None if observed_at is None else _time_arg(observed_at, "observed_at")

    if not isinstance(payload, dict):
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="invalid",
            error="invalid_usage",
            issue="invalid_usage",
            observed=explicit_observed or moment,
        )

    observed = explicit_observed or moment
    observed_ok = True
    global_issues = []
    global_error = None

    present, payload_observed, payload_valid = _observation_from_payload(payload)
    if present:
        if payload_valid:
            observed = payload_observed
        else:
            observed_ok = False
            observed = None
            global_issues.append("invalid_observation")
            global_error = "invalid_observation"

    if observed_ok and observed > moment:
        observed_ok = False
        global_issues.append("future_observation")
        global_error = "invalid_observation"

    stale = observed_ok and (moment - observed > timedelta(seconds=max_age_seconds))

    if "usage" not in payload:
        usage = _unavailable_usage("missing")
        global_issues.append("usage_missing")
        state = "missing" if observed_ok else "invalid"
        return _build_report(
            source=source,
            observed=observed,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state=state,
            error=global_error or "usage_missing",
            http_status=None,
            issues=global_issues,
            usage=usage,
        )

    raw_usage = payload["usage"]
    if not isinstance(raw_usage, dict):
        usage = _unavailable_usage("invalid_usage", "invalid")
        global_issues.append("invalid_usage")
        return _build_report(
            source=source,
            observed=observed,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="invalid",
            error="invalid_usage",
            http_status=None,
            issues=global_issues,
            usage=usage,
        )

    usage = {}
    for window in WINDOWS:
        usage[window] = _window_report(
            window,
            raw_usage.get(window),
            moment,
            observed,
            observed_ok,
            stale,
        )

    issues = list(global_issues)
    for window in WINDOWS:
        for issue in usage[window]["issues"]:
            issues.append(f"{window}:{issue}")

    states = [usage[window]["state"] for window in WINDOWS]
    if not observed_ok or any(state == "invalid" for state in states):
        overall, error = "invalid", global_error or "invalid_usage"
    elif any(state == "missing" for state in states):
        overall, error = "missing", global_error or "usage_incomplete"
    elif any(state == "expired" for state in states):
        overall, error = "expired", global_error or "quota_expired"
    elif any(state == "stale" for state in states):
        overall, error = "stale", global_error or "observation_stale"
    else:
        overall, error = "ok", global_error

    return _build_report(
        source=source,
        observed=observed,
        moment=moment,
        max_age_seconds=max_age_seconds,
        state=overall,
        error=error,
        http_status=None,
        issues=issues,
        usage=usage,
    )


class NoRedirect(HTTPRedirectHandler):
    """Refuse redirects instead of following them to another location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_failure(code):
    if code == 401:
        return "invalid_api_key"
    if code == 403:
        return "no_go_subscription"
    if type(code) is int and 300 <= code < 400:
        return "redirect_blocked"
    return "http_error"


def live_report(*, env=None, opener=None, timeout=REQUEST_TIMEOUT_SECONDS,
                now=None, max_age_seconds=DEFAULT_MAX_AGE_SECONDS,
                source="live:" + URL, url=URL):
    """Make one manual GET to the usage endpoint and return a report.

    The API key comes only from ``OPENCODE_API_KEY`` in the supplied
    environment.  Proxies from the environment and redirects are disabled.
    Exception text and raw response bodies are never placed in the report.
    """
    if type(max_age_seconds) is not int or max_age_seconds < 0:
        raise ValueError("max_age_seconds must be a nonnegative integer")
    if type(timeout) not in (int, float) or timeout <= 0:
        raise ValueError("timeout must be positive")
    fixed_now = None if now is None else _time_arg(now, "now")
    environ = os.environ if env is None else env
    raw_key = environ.get("OPENCODE_API_KEY")
    if not isinstance(raw_key, str) or not raw_key.strip():
        moment = fixed_now or _utcnow()
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="missing",
            error="missing_api_key",
            issue="missing_api_key",
        )
    key = raw_key

    request = Request(
        url,
        headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
            "User-Agent": "opencode-go-quota/1",
        },
        method="GET",
    )
    client = build_opener(ProxyHandler({}), NoRedirect()) if opener is None else opener

    try:
        with client.open(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        code = getattr(exc, "code", None)
        try:
            exc.close()
        except Exception:
            pass
        moment = fixed_now or _utcnow()
        error = _http_failure(code)
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="http_error",
            error=error,
            http_status=code if type(code) is int else None,
            issue=error,
        )
    except (URLError, TimeoutError, OSError):
        moment = fixed_now or _utcnow()
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="network_error",
            error="network_error",
            issue="network_error",
        )

    moment = fixed_now or _utcnow()
    if type(status) is int and status != 200:
        error = _http_failure(status)
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="http_error",
            error=error,
            http_status=status,
            issue=error,
        )
    if not isinstance(raw, (bytes, bytearray)):
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="invalid",
            error="invalid_json",
            issue="invalid_json",
        )
    if len(raw) > MAX_RESPONSE_BYTES:
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="invalid",
            error="response_too_large",
            issue="response_too_large",
        )
    try:
        payload = load_json(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _failed_report(
            source=source,
            moment=moment,
            max_age_seconds=max_age_seconds,
            state="invalid",
            error="invalid_json",
            issue="invalid_json",
        )
    return report(
        payload,
        source=source,
        observed_at=moment,
        now=moment,
        max_age_seconds=max_age_seconds,
    )


def _nonnegative_int(text):
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("must be a nonnegative integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return value


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        if message.startswith("unrecognized arguments:"):
            message = "unrecognized arguments"
        super().error(message)


def _emit(result, out):
    json.dump(result, out, indent=2, ensure_ascii=True, allow_nan=False)
    out.write("\n")
    return 0 if result.get("state") == "ok" else 1


def main(argv=None, *, stdin=None, stdout=None, stderr=None, env=None,
         opener=None, now=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("fixture", nargs="?", help="Local JSON fixture path, or - for stdin")
    parser.add_argument("--input", "-i", dest="input", help="Local JSON fixture path, or - for stdin")
    parser.add_argument("--live", action="store_true",
                        help="Make one manual GET to the OpenCode Go usage endpoint")
    parser.add_argument("--max-age", type=_nonnegative_int, default=DEFAULT_MAX_AGE_SECONDS,
                        help="Maximum observation age in seconds for local fixtures")
    parser.add_argument("--now", help="UTC ISO-8601 Z timestamp used to evaluate a local fixture")
    args = parser.parse_args(argv)

    if args.live and (args.fixture is not None or args.input is not None):
        parser.error("--live cannot be combined with a fixture or stdin")
    if args.fixture is not None and args.input is not None:
        parser.error("specify either --input or a fixture path, not both")
    if args.live and args.now is not None:
        parser.error("--now is only valid for local fixtures")

    out = sys.stdout if stdout is None else stdout
    _ = stderr  # reserved for callers; successful and failed reports stay on stdout

    if args.live:
        fixed_now = None if now is None else _time_arg(now, "now")
        result = live_report(
            env=env,
            opener=opener,
            now=fixed_now,
            max_age_seconds=args.max_age,
            source="live:" + URL,
        )
        return _emit(result, out)

    if args.now is not None:
        try:
            moment = parse_utc(args.now, "--now")
        except ValueError as exc:
            parser.error(str(exc))
    elif now is not None:
        moment = _time_arg(now, "now")
    else:
        moment = _utcnow()

    if args.input is not None:
        spec = args.input
    elif args.fixture is not None:
        spec = args.fixture
    else:
        spec = "-"

    if spec == "-":
        source = "stdin"
        stream = sys.stdin if stdin is None else stdin
        try:
            text = stream.read()
            if isinstance(text, (bytes, bytearray)):
                text = bytes(text).decode("utf-8")
            if not isinstance(text, str):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "expected text")
        except OSError:
            return _emit(_failed_report(
                source=source, moment=moment, max_age_seconds=args.max_age,
                state="missing", error="input_missing", issue="input_missing",
            ), out)
        except UnicodeDecodeError:
            return _emit(_failed_report(
                source=source, moment=moment, max_age_seconds=args.max_age,
                state="invalid", error="invalid_json", issue="invalid_json",
            ), out)
    else:
        path = Path(spec)
        source = "fixture:" + str(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return _emit(_failed_report(
                source=source, moment=moment, max_age_seconds=args.max_age,
                state="missing", error="input_missing", issue="input_missing",
            ), out)
        except UnicodeDecodeError:
            return _emit(_failed_report(
                source=source, moment=moment, max_age_seconds=args.max_age,
                state="invalid", error="invalid_json", issue="invalid_json",
            ), out)

    try:
        payload = load_json(text)
    except ValueError:
        return _emit(_failed_report(
            source=source, moment=moment, max_age_seconds=args.max_age,
            state="invalid", error="invalid_json", issue="invalid_json",
        ), out)

    result = report(
        payload,
        source=source,
        observed_at=moment,
        now=moment,
        max_age_seconds=args.max_age,
    )
    return _emit(result, out)


if __name__ == "__main__":
    sys.exit(main())
