"""Website controls are inert, bounded design data with protected model edits."""
import copy

import pytest

from dream.gui.design_board import BoardConflict, BoardError, DesignBoardStore, validate_document


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    return DesignBoardStore(workspace, root=tmp_path / 'state')


def control(kind='select', identifier='control', **extra):
    config = {'kind': kind, 'label': 'Choose a role'}
    if kind in ('select', 'radio'):
        config['options'] = [{'label': 'Builder', 'value': 'build'}, {'label': 'Reviewer', 'value': 'review'}]
    config.update(extra)
    return {'id': identifier, 'type': 'control', 'name': 'Role chooser', 'locked': False,
            'style': {'fontSize': 16, 'color': '#ffffff'}, 'control': config}


def saved(store, *nodes):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = list(nodes or [control()])
    return store.save(document, 1)


def test_all_controls_save_reopen_preserve_defaults_and_history(store):
    nodes = [control('select', 'select', value='review', placeholder='Choose', disabled=True),
             control('radio', 'radio', value='build'), control('checkbox', 'checkbox', value=True),
             control('toggle', 'toggle', value=False), control('input', 'input', input_type='email', value='a@example.test'),
             control('textarea', 'textarea', value='line one\nline two', placeholder='Notes'),
             control('button', 'button'), control('link', 'link', href='https://example.test/help')]
    state = saved(store, *nodes)
    assert state['board']['artboards'][0]['children'] == nodes
    reopened = DesignBoardStore(store.workspace, store.root)
    assert reopened.state() == state
    old = reopened.undo(2)
    assert old['board']['artboards'][0]['children'] == []
    assert 'markup' not in old['board']['artboards'][0]
    assert reopened.redo(3)['board'] == dict(state['board'], revision=4)


def test_optional_defaults_are_not_written_or_migrated(store):
    state = saved(store, control('checkbox'), control('button', 'button'), control('input', 'input'))
    for node in state['board']['artboards'][0]['children']:
        assert set(node['control']) == {'kind', 'label'}
    assert store.save(state['board'], 2) == state
    assert DesignBoardStore(store.workspace, store.root).state() == state


def test_model_partial_patch_preserves_config_and_checks_revision(store):
    state = saved(store)
    node = state['board']['artboards'][0]['children'][0]
    result = store.patch([{'op': 'set_control', 'id': 'control', 'control': {'value': 'review', 'label': 'Agent role'}}], 2)
    updated = result['board']['artboards'][0]['children'][0]
    assert updated['control'] == dict(node['control'], value='review', label='Agent role')
    assert updated['style'] == node['style']
    with pytest.raises(BoardConflict):
        store.patch([{'op': 'set_control', 'id': 'control', 'control': {'value': 'build'}}], 2)
    assert store.undo(3)['board'] == dict(state['board'], revision=4)


def test_patch_checks_options_and_value_together_and_is_atomic(store):
    state = saved(store, control(value='build'))
    with pytest.raises(BoardError):
        store.patch([{'op': 'set_control', 'id': 'control', 'control': {'label': 'Not committed'}},
                     {'op': 'set_control', 'id': 'control', 'control': {'options': [{'label': 'New', 'value': 'new'}]}}], 2)
    assert store.state() == state
    config = {'options': [{'label': 'New', 'value': 'new'}], 'value': 'new'}
    changed = store.patch([{'op': 'set_control', 'id': 'control', 'control': config}], 2)
    assert changed['board']['artboards'][0]['children'][0]['control']['value'] == 'new'
    assert store.patch([{'op': 'set_control', 'id': 'control', 'control': {}}], 3) == changed


@pytest.mark.parametrize('update', [
    {'kind': 'script'}, {'kind': []}, {'label': None}, {'label': 'x' * 201}, {'disabled': 'false'},
    {'disabled': 0}, {'value': 'missing'}, {'value': True}, {'value': 3}, {'placeholder': 'x' * 201},
    {'options': []}, {'options': None}, {'options': [{'label': 'A', 'value': ''}]},
    {'options': [{'label': 'A', 'value': 'same'}, {'label': 'B', 'value': 'same'}]},
    {'options': [{'label': 'A', 'value': 'a', 'html': '<b>A</b>'}]},
    {'options': [{'label': 'A', 'value': 'v' * 121}]},
    {'options': [{'label': 'A' * 201, 'value': 'a'}]},
    {'options': [{'label': 'A', 'value': str(i)} for i in range(51)]},
    {'input_type': 'text'}, {'href': 'https://example.test'}, {'onclick': 'alert(1)'},
])
def test_invalid_select_config_preserves_saved_board(store, update):
    state = saved(store)
    document = copy.deepcopy(state['board'])
    document['artboards'][0]['children'][0]['control'].update(update)
    with pytest.raises(BoardError):
        store.save(document, 2)
    assert store.state() == state


