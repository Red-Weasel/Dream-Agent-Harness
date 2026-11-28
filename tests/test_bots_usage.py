"""Private durable usage fixtures; no provider accounts or owner databases."""
import json
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream.bots.usage import UsageLedger
from dream.telemetry.turn import TurnTiming


def run(ledger, bot='chief', provider='grok', model='grok-4.7'):
    rid = str(uuid.uuid4())
    ledger.start(rid, bot, provider, model, '2026-10-16T12:00:00Z')
    return rid


def timing(usage=None):
    t = TurnTiming()
    t.request(1, usage=usage)
    return t.summary()


def test_repeat_updates_finish_restart_and_zero_vs_unknown(tmp_path):
    ledger = UsageLedger(tmp_path)
    rid = run(ledger)
    report = timing({'prompt_tokens': 0, 'completion_tokens': 3})
    ledger.update(rid, report)
    ledger.update(rid, report)
    ledger.finish(rid, 'completed', '2026-10-16T12:01:00Z', report)
    ledger.finish(rid, 'completed', '2026-10-16T12:01:00Z', report)
    unseen = run(ledger, bot='other')
    ledger.finish(unseen, 'stopped')
    data = UsageLedger(tmp_path).snapshot()
    assert data['totals']['runs'] == 2
    assert data['totals']['unknown_runs'] == 1
    assert data['totals']['tokens']['input_tokens'] == 0
    assert data['totals']['tokens']['output_tokens'] == 3
    assert data['totals']['tokens']['cache_read_tokens'] is None
    assert data['totals']['tokens']['requests'] == 1
    assert {r['status'] for r in data['recent']} == {'completed', 'stopped'}
    assert os.stat(tmp_path / 'usage.sqlite3').st_mode & 0o777 == 0o600


def test_recovery_preserves_partial_counts_and_no_replay(tmp_path):
    ledger = UsageLedger(tmp_path)
    rid = run(ledger)
    ledger.update(rid, timing({'input_tokens': 4, 'cache_read_input_tokens': 7}))
    reopened = UsageLedger(tmp_path)
    assert reopened.recover() == 1
    assert reopened.recover() == 0
    row = reopened.snapshot()['recent'][0]
    assert row['status'] == 'interrupted'
    assert row['tokens']['input_tokens'] == 11
    assert row['tokens']['input_partial_requests'] == 1
    assert row['tokens']['output_tokens'] is None
    with pytest.raises(ValueError):
        reopened.finish(rid, 'completed')


def test_old_observation_cannot_rollback_and_identity_cannot_change(tmp_path):
    ledger = UsageLedger(tmp_path)
    rid = run(ledger)
    t = TurnTiming()
    t.request(1, usage={'prompt_tokens': 2})
    older = t.summary()
    t.request(1, usage={'prompt_tokens': 3, 'completion_tokens': 1})
    ledger.update(rid, t.summary())
    ledger.update(rid, older)
    assert ledger.snapshot()['totals']['tokens']['input_tokens'] == 5
    with pytest.raises(ValueError):
        ledger.start(rid, 'other', 'grok', 'grok-4.7')
    with pytest.raises(KeyError):
        ledger.update(str(uuid.uuid4()), t.summary())


@pytest.mark.parametrize('bad', [True, -1, float('nan'), float('inf'), 1.2, '4'])
def test_invalid_snapshot_refused_without_replacing_totals(tmp_path, bad):
    ledger = UsageLedger(tmp_path)
    rid = run(ledger)
    report = timing({'prompt_tokens': 4})
    ledger.update(rid, report)
    report['tokens']['input_tokens'] = bad
    with pytest.raises(ValueError):
        ledger.update(rid, report)
    assert ledger.snapshot()['totals']['tokens']['input_tokens'] == 4


def test_concurrent_distinct_runs_and_updates_are_atomic(tmp_path):
    ledger = UsageLedger(tmp_path)
    def worker(_):
        rid = run(ledger)
        ledger.finish(rid, 'completed', timing_summary=timing({'prompt_tokens': 2, 'completion_tokens': 1}))
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(24)))
    data = ledger.snapshot()['totals']
    assert data['runs'] == 24 and data['statuses'] == {'completed': 24}
    assert data['tokens']['input_tokens'] == 48


def test_symlink_directory_nonregular_and_damaged_database_refused(tmp_path):
    target = tmp_path / 'private'
    target.write_text('UNCHANGED')
    root = tmp_path / 'root'
    root.mkdir()
    db = root / 'usage.sqlite3'
    db.symlink_to(target)
    with pytest.raises((ValueError, OSError)):
        UsageLedger(root)
    assert target.read_text() == 'UNCHANGED'
    db.unlink()
    db.mkdir()
    with pytest.raises((ValueError, OSError)):
        UsageLedger(root)
    db.rmdir()
    db.write_text('DAMAGED')
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        UsageLedger(root)
    assert db.read_text() == 'DAMAGED'


def test_bounded_retention_discloses_pruning_and_preserves_running(tmp_path, monkeypatch):
    import dream.bots.usage as usage
    monkeypatch.setattr(usage, 'MAX_RUNS', 3)
    ledger = UsageLedger(tmp_path)
    active = run(ledger)
    for _ in range(5):
        ledger.finish(run(ledger), 'completed', timing_summary=timing({'prompt_tokens': 1}))
    data = ledger.snapshot()
    assert data['retention'] == {'max_runs': 3, 'pruned_runs': 3}
    assert data['totals']['runs'] == 3
    assert data['totals']['tokens']['input_tokens'] == 2
    assert active in {r['run_id'] for r in data['recent']}


def test_private_content_ignored_and_busy_transaction_honest(tmp_path):
    ledger = UsageLedger(tmp_path)
    rid = run(ledger)
    summary = timing({'prompt_tokens': 1, 'prompt': 'PRIVATE-PROMPT'})
    summary['private'] = 'PRIVATE-TOOL-ARGS'
    ledger.update(rid, summary)
    assert b'PRIVATE-' not in (tmp_path / 'usage.sqlite3').read_bytes()
    with sqlite3.connect(tmp_path / 'usage.sqlite3') as locked:
        locked.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            ledger.finish(rid, 'failed')
    assert ledger.snapshot()['recent'][0]['status'] == 'running'


def test_linked_parent_refused_before_creating_files_and_sidecars_refused(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        UsageLedger(link / 'new-root')
    assert not (target / 'new-root').exists()
    root = tmp_path / 'safe'
    ledger = UsageLedger(root)
    sidecar = root / 'usage.sqlite3-journal'
    sidecar.symlink_to(target / 'private')
    with pytest.raises(ValueError):
        ledger.snapshot()
    assert not (target / 'private').exists()


def test_public_writable_root_and_foreign_valid_sqlite_schema_are_refused(tmp_path):
    root = tmp_path / 'public'
    root.mkdir(mode=0o777)
    root.chmod(0o777)
    with pytest.raises(ValueError):
        UsageLedger(root)
    assert not (root / 'usage.sqlite3').exists()
    safe = tmp_path / 'safe'
    safe.mkdir(mode=0o700)
    db = safe / 'usage.sqlite3'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE foreign_table (private TEXT)')
        conn.execute("INSERT INTO foreign_table VALUES ('UNCHANGED')")
    db.chmod(0o600)
    before = db.read_bytes()
    with pytest.raises(ValueError, match='unsupported schema'):
        UsageLedger(safe)
    assert db.read_bytes() == before
