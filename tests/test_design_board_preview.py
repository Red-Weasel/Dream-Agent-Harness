"""A separate browser preview must never use the owner's board or engine."""
import asyncio
from contextlib import suppress
import re
import socket
import sys

import httpx
import pytest

from dream import config
from scripts.preview_design_board import ASSETS, STATIC, create_app


@pytest.fixture
async def preview(tmp_path, monkeypatch):
    owner = tmp_path / 'owner-runtime'
    monkeypatch.setattr(config, 'VAR_DIR', owner)
    app = create_app(tmp_path / 'preview')
    async def tick():
        while True:
            await asyncio.sleep(.01)
    heartbeat = asyncio.create_task(tick())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://127.0.0.1:8770') as client:
            yield client, app.state.board_store, owner
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat


async def authorize(client):
    page = await client.get('/')
    client.headers['X-Dream-Token'] = re.search(r'const TOKEN="([^"]+)"', page.text)[1]
    return page


async def test_preview_uses_real_assets_and_isolated_persistent_document(preview):
    client, store, owner = preview
    page = await authorize(client)
    assert page.headers['content-type'].startswith('text/html')
    assert 'Isolated preview' in page.text
    assert page.headers['x-frame-options'] == 'DENY'
    assert "frame-ancestors 'none'" in page.headers['content-security-policy']
    for name in ASSETS:
        response = await client.get('/assets/' + name)
        assert response.content == (STATIC / name).read_bytes()
    before = (await client.get('/api/design-board')).json()
    assert len(before['board']['artboards']) == 3
    board = before['board']
    board['title'] = 'Isolated owner edit'
    response = await client.post('/api/design-board', json={
        'workspace': str(store.workspace), 'action': 'save',
        'expected_revision': board['revision'], 'document': board,
    })
    assert response.status_code == 200
    # New server/app instances reopen the saved preview, not new sample data.
    reopened = create_app(store.workspace.parent).state.board_store.state()
    assert reopened['board']['title'] == 'Isolated owner edit'
    undo = await client.post('/api/design-board', json={
        'workspace': str(store.workspace), 'action': 'undo',
        'expected_revision': response.json()['board']['revision'],
    })
    assert undo.status_code == 200
    assert undo.json()['board']['title'] != 'Isolated owner edit'
    assert not owner.exists()


async def test_preview_never_serves_state_repo_or_unlisted_files(preview):
    client, store, owner = preview
    await authorize(client)
    for path in ['/state', '/sample-workspace', '/boards/' + store.path.name,
                 '/assets/index.html', '/assets/../../CLAUDE.md', '/ws']:
        assert (await client.get(path)).status_code == 404
    assert (await client.get('/api/prompt')).status_code == 403
    assert not owner.exists()


async def test_preview_keeps_auth_origin_host_and_revision_boundaries(preview):
    client, store, owner = preview
    assert (await client.get('/api/design-board')).status_code == 401
    await authorize(client)
    revision = store.state()['board']['revision']
    payload = {'workspace': str(store.workspace), 'action': 'undo', 'expected_revision': revision}
    for headers, status in [({'origin': 'https://elsewhere.example'}, 403),
                            ({'sec-fetch-site': 'cross-site'}, 403),
                            ({'host': 'elsewhere.example'}, 400)]:
        assert (await client.post('/api/design-board', json=payload, headers=headers)).status_code == status
    assert store.state()['board']['revision'] == revision
    assert not owner.exists()


def test_preview_launcher_restarts_on_same_recently_closed_port(tmp_path, monkeypatch):
    import uvicorn
    from scripts.preview_design_board import main

    ports = []

    class Server:
        def __init__(self, config):
            pass

        def run(self, *, sockets):
            listener = sockets[0]
            listener.settimeout(2)
            listener.listen(1)
            address = listener.getsockname()
            ports.append(address[1])
            with socket.create_connection(address, timeout=2) as client:
                connection, _ = listener.accept()
                with connection:
                    connection.shutdown(socket.SHUT_WR)
                assert client.recv(1) == b''

    monkeypatch.setattr(uvicorn, 'Server', Server)
    state = tmp_path / 'preview'
    monkeypatch.setattr(sys, 'argv', ['preview', '--port', '0', '--state-dir', str(state)])
    assert main() == 0
    monkeypatch.setattr(sys, 'argv', ['preview', '--port', str(ports[0]), '--state-dir', str(state)])
    assert main() == 0
    assert ports[1] == ports[0]


def test_preview_launcher_refuses_occupied_port_before_creating_state(tmp_path, monkeypatch):
    from scripts.preview_design_board import main

    state = tmp_path / 'unused'
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen(1)
        monkeypatch.setattr(sys, 'argv', ['preview', '--port', str(occupied.getsockname()[1]),
                                        '--state-dir', str(state)])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
    assert not state.exists()


def test_preview_launcher_interrupt_is_clean(tmp_path, monkeypatch):
    import uvicorn
    from scripts.preview_design_board import main

    class Server:
        def __init__(self, config):
            pass

        def run(self, *, sockets):
            raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn, 'Server', Server)
    monkeypatch.setattr(sys, 'argv', ['preview', '--port', '0', '--state-dir', str(tmp_path / 'preview')])
    assert main() == 0
