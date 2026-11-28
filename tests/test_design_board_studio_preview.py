"""Studio media and source review remain inside the owned model-free preview."""
import base64
import io

from PIL import Image

from test_design_board_preview import authorize, preview as _preview

preview = _preview


async def test_preview_imported_assets_stay_inside_preview_state(preview):
    client, store, owner = preview
    await authorize(client)
    image = io.BytesIO()
    Image.new('RGB', (20, 10), '#8877aa').save(image, format='PNG')
    original = store.path.read_bytes()
    result = await client.post('/api/design-board/files/preview', json={
        'workspace': str(store.workspace), 'filename': 'sample.png',
        'content_base64': base64.b64encode(image.getvalue()).decode()})
    assert result.status_code == 200, result.text
    identifier = result.json()['assets'][0]['id']
    response = await client.get('/api/design-board/assets/' + identifier,
                                params={'workspace': str(store.workspace)})
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/png'
    assert Image.open(io.BytesIO(response.content)).size == (20, 10)
    assert not owner.exists()
    assert store.path.read_bytes() == original
    assert list((store.workspace.parent / 'assets').rglob('*.asset'))


async def test_preview_source_diff_and_history_are_read_only_apply_is_refused(preview):
    client, store, owner = preview
    await authorize(client)
    source = store.workspace / 'card.js'
    source.write_text('export const title = "Builder";\n')
    common = {'workspace': str(store.workspace), 'node_id': 'agent-1-title'}
    bound = await client.post('/api/design-board', json={**common, 'action': 'source_bind',
        'expected_revision': store.state()['board']['revision'], 'binding': {
            'path': 'card.js', 'component': 'Card', 'property': 'text',
            'match': '"Builder"', 'format': 'js-string'}})
    assert bound.status_code == 200, bound.text
    assert bound.json()['capabilities']['source_apply'] is False
    revision = bound.json()['board']['revision']
    proposal = await client.post('/api/design-board', json={**common, 'action': 'source_proposal',
                                                           'expected_revision': revision})
    assert proposal.status_code == 200
    history = await client.post('/api/design-board', json={**common, 'action': 'source_history',
                                                          'expected_revision': revision})
    assert history.status_code == 200 and history.json()['source_history']['backups'] == []
    original = source.read_bytes()
    refused = await client.post('/api/design-board', json={**common, 'action': 'source_apply',
        'expected_revision': revision, 'confirmed': True,
        'source_sha256': proposal.json()['source_proposal']['source_sha256']})
    assert refused.status_code == 400 and 'disabled' in refused.json()['error']
    assert source.read_bytes() == original and not owner.exists()
