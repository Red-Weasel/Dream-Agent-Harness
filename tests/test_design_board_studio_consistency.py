"""Preview widths, parent bounds and reusable prototype targets agree across workflows."""
import copy

import pytest

from dream.gui.design_board import DesignBoardStore, template_document
from dream.gui.design_board_studio import design_checks


@pytest.mark.parametrize('native,x,desktop_outside,base_outside', [(400, 600, False, True),
                                                                (2000, 1500, True, False)])
def test_desktop_checks_use_display_width_and_base_uses_native_width(native, x, desktop_outside, base_outside):
    board = template_document('blank')
    board['artboards'][0]['width'] = native
    board['artboards'][0]['children'] = [{'id': 'label', 'type': 'text', 'name': 'Label',
        'locked': False, 'style': {}, 'text': 'Label', 'frame': {'x': x, 'y': 0, 'width': 100, 'height': 60}}]
    assert any(item['code'] == 'outside-parent' for item in design_checks(board, 'desktop')) is desktop_outside
    assert any(item['code'] == 'outside-parent' for item in design_checks(board, 'base')) is base_outside


def test_numeric_group_dimensions_bound_children_without_frame():
    board = template_document('blank')
    board['artboards'][0]['children'] = [{'id': 'group', 'type': 'group', 'name': 'Group',
        'locked': False, 'style': {'width': 200, 'height': 200},
        'responsive': {'phone': {'width': 350}}, 'children': [
            {'id': 'label', 'type': 'text', 'name': 'Label', 'locked': False, 'style': {}, 'text': 'Label',
             'frame': {'x': 250, 'y': 0, 'width': 50, 'height': 60}}]}]
    assert any(item['id'] == 'label' and item['code'] == 'outside-parent' for item in design_checks(board, 'base'))
    assert not any(item['id'] == 'label' and item['code'] == 'outside-parent' for item in design_checks(board, 'phone'))


@pytest.fixture
def navigation(tmp_path):
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    store = DesignBoardStore(workspace, tmp_path / 'private')
    board = store.create('blank', 0)['board']
    origin = board['artboards'][0]
    origin['children'] = [{'id': 'card', 'type': 'group', 'name': 'Card', 'locked': False, 'style': {}, 'children': [
        {'id': 'go', 'type': 'control', 'name': 'Go', 'locked': False, 'style': {},
         'control': {'kind': 'button', 'label': 'Go', 'action': {'type': 'navigate', 'target_id': origin['id']}}},
        {'id': 'dialog', 'type': 'group', 'name': 'Dialog', 'locked': False, 'style': {}, 'children': []}]}]
    destination = copy.deepcopy(origin)
    destination.update(id='destination', title='Destination', x=500, children=[])
    board['artboards'].append(destination)
    store.save(board, 1)
    return store


def test_object_template_self_navigation_uses_destination_artboard(navigation):
    store = navigation
    saved = store.template_save('Go button', 2, ['go'])
    inserted = store.template_insert(saved['library'][0]['id'], 3, 'destination')
    button = inserted['board']['artboards'][1]['children'][0]
    assert button['control']['action'] == {'type': 'navigate', 'target_id': 'destination'}
    assert store.undo(4)['board']['artboards'][1]['children'] == []


def test_component_self_navigation_and_later_action_changes_are_not_owner_overrides(navigation):
    store = navigation
    saved = store.component_save('Card', 'card', 2)
    component_id = saved['library'][0]['id']
    inserted = store.component_insert(component_id, 'destination', 3)
    instance = inserted['board']['artboards'][1]['children'][0]
    assert instance['children'][0]['control']['action']['target_id'] == 'destination'
    changed = store.state()['board']
    changed['artboards'][0]['children'][0]['children'][0]['control']['action'] = {'type': 'dialog', 'target_id': 'dialog'}
    store.save(changed, 4)
    store.component_save('Card', 'card', 5, component_id)
    result = store.component_sync([instance['id']], 6)
    updated = result['board']['artboards'][1]['children'][0]
    assert updated['children'][0]['control']['action'] == {'type': 'dialog', 'target_id': updated['children'][1]['id']}