@pytest.mark.parametrize('kind,config', [
    ('checkbox', {'value': 'true'}), ('toggle', {'value': 1}), ('checkbox', {'options': []}),
    ('radio', {'placeholder': 'Choose'}), ('input', {'input_type': 'file'}),
    ('textarea', {'input_type': 'text'}), ('button', {'placeholder': 'Click'}),
    ('input', {'href': '/submit'}), ('textarea', {'value': 'x' * 2001}),
    ('input', {'value': 12}), ('link', {'options': []}), ('radio', {'value': 'x' * 121}),
])
def test_control_specific_fields_are_strict(store, kind, config):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [control(kind, **config)]
    with pytest.raises(BoardError):
        store.save(document, 1)


@pytest.mark.parametrize('input_type', ['text', 'email', 'number', 'password', 'search', 'tel', 'url'])
def test_safe_input_types_are_supported(store, input_type):
    state = saved(store, control('input', input_type=input_type, value='example'))
    assert state['board']['artboards'][0]['children'][0]['control']['input_type'] == input_type


@pytest.mark.parametrize('href', [
    '#', '#section', '/help', '/', '/help?q=1#anchor', 'https://example.test/path',
    'http://localhost:8080/', 'https://[::1]/', 'HTTPS://example.test',
])
def test_allowed_links_are_saved_as_inert_data(store, href):
    state = saved(store, control('link', href=href))
    assert state['board']['artboards'][0]['children'][0]['control']['href'] == href


@pytest.mark.parametrize('href', [
    'javascript:alert(1)', 'data:text/html,hi', '//example.test', '/\\example.test',
    'https://user:secret@example.test', 'https://user@example.test', 'https://@example.test',
    'https:///missing-host', 'https://', 'mailto:a@example.test', 'file:///tmp/file',
    'https://example.test\n/', 'https://example.test\t/', '#bad\x7f', '\n#anchor',
    ' https://example.test', 'https://example.test ', 'https://exa mple.test',
    'https://example.test:bad/', 'https://[broken', 'https://example.test\\@other.test',
    '/path\x00', '/' + 'x' * 2048, '', None,
])
def test_unsafe_links_are_rejected(store, href):
    state = store.create('blank', 0)
    document = copy.deepcopy(state['board'])
    document['artboards'][0]['children'] = [control('link', href=href)]
    with pytest.raises(BoardError):
        store.save(document, 1)
    assert store.state() == state


def test_control_patch_obeys_node_and_ancestor_locks(store):
    child = control()
    child['locked'] = True
    state = saved(store, child)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'set_control', 'id': 'control', 'control': {'label': 'Changed'}}], 2)
    assert store.state() == state
    document = copy.deepcopy(state['board'])
    child['locked'] = False
    document['artboards'][0]['children'] = [{'id': 'group', 'type': 'group', 'name': 'Group',
                                            'locked': True, 'style': {}, 'children': [child]}]
    state = store.save(document, 2)
    with pytest.raises(BoardError, match='locked'):
        store.patch([{'op': 'set_control', 'id': 'control', 'control': {'label': 'Changed'}}], 3)
    assert store.state() == state


def test_set_control_rejects_noncontrols_and_kind_changes(store):
    text = {'id': 'text', 'type': 'text', 'name': 'Text', 'text': 'Existing', 'style': {}, 'locked': False}
    state = saved(store, control(), text)
    for operation in [
        {'op': 'set_control', 'id': 'text', 'control': {'label': 'Changed'}},
        {'op': 'set_control', 'id': 'control', 'control': {'kind': 'radio'}},
        {'op': 'set_control', 'id': 'control', 'control': None},
        {'op': 'set_text', 'id': 'control', 'text': 'Changed'},
    ]:
        with pytest.raises(BoardError):
            store.patch([operation], 2)
        assert store.state() == state


def test_controls_use_existing_node_ids_limits_and_annotation_links(store):
    state = saved(store)
    document = copy.deepcopy(state['board'])
    board = document['artboards'][0]
    board['markup'] = [{'id': 'mark', 'type': 'arrow', 'points': [[0, 0], [50, 50]],
                        'color': '#fff', 'width': 2, 'node_id': 'control'}]
    document['notes'] = [{'id': 'note', 'artboard_id': board['id'], 'node_id': 'control', 'text': 'Make this optional'}]
    state = store.save(document, 2)
    store.patch([{'op': 'set_control', 'id': 'control', 'control': {'placeholder': 'Optional'}}], 3)
    current = store.state()['board']
    assert current['notes'] == document['notes']
    assert current['artboards'][0]['markup'] == board['markup']
    current['artboards'][0]['children'].append(control())
    with pytest.raises(BoardError):
        validate_document(current)
    current['artboards'][0]['children'] = [control('button', f'button-{i}') for i in range(401)]
    with pytest.raises(BoardError, match='400'):
        validate_document(current)


