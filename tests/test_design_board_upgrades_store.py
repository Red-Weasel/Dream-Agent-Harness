"""Recovery, reusable design snapshots and revision-fenced model review."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream.gui.design_board import BoardConflict, BoardError, DesignBoardStore, template_document


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    return DesignBoardStore(workspace, tmp_path / 'private')


def test_import_initial_replace_undo_and_retry(store):
    source = template_document('lucid')
    source['revision'] = 999
    initial = store.import_document(source, 0)
    assert initial['board']['revision'] == 1
    changed = copy.deepcopy(source)
    changed['title'] = 'Recovered'
    assert store.import_document(changed, 1)['board']['title'] == 'Recovered'
    with pytest.raises(BoardConflict):
        store.import_document(changed, 1)
    assert store.undo(2)['board']['title'] == source['title']
    assert store.redo(3)['board']['title'] == 'Recovered'


def test_recovery_drafts_survive_without_becoming_document_data(store):
    source = template_document('blank')
    source['artboards'][0]['children'] = [{'id': 'choice', 'type': 'control', 'name': 'Choice',
        'locked': False, 'style': {}, 'control': {'kind': 'select', 'label': 'Choice',
        'options': [{'label': 'One', 'value': 'one'}]}}]
    drafts = [{'node_id': 'choice', 'options_text': 'Unfinished option ='}]
    recovery = {'recovery_format': 'dream-design-board-recovery-v1', 'board': source,
                'unapplied_option_drafts': drafts}
    preview = store.import_preview(recovery, 0)
    assert preview['import_preview']['draft_count'] == 1
    assert not store.root.exists()
    result = store.import_document(recovery, 0)
    assert result['unapplied_option_drafts'] == drafts
    assert 'unapplied_option_drafts' not in store.path.read_text()


def test_model_review_survives_restart_and_revert_is_undoable(store):
    initial = store.create('lucid', 0)['board']
    edited = store.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Changed'}], 1)
    assert edited['model_review']['revision'] == 2
    review = DesignBoardStore(store.workspace, store.root).review(2)['review']
    assert review['before'] == initial
    assert review['after'] == edited['board']
    assert any(change['id'] == 'agent-1-title' for change in review['changes'])
    reverted = store.review_revert(2)
    assert reverted['board']['artboards'] == initial['artboards']
    assert reverted['model_review'] is None
    assert store.undo(3)['board']['artboards'] == edited['board']['artboards']
    assert store.state()['model_review'] is None


def test_manual_changes_and_travel_invalidate_model_review(store):
    store.create('lucid', 0)
    patched = store.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Changed'}], 1)
    manual = copy.deepcopy(patched['board'])
    manual['title'] = 'Owner work'
    saved = store.save(manual, 2)
    assert saved['model_review'] is None
    with pytest.raises(BoardError):
        store.review_revert(3)
    assert store.state() == saved
    assert store.undo(3)['model_review'] is None
    assert store.redo(4)['model_review'] is None


def test_templates_remap_annotations_and_insert_independent_copies(store):
    doc = store.create('lucid', 0)['board']
    doc['notes'] = [{'id': 'note-1', 'artboard_id': 'agent-1', 'node_id': 'agent-1-title', 'text': 'Keep this'}]
    doc['artboards'][0]['markup'] = [{'id': 'mark-1', 'type': 'pen', 'points': [[1, 2], [3, 4]],
                                   'color': '#fff', 'width': 2, 'node_id': 'agent-1-title'}]
    store.save(doc, 1)
    saved = store.template_save('Favorite card', 2, target_ids=['agent-1'])
    template = saved['library'][0]
    assert template['selection_type'] == 'artboards'
    inserted = store.template_insert(template['id'], 3)
    board = inserted['board']['artboards'][-1]
    assert board['id'] != 'agent-1'
    title = board['children'][0]['children'][1]
    assert title['id'] != 'agent-1-title'
    assert board['markup'][0]['node_id'] == title['id']
    assert inserted['board']['notes'][-1]['node_id'] == title['id']
    assert inserted['board']['notes'][-1]['artboard_id'] == board['id']
    assert store.undo(4)['library'] == saved['library']


def test_selection_template_normalizes_ancestors_and_requires_parent(store):
    store.create('lucid', 0)
    saved = store.template_save('Identity', 1, target_ids=['agent-1-header', 'agent-1-title'])
    identifier = saved['library'][0]['id']
    assert saved['library'][0]['selection_type'] == 'nodes'
    with pytest.raises(BoardError):
        store.template_insert(identifier, 2)
    inserted = store.template_insert(identifier, 2, parent_id='agent-2')
    assert len(inserted['board']['artboards'][1]['children']) == 6
    assert len(inserted['inserted_ids']) == 1


def test_explicit_shared_style_atomic_locks_and_overwrite(store):
    doc = store.create('lucid', 0)['board']
    doc['artboards'][0]['children'][0]['children'][1]['locked'] = True
    store.save(doc, 1)
    saved = store.style_save('Heading', {'fontSize': 36, 'color': '#fff'}, 2)
    identifier = saved['library'][0]['id']
    with pytest.raises(BoardError, match='locked'):
        store.style_apply(identifier, ['agent-2-title', 'agent-1-title'], 3)
    assert store.state() == saved
    applied = store.style_apply(identifier, ['agent-2-title'], 3)
    assert applied['board']['artboards'][1]['children'][0]['children'][1]['style']['fontSize'] == 36
    overwritten = store.style_save('Heading updated', {'fontSize': 40}, 4, template_id=identifier)
    assert len(overwritten['library']) == 1
    assert overwritten['board']['artboards'] == applied['board']['artboards']


def test_empty_model_patch_does_not_create_review(store):
    store.create('lucid', 0)
    assert store.patch([], 1)['model_review'] is None
    assert store.state()['board']['revision'] == 1


@pytest.mark.parametrize('document', [None, [], '<html>bad</html>',
    {'board': template_document('blank'), 'unapplied_option_drafts': [], 'execute': 'anything'},
    {'board': template_document('blank'), 'unapplied_option_drafts': [{'node_id': 'missing', 'options_text': 'a'}]},
    {'board': template_document('blank'), 'unapplied_option_drafts': [], 'recovery_format': 'unknown'},
    {'board': template_document('blank'), 'unapplied_option_drafts': 'lost'},
])
def test_invalid_import_is_atomic(store, document):
    store.create('blank', 0)
    original = store.path.read_bytes()
    with pytest.raises(BoardError):
        store.import_document(document, 1)
    assert store.path.read_bytes() == original


def test_import_and_save_race_has_one_winner(store):
    original = store.create('blank', 0)['board']
    def write(kind):
        contender = DesignBoardStore(store.workspace, store.root)
        document = dict(original, title=kind)
        try:
            method = contender.import_document if kind == 'import' else contender.save
            return method(document, 1)['board']['title']
        except BoardConflict:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ['import', 'save']))
    assert results.count('conflict') == 1
    assert store.state()['board']['revision'] == 2


def test_library_limits_restart_overwrite_and_workspace_isolation(store, tmp_path):
    from dream.gui.design_board_exchange import MAX_LIBRARY_ENTRIES

    store.create('blank', 0)
    state = None
    for index in range(MAX_LIBRARY_ENTRIES):
        state = store.style_save(f'Style {index}', {'fontSize': 12 + index}, index + 1)
    original = store.path.read_bytes()
    with pytest.raises(BoardError, match='24'):
        store.style_save('Too many', {'fontSize': 30}, MAX_LIBRARY_ENTRIES + 1)
    assert store.path.read_bytes() == original
    reopened = DesignBoardStore(store.workspace, store.root)
    assert reopened.state() == state
    replacement = reopened.style_save('Changed', {'fontSize': 20}, MAX_LIBRARY_ENTRIES + 1,
                                      template_id=state['library'][0]['id'])
    assert len(replacement['library']) == MAX_LIBRARY_ENTRIES
    other = tmp_path / 'other'
    other.mkdir()
    assert DesignBoardStore(other, store.root).state()['library'] == []


def test_library_mutation_invalidates_review_and_cannot_overwrite_another_kind(store):
    store.create('lucid', 0)
    store.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Changed'}], 1)
    saved = store.template_save('Card', 2, target_ids=['agent-1'])
    assert saved['model_review'] is None
    with pytest.raises(BoardConflict):
        store.review_revert(3)
    with pytest.raises(BoardError):
        store.style_save('Wrong kind', {'fontSize': 12}, 3, template_id=saved['library'][0]['id'])
    assert store.state() == saved


def test_node_template_notes_and_marks_follow_remapped_nodes_to_destination(store):
    doc = store.create('lucid', 0)['board']
    first = doc['artboards'][0]
    first['markup'] = [{'id': 'mark', 'type': 'pen', 'points': [[1, 2], [3, 4]],
                       'color': '#fff', 'width': 2, 'node_id': 'agent-1-title'}]
    doc['notes'] = [{'id': 'note', 'artboard_id': 'agent-1', 'node_id': 'agent-1-title', 'text': 'Title note'},
                    {'id': 'global-note', 'artboard_id': 'agent-1', 'text': 'Not in subtree'}]
    store.save(doc, 1)
    saved = store.template_save('Identity', 2, target_ids=['agent-1-header'])
    inserted = store.template_insert(saved['library'][0]['id'], 3, parent_id='agent-2-header')
    destination = inserted['board']['artboards'][1]
    title = destination['children'][0]['children'][-1]['children'][1]
    assert destination['markup'][0]['node_id'] == title['id']
    assert inserted['board']['notes'][-1]['node_id'] == title['id']
    assert inserted['board']['notes'][-1]['artboard_id'] == 'agent-2'
    assert len(inserted['board']['notes']) == 3


def test_template_insert_locks_limits_and_failed_write_are_atomic(store, monkeypatch):
    doc = store.create('lucid', 0)['board']
    doc['artboards'][1]['children'][0]['locked'] = True
    store.save(doc, 1)
    saved = store.template_save('Identity', 2, target_ids=['agent-1-header'])
    identifier = saved['library'][0]['id']
    with pytest.raises(BoardError, match='locked'):
        store.template_insert(identifier, 3, parent_id='agent-2-header')
    assert store.state() == saved
    import os
    def fail(*args, **kwargs):
        raise OSError('fixture replace failure')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(OSError):
        store.template_insert(identifier, 3, parent_id='agent-1')
    assert store.state() == saved


def test_old_state_format_reads_without_rewriting_and_bad_library_refuses_mutation(store):
    store.create('blank', 0)
    original = store.path.read_bytes()
    assert 'library' not in json.loads(original)
    assert store.state()['library'] == []
    assert store.path.read_bytes() == original
    damaged = json.loads(original)
    damaged['library'] = [{'id': 'a', 'name': 'Bad', 'kind': 'style', 'style': {'position': 'fixed'}}]
    store.path.write_text(json.dumps(damaged))
    before = store.path.read_bytes()
    with pytest.raises(BoardError):
        store.import_document(template_document('blank'), 1)
    assert store.path.read_bytes() == before


def test_review_keep_and_import_invalidate_pending_change(store):
    store.create('lucid', 0)
    patched = store.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Changed'}], 1)
    unchanged = store.path.read_bytes()
    assert store.review(2)['review'] is not None
    assert store.path.read_bytes() == unchanged
    kept = store.review_keep(2)
    assert kept['model_review'] is None
    assert kept['board']['artboards'] == patched['board']['artboards']
    store.patch([{'op': 'set_text', 'id': 'agent-1-title', 'text': 'Another'}], 3)
    assert store.import_document(store.state()['board'], 4)['model_review'] is None
    with pytest.raises(BoardConflict):
        store.review_revert(5)
