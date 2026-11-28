"""Saved shape labels and inert annotations remain revisioned and recoverable."""
import copy

import pytest

from dream.gui.design_board import BoardError, DesignBoardStore, validate_document


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    return DesignBoardStore(workspace, root=tmp_path / 'state')


def shape(identifier='shape', **extra):
    return {'id': identifier, 'type': 'shape', 'name': 'Card label', 'locked': False,
            'style': {'background': '#554477', 'fontSize': 20}, **extra}


def mark(identifier='mark', kind='pen', **extra):
    return {'id': identifier, 'type': kind, 'points': [[-12.5, 9], [42, 91.25]],
            'color': '#ef8abe', 'width': 3, **extra}


def test_shape_text_and_markup_save_reopen_undo_redo(store):
    old = store.create('blank', 0)['board']
    document = copy.deepcopy(old)
    artboard = document['artboards'][0]
    artboard['children'] = [shape(text='Build a better card')]
    artboard['markup'] = [mark(f'mark-{kind}', kind, node_id='shape')
                          for kind in ('pen', 'arrow', 'rectangle', 'highlight')]
    document['notes'] = [{'id': 'note', 'artboard_id': artboard['id'], 'node_id': 'shape',
                          'text': 'Make this heading clearer.', 'x': -20.5, 'y': 140}]
    state = store.save(document, 1)
    reopened = DesignBoardStore(store.workspace, root=store.root)
    assert reopened.state() == state
    restored = reopened.undo(2)
    assert restored['board'] == dict(old, revision=3)
    assert 'markup' not in restored['board']['artboards'][0]
    redone = reopened.redo(3)
    assert redone['board'] == dict(state['board'], revision=4)


def test_model_can_set_shape_text_preserving_markups_and_notes(store):
    document = store.create('blank', 0)['board']
    board = document['artboards'][0]
    board['children'] = [shape()]
    board['markup'] = [mark(node_id='shape', locked=True)]
    document['notes'] = [{'id': 'note', 'artboard_id': board['id'], 'node_id': 'shape', 'text': 'Wording'}]
    store.save(document, 1)
    result = store.patch([{'op': 'set_text', 'id': 'shape', 'text': 'Updated label'},
                          {'op': 'set_style', 'id': 'shape', 'style': {'fontSize': 24}}], 2)['board']
    assert result['artboards'][0]['children'][0]['text'] == 'Updated label'
    assert result['artboards'][0]['markup'] == board['markup']
    assert result['notes'] == document['notes']
    result['artboards'][0]['children'][0]['locked'] = True
    locked = store.save(result, 3)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'set_text', 'id': 'shape', 'text': 'Not allowed'}], 4)
    assert store.state() == locked


def test_remove_subtree_strips_attached_notes_and_markup_only(store):
    document = store.create('blank', 0)['board']
    board = document['artboards'][0]
    board['children'] = [{'id': 'group', 'type': 'group', 'name': 'Group', 'locked': False,
                          'style': {}, 'children': [shape()]}]
    board['markup'] = [mark('attached', node_id='shape'), mark('group-mark', node_id='group'), mark('unattached')]
    document['notes'] = [{'id': 'note', 'artboard_id': board['id'], 'node_id': 'shape', 'text': 'Attached'},
                         {'id': 'board-note', 'artboard_id': board['id'], 'text': 'Whole artboard', 'x': 1, 'y': 2}]
    state = store.save(document, 1)
    result = store.patch([{'op': 'remove_node', 'id': 'group'}], 2)['board']
    assert result['artboards'][0]['children'] == []
    assert result['artboards'][0]['markup'] == [mark('unattached')]
    assert result['notes'] == [document['notes'][1]]
    assert store.undo(3)['board'] == dict(state['board'], revision=4)


def test_locked_attached_markup_prevents_subtree_removal_atomically(store):
    document = store.create('blank', 0)['board']
    board = document['artboards'][0]
    board['children'] = [{'id': 'group', 'type': 'group', 'name': 'Group', 'locked': False,
                          'style': {}, 'children': [shape(text='Original')]}]
    board['markup'] = [mark(node_id='shape', locked=True)]
    state = store.save(document, 1)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'set_text', 'id': 'shape', 'text': 'Not committed'},
                     {'op': 'remove_node', 'id': 'group'}], 2)
    assert store.state() == state