@pytest.mark.parametrize('extra', [{'text': ''}, {'children': []}])
def test_control_nodes_cannot_contain_text_or_children(store, extra):
    node = dict(control(), **extra)
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [node]
    with pytest.raises(BoardError):
        store.save(document, 1)


def test_noncontrol_nodes_reject_control_metadata(store):
    document = store.create('blank', 0)['board']
    node = control()
    node['type'] = 'shape'
    document['artboards'][0]['children'] = [node]
    with pytest.raises(BoardError):
        store.save(document, 1)


@pytest.mark.parametrize('kind', ['select', 'radio'])
def test_choices_require_options_and_allow_explicit_unselected_value(store, kind):
    state = saved(store, control(kind, value=''))
    document = copy.deepcopy(state['board'])
    del document['artboards'][0]['children'][0]['control']['options']
    with pytest.raises(BoardError, match='options'):
        store.save(document, 2)
    assert store.state() == state


def test_add_control_patch_round_trip_and_remove_attached_annotations(store):
    initial = store.create('blank', 0)
    node = control('button', value='continue', label='<b>Continue</b>')
    added = store.patch([{'op': 'add_node', 'parent_id': 'artboard-1', 'node': node}], 1)
    assert added['board']['artboards'][0]['children'] == [node]
    assert store.undo(2)['board'] == dict(initial['board'], revision=3)
    state = store.redo(3)
    document = copy.deepcopy(state['board'])
    document['notes'] = [{'id': 'note', 'artboard_id': 'artboard-1', 'node_id': 'control', 'text': 'Revise'}]
    document['artboards'][0]['markup'] = [{'id': 'mark', 'type': 'arrow', 'points': [[0, 0], [1, 1]],
                                          'color': '#fff', 'width': 1, 'node_id': 'control'}]
    store.save(document, 4)
    removed = store.patch([{'op': 'remove_node', 'id': 'control'}], 5)['board']
    assert removed['notes'] == []
    assert removed['artboards'][0]['markup'] == []
    assert removed['artboards'][0]['children'] == []


@pytest.mark.parametrize('partial', [{'onclick': 'submit()'}, {'disabled': None}, {'value': float('nan')}])
def test_invalid_partial_configs_never_change_saved_defaults(store, partial):
    state = saved(store, control('input', value='Saved default'))
    with pytest.raises(BoardError):
        store.patch([{'op': 'set_control', 'id': 'control', 'control': partial}], 2)
    assert store.state() == state


def test_missing_control_config_and_document_byte_limit_are_rejected(store):
    state = store.create('blank', 0)
    document = copy.deepcopy(state['board'])
    node = control('input')
    del node['control']
    document['artboards'][0]['children'] = [node]
    with pytest.raises(BoardError):
        store.save(document, 1)
    document['artboards'][0]['children'] = [control('textarea', f'field-{i}', value='x' * 2000) for i in range(130)]
    with pytest.raises(BoardError, match='256 KiB'):
        store.save(document, 1)
    assert store.state() == state


def test_manual_save_may_replace_a_control_kind_without_patch_side_effects(store):
    state = saved(store)
    document = copy.deepcopy(state['board'])
    document['artboards'][0]['children'][0]['control'] = {'kind': 'link', 'label': 'Documentation',
                                                       'href': '/help', 'value': 'help'}
    updated = store.save(document, 2)
    assert updated['board']['artboards'][0]['children'][0]['control']['kind'] == 'link'
    assert store.undo(3)['board'] == dict(state['board'], revision=4)


@pytest.mark.parametrize('kind', ['select', 'input', 'textarea', 'checkbox', 'radio', 'toggle', 'button', 'link'])
def test_every_control_supports_optional_help_and_partial_updates(store, kind):
    state = saved(store, control(kind, help='Saved explanation'))
    changed = store.patch([{'op': 'set_control', 'id': 'control', 'control': {'help': 'Updated help'}}], 2)
    assert changed['board']['artboards'][0]['children'][0]['control']['help'] == 'Updated help'
    assert store.undo(3)['board'] == dict(state['board'], revision=4)


@pytest.mark.parametrize('help_text', ['x' * 501, None, 123, '\x00'])
def test_invalid_help_does_not_overwrite_saved_board(store, help_text):
    state = saved(store)
    with pytest.raises(BoardError):
        store.patch([{'op': 'set_control', 'id': 'control', 'control': {'help': help_text}}], 2)
    assert store.state() == state
