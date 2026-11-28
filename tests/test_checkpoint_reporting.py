"""Checkpoint explanations stay accurate without touching live state."""
import io
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.core.checkpoints import CheckpointStore
from dream.tools import checkpoint_tools
from dream.tools.context import bind_context
from dream.tui.app import App


def test_diff_describes_deleted_text_and_binary_files(tmp_path):
    text, binary = tmp_path / 'text', tmp_path / 'binary'
    text.write_text('removed line\n'); binary.write_bytes(b'\xff\x00')
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('turn', [text, binary])
    text.unlink(); binary.unlink()
    result = store.diff(cid)
    assert f'{text}: deleted' in result
    assert '-removed line' in result
    assert f'{binary}: deleted' in result


def test_diff_distinguishes_missing_snapshot_from_binary_content(tmp_path):
    file = tmp_path / 'file'; file.write_text('original')
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('turn', [file])
    sha = store._load(cid)['entries'][0]['before']
    store._blob(sha).unlink()
    result = store.diff(cid)
    assert 'snapshot content unavailable' in result
    assert 'binary' not in result


def test_diff_absent_before_and_after_has_no_change(tmp_path):
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('new file', [tmp_path / 'absent'])
    assert 'nothing has changed' in store.diff(cid)
    assert 'binary' not in store.diff(cid)


def test_unreadable_store_does_not_claim_to_be_empty(tmp_path):
    store = CheckpointStore(tmp_path / 'store')
    store.take('saved checkpoint', [tmp_path / 'file'])
    store.root.chmod(0o300)  # searchable/writable for the lock, not listable
    try:
        with pytest.raises(PermissionError):
            store.list()
    finally:
        store.root.chmod(0o700)


@pytest.mark.parametrize('arg', ['[b]1[/b]', '[/oops]', '²'])
async def test_rewind_renders_unknown_id_as_literal_text(tmp_path, arg):
    output = io.StringIO()
    app = SimpleNamespace(checkpoints=CheckpointStore(tmp_path / 'store'),
                          renderer=SimpleNamespace(console=Console(file=output, width=200)))
    await App._rewind(app, arg)
    assert f"no checkpoint '{arg}'" in output.getvalue()


async def test_tool_listing_reports_unreadable_store_and_recovers(tmp_path, monkeypatch):
    from dream import config
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'var')
    with bind_context(SimpleNamespace(workspace=tmp_path, session_id='test')):
        store = checkpoint_tools._store()
        cid = store.take('saved checkpoint', [tmp_path / 'file'])
        store.root.chmod(0o300)
        try:
            result = await checkpoint_tools.checkpoint_list.handler({})
            assert result.get('is_error') and 'PermissionError' in str(result)
            assert 'No checkpoints' not in str(result)
        finally:
            store.root.chmod(0o700)
        result = await checkpoint_tools.checkpoint_list.handler({})
        assert not result.get('is_error') and cid in str(result)


def test_diff_reports_created_empty_file_and_actual_binary(tmp_path):
    empty, binary = tmp_path / 'empty', tmp_path / 'binary'
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('create files', [empty, binary])
    empty.write_bytes(b''); binary.write_bytes(b'\0abc')
    result = store.diff(cid)
    assert f'{empty}: created since checkpoint' in result
    assert f'{binary}: binary content, not shown' in result


def test_diff_directory_replacement_is_unavailable_not_deleted(tmp_path):
    file = tmp_path / 'file'; file.write_text('original')
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('turn', [file])
    file.unlink(); file.mkdir()
    result = store.diff(cid)
    assert 'current file unavailable' in result
    assert 'deleted' not in result and 'binary' not in result


def test_http_unreadable_checkpoint_listing_is_an_error_and_recovers(tmp_path):
    from starlette.testclient import TestClient
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    store = CheckpointStore(tmp_path / 'store', workspace=tmp_path)
    cid = store.take('saved checkpoint', [tmp_path / 'file'])
    server = StudioServer(EventBus(), checkpoints=lambda: store)
    with TestClient(server.app, base_url='http://127.0.0.1') as client:
        headers = {'X-Dream-Token': server.token}
        store.root.chmod(0o300)
        try:
            response = client.get('/api/checkpoints', headers=headers)
            assert response.status_code == 503
            assert 'PermissionError' in response.json()['error']
            assert 'checkpoints' not in response.json()
        finally:
            store.root.chmod(0o700)
        response = client.get('/api/checkpoints', headers=headers)
        assert response.status_code == 200
        assert response.json()['checkpoints'][0]['id'] == cid


@pytest.mark.parametrize('answer,expected', [('n', 'edited'), ('y', 'original')])
async def test_rewind_short_numeric_id_keeps_confirmation_and_restore(tmp_path, answer, expected):
    file = tmp_path / 'file'; file.write_text('original')
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('[b]literal label[/b]', [file])
    file.write_text('edited'); store.seal(cid)
    output, asked = io.StringIO(), []
    async def reply(prompt):
        asked.append(prompt)
        return answer
    app = SimpleNamespace(checkpoints=store, _read_answer=reply,
                          renderer=SimpleNamespace(console=Console(file=output, width=200),
                                                   live_pause=lambda: None, live_resume=lambda: None))
    await App._rewind(app, '1')
    assert len(asked) == 1
    assert file.read_text() == expected
    assert '[b]literal label[/b]' in output.getvalue()