@pytest.mark.parametrize('changes', [
    {'type': 'script'}, {'type': []}, {'unknown': 1}, {'locked': 1},
    {'color': 'url(https://example.test)'}, {'width': True}, {'width': 0}, {'width': 25},
    {'width': float('nan')}, {'points': []}, {'points': [[0, 0]]}, {'points': '0,0'},
    {'points': [[1, 2, 3], [3, 4]]}, {'points': [[True, 0], [2, 3]]},
    {'points': [[float('inf'), 0], [2, 3]]}, {'points': [[8193, 0], [2, 3]]},
    {'points': [[0, -8193], [2, 3]]}, {'points': [[0, 0]] * 513},
    {'type': 'arrow', 'points': [[0, 0], [1, 1], [2, 2]]},
    {'type': 'rectangle', 'points': [[0, 0], [1, 1], [2, 2]]},
    {'type': 'highlight', 'points': [[0, 0], [1, 1], [2, 2]]},
    {'id': 'shape'}, {'node_id': []}, {'node_id': 'missing'},
])
def test_invalid_markup_never_changes_state(store, changes):
    state = store.create('blank', 0)
    document = copy.deepcopy(state['board'])
    document['artboards'][0]['children'] = [shape()]
    document['artboards'][0]['markup'] = [mark(**changes)]
    with pytest.raises(BoardError):
        store.save(document, 1)
    assert store.state() == state


@pytest.mark.parametrize('changes', [
    {'x': 1}, {'y': 2}, {'x': True, 'y': 2}, {'x': None, 'y': 0},
    {'x': 0, 'y': float('nan')}, {'x': -8193, 'y': 0}, {'x': 0, 'y': 8193},
])
def test_pin_coordinates_are_paired_finite_and_bounded(store, changes):
    state = store.create('blank', 0)
    document = copy.deepcopy(state['board'])
    document['notes'] = [{'id': 'note', 'artboard_id': 'artboard-1', 'text': 'Pin', **changes}]
    with pytest.raises(BoardError):
        store.save(document, 1)
    assert store.state() == state


def test_markup_ids_are_global_and_targets_cannot_cross_artboards(store):
    document = store.create('lucid', 0)['board']
    first, second = document['artboards'][:2]
    first['markup'] = [mark(node_id=second['children'][0]['id'])]
    with pytest.raises(BoardError):
        validate_document(document)
    first['markup'] = [mark()]
    second['markup'] = [mark()]
    with pytest.raises(BoardError):
        validate_document(document)
    second['markup'] = []
    document['notes'] = [{'id': 'mark', 'artboard_id': first['id'], 'text': 'Collision'}]
    with pytest.raises(BoardError):
        validate_document(document)


def test_total_marks_and_document_bytes_are_bounded(store):
    document = store.create('lucid', 0)['board']
    document['artboards'][0]['markup'] = [mark(f'first-{i}') for i in range(100)]
    document['artboards'][1]['markup'] = [mark(f'second-{i}') for i in range(100)]
    validate_document(document)
    document['artboards'][1]['markup'].append(mark('too-many'))
    with pytest.raises(BoardError, match='200'):
        validate_document(document)
    document['artboards'][1]['markup'].pop()
    for item in document['artboards'][0]['markup']:
        item['points'] = [[8191.125, -8191.125]] * 512
    with pytest.raises(BoardError, match='256 KiB'):
        validate_document(document)


@pytest.mark.parametrize('extra', [{'text': None}, {'text': 'x' * 10001}, {'children': []}])
def test_shape_text_is_optional_bounded_and_has_no_children(store, extra):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [shape(**extra)]
    with pytest.raises(BoardError):
        store.save(document, 1)


def test_reference_markup_and_code_like_note_are_inert(store):
    document = store.create('blank', 0)['board']
    board = document['artboards'][0]
    board['reference'] = {'key': 'ref', 'kind': 'image', 'title': 'Reference'}
    board['markup'] = [mark(kind='highlight')]
    document['notes'] = [{'id': 'note', 'artboard_id': board['id'], 'text': '<script>alert(1)</script>', 'x': 3, 'y': 4}]
    state = store.save(document, 1)
    assert state['board']['notes'][0]['text'] == '<script>alert(1)</script>'
    assert DesignBoardStore(store.workspace, store.root).state() == state
