"""Portable media moves between authorized workspaces without sharing private assets."""
import base64
import io
import json
import zipfile

from PIL import Image
import pytest

from dream.gui.design_board import DesignBoardStore
from test_design_board_routes import client as _client

client = _client


async def post(client, action, revision, **fields):
    return await client.post('/api/design-board', json={
        'workspace': str(client.server.workspace), 'action': action,
        'expected_revision': revision, **fields})


def query(client, revision=1):
    return {'workspace': str(client.server.workspace), 'expected_revision': revision}


async def test_portable_route_cross_workspace_media_roundtrip_is_explicit_and_undoable(client, tmp_path):
    source = client.workspace
    assert (await post(client, 'create', 0, template='blank')).status_code == 200
    buffer = io.BytesIO()
    Image.new('RGB', (40, 30), '#88aa44').save(buffer, format='PNG')
    file_response = await client.post('/api/design-board/files/preview', json={
        'workspace': str(source), 'filename': 'sample.png',
        'content_base64': base64.b64encode(buffer.getvalue()).decode()})
    assert file_response.status_code == 200, file_response.text
    imported = file_response.json()
    inserted = await post(client, 'append_document', 1, document=imported['document'])
    assert inserted.status_code == 200
    before = DesignBoardStore(source).path.read_bytes()
    bundle = await client.get('/api/design-board/bundle', params=query(client, 2))
    assert bundle.status_code == 200, bundle.text
    assert bundle.headers['content-type'] == 'application/zip'
    assert 'attachment' in bundle.headers['content-disposition']
    assert bundle.headers['cache-control'] == 'no-store'
    with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
        assert set(archive.namelist()) == {'board.json', 'manifest.json',
                                           'assets/' + imported['assets'][0]['id'] + '.png'}
        assert 'workspace' not in json.loads(archive.read('manifest.json'))
    assert DesignBoardStore(source).path.read_bytes() == before

    destination = tmp_path / 'destination'
    destination.mkdir()
    client.server.workspace = destination
    identifier = imported['assets'][0]['id']
    denied = await client.get('/api/design-board/assets/' + identifier,
                              params={'workspace': str(destination)})
    assert denied.status_code == 400
    preview = await client.post('/api/design-board/files/preview', json={
        'workspace': str(destination), 'filename': 'saved.dreamboard',
        'content_base64': base64.b64encode(bundle.content).decode()})
    assert preview.status_code == 200, preview.text
    assert (await client.get('/api/design-board')).json()['board'] is None
    inserted = await post(client, 'append_document', 0, document=preview.json()['document'])
    assert inserted.status_code == 200
    assert len(inserted.json()['board']['artboards']) == 2
    asset = await client.get('/api/design-board/assets/' + identifier,
                             params={'workspace': str(destination)})
    assert asset.status_code == 200
    assert Image.open(io.BytesIO(asset.content)).size == (40, 30)
    # A first import creates a workspace board; a subsequent import is undoable.
    appended = await post(client, 'append_document', 1, document=preview.json()['document'])
    assert appended.status_code == 200
    assert len(appended.json()['board']['artboards']) == 4
    assert len((await post(client, 'undo', 2)).json()['board']['artboards']) == 2
    assert DesignBoardStore(source).path.read_bytes() == before


@pytest.mark.parametrize('headers,status', [({'x-dream-token': ''}, 401),
    ({'origin': 'https://foreign.example'}, 403), ({'sec-fetch-site': 'cross-site'}, 403)])
async def test_portable_route_keeps_authorization_origin_and_no_state_side_effects(client, headers, status):
    response = await client.get('/api/design-board/bundle', params=query(client), headers=headers)
    assert response.status_code == status
    assert (await client.get('/api/design-board')).json()['board'] is None


async def test_portable_route_refuses_stale_invalid_and_missing_selection(client):
    await post(client, 'create', 0, template='blank')
    for params, status in [({}, 400), ({'workspace': str(client.workspace)}, 400),
                           ({'workspace': '/other', 'expected_revision': 1}, 409),
                           (query(client, '1.0'), 400), (query(client, 0), 409),
                           ([('workspace', str(client.workspace)), ('expected_revision', '1'),
                             ('expected_revision', '2')], 400)]:
        response = await client.get('/api/design-board/bundle', params=params)
        assert response.status_code == status, response.text
    assert (await client.get('/api/design-board')).json()['board']['revision'] == 1


async def test_portable_export_refuses_workspace_switch_during_assembly(client, tmp_path, monkeypatch):
    from dream.gui import design_board_bundle
    await post(client, 'create', 0, template='blank')
    destination = tmp_path / 'destination'
    destination.mkdir()
    original = design_board_bundle.export_bundle
    def switched(*args):
        result = original(*args)
        client.server.workspace = destination
        return result
    monkeypatch.setattr(design_board_bundle, 'export_bundle', switched)
    response = await client.get('/api/design-board/bundle', params=query(client))
    assert response.status_code == 409
    assert (await client.get('/api/design-board')).json()['board'] is None
