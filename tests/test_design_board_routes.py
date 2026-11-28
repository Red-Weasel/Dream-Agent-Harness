"""Actual HTTP boundaries for design documents; no live app or model required."""
import asyncio
from contextlib import suppress
from types import SimpleNamespace
import pytest
from starlette.applications import Starlette
import httpx
from dream.gui.design_board_routes import MAX_REQUEST_BYTES, routes
from dream import config

@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    server = SimpleNamespace(workspace=workspace)
    server._workspace = lambda: server.workspace
    server._authorized = lambda request: request.headers.get('x-dream-token') == 'test-token'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=routes(server))), base_url='http://testserver') as app:
        app.headers['x-dream-token'] = 'test-token'
        app.workspace = workspace
        app.server = server
        # Some restricted test runners lose the selector's cross-thread wakeup.
        # Keep a clock tick while exercising the real worker thread and HTTP stack.
        async def tick():
            while True:
                await asyncio.sleep(0.01)
        heartbeat = asyncio.create_task(tick())
        try:
            yield app
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

def payload(client, **kwargs):
    return {'workspace': str(client.workspace), 'expected_revision': 0, 'action': 'create', 'template': 'blank', **kwargs}

async def test_get_create_save_undo_and_stale_request(client):
    assert (await client.get('/api/design-board')).json()['board'] is None
    response = await client.post('/api/design-board', json=payload(client))
    assert response.status_code == 200
    document = response.json()['board']
    document['title'] = 'Saved'
    request = {'workspace': str(client.workspace), 'expected_revision': 1, 'action': 'save', 'document': document}
    assert (await client.post('/api/design-board', json=request)).status_code == 200
    assert (await client.post('/api/design-board', json=request)).status_code == 409
    undo = await client.post('/api/design-board', json={'workspace': str(client.workspace), 'expected_revision': 2, 'action': 'undo'})
    assert undo.status_code == 200
    assert undo.json()['board']['title'] == 'Untitled board'
    assert undo.json()['board']['revision'] == 3
    assert undo.headers['cache-control'] == 'no-store'

@pytest.mark.parametrize('headers,status', [({'x-dream-token': ''}, 401), ({'origin': 'https://elsewhere.example'}, 403), ({'origin': 'null'}, 403), ({'sec-fetch-site': 'cross-site'}, 403)])
async def test_auth_and_cross_origin_requests_cannot_write(client, headers, status):
    assert (await client.post('/api/design-board', json=payload(client), headers=headers)).status_code == status
    assert (await client.get('/api/design-board')).json()['board'] is None

@pytest.mark.parametrize('update,status', [({'workspace': ''}, 400), ({'workspace': '/other'}, 409), ({'expected_revision': True}, 400), ({'expected_revision': None}, 400), ({'unknown': 1}, 400), ({'template': 'unknown'}, 400), ({'action': []}, 400)])
async def test_rejects_invalid_request_without_creating_board(client, update, status):
    assert (await client.post('/api/design-board', json=payload(client, **update))).status_code == status
    assert (await client.get('/api/design-board')).json()['board'] is None

async def test_rejects_malformed_and_large_stream(client):
    assert (await client.post('/api/design-board', content=b'{')).status_code == 400
    assert (await client.post('/api/design-board', json=[])).status_code == 400
    response = await client.post('/api/design-board', content=b'x' * (MAX_REQUEST_BYTES + 1))
    assert response.status_code == 413
    assert (await client.get('/api/design-board')).json()['board'] is None

async def test_workspace_missing_and_switch_during_upload(client, tmp_path):
    client.server.workspace = None
    assert (await client.get('/api/design-board')).status_code == 400
    client.server.workspace = client.workspace
    replacement = tmp_path / 'replacement'
    replacement.mkdir()
    import json

    async def chunks():
        yield json.dumps(payload(client)).encode()
        client.server.workspace = replacement
    assert (await client.post('/api/design-board', content=chunks())).status_code == 409
    assert (await client.get('/api/design-board')).json()['board'] is None

async def test_patch_rejects_bad_styles_and_retains_previous_board(client):
    initial = (await client.post('/api/design-board', json=payload(client, template='lucid'))).json()
    operation = {'op': 'set_style', 'id': 'agent-1-title', 'style': {'background': 'url(javascript:alert(1))'}}
    response = await client.post('/api/design-board', json={'workspace': str(client.workspace), 'action': 'patch', 'expected_revision': 1, 'operations': [operation]})
    assert response.status_code == 400
    assert (await client.get('/api/design-board')).json() == initial
