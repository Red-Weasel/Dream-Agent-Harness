from types import SimpleNamespace as Event
from dream.gui.workspace_state import WorkspaceState
from dream.gui.workspace_journal import WorkspaceJournal


def test_burst_is_coalesced_and_committed_before_flush(tmp_path):
    workspace = tmp_path / 'repo'; workspace.mkdir()
    state = WorkspaceState(tmp_path / 'state', 'conversation', workspace)
    journal = WorkspaceJournal(state, interval=.01)
    try:
        for _ in range(1000):
            journal.append(Event(kind='text_delta', data='x'))
        journal.append(Event(kind='assistant_done', data=''))
        assert journal.flush()
        snapshot = state.snapshot()
        assert ''.join(e['data'] for e in snapshot['events'] if e['kind'] == 'text_delta') == 'x' * 1000
        assert snapshot['sequence'] < 100
        assert journal.status()['error'] is None
    finally:
        journal.close(); state.close()


def test_storage_failure_does_not_escape_publisher(tmp_path):
    workspace = tmp_path / 'repo'; workspace.mkdir()
    state = WorkspaceState(tmp_path / 'state', 'conversation', workspace)
    journal = WorkspaceJournal(state)
    state.append = lambda _: (_ for _ in ()).throw(OSError('private detail'))
    journal.append(Event(kind='text_delta', data='Keep live text'))
    assert not journal.flush()
    assert 'private detail' not in journal.status()['error']
    journal.close(); state.close()
