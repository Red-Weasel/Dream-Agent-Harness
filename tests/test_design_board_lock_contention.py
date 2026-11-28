"""Cross-process contention expires without committing late writes or consuming slots."""
import base64
from contextlib import contextmanager
import hashlib
import io
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
from PIL import Image
import pytest
from starlette.applications import Starlette

from dream import config
from dream.gui import design_board as board_module
from dream.gui.design_board import BoardBusy, BoardConflict, DesignBoardStore
from dream.gui.design_board_bundle import export_bundle
from dream.gui.design_board_files import BoardFileStore
from dream.gui.design_board_routes import routes
from dream.gui.design_board_source import source_action


@contextmanager
def held(path, *, release_after=None):
    """Only this temporary child owns the lock; stdin or its alarm releases it."""
    code = '''import fcntl,os,signal,sys,time
signal.alarm(8)
fd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT,0o600)
fcntl.flock(fd,fcntl.LOCK_EX)
print('ready',flush=True)
if sys.argv[2]=='manual':sys.stdin.readline()
else:time.sleep(float(sys.argv[2]))
os.close(fd)
'''
    process = subprocess.Popen([sys.executable, '-c', code, str(path),
        'manual' if release_after is None else str(release_after)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'ready'
        yield
    finally:
        if process.poll() is None and release_after is None:
            process.stdin.write('release\n')
            process.stdin.flush()
        process.wait(timeout=8)
        process.stdin.close()
        process.stdout.close()


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    monkeypatch.setattr(board_module, 'LOCK_WAIT_SECONDS', 0.08)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    board = DesignBoardStore(workspace)
    board.create('lucid', 0)
    files = BoardFileStore(workspace)
    with files._open(create=True):
        pass
    return board, files


def png():
    stream = io.BytesIO()
    Image.new('RGB', (2, 2), 'purple').save(stream, format='PNG')
    return stream.getvalue()


def test_board_timeout_does_not_commit_after_holder_releases_and_retry_succeeds(stores):
    board, _ = stores
    before = board.path.read_bytes()
    document = board.state()['board']
    document['title'] = 'Owner edit'
    start = time.monotonic()
    with held(board.root / board._lock_name):
        with pytest.raises(BoardBusy, match='busy'):
            board.save(document, 1)
        assert board.path.read_bytes() == before
    assert 0.07 <= time.monotonic() - start < 2
    time.sleep(0.03)
    assert board.path.read_bytes() == before
    assert board.save(document, 1)['board']['revision'] == 2
    with pytest.raises(BoardConflict):
        board.save(document, 1)


def test_release_before_deadline_allows_one_acquisition_and_cas(stores, monkeypatch):
    board, _ = stores
    monkeypatch.setattr(board_module, 'LOCK_WAIT_SECONDS', 0.5)
    document = board.state()['board']
    document['title'] = 'After release'
    with held(board.root / board._lock_name, release_after=0.06):
        result = board.save(document, 1)
    assert result['board']['revision'] == 2
    assert result['board']['title'] == 'After release'


def test_expired_deadline_never_attempts_late_acquisition(monkeypatch):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(board_module, '_lock_monotonic', lambda: clock[0])
    monkeypatch.setattr(board_module, 'LOCK_WAIT_SECONDS', 0.05)
    def acquire(fd, mode):
        calls.append((fd, mode))
        raise BlockingIOError()
    def sleep(_):
        clock[0] = 0.06  # Simulate the scheduler resuming after the deadline.
    monkeypatch.setattr(board_module.fcntl, 'flock', acquire)
    monkeypatch.setattr(board_module, '_lock_sleep', sleep)
    with pytest.raises(BoardBusy):
        board_module._acquire_exclusive(7)
    assert len(calls) == 1


def test_success_returning_after_deadline_unlocks_before_any_operation(monkeypatch):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(board_module, '_lock_monotonic', lambda: clock[0])
    monkeypatch.setattr(board_module, 'LOCK_WAIT_SECONDS', 0.05)
    def acquire(fd, mode):
        calls.append((fd, mode))
        clock[0] = 0.06
    monkeypatch.setattr(board_module.fcntl, 'flock', acquire)
    with pytest.raises(BoardBusy):
        board_module._acquire_exclusive(7)
    assert [mode for _, mode in calls] == [board_module.fcntl.LOCK_EX | board_module.fcntl.LOCK_NB,
                                         board_module.fcntl.LOCK_UN]


def test_asset_timeout_releases_import_slot_and_never_writes_later(stores):
    _, files = stores
    for _ in range(3):  # More attempts than the two-slot import gate.
        with held(files.path / '.lock'):
            with pytest.raises(BoardBusy):
                files.import_file(png(), 'image.png')
        assert files.list_assets() == {'assets': []}
    assert len(files.import_file(png(), 'image.png')['assets']) == 1


def test_timeout_closes_descriptors_and_another_workspace_keeps_working(stores, tmp_path):
    board, _ = stores
    other_workspace = tmp_path / 'other'
    other_workspace.mkdir()
    other = DesignBoardStore(other_workspace, board.root)
    before = len(os.listdir('/proc/self/fd'))
    with held(board.root / board._lock_name):
        for _ in range(3):
            with pytest.raises(BoardBusy):
                board.version_save('Held', 1)
        assert other.create('blank', 0)['board']['revision'] == 1
    assert len(os.listdir('/proc/self/fd')) == before


def test_source_callback_uses_one_board_lock_and_timeout_prevents_source_write(stores, monkeypatch):
    board, _ = stores
    source = board.workspace / 'card.js'
    source.write_text('export const title = "Builder";\n')
    calls = []
    acquire = board_module._acquire_exclusive
    def counted(fd):
        calls.append(fd)
        return acquire(fd)
    monkeypatch.setattr(board_module, '_acquire_exclusive', counted)
    source_action(board, 'source_bind', {'expected_revision': 1, 'node_id': 'agent-1-title',
        'binding': {'path': 'card.js', 'component': 'Card', 'property': 'text',
                    'match': '"Builder"', 'format': 'js-string'}})
    assert len(calls) == 1
    board.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Changed'}], 2)
    before = source.read_bytes()
    payload = {'expected_revision': 3, 'node_id': 'agent-1-title', 'confirmed': True,
               'source_sha256': hashlib.sha256(before).hexdigest()}
    with held(board.root / board._lock_name):
        with pytest.raises(BoardBusy):
            source_action(board, 'source_apply', payload)
    assert source.read_bytes() == before
    calls.clear()
    assert source_action(board, 'source_apply', payload)['source_result']['applied']
    assert len(calls) == 1
    assert source.read_text() == 'export const title = "Changed";\n'


@pytest.fixture
async def client(stores):
    board, files = stores
    server = SimpleNamespace(_workspace=lambda: board.workspace, _authorized=lambda request: True)
    app = Starlette(routes=routes(server, store_factory=lambda _: board, file_store_factory=lambda _: files))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
        yield client


@pytest.mark.parametrize('action,fields', [('version_save', {'name': 'Saved'}),
    ('source_bind', {'node_id': 'agent-1-title', 'binding': {'path': 'card.js', 'component': 'Card'}})])
async def test_board_and_source_http_timeout_is_retryable_503(stores, client, action, fields):
    board, _ = stores
    payload = {'workspace': str(board.workspace), 'expected_revision': 1, 'action': action, **fields}
    before = board.path.read_bytes()
    with held(board.root / board._lock_name):
        response = await client.post('/api/design-board', json=payload)
    assert response.status_code == 503
    assert response.headers['retry-after'] == '1'
    assert response.headers['cache-control'] == 'no-store'
    assert board.path.read_bytes() == before
    assert (await client.post('/api/design-board', json=payload)).status_code == 200
    assert (await client.post('/api/design-board', json=payload)).status_code == 409


@pytest.mark.parametrize('portable', [False, True])
async def test_media_and_bundle_import_timeout_returns503_without_assets(stores, client, tmp_path, portable):
    board, files = stores
    data, filename = png(), 'image.png'
    if portable:
        workspace = tmp_path / 'exporter'
        workspace.mkdir()
        exporter = BoardFileStore(workspace, tmp_path / 'export-assets')
        document = exporter.import_file(data, filename)['document']
        data, filename = export_bundle(document, exporter), 'design.dreamboard'
    payload = {'workspace': str(board.workspace), 'filename': filename,
               'content_base64': base64.b64encode(data).decode()}
    with held(files.path / '.lock'):
        response = await client.post('/api/design-board/files/preview', json=payload)
    assert response.status_code == 503
    assert response.headers['retry-after'] == '1'
    assert not files.list_assets()['assets']
    assert (await client.post('/api/design-board/files/preview', json=payload)).status_code == 200


async def test_media_gate_and_bundle_export_report_busy_separately_from_invalid_input(stores, client, monkeypatch):
    from dream.gui import design_board_files
    board, _ = stores
    with design_board_files._IMPORT_GATE, design_board_files._IMPORT_GATE:
        response = await client.post('/api/design-board/files/preview', json={
            'workspace': str(board.workspace), 'filename': 'image.png', 'content_base64': base64.b64encode(png()).decode()})
    assert response.status_code == 503 and response.headers['retry-after'] == '1'
    def busy(_):
        raise BoardBusy('Design storage is busy.')
    monkeypatch.setattr(board, '_checked_state', busy)
    response = await client.get('/api/design-board/bundle', params={'workspace': str(board.workspace), 'expected_revision': '1'})
    assert response.status_code == 503 and response.headers['retry-after'] == '1'
