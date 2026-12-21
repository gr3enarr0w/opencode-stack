"""Durable account allowance reservations; quantities are integer provider units.

Callers must supply a conservative upper bound and settle with actual usage. A
reservation remains charged until settled or cancelled, including after crashes.
"""
import math
import sqlite3
import time
import uuid


class AllowanceDenied(Exception):
    pass


class AllowanceLedger:
    def __init__(self, path):
        self.path = str(path)
        with self._connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS accounts (
                    account TEXT PRIMARY KEY, terms TEXT NOT NULL, limit_units INTEGER,
                    used INTEGER NOT NULL, reset_at REAL, generation INTEGER NOT NULL,
                    source TEXT NOT NULL, observed_at REAL NOT NULL, remaining_kind TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, generation INTEGER NOT NULL,
                    amount INTEGER NOT NULL, state TEXT NOT NULL
                );
            ''')

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    @staticmethod
    def _units(value):
        if type(value) is not int or value < 0:
            raise ValueError('units must be a nonnegative integer')
        return value

    def configure(self, account, terms, *, limit_units=None, used=0, reset_at=None,
                  source, observed_at, remaining_kind):
        """Replace usage with an account-wide total, including settled local usage.

        Refresh bounded pools with a newer observation after reconciling all holds.
        """
        if not isinstance(account, str) or not account or terms not in {'free', 'included', 'unlimited', 'metered', 'unknown'}:
            raise ValueError('invalid account or terms')
        self._units(used)
        if terms in {'included', 'metered'}:
            self._units(limit_units)
            if used > limit_units:
                raise ValueError('usage exceeds limit')
        elif limit_units is not None:
            raise ValueError('limit only applies to included or metered terms')
        if not isinstance(source, str) or not source or remaining_kind not in {'observed', 'estimated', 'unknown'}:
            raise ValueError('invalid evidence')
        if (not isinstance(observed_at, (int, float)) or isinstance(observed_at, bool)
                or not math.isfinite(observed_at)):
            raise ValueError('invalid observation time')
        if reset_at is not None and (not isinstance(reset_at, (int, float))
                                     or isinstance(reset_at, bool) or not math.isfinite(reset_at)):
            raise ValueError('invalid reset time')
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT generation, terms, observed_at FROM accounts WHERE account=?', (account,)).fetchone()
            if old and db.execute("SELECT 1 FROM reservations WHERE account=? AND state='held'", (account,)).fetchone():
                raise ValueError('cannot reconfigure an account with outstanding reservations')
            if old and old[1] in {'included', 'metered'} and observed_at <= old[2]:
                raise ValueError('pool observation must be newer than the previous observation')
            generation = old[0] + 1 if old else 0
            db.execute('INSERT OR REPLACE INTO accounts VALUES (?,?,?,?,?,?,?,?,?)',
                       (account, terms, limit_units, used, reset_at, generation, source, observed_at, remaining_kind))

    def reserve(self, account, amount, *, now=None, expected_terms=None, max_age=None):
        self._units(amount)
        now = time.time() if now is None else now
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT terms, limit_units, used, reset_at, generation, remaining_kind, observed_at FROM accounts WHERE account=?', (account,)).fetchone()
            if row is None:
                raise AllowanceDenied('unknown account')
            terms, limit, used, reset_at, generation, evidence, observed_at = row
            if expected_terms is not None and terms != expected_terms:
                raise AllowanceDenied('account terms do not match deployment')
            # A reset requires a fresh observation or explicit configuration. Never
            # assume a provider reset succeeded or release outstanding holds.
            if (terms == 'unknown' or evidence == 'unknown' or (reset_at is not None and now >= reset_at)
                    or (max_age is not None and not 0 <= now - observed_at <= max_age)):
                raise AllowanceDenied('allowance requires fresh evidence')
            if terms in {'included', 'metered'} and (amount == 0 or used + amount > limit):
                raise AllowanceDenied('allowance exhausted or unbounded request')
            reservation = uuid.uuid4().hex
            db.execute('UPDATE accounts SET used=used+? WHERE account=?', (amount, account))
            db.execute('INSERT INTO reservations VALUES (?,?,?,?,?)', (reservation, account, generation, amount, 'held'))
            return reservation

    @staticmethod
    def _fresh(now, reset_at, observed_at, max_age):
        age = now - observed_at
        return (0 <= age and (max_age is None or age <= max_age)
                and (reset_at is None or now < reset_at))

    def reserve_after_included(self, account, amount, included, *, now=None, max_age=None):
        """Reserve paid units only if no eligible included hold fits.

        `included` contains (account, conservative attempt units) pairs from the
        authenticated scope, optionally with a per-peer maximum observation age.
        Without a peer-specific maximum, use `max_age` for that peer as well.
        """
        self._units(amount)
        included = tuple(included)
        if not included or amount == 0:
            raise AllowanceDenied('paid admission requires included peers and a positive bound')
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time() if now is None else now
            for item in included:
                name, required = item[:2]
                peer_age = item[2] if len(item) == 3 and item[2] is not None else max_age
                self._units(required)
                if required == 0:
                    raise AllowanceDenied('included admission requires a positive bound')
                row = db.execute('SELECT terms, limit_units, used, reset_at, remaining_kind, observed_at FROM accounts WHERE account=?', (name,)).fetchone()
                if (row is None or row[0] not in {'free', 'included', 'unlimited'}
                        or row[4] != 'observed' or not self._fresh(now, row[3], row[5], peer_age)):
                    raise AllowanceDenied('included allowance requires fresh observed evidence')
                if row[0] in {'free', 'unlimited'} or row[2] + required <= row[1]:
                    raise AllowanceDenied('eligible included allowance remains')
            row = db.execute('SELECT terms, limit_units, used, reset_at, generation, remaining_kind, observed_at FROM accounts WHERE account=?', (account,)).fetchone()
            if (row is None or row[0] != 'metered' or row[5] != 'observed'
                    or not self._fresh(now, row[3], row[6], max_age) or row[2] + amount > row[1]):
                raise AllowanceDenied('paid allowance unavailable')
            reservation = uuid.uuid4().hex
            db.execute('UPDATE accounts SET used=used+? WHERE account=?', (amount, account))
            db.execute('INSERT INTO reservations VALUES (?,?,?,?,?)', (reservation, account, row[4], amount, 'held'))
            return reservation

    def settle(self, reservation, actual):
        self._units(actual)
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT account, generation, amount FROM reservations WHERE id=? AND state='held'", (reservation,)).fetchone()
            if row is None:
                raise ValueError('reservation is not held')
            account, generation, amount = row
            # Record excess actual usage as debt; future reservations fail closed.
            db.execute('UPDATE accounts SET used=used+? WHERE account=? AND generation=?', (actual - amount, account, generation))
            db.execute("UPDATE reservations SET state='settled' WHERE id=?", (reservation,))

    def cancel(self, reservation, *, incurred=0):
        """Reconcile cancellation with a conservative charge for incurred usage."""
        self.settle(reservation, incurred)

    def status(self, account):
        with self._connect() as db:
            row = db.execute('SELECT terms, limit_units, used, reset_at, generation, source, observed_at, remaining_kind FROM accounts WHERE account=?', (account,)).fetchone()
        if row is None:
            return None
        return dict(zip(('terms', 'limit_units', 'used', 'reset_at', 'generation', 'source', 'observed_at', 'remaining_kind'), row))
