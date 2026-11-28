"""Workspace-scoped feedback and live mock dialogs in isolated Chromium stores."""
import asyncio
import re

import pytest
from playwright.async_api import expect

from dream.gui.design_board import DesignBoardStore
from test_design_board_ui import create, saved, title

pytest_plugins = ['test_design_board_ui']


async def switch(page, workspace, session):
    await page.evaluate('''([workspace, session_id]) => {
        window.dispatchEvent(new Event('dream:project-reset'));
        window.DREAM_SESSION = {workspace, session_id};
        window.dispatchEvent(new CustomEvent('dream:event', {detail: {
            m: {kind: 'hello', data: window.DREAM_SESSION}}}));
    }''', [str(workspace), session])
    await page.get_by_role('button', name='Reload saved', exact=True).click()
    await saved(page)


async def use_store(page, store):
    async def route(request):
        if request.request.method == 'GET':
            result = store.state()
        else:
            data = request.request.post_data_json
            assert data['workspace'] == str(store.workspace)
            result = store.save(data['document'], data['expected_revision'])
        await request.fulfill(json=result)
    await page.route('http://board.test/api/design-board', route)


@pytest.mark.parametrize('other_session', [False, True])
async def test_feedback_returns_only_to_origin_workspace_session_and_target(board, tmp_path, other_session):
    page, store, state = board
    await create(page)
    await title(page)
    await page.get_by_label('Design feedback').fill('Origin feedback')
    alternate = store
    workspace = tmp_path
    if not other_session:
        workspace = tmp_path / 'other'
        workspace.mkdir()
        alternate = DesignBoardStore(workspace, root=tmp_path / 'other-store')
        alternate.create('lucid', 0)
    await use_store(page, alternate)
    await switch(page, workspace, 'other-session')
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('')
    await page.get_by_label('Design feedback').fill('Other feedback')
    await use_store(page, store)
    await switch(page, tmp_path, 'fixture')
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('Origin feedback')
    await page.get_by_role('button', name='Save note', exact=True).click()
    await saved(page)
    assert store.state()['board']['notes'][-1]['text'] == 'Origin feedback'
    await use_store(page, alternate)
    await switch(page, workspace, 'other-session')
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('Other feedback')
    assert not state['errors']


async def test_feedback_removed_target_quarantined_and_undo_restores(board):
    page, store, _ = board
    await create(page)
    await title(page)
    await page.get_by_label('Design feedback').fill('Title feedback')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Delete', exact=True).click()
    await saved(page)
    await page.locator('[data-layer-id="agent-1"]').click()
    await expect(page.get_by_label('Design feedback')).to_have_value('')
    await page.get_by_role('button', name='Undo board edit').click()
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('Title feedback')
    assert store.state()['board']['notes'] == []


async def test_feedback_stage_reentrancy_does_not_clear_new_draft(board):
    page, _, state = board
    await create(page)
    await title(page)
    await page.get_by_label('Design feedback').fill('First request')
    await page.evaluate('''() => window.addEventListener('dream:design-feedback', () => {
        const field = document.querySelector('[aria-label="Design feedback"]');
        field.value = 'New request while staging';
        field.dispatchEvent(new Event('input', {bubbles: true}));
    }, {once: true})''')
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    await page.evaluate('DreamDesignBoard.setDocked(false)')
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('New request while staging')
    assert 'First request' in (await page.evaluate('window.feedback'))[-1]['text']
    assert not state['errors']


async def test_late_note_save_ack_preserves_new_feedback_and_dirty_board_cancel(board):
    page, store, _ = board
    await create(page)
    await title(page)
    pending = asyncio.Event()
    release = asyncio.Event()

    async def hold_save(request):
        data = request.request.post_data_json
        result = store.save(data['document'], data['expected_revision'])
        pending.set()
        await release.wait()
        await request.fulfill(json=result)

    await page.route('http://board.test/api/design-board', hold_save)
    await page.get_by_label('Design feedback').fill('Saved note')
    await page.get_by_role('button', name='Save note', exact=True).click()
    await asyncio.wait_for(pending.wait(), 5)
    await page.get_by_label('Design feedback').fill('New unsent feedback')
    release.set()
    await saved(page)
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('New unsent feedback')
    await page.get_by_label('Text', exact=True).fill('Unsaved title')
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.evaluate('DreamDesignBoard.reload()')
    await expect(page.get_by_label('Text', exact=True)).to_have_value('Unsaved title')
    assert await page.evaluate('DreamDesignBoard.isDirty()')


def make_prototype(store):
    document = store.create('blank', 0)['board']
    def node(identifier, kind, **extra):
        return {'id': identifier, 'name': identifier, 'type': kind, 'locked': False, 'style': {}, **extra}
    document['artboards'][0]['children'] = [
        node('content', 'group', children=[
            node('target', 'text', text='Hideable text'),
            node('choice', 'control', control={'kind': 'select', 'label': 'Choice', 'value': 'one',
                 'options': [{'label': 'One', 'value': 'one'}, {'label': 'Two', 'value': 'two'}]}),
            node('entry', 'control', control={'kind': 'input', 'label': 'Draft input', 'value': ''}),
            node('toggle', 'control', control={'kind': 'button', 'label': 'Toggle text',
                 'action': {'type': 'toggle', 'target_id': 'target'}}),
            node('navigate', 'control', control={'kind': 'button', 'label': 'Next artboard',
                 'action': {'type': 'navigate', 'target_id': 'second'}})]),
        node('open', 'control', control={'kind': 'button', 'label': 'Open dialog',
             'action': {'type': 'dialog', 'target_id': 'content'}})]
    document['artboards'].append({'id': 'second', 'title': 'Second artboard', 'x': 500,
        'y': 0, 'width': 400, 'height': 500, 'background': '#111118', 'children': []})
    store.save(document, 1)


