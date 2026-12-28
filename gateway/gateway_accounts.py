#!/usr/bin/env python3
"""Per-account discovery, scoped credentials, routing grants and allowance schedules.

This is a read-only planning adapter over install_plan's placement preview and
provider_profiles' generator. It never deploys services, calls providers or
reads real credentials by default: callers inject a resolver, and all fixture
tests use synthetic values.
"""

import argparse
import calendar
import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from . import install_plan
    from . import provider_profiles
except ImportError:  # Script-mode imports used by the gateway tests and CLI.
    import install_plan
    import provider_profiles


SCHEMA_VERSION = 1
KINDS = {"subscription", "api", "local"}
ROLES = {"lead", "worker"}
CADENCES = {"daily", "weekly", "monthly", "yearly"}
SIGN_IN_STATUSES = {"authorized", "expired", "unsupported"}
IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,127}$")
INFISICAL_REF = re.compile(
    r"^infisical:([A-Za-z0-9][A-Za-z0-9._/-]{0,127})#([A-Za-z][A-Za-z0-9._-]{0,63})$"
)
TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:[0-5]\d)",
    re.ASCII,
)
ANCHOR = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", re.ASCII)
CURRENCY = re.compile(r"^[A-Z]{3}$", re.ASCII)
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$", re.ASCII)
KEYCHAIN_SERVICE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$", re.ASCII)
DEFAULT_SECURITY = ("/usr/bin/security",)
SECURITY_MISSING = "the specified item could not be found in the keychain"
PLACEHOLDER = install_plan.PLACEHOLDER
NOTE = (
    "Planning adapter only: no services are deployed or activated, no provider "
    "requests are sent and no credential values are printed. Keychain and "
    "Infisical reads require explicit opt-in transports. Runtime LiteLLM key "
    "scoping, callback registration and deployment activation remain separate "
    "deployment wiring."
)


class AccountError(ValueError):
    """Safe input or policy diagnostic that never includes credential values."""


class SecretUnavailable(AccountError):
    def __init__(self, code="credential_unavailable"):
        self.code = code
        super().__init__(code)


class SecretMissing(SecretUnavailable):
    def __init__(self):
        super().__init__("credential_missing")


class SecretRevoked(SecretUnavailable):
    def __init__(self):
        super().__init__("credential_revoked")


class VaultOutage(SecretUnavailable):
    def __init__(self):
        super().__init__("vault_outage")


class SecretScopeDenied(AccountError):
    def __init__(self, message="secret reference is outside the consuming service scope"):
        super().__init__(message)


@dataclass(frozen=True)
class SecretValue:
    value: str
    service: str
    host: str
    revision: object = None

    def __repr__(self):
        return (
            f"SecretValue(***, service={self.service!r}, host={self.host!r}, "
            f"revision={self.revision!r})"
        )


def reference(value):
    """Parse env:, keychain: or infisical:path#field without reading anything."""
    if not isinstance(value, str) or not value or len(value) > 256:
        return None
    if PLACEHOLDER.search(value) or install_plan._has_secret_pattern(value):
        return None
    native = install_plan._parse_ref(value)
    if native is not None:
        return (native[0], native[1], None)
    match = INFISICAL_REF.fullmatch(value)
    if match:
        return ("infisical", match.group(1), match.group(2))
    return None


def _scoped_reference(ref, *, service, host):
    if service != "litellm":
        raise SecretScopeDenied("provider references resolve only at the consuming gateway service")
    if not isinstance(host, str) or not host:
        raise SecretScopeDenied("secret reference requires a consuming service host")
    parsed = reference(ref)
    if parsed is None:
        raise SecretMissing()
    return parsed


def _unpack_secret(item):
    if isinstance(item, dict):
        state = item.get("state")
        if state == "revoked":
            raise SecretRevoked()
        if state in {"unavailable", "outage"}:
            raise VaultOutage()
        revision = item.get("revision")
        if revision is not None and (
            type(revision) not in (int, str) or isinstance(revision, bool)
        ):
            raise SecretUnavailable("credential_unavailable")
        value = item.get("value")
    else:
        revision, value = None, item
    if (
        not isinstance(value, str)
        or not value.strip()
        or PLACEHOLDER.search(value)
    ):
        raise SecretMissing()
    return value, revision


class NativeResolver:
    """Keychain/environment references resolved only for the gateway consumer."""

    def __init__(self, environ=None, keychain=None):
        self.environ = os.environ if environ is None else environ
        self.keychain = keychain

    def _keychain_value(self, name):
        if self.keychain is None:
            raise SecretMissing()
        try:
            item = self.keychain(name) if callable(self.keychain) else self.keychain.get(name)
        except SecretUnavailable:
            raise
        except KeyError:
            raise SecretMissing() from None
        if item is None:
            raise SecretMissing()
        return _unpack_secret(item)

    def resolve(self, ref, *, service, host):
        kind, name, _field = _scoped_reference(ref, service=service, host=host)
        if kind == "env":
            if name not in self.environ:
                raise SecretMissing()
            value, revision = _unpack_secret(self.environ[name])
        elif kind == "keychain":
            value, revision = self._keychain_value(name)
        else:
            raise SecretUnavailable("secret_store_mismatch")
        return SecretValue(value, service, host, revision)


class KeychainReader:
    """Opt-in production reader for keychain: references at the gateway.

    Defaults match the generated service wrapper: /usr/bin/security reading
    the current account's $HOME/Library/Keychains/login.keychain-db. Only the
    service, account and keychain path appear in argv; the secret value is read
    from stdout. Tests inject a synthetic runner and never touch the machine.
    """

    def __init__(self, *, command=DEFAULT_SECURITY, account=None, keychain_path=None,
                 home=None, runner=None, timeout=10):
        if isinstance(command, str) or not isinstance(command, (list, tuple)) or not command:
            raise AccountError("keychain command must be a nonempty argument list")
        if any(
            not isinstance(part, str) or not part
            or any(ord(ch) < 32 for ch in part)
            for part in command
        ):
            raise AccountError("keychain command must be a nonempty argument list")
        self.command = tuple(command)
        for label, value in (("account", account), ("keychain path", keychain_path),
                             ("home", None if home is None else str(home))):
            if value is not None and (
                not isinstance(value, str) or not value
                or any(ch in value for ch in ("\r", "\n", "\0"))
            ):
                raise AccountError(f"keychain {label} is invalid")
        self.account = account
        self.keychain_path = keychain_path
        self.home = None if home is None else str(home)
        if runner is not None and not callable(runner):
            raise AccountError("keychain runner must be callable")
        self.runner = runner
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (
            0 < timeout <= 120
        ):
            raise AccountError("keychain timeout must be between 0 and 120 seconds")
        self.timeout = timeout

    def _location(self):
        account = self.account
        if account is None:
            try:
                import pwd
                account = pwd.getpwuid(os.geteuid()).pw_name
            except (ImportError, KeyError, OSError):
                raise SecretUnavailable() from None
            if (
                not isinstance(account, str) or not account
                or any(ch in account for ch in ("\r", "\n", "\0"))
            ):
                raise SecretUnavailable()
        home = self.home
        if home is None:
            try:
                home = str(Path.home())
            except RuntimeError:
                raise SecretUnavailable() from None
        keychain_path = self.keychain_path
        if keychain_path is None:
            keychain_path = str(Path(home) / "Library" / "Keychains" / "login.keychain-db")
        if (
            not isinstance(keychain_path, str) or not keychain_path
            or any(ch in keychain_path for ch in ("\r", "\n", "\0"))
        ):
            raise SecretUnavailable()
        return account, keychain_path, home

    @staticmethod
    def _process_result(result):
        if isinstance(result, tuple) and len(result) == 3:
            returncode, stdout, stderr = result
        elif hasattr(result, "returncode"):
            returncode = getattr(result, "returncode", None)
            stdout = getattr(result, "stdout", "")
            stderr = getattr(result, "stderr", "")
        else:
            raise SecretUnavailable()
        if isinstance(stdout, (bytes, bytearray)):
            stdout = bytes(stdout).decode("utf-8", "replace")
        if isinstance(stderr, (bytes, bytearray)):
            stderr = bytes(stderr).decode("utf-8", "replace")
        if (
            not isinstance(returncode, int) or isinstance(returncode, bool)
            or not isinstance(stdout, str) or not isinstance(stderr, str)
        ):
            raise SecretUnavailable()
        return returncode, stdout, stderr

    def _run(self, argv, home):
        try:
            if self.runner is not None:
                result = self.runner(argv)
            else:
                import subprocess
                env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
                if home:
                    env["HOME"] = home
                result = subprocess.run(
                    argv, stdin=subprocess.DEVNULL, capture_output=True,
                    env=env, timeout=self.timeout, check=False, text=True,
                )
        except SecretUnavailable:
            raise
        except Exception:
            raise SecretUnavailable() from None
        return self._process_result(result)

    def read(self, name):
        if not isinstance(name, str) or not KEYCHAIN_SERVICE.fullmatch(name):
            raise AccountError("keychain service name is invalid")
        account, keychain_path, home = self._location()
        argv = [
            *self.command, "find-generic-password", "-w", "-a", account,
            "-s", name, keychain_path,
        ]
        returncode, stdout, stderr = self._run(argv, home)
        if returncode == 0:
            return stdout[:-1] if stdout.endswith("\n") else stdout
        if returncode == 44 or SECURITY_MISSING in stderr.lower():
            raise SecretMissing()
        raise SecretUnavailable()

    def __call__(self, name):
        return self.read(name)

    def get(self, name):
        return self.read(name)

    def resolve(self, ref, *, service, host):
        return NativeResolver(environ={}, keychain=self).resolve(
            ref, service=service, host=host,
        )


