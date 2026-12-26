"""Read Codex subscription quota via the local app-server, without submitting a prompt."""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, localcontext
import hashlib
import json
import os
import re
import selectors
import subprocess
import time

if __package__:
    from .account_usage import stamp, unique_object
else:
    from account_usage import stamp, unique_object


SOURCE = 'codex app-server account/rateLimits/read'
UNIT = 'basis_point'
LIMIT = 10_000
MAX_LINE = 1024 * 1024


class QuotaError(ValueError):
    pass


def _window(value, requested_at, observed_at):
    if not isinstance(value, dict):
        raise QuotaError('Invalid Codex quota window')
    percent = value.get('usedPercent')
    minutes = value.get('windowDurationMins')
    reset = value.get('resetsAt')
    if type(percent) in (int, float):
        percent = Decimal(str(percent))
    if (not isinstance(percent, Decimal) or not percent.is_finite() or not 0 <= percent <= 100
            or type(minutes) is not int or minutes <= 0 or type(reset) is not int):
        raise QuotaError('Invalid Codex quota window fields')
    try:
        end = datetime.fromtimestamp(reset, timezone.utc)
        start = end - timedelta(minutes=minutes)
    except (OSError, OverflowError, ValueError):
        raise QuotaError('Invalid Codex quota window timestamps') from None
    if not start <= requested_at <= observed_at < end:
        raise QuotaError('Codex quota window does not cover the read')
    # Round fractional usage up, never overstating the displayed percentage left.
    if 0 < percent < Decimal('0.01'):
        used = 1
    else:
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(percent.as_tuple().digits))
            used = int((percent * 100).to_integral_value(rounding=ROUND_CEILING))
    return start, end, used


def _check_pool(pool_alias):
    if not isinstance(pool_alias, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', pool_alias):
        raise QuotaError('Pool must be a local alias of 1-64 letters, digits, underscores or hyphens')


def normalize(result, pool_alias, requested_at, observed_at):
    """Return independent meter observations, never raw app-server identifiers."""
    _check_pool(pool_alias)
    if not isinstance(result, dict):
        raise QuotaError('Invalid Codex quota result')
    limits = result.get('rateLimitsByLimitId')
    if limits is not None and not isinstance(limits, dict):
        raise QuotaError('Invalid Codex quota meter map')
    if not limits:
        legacy = result.get('rateLimits')
        if not isinstance(legacy, dict):
            raise QuotaError('Codex returned no quota windows')
        limit_id = legacy.get('limitId')
        if limit_id is None:
            limit_id = 'codex'
        if not isinstance(limit_id, str):
            raise QuotaError('Invalid Codex quota meter identifier')
        limits = {limit_id: legacy}

    meters = []
    for limit_id, bucket in limits.items():
        if not isinstance(limit_id, str) or not limit_id.strip() or not isinstance(bucket, dict):
            raise QuotaError('Invalid Codex quota meter')
        try:
            alias = hashlib.sha256(limit_id.encode('utf-8')).hexdigest()
        except UnicodeError:
            raise QuotaError('Invalid Codex quota meter identifier') from None
        for slot in ('primary', 'secondary'):
            value = bucket.get(slot)
            if value is None:
                continue
            start, end, used = _window(value, requested_at, observed_at)
            meters.append(dict(pool=f'codex-subscription:{pool_alias}', scope=f'{alias}:{slot}', unit=UNIT,
                               start=start, end=end, cutoff=requested_at, observed_at=observed_at, used=used))
    if not meters:
        raise QuotaError('Codex returned no quota windows')
    return sorted(meters, key=lambda meter: meter['scope'])


def _identity(meter):
    return {key: meter[key] for key in ('pool', 'scope', 'unit')}


def account_usage_input(meters, as_of, max_age_seconds):
    """Build strict account_usage input; the read does not report holds or attribution."""
    return dict(as_of=stamp(as_of), max_age_seconds=max_age_seconds, snapshots=[
        dict(_identity(meter), period_start=stamp(meter['start']), period_end=stamp(meter['end']),
             cutoff=stamp(meter['cutoff']), observed_at=stamp(meter['observed_at']),
             account=dict(limit=LIMIT, used=meter['used'], held=None))
        for meter in meters
    ])


def allowance_input(meters):
    """Map readings to reconcile kwargs without choosing ledger accounts or granting admission."""
    return dict(meters=[dict(_identity(meter), reconcile=dict(
        period_start=meter['start'].timestamp(), reset_at=meter['end'].timestamp(),
        cutoff=meter['cutoff'].timestamp(), observed_at=meter['observed_at'].timestamp(),
        source=SOURCE, limit_units=LIMIT, used=meter['used'], held=None, remaining_kind='unknown'))
        for meter in meters])


class _Stdio:
    def __init__(self, process, selector, deadline):
        self.process = process
        self.selector = selector
        self.deadline = deadline
        self.buffer = bytearray()
        selector.register(process.stdout, selectors.EVENT_READ)

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode('utf-8') + b'\n')
        self.process.stdin.flush()

    def _line(self):
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise QuotaError('Codex app-server timed out')
            end = self.buffer.find(b'\n')
            if end != -1:
                line = bytes(self.buffer[:end])
                del self.buffer[:end + 1]
                return line
            if len(self.buffer) >= MAX_LINE:
                raise QuotaError('Codex app-server response exceeded the size limit')
            if not self.selector.select(remaining):
                raise QuotaError('Codex app-server timed out')
            chunk = os.read(self.process.stdout.fileno(), min(65536, MAX_LINE - len(self.buffer)))
            if not chunk:
                raise QuotaError('Codex app-server closed stdout before replying')
            self.buffer.extend(chunk)

    def result(self, request_id, method):
        while True:
            try:
                message = json.loads(self._line(), parse_float=Decimal, parse_constant=Decimal,
                                     object_pairs_hook=unique_object)
            except QuotaError:
                raise
            except (ValueError, ArithmeticError, RecursionError):
                raise QuotaError('Invalid JSON from Codex app-server') from None
            if not isinstance(message, dict):
                raise QuotaError('Invalid response from Codex app-server')
            if 'id' not in message and isinstance(message.get('method'), str):
                continue  # Unsolicited notifications never supply quota evidence.
            if type(message.get('id')) is not int or message['id'] != request_id or 'method' in message:
                raise QuotaError('Unexpected response from Codex app-server')
            if 'error' in message:
                raise QuotaError(f'Codex app-server rejected {method}')
            if not isinstance(message.get('result'), dict):
                raise QuotaError(f'Invalid Codex app-server result for {method}')
            return message['result']


