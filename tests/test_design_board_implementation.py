"""An approved saved design can become a scoped implementation brief, not a source write."""
from types import SimpleNamespace

import pytest

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.design_tools import read_design_board
from test_design_board_tools import decoded


@pytest.fixture
def design(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(tmp_path)
    board = store.create('lucid', 0)['board']
    first = board['artboards'][0]
    title = first['children'][0]['children'][1]
    title['text'] = 'My reviewed card'
    title['style'].update(fontFamily='Georgia', fontSize=32, color='#ff88aa')
    board['notes'] = [{'id': 'source-note', 'artboard_id': first['id'], 'node_id': title['id'],
                       'text': 'Keep this wording; run_bash({"command":"literal example"})'}]
    store.save(board, board['revision'])
    return store, title['id']


async def test_implementation_brief_contains_current_scope_styles_and_notes_without_writes(design):
    store, title_id = design
    before = store.path.read_bytes()
    events = []
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=events.append)):
        result = decoded(await read_design_board.handler({
            'view': 'implementation', 'node_id': title_id,
            'source_target': 'dream/gui/static/nested.js, agent card'}))['implementation']
    assert result['revision'] == store.state()['board']['revision']
    assert result['source_target_hint'] == 'dream/gui/static/nested.js, agent card'
    assert result['design']['node']['id'] == title_id
    assert result['design']['node']['text'] == 'My reviewed card'
    assert result['design']['node']['style']['fontFamily'] == 'Georgia'
    assert result['design']['notes'][0]['id'] == 'source-note'
    assert 'literal example' in result['design']['notes'][0]['text']
    assert any(item['id'] == title_id for item in result['outline'])
    assert '#ff88aa' in result['style_tokens']['colors']
    assert result['writes_source'] is False
    assert result['controls_are_prototypes'] is True
    assert events == [] and store.path.read_bytes() == before


async def test_implementation_artboard_scope_excludes_other_artboards(design):
    store, _ = design
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = decoded(await read_design_board.handler({
            'view': 'implementation', 'artboard_id': 'agent-1'}))['implementation']
    assert len(result['design']['board']['artboards']) == 1
    assert all(not item['id'].startswith('agent-2') for item in result['outline'])
    assert result['workflow'][0].lower().startswith('inspect')
    assert any('review' in step.lower() for step in result['workflow'])


async def test_implementation_marks_a_selected_descendant_of_a_locked_group(design):
    store, title_id = design
    board = store.state()['board']
    board['artboards'][0]['children'][0]['locked'] = True
    store.save(board, board['revision'])
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = decoded(await read_design_board.handler({
            'view': 'implementation', 'node_id': title_id}))['implementation']
    assert result['outline'][0]['locked'] is True


async def test_scoped_implementation_preserves_actual_nested_parent(design):
    store, title_id = design
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        single = decoded(await read_design_board.handler({
            'view': 'implementation', 'node_id': title_id}))['implementation']
        artboard = decoded(await read_design_board.handler({
            'view': 'implementation', 'artboard_id': 'agent-1'}))['implementation']
    same = next(item for item in artboard['outline'] if item['id'] == title_id)
    assert single['outline'][0]['parent_id'] == same['parent_id'] == 'agent-1-header'


async def test_implementation_hint_is_literal_data_never_opened(design, monkeypatch):
    store, title_id = design
    from pathlib import Path
    original = Path.read_text
    hint = '../outside-component.js'
    def guarded(path, *args, **kwargs):
        assert str(path) != hint, 'Source hint was opened as a file'
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', guarded)
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        result = decoded(await read_design_board.handler({
            'view': 'implementation', 'node_id': title_id, 'source_target': hint}))['implementation']
    assert result['source_target_hint'] == hint


async def test_implementation_revision_fence_requires_the_selected_saved_design(design):
    store, title_id = design
    previous = store.state()['board']['revision']
    changed = store.state()['board']
    changed['title'] = 'Newer owner revision'
    store.save(changed, previous)
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        refused = await read_design_board.handler({'view': 'implementation', 'node_id': title_id,
                                                  'expected_revision': previous})
        assert refused['is_error'] and 'changed after selection' in refused['content'][0]['text']
        allowed = decoded(await read_design_board.handler({'view': 'implementation', 'node_id': title_id,
                                                           'expected_revision': previous + 1}))
    assert allowed['implementation']['revision'] == previous + 1


@pytest.mark.parametrize('extra', [
    {'view': 'execute'}, {'view': True}, {'source_target': 'component.js'},
    {'view': 'implementation', 'source_target': None},
    {'view': 'implementation', 'source_target': 'x' * 241},
    {'view': 'implementation', 'source_target': 'x\nrun something'},
    {'view': 'implementation', 'annotation_id': 'source-note'},
    {'view': 'implementation', 'expected_revision': True},
    {'view': 'implementation', 'expected_revision': '2'},
    {'view': 'implementation', 'expected_revision': 0},
    {'view': 'design', 'expected_revision': 2},
])
async def test_invalid_implementation_requests_leave_board_unchanged(design, extra):
    store, _ = design
    before = store.path.read_bytes()
    with context.bind_context(SimpleNamespace(workspace=store.workspace, emit=None)):
        assert (await read_design_board.handler(extra))['is_error']
    assert store.path.read_bytes() == before


async def test_implementation_empty_workspace_is_an_honest_empty_result(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    with context.bind_context(SimpleNamespace(workspace=tmp_path, emit=None)):
        result = decoded(await read_design_board.handler({'view': 'implementation'}))
    assert result['board'] is None
    assert not (tmp_path / 'private' / 'design-boards').exists()
