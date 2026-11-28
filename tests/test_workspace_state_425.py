"""Private, synthetic display/draft fixtures; never use live workspace state."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream.gui.workspace_state import WorkspaceState, WorkspaceStateConflict


def event(kind, data):
    return SimpleNamespace(kind=kind, data=data)


def make(tmp_path, **kw):
    workspace = tmp_path / 'project'
    workspace.mkdir(exist_ok=True)
    return WorkspaceState(tmp_path / 'private', 'conversation-a', workspace, **kw)


def test_reopen_projection_checkpoint_and_private_files(tmp_path):
    store = make(tmp_path)
    assert store.append(event('user', 'hello')) == 1
    assert store.append(event('text_delta', 'answer')) == 2
    store.close()
    store = make(tmp_path)
    snapshot = store.snapshot()
    assert snapshot['sequence'] == 2 and snapshot['reset']
    assert [row['data'] for row in snapshot['events']] == ['hello', 'answer']
    assert [row['sequence'] for row in snapshot['events']] == [1, 2]
    assert store.snapshot(after=1)['events'][0]['data'] == 'answer'
    assert not store.snapshot(after=2)['events']
    assert (tmp_path / 'private').stat().st_mode & 0o777 == 0o700
    assert store.path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT sequence,event_count FROM checkpoint').fetchone() == (2, 2)
    store.close()


def test_pruned_cursor_requires_full_bounded_snapshot(tmp_path):
    store = make(tmp_path, max_events=3, max_bytes=300)
    for i in range(8):
        store.append(event('text_delta', str(i)))
    result = store.snapshot(after=2)
    assert result['reset'] and result['trimmed'] and result['sequence'] == 8
    assert [r['sequence'] for r in result['events']] == [6, 7, 8]
    assert not store.snapshot(after=5)['reset']
    assert store.snapshot(after=99)['reset']
    assert len(store.snapshot(after=7)['events']) == 1
    store.close()


def test_explicit_history_replacement_is_atomic_and_sanitized(tmp_path):
    store = make(tmp_path)
    old = store.append(event('user', 'old'))
    sequence = store.append(event('history', {'events': [
        {'kind':'user','data':'restored'}, {'kind':'thinking_delta','data':'secret'},
        {'kind':'tool_use','data':{'name':'read_file','input':{'private':'secret'}}},
    ], 'trimmed':False}))
    assert sequence > old
    snapshot = store.snapshot(after=old)
    assert snapshot['reset']
    assert len(snapshot['events']) == 2
    assert 'secret' not in json.dumps(snapshot)
    store.append(event('history', {'events': [], 'trimmed':False}))
    assert store.snapshot(after=sequence)['reset']
    assert store.snapshot()['events'] == []
    store.close()


def test_durable_display_excludes_thinking_and_raw_tool_payloads(tmp_path):
    store = make(tmp_path)
    assert store.append(event('thinking_delta', 'PRIVATE-THOUGHT')) is None
    assert store.append(event('private_log', 'PRIVATE-LOG')) is None
    store.append(event('tool_use', {'id': 't1', 'name': 'run_bash', 'input': {'secret': 'PRIVATE-ARG'}}))
    store.append(event('tool_result', {'id': 't1', 'content': 'PRIVATE-RESULT', 'is_error': True}))
    store.append(event('result', {'secret': 'PRIVATE-RESULT', 'num_turns': 1}))
    snapshot = store.snapshot()
    encoded = json.dumps(snapshot)
    assert 'PRIVATE-' not in encoded
    assert snapshot['events'][0]['data']['name'] == 'run_bash'
    assert snapshot['events'][1]['data']['is_error'] is True
    assert b'PRIVATE-' not in store.path.read_bytes()
    store.close()


def test_nonstreamed_answer_and_known_failure_status_survive_reopen(tmp_path):
    store = make(tmp_path)
    store.append(event('assistant_done', 'complete visible answer'))
    store.append(event('result', {'subtype':'error_max_turns','private':'never retained'}))
    store.close()
    store = make(tmp_path)
    assert store.snapshot()['events'][0]['data'] == 'complete visible answer'
    assert store.snapshot()['events'][1]['data'] == {'subtype':'error_max_turns'}
    store.close()


def test_concurrent_connections_have_one_ordered_cursor_and_revision(tmp_path):
    first = make(tmp_path)
    second = make(tmp_path)
    def write(store):
        return [store.append(event('text_delta', str(i))) for i in range(20)]
    with ThreadPoolExecutor(2) as pool:
        sequences = list(pool.map(write, [first, second]))
    assert sorted(sequences[0] + sequences[1]) == list(range(1, 41))
    assert first.snapshot()['sequence'] == 40
    assert len(second.snapshot()['events']) == 40
    first.draft_save(0, {'text':'first'})
    with pytest.raises(WorkspaceStateConflict):
        second.draft_save(0, {'text':'second'})
    first.close()
    second.close()


def test_transaction_failure_does_not_advance_cursor_or_prune(tmp_path):
    store = make(tmp_path, max_events=1)
    store.append(event('user', 'keep'))
    with sqlite3.connect(store.path) as db:
        db.execute("CREATE TRIGGER fail_checkpoint BEFORE UPDATE ON checkpoint BEGIN SELECT RAISE(ABORT,'fixture'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.append(event('text_delta', 'must roll back'))
    assert store.snapshot()['sequence'] == 1
    assert store.snapshot()['events'][0]['data'] == 'keep'
    store.close()


def test_process_exit_mid_transaction_preserves_checkpoint_pair(tmp_path):
    store = make(tmp_path)
    store.append(event('user', 'committed'))
    path = str(store.path)
    store.close()
    code = """import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN IMMEDIATE')