def collect(pool_alias, *, codex='codex', timeout=10):
    """Read one quota result; no log-in, account details, or inference requests are sent."""
    _check_pool(pool_alias)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise QuotaError('Timeout must be an integer from 1 to 300 seconds')
    try:
        with subprocess.Popen([codex, 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    rpc = _Stdio(process, selector, time.monotonic() + timeout)
                    rpc.send(dict(id=1, method='initialize', params=dict(
                        clientInfo=dict(name='codex_quota', version='1.0'))))
                    rpc.result(1, 'initialize')
                    rpc.send(dict(method='initialized'))
                    requested_at = datetime.now(timezone.utc)
                    rpc.send(dict(id=2, method='account/rateLimits/read'))
                    result = rpc.result(2, 'account/rateLimits/read')
                    observed_at = datetime.now(timezone.utc)
            finally:
                try:
                    process.stdin.close()
                finally:
                    try:
                        process.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        process.kill()
    except OSError:
        raise QuotaError('Could not start or communicate with local Codex app-server') from None
    # This API has no provider data timestamp. The start of the poll is only a
    # cutoff proxy for display, not proof that provider data is fresh.
    return normalize(result, pool_alias, requested_at, observed_at), observed_at


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Uses the existing Codex session. Output is display evidence only: the API does not '
        'supply a data timestamp, provider holds, or local attribution. No ledger is written.'))
    parser.add_argument('--pool', required=True, help='Stable, non-sensitive local alias for the shared subscription')
    parser.add_argument('--codex', default='codex', help='Local Codex executable (default: codex on PATH)')
    parser.add_argument('--timeout', type=int, default=10, help='App-server exchange timeout in seconds')
    parser.add_argument('--max-age-seconds', type=int, default=300, help='Cutoff age bound in account-usage output')
    parser.add_argument('--format', choices=('account-usage', 'allowance'), default='account-usage',
                        help='Print account_usage input or non-admitting allowance evidence to stdout')
    args = parser.parse_args()
    if args.max_age_seconds < 0:
        parser.error('--max-age-seconds must be nonnegative')
    try:
        meters, observed_at = collect(args.pool, codex=args.codex, timeout=args.timeout)
        data = (allowance_input(meters) if args.format == 'allowance' else
                account_usage_input(meters, observed_at, args.max_age_seconds))
    except QuotaError as exc:
        parser.error(str(exc))
    print(json.dumps(data, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
