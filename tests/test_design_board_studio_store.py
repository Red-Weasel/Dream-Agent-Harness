"""Studio data contracts, versions and component synchronization without a model."""
import copy

import pytest

from dream.gui.design_board import BoardConflict, BoardError, DesignBoardStore


@pytest.fixture
def store(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    return DesignBoardStore(workspace, tmp_path / 'private')


def image_node():
    return {'id': 'photo', 'type': 'image', 'name': 'Photo', 'locked': False,
            'style': {'opacity': 0.5}, 'image': {'asset_id': 'a' * 64, 'alt': 'A scene', 'fit': 'cover',
            'crop': {'x': 0.1, 'y': 0.1, 'width': 0.8, 'height': 0.8}},
            'frame': {'x': 10, 'y': 20, 'width': 200, 'height': 100},
            'responsive': {'phone': {'width': 150, 'fontSize': 12}}}


def test_studio_extensions_roundtrip_and_undo_without_mutating_old_documents(store):
    old = store.create('blank', 0)['board']
    assert 'layout' not in old['artboards'][0]
    doc = copy.deepcopy(old)
    doc['artboards'][0].update(layout='free', children=[image_node()])
    saved = store.save(doc, 1)
    assert DesignBoardStore(store.workspace, store.root).state() == saved
    assert store.undo(2)['board']['artboards'] == old['artboards']
    assert store.redo(3)['board']['artboards'] == doc['artboards']


@pytest.mark.parametrize('field,value', [('asset_id', '../private'), ('asset_id', 'https://example.test/a'),
    ('asset_id', 'A' * 64), ('fit', 'url(evil)'), ('alt', 'x' * 501),
    ('crop', {'x': 0.5, 'y': 0, 'width': 0.8, 'height': 1}),
    ('crop', {'x': 0, 'y': 0, 'width': 0, 'height': 1})])
def test_bad_images_refused(store, field, value):
    doc = store.create('blank', 0)['board']
    node = image_node()
    node['image'][field] = value
    doc['artboards'][0]['children'] = [node]
    with pytest.raises(BoardError):
        store.save(doc, 1)
    assert store.state()['board']['revision'] == 1


def test_versions_survive_history_travel_compare_and_restore_atomically(store):
    original = store.create('lucid', 0)['board']
    saved = store.version_save('Before edits', 1)
    version = saved['versions'][0]
    assert version['revision'] == 1
    doc = saved['board']
    doc['title'] = 'Owner edits'
    store.save(doc, 2)
    before = store.path.read_bytes()
    comparison = store.version_compare(version['id'], 3)['version_review']
    assert comparison['before'] == original
    assert comparison['after']['title'] == 'Owner edits'
    assert store.path.read_bytes() == before
    restored = store.version_restore(version['id'], 3)
    assert restored['board']['title'] == original['title']
    assert store.undo(4)['board']['title'] == 'Owner edits'
    assert store.state()['versions'] == saved['versions']
    with pytest.raises(BoardConflict):
        store.version_restore(version['id'], 3)
    assert store.version_delete(version['id'], 5)['versions'] == []


def test_prototype_targets_and_copy_remap(store):
    doc = store.create('blank', 0)['board']
    group = {'id': 'dialog', 'type': 'group', 'name': 'Dialog', 'locked': False, 'style': {}, 'children': []}
    button = {'id': 'open', 'type': 'control', 'name': 'Open', 'locked': False, 'style': {},
              'control': {'kind': 'button', 'label': 'Open', 'action': {'type': 'dialog', 'target_id': 'dialog'}}}
    doc['artboards'][0]['children'] = [group, button]
    store.save(doc, 1)
    saved = store.template_save('Screen', 2)
    inserted = store.template_insert(saved['library'][0]['id'], 3)['board']
    screen = inserted['artboards'][-1]
    assert screen['children'][1]['control']['action']['target_id'] == screen['children'][0]['id']
    invalid = copy.deepcopy(inserted)
    invalid['artboards'][0]['children'][1]['control']['action']['target_id'] = 'missing'
    with pytest.raises(BoardError):
        store.save(invalid, 4)


def test_model_cannot_invent_source_bindings(store):
    store.create('blank', 0)
    node = {'id': 'mapped', 'type': 'text', 'name': 'Title', 'locked': False, 'style': {}, 'text': 'Heading',
            'source_binding': {'path': 'ui/card.html', 'component': 'Card'}}
    with pytest.raises(BoardError, match='source'):
        store.patch([{'op': 'add_node', 'parent_id': 'artboard-1', 'node': node}], 1)
    document = store.state()['board']
    document['artboards'][0]['children'] = [node]
    assert store.save(document, 1)['board']['artboards'][0]['children'][0]['source_binding'] == node['source_binding']


def test_local_design_checks_return_object_ids_without_writes(store):
    doc = store.create('blank', 0)['board']
    doc['artboards'][0]['children'] = [image_node(), {'id': 'label', 'type': 'text', 'name': 'Label',
        'locked': False, 'style': {'fontSize': 20, 'color': '#222222', 'background': '#222222'},
        'text': 'A long sentence that cannot fit', 'frame': {'x': 400, 'y': 0, 'width': 100, 'height': 12}}]
    doc['artboards'][0]['children'][0]['image']['alt'] = ''
    store.save(doc, 1)
    before = store.path.read_bytes()
    checks = store.design_check(2)['checks']
    assert {'image-alt', 'contrast', 'outside-parent', 'text-fit-estimate'} <= {item['code'] for item in checks}
    assert {item['id'] for item in checks} <= {'photo', 'label'}
    assert store.path.read_bytes() == before


def setup_component(store):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [{'id': 'card', 'type': 'group', 'name': 'Card', 'locked': False,
        'style': {'background': '#111111'}, 'children': [
            {'id': 'heading', 'type': 'text', 'name': 'Heading', 'locked': False,
             'style': {'color': '#ffffff', 'fontSize': 20}, 'text': 'Original'},
            {'id': 'detail', 'type': 'text', 'name': 'Detail', 'locked': False, 'style': {}, 'text': 'Detail'}]}]
    store.save(document, 1)
    saved = store.component_save('Card', 'card', 2)
    identifier = saved['library'][0]['id']
    inserted = store.component_insert(identifier, 'artboard-1', 3)
    return identifier, inserted['inserted_ids'][0]


def find(document, identifier):
    from dream.gui.design_board import _objects
    return _objects(document)[identifier][0]


def test_component_sync_keeps_overrides_and_assigns_new_child_ids(store):
    component_id, instance_id = setup_component(store)
    document = store.state()['board']
    instance = find(document, instance_id)
    instance['children'][0]['text'] = 'Owner wording'
    instance['children'][0]['style']['color'] = '#ff00ff'
    source = find(document, 'card')
    source['children'][0]['text'] = 'New definition'
    source['children'][0]['style']['fontSize'] = 30
    source['children'].append({'id': 'new-child', 'type': 'text', 'name': 'New', 'locked': False,
                               'style': {}, 'text': 'Added'})
    store.save(document, 4)
    store.component_save('Card', 'card', 5, component_id)
    updated = store.component_sync([instance_id], 6)['board']
    instance = find(updated, instance_id)
    assert instance['children'][0]['text'] == 'Owner wording'
    assert instance['children'][0]['style'] == {'color': '#ff00ff', 'fontSize': 30}
    assert instance['children'][-1]['text'] == 'Added'
    assert instance['children'][-1]['id'] != 'new-child'
    assert find(updated, 'new-child')['text'] == 'Added'
    assert store.undo(7)['board']['artboards'] == document['artboards']


def test_component_state_switch_is_repeatable_and_detach_undoable(store):
    component_id, instance_id = setup_component(store)
    document = store.state()['board']
    other = copy.deepcopy(find(document, 'card'))
    other['id'] = 'other-card'
    other['children'] = []
    other['style']['background'] = '#334455'
    document['artboards'][0]['children'].append(other)
    store.save(document, 4)
    store.component_save('Card', 'other-card', 5, component_id, 'empty')
    first = store.component_sync([instance_id], 6, 'empty')['board']
    assert find(first, instance_id)['children'] == []
    assert find(first, instance_id)['style']['background'] == '#334455'
    second = store.component_sync([instance_id], 7, 'default')['board']
    assert len(find(second, instance_id)['children']) == 2
    assert find(second, instance_id)['style']['background'] == '#111111'
    detached = store.component_detach([instance_id], 8)
    assert 'component' not in find(detached['board'], instance_id)
    assert 'component' in find(store.undo(9)['board'], instance_id)


def test_component_owner_deletions_and_reorders_survive_sync(store):
    component_id, instance_id = setup_component(store)
    document = store.state()['board']
    instance = find(document, instance_id)
    removed_id = instance['children'].pop(0)['id']
    find(document, 'detail')['text'] = 'Updated detail'
    store.save(document, 4)
    store.component_save('Card', 'card', 5, component_id)
    updated = store.component_sync([instance_id], 6)['board']
    assert len(find(updated, instance_id)['children']) == 1
    assert find(updated, instance_id)['children'][0]['text'] == 'Updated detail'
    assert removed_id in find(updated, instance_id)['component']['node_ids'].values()


def test_component_batch_lock_failure_is_atomic_and_expired_baseline_refused(store):
    component_id, instance_id = setup_component(store)
    second = store.component_insert(component_id, 'artboard-1', 4)['inserted_ids'][0]
    document = store.state()['board']
    find(document, second)['children'][0]['locked'] = True
    find(document, 'heading')['text'] = 'New definition'
    store.save(document, 5)
    store.component_save('Card', 'card', 6, component_id)
    before = store.path.read_bytes()
    with pytest.raises(BoardError, match='Unlock'):
        store.component_sync([instance_id, second], 7)
    assert store.path.read_bytes() == before
    for index in range(6):
        state = store.state()
        document = state['board']
        find(document, 'heading')['text'] = f'Change {index}'
        saved = store.save(document, document['revision'])
        store.component_save('Card', 'card', saved['board']['revision'], component_id)
    with pytest.raises(BoardError, match='expired'):
        store.component_sync([instance_id], store.state()['board']['revision'])


def test_named_version_limit_and_bad_extensions_preserve_state(store):
    store.create('blank', 0)
    for index in range(10):
        store.version_save(f'Version {index}', index + 1)
    before = store.path.read_bytes()
    with pytest.raises(BoardError, match='10'):
        store.version_save('Overflow', 11)
    assert store.path.read_bytes() == before
    for extension in ({'responsive': {'watch': {}}}, {'frame': {'x': 0, 'y': 0, 'width': True, 'height': 2}},
                      {'component': {'id': 'c', 'state': 'default', 'version': 1, 'node_ids': {'a': []}}}):
        document = store.state()['board']
        node = image_node()
        node.update(extension)
        document['artboards'][0]['children'] = [node]
        with pytest.raises(BoardError):
            store.save(document, 11)
        assert store.path.read_bytes() == before


def test_checks_do_not_claim_contrast_through_translucency_or_inherit_padding(store):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [{'id': 'group', 'type': 'group', 'name': 'Group', 'locked': False,
        'style': {'background': '#ffffff88', 'padding': 100}, 'children': [
            {'id': 'text', 'type': 'text', 'name': 'Text', 'locked': False, 'style': {'color': '#000000'},
             'text': 'A', 'frame': {'x': 0, 'y': 0, 'width': 100, 'height': 30}}]}]
    store.save(document, 1)
    assert not store.design_check(2)['checks']
    document = store.state()['board']
    document['artboards'][0]['children'][0]['style'] = {'background': '#000000', 'opacity': 0.5}
    store.save(document, 2)
    assert not store.design_check(3)['checks']


def test_append_import_initial_and_existing_are_detached_and_undoable(store):
    from dream.gui.design_board import template_document
    imported = template_document('blank')
    imported['artboards'][0]['children'] = [image_node()]
    imported['artboards'][0]['import_source'] = {'name': 'Deck.potx', 'sha256': 'b' * 64, 'format': 'potx', 'page': 2}
    initial = store.append_document(imported, 0)['board']
    assert initial['artboards'][0]['children'][0]['id'] != 'photo'
    updated = store.append_document(imported, 1)['board']
    assert len(updated['artboards']) == 2
    assert len({board['children'][0]['id'] for board in updated['artboards']}) == 2
    assert store.undo(2)['board']['artboards'] == initial['artboards']


def test_component_annotations_are_remapped_and_protected_on_sync(store):
    component_id, instance_id = setup_component(store)
    document = store.state()['board']
    instance = find(document, instance_id)
    child_id = instance['children'][0]['id']
    document['notes'] = [{'id': 'note', 'artboard_id': 'artboard-1', 'node_id': child_id, 'text': 'Preserve this'}]
    document['artboards'][0]['markup'] = [{'id': 'mark', 'type': 'pen', 'points': [[0, 0], [10, 10]],
        'color': '#ffffff', 'width': 1, 'node_id': child_id}]
    find(document, 'card')['children'].pop(0)
    store.save(document, 4)
    store.component_save('Card', 'card', 5, component_id)
    before = store.path.read_bytes()
    with pytest.raises(BoardError, match='annotated'):
        store.component_sync([instance_id], 6)
    assert store.path.read_bytes() == before
    # Reuse a detached snapshot of this annotated instance without losing either association.
    saved = store.template_save('Annotated copy', 6, [instance_id])
    template_id = saved['library'][-1]['id']
    copied = store.template_insert(template_id, 7, 'artboard-1')['board']
    new_instance = copied['artboards'][0]['children'][-1]
    new_child = new_instance['children'][0]['id']
    assert new_child != child_id
    assert copied['notes'][-1]['node_id'] == new_child
    assert copied['artboards'][0]['markup'][-1]['node_id'] == new_child
    assert new_child in new_instance['component']['node_ids'].values()


def test_component_definition_annotation_insert_remaps_notes_and_markup(store):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [image_node()]
    document['notes'] = [{'id': 'note', 'artboard_id': 'artboard-1', 'node_id': 'photo', 'text': 'Crop carefully'}]
    document['artboards'][0]['markup'] = [{'id': 'mark', 'type': 'pen', 'points': [[0, 0], [10, 10]],
        'color': '#ffffff', 'width': 1, 'node_id': 'photo'}]
    store.save(document, 1)
    component_id = store.component_save('Image', 'photo', 2)['library'][0]['id']
    inserted = store.component_insert(component_id, 'artboard-1', 3)
    child = inserted['inserted_ids'][0]
    assert inserted['board']['notes'][-1]['node_id'] == child
    assert inserted['board']['artboards'][0]['markup'][-1]['node_id'] == child
    assert inserted['board']['notes'][-1]['id'] != 'note'


@pytest.mark.parametrize('binding', [
    {'path': '../file.html', 'component': 'Card'}, {'path': '/file.html', 'component': 'Card'},
    {'path': 'a\\b.html', 'component': 'Card'}, {'path': 'https://x', 'component': 'Card'},
    {'path': 'a.html', 'component': 'Card', 'property': []},
    {'path': 'a.html', 'component': 'Card', 'format': 'execute'},
    {'path': 'a.html', 'component': 'Card', 'match': 'x' * 2001},
    {'path': 'a.html', 'component': 'Card', 'prefix': 'x' * 501},
    {'path': 'a.html', 'component': 'Card', 'command': 'shell'},
])
def test_untrusted_source_binding_schema_rejects_paths_and_executable_fields(store, binding):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [image_node()]
    document['artboards'][0]['children'][0]['source_binding'] = binding
    with pytest.raises(BoardError):
        store.save(document, 1)
    assert store.state()['board']['revision'] == 1


@pytest.mark.parametrize('target,action_type', [('missing', 'toggle'), ('artboard-1', 'toggle'),
    ('photo', 'navigate'), ('photo', 'dialog'), ('photo', 'close'), ('photo', 'execute'), ([], 'toggle')])
def test_prototype_action_validation_is_atomic(store, target, action_type):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [image_node(), {'id': 'button', 'type': 'control', 'name': 'Go',
        'locked': False, 'style': {}, 'control': {'kind': 'button', 'label': 'Go',
        'action': {'type': action_type, 'target_id': target}}}]
    with pytest.raises(BoardError):
        store.save(document, 1)
    assert store.state()['board']['revision'] == 1


def test_phone_checks_match_preview_width_and_responsive_frames(store):
    document = store.create('blank', 0)['board']
    document['artboards'][0].update(width=1200, children=[image_node()])
    node = document['artboards'][0]['children'][0]
    node['frame'].update(x=300, width=200)
    node['responsive'] = {'phone': {'width': 80}}
    store.save(document, 1)
    assert not any(check['code'] == 'outside-parent' for check in store.design_check(2, 'phone')['checks'])
    document = store.state()['board']
    document['artboards'][0]['children'][0]['responsive']['phone']['width'] = 100
    store.save(document, 2)
    assert any(check['code'] == 'outside-parent' for check in store.design_check(3, 'phone')['checks'])
    assert not any(check['code'] == 'outside-parent' for check in store.design_check(3, 'desktop')['checks'])


def test_model_cannot_smuggle_source_binding_in_nested_group(store):
    store.create('blank', 0)
    node = {'id': 'group', 'type': 'group', 'name': 'Group', 'locked': False, 'style': {},
        'children': [{'id': 'inner', 'type': 'shape', 'name': 'Inner', 'locked': False, 'style': {},
            'source_binding': {'path': 'card.html', 'component': 'Card'}}]}
    with pytest.raises(BoardError, match='owner'):
        store.patch([{'op': 'add_node', 'parent_id': 'artboard-1', 'node': node}], 1)
    assert store.state()['board']['revision'] == 1


def test_model_can_edit_image_frame_and_responsive_style_atomically_with_review(store):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [image_node()]
    store.save(document, 1)
    result = store.patch([
        {'op': 'set_image', 'id': 'photo', 'image': {'alt': 'Revised description', 'fit': 'contain'}},
        {'op': 'set_frame', 'id': 'photo', 'frame': {'x': 5, 'y': 6, 'width': 100, 'height': 80}},
        {'op': 'set_responsive', 'id': 'photo', 'breakpoint': 'phone', 'style': {'opacity': 0.75}},
    ], 2)
    photo = result['board']['artboards'][0]['children'][0]
    assert photo['image']['asset_id'] == 'a' * 64
    assert photo['image']['fit'] == 'contain'
    assert photo['frame'] == {'x': 5, 'y': 6, 'width': 100, 'height': 80}
    assert photo['responsive']['phone'] == {'width': 150, 'fontSize': 12, 'opacity': 0.75}
    assert result['model_review']['can_revert']
    assert store.review_revert(3)['board']['artboards'] == document['artboards']


@pytest.mark.parametrize('operation', [
    {'op': 'set_image', 'id': 'photo', 'image': {'asset_id': 'https://external.test/image.png'}},
    {'op': 'set_image', 'id': 'photo', 'image': {'source_binding': {}}},
    {'op': 'set_image', 'id': 'photo', 'image': {'crop': {'x': 0.9, 'y': 0, 'width': 1, 'height': 1}}},
    {'op': 'set_frame', 'id': 'photo', 'frame': {'x': 0, 'y': 0, 'width': 0, 'height': 1}},
    {'op': 'set_frame', 'id': 'artboard-1', 'frame': {'x': 0, 'y': 0, 'width': 1, 'height': 1}},
    {'op': 'set_responsive', 'id': 'photo', 'breakpoint': 'watch', 'style': {}},
    {'op': 'set_responsive', 'id': 'photo', 'breakpoint': [], 'style': {}},
    {'op': 'set_responsive', 'id': 'photo', 'breakpoint': 'phone', 'style': {'background': 'url(evil)'}},
])
def test_model_studio_patch_bad_fields_roll_back_earlier_operations(store, operation):
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [image_node()]
    store.save(document, 1)
    before = store.path.read_bytes()
    with pytest.raises(BoardError):
        store.patch([{'op': 'set_style', 'id': 'photo', 'style': {'opacity': 1}}, operation], 2)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize('operation', [
    {'op': 'set_frame', 'id': 'group', 'frame': {'x': 0, 'y': 0, 'width': 100, 'height': 100}},
    {'op': 'set_responsive', 'id': 'group', 'breakpoint': 'phone', 'style': {'fontSize': 40}},
    {'op': 'set_image', 'id': 'photo', 'image': {'alt': 'Changed'}},
])
def test_model_studio_patch_respects_locked_descendants(store, operation):
    document = store.create('blank', 0)['board']
    photo = image_node()
    photo['locked'] = True
    document['artboards'][0]['children'] = [{'id': 'group', 'type': 'group', 'name': 'Group',
        'locked': False, 'style': {}, 'children': [photo]}]
    store.save(document, 1)
    with pytest.raises(BoardError, match='locked'):
        store.patch([operation], 2)


@pytest.mark.parametrize('fields', [{'property': 'text'}, {'match': 'Title'}, {'format': 'raw'},
    {'prefix': 'before'}, {'suffix': 'after'}, {'prefix': 'a\rb', 'suffix': 'end'}])
def test_source_binding_rejects_incomplete_mapping_and_bare_carriage_return(store, fields):
    document = store.create('blank', 0)['board']
    photo = image_node()
    photo['source_binding'] = {'path': 'card.html', 'component': 'Card', **fields}
    document['artboards'][0]['children'] = [photo]
    with pytest.raises(BoardError):
        store.save(document, 1)


def test_source_binding_preserves_windows_line_endings_in_context(store):
    document = store.create('blank', 0)['board']
    photo = image_node()
    photo['source_binding'] = {'path': 'card.html', 'component': 'Card', 'property': 'color',
        'match': '#fff', 'format': 'css-value', 'prefix': '<style>\r\ncolor:', 'suffix': ';\r\n</style>'}
    document['artboards'][0]['children'] = [photo]
    saved = store.save(document, 1)
    assert saved['board']['artboards'][0]['children'][0]['source_binding'] == photo['source_binding']
