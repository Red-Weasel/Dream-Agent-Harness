"""Real ASGI file-upload and private-asset boundaries with synthetic images."""
import asyncio
import base64
from contextlib import suppress
import io
import json
from types import SimpleNamespace

import httpx
from PIL import Image
import pytest
from starlette.applications import Starlette

from dream.gui.design_board_files import BoardFileStore, file_routes


@pytest.fixture
async def client(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    server = SimpleNamespace(workspace=workspace)
    server._workspace = lambda: server.workspace
    server._authorized = lambda request: request.headers.get('x-dream-token') == 'test-token'
    factory = lambda workspace: BoardFileStore(workspace, tmp_path / 'assets')  # noqa: E731
    app = Starlette(routes=file_routes(server, store_factory=factory))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as session:
        session.headers['x-dream-token'] = 'test-token'
        session.workspace = workspace
        session.server = server
        session.factory = factory

        async def tick():
            while True:
                await asyncio.sleep(0.01)
        heartbeat = asyncio.create_task(tick())
        try:
            yield session
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat


def payload(client, **kwargs):
    stream = io.BytesIO()
    Image.new('RGB', (40, 30), 'purple').save(stream, format='PNG')
    return {'workspace': str(client.workspace), 'filename': 'picture.png',
            'content_base64': base64.b64encode(stream.getvalue()).decode(), **kwargs}


def query(client):
    return {'workspace': str(client.workspace)}


async def test_upload_preview_list_fetch_roundtrip(client):
    reply = await client.post('/api/design-board/files/preview', json=payload(client))
    assert reply.status_code == 200, reply.text
    imported = reply.json()
    asset_id = imported['assets'][0]['id']
    assert imported['document']['artboards'][0]['children'][0]['image']['asset_id'] == asset_id
    listing = await client.get('/api/design-board/assets', params=query(client))
    assert listing.json()['assets'] == imported['assets']
    response = await client.get('/api/design-board/assets/' + asset_id, params=query(client))
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/png'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['content-security-policy'] == "default-src 'none'; sandbox"
    assert response.headers['cross-origin-resource-policy'] == 'same-origin'
    assert response.content.startswith(b'\x89PNG')
    assert not list(client.workspace.iterdir())


@pytest.mark.parametrize('headers,status', [({'x-dream-token': ''}, 401),
                                          ({'origin': 'https://other.invalid'}, 403),
                                          ({'origin': 'null'}, 403),
                                          ({'sec-fetch-site': 'cross-site'}, 403)])
async def test_every_route_requires_auth_and_origin(client, headers, status):
    assert (await client.post('/api/design-board/files/preview', json=payload(client), headers=headers)).status_code == status
    for path in ('/api/design-board/assets', '/api/design-board/assets/' + '0' * 64,
                 '/api/design-board/files/capabilities'):
        assert (await client.get(path, params=query(client), headers=headers)).status_code == status
    assert client.factory(client.workspace).list_assets() == {'assets': []}


async def test_query_token_cannot_authorize_asset_fetch(client):
    response = await client.get('/api/design-board/assets',
                               params={**query(client), 'token': 'test-token'}, headers={'x-dream-token': ''})
    assert response.status_code == 401


@pytest.mark.parametrize('update', [{'filename': '../image.png'}, {'content_base64': '!invalid'},
                                    {'content_base64': 22}, {'unexpected': True},
                                    {'selection': [True]}, {'filename': 'x.pptm'}, {'filename': None}])
async def test_invalid_payloads_do_not_create_assets(client, update):
    response = await client.post('/api/design-board/files/preview', json=payload(client, **update))
    assert response.status_code == 400
    assert client.factory(client.workspace).list_assets() == {'assets': []}


async def test_duplicate_json_fields_and_malformed_body(client):
    raw = json.dumps(payload(client))
    raw = raw[:-1] + ',"filename":"other.png"}'
    assert (await client.post('/api/design-board/files/preview', content=raw)).status_code == 400
    assert (await client.post('/api/design-board/files/preview', content=b'{')).status_code == 400
    assert (await client.post('/api/design-board/files/preview', json=[])).status_code == 400


async def test_stream_limit_stops_before_decoding(client, monkeypatch):
    import dream.gui.design_board_files as files
    monkeypatch.setattr(files, 'MAX_REQUEST_BYTES', 100)

    async def chunks():
        yield b' ' * 50
        yield b' ' * 51
    response = await client.post('/api/design-board/files/preview', content=chunks())
    assert response.status_code == 413
    assert client.factory(client.workspace).list_assets() == {'assets': []}


async def test_workspace_fenced_get_and_upload(client, tmp_path):
    assert (await client.get('/api/design-board/assets')).status_code == 409
    assert (await client.get('/api/design-board/files/capabilities', params={'workspace': '/other'})).status_code == 409
    assert (await client.post('/api/design-board/files/preview', json=payload(client, workspace='/other'))).status_code == 409
    other = tmp_path / 'other'
    other.mkdir()

    async def chunks():
        yield json.dumps(payload(client)).encode()
        client.server.workspace = other
    response = await client.post('/api/design-board/files/preview', content=chunks())
    assert response.status_code == 409
    assert client.factory(client.workspace).list_assets() == {'assets': []}
    assert client.factory(other).list_assets() == {'assets': []}


async def test_workspace_switch_during_decode_does_not_return_old_asset(client, tmp_path, monkeypatch):
    other = tmp_path / 'other'
    other.mkdir()
    original = BoardFileStore.import_file

    def switch_after_parse(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        client.server.workspace = other
        return result
    monkeypatch.setattr(BoardFileStore, 'import_file', switch_after_parse)
    response = await client.post('/api/design-board/files/preview', json=payload(client))
    assert response.status_code == 409
    assert client.factory(other).list_assets() == {'assets': []}
    assert len(client.factory(client.workspace).list_assets()['assets']) == 1


async def test_capabilities_empty_library_and_missing_workspace(client):
    response = await client.get('/api/design-board/files/capabilities', params=query(client))
    assert response.status_code == 200
    assert response.json()['selection_is_one_based'] is True
    assert any('pptx' in item['extensions'] for item in response.json()['formats'])
    assert (await client.get('/api/design-board/assets', params=query(client))).json() == {'assets': []}
    client.server.workspace = None
    assert (await client.get('/api/design-board/assets', params=query(client))).status_code == 400


async def test_asset_id_and_missing_asset_fail_closed(client):
    for asset_id in ('bad', '0' * 64, 'A' * 64):
        response = await client.get('/api/design-board/assets/' + asset_id, params=query(client))
        assert response.status_code == 400


def corrupt_deflate_archive(extension):
    """Synthetic ZIP whose first entry starts with reserved DEFLATE block type 3."""
    import zipfile
    output = io.BytesIO()
    names = ('manifest.json', 'board.json') if extension == 'dreamboard' else ('[Content_Types].xml', 'ppt/presentation.xml')
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, b'<root/>')
    data = bytearray(output.getvalue())
    name_length = int.from_bytes(data[26:28], 'little')
    extra_length = int.from_bytes(data[28:30], 'little')
    offset = 30 + name_length + extra_length
    data[offset] = (data[offset] & ~6) | 6
    return bytes(data)


@pytest.mark.parametrize('extension', ['dreamboard', 'pptx'])
async def test_corrupt_deflate_is_controlled_error_before_asset_write(client, extension):
    from dream.gui.design_board import BoardError
    content = corrupt_deflate_archive(extension)
    store = client.factory(client.workspace)
    with pytest.raises(BoardError, match='damaged|encrypted'):
        store.import_file(content, 'damaged.' + extension)
    assert store.list_assets() == {'assets': []}
    response = await client.post('/api/design-board/files/preview', json=payload(
        client, filename='damaged.' + extension, content_base64=base64.b64encode(content).decode()))
    assert response.status_code == 400
    assert 'damaged' in response.json()['error']
    assert store.list_assets() == {'assets': []}
