"""Durable account allowance reservations; each account is one meter in one unit."""
from contextlib import closing, contextmanager
import json
import math
import sqlite3
import time
import uuid


NONPAID = {'free', 'included', 'unlimited'}
BOUNDED = {'included', 'metered'}
TERMS = NONPAID | BOUNDED


class AllowanceDenied(Exception):
    pass


class AllowanceLedger:
    def __init__(self, path):
        self.path = str(path)
        with self._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS accounts (
                account TEXT PRIMARY KEY, terms TEXT NOT NULL, limit_units INTEGER,
                used INTEGER NOT NULL, reset_at REAL, generation INTEGER NOT NULL,
                source TEXT NOT NULL, observed_at REAL NOT NULL, remaining_kind TEXT NOT NULL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS reservations (
                id TEXT PRIMARY KEY, account TEXT NOT NULL, generation INTEGER NOT NULL,
                amount INTEGER NOT NULL, state TEXT NOT NULL
            )''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(reservations)')}
            for name, spec in (('attempt', 'TEXT'), ('actual', 'INTEGER'), ('admitted_at', 'REAL'),
                               ('reflected', 'INTEGER NOT NULL DEFAULT 0')):
                if name not in columns:
                    db.execute(f'ALTER TABLE reservations ADD COLUMN {name} {spec}')
            db.execute('CREATE INDEX IF NOT EXISTS reservation_meter ON reservations(account, reflected)')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS reservation_attempt ON reservations(attempt, account)')
            db.execute('CREATE TABLE IF NOT EXISTS snapshots (account TEXT PRIMARY KEY, '
                       'period_start REAL NOT NULL, cutoff REAL NOT NULL, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS invalidations (account TEXT PRIMARY KEY, cutoff REAL NOT NULL)')

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _write(self):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _units(value):
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ValueError('units must be a nonnegative SQLite integer')
        return value

    @staticmethod
    def _time(value):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError('time must be finite')
        return value

    @staticmethod
    def _name(value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError('expected a nonempty identifier')
        return value

    @staticmethod
    def _evidence(source, remaining_kind):
        AllowanceLedger._name(source)
        if remaining_kind not in {'observed', 'estimated', 'unknown'}:
            raise ValueError('invalid remaining evidence')

    def configure(self, account, terms, *, limit_units=None, used=0, reset_at=None,
                  source, observed_at, remaining_kind):
        """Legacy/manual replacement with an account-wide total; requires no holds."""
        self._name(account)
        if terms not in TERMS | {'unknown'}:
            raise ValueError('invalid terms')
        self._units(used)
        if terms in BOUNDED:
            self._units(limit_units)
            if used > limit_units:
                raise ValueError('usage exceeds limit')
        elif limit_units is not None:
            raise ValueError('limit only applies to included or metered terms')
        self._evidence(source, remaining_kind)
        self._time(observed_at)
        if reset_at is not None:
            self._time(reset_at)
        with self._write() as db:
            old = db.execute('SELECT * FROM accounts WHERE account=?', (account,)).fetchone()
            if db.execute('SELECT 1 FROM snapshots WHERE account=?', (account,)).fetchone():
                raise ValueError('refresh a snapshot-managed account with reconcile')
            if db.execute("SELECT 1 FROM reservations WHERE account=? AND state='held'", (account,)).fetchone():
                raise ValueError('cannot reconfigure an account with outstanding reservations')
            if old and old['terms'] in BOUNDED and observed_at <= old['observed_at']:
                raise ValueError('pool observation must be newer than the previous observation')
            generation = old['generation'] + 1 if old else 0
            db.execute('INSERT OR REPLACE INTO accounts VALUES (?,?,?,?,?,?,?,?,?)',
                       (account, terms, limit_units, used, reset_at, generation, source, observed_at, remaining_kind))
            db.execute('UPDATE reservations SET reflected=1 WHERE account=?', (account,))

    @staticmethod
    def _meter(db, account, now, expected, max_age, *, observed=False, multi=False):
        row = db.execute('''SELECT a.*, s.cutoff, i.cutoff AS invalidated
                            FROM accounts a LEFT JOIN snapshots s USING(account)
                            LEFT JOIN invalidations i USING(account) WHERE a.account=?''', (account,)).fetchone()
        if row is None or row['terms'] not in expected:
            raise AllowanceDenied('missing meter or unexpected terms')
        snapshot_managed = row['cutoff'] is not None
        if row['terms'] in BOUNDED and snapshot_managed != multi:
            raise AllowanceDenied('bounded meter requires its configured admission mode')
        cutoff = row['cutoff'] if snapshot_managed else row['observed_at']
        if (row['remaining_kind'] == 'unknown' or (observed and row['remaining_kind'] != 'observed')
                or (row['terms'] in BOUNDED and row['limit_units'] is None)):
            raise AllowanceDenied('allowance requires complete observed balance evidence')
        if row['invalidated'] is not None and cutoff <= row['invalidated']:
            raise AllowanceDenied('allowance requires a newer balance after quota denial or conflicting evidence')
        if (now < cutoff or now < row['observed_at']
                or (max_age is not None and not now - cutoff <= max_age)
                or (row['reset_at'] is not None and now >= row['reset_at'])):
            raise AllowanceDenied('allowance requires fresh evidence')
        return row

    @staticmethod
    def _fits(row, amount):
        return row['terms'] not in BOUNDED or 0 < amount <= row['limit_units'] - row['used']

    def _hold(self, db, row, amount, now, attempt=None):
        ident = uuid.uuid4().hex
        db.execute('UPDATE accounts SET used=? WHERE account=?',
                   (self._units(row['used'] + amount), row['account']))
        db.execute('''INSERT INTO reservations (id,account,generation,amount,state,attempt,admitted_at)
                      VALUES (?,?,?,?,?,?,?)''',
                   (ident, row['account'], row['generation'], amount, 'held', attempt, now))
        return ident

    def reserve(self, account, amount, *, now=None, expected_terms=None, max_age=None):
        self._units(amount)
        with self._write() as db:
            now = self._time(time.time() if now is None else now)
            expected = TERMS if expected_terms is None else {expected_terms} & TERMS
            row = self._meter(db, account, now, expected, max_age)
            if not self._fits(row, amount):
                raise AllowanceDenied('allowance exhausted or unbounded request')
            return self._hold(db, row, amount, now)

    def reserve_after_included(self, account, amount, included, *, now=None, max_age=None):
        """Legacy single-meter paid fallback; peers are (account, bound[, max_age])."""
        self._units(amount)
        included = tuple(included)
        if not included or amount == 0:
            raise AllowanceDenied('paid admission requires included peers and a positive bound')
        with self._write() as db:
            now = self._time(time.time() if now is None else now)
            for item in included:
                name, required = item[:2]
                peer_age = item[2] if len(item) == 3 and item[2] is not None else max_age
                if not self._units(required):
                    raise AllowanceDenied('included admission requires a positive bound')
                row = self._meter(db, name, now, NONPAID, peer_age, observed=True)
                if self._fits(row, required):
                    raise AllowanceDenied('eligible included allowance remains')
            row = self._meter(db, account, now, {'metered'}, max_age, observed=True)
            if not self._fits(row, amount):
                raise AllowanceDenied('paid allowance unavailable')
            return self._hold(db, row, amount, now)

    def _read_meters(self, db, meters, now, allowed):
        if not meters:
            raise AllowanceDenied('an attempt must specify every applicable meter')
        rows = []
        for account, (amount, terms, max_age) in meters.items():
            self._name(account)
            if not self._units(amount) or terms not in allowed or self._time(max_age) <= 0:
                raise AllowanceDenied('invalid meter bound, terms or freshness')
            row = self._meter(db, account, now, {terms}, max_age, observed=True, multi=True)
            rows.append((row, amount))
        return rows

    def reserve_many(self, meters, *, attempt_id, included=None, now=None):
        """Grant a new attempt once, holding all its meters or none of them."""
        self._name(attempt_id)
        with self._write() as db:
            now = self._time(time.time() if now is None else now)
            if db.execute('SELECT 1 FROM reservations WHERE attempt=? OR id=?',
                          (attempt_id, attempt_id)).fetchone():
                raise AllowanceDenied('attempt already admitted')
            rows = self._read_meters(db, meters, now, TERMS)
            paid = any(row['terms'] == 'metered' for row, _ in rows)
            if paid:
                peers = tuple(included) if included is not None else ()
                if not peers:
                    raise AllowanceDenied('paid admission requires eligible included peers')
                for peer in peers:
                    route = self._read_meters(db, peer, now, NONPAID)
                    if all(self._fits(row, amount) for row, amount in route):
                        raise AllowanceDenied('eligible included allowance remains')
            if not all(self._fits(row, amount) for row, amount in rows):
                raise AllowanceDenied('allowance exhausted')
            for row, amount in rows:
                self._hold(db, row, amount, now, attempt_id)
            return attempt_id

    def _record_actual(self, db, row, actual):
        self._units(actual)
        if row['state'] == 'settled':
            if row['actual'] != actual:
                raise ValueError('conflicting settlement or legacy charge without recorded actual')
            return
        db.execute("UPDATE reservations SET state='settled', actual=? WHERE id=?", (actual, row['id']))

    def _settle_item(self, db, row, actual):
        self._record_actual(db, row, actual)
        if row['state'] == 'held':
            account = row['account']
            used = db.execute('SELECT used FROM accounts WHERE account=?', (account,)).fetchone()['used']
            db.execute('UPDATE accounts SET used=? WHERE account=?',
                       (self._units(used - row['amount'] + actual), account))

    def settle(self, reservation, actual):
        with self._write() as db:
            row = db.execute('SELECT * FROM reservations WHERE id=? AND attempt IS NULL', (reservation,)).fetchone()
            if row is None:
                raise ValueError('unknown reservation')
            self._settle_item(db, row, actual)

    def cancel(self, reservation, *, incurred=0):
        """Reconcile cancellation with a verified incurred charge (possibly zero)."""
        self.settle(reservation, incurred)

    def settle_many(self, attempt_id, actuals):
        """Settle all meter items atomically; an identical replay is a no-op."""
        with self._write() as db:
            rows = db.execute('SELECT * FROM reservations WHERE attempt=?', (attempt_id,)).fetchall()
            if not rows or actuals.keys() != {row['account'] for row in rows}:
                raise ValueError('actuals must cover exactly the attempt meters')
            for row in rows:
                self._settle_item(db, row, actuals[row['account']])

    @staticmethod
    def _invalidate(db, account, at):
        db.execute('INSERT INTO invalidations VALUES (?,?) ON CONFLICT(account) '
                   'DO UPDATE SET cutoff=max(cutoff, excluded.cutoff)', (account, at))

    def invalidate(self, accounts, *, at=None):
        """Block affected meters after a quota denial until a newer cutoff arrives."""
        if isinstance(accounts, str):
            raise ValueError('expected an iterable of affected meter IDs')
        accounts = tuple(accounts)
        if not accounts:
            raise ValueError('expected affected meters')
        with self._write() as db:
            at = self._time(time.time() if at is None else at)
            for account in accounts:
                self._name(account)
                self._invalidate(db, account, at)

    def reconcile(self, account, *, period_start, reset_at, cutoff, observed_at, source,
                  limit_units, used, held, remaining_kind, covered=None, prior=None, now=None):
        """Apply an account-wide snapshot and explicit local charge acknowledgments."""
        self._name(account)
        self._evidence(source, remaining_kind)
        for stamp in (period_start, reset_at, cutoff, observed_at):
            self._time(stamp)
        if not period_start <= cutoff < reset_at or cutoff > observed_at:
            raise ValueError('invalid snapshot window or observation time')
        for value in (limit_units, used, held):
            if value is not None:
                self._units(value)
        if None in (limit_units, used, held):
            remaining_kind = 'unknown'
        covered, prior = dict(covered or {}), dict(prior or {})
        if covered.keys() & prior.keys() or ((covered or prior) and remaining_kind != 'observed'):
            raise ValueError('charge acknowledgments require unambiguous observed evidence')
        for ident, actual in (*covered.items(), *prior.items()):
            self._name(ident)
            self._units(actual)
        if covered and sum(covered.values()) > used:
            raise ValueError('covered charges exceed observed usage')
        # Receipt time does not change snapshot identity, ordering or freshness.
        payload = json.dumps([float(period_start), float(reset_at), source, limit_units,
                              used, held, remaining_kind, covered, prior], sort_keys=True)
        with self._write() as db:
            now = self._time(time.time() if now is None else now)
            if observed_at > now:
                raise ValueError('future observation')
            row = db.execute('SELECT * FROM accounts WHERE account=?', (account,)).fetchone()
            if row is None or row['terms'] not in BOUNDED:
                raise ValueError('snapshot requires a configured bounded meter')
            old = db.execute('SELECT * FROM snapshots WHERE account=?', (account,)).fetchone()
            if cutoff < (old['cutoff'] if old else row['observed_at']):
                return False
            if old and cutoff == old['cutoff']:
                if payload != old['payload']:
                    self._invalidate(db, account, cutoff)
                return False
            old_end = row['reset_at']
            new_period = old_end is not None and period_start >= old_end
            if not new_period and ((old_end is not None and reset_at != old_end)
                                   or (old is not None and period_start != old['period_start'])):
                raise ValueError('snapshot windows overlap or disagree')
            generation = row['generation'] + int(new_period)
            for ident, actual in (*covered.items(), *prior.items()):
                item = db.execute('''SELECT * FROM reservations WHERE account=?
                    AND (attempt=? OR (attempt IS NULL AND id=?))''', (account, ident, ident)).fetchone()
                if (item is None or (item['admitted_at'] is not None and item['admitted_at'] > cutoff)
                        or (ident in prior and item['generation'] >= generation)):
                    raise ValueError('charge does not belong to the snapshot or a verified prior window')
                self._record_actual(db, item, actual)
                db.execute('UPDATE reservations SET reflected=1 WHERE id=?', (item['id'],))
            # A reset does not prove where an unresolved charge will post.
            pending = 0
            for item in db.execute('SELECT state, actual, amount, generation FROM reservations '
                                   'WHERE account=? AND reflected=0', (account,)):
                if item['state'] == 'held':
                    pending += item['amount']
                elif item['actual'] is not None:
                    pending += item['actual']
                elif item['generation'] == row['generation']:
                    raise ValueError('refresh legacy charges with configure before snapshot cutover')
            db.execute('INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?)',
                       (account, period_start, cutoff, payload))
            db.execute('''UPDATE accounts SET limit_units=?, used=?, reset_at=?, generation=?,
                          source=?, observed_at=?, remaining_kind=? WHERE account=?''',
                       (limit_units, self._units((used or 0) + (held or 0) + pending), reset_at,
                        generation, source, observed_at, remaining_kind, account))
            return True

    def status(self, account):
        with closing(self._connect()) as db:
            row = db.execute('SELECT terms, limit_units, used, reset_at, generation, source, '
                             'observed_at, remaining_kind FROM accounts WHERE account=?', (account,)).fetchone()
        return dict(row) if row is not None else None
