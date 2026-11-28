"""Real authenticated HTTP boundaries for board recovery and reuse."""
import copy
import json

import pytest

from dream.gui.design_board import DesignBoardStore, template_document
from dream.gui.design_board_routes import MAX_REQUEST_BYTES
from test_design_board_routes import client as isolated_client

client = isolated_client


def request(client, action, revision=0, **fields):
    return {'action': action, 'workspace': str(client.workspace), 'expected_revision': revision, **fields}


async def test_import_preview_initial_and_replace_are_revision_checked(client):
    document = template_document('blank')
    response = await client.post('/api/design-board', json=request(client, 'import_preview', document=document))
    assert response.status_code == 200
    assert response.json()['import_preview']['artboard_count'] == 1
    assert (await client.get('/api/design-board')).json()['board'] is None
    response = await client.post('/api/design-board', json=request(client, 'import', document=document))
    assert response.status_code == 200
    assert response.json()['board']['revision'] == 1
    document['title'] = 'Replacement'
    changed = await client.post('/api/design-board', json=request(client, 'import', 1, document=document))
    assert changed.status_code == 200
    assert (await client.post('/api/design-board', json=request(client, 'import', 1, document=document))).status_code == 409
    undone = await client.post('/api/design-board', json=request(client, 'undo', 2))
    assert undone.json()['board']['title'] == 'Untitled board'


@pytest.mark.parametrize('action,fields', [
    ('import', {'document': template_document('blank')}),
    ('import_preview', {'document': template_document('blank')}),
    ('template_save', {'name': 'Card'}), ('template_insert', {'template_id': 'x'}),
    ('template_delete', {'template_id': 'x'}), ('style_save', {'name': 'Heading', 'style': {'fontSize': 24}}),
    ('style_apply', {'template_id': 'x', 'target_ids': ['x']}),
    ('review', {}), ('review_keep', {}), ('review_revert', {}),
])
async def test_every_new_action_enforces_auth_origin_workspace_and_fields(client, action, fields):
    payload = request(client, action, **fields)
    for headers, status in [({'x-dream-token': ''}, 401), ({'origin': 'https://other.example'}, 403)]:
        assert (await client.post('/api/design-board', json=payload, headers=headers)).status_code == status
    assert (await client.post('/api/design-board', json={**payload, 'workspace': '/elsewhere'})).status_code == 409
    assert (await client.post('/api/design-board', json={**payload, 'unknown': 1})).status_code == 400
    assert (await client.post('/api/design-board', json={**payload, 'expected_revision': True})).status_code == 400
    assert (await client.get('/api/design-board')).json()['board'] is None


async def test_library_and_model_review_http_roundtrip(client):
    await client.post('/api/design-board', json=request(client, 'create', template='lucid'))
    response = await client.post('/api/design-board', json=request(client, 'template_save', 1,
                                                                  name='Identity', target_ids=['agent-1-header']))
    assert response.status_code == 200
    entry = response.json()['library'][0]
    response = await client.post('/api/design-board', json=request(client, 'template_insert', 2,
                                                                  template_id=entry['id'], parent_id='agent-2'))
    assert response.status_code == 200
    assert response.json()['inserted_ids']
    response = await client.post('/api/design-board', json=request(client, 'patch', 3,
            operations=[{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Model proposal'}]))
    assert response.json()['model_review']['revision'] == 4
    review = await client.post('/api/design-board', json=request(client, 'review', 4))
    assert review.json()['review']['before']['revision'] == 3
    assert review.json()['board']['revision'] == 4
    kept = await client.post('/api/design-board', json=request(client, 'review_keep', 4))
    assert kept.json()['model_review'] is None
    assert (await client.post('/api/design-board', json=request(client, 'review_revert', 5))).status_code == 409
    deleted = await client.post('/api/design-board', json=request(client, 'template_delete', 5, template_id=entry['id']))
    assert deleted.json()['library'] == []


@pytest.mark.parametrize('content', [b'{', b'[]', b'<html></html>',
    b'{"action":"import","action":"save"}', b'{"document":NaN}', b'{"document":Infinity}'])
async def test_strict_json_refuses_duplicate_fields_executable_and_nonfinite_inputs(client, content):
    assert (await client.post('/api/design-board', content=content)).status_code == 400
    assert (await client.get('/api/design-board')).json()['board'] is None


async def test_import_size_workspace_race_and_disk_failure_preserve_state(client, tmp_path, monkeypatch):
    initial = (await client.post('/api/design-board', json=request(client, 'create', template='blank'))).json()
    response = await client.post('/api/design-board', content=b' ' * (MAX_REQUEST_BYTES + 1))
    assert response.status_code == 413
    replacement = tmp_path / 'other'
    replacement.mkdir()
    document = copy.deepcopy(initial['board'])
    document['title'] = 'Never saved'
    async def chunks():
        yield json.dumps(request(client, 'import', 1, document=document)).encode()
        client.server.workspace = replacement
    assert (await client.post('/api/design-board', content=chunks())).status_code == 409
    client.server.workspace = client.workspace
    assert (await client.get('/api/design-board')).json() == initial
    def fail(*args):
        raise OSError('private fixture storage failure')
    monkeypatch.setattr(DesignBoardStore, '_write', fail)
    response = await client.post('/api/design-board', json=request(client, 'import', 1, document=document))
    assert response.status_code == 400
    assert (await client.get('/api/design-board')).json() == initial


async def test_near_limit_multibyte_recovery_roundtrips_through_transport(client):
    from dream.gui.design_board import MAX_DOCUMENT_BYTES, _json_bytes
    from dream.gui.design_board_exchange import MAX_EXCHANGE_BYTES

    document = template_document('blank')
    children = document['artboards'][0]['children']
    for index in range(26):
        children.append({'id': f'text-{index}', 'type': 'text', 'name': 'Text', 'locked': False,
                         'style': {}, 'text': 'é' * 4800})
    for index in range(2):
        children.append({'id': f'choice-{index}', 'type': 'control', 'name': 'Choice', 'locked': False,
                         'style': {}, 'control': {'kind': 'select', 'label': 'Choice',
                         'options': [{'label': 'One', 'value': 'one'}]}})
    size = len(_json_bytes(document))
    remaining = MAX_DOCUMENT_BYTES - size - 128
    for child in children[:26]:
        padding = min(remaining, 10000 - len(child['text']))
        child['text'] += 'a' * padding
        remaining -= padding
    assert remaining == 0
    drafts = [{'node_id': f'choice-{index}', 'options_text': 'é' * 16300} for index in range(2)]
    envelope = {'recovery_format': 'dream-design-board-recovery-v1', 'board': document,
                'unapplied_option_drafts': drafts}
    assert MAX_EXCHANGE_BYTES - 1024 < len(_json_bytes(envelope)) <= MAX_EXCHANGE_BYTES
    raw = json.dumps(request(client, 'import', document=envelope), ensure_ascii=False, separators=(',', ':')).encode()
    assert len(raw) <= MAX_REQUEST_BYTES
    response = await client.post('/api/design-board', content=raw)
    assert response.status_code == 200, response.text
    assert response.json()['unapplied_option_drafts'] == drafts
    expected = {**document, 'revision': 1}
    assert response.json()['board'] == expected
