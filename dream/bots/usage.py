"""Private, cumulative run observations. No prompts, credentials, prices or quotas.

A run is one host dispatch. Its latest trusted TurnTiming snapshot replaces the
previous snapshot, so repeated result/timing events are idempotent. Retention is
an explicit rolling window; running rows are never pruned. This is recorder
coverage, not a count of every wire retry or a provider billing statement.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

from ..telemetry.turn import TOKEN_METRICS, empty_token_totals

MAX_RUNS = 10000
RECENT_LIMIT = 100
MAX_DATABASE_BYTES = 32 * 1024 * 1024
STATUSES = frozenset({'running', 'completed', 'stopped', 'failed', 'interrupted'})
APP_ID = 0x44525553


def _now():
    return datetime.now(timezone.utc).isoformat()


def _timestamp(value):
    if value is None:
        return _now()
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError('Usage timestamp must be an ISO8601 date with timezone.')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise ValueError('Usage timestamp must be an ISO8601 date with timezone.') from None


def _run_id(value):
    if not isinstance(value, str) or len(value) > 36:
        raise ValueError('Invalid usage run identifier.')
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError('Invalid usage run identifier.') from None


def _label(value, kind):
    pattern = r'[a-z0-9][a-z0-9-]{0,39}' if kind == 'bot' else r'[A-Za-z0-9][A-Za-z0-9._:-]{0,255}'
    if kind == 'model' and isinstance(value, str):
        value = value.replace('\\', '/').rsplit('/', 1)[-1]
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError('Invalid usage attribution label.')
    return value


def _count(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError('Usage counts must be bounded nonnegative integers.')
    return value


def _tokens(summary):
    if not isinstance(summary, dict) or 'tokens' not in summary:
        return None
    raw = summary['tokens']
    if not isinstance(raw, dict):
        raise ValueError('Invalid usage token snapshot.')
    result = empty_token_totals()
    requests = result['requests'] = _count(raw.get('requests'))
    for metric in TOKEN_METRICS:
        reported = result[metric + '_reported_requests'] = _count(raw.get(metric + '_reported_requests'))
        missing = result[metric + '_missing_requests'] = _count(raw.get(metric + '_missing_requests'))
        if reported + missing != requests:
            raise ValueError('Usage coverage does not match observed requests.')
        value = raw.get(metric + '_tokens')
        if reported:
            result[metric + '_tokens'] = _count(value)
        elif value is not None:
            raise ValueError('Unreported usage must remain unknown.')
        if metric in ('input', 'output'):
            partial = result[metric + '_partial_requests'] = _count(raw.get(metric + '_partial_requests', 0))
            if partial > reported:
                raise ValueError('Partial usage exceeds reported requests.')
    return result


def _unknown_tokens():
    return {key: None for key in empty_token_totals()}


def _merge(total, observed):
    for key, value in observed.items():
        if value is not None:
            total[key] = (total[key] or 0) + value


class UsageLedger:
    """Synchronous, short SQLite transactions; callers may use asyncio.to_thread.

    Construction creates only usage.sqlite3 in the supplied private Bots root.
    Existing damaged databases are refused, never erased or recreated. recover()
    is explicit and should run once before the host begins accepting dispatches.
    """

    def __init__(self, root):
        self.root = Path(root).absolute()
        if self.root.resolve() != self.root:
            raise ValueError('Usage root must be a real directory without symlinks.')
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self._check_root()
        self.path = self.root / 'usage.sqlite3'
        created = False
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            created = True
        with self._connection(write=True) as db:
            if created:
                db.execute(f'PRAGMA application_id={APP_ID}')
                db.execute('PRAGMA user_version=1')
                db.execute('CREATE TABLE runs (run_id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, provider TEXT NOT NULL, '
                           'model TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL, tokens TEXT)')
                db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value INTEGER NOT NULL)')
                db.execute("INSERT INTO metadata VALUES ('pruned_runs',0)")
            elif (db.execute('PRAGMA application_id').fetchone()[0] != APP_ID
                  or db.execute('PRAGMA user_version').fetchone()[0] != 1):
                raise ValueError('Usage database is damaged or has an unsupported schema; restore it before recording usage.')
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Usage database integrity check failed.')
            expected = ['run_id', 'bot_id', 'provider', 'model', 'started_at', 'finished_at', 'status', 'tokens']
            if [r[1] for r in db.execute('PRAGMA table_info(runs)')] != expected:
                raise ValueError('Unsupported usage schema.')
            if db.execute("SELECT value FROM metadata WHERE key='pruned_runs'").fetchone() is None:
                raise ValueError('Missing usage retention metadata.')

    def _check_root(self):
        info = self.root.lstat()
        if (self.root.resolve() != self.root or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o022):
            raise ValueError('Usage root must be an owned directory without symlinks or public write access.')

    def _check_files(self):
        self._check_root()
        for name in ('usage.sqlite3', 'usage.sqlite3-journal', 'usage.sqlite3-wal', 'usage.sqlite3-shm'):
            path = self.root / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                if path == self.path:
                    raise ValueError('Usage database disappeared; recording refused.') from None
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ValueError('Usage database files must be private regular owned files.')
            if info.st_mode & 0o077:
                raise ValueError('Usage database permissions must be 0600.')
            if info.st_size > MAX_DATABASE_BYTES:
                raise ValueError('Usage database exceeds the bounded recording size.')

    @contextmanager
    def _connection(self, *, write=False):
        self._check_files()
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA busy_timeout=2000')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _row(db, run_id):
        row = db.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()
        if row is None:
            raise KeyError('Usage run is not registered.')
        return row

    def start(self, run_id, bot_id, provider, model, started_at=None):
        run_id = _run_id(run_id)
        identity = (_label(bot_id, 'bot'), _label(provider, 'provider'), _label(model, 'model'))
        timestamp = _timestamp(started_at)
        with self._connection(write=True) as db:
            row = db.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()
            if row is not None:
                if tuple(row[k] for k in ('bot_id', 'provider', 'model')) != identity:
                    raise ValueError('Usage run identity cannot change.')
                return
            count = db.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
            excess = count - MAX_RUNS + 1
            if excess > 0:
                old = db.execute("SELECT run_id FROM runs WHERE status!='running' ORDER BY started_at,rowid LIMIT ?", (excess,)).fetchall()
                if len(old) != excess:
                    raise ValueError('Usage retention is full of running records.')
                db.executemany('DELETE FROM runs WHERE run_id=?', [(r[0],) for r in old])
                db.execute("UPDATE metadata SET value=value+? WHERE key='pruned_runs'", (excess,))
            db.execute('INSERT INTO runs VALUES (?,?,?,?,?,NULL,?,NULL)',
                       (run_id, *identity, timestamp, 'running'))

    @staticmethod
    def _update(db, row, tokens):
        if tokens is None:
            return
        previous = json.loads(row['tokens']) if row['tokens'] is not None else None
        if previous is not None and tokens['requests'] < previous['requests']:
            return  # A delayed observation must not roll back a later cumulative snapshot.
        db.execute('UPDATE runs SET tokens=? WHERE run_id=?',
                   (json.dumps(tokens, separators=(',', ':'), allow_nan=False), row['run_id']))

    def update(self, run_id, timing_summary):
        run_id, tokens = _run_id(run_id), _tokens(timing_summary)
        with self._connection(write=True) as db:
            row = self._row(db, run_id)
            if row['status'] != 'running':
                if tokens is None or (row['tokens'] is not None and json.loads(row['tokens']) == tokens):
                    return
                raise ValueError('A finished usage run cannot accept new observations.')
            self._update(db, row, tokens)

    def finish(self, run_id, status, finished_at=None, timing_summary=None):
        run_id, timestamp, tokens = _run_id(run_id), _timestamp(finished_at), _tokens(timing_summary)
        if status not in STATUSES - {'running'}:
            raise ValueError('Invalid final usage run status.')
        with self._connection(write=True) as db:
            row = self._row(db, run_id)
            if row['status'] != 'running':
                if row['status'] == status and (tokens is None or (row['tokens'] and json.loads(row['tokens']) == tokens)):
                    return
                raise ValueError('A finished usage run cannot change status or observations.')
            if timestamp < row['started_at']:
                raise ValueError('Usage finish precedes run start.')
            self._update(db, row, tokens)
            db.execute('UPDATE runs SET status=?,finished_at=? WHERE run_id=?', (status, timestamp, run_id))

    def recover(self):
        with self._connection(write=True) as db:
            return db.execute("UPDATE runs SET status='interrupted',finished_at=? WHERE status='running'", (_now(),)).rowcount

    def snapshot(self):
        with self._connection() as db:
            rows = db.execute('SELECT * FROM runs ORDER BY started_at DESC,rowid DESC LIMIT ?', (MAX_RUNS,)).fetchall()
            pruned = db.execute("SELECT value FROM metadata WHERE key='pruned_runs'").fetchone()[0]
        totals = {'runs': 0, 'statuses': {}, 'unknown_runs': 0, 'tokens': _unknown_tokens()}
        groups, recent = {}, []
        for row in rows:
            tokens = _tokens({'tokens': json.loads(row['tokens'])}) if row['tokens'] is not None else None
            key = (row['bot_id'], row['provider'], row['model'])
            group = groups.setdefault(key, {'bot_id': key[0], 'provider': key[1], 'model': key[2],
                'runs': 0, 'statuses': {}, 'unknown_runs': 0, 'tokens': _unknown_tokens()})
            for target in (totals, group):
                target['runs'] += 1
                target['statuses'][row['status']] = target['statuses'].get(row['status'], 0) + 1
                target['unknown_runs'] += tokens is None
                if tokens is not None:
                    _merge(target['tokens'], tokens)
            if len(recent) < RECENT_LIMIT:
                recent.append({**{k: row[k] for k in ('run_id', 'bot_id', 'provider', 'model', 'started_at', 'finished_at', 'status')},
                               'tokens': tokens if tokens is not None else _unknown_tokens()})
        return {'scope': 'observed_request_usage', 'retention': {'max_runs': MAX_RUNS, 'pruned_runs': pruned},
                'totals': totals, 'groups': list(groups.values()), 'recent': recent}
