"""Reconcile saved account usage snapshots without contacting providers."""
import argparse
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

IDENTITY = ('pool', 'scope', 'unit', 'period_start', 'period_end')
ACCOUNT = ('limit', 'used', 'held')
LOCAL = ('attributed_used', 'unreflected_held')
TIMESTAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:[0-5]\d)', re.ASCII)


def instant(value, field):
    if isinstance(value, str) and TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise ValueError(f'{field} must be a timestamp with a UTC offset')


def stamp(value):
    return value.isoformat().replace('+00:00', 'Z')


def check_keys(value, required, optional=()):
    if not isinstance(value, dict) or set(required) - value.keys() or value.keys() - set(required + optional):
        raise ValueError(f'Expected object with required fields {required} and optional fields {optional}')


def count(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f'{field} must be a nonnegative integer')
    return value


def amounts(snapshot, section, fields):
    values = snapshot.get(section)
    if values is None:
        return (None,) * len(fields)
    check_keys(values, (), fields)
    return tuple(None if values.get(key) is None else count(values[key], f'{section}.{key}') for key in fields)


def too_old(cutoff, as_of, max_age):
    age = as_of - cutoff
    return (age.days * 86400 + age.seconds, age.microseconds) > (max_age, 0)


def reconcile_meter(identity, snapshots, as_of, max_age):
    pool, scope, unit, start, end = identity
    cutoff = max(snapshots, default=None)
    issues = []
    row = dict(pool=pool, scope=scope, unit=unit, period_start=stamp(start), period_end=stamp(end),
               cutoff=stamp(cutoff) if cutoff is not None else None,
               account_limit=None, account_used=None, account_held=None, attributed_used=None,
               external_used=None, unreflected_local_held=None, account_remaining=None,
               available_after_local_holds=None, issues=issues)
    if not start <= as_of < end:
        issues.append('inactive_period')
    elif cutoff is None:
        issues.append('no_snapshot')
    elif too_old(cutoff, as_of, max_age):
        issues.append('stale_snapshot')
    elif len(snapshots[cutoff]) != 1:
        issues.append('conflicting_snapshots')
    if issues:
        return row

    ((limit, used, held, attributed, local_held),) = snapshots[cutoff]
    row.update(account_limit=limit, account_used=used, account_held=held,
               attributed_used=attributed, unreflected_local_held=local_held)
    if None in (limit, used, held):
        issues.append('account_incomplete')
    else:
        row['account_remaining'] = max(0, limit - used - held)
        if local_held is not None:
            row['available_after_local_holds'] = max(0, row['account_remaining'] - local_held)
    if attributed is None or used is None:
        issues.append('attribution_incomplete')
    elif attributed > used:
        row['attributed_used'] = None
        issues.append('attribution_exceeds_account_usage')
    else:
        row['external_used'] = used - attributed
    if local_held is None:
        issues.append('local_holds_unknown')
    return row


def report(data):
    check_keys(data, ('as_of', 'max_age_seconds', 'snapshots'))
    as_of = instant(data['as_of'], 'as_of')
    max_age = count(data['max_age_seconds'], 'max_age_seconds')
    if not isinstance(data['snapshots'], list):
        raise ValueError('snapshots must be an array')
    meters = defaultdict(lambda: defaultdict(set))
    periods = defaultdict(set)
    for snapshot in data['snapshots']:
        check_keys(snapshot, IDENTITY + ('cutoff', 'observed_at'), ('account', 'local'))
        names = tuple(snapshot[key] for key in IDENTITY[:3])
        if any(not isinstance(name, str) or not name.strip() for name in names):
            raise ValueError('pool, scope and unit must be nonempty strings')
        start, end = (instant(snapshot[key], key) for key in IDENTITY[3:])
        cutoff = instant(snapshot['cutoff'], 'cutoff')
        observed = instant(snapshot['observed_at'], 'observed_at')
        if not (start <= cutoff < end and cutoff <= observed):
            raise ValueError('Expected period_start <= cutoff < period_end and cutoff <= observed_at')
        values = amounts(snapshot, 'account', ACCOUNT) + amounts(snapshot, 'local', LOCAL)
        periods[names].add((start, end))
        snapshots = meters[names + (start, end)]
        if observed <= as_of:
            snapshots[cutoff].add(values)

    for intervals in periods.values():
        ordered = sorted(intervals)
        if any(end > next_start for (_, end), (next_start, _) in zip(ordered, ordered[1:])):
            raise ValueError('Periods for one pool, scope and unit must not overlap')
    return {'as_of': stamp(as_of), 'max_age_seconds': max_age,
            'meters': [reconcile_meter(key, snapshots, as_of, max_age) for key, snapshots in sorted(meters.items())]}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='Saved snapshot JSON')
    parser.add_argument('--output', type=Path, required=True, help='New report JSON file')
    args = parser.parse_args()
    try:
        result = report(json.loads(args.input.read_text(encoding='utf-8'), object_pairs_hook=unique_object))
        with args.output.open('x', encoding='utf-8') as f:
            json.dump(result, f, indent=2, allow_nan=False)
            f.write('\n')
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
