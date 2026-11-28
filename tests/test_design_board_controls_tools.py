"""Saved website controls share the model/manual revision and permission contract."""
from types import SimpleNamespace

from dream.tools import context
from dream.tools.design_tools import edit_design_board, read_design_board
from test_design_board_controls import control
from test_design_board_tools import board as _board, decoded

board = _board


async def test_model_reads_manual_control_and_patches_defaults_without_losing_feedback(board):
    store, workspace, document = board
    artboard = document['artboards'][0]
    node = control(value='build', help='Owner guidance')
    node['style']['color'] = '#ff88aa'
    artboard['children'].append(node)
    document['notes'] = [{'id': 'note', 'artboard_id': artboard['id'], 'node_id': node['id'],
                          'text': 'Keep the pink color; choose reviewer by default.'}]
    artboard['markup'] = [{'id': 'mark', 'type': 'arrow', 'node_id': node['id'],
                           'points': [[0, 0], [20, 20]], 'color': '#ff88aa', 'width': 2}]
    manual = store.save(document, document['revision'])['board']
    events = []
    with context.bind_context(SimpleNamespace(workspace=workspace, emit=events.append)):
        observed = decoded(await read_design_board.handler({'node_id': node['id']}))
        assert observed['node']['control']['value'] == 'build'
        assert observed['notes'] == manual['notes']
        assert observed['markup'] == artboard['markup']
        result = decoded(await edit_design_board.handler({'expected_revision': observed['revision'],
            'operations': [{'op': 'set_control', 'id': node['id'],
                            'control': {'label': 'Review role', 'value': 'review'}}]}))
        updated = decoded(await read_design_board.handler({'node_id': node['id']}))
        assert updated['node']['control'] == dict(node['control'], label='Review role', value='review')
        assert updated['node']['style'] == node['style']
        assert updated['notes'] == manual['notes']
        assert updated['markup'] == artboard['markup']
        stale = await edit_design_board.handler({'expected_revision': manual['revision'],
            'operations': [{'op': 'set_control', 'id': node['id'], 'control': {'value': 'build'}}]})
        assert stale['is_error']
    assert len(events) == 1 and events[0].kind == 'design_board'
    assert store.undo(result['revision'])['board'] == dict(manual, revision=result['revision'] + 1)


async def test_model_control_batch_rejects_executable_fields_and_locks_atomically(board):
    store, workspace, document = board
    document['artboards'][0]['children'].append(control())
    current = store.save(document, document['revision'])
    with context.bind_context(SimpleNamespace(workspace=workspace, emit=None)):
        result = await edit_design_board.handler({'expected_revision': current['board']['revision'], 'operations': [
            {'op': 'set_control', 'id': 'control', 'control': {'label': 'Must not save'}},
            {'op': 'set_control', 'id': 'control', 'control': {'onclick': 'run_bash(example)'}},
        ]})
        assert result['is_error']
        assert store.state() == current
        current['board']['artboards'][0]['children'][-1]['locked'] = True
        locked = store.save(current['board'], current['board']['revision'])
        result = await edit_design_board.handler({'expected_revision': locked['board']['revision'], 'operations': [
            {'op': 'set_control', 'id': 'control', 'control': {'value': 'review'}},
        ]})
        assert result['is_error']
        assert store.state() == locked