class InfisicalReader:
    """Opt-in production reader for scoped infisical:path#field references.

    Each read resolves the separate administrator token at the consuming
    gateway service and sends it only in the Authorization header. The base
    URL, project, environment, request transport and timeout are explicit
    deployment inputs; tests inject a synthetic request transport.
    """

    MAX_RESPONSE = 1024 * 1024

    def __init__(self, *, base_url, project_id, environment, admin_token_ref,
                 environ=None, keychain=None, request=None, timeout=10):
        parsed = install_plan._parse_endpoint(base_url)
        if parsed is None:
            raise AccountError("Infisical base URL is invalid")
        self.base_url = parsed["canonical"].rstrip("/")
        for label, value in (("project id", project_id), ("environment", environment)):
            if not isinstance(value, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value, re.ASCII
            ):
                raise AccountError(f"Infisical {label} is invalid")
        self.project_id = project_id
        self.environment = environment
        parsed_ref = reference(admin_token_ref)
        if parsed_ref is None or parsed_ref[0] not in {"env", "keychain"}:
            raise AccountError("Infisical admin token must use an env or keychain reference")
        self.admin_token_ref = admin_token_ref
        self.environ = os.environ if environ is None else environ
        self.keychain = keychain
        if request is not None and not callable(request):
            raise AccountError("Infisical request transport must be callable")
        self.request = request
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (
            0 < timeout <= 120
        ):
            raise AccountError("Infisical timeout must be between 0 and 120 seconds")
        self.timeout = timeout

    def _validate_path(self, path, field):
        if not isinstance(path, str) or not isinstance(field, str):
            raise SecretMissing()
        if INFISICAL_REF.fullmatch(f"infisical:{path}#{field}") is None:
            raise SecretMissing()
        if any(part in {"", ".", ".."} for part in path.split("/")):
            raise SecretUnavailable("credential_unavailable")

    def _token(self, service, host):
        resolver = NativeResolver(environ=self.environ, keychain=self.keychain)
        try:
            secret = resolver.resolve(self.admin_token_ref, service=service, host=host)
        except SecretScopeDenied:
            raise
        except SecretUnavailable:
            raise VaultOutage() from None
        if any(ch in secret.value for ch in ("\r", "\n", "\0")):
            raise VaultOutage()
        return secret.value

    def _url(self, path, field):
        from urllib.parse import quote, urlencode
        query = urlencode({
            "workspaceId": self.project_id,
            "environment": self.environment,
            "secretPath": "/" + path.lstrip("/"),
        })
        return (
            f"{self.base_url}/api/v3/secrets/raw/{quote(field, safe='')}?"
            + query
        )

    @staticmethod
    def _http_result(result):
        if isinstance(result, tuple) and len(result) == 2:
            status, body = result
        elif hasattr(result, "read"):
            status = getattr(result, "status", None)
            if status is None and hasattr(result, "getcode"):
                status = result.getcode()
            body = result.read(InfisicalReader.MAX_RESPONSE + 1)
        else:
            raise VaultOutage()
        if isinstance(body, str):
            body = body.encode("utf-8", "replace")
        if (
            isinstance(status, bool) or not isinstance(status, int)
            or not isinstance(body, (bytes, bytearray))
            or len(body) > InfisicalReader.MAX_RESPONSE
        ):
            raise VaultOutage()
        return status, bytes(body)

    def _default_request(self, url, headers):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        request = Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                body = response.read(self.MAX_RESPONSE + 1)
                return status, body
        except HTTPError as exc:
            try:
                body = exc.read(self.MAX_RESPONSE + 1)
            except Exception:
                body = b""
            finally:
                exc.close()
            return exc.code, body

    def _send(self, url, headers):
        try:
            if self.request is not None:
                result = self.request(url, headers, self.timeout)
            else:
                result = self._default_request(url, headers)
        except (SecretUnavailable, SecretScopeDenied):
            raise
        except Exception:
            raise VaultOutage() from None
        return self._http_result(result)

    def fetch(self, path, field, *, service, host):
        self._validate_path(path, field)
        token = self._token(service, host)
        url = self._url(path, field)
        headers = {
            "Accept": "application/json",
            "Authorization": "Bearer " + token,
        }
        status, body = self._send(url, headers)
        if status == 404:
            raise SecretMissing()
        if status == 410:
            raise SecretRevoked()
        if status != 200:
            if status in {401, 403, 408, 429} or status >= 500:
                raise VaultOutage()
            raise SecretUnavailable()
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise VaultOutage() from None
        if not isinstance(payload, dict):
            raise VaultOutage()
        secret = payload.get("secret") if isinstance(payload.get("secret"), dict) else payload
        state = secret.get("state", payload.get("state"))
        if state is None and secret.get("isDeleted") is True:
            state = "revoked"
        value = secret.get("secretValue", secret.get("value"))
        revision = secret.get(
            "version", secret.get("revision", payload.get("revision"))
        )
        if isinstance(value, str) and value == token:
            raise SecretScopeDenied("vault administration credentials cannot be route credentials")
        item = {}
        if state is not None:
            item["state"] = state
        if revision is not None:
            item["revision"] = revision
        if value is not None:
            item["value"] = value
        return item

    def __call__(self, path, field, *, service, host):
        return self.fetch(path, field, service=service, host=host)

    def resolve(self, ref, *, service, host):
        kind, path, field = _scoped_reference(ref, service=service, host=host)
        if ref == self.admin_token_ref:
            raise SecretScopeDenied("vault administration credentials cannot be route credentials")
        if kind != "infisical":
            raise SecretUnavailable("secret_store_mismatch")
        item = self.fetch(path, field, service=service, host=host)
        value, revision = _unpack_secret(item)
        return SecretValue(value, service, host, revision)


