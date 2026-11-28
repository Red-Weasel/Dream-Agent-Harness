"""Studio HTTP contracts exercise authentication, revisions and transaction recovery."""
import copy

import pytest

from test_design_board_routes import client as isolated_client

client = isolated_client


async def post(client, action_name, revision, **fields):
    return await client.post('/api/design-board', json={'workspace': str(client.workspace),
        'action': action_name, 'expected_revision': revision, **fields})


async def test_version_http_compare_restore_delete_and_stale_retry(client):
    original = (await post(client, 'create', 0, template='blank')).json()['board']
    saved = await post(client, 'version_save', 1, name='Baseline')
    assert saved.status_code == 200
    version = saved.json()['versions'][0]
    document = saved.json()['board']
    document['title'] = 'New title'
    assert (await post(client, 'save', 2, document=document)).status_code == 200
    comparison = await post(client, 'version_compare', 3, version_id=version['id'])
    assert comparison.json()['version_review']['before'] == original
    assert comparison.json()['version_review']['after']['title'] == 'New title'
    restored = await post(client, 'version_restore', 3, version_id=version['id'])
    assert restored.json()['board']['title'] == original['title']
    assert (await post(client, 'version_restore', 3, version_id=version['id'])).status_code == 409
    assert (await post(client, 'undo', 4)).json()['board']['title'] == 'New title'
    assert (await post(client, 'version_delete', 5, version_id=version['id'])).json()['versions'] == []


async def test_components_http_insert_sync_detach_and_strict_fields(client):
    initial = (await post(client, 'create', 0, template='lucid')).json()
    saved = await post(client, 'component_save', 1, name='Heading', target_id='agent-1-title')
    assert saved.status_code == 200, saved.text
    component_id = saved.json()['library'][0]['id']
    inserted = await post(client, 'component_insert', 2, component_id=component_id,
                          parent_id=initial['board']['artboards'][0]['id'])
    assert inserted.status_code == 200, inserted.text
    identifier = inserted.json()['inserted_ids'][0]
    synced = await post(client, 'component_sync', 3, target_ids=[identifier])
    assert synced.status_code == 200
    revision = synced.json()['board']['revision']
    assert (await post(client, 'component_sync', revision, target_ids=[identifier], execute=True)).status_code == 400
    detached = await post(client, 'component_detach', revision, target_ids=[identifier])
    assert detached.status_code == 200
    assert 'component' not in detached.json()['board']['artboards'][0]['children'][-1]


@pytest.mark.parametrize('name,fields', [('version_save', {'name': 'Saved'}),
    ('component_save', {'name': 'Saved', 'target_id': 'agent-1-title'}),
    ('append_document', {'document': {}}), ('source_apply', {'node_id': 'x', 'confirmed': True}),
    ('source_restore', {'node_id': 'x', 'confirmed': True})])
async def test_studio_actions_require_auth_and_same_origin(client, name, fields):
    request = {'workspace': str(client.workspace), 'action': name, 'expected_revision': 0, **fields}
    assert (await client.post('/api/design-board', json=request, headers={'x-dream-token': ''})).status_code == 401
    assert (await client.post('/api/design-board', json=request, headers={'origin': 'https://foreign.example'})).status_code == 403
    assert (await client.get('/api/design-board')).json()['board'] is None


async def test_isolated_preview_explicitly_disables_source_apply_and_restore(client):
    client.server._design_source_apply = False
    initial = (await post(client, 'create', 0, template='blank')).json()
    assert initial['capabilities'] == {'source_apply': False}
    for name in ('source_apply', 'source_restore'):
        response = await post(client, name, 1, node_id='x', confirmed=True)
        assert response.status_code == 400
        assert 'disabled' in response.json()['error']
    assert (await client.get('/api/design-board')).json() == initial


async def test_append_document_and_local_checks_are_revision_fenced(client):
    from dream.gui.design_board import template_document
    document = template_document('blank')
    first = await post(client, 'append_document', 0, document=document)
    assert first.status_code == 200, first.text
    saved = copy.deepcopy(first.json())
    saved.pop('inserted_ids')
    assert (await post(client, 'design_check', 1, breakpoint='phone')).status_code == 200
    assert (await post(client, 'design_check', 1, breakpoint=[])).status_code == 400
    assert (await post(client, 'append_document', 0, document=document)).status_code == 409
    assert (await client.get('/api/design-board')).json() == saved