async def test_dialog_toggle_dropdown_keyboard_navigation_and_reset_are_temporary(board):
    page, store, state = board
    make_prototype(store)
    await page.evaluate('DreamDesignBoard.reload()')
    await saved(page)
    original = store.path.read_bytes()
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('.db-world').get_by_role('button', name='Open dialog', exact=True).click()
    dialog = page.get_by_role('dialog', name='Prototype dialog')
    await dialog.get_by_role('combobox', name='Choice').focus()
    await dialog.get_by_role('combobox', name='Choice').select_option('two')
    await expect(dialog.get_by_role('combobox', name='Choice')).to_be_focused()
    await dialog.get_by_role('button', name='Toggle text').focus()
    await page.keyboard.press('Enter')
    await expect(dialog.locator('[data-node-id="target"]')).to_be_hidden()
    await expect(dialog.get_by_role('button', name='Toggle text')).to_be_focused()
    await expect(dialog.get_by_role('combobox', name='Choice')).to_have_value('two')
    await expect(page.locator('.db-world').get_by_role('combobox', name='Choice')).to_have_value('two')
    await page.keyboard.press('Enter')
    await expect(dialog.locator('[data-node-id="target"]')).to_be_visible()
    await page.keyboard.press('Escape')
    await expect(dialog).to_have_count(0)
    await expect(page.locator('.db-world').get_by_role('button', name='Open dialog', exact=True)).to_be_focused()
    await page.keyboard.press('Enter')
    await expect(dialog.get_by_role('combobox', name='Choice')).to_have_value('two')
    await dialog.get_by_role('button', name='Next artboard').click()
    await expect(dialog).to_have_count(0)
    await expect(page.locator('[data-artboard-id="second"]')).to_have_class(re.compile('.*db-preview-active.*'))
    await page.get_by_role('button', name='Reset preview', exact=True).click()
    await expect(page.locator('.db-world').get_by_role('combobox', name='Choice')).to_have_value('one')
    assert store.path.read_bytes() == original
    assert not state['errors']


@pytest.mark.parametrize('exit_action', ['close', 'workspace'])
async def test_active_mock_dialog_cleanup(board, exit_action):
    page, store, state = board
    make_prototype(store)
    await page.evaluate('DreamDesignBoard.reload()')
    await saved(page)
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('.db-world').get_by_role('button', name='Open dialog', exact=True).click()
    if exit_action == 'close':
        await page.evaluate('DreamDesignBoard.close()')
        await page.evaluate('DreamDesignBoard.open()')
    else:
        await page.evaluate('window.dispatchEvent(new Event("dream:project-reset"))')
    await expect(page.get_by_role('dialog', name='Prototype dialog')).to_have_count(0)
    assert not state['errors']


async def test_feedback_stage_scope_change_and_return_keep_origin_draft(board, tmp_path):
    page, _, state = board
    await create(page)
    await title(page)
    await page.get_by_label('Design feedback').fill('Keep origin on a conversation change')
    await page.evaluate('''() => window.addEventListener('dream:design-feedback', () => {
        window.dispatchEvent(new Event('dream:project-reset'));
        window.DREAM_SESSION = {...window.DREAM_SESSION, session_id: 'new-session'};
    }, {once: true})''')
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    await expect(page.get_by_label('Design feedback')).to_be_disabled()
    await expect(page.get_by_label('Design feedback')).to_have_value('')
    await switch(page, tmp_path, 'new-session')
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('')
    await switch(page, tmp_path, 'fixture')
    await title(page)
    await expect(page.get_by_label('Design feedback')).to_have_value('Keep origin on a conversation change')
    assert await page.evaluate('''() => {
        const event = new Event('beforeunload', {cancelable:true});
        window.dispatchEvent(event); return event.defaultPrevented;
    }''')
    assert not state['errors']


async def test_mock_input_blur_does_not_swallow_next_pointer_action(board):
    page, store, _ = board
    make_prototype(store)
    await page.evaluate('DreamDesignBoard.reload()')
    await saved(page)
    original = store.path.read_bytes()
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('.db-world').get_by_role('button', name='Open dialog', exact=True).click()
    dialog = page.get_by_role('dialog', name='Prototype dialog')
    await dialog.get_by_role('textbox', name='Draft input').fill('Temporary input')
    box = await dialog.get_by_role('button', name='Toggle text').bounding_box()
    await page.mouse.click(box['x'] + box['width']/2, box['y'] + box['height']/2)
    await expect(dialog.locator('[data-node-id="target"]')).to_be_hidden()
    await expect(dialog.get_by_role('textbox', name='Draft input')).to_have_value('Temporary input')
    assert store.path.read_bytes() == original