db.execute("INSERT INTO events(sequence,kind,data,size) VALUES(2,'text_delta','\\\"uncommitted\\\"',13)")
db.execute('UPDATE checkpoint SET sequence=2,event_count=2')
os._exit(23)
"""
    result = subprocess.run([sys.executable, '-c', code, path], check=False)
    assert result.returncode == 23
    reopened = make(tmp_path)
    assert reopened.snapshot()['sequence'] == 1
    assert len(reopened.snapshot()['events']) == 1
    reopened.close()


def test_foreign_workspace_and_new_schema_are_not_overwritten(tmp_path):
    store = make(tmp_path)
    path = store.path
    store.close()
    other = tmp_path / 'other'
    other.mkdir()
    with pytest.raises(ValueError, match='scope'):
        WorkspaceState(tmp_path / 'private', 'conversation-a', other)
    with sqlite3.connect(path) as db:
        db.execute('UPDATE metadata SET version=99')
    with pytest.raises(ValueError, match='version'):
        make(tmp_path)


def test_inconsistent_checkpoint_refuses_silent_empty_history(tmp_path):
    store = make(tmp_path)
    store.append(event('user', 'retained'))
    path = store.path
    store.close()
    with sqlite3.connect(path) as db:
        db.execute('UPDATE checkpoint SET event_count=0')
    with pytest.raises(ValueError, match='inconsistent'):
        make(tmp_path)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM events').fetchone()[0] == 1


def test_database_disappearance_is_reported_before_write(tmp_path):
    store = make(tmp_path)
    store.path.rename(store.path.with_suffix('.preserved'))
    with pytest.raises(ValueError, match='disappeared'):
        store.append(event('user', 'not durable'))
    store.close()


@pytest.mark.parametrize('kind', ['symlink', 'hardlink'])
def test_existing_aliased_database_refused_without_touching_target(tmp_path, kind):
    store = make(tmp_path)
    name = store.path.name
    store.close()
    root = tmp_path / 'other-private'
    root.mkdir(mode=0o700)
    source = tmp_path / 'private' / name
    if kind == 'symlink':
        (root / name).symlink_to(source)
    else:
        os.link(source, root / name)
    before = source.read_bytes()
    with pytest.raises((ValueError, OSError)):
        WorkspaceState(root, 'conversation-a', tmp_path / 'project')
    assert source.read_bytes() == before


def test_symlinked_private_directory_refused(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'private'
    link.symlink_to(target, target_is_directory=True)
    (tmp_path / 'project').mkdir()
    with pytest.raises((ValueError, OSError)):
        make(tmp_path)
    assert list(target.iterdir()) == []


def attachment(store, **overrides):
    return dict(id='file-a', name='fixture.txt', path='uploads/fixture.txt', size=4,
                workspace=store.workspace, session_id='backend-a', **overrides)


def test_draft_revisions_restart_stale_attachment_and_isolation(tmp_path):
    store = make(tmp_path)
    assert store.draft_get()['revision'] == 0
    draft = store.draft_save(0, {'text': 'pending', 'files': [attachment(store)], 'model': 'fixture'}, session_id='backend-a')
    assert draft['revision'] == 1
    with pytest.raises(WorkspaceStateConflict):
        store.draft_save(0, {'text': 'lost update', 'files': []}, session_id='backend-a')
    store.close()
    store = make(tmp_path)
    draft = store.draft_get(session_id='backend-b')
    assert draft['text'] == 'pending'
    assert draft['files'][0]['reattach_required']
    # Stale metadata may be retained for display, but cannot turn into an accepted upload.
    saved = store.draft_save(1, {**draft, 'text': 'newer'}, session_id='backend-b')
    assert saved['files'][0]['reattach_required']
    other = WorkspaceState(tmp_path / 'private', 'conversation-b', tmp_path / 'project')
    assert other.draft_get()['text'] == ''
    other.close()
    store.close()


@pytest.mark.parametrize('bad', [
    {'text': 4}, {'text': 'x' * 262145}, {'text': '', 'files': [None]},
    {'text': '', 'files': [{'id':'a','workspace':'/other'}]},
])
def test_malformed_draft_leaves_prior_revision_intact(tmp_path, bad):
    store = make(tmp_path)
    store.draft_save(0, {'text': 'keep'}, session_id='backend-a')
    with pytest.raises(ValueError):
        store.draft_save(1, bad, session_id='backend-a')
    assert store.draft_get()['text'] == 'keep'
    assert store.draft_get()['revision'] == 1
    store.close()


def test_duplicate_files_and_foreign_new_attachment_refused(tmp_path):
    store = make(tmp_path)
    item = attachment(store)
    with pytest.raises(ValueError, match='duplicate'):
        store.draft_save(0, {'text':'', 'files':[item, item]}, session_id='backend-a')
    with pytest.raises(ValueError, match='session'):
        store.draft_save(0, {'text':'', 'files':[item]}, session_id='backend-b')
    with pytest.raises(ValueError, match='workspace'):
        store.draft_save(0, {'text':'', 'files':[{**item,'workspace':'/foreign'}]}, session_id='backend-a')
    store.close()


def test_command_receipt_duplicate_and_ambiguous_restart_never_reexecute(tmp_path):
    store = make(tmp_path)
    first = store.command_begin('command-a', {'prompt':'private input'})
    assert first['created'] and first['status'] == 'pending'
    assert not store.command_begin('command-a', {'prompt':'private input'})['created']
    with pytest.raises(WorkspaceStateConflict):
        store.command_begin('command-a', {'prompt':'different input'})
    store.close()
    store = make(tmp_path)
    assert not store.command_begin('command-a', {'prompt':'private input'})['created']
    store.command_complete('command-a', {'accepted': True, 'secret': 'PRIVATE-RESULT'})
    duplicate = store.command_begin('command-a', {'prompt':'private input'})
    assert duplicate['status'] == 'complete' and duplicate['result'] == {'accepted':True}
    assert b'private input' not in store.path.read_bytes()
    assert b'PRIVATE-RESULT' not in store.path.read_bytes()
    store.close()
