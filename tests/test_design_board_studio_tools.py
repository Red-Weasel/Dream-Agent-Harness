"""Models can inspect studio metadata and local checks without file or UI side effects."""
from types import SimpleNamespace

import pytest

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.design_tools import read_design_board
from test_design_board_tools import decoded


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(tmp_path)
    board = store.create('lucid', 0)['board']
    artboard = board['artboards'][0]
    artboard['layout'] = 'free'
    node = artboard['children'][0]['children'][1]
    node['frame'] = {'x': -5, 'y': 0, 'width': 180, 'height': 60}
    node['responsive'] = {'phone': {'fontSize': 18, 'color': '#777777'}}
    node['source_binding'] = {'path': 'missing.js', 'component': 'AgentCard'}
    store.save(board, board['revision'])
    return store, node['id']


async def test_checks_are_scoped_read_only_and_use_requested_breakpoint(studio):
    store, identifier = studio
    before = store.path.read_bytes()
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = decoded(await read_design_board.handler({
            'view': 'checks', 'node_id': identifier, 'breakpoint': 'phone',
            'expected_revision': store.state()['board']['revision']}))
    assert result['breakpoint'] == 'phone'
    assert any(item['code'] == 'outside-parent' for item in result['checks'])
    assert all(item['id'] == identifier for item in result['checks'])
    assert result['limitations'] and result['writes_source'] is False
    assert store.path.read_bytes() == before
    assert not (store.workspace / 'missing.js').exists()


async def test_implementation_outline_preserves_studio_metadata(studio):
    store, identifier = studio
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = decoded(await read_design_board.handler({
            'view': 'implementation', 'node_id': identifier}))['implementation']
    item = result['outline'][0]
    assert item['frame']['x'] == -5
    assert item['responsive']['phone']['fontSize'] == 18
    assert item['source_binding']['path'] == 'missing.js'
    assert result['design']['artboard']['layout'] == 'free'
    assert 'image bytes' in ' '.join(result['boundaries']).lower()


@pytest.mark.parametrize('extra', [
    {'view': 'checks', 'breakpoint': []},
    {'view': 'checks', 'breakpoint': 'small'},
    {'view': 'checks', 'annotation_id': 'x'},
    {'view': 'checks', 'expected_revision': True},
    {'view': 'checks', 'source_target': 'card.js'},
    {'view': 'design', 'breakpoint': 'phone'},
])
async def test_invalid_check_requests_are_errors_without_mutation(studio, extra):
    store, _ = studio
    before = store.path.read_bytes()
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = await read_design_board.handler(extra)
    assert result.get('is_error'), result
    assert store.path.read_bytes() == before
