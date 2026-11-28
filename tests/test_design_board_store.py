"""Behavioral contracts for the private, repository-scoped design board."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream.gui.design_board import BoardConflict, BoardError, DesignBoardStore


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    return DesignBoardStore(workspace, root=tmp_path / 'state')


def test_missing_read_is_read_only_and_create_survives_restart(store):
    assert store.state()['board'] is None
    assert not store.root.exists()
    state = store.create('lucid', 0)
    assert state['board']['revision'] == 1
    assert len(state['board']['artboards']) >= 2
    assert DesignBoardStore(store.workspace, store.root).state() == state
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_save_noop_revision_undo_redo_and_restart(store):
    doc = store.create('lucid', 0)['board']
    assert store.save(doc, 1)['board']['revision'] == 1
    doc['title'] = 'Edited'
    assert store.save(doc, 1)['board']['revision'] == 2
    state = DesignBoardStore(store.workspace, store.root).undo(2)
    assert state['board']['title'] != 'Edited'
    assert state['board']['revision'] == 3
    assert state['can_redo']
    state = store.redo(3)
    assert state['board']['title'] == 'Edited'
    assert state['board']['revision'] == 4
    with pytest.raises(BoardConflict):
        store.save(doc, 1)


def test_two_writers_have_exactly_one_winner(store):
    doc = store.create('blank', 0)['board']
    def write(title):
        contender = DesignBoardStore(store.workspace, store.root)
        changed = dict(doc, title=title)
        try:
            return contender.save(changed, 1)['board']['title']
        except BoardConflict:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, ['A', 'B']))
    assert outcomes.count('conflict') == 1
    assert store.state()['board']['revision'] == 2


def test_workspace_isolation(store, tmp_path):
    other = tmp_path / 'other'
    other.mkdir()
    store.create('blank', 0)
    assert DesignBoardStore(other, store.root).state()['board'] is None


def text_node(identifier='new', locked=False):
    return {'id': identifier, 'type': 'text', 'name': 'Label', 'text': 'Hello',
            'locked': locked, 'style': {'fontSize': 16, 'color': '#ffffff'}}


def test_patch_preserves_other_edits_and_locks(store):
    doc = store.create('blank', 0)['board']
    artboard = doc['artboards'][0]
    artboard['children'] = [text_node('a', True), text_node('b')]
    store.save(doc, 1)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'set_text', 'id': 'a', 'text': 'No'}], 2)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'reorder', 'parent_id': artboard['id'], 'children': ['b', 'a']}], 2)
    result = store.patch([{'op': 'add_node', 'parent_id': artboard['id'], 'node': text_node('c')}], 2)
    assert result['board']['artboards'][0]['children'][0] == artboard['children'][0]
    assert result['board']['revision'] == 3
    with pytest.raises(BoardConflict):
        store.patch([{'op': 'set_text', 'id': 'b', 'text': 'Stale'}], 2)


def test_patch_is_atomic_and_removes_linked_notes(store):
    doc = store.create('blank', 0)['board']
    artboard = doc['artboards'][0]
    artboard['children'] = [text_node('a')]
    doc['notes'] = [{'id': 'note', 'artboard_id': artboard['id'], 'node_id': 'a', 'text': 'Fix'}]
    state = store.save(doc, 1)
    with pytest.raises(BoardError):
        store.patch([{'op': 'set_text', 'id': 'a', 'text': 'Changed'}, {'op': 'remove_node', 'id': 'missing'}], 2)
    assert store.state() == state
    assert store.patch([{'op': 'remove_node', 'id': 'a'}], 2)['board']['notes'] == []


@pytest.mark.parametrize('change', [
    lambda d: d.update(unknown=1),
    lambda d: d.update(revision=True),
    lambda d: d['artboards'][0].update(x=float('nan')),
    lambda d: d['artboards'][0].update(width='100%'),
    lambda d: d['artboards'][0].update(background='url(http://example.com)'),
    lambda d: d['artboards'][0].update(children=[dict(text_node(), style={'color': 'red; display:none'})]),
    lambda d: d['artboards'][0].update(children=[dict(text_node(), style={'position': 'fixed'})]),
    lambda d: d['artboards'][0].update(children=[text_node('duplicate'), text_node('duplicate')]),
    lambda d: d.update(title='x' * 1000),
    lambda d: d.update(notes=[{'id': 'n', 'artboard_id': 'missing', 'text': 'test'}]),
])
def test_rejects_malformed_document_without_write(store, change):
    initial = store.create('blank', 0)
    doc = copy.deepcopy(initial['board'])
    change(doc)
    with pytest.raises(BoardError):
        store.save(doc, 1)
    assert store.state() == initial


def test_depth_and_size_limits(store):
    doc = store.create('blank', 0)['board']
    child = text_node()
    for i in range(12):
        child = {'id': f'g{i}', 'type': 'group', 'name': 'Group', 'locked': False,
                 'style': {}, 'children': [child]}
    doc['artboards'][0]['children'] = [child]
    with pytest.raises(BoardError):
        store.save(doc, 1)
    doc['artboards'][0]['children'] = [dict(text_node(f't{i}'), text='x' * 10000) for i in range(30)]
    with pytest.raises(BoardError):
        store.save(doc, 1)


def test_symlink_root_file_and_lock_refused(store, tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    store.root.symlink_to(target, target_is_directory=True)
    with pytest.raises((BoardError, OSError)):
        store.create('blank', 0)
    assert list(target.iterdir()) == []
    store.root.unlink()
    store.create('blank', 0)
    data = store.path.read_bytes()
    victim = target / 'victim'
    victim.write_bytes(data)
    store.path.unlink()
    store.path.symlink_to(victim)
    with pytest.raises((BoardError, OSError)):
        store.state()
    with pytest.raises((BoardError, OSError)):
        store.undo(1)
    assert victim.read_bytes() == data


def test_corrupt_state_is_not_overwritten(store):
    store.create('blank', 0)
    store.path.write_text(json.dumps({'board': None}))
    with pytest.raises(BoardError):
        store.create('blank', 0)


def test_group_and_ancestor_locks_block_model_edits(store):
    doc = store.create('blank', 0)['board']
    group = {'id': 'group', 'type': 'group', 'name': 'Group', 'locked': False,
             'style': {}, 'children': [text_node('locked', True), text_node('free')]}
    doc['artboards'][0]['children'] = [group]
    store.save(doc, 1)
    for operation in [
        {'op': 'remove_node', 'id': 'group'},
        {'op': 'set_style', 'id': 'group', 'style': {'padding': 10}},
        {'op': 'add_node', 'parent_id': 'group', 'index': 0, 'node': text_node('inserted')},
    ]:
        with pytest.raises(BoardError, match='locked'):
            store.patch([operation], 2)
    doc = store.state()['board']
    doc['artboards'][0]['children'][0]['locked'] = True
    store.save(doc, 2)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'set_text', 'id': 'free', 'text': 'Changed'}], 3)


def test_history_is_bounded_persistent_and_new_edit_clears_redo(store):
    from dream.gui.design_board import MAX_HISTORY
    document = store.create('blank', 0)['board']
    for index in range(MAX_HISTORY + 4):
        document['title'] = f'Edit {index}'
        document = store.save(document, document['revision'])['board']
    assert len(json.loads(store.path.read_text())['undo']) == MAX_HISTORY
    document = store.undo(document['revision'])['board']
    assert store.state()['can_redo']
    document['title'] = 'New branch'
    state = store.save(document, document['revision'])
    assert not state['can_redo']
    assert store.redo(document['revision'] + 1) == state


def test_references_are_inert_bounded_and_cannot_receive_nodes(store):
    doc = store.create('blank', 0)['board']
    artboard = doc['artboards'][0]
    artboard['reference'] = {'key': 'source-a', 'kind': 'html', 'title': 'Existing design',
                             'path': 'reports/page.html'}
    state = store.save(doc, 1)
    assert not (store.workspace / 'reports').exists()
    with pytest.raises(BoardError, match='read-only'):
        store.patch([{'op': 'add_node', 'parent_id': artboard['id'], 'node': text_node()}], 2)
    for path in ('../private', '/etc/passwd', 'a/../../private', 'C:\\private', 'javascript:evil'):
        doc = copy.deepcopy(state['board'])
        doc['artboards'][0]['reference']['path'] = path
        with pytest.raises(BoardError):
            store.save(doc, 2)
    doc = copy.deepcopy(state['board'])
    doc['artboards'][0]['children'] = [text_node()]
    with pytest.raises(BoardError, match='read-only'):
        store.save(doc, 2)
    assert store.state() == state


def test_lock_symlink_and_hardlinked_state_refused(store, tmp_path):
    import os
    store.create('blank', 0)
    lock = store.root / store._lock_name
    lock.unlink()
    victim = tmp_path / 'victim'
    victim.write_text('private')
    lock.symlink_to(victim)
    with pytest.raises((BoardError, OSError)):
        store.undo(1)
    assert victim.read_text() == 'private'
    lock.unlink()
    os.link(store.path, tmp_path / 'state-link')
    with pytest.raises(BoardError):
        store.state()


def test_invalid_revision_huge_numbers_and_node_limits_are_rejected(store):
    document = store.create('blank', 0)['board']
    for revision in (True, -1, 10**1000, 1.0, '1'):
        with pytest.raises(BoardError):
            store.undo(revision)
    document['artboards'][0]['width'] = 10**1000
    with pytest.raises(BoardError):
        store.save(document, 1)
    document = store.state()['board']
    document['artboards'][0]['children'] = [text_node(f'n{i}') for i in range(401)]
    with pytest.raises(BoardError, match='400'):
        store.save(document, 1)


def test_failed_atomic_replace_preserves_state(store, monkeypatch):
    import os
    state = store.create('blank', 0)
    changed = copy.deepcopy(state['board'])
    changed['title'] = 'Not committed'
    def fail(*args, **kwargs):
        raise OSError('disk failure')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(OSError):
        store.save(changed, 1)
    assert store.state() == state
    assert not list(store.root.glob('*.tmp'))


def test_remove_sibling_before_locked_object_preserves_position_and_revision(store):
    doc = store.create('blank', 0)['board']
    doc['artboards'][0]['children'] = [text_node('first'), text_node('locked', True), text_node('last')]
    initial = store.save(doc, 1)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'remove_node', 'id': 'first'}], 2)
    assert store.state() == initial
    state = store.patch([{'op': 'remove_node', 'id': 'last'}], 2)
    assert state['board']['artboards'][0]['children'][1]['id'] == 'locked'
