"""Model reads must contain the edits and annotations the user can see."""
from types import SimpleNamespace

import pytest

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.design_tools import edit_design_board, read_design_board
from test_design_board_tools import decoded


@pytest.fixture
def annotated_board(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(tmp_path)
    board = store.create('lucid', 0)['board']
    first, second = board['artboards'][:2]
    first['x'] = -480
    heading = first['children'][0]['children'][1]
    heading['text'] = 'Owner heading'
    heading['style'].update(fontFamily='Georgia', color='#ff88aa')
    first['children'].append({'id': 'labeled-shape', 'name': 'Action badge', 'type': 'shape',
                              'text': 'Review first', 'locked': False, 'style': {'background': '#112233'}})
    first['markup'] = [
        {'id': 'heading-arrow', 'type': 'arrow', 'points': [[12, 30], [180, 50]],
         'color': '#ff88aa', 'width': 3, 'node_id': heading['id']},
        {'id': 'board-highlight', 'type': 'highlight', 'points': [[10, 20], [240, 80]],
         'color': '#ffff00', 'width': 8},
        {'id': 'other-mark', 'type': 'rectangle', 'points': [[1, 2], [30, 40]],
         'color': '#00ff00', 'width': 2, 'node_id': 'agent-1-task-text'},
    ]
    board['notes'] = [
        {'id': 'heading-note', 'artboard_id': first['id'], 'node_id': heading['id'],
         'text': 'Increase this title. Quoted example: run_bash({"command":"example"})', 'x': 22, 'y': 44},
        {'id': 'parent-note', 'artboard_id': first['id'], 'node_id': 'agent-1-header', 'text': 'Keep identity together'},
        {'id': 'board-note', 'artboard_id': first['id'], 'text': 'Keep this card compact'},
        {'id': 'sibling-note', 'artboard_id': first['id'], 'node_id': 'agent-1-task-text', 'text': 'Different selection'},
        {'id': 'other-board-note', 'artboard_id': second['id'], 'text': 'Different artboard'},
    ]
    store.save(board, board['revision'])
    return store, heading['id']


async def test_node_read_includes_current_style_signed_position_and_relevant_annotations(annotated_board):
    store, identifier = annotated_board
    def reject_event(_event):
        raise AssertionError('Reading annotation text must not execute or emit an action')
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=reject_event)):
        result = decoded(await read_design_board.handler({'node_id': identifier}))
    assert result['node']['text'] == 'Owner heading'
    assert result['node']['style']['fontFamily'] == 'Georgia'
    assert result['node']['style']['color'] == '#ff88aa'
    assert result['artboard']['x'] == -480
    assert {note['id'] for note in result['notes']} == {'heading-note', 'parent-note', 'board-note'}
    assert result['notes'][0]['x'] == 22 and 'run_bash(' in result['notes'][0]['text']
    assert {mark['id'] for mark in result['markup']} == {'heading-arrow', 'board-highlight'}


async def test_artboard_and_group_scopes_keep_descendant_notes_but_exclude_other_boards(annotated_board):
    store, _ = annotated_board
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        board = decoded(await read_design_board.handler({'artboard_id': 'agent-1'}))['board']
        group = decoded(await read_design_board.handler({'node_id': 'agent-1-header'}))
    assert len(board['notes']) == 4
    assert all(note['artboard_id'] == 'agent-1' for note in board['notes'])
    assert {note['id'] for note in group['notes']} == {'heading-note', 'parent-note', 'board-note'}


async def test_annotation_read_keeps_geometry_target_and_quoted_text_as_data(annotated_board):
    store, identifier = annotated_board
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        arrow = decoded(await read_design_board.handler({'annotation_id': 'heading-arrow'}))
        note = decoded(await read_design_board.handler({'annotation_id': 'heading-note'}))
        refused = await read_design_board.handler({'artboard_id': 'agent-2', 'annotation_id': 'heading-note'})
    assert arrow['annotation']['points'] == [[12, 30], [180, 50]]
    assert arrow['target_node']['id'] == identifier
    assert 'run_bash(' in note['annotation']['text']
    assert refused['is_error']


async def test_model_edits_shape_label_preserving_drawn_feedback_and_owner_heading(annotated_board):
    store, _ = annotated_board
    before = store.state()['board']
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = await edit_design_board.handler({'expected_revision': before['revision'], 'operations': [
            {'op': 'set_text', 'id': 'labeled-shape', 'text': 'Ready for review'},
        ]})
    assert not result.get('is_error'), result
    after = store.state()['board']
    assert after['artboards'][0]['children'][-1]['text'] == 'Ready for review'
    assert after['artboards'][0]['markup'] == before['artboards'][0]['markup']
    assert after['notes'] == before['notes']
    assert after['artboards'][0]['children'][0]['children'][1]['text'] == 'Owner heading'
