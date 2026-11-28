"""Reusable and model-added objects remain movable on imported free-layout slides."""
import copy

import pytest

from dream.gui.design_board import DesignBoardStore


@pytest.fixture
def placement(tmp_path):
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    store = DesignBoardStore(workspace, tmp_path / 'private')
    board = store.create('lucid', 0)['board']
    board['artboards'][1]['layout'] = 'free'
    store.save(board, 1)
    return store


def find(store, identifier):
    from dream.gui.design_board import _objects
    return _objects(store.state()['board'])[identifier][0]


def test_component_and_template_insertions_get_frames_in_free_destination(placement):
    store = placement
    source = copy.deepcopy(find(store, 'agent-1-title'))
    state = store.component_save('Heading', source['id'], 2)
    component_id = state['library'][0]['id']
    state = store.component_insert(component_id, 'agent-2', 3)
    instance = find(store, state['inserted_ids'][0])
    assert instance['frame']['width'] > 0 and instance['frame']['height'] > 0
    assert instance['text'] == source['text'] and instance['style']['fontSize'] == source['style']['fontSize']
    saved = store.template_save('Heading copy', 4, [source['id']])
    entry = next(item for item in saved['library'] if item['kind'] == 'board')
    state = store.template_insert(entry['id'], 5, 'agent-2')
    inserted = find(store, state['inserted_ids'][0])
    assert inserted['frame']['x'] != instance['frame']['x']
    assert 'component' not in inserted
    assert store.undo(6)['board']['artboards'][1]['children'][-1]['id'] == instance['id']


def test_flow_destinations_and_existing_frames_are_preserved(placement):
    store = placement
    board = store.state()['board']
    source = find(store, 'agent-1-title')
    source['frame'] = {'x': -10, 'y': 8, 'width': 300, 'height': 70}
    board['artboards'][0]['children'][0]['children'][1] = source
    store.save(board, 2)
    saved = store.template_save('Positioned heading', 3, [source['id']])
    state = store.template_insert(saved['library'][0]['id'], 4, 'agent-2')
    assert find(store, state['inserted_ids'][0])['frame'] == source['frame']
    unframed = {'id': 'model-heading', 'type': 'text', 'name': 'Heading', 'locked': False,
                'style': {'fontSize': 20}, 'text': 'Another heading'}
    store.patch([{'op': 'add_node', 'parent_id': 'agent-1-header', 'node': unframed}], 5)
    assert 'frame' not in find(store, unframed['id'])


def test_model_addition_on_free_slide_preserves_unrelated_nodes_and_locks(placement):
    store = placement
    before = store.state()['board']['artboards'][1]['children']
    node = {'id': 'new-heading', 'type': 'text', 'name': 'Heading', 'locked': False,
            'style': {'width': 200, 'height': 60, 'color': '#ffffff'}, 'text': 'New heading'}
    result = store.patch([{'op': 'add_node', 'parent_id': 'agent-2', 'node': node}], 2)
    assert result['board']['artboards'][1]['children'][:-1] == before
    inserted = find(store, node['id'])
    assert inserted['frame']['width'] == 200 and inserted['frame']['height'] == 60
    assert 'width' not in inserted['style'] and 'height' not in inserted['style']
    assert inserted['style']['color'] == '#ffffff'


@pytest.mark.parametrize('node', [None, [], {},
    {'id': 'broken', 'type': 'text', 'name': 'Broken', 'locked': False, 'text': 'Keep me',
     'style': {'width': 'url(bad)'}},
    {'id': 'broken', 'type': 'text', 'name': 'Broken', 'locked': False, 'text': 'Keep me',
     'style': {'height': float('nan')}},
])
def test_free_placement_does_not_normalize_away_invalid_model_input(placement, node):
    from dream.gui.design_board import BoardError
    store = placement
    before = store.path.read_bytes()
    with pytest.raises(BoardError):
        store.patch([{'op': 'add_node', 'parent_id': 'agent-2', 'node': node}], 2)
    assert store.path.read_bytes() == before