class InfisicalResolver:
    """Infisical transport is injected so tests and previews never use a network."""

    def __init__(self, fetch, admin_token_ref=None, environ=None, keychain=None):
        owner = getattr(fetch, "__self__", None)
        reader = (
            fetch if isinstance(fetch, InfisicalReader)
            else owner if isinstance(owner, InfisicalReader)
            else None
        )
        if reader is not None:
            if admin_token_ref is None:
                admin_token_ref = reader.admin_token_ref
            if environ is None:
                environ = reader.environ
            if keychain is None:
                keychain = reader.keychain
        if not callable(fetch):
            raise AccountError("Infisical resolver requires an injected fetch transport")
        self.fetch = fetch
        self._reader = reader
        self.admin_token_ref = admin_token_ref
        self.environ = os.environ if environ is None else environ
        self.keychain = keychain

    def _check_admin(self, host):
        if self.admin_token_ref is None:
            return None
        parsed = reference(self.admin_token_ref)
        if parsed is None:
            raise VaultOutage()
        kind, name, _field = parsed
        try:
            if kind == "env":
                if name not in self.environ:
                    raise VaultOutage()
                value, _revision = _unpack_secret(self.environ[name])
            elif kind == "keychain":
                if self.keychain is None:
                    raise VaultOutage()
                item = self.keychain(name) if callable(self.keychain) else self.keychain.get(name)
                value, _revision = _unpack_secret(item)
            else:
                raise VaultOutage()
        except SecretUnavailable:
            raise VaultOutage() from None
        except Exception:
            raise VaultOutage() from None
        return value

    def resolve(self, ref, *, service, host):
        kind, path, field = _scoped_reference(ref, service=service, host=host)
        if self.admin_token_ref is not None and ref == self.admin_token_ref:
            raise SecretScopeDenied("vault administration credentials cannot be route credentials")
        if kind != "infisical":
            raise SecretUnavailable("secret_store_mismatch")
        admin_value = self._check_admin(host)
        try:
            if self._reader is not None:
                item = self._reader.fetch(path, field, service=service, host=host)
            else:
                item = self.fetch(path, field)
        except (SecretUnavailable, SecretScopeDenied):
            raise
        except (ConnectionError, TimeoutError, OSError):
            raise VaultOutage() from None
        except Exception:
            raise VaultOutage() from None
        value, revision = _unpack_secret(item)
        if admin_value is not None and value == admin_value:
            raise SecretScopeDenied("vault administration credentials cannot be route credentials")
        return SecretValue(value, service, host, revision)


def instant(value, label):
    if isinstance(value, str) and TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise AccountError(f"{label} must be a timestamp with a UTC offset")


def stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_money(value, label, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise AccountError(f"{label} must be a nonnegative decimal")
    try:
        amount = Decimal(str(value))
    except (DecimalException, ValueError):
        raise AccountError(f"{label} must be a nonnegative decimal") from None
    if not amount.is_finite() or amount < 0:
        raise AccountError(f"{label} must be a nonnegative decimal")
    if positive and amount == 0:
        raise AccountError(f"{label} must be positive")
    if amount != 0 and (amount.adjusted() >= 18 or amount.as_tuple().exponent < -6):
        raise AccountError(f"{label} has too many digits")
    return amount


def money_text(amount):
    if amount == 0:
        return "0"
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def parse_anchor(value, label):
    if not isinstance(value, str) or not ANCHOR.fullmatch(value):
        raise AccountError(f"{label} must be YYYY-MM-DDTHH:MM:SS")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise AccountError(f"{label} must be a real local date and time") from None
    if parsed.isoformat() != value:
        raise AccountError(f"{label} must use YYYY-MM-DDTHH:MM:SS")
    return parsed


def parse_zone(value, label):
    if not isinstance(value, str) or not value.strip():
        raise AccountError(f"{label} must be an IANA time zone")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise AccountError(f"{label} is not a known IANA time zone") from None


def _combine(day_value, time_value, zone):
    return datetime.combine(day_value, time_value, tzinfo=zone)


def _month_start(year, month, anchor_day, anchor_time, zone):
    day_value = date(year, month, min(anchor_day, calendar.monthrange(year, month)[1]))
    return _combine(day_value, anchor_time, zone)


def _shift_month(year, month, delta):
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _year_start(year, anchor_month, anchor_day, anchor_time, zone):
    day_value = date(year, anchor_month, min(anchor_day, calendar.monthrange(year, anchor_month)[1]))
    return _combine(day_value, anchor_time, zone)


def cycle_bounds(cadence, anchor, zone, at):
    """Return the half-open [start, end) allowance cycle in UTC for a local anchor."""
    local = at.astimezone(zone)
    anchor_time = anchor.time()
    if cadence == "daily":
        day_value = local.date()
        start_local = _combine(day_value, anchor_time, zone)
        if local < start_local:
            day_value -= timedelta(days=1)
            start_local = _combine(day_value, anchor_time, zone)
        end_local = _combine(day_value + timedelta(days=1), anchor_time, zone)
    elif cadence == "weekly":
        day_value = local.date() - timedelta(days=(local.weekday() - anchor.weekday()) % 7)
        start_local = _combine(day_value, anchor_time, zone)
        if local < start_local:
            day_value -= timedelta(days=7)
            start_local = _combine(day_value, anchor_time, zone)
        end_local = _combine(day_value + timedelta(days=7), anchor_time, zone)
    elif cadence == "monthly":
        year, month = local.year, local.month
        start_local = _month_start(year, month, anchor.day, anchor_time, zone)
        if local < start_local:
            year, month = _shift_month(year, month, -1)
            start_local = _month_start(year, month, anchor.day, anchor_time, zone)
        next_year, next_month = _shift_month(year, month, 1)
        end_local = _month_start(next_year, next_month, anchor.day, anchor_time, zone)
    elif cadence == "yearly":
        year = local.year
        start_local = _year_start(year, anchor.month, anchor.day, anchor_time, zone)
        if local < start_local:
            year -= 1
            start_local = _year_start(year, anchor.month, anchor.day, anchor_time, zone)
        end_local = _year_start(year + 1, anchor.month, anchor.day, anchor_time, zone)
    else:
        raise AccountError("unknown allowance cadence")
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def validate_allowance(raw, label):
    if not isinstance(raw, dict):
        raise AccountError(f"{label} allowance must be an object")
    allowed = {
        "currency", "amount", "cadence", "cycle_anchor", "time_zone",
        "spending_authorized", "spent",
    }
    if set(raw) - allowed:
        raise AccountError(f"{label} allowance contains an unknown field")
    required = {"currency", "amount", "cadence", "cycle_anchor", "time_zone", "spending_authorized"}
    missing = required - raw.keys()
    if missing:
        raise AccountError(f"{label} allowance is missing {min(missing)}")
    currency = raw["currency"]
    if not isinstance(currency, str) or not CURRENCY.fullmatch(currency):
        raise AccountError(f"{label} allowance currency must be a three-letter uppercase code")
    amount = parse_money(raw["amount"], f"{label} allowance amount", positive=True)
    spent = parse_money(raw.get("spent", 0), f"{label} allowance spent")
    cadence = raw["cadence"]
    if cadence not in CADENCES:
        raise AccountError(f"{label} allowance cadence must be daily, weekly, monthly or yearly")
    anchor = parse_anchor(raw["cycle_anchor"], f"{label} cycle_anchor")
    zone = parse_zone(raw["time_zone"], f"{label} time_zone")
    if type(raw["spending_authorized"]) is not bool:
        raise AccountError(f"{label} spending_authorized must be a boolean")
    return {
        "currency": currency,
        "amount": amount,
        "spent": spent,
        "cadence": cadence,
        "cycle_anchor": raw["cycle_anchor"],
        "anchor": anchor,
        "time_zone": raw["time_zone"],
        "zone": zone,
        "spending_authorized": raw["spending_authorized"],
    }


class AllowanceBook:
    """Deterministic per-account schedule and spend checks; no persistent store."""

    def __init__(self, accounts, *, now=None):
        self.now = instant(now, "now") if isinstance(now, str) else (
            (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        )
        self.accounts = {}
        self._spent = {}
        for account in accounts:
            if not isinstance(account, dict) or not isinstance(account.get("id"), str):
                raise AccountError("allowance account requires an id")
            if account.get("allowance") is None:
                continue
            config = validate_allowance(account["allowance"], account["id"])
            self.accounts[account["id"]] = config
            start, _end = cycle_bounds(
                config["cadence"], config["anchor"], config["zone"], self.now
            )
            if config["spent"]:
                self._spent[(account["id"], start)] = config["spent"]

    def _config(self, account):
        config = self.accounts.get(account)
        if config is None:
            raise AccountError("spending_not_authorized")
        return config

    def _balance(self, account, at):
        config = self._config(account)
        when = instant(at, "at") if isinstance(at, str) else (
            (at or self.now).astimezone(timezone.utc)
        )
        start, end = cycle_bounds(config["cadence"], config["anchor"], config["zone"], when)
        spent = self._spent.get((account, start), Decimal(0))
        remaining = max(Decimal(0), config["amount"] - spent)
        return {
            "config": config, "when": when, "start": start, "end": end,
            "spent": spent, "remaining": remaining,
        }

    def balance(self, account, at=None):
        if account not in self.accounts:
            return None
        value = self._balance(account, at)
        config = value["config"]
        return {
            "configured": True,
            "currency": config["currency"],
            "amount": money_text(config["amount"]),
            "cadence": config["cadence"],
            "cycle_anchor": config["cycle_anchor"],
            "time_zone": config["time_zone"],
            "spending_authorized": config["spending_authorized"],
            "spent": money_text(value["spent"]),
            "remaining": money_text(value["remaining"]),
            "cycle_start": stamp(value["start"]),
            "cycle_end": stamp(value["end"]),
            "exhausted": value["remaining"] <= 0,
        }

    def authorize(self, account, *, route_account, route_alias, amount, at=None,
                  currency=None, paid=True, verified_free=False):
        if account != route_account:
            raise AccountError("cross-account substitution denied")
        if not isinstance(route_alias, str) or not route_alias:
            raise AccountError("route alias is required")
        if verified_free or not paid:
            return {
                "allowed": True, "paid": False, "account": account,
                "route": route_alias, "charged": "0",
            }
        config = self._config(account)
        if not config["spending_authorized"]:
            raise AccountError("spending_not_authorized")
        request_amount = parse_money(amount, "amount")
        if currency is not None:
            if not isinstance(currency, str) or currency != config["currency"]:
                raise AccountError("currency_mismatch")
        value = self._balance(account, at)
        if request_amount > value["remaining"]:
            raise AccountError("allowance_exhausted")
        return {
            "allowed": True, "paid": True, "account": account, "route": route_alias,
            "charged": money_text(request_amount),
            "remaining": money_text(value["remaining"] - request_amount),
            "cycle_start": stamp(value["start"]), "cycle_end": stamp(value["end"]),
        }

    def spend(self, account, *, route_account, route_alias, amount, at=None,
              currency=None, paid=True, verified_free=False):
        receipt = self.authorize(
            account, route_account=route_account, route_alias=route_alias,
            amount=amount, at=at, currency=currency, paid=paid, verified_free=verified_free,
        )
        if receipt["paid"]:
            value = self._balance(account, at)
            spent_now = value["spent"] + parse_money(amount, "amount")
            self._spent[(account, value["start"])] = spent_now
            receipt["remaining"] = money_text(max(Decimal(0), value["config"]["amount"] - spent_now))
        return receipt


def _check_keys(value, required, optional, label):
    if not isinstance(value, dict):
        raise AccountError(f"{label} must be an object")
    allowed = set(required) | set(optional)
    if extra := set(value) - allowed:
        raise AccountError(f"{label} contains an unknown field: {min(extra)}")
    if missing := set(required) - set(value):
        raise AccountError(f"{label} is missing {min(missing)}")
    return value


def _text(value, label):
    if not isinstance(value, str) or not value.strip() or PLACEHOLDER.search(value):
        raise AccountError(f"{label} must be a nonempty safe string")
    return value


def _identifier(value, label):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise AccountError(f"{label} must be a valid identifier")
    return value


def _preview(plan, home):
    if not isinstance(plan, dict):
        raise AccountError("plan must be a JSON object")
    try:
        report = install_plan.preview(
            plan, Path(home) if home is not None else Path("/"), check_local=False
        )
    except install_plan.PlanError as exc:
        raise AccountError(str(exc)) from None
    if report.get("blocked"):
        codes = ",".join(report.get("conflict_codes", [])) or "invalid"
        raise AccountError(f"placement plan is blocked: {codes}")
    return report


def _normalize_accounts(raw_accounts, report):
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise AccountError("catalog requires a nonempty accounts list")
    hosts = {host["id"] for host in report["hosts"]}
    accounts = {}
    for index, raw in enumerate(raw_accounts):
        label = f"account entry {index + 1}"
        _check_keys(
            raw, ("id", "operator", "allowed_providers"),
            ("credentials", "native_sign_in", "allowance"), label,
        )
        ident = _identifier(raw["id"], f"{label} id")
        if ident in accounts:
            raise AccountError(f"duplicate account id {ident}")
        label = f"account {ident}"
        operator = _text(raw["operator"], f"{label} operator")
        providers = raw["allowed_providers"]
        if not isinstance(providers, list) or not providers or any(
            not isinstance(item, str) or not IDENTIFIER.fullmatch(item) for item in providers
        ) or len(set(providers)) != len(providers):
            raise AccountError(f"{label} allowed_providers must contain distinct provider ids")
        credentials = {}
        for entry in raw.get("credentials", []):
            _check_keys(entry, ("provider", "ref"), ("host",), f"{label} credential")
            provider = _identifier(entry["provider"], f"{label} credential provider")
            if provider in credentials:
                raise AccountError(f"{label} has duplicate credentials for {provider}")
            if reference(entry["ref"]) is None:
                raise AccountError(f"{label} credential reference is invalid")
            if "host" in entry and entry["host"] not in hosts:
                raise AccountError(f"{label} credential host is unknown")
            credentials[provider] = {"ref": entry["ref"], "host": entry.get("host")}
        sign_in = None
        if "native_sign_in" in raw:
            item = _check_keys(
                raw["native_sign_in"], ("provider", "host", "status"),
                ("expires_at", "refresh_token_ref"), f"{label} native_sign_in",
            )
            status = item["status"]
            if not isinstance(status, str) or status not in SIGN_IN_STATUSES:
                raise AccountError(f"{label} native sign-in status is invalid")
            sign_in = {
                "provider": _identifier(item["provider"], f"{label} native provider"),
                "host": _text(item["host"], f"{label} native host"),
                "status": status,
            }
            if sign_in["host"] not in hosts:
                raise AccountError(f"{label} native host is unknown")
            if "expires_at" in item:
                sign_in["expires_at"] = instant(item["expires_at"], f"{label} sign-in expiry")
            if "refresh_token_ref" in item:
                if reference(item["refresh_token_ref"]) is None:
                    raise AccountError(f"{label} refresh token reference is invalid")
                sign_in["refresh_token_ref"] = item["refresh_token_ref"]
        allowance = None
        if "allowance" in raw:
            validate_allowance(raw["allowance"], label)
            allowance = copy.deepcopy(raw["allowance"])
        accounts[ident] = {
            "id": ident, "operator": operator,
            "allowed_providers": sorted(providers),
            "credentials": credentials, "native_sign_in": sign_in,
            "allowance": allowance,
        }
    return accounts


def _normalize_routes(raw_routes, report, accounts):
    if not isinstance(raw_routes, list) or not raw_routes:
        raise AccountError("catalog requires a nonempty routes list")
    plan_providers = {item["id"]: item for item in report["providers"]}
    reserved = {"auto", "work", "text-helper", "image-helper"}
    routes = {}
    for index, raw in enumerate(raw_routes):
        label = f"route entry {index + 1}"
        _check_keys(
            raw, ("alias", "account", "kind", "provider", "model"),
            ("endpoint", "paid", "verified_free", "supported", "expires_at",
             "capabilities", "fallbacks", "role", "effort", "name"), label,
        )
        alias = _identifier(raw["alias"], f"{label} alias")
        if alias in reserved:
            raise AccountError(f"route alias {alias} is reserved")
        if alias in routes:
            raise AccountError(f"duplicate route alias {alias}")
        label = f"route {alias}"
        account = raw["account"]
        if not isinstance(account, str) or account not in accounts:
            raise AccountError(f"{label} references an unknown account")
        kind = raw["kind"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise AccountError(f"{label} kind must be subscription, api or local")
        provider = _identifier(raw["provider"], f"{label} provider")
        model = _text(raw["model"], f"{label} model")
        role = raw.get("role")
        if role is not None and (not isinstance(role, str) or role not in {"lead", "adviser"}):
            raise AccountError(f"{label} role must be lead or adviser")
        endpoint = None
        if "endpoint" in raw:
            parsed = install_plan._parse_endpoint(raw["endpoint"])
            if parsed is None:
                raise AccountError(f"{label} endpoint is invalid")
            endpoint = raw["endpoint"]
        if provider in plan_providers:
            if endpoint is not None:
                raise AccountError(f"{label} endpoint must come from the placement plan provider")
            endpoint = plan_providers[provider]["endpoint"]
        elif kind != "subscription" or endpoint is None:
            raise AccountError(f"{label} references an unknown provider")
        paid = raw.get("paid")
        if paid is None:
            paid = bool(plan_providers[provider]["paid"]) if provider in plan_providers else False
        if type(paid) is not bool:
            raise AccountError(f"{label} paid must be a boolean")
        if (
            provider in plan_providers
            and plan_providers[provider]["paid"] is True
            and paid is False
        ):
            raise AccountError(f"{label} cannot mark a paid placement plan provider as unpaid")
        verified_free = raw.get("verified_free", False)
        if type(verified_free) is not bool:
            raise AccountError(f"{label} verified_free must be a boolean")
        if paid and verified_free:
            raise AccountError(f"{label} cannot be both paid and verified free")
        if kind == "local" and paid:
            raise AccountError(f"{label} local route must not be paid")
        supported = raw.get("supported", True)
        if type(supported) is not bool:
            raise AccountError(f"{label} supported must be a boolean")
        expires_at = None
        if "expires_at" in raw:
            expires_at = instant(raw["expires_at"], f"{label} expires_at")
        capabilities = raw.get("capabilities", {})
        if not isinstance(capabilities, dict):
            raise AccountError(f"{label} capabilities must be an object")
        for flag in ("image", "tools"):
            if flag in capabilities and type(capabilities[flag]) is not bool:
                raise AccountError(f"{label} capability {flag} must be a boolean")
        if "limit" in capabilities:
            limit = capabilities["limit"]
            if not isinstance(limit, dict) or set(limit) - {"context", "input", "output"}:
                raise AccountError(f"{label} limit capability is invalid")
            for key in ("context", "output"):
                if type(limit.get(key)) is not int or limit[key] <= 0:
                    raise AccountError(f"{label} limit capability is invalid")
            if "input" in limit and (type(limit["input"]) is not int or limit["input"] <= 0):
                raise AccountError(f"{label} limit capability is invalid")
        effort = raw.get("effort")
        if effort is not None and effort not in provider_profiles.EFFORTS:
            raise AccountError(f"{label} effort is invalid")
        name = raw.get("name")
        if name is not None and (
            not isinstance(name, str) or not name.strip() or "{env:" in name or "{file:" in name
        ):
            raise AccountError(f"{label} display name is invalid")
        fallbacks = raw.get("fallbacks", [])
        if (
            not isinstance(fallbacks, list)
            or any(not isinstance(target, str) or not IDENTIFIER.fullmatch(target) for target in fallbacks)
            or len(set(fallbacks)) != len(fallbacks)
        ):
            raise AccountError(f"{label} fallbacks must be distinct route aliases")
        routes[alias] = {
            "alias": alias, "account": account, "kind": kind, "provider": provider,
            "model": model, "role": role, "endpoint": endpoint, "paid": paid,
            "verified_free": verified_free, "supported": supported,
            "expires_at": expires_at, "capabilities": copy.deepcopy(capabilities),
            "fallbacks": list(fallbacks), "effort": effort, "name": name,
            "plan_provider": plan_providers.get(provider),
        }
    known = set(plan_providers) | {route["provider"] for route in routes.values() if route["endpoint"]}
    leads = [alias for alias, route in routes.items() if route["role"] == "lead"]
    advisers = [alias for alias, route in routes.items() if route["role"] == "adviser"]
    if len(leads) > 1 or len(advisers) > 1:
        raise AccountError("at most one lead and one adviser route may be declared")
    for alias, route in routes.items():
        if route["provider"] not in known:
            raise AccountError(f"route {alias} references an unknown provider")
        if alias in route["fallbacks"]:
            raise AccountError(f"route {alias} cannot fall back to itself")
        for target in route["fallbacks"]:
            if target not in routes:
                raise AccountError(f"route {alias} has an unavailable fallback {target}")
    for ident, account in accounts.items():
        if any(provider not in known for provider in account["allowed_providers"]):
            raise AccountError(f"account {ident} allows an unknown provider")
        if any(provider not in known for provider in account["credentials"]):
            raise AccountError(f"account {ident} has credentials for an unknown provider")
        if account["native_sign_in"] and account["native_sign_in"]["provider"] not in known:
            raise AccountError(f"account {ident} native sign-in names an unknown provider")
    return routes, plan_providers


def _normalize_clients(raw_clients, report, accounts, routes, plan_providers, catalog):
    local_host = report["topology"]["local_host"]
    references = set(report["services"]["secrets"]["references"])
    protected = {
        provider.get("credential_ref") for provider in plan_providers.values()
        if provider.get("credential_ref")
    }
    for account in accounts.values():
        protected.update(item["ref"] for item in account["credentials"].values())
        if account["native_sign_in"] and account["native_sign_in"].get("refresh_token_ref"):
            protected.add(account["native_sign_in"]["refresh_token_ref"])
    secrets = catalog.get("secrets", {})
    _check_keys(secrets, (), ("backend", "admin_token_ref"), "catalog secrets")
    backend = secrets.get("backend", "native")
    if backend not in {"native", "keychain", "environment", "infisical"}:
        raise AccountError("catalog secrets backend must be native, keychain, environment or infisical")
    admin_ref = secrets.get("admin_token_ref")
    if admin_ref is not None:
        if backend != "infisical":
            raise AccountError("vault admin token reference requires the Infisical backend")
        if reference(admin_ref) is None:
            raise AccountError("vault admin token reference is invalid")
        if admin_ref in protected:
            raise AccountError(
                "vault admin token must be distinct from route, gateway or refresh credentials"
            )
        protected.add(admin_ref)
    if raw_clients is None:
        plan_client = report["services"]["client"]
        raw_clients = [{
            "id": "local", "role": "worker", "host": local_host,
            "gateway_key_ref": plan_client["gateway_key_ref"], "models": ["auto"],
        }]
    if not isinstance(raw_clients, list) or not raw_clients:
        raise AccountError("catalog clients must be a nonempty list")
    clients = {}
    for index, raw in enumerate(raw_clients):
        label = f"client entry {index + 1}"
        _check_keys(raw, ("id", "role", "host", "gateway_key_ref"), ("models",), label)
        ident = _identifier(raw["id"], f"{label} id")
        if ident in clients:
            raise AccountError(f"duplicate client id {ident}")
        label = f"client {ident}"
        role = raw["role"]
        if role not in ROLES:
            raise AccountError(f"{label} role must be lead or worker")
        if raw["host"] != local_host:
            raise AccountError(f"{label} must remain on the authorized local host")
        ref = raw["gateway_key_ref"]
        parsed = reference(ref)
        if parsed is None or parsed[0] != "env":
            raise AccountError(f"{label} requires an env gateway key reference")
        if ref not in references:
            raise AccountError(f"{label} gateway key reference is not listed in plan secrets")
        if ref in protected:
            raise AccountError(
                f"{label} gateway key must be distinct from provider, vault or refresh credentials"
            )
        if any(item["gateway_key_ref"] == ref for item in clients.values()):
            raise AccountError("clients require separate scoped gateway key references")
        models = raw.get("models")
        if models is not None:
            if not isinstance(models, list) or not models or len(set(models)) != len(models):
                raise AccountError(f"{label} models must be a nonempty distinct list")
            for model in models:
                _identifier(model, f"{label} model")
                if model in {"work", "text-helper", "image-helper"}:
                    raise AccountError(f"{label} grant must use concrete aliases or auto")
        clients[ident] = {
            "id": ident, "role": role, "host": raw["host"],
            "gateway_key_ref": ref, "models": None if models is None else sorted(models),
        }
    return clients, backend, admin_ref


def _resolve_routes(routes, accounts, book, resolver, now, local_host, gateway_host):
    entries, resolved, resolved_refs = {}, {}, {}
    for alias in sorted(routes):
        route = routes[alias]
        account = accounts[route["account"]]
        reasons = set()
        credential = {
            "state": "not_required", "service": "litellm",
            "host": gateway_host, "revision": None,
        }
        if route["provider"] not in account["allowed_providers"]:
            reasons.add("provider_not_allowed")
        if not route["supported"]:
            reasons.add("route_unsupported")
        if route["expires_at"] is not None and now >= route["expires_at"]:
            reasons.add("route_expired")
        pending_ref = None
        if route["kind"] == "subscription":
            native = account["native_sign_in"]
            if native is None:
                reasons.add("native_sign_in_missing")
            else:
                if native["provider"] != route["provider"]:
                    reasons.add("native_provider_mismatch")
                if native["status"] != "authorized":
                    reasons.add(
                        "native_sign_in_expired" if native["status"] == "expired"
                        else "native_sign_in_unsupported"
                    )
                if native["host"] != local_host:
                    reasons.add("native_host_unauthorized")
                if native.get("expires_at") is not None and now >= native["expires_at"]:
                    reasons.add("native_sign_in_expired")
                credential = {
                    "state": "native_host_local", "service": "client",
                    "host": local_host, "revision": None,
                }
        else:
            cap = account["credentials"].get(route["provider"])
            if cap is not None:
                if cap.get("host") is not None and cap["host"] != gateway_host:
                    reasons.add("credential_scope_mismatch")
                pending_ref = cap["ref"]
            elif route["plan_provider"] is not None:
                pending_ref = route["plan_provider"].get("credential_ref")
            needs = route["kind"] == "api" or (
                route["plan_provider"] is not None
                and (route["plan_provider"]["paid"] or route["plan_provider"]["remote"])
            )
            if pending_ref is None:
                if needs:
                    reasons.add("credential_missing")
            else:
                credential = {
                    "state": "pending", "service": "litellm",
                    "host": gateway_host, "revision": None, "ref": pending_ref,
                }
        if route["paid"] and not route["verified_free"]:
            if route["account"] not in book.accounts:
                reasons.add("spending_not_authorized")
            else:
                config = book._config(route["account"])
                if not config["spending_authorized"]:
                    reasons.add("spending_not_authorized")
                else:
                    if book.balance(route["account"], now)["exhausted"]:
                        reasons.add("allowance_exhausted")
        if not reasons and pending_ref is not None:
            try:
                secret = resolver.resolve(pending_ref, service="litellm", host=gateway_host)
            except SecretUnavailable as exc:
                reasons.add(exc.code)
                credential = {
                    "state": "unavailable", "reason": exc.code, "service": "litellm",
                    "host": gateway_host, "revision": None, "ref": pending_ref,
                }
            except SecretScopeDenied:
                reasons.add("credential_scope_denied")
                credential = {
                    "state": "unavailable", "reason": "credential_scope_denied",
                    "service": "litellm", "host": gateway_host,
                    "revision": None, "ref": pending_ref,
                }
            else:
                resolved[alias] = secret
                resolved_refs[alias] = pending_ref
                credential = {
                    "state": "resolved", "service": secret.service, "host": secret.host,
                    "revision": secret.revision, "ref": pending_ref,
                }
        if reasons and credential.get("state") == "pending":
            credential["state"] = "not_attempted"
        entries[alias] = {
            "alias": alias, "account": route["account"], "kind": route["kind"],
            "provider": route["provider"], "model": route["model"], "role": route["role"],
            "paid": route["paid"], "verified_free": route["verified_free"],
            "status": "unavailable" if reasons else "available",
            "reasons": sorted(reasons),
            "reason": sorted(reasons)[0] if reasons else None,
            "configured_fallbacks": list(route["fallbacks"]),
            "fallbacks": [], "credential": credential,
        }
    owners = {}
    for alias, secret in resolved.items():
        account = routes[alias]["account"]
        if secret.value in owners and owners[secret.value] != account:
            raise AccountError("credential reuse across accounts denied")
        owners[secret.value] = account
    return entries, resolved, resolved_refs


def _filter_retries(entries, routes, accounts, subscription_only):
    blocked = []
    for alias in sorted(entries):
        entry = entries[alias]
        route = routes[alias]
        account = accounts[route["account"]]
        effective = []
        for target in route["fallbacks"]:
            target_route = routes[target]
            target_entry = entries[target]
            reason = None
            if target_route["provider"] not in account["allowed_providers"]:
                reason = "provider_restriction_on_retry"
            elif target_route["account"] != entry["account"]:
                reason = "cross_account_retry"
            elif entry["role"] not in {"lead", "adviser"} and target_route["role"] in {
                "lead", "adviser"
            }:
                reason = "lead_grant_restriction"
            elif subscription_only and target_route["kind"] == "subscription":
                reason = "subscription_only_retry"
            elif target_entry["status"] != "available":
                reason = "fallback_unavailable"
            if reason is not None:
                blocked.append({"source": alias, "target": target, "reason": reason})
            elif entry["status"] == "available":
                effective.append(target)
        entry["fallbacks"] = effective if entry["status"] == "available" else []
    return sorted(blocked, key=lambda item: (item["source"], item["target"]))


def _env_name_for_ref(ref, account_id, provider):
    parsed = reference(ref)
    if parsed is not None and parsed[0] == "env":
        return parsed[1]
    digest = hashlib.sha256(
        f"{account_id}\0{provider}\0{ref}".encode("utf-8")
    ).hexdigest()[:16].upper()
    return "STACK_ACCOUNT_" + digest + "_KEY"


def _client_grants(clients, routes, available_aliases, lead_alias, adviser_alias):
    available = set(available_aliases)
    known = set(routes) | {"auto"}
    grants = {}
    for ident in sorted(clients):
        client = dict(clients[ident])
        if client["models"] is None:
            if client["role"] == "lead":
                models = ["auto"]
                if lead_alias is not None:
                    models.append(lead_alias)
                if adviser_alias is not None:
                    models.append(adviser_alias)
            else:
                models = ["auto"]
        else:
            models = list(client["models"])
        for model in models:
            if model not in known:
                raise AccountError(f"client {ident} grant references unavailable model {model}")
        declared = set(models)
        if "auto" not in declared:
            raise AccountError(f"client {ident} grant must include auto")
        lead_aliases = {
            alias for alias, route in routes.items()
            if route["role"] in {"lead", "adviser"}
        }
        if client["role"] == "worker" and (
            declared & lead_aliases
            or (lead_alias is not None and lead_alias in declared)
            or (adviser_alias is not None and adviser_alias in declared)
        ):
            raise AccountError(f"worker client {ident} cannot include lead or adviser grants")
        if client["role"] == "lead":
            if lead_alias is None:
                raise AccountError(f"lead client {ident} requires an available lead route")
            if lead_alias not in declared:
                raise AccountError(f"lead client {ident} grant must include the lead model")
        client["grant"] = sorted(model for model in declared if model in available or model == "auto")
        grants[ident] = client
    return grants


def _build_client_profiles(template, report, grants, lead_alias, gateway_provider):
    endpoint = report["services"]["client"]["endpoint"]
    profiles = {}
    allowed_providers = {gateway_provider, "local-orchestrator"}
    for ident in sorted(grants):
        client = grants[ident]
        parsed = reference(client["gateway_key_ref"])
        env_name = parsed[1]
        grant = set(client["grant"])
        providers = {}
        for name in sorted(template.get("providers", {})):
            source = template["providers"][name]
            if name not in allowed_providers:
                raise AccountError("client profile contains an unexpected provider")
            chosen = {
                alias: copy.deepcopy(model)
                for alias, model in source.get("models", {}).items()
                if alias in grant
            }
            if not chosen:
                continue
            entry = copy.deepcopy(source)
            entry["models"] = chosen
            entry["env"] = [env_name]
            settings = entry.setdefault("settings", {})
            settings["baseURL"] = endpoint
            settings["apiKey"] = "{env:" + env_name + "}"
            providers[name] = entry
        if gateway_provider not in providers or "auto" not in providers[gateway_provider]["models"]:
            raise AccountError(f"client {ident} grant is missing the Auto gateway model")
        orchestrator_model = f"{gateway_provider}/auto"
        if (
            "local-orchestrator" in providers
            and lead_alias in providers["local-orchestrator"]["models"]
        ):
            orchestrator_model = "local-orchestrator/" + lead_alias
        source_agent = template.get("agents", {}).get("orchestrator")
        orchestrator = copy.deepcopy(source_agent) if isinstance(source_agent, dict) else {
            "mode": "primary"
        }
        orchestrator["mode"] = "primary"
        orchestrator["model"] = orchestrator_model
        profiles[ident] = {
            "$schema": template.get("$schema", "https://opencode.ai/config.json"),
            "model": f"{gateway_provider}/auto",
            "default_agent": "orchestrator",
            "providers": providers,
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                *[
                    {"action": "provider.use", "resource": name, "effect": "allow"}
                    for name in sorted(providers)
                ],
            ],
            "agents": {
                "orchestrator": orchestrator,
                "general": {"model": f"{gateway_provider}/auto"},
                "explore": {"model": f"{gateway_provider}/auto"},
            },
        }
        if client["role"] == "lead" and "plugins" in template:
            plugins = copy.deepcopy(template["plugins"])
            if isinstance(plugins, list):
                for plugin in plugins:
                    options = plugin.get("options") if isinstance(plugin, dict) else None
                    if not isinstance(options, dict):
                        continue
                    for field in ("leadModel", "adviserModel"):
                        value = options.get(field)
                        if (
                            isinstance(value, str)
                            and value.rsplit("/", 1)[-1] not in grant
                        ):
                            options.pop(field, None)
            profiles[ident]["plugins"] = plugins
    return profiles


def _generate_configs(report, routes, entries, resolved, resolved_refs, accounts, clients,
                      subscription_only):
    available_aliases = sorted(
        alias for alias in entries if entries[alias]["status"] == "available"
    )
    gateway_provider = report["services"]["client"]["provider"]
    if not available_aliases:
        return {
            "gateway": None, "clients": {}, "grants": {},
            "auto": {
                "configured": False, "model": None, "targets": [], "routing": False,
            },
        }
    lead_alias = next(
        (alias for alias in available_aliases if routes[alias]["role"] == "lead"), None
    )
    adviser_alias = next(
        (alias for alias in available_aliases if routes[alias]["role"] == "adviser"), None
    )
    if adviser_alias is not None and lead_alias is None:
        raise AccountError("adviser route requires an available lead route")
    worker_targets = [
        alias for alias in available_aliases
        if routes[alias]["role"] not in {"lead", "adviser"}
        and not (subscription_only and routes[alias]["kind"] == "subscription")
    ]
    if not worker_targets:
        raise AccountError("Auto requires an available worker route")
    grants = _client_grants(clients, routes, available_aliases, lead_alias, adviser_alias)

    profile_keys = sorted({
        (routes[alias]["account"], routes[alias]["provider"]) for alias in available_aliases
    })
    profile_ids = {key: f"profile-{index + 1}" for index, key in enumerate(profile_keys)}
    profiles, gen_env = [], {}
    for key in profile_keys:
        account_id, provider = key
        siblings = [
            alias for alias in available_aliases
            if routes[alias]["account"] == account_id and routes[alias]["provider"] == provider
        ]
        sample = routes[siblings[0]]
        profile = {
            "id": profile_ids[key], "connected": True,
            "operator": accounts[account_id]["operator"], "account": account_id,
            "endpoint": sample["endpoint"], "paid": sample["paid"],
        }
        credential_aliases = sorted(alias for alias in siblings if alias in resolved)
        if credential_aliases:
            refs = {resolved_refs[alias] for alias in credential_aliases}
            values = {resolved[alias].value for alias in credential_aliases}
            if len(refs) != 1 or len(values) != 1:
                raise AccountError("conflicting credential binding for a provider account")
            ref = next(iter(refs))
            secret = resolved[credential_aliases[0]]
            env_name = _env_name_for_ref(ref, account_id, provider)
            if env_name in gen_env and gen_env[env_name] != secret.value:
                raise AccountError("conflicting credential binding for the gateway environment")
            gen_env[env_name] = secret.value
            profile["api_key_env"] = env_name
        profiles.append(profile)

    gen_routes = []
    for alias in available_aliases:
        route = routes[alias]
        entry = entries[alias]
        item = {
            "alias": alias,
            "profile": profile_ids[(route["account"], route["provider"])],
            "model": route["model"],
        }
        if entry["fallbacks"]:
            item["fallbacks"] = list(entry["fallbacks"])
        if route["capabilities"]:
            item["capabilities"] = copy.deepcopy(route["capabilities"])
        if route["effort"] is not None:
            item["effort"] = route["effort"]
        if route["name"] is not None:
            item["name"] = route["name"]
        gen_routes.append(item)

    routing = None
    if len(worker_targets) >= 2:
        classification = report["services"].get("classification") or {}
        endpoint = classification.get("endpoint")
        parsed = install_plan._parse_endpoint(endpoint) if isinstance(endpoint, str) else None
        if parsed is None or parsed["host"] not in {"localhost", "127.0.0.1", "::1"}:
            raise AccountError("classification endpoint must be loopback for the single Auto configuration")
        used = {route["alias"] for route in gen_routes} | set(routes)
        classifier_alias, suffix = "stack-classifier", 1
        while classifier_alias in used:
            classifier_alias = f"stack-classifier-{suffix}"
            suffix += 1
        profiles.append({
            "id": "classifier", "connected": True,
            "operator": "stack", "account": "classifier",
            "endpoint": endpoint, "paid": False,
        })
        gen_routes.append({
            "alias": classifier_alias, "profile": "classifier",
            "model": "strands_decider/local",
        })
        names = sorted(worker_targets)
        tiers = {
            tier: [names[index % len(names)]]
            for index, tier in enumerate(("SIMPLE", "MEDIUM", "COMPLEX", "REASONING"))
        }
        routing = {"tiers": tiers, "classifier": classifier_alias, "default": names[0]}
    else:
        first = worker_targets[0]
        gen_routes.sort(key=lambda item: (item["alias"] != first, item["alias"]))

    lead_policy = None
    if lead_alias is not None:
        scoped = sorted(set(["auto", "work", *available_aliases]))
        lead_policy = {
            "scoped_models": scoped, "lead": lead_alias, "separate_provider": True,
        }
        if adviser_alias is not None:
            lead_policy["adviser"] = adviser_alias
    try:
        gateway, template_client = provider_profiles.generate(
            profiles, gen_routes, helpers=None, environ=gen_env, allow_paid=True,
            routing=routing, connectors=None, recovery=False,
            subscription_only=subscription_only, effort_routing=False,
            lead_policy=lead_policy,
        )
    except ValueError as exc:
        raise AccountError(str(exc)) from None
    if sum(1 for row in gateway["model_list"] if row.get("model_name") == "auto") != 1:
        raise AccountError("Auto configuration must occur exactly once")
    client_profiles = _build_client_profiles(
        template_client, report, grants, lead_alias, gateway_provider
    )
    return {
        "gateway": gateway,
        "clients": client_profiles,
        "grants": {
            ident: {
                "role": grants[ident]["role"], "host": grants[ident]["host"],
                "gateway_key_ref": grants[ident]["gateway_key_ref"],
                "models": grants[ident]["grant"],
            }
            for ident in sorted(grants)
        },
        "auto": {
            "configured": True, "model": f"{gateway_provider}/auto",
            "targets": sorted(worker_targets), "routing": routing is not None,
        },
    }


def _assert_redacted(result, secret_values):
    text = json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False)
    for value in secret_values:
        if isinstance(value, str) and len(value) >= 6 and value in text:
            raise AccountError("diagnostic redaction failure")


def prepare(plan, catalog, home=None, *, resolver=None, now=None, environ=None):
    """Discover eligible routes and produce scoped configs and redacted diagnostics."""
    if not isinstance(catalog, dict):
        raise AccountError("catalog must be a JSON object")
    _check_keys(
        catalog, ("schema_version", "accounts", "routes"),
        ("clients", "secrets", "subscription_only"), "catalog",
    )
    if type(catalog["schema_version"]) is not int or catalog["schema_version"] != SCHEMA_VERSION:
        raise AccountError("catalog requires schema_version 1")
    subscription_only = catalog.get("subscription_only", False)
    if type(subscription_only) is not bool:
        raise AccountError("catalog subscription_only must be a boolean")
    report = _preview(plan, home)
    accounts = _normalize_accounts(catalog["accounts"], report)
    routes, plan_providers = _normalize_routes(catalog["routes"], report, accounts)
    clients, backend, admin_ref = _normalize_clients(
        catalog.get("clients"), report, accounts, routes, plan_providers, catalog
    )
    now_dt = instant(now, "now") if isinstance(now, str) else (
        (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    )
    if resolver is None:
        if backend == "infisical":
            raise AccountError("Infisical backend requires an injected resolver transport")
        resolver = NativeResolver(environ=environ)
    elif backend == "infisical" and not isinstance(resolver, InfisicalResolver):
        raise AccountError("Infisical backend requires an injected resolver transport")
    book = AllowanceBook(list(accounts.values()), now=now_dt)
    entries, resolved, resolved_refs = _resolve_routes(
        routes, accounts, book, resolver, now_dt,
        report["topology"]["local_host"], report["topology"]["gateway_host"],
    )
    blocked_retries = _filter_retries(entries, routes, accounts, subscription_only)
    available = [alias for alias in entries if entries[alias]["status"] == "available"]
    generated = _generate_configs(
        report, routes, entries, resolved, resolved_refs, accounts, clients,
        subscription_only,
    )
    allowances = {}
    for account_id in sorted(accounts):
        value = book.balance(account_id, now_dt)
        allowances[account_id] = value if value is not None else {"configured": False}
    diagnostics = {
        "unavailable": [
            {"alias": alias, "reasons": entries[alias]["reasons"]}
            for alias in sorted(entries) if entries[alias]["status"] != "available"
        ],
        "blocked_retries": blocked_retries,
        "redaction": "secret values omitted; reference names only",
        "resolver": "infisical" if isinstance(resolver, InfisicalResolver) else "native",
    }
    result = {
        "schema_version": SCHEMA_VERSION,
        "mode": "plan",
        "plan_digest": report["plan_digest"],
        "profile": report["profile"],
        "gateway_host": report["topology"]["gateway_host"],
        "local_host": report["topology"]["local_host"],
        "status": "ready" if available else "unavailable",
        "auto": generated["auto"],
        "routes": [entries[alias] for alias in sorted(entries)],
        "grants": generated["grants"],
        "clients": generated["clients"],
        "allowances": allowances,
        "blocked_retries": blocked_retries,
        "diagnostics": diagnostics,
        "gateway": generated["gateway"],
        "notes": [NOTE],
    }
    _assert_redacted(result, [secret.value for secret in resolved.values()])
    return result


def _system_keychain_lookup(service):
    """Read a login Keychain item; callers opt in before using this boundary."""
    return KeychainReader().read(service)


def load_document(source, label, stdin=None):
    try:
        value = install_plan.load_plan(source, stdin=stdin)
    except install_plan.PlanError:
        raise AccountError(f"{label} must be a safe readable JSON object") from None
    if not isinstance(value, dict):
        raise AccountError(f"{label} must be a JSON object")
    return value


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan", "--input", dest="plan", required=True,
        help="Placement plan JSON path, or - for stdin",
    )
    parser.add_argument("--catalog", required=True, help="Account catalog JSON path")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--at", help="Evaluation timestamp with a UTC offset")
    parser.add_argument(
        "--opt-in-keychain", action="store_true",
        help="Allow keychain: references to read the login Keychain (off by default)",
    )
    parser.add_argument(
        "--keychain-account",
        help="Login Keychain account for --opt-in-keychain (defaults to the current account)",
    )
    parser.add_argument(
        "--keychain-path",
        help="Login Keychain path for --opt-in-keychain",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if (args.keychain_account is not None or args.keychain_path is not None) and not (
            args.opt_in_keychain
        ):
            raise AccountError(
                "--keychain-account and --keychain-path require --opt-in-keychain"
            )
        keychain = None
        if args.opt_in_keychain:
            keychain = KeychainReader(
                account=args.keychain_account, keychain_path=args.keychain_path,
            )
        plan = load_document(args.plan, "plan")
        catalog = load_document(args.catalog, "catalog")
        result = prepare(
            plan, catalog, args.home, now=args.at,
            resolver=NativeResolver(environ=os.environ, keychain=keychain),
        )
    except (AccountError, OSError, ValueError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    sys.exit(main())
