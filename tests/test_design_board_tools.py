"""A model edits the real saved document without replacing manual work."""
import json
from types import SimpleNamespace

import pytest

from dream import config
from dream.core import policy
from dream.tools import context
from dream.tools.design_tools import edit_design_board, read_design_board


def decoded(response):
    assert not response.get('is_error'), response
    return json.loads(response['content'][0]['text'].split('\n', 1)[1])


@pytest.fixture
def board(tmp_path, monkeypatch):
    from dream.gui.design_board import DesignBoardStore

    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    store = DesignBoardStore(workspace)
    state = store.create('lucid', 0)
    return store, workspace, state['board']


def texts(artboards):
    def walk(nodes):
        for node in nodes:
            if node['type'] == 'text':
                yield node
            yield from walk(node.get('children', []))
    for artboard in artboards:
        yield from walk(artboard['children'])


async def test_missing_runtime_binding_never_uses_another_sessions_global_board(board, monkeypatch):
    _, workspace, _ = board
    monkeypatch.setattr(context, '_CTX', SimpleNamespace(workspace=workspace))
    with context.bind_context(None):
        assert (await read_design_board.handler({}))['is_error']
        assert (await edit_design_board.handler({'expected_revision': 1,
            'operations': [{'op': 'set_text', 'id': 'x', 'text': 'unsafe'}]}))['is_error']


async def test_model_patch_preserves_manual_style_and_other_text_and_rejects_stale_revision(board):
    store, workspace, document = board
    heading, other = list(texts(document['artboards']))[:2]
    heading['style']['color'] = '#ff55aa'
    manual = store.save(document, document['revision'])['board']
    with context.bind_context(SimpleNamespace(workspace=workspace, emit=None)):
        observed = decoded(await read_design_board.handler({}))['board']
        result = decoded(await edit_design_board.handler({'expected_revision': observed['revision'],
            'operations': [{'op': 'set_text', 'id': heading['id'], 'text': 'Owner-approved revision'}]}))
        assert result['revision'] > manual['revision']
        now = decoded(await read_design_board.handler({'node_id': heading['id']}))['node']
        assert now['text'] == 'Owner-approved revision' and now['style']['color'] == '#ff55aa'
        unchanged = decoded(await read_design_board.handler({'node_id': other['id']}))['node']
        assert unchanged['text'] == other['text']
        stale = await edit_design_board.handler({'expected_revision': manual['revision'],
            'operations': [{'op': 'set_text', 'id': heading['id'], 'text': 'Lost manual work'}]})
        assert stale['is_error']
    assert list(texts(store.state()['board']['artboards']))[0]['text'] == 'Owner-approved revision'


async def test_model_cannot_unlock_or_replace_protected_selection(board):
    store, workspace, document = board
    heading = next(texts(document['artboards']))
    heading['locked'] = True
    locked = store.save(document, document['revision'])['board']
    with context.bind_context(SimpleNamespace(workspace=workspace, emit=None)):
        response = await edit_design_board.handler({'expected_revision': locked['revision'],
            'operations': [{'op': 'set_text', 'id': heading['id'], 'text': 'Override lock'}]})
        assert response['is_error']
        response = await edit_design_board.handler({'expected_revision': locked['revision'],
            'operations': [{'op': 'set_locked', 'id': heading['id'], 'locked': False}]})
        assert response['is_error']
    assert store.state()['board'] == locked


async def test_two_conversations_only_observe_their_bound_repository(board, tmp_path):
    _, workspace, _ = board
    other = tmp_path / 'elsewhere'
    other.mkdir()
    with context.bind_context(SimpleNamespace(workspace=workspace, emit=None)):
        assert decoded(await read_design_board.handler({}))['board']
    with context.bind_context(SimpleNamespace(workspace=other, emit=None)):
        assert decoded(await read_design_board.handler({}))['board'] is None


def test_design_tools_keep_normal_read_and_write_permission_categories():
    assert policy.capability('read_design_board') == policy.READONLY
    assert policy.capability('edit_design_board') == policy.WRITE
