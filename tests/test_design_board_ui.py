"""Direct board manipulation in Chromium using the real private document store; no model."""
import asyncio
import json
import re
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.design_board import BoardConflict, BoardError, DesignBoardStore

STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'
SHOTS = Path(__file__).resolve().parents[1] / 'artifacts/dream355-board-editor'


@pytest.fixture
async def board(tmp_path):
    store = DesignBoardStore(tmp_path, root=tmp_path / 'private-boards')
    state = {'posts': [], 'fail': False, 'events': [], 'errors': []}
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page(viewport={'width': 1440, 'height': 960})
        page.set_default_timeout(5000)
        page.on('pageerror', lambda e: state['errors'].append(str(e)))
        async def route(request):
            if request.request.url.endswith('/api/design-board'):
                if request.request.method == 'GET':
                    await request.fulfill(json=store.state())
                    return
                data = request.request.post_data_json
                state['posts'].append(data)
                if state['fail']:
                    await request.fulfill(status=409, json={'error': 'A newer revision exists.'})
                    return
                try:
                    assert data['workspace'] == str(tmp_path)
                    action, rev = data['action'], data['expected_revision']
                    if action == 'create':
                        result = store.create(data['template'], rev)
                    elif action == 'save':
                        result = store.save(data['document'], rev)
                    else:
                        result = getattr(store, action)(rev)
                    await request.fulfill(json=result)
                except (BoardError, BoardConflict) as error:
                    await request.fulfill(status=409, json={'error': str(error)})
                return
            await request.fulfill(content_type='text/html', body='<html><head></head><body><textarea id="input"></textarea><button id="send">Send</button></body></html>')
        await page.route('http://board.test/**', route)
        await page.goto('http://board.test/')
        await page.add_style_tag(path=str(STATIC / 'design-board.css'))
        await page.add_script_tag(content='const TOKEN="fixture-token"; window.DREAM_SESSION=' + json.dumps({'workspace': str(tmp_path), 'session_id': 'fixture'}) + ';window.feedback=[];window.addEventListener("dream:design-feedback",e=>window.feedback.push(e.detail));')
        await page.add_script_tag(path=str(STATIC / 'design-board.js'))
        await page.evaluate('DreamDesignBoard.open()')
        yield page, store, state
        await browser.close()


async def create(page):
    await page.get_by_role('button', name='Start with Lucid cards').click()
    await expect(page.locator('.db-artboard')).to_have_count(3)
    await expect(page.locator('.db-status')).to_have_text('All changes saved')


async def saved(page):
    await expect(page.locator('.db-status')).to_have_text('All changes saved')


async def add_element(page, name):
    await page.get_by_role('button', name='Add element', exact=True).click()
    await page.locator('.db-add-menu').get_by_role('button', name=name, exact=True).click()


async def choose_markup(page, name):
    if not await page.get_by_role('button', name=name, exact=True).is_visible():
        await page.get_by_role('button', name='Markup', exact=True).click()
    await page.get_by_role('button', name=name, exact=True).click()


async def title(page):
    await page.locator('[data-layer-id="agent-1-title"]').click()


async def test_direct_text_style_save_reopen_and_history(board):
    page, store, state = board
    assert not state['posts'] and store.state()['board'] is None
    await create(page)
    await title(page)
    await page.locator('[data-node-id="agent-1-title"]').dblclick()
    await page.keyboard.press('Control+a')
    await page.keyboard.type('Dream Builder')
    await page.keyboard.press('Control+Enter')
    await saved(page)
    await page.get_by_label('Font size', exact=True).fill('36')
    await page.get_by_label('Font size', exact=True).press('Tab')
    await saved(page)
    await page.get_by_label('Weight', exact=True).select_option('500')
    await saved(page)
    await page.evaluate('DreamDesignBoard.close(); DreamDesignBoard.open()')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Dream Builder')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-size', '36px')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-weight', '500')
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-weight', '700')
    await page.get_by_role('button', name='Redo board edit').click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-weight', '500')
    assert not state['errors']


async def test_reorder_drag_keyboard_and_lock(board):
    page, store, state = board
    await create(page)
    await page.locator('[data-layer-id="agent-1-task"]').drag_to(page.locator('[data-layer-id="agent-1-header"]'))
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][0]['id'] == 'agent-1-task'
    await page.get_by_role('button', name='Move later', exact=True).click()
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][0]['id'] == 'agent-1-header'
    await title(page)
    await page.get_by_role('button', name='Lock layer', exact=True).click()
    await saved(page)
    await expect(page.get_by_label('Text', exact=True)).to_be_disabled()
    await page.locator('[data-node-id="agent-1-title"]').dblclick()
    assert await page.locator('[data-node-id="agent-1-title"]').get_attribute('contenteditable') != 'true'
    await page.get_by_role('button', name='Unlock layer', exact=True).click()
    await saved(page)
    await expect(page.get_by_label('Text', exact=True)).to_be_enabled()
    assert not state['errors']


async def test_failed_save_keeps_draft_and_explicit_reload(board):
    page, store, state = board
    await create(page)
    await title(page)
    state['fail'] = True
    await page.get_by_label('Text', exact=True).fill('Unsaved owner work')
    await page.get_by_label('Text', exact=True).press('Tab')
    await expect(page.locator('.db-alert')).to_contain_text('A newer revision exists')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Unsaved owner work')
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Builder'
    async with page.expect_download() as download:
        await page.get_by_role('button', name='Download draft', exact=True).click()
    assert (await download.value).suggested_filename.endswith('.json')
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.get_by_role('button', name='Reload saved', exact=True).click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Unsaved owner work')
    state['fail'] = False
    await page.get_by_role('button', name='Retry save', exact=True).click()
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Unsaved owner work'
    assert not state['errors']


async def test_feedback_only_stages_and_refusal_keeps_request(board):
    page, _, state = board
    await create(page)
    await title(page)
    await page.get_by_label('Design feedback').fill('Add a confidence metric and preserve my title.')
    await page.evaluate('window.refuse = e => {e.detail.error="Chat is unavailable";e.preventDefault()}; window.addEventListener("dream:design-feedback",window.refuse)')
    await page.get_by_role('button', name='Add to chat draft').click()
    await expect(page.locator('.db-status')).to_have_text('Chat is unavailable')
    await expect(page.get_by_label('Design feedback')).to_have_value('Add a confidence metric and preserve my title.')
    await page.evaluate('window.removeEventListener("dream:design-feedback",window.refuse)')
    await page.get_by_role('button', name='Add to chat draft').click()
    assert len(await page.evaluate('window.feedback')) == 2
    assert 'read_design_board' in (await page.evaluate('window.feedback'))[-1]['text']
    assert all(p['action'] != 'prompt' for p in state['posts'])
    await expect(page.locator('#design-board')).to_have_class(re.compile(r'.*db-beside.*'))


async def test_pointer_move_resize_and_narrow_keyboard_capture(board):
    page, store, state = board
    await create(page)
    before = store.state()['board']['revision']
    title_box = await page.locator('.db-artboard-title').first.bounding_box()
    await page.mouse.move(title_box['x'] + 40, title_box['y'] + 10)
    await page.mouse.down()
    await page.mouse.move(title_box['x'] + 90, title_box['y'] + 30, steps=8)
    await page.mouse.up()
    await saved(page)
    assert store.state()['board']['revision'] == before + 1
    assert store.state()['board']['artboards'][0]['x'] > 0
    resize_box = await page.locator('.db-resize').first.bounding_box()
    await page.mouse.move(resize_box['x'] + 10, resize_box['y'] + 10)
    await page.mouse.down()
    await page.mouse.move(resize_box['x'] + 40, resize_box['y'] + 30, steps=8)
    await page.mouse.up()
    await saved(page)
    assert store.state()['board']['artboards'][0]['width'] > 420
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'board-desktop.png'))
    await page.set_viewport_size({'width': 390, 'height': 844})
    await page.get_by_role('button', name='Fit all', exact=True).click()
    await page.get_by_role('button', name='Properties', exact=True).click()
    await expect(page.locator('.db-inspector')).to_be_visible()
    assert await page.locator('#design-board').evaluate('(n)=>n.scrollWidth<=n.clientWidth')
    await page.screenshot(path=str(SHOTS / 'board-phone.png'))
    await page.get_by_role('button', name='Close', exact=True).focus()
    await page.keyboard.press('Escape')
    await page.keyboard.press('Escape')
    await expect(page.locator('#design-board')).not_to_be_visible()
    assert not state['errors']


async def test_add_layers_reference_and_workspace_fence(board):
    page, store, state = board
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await add_element(page, 'Group')
    await saved(page)
    await add_element(page, 'Text')
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][0]['children'][0]['type'] == 'text'
    await page.evaluate('DreamDesignBoard.addReference({key:"fixture",title:"Reference page",kind:"html"})')
    await saved(page)
    await expect(page.locator('.db-reference')).to_contain_text('Preview only')
    await page.evaluate('window.dispatchEvent(new CustomEvent("dream:project-reset"))')
    await expect(page.locator('.db-alert')).to_contain_text('workspace is changing')
    await expect(page.get_by_role('button', name='Add element', exact=True)).to_be_disabled()
    assert not state['errors']


async def test_model_refresh_preserves_dirty_draft(board):
    page, store, state = board
    await create(page)
    await title(page)
    state['fail'] = True
    await page.get_by_label('Text', exact=True).fill('My draft')
    await page.get_by_label('Text', exact=True).press('Tab')
    await expect(page.locator('.db-alert')).to_be_visible()
    await page.evaluate('window.dispatchEvent(new CustomEvent("dream:event",{detail:{m:{kind:"design_board",data:{}}}}))')
    await expect(page.locator('.db-alert')).to_contain_text('while you were editing')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('My draft')
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Builder'


async def test_unblurred_property_input_survives_model_update(board):
    page, _, _ = board
    await create(page)
    await title(page)
    await page.get_by_label('Text', exact=True).fill('Still typing this title')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Still typing this title')
    await page.evaluate('window.dispatchEvent(new CustomEvent("dream:event",{detail:{m:{kind:"design_board",data:{}}}}))')
    await expect(page.get_by_label('Text', exact=True)).to_have_value('Still typing this title')
    await expect(page.locator('.db-alert')).to_contain_text('while you were editing')
    assert await page.evaluate('DreamDesignBoard.isDirty()')


@pytest.mark.parametrize('action', ['read', 'create', 'undo'])
async def test_delayed_operation_does_not_cross_session_reset(board, action):
    page, store, _ = board
    if action == 'undo':
        await create(page)
        await title(page)
        await page.get_by_label('Text', exact=True).fill('Keep current title')
        await page.get_by_label('Text', exact=True).press('Tab')
        await saved(page)
    response = store.state()
    if action == 'create':
        response = store.create('lucid', 0)
    gate, started = asyncio.Event(), asyncio.Event()
    async def delayed(route):
        started.set()
        await gate.wait()
        await route.fulfill(json=response)
    await page.route('**/api/design-board', delayed)
    if action == 'read':
        await page.evaluate('void DreamDesignBoard.reload()')
    else:
        await page.get_by_role('button', name='Start with Lucid cards' if action == 'create' else 'Undo board edit').click()
    await asyncio.wait_for(started.wait(), 3)
    await page.evaluate('window.DREAM_SESSION.session_id="next";window.dispatchEvent(new CustomEvent("dream:project-reset"));window.dispatchEvent(new CustomEvent("dream:event",{detail:{m:{kind:"hello",data:{session_id:"next",workspace:"/another"}}}}))')
    gate.set()
    await page.wait_for_timeout(100)
    await expect(page.locator('.db-alert')).to_contain_text('workspace changed')
    await expect(page.get_by_role('button', name='Add element', exact=True)).to_be_disabled()
    if action == 'undo':
        await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Keep current title')
    else:
        await expect(page.locator('.db-artboard')).to_have_count(0)


async def test_pending_undo_disables_manual_editing(board):
    page, store, _ = board
    await create(page)
    await title(page)
    await page.get_by_label('Text', exact=True).fill('Before undo')
    await page.get_by_label('Text', exact=True).press('Tab')
    await saved(page)
    gate, started = asyncio.Event(), asyncio.Event()
    async def delayed(route):
        started.set()
        await gate.wait()
        await route.fulfill(json=store.undo(store.state()['board']['revision']))
    await page.route('**/api/design-board', delayed)
    await page.get_by_role('button', name='Undo board edit').click()
    await asyncio.wait_for(started.wait(), 3)
    await expect(page.get_by_label('Text', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Add element', exact=True)).to_be_disabled()
    await page.locator('[data-node-id="agent-1-title"]').dblclick()
    assert await page.locator('[data-node-id="agent-1-title"]').get_attribute('contenteditable') != 'true'
    gate.set()
    await expect(page.get_by_label('Text', exact=True)).to_be_enabled()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Builder')


async def test_custom_font_and_html_export_are_inert(board):
    page, _, state = board
    await create(page)
    await title(page)
    await page.get_by_label('Font family', exact=True).fill('Georgia, serif')
    await page.get_by_label('Font family', exact=True).press('Tab')
    await saved(page)
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_css('font-family', 'Georgia, serif')
    async with page.expect_download() as download:
        await page.get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Export HTML', exact=True).click()
    exported = (await (await download.value).path()).read_text()
    assert '<script' not in exported and 'onclick' not in exported
    assert 'Builder' in exported and 'Georgia, serif' in exported
    assert not state['errors']


async def test_signed_drag_and_position_input(board):
    page, store, state = board
    await create(page)
    box = await page.locator('.db-artboard-title').first.bounding_box()
    before = store.state()['board']['revision']
    await page.mouse.move(box['x'] + 40, box['y'] + 10)
    await page.mouse.down()
    await page.mouse.move(box['x'] - 20, box['y'] - 25, steps=8)
    await page.mouse.up()
    await saved(page)
    current = store.state()['board']
    assert current['revision'] == before + 1
    assert current['artboards'][0]['x'] < 0 and current['artboards'][0]['y'] < 0
    await page.get_by_label('X', exact=True).fill('-200')
    await page.get_by_label('X', exact=True).press('Tab')
    await saved(page)
    assert store.state()['board']['artboards'][0]['x'] == -200
    assert not state['errors']


async def draw_mark(page, tool, start=(80, 120), end=(220, 190)):
    await choose_markup(page, tool)
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.move(box['x'] + start[0], box['y'] + start[1])
    await page.mouse.down()
    await page.mouse.move(box['x'] + end[0], box['y'] + end[1], steps=12)
    await page.mouse.up()
    await saved(page)


@pytest.mark.parametrize('tool', ['Pen', 'Arrow', 'Rectangle', 'Highlight'])
async def test_markup_pointer_history_reload_and_cancel(board, tool):
    page, store, state = board
    await create(page)
    before = store.state()['board']['revision']
    await draw_mark(page, tool)
    current = store.state()['board']
    assert current['revision'] == before + 1
    mark = current['artboards'][0]['markup'][0]
    assert mark['type'] == tool.lower() and len(mark['points']) >= 2
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-mark-id]')).to_have_count(0)
    await page.get_by_role('button', name='Redo board edit').click()
    await expect(page.locator('[data-mark-id]')).to_have_count(1)
    await page.evaluate('DreamDesignBoard.close();DreamDesignBoard.open()')
    await expect(page.locator('[data-mark-id]')).to_have_count(1)
    await choose_markup(page, tool)
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.move(box['x'] + 100, box['y'] + 160)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 180, box['y'] + 220, steps=4)
    await page.keyboard.press('Escape')
    await page.mouse.up()
    await expect(page.locator('[data-mark-id]')).to_have_count(1)
    assert len(store.state()['board']['artboards'][0]['markup']) == 1
    assert not state['errors']


async def test_half_width_shape_label_fonts_and_native_selection(board):
    page, store, state = board
    await page.set_viewport_size({'width': 900, 'height': 850})
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await add_element(page, 'Shape')
    await saved(page)
    await expect(page.get_by_label('Font family', exact=True)).to_be_visible()
    await page.get_by_role('button', name='Edit text', exact=True).click()
    shape = page.locator('.db-shape')
    await expect(shape).to_have_attribute('contenteditable', 'true')
    await page.keyboard.press('Control+a')
    assert await page.evaluate('getSelection().toString()') == 'Shape label'
    await page.keyboard.type('Review ready')
    await page.keyboard.press('Control+Enter')
    await saved(page)
    await page.get_by_label('Font family', exact=True).fill('Georgia, serif')
    await page.get_by_label('Font family', exact=True).press('Tab')
    await saved(page)
    await expect(shape).to_have_css('font-family', 'Georgia, serif')
    assert store.state()['board']['artboards'][0]['children'][0]['text'] == 'Review ready'
    canvas = await page.locator('.db-canvas').bounding_box()
    host = await page.locator('#design-board').bounding_box()
    assert canvas['width'] > host['width'] * .9
    await page.get_by_role('button', name='Properties', exact=True).click()
    await expect(page.locator('.db-inspector')).to_be_visible()
    await page.get_by_role('button', name='Properties', exact=True).click()
    await expect(page.locator('.db-inspector')).not_to_be_visible()
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'markup-half-width.png'))
    await page.set_viewport_size({'width': 1800, 'height': 1000})
    await page.get_by_role('button', name='Beside chat', exact=True).click()
    await expect(page.locator('#design-board')).to_have_class(re.compile('.*db-compact.*'))
    canvas = await page.locator('.db-canvas').bounding_box()
    host = await page.locator('#design-board').bounding_box()
    assert canvas['width'] > host['width'] * .9
    await page.screenshot(path=str(SHOTS / 'markup-beside-chat.png'))
    assert not state['errors']


async def test_pinned_note_literal_export_scoped_feedback_and_mark_lock(board):
    page, store, state = board
    await create(page)
    await draw_mark(page, 'Arrow')
    await page.get_by_role('button', name='Lock mark', exact=True).click()
    await saved(page)
    await expect(page.get_by_role('button', name='Delete mark', exact=True)).to_be_disabled()
    await choose_markup(page, 'Select')
    await page.locator('.db-artboard-title').first.click()
    await choose_markup(page, 'Note')
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.click(box['x'] + 180, box['y'] + 190)
    literal = '<img src=x onerror="window.injected=true"> change color'
    await page.get_by_label('Note text', exact=True).fill(literal)
    await page.get_by_label('Note text', exact=True).press('Tab')
    await saved(page)
    assert store.state()['board']['notes'][0]['text'] == literal
    assert not await page.evaluate('Boolean(window.injected)')
    await page.get_by_label('Design feedback').fill('Use this note for this card only.')
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    events = await page.evaluate('window.feedback')
    assert len(events) == 1 and literal.replace('"', '\\"') in events[0]['text']
    assert events[0]['annotation_id'] == store.state()['board']['notes'][0]['id']
    assert events[0]['artboard_id'] == store.state()['board']['artboards'][0]['id']
    assert not any(p.get('action') == 'prompt' for p in state['posts'])
    await page.get_by_role('button', name='Expand board', exact=True).click()
    async with page.expect_download() as download:
        await page.get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Export HTML', exact=True).click()
    exported = (await (await download.value).path()).read_text()
    assert '<svg' in exported and '<polyline' in exported
    assert '&lt;img' in exported and '<img' not in exported
    await choose_markup(page, 'Select')
    await page.evaluate('DreamDesignBoard.close();DreamDesignBoard.open()')
    await expect(page.locator('.db-pin')).to_have_count(1)
    await page.screenshot(path=str(SHOTS / 'markup-desktop.png'))
    assert not state['errors']


async def test_unblurred_property_then_draw_commits_both_edits(board):
    page, store, state = board
    await create(page)
    await choose_markup(page, 'Arrow')
    await page.get_by_label('Artboard title', exact=True).fill('Renamed while drawing')
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.move(box['x'] + 70, box['y'] + 120)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 180, box['y'] + 170, steps=8)
    await page.mouse.up()
    await saved(page)
    result = store.state()['board']['artboards'][0]
    assert result['title'] == 'Renamed while drawing' and len(result['markup']) == 1
    assert not await page.evaluate('DreamDesignBoard.isDirty()')
    assert not state['errors']


async def test_closed_pen_loop_saves_reopens_and_undoes(board):
    page, store, state = board
    await create(page)
    before = store.state()['board']['revision']
    await choose_markup(page, 'Pen')
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.move(box['x'] + 80, box['y'] + 160)
    await page.mouse.down()
    for x, y in [(160, 160), (160, 240), (80, 240), (80, 160)]:
        await page.mouse.move(box['x'] + x, box['y'] + y, steps=5)
    await page.mouse.up()
    await saved(page)
    assert store.state()['board']['revision'] == before + 1
    await page.evaluate('DreamDesignBoard.close();DreamDesignBoard.open()')
    await expect(page.locator('[data-mark-id]')).to_have_count(1)
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-mark-id]')).to_have_count(0)
    assert not state['errors']


async def test_panel_activation_and_canceled_artboard_gestures(board):
    page, store, state = board
    await create(page)
    await page.get_by_role('button', name='Properties', exact=True).click()
    await expect(page.locator('.db-inspector')).not_to_be_visible()
    await page.get_by_role('button', name='Notes', exact=True).click()
    await expect(page.get_by_label('Design feedback')).to_be_visible()
    await page.get_by_role('button', name='Properties', exact=True).click()
    await expect(page.get_by_label('Artboard title', exact=True)).to_be_visible()
    before = store.state()['board']['revision']
    box = await page.locator('.db-artboard-title').first.bounding_box()
    await page.mouse.move(box['x'] + 40, box['y'] + 10)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 100, box['y'] + 50, steps=5)
    await page.keyboard.press('Escape')
    await page.mouse.up()
    assert store.state()['board']['revision'] == before
    assert await page.get_by_label('X', exact=True).input_value() == '0'
    await page.set_viewport_size({'width': 900, 'height': 850})
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    await page.get_by_role('button', name='Layers', exact=True).click()
    await expect(page.locator('.db-layers')).to_be_visible()
    await choose_markup(page, 'Note')
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.click(box['x'] + 280, box['y'] + 180)
    await expect(page.get_by_label('Note text', exact=True)).to_be_visible()
    await expect(page.locator('.db-layers')).not_to_be_visible()
    await page.get_by_label('Note text', exact=True).fill('Pinned from compact view')
    await page.get_by_label('Note text', exact=True).press('Tab')
    await saved(page)
    await page.get_by_role('button', name='Notes', exact=True).click()
    await choose_markup(page, 'Select')
    box = await page.locator('.db-artboard-title').first.bounding_box()
    before = store.state()['board']['revision']
    await page.mouse.move(box['x'] + 40, box['y'] + 10)
    await page.mouse.down()
    await page.mouse.move(box['x'] + 100, box['y'] + 50, steps=5)
    await page.evaluate('window.dispatchEvent(new CustomEvent("dream:project-reset"))')
    await page.mouse.up()
    assert store.state()['board']['revision'] == before
    assert not state['errors']


async def test_delete_preserves_locked_descendants_and_attached_marks(board):
    page, store, state = board
    await create(page)
    await title(page)
    await page.get_by_role('button', name='Lock layer', exact=True).click()
    await saved(page)
    before = store.state()['board']['revision']
    await page.locator('.db-artboard-title').first.click()
    await page.get_by_role('button', name='Delete', exact=True).click()
    await expect(page.locator('.db-status')).to_contain_text('Unlock them before deleting')
    assert store.state()['board']['revision'] == before
    await title(page)
    await page.get_by_role('button', name='Unlock layer', exact=True).click()
    await saved(page)
    await draw_mark(page, 'Arrow')
    await page.get_by_role('button', name='Lock mark', exact=True).click()
    await saved(page)
    mark = store.state()['board']['artboards'][0]['markup'][0]
    assert mark['node_id'] == 'agent-1-title' and mark['locked']
    before = store.state()['board']['revision']
    await page.locator('[data-layer-id="agent-1-header"]').click()
    await page.get_by_role('button', name='Delete', exact=True).click()
    await expect(page.locator('.db-status')).to_contain_text('Unlock them before deleting')
    assert store.state()['board']['revision'] == before
    assert len(store.state()['board']['artboards'][0]['markup']) == 1
    assert not state['errors']


async def test_note_limits_keep_request_and_prevent_invalid_autosave(board):
    page, store, state = board
    await create(page)
    draft = 'x' * 2001
    await page.get_by_label('Design feedback').fill(draft)
    before = store.state()['board']['revision']
    await page.get_by_role('button', name='Save note', exact=True).click()
    await expect(page.locator('.db-status')).to_contain_text('2,000 characters')
    await expect(page.get_by_label('Design feedback')).to_have_value(draft)
    assert store.state()['board']['revision'] == before
    await choose_markup(page, 'Note')
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.click(box['x'] + 180, box['y'] + 190)
    await expect(page.get_by_label('Note text', exact=True)).to_have_attribute('maxlength', '2000')
    await page.get_by_label('Note text', exact=True).fill('One pinned note')
    await page.get_by_label('Note text', exact=True).press('Tab')
    await saved(page)
    data = store.state()['board']
    data['notes'].extend({'id': f'note-limit-{i}', 'artboard_id': data['artboards'][0]['id'], 'text': 'Saved note'} for i in range(99))
    store.save(data, data['revision'])
    await page.evaluate('DreamDesignBoard.reload()')
    await choose_markup(page, 'Note')
    box = await page.locator('.db-surface').first.bounding_box()
    await page.mouse.click(box['x'] + 220, box['y'] + 240)
    await expect(page.locator('.db-status')).to_contain_text('100 notes')
    await page.get_by_label('Design feedback').fill('Keep this request')
    await page.get_by_role('button', name='Save note', exact=True).click()
    await expect(page.locator('.db-status')).to_contain_text('100 notes')
    await expect(page.get_by_label('Design feedback')).to_have_value('Keep this request')
    assert len(store.state()['board']['notes']) == 100
    assert not state['errors']


async def test_dropdown_options_defaults_reload_undo_and_retained_errors(board):
    page, store, state = board
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await add_element(page, 'Dropdown')
    await saved(page)
    await page.get_by_label('Label', exact=True).fill('Review priority')
    await page.get_by_label('Label', exact=True).press('Tab')
    await saved(page)
    await page.get_by_label('Options', exact=True).fill('High | high\nLow | low')
    await page.get_by_role('button', name='Apply options', exact=True).click()
    await saved(page)
    await page.get_by_label('Default selection', exact=True).select_option('high')
    await saved(page)
    await page.evaluate('DreamDesignBoard.close();DreamDesignBoard.open()')
    node = store.state()['board']['artboards'][0]['children'][0]
    await page.locator(f'[data-layer-id="{node["id"]}"]').click()
    await expect(page.get_by_label('Default selection', exact=True)).to_have_value('high')
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.get_by_label('Default selection', exact=True)).to_have_value('')
    await page.get_by_role('button', name='Redo board edit').click()
    await expect(page.get_by_label('Default selection', exact=True)).to_have_value('high')
    before = store.state()['board']['revision']
    invalid = 'High | duplicate\nLow | duplicate'
    await page.get_by_label('Options', exact=True).fill(invalid)
    await page.get_by_role('button', name='Apply options', exact=True).click()
    await expect(page.locator('.db-field-error')).to_contain_text('unique')
    await expect(page.get_by_label('Options', exact=True)).to_have_value(invalid)
    assert await page.evaluate('DreamDesignBoard.isDirty()')
    assert store.state()['board']['revision'] == before
    await page.evaluate('window.dispatchEvent(new CustomEvent("dream:event",{detail:{m:{kind:"design_board",data:{}}}}))')
    await expect(page.get_by_label('Options', exact=True)).to_have_value(invalid)
    await page.get_by_role('button', name='Discard option edits', exact=True).click()
    assert not state['errors']


async def test_all_native_controls_preview_is_temporary_and_inert(board):
    page, store, state = board
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    kinds = ['Button', 'Link', 'Text input', 'Text area', 'Dropdown', 'Checkbox', 'Radio group', 'Toggle']
    for name in kinds:
        await add_element(page, name)
        await saved(page)
    snapshot = store.state()['board']
    before_posts = len(state['posts'])
    await page.get_by_role('button', name='Preview', exact=True).click()
    await expect(page.get_by_text('Temporary preview', exact=True)).to_be_visible()
    canvas = page.locator('.db-world')
    await canvas.get_by_role('textbox', name='Text input', exact=True).fill('Temporary value')
    await canvas.get_by_role('textbox', name='Text area', exact=True).fill('Temporary paragraph')
    await canvas.get_by_role('combobox', name='Dropdown', exact=True).select_option('second')
    await canvas.get_by_role('checkbox', name='Checkbox', exact=True).check()
    await canvas.get_by_role('radio', name='Second option', exact=True).check()
    await canvas.get_by_role('switch', name='Toggle', exact=True).check()
    await canvas.get_by_role('button', name='Button', exact=True).click()
    await expect(page.locator('.db-status')).to_contain_text('actions are not connected')
    url = page.url
    await canvas.get_by_role('link', name='Link', exact=True).click()
    assert page.url == url
    await expect(page.locator('.db-status')).to_contain_text('#details')
    await expect(page.get_by_role('button', name='Add element', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Markup', exact=True)).to_be_disabled()
    assert store.state()['board'] == snapshot and len(state['posts']) == before_posts
    await page.get_by_role('button', name='Reset preview', exact=True).click()
    await expect(canvas.get_by_role('textbox', name='Text input', exact=True)).to_have_value('')
    await expect(canvas.get_by_role('combobox', name='Dropdown', exact=True)).to_have_value('first')
    await expect(canvas.get_by_role('checkbox', name='Checkbox', exact=True)).not_to_be_checked()
    await page.get_by_role('button', name='Edit', exact=True).click()
    assert store.state()['board'] == snapshot
    await expect(canvas.get_by_role('textbox', name='Text input', exact=True)).to_be_disabled()
    async with page.expect_download() as download:
        await page.get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Export HTML', exact=True).click()
    exported = (await (await download.value).path()).read_text()
    assert '<script' not in exported and 'href=' not in exported and '<form' not in exported
    assert 'selected' in exported and 'Temporary value' not in exported
    assert not state['errors']


async def test_control_lock_disabled_bounds_and_whole_wrapper_selection(board):
    page, store, state = board
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await add_element(page, 'Checkbox')
    await saved(page)
    await page.get_by_label('Initially checked', exact=True).check()
    await saved(page)
    await page.get_by_label('Disabled', exact=True).check()
    await saved(page)
    await page.get_by_role('button', name='Preview', exact=True).click()
    await expect(page.locator('.db-world').get_by_role('checkbox')).to_be_disabled()
    await expect(page.locator('.db-world').get_by_role('checkbox')).to_be_checked()
    await page.get_by_role('button', name='Edit', exact=True).click()
    await page.get_by_label('Disabled', exact=True).uncheck()
    await saved(page)
    await page.get_by_role('button', name='Lock layer', exact=True).click()
    await saved(page)
    await expect(page.get_by_label('Label', exact=True)).to_be_disabled()
    await page.get_by_role('button', name='Preview', exact=True).click()
    await expect(page.locator('.db-world').get_by_role('checkbox')).to_be_disabled()
    await page.get_by_role('button', name='Edit', exact=True).click()
    await page.get_by_role('button', name='Unlock layer', exact=True).click()
    await saved(page)
    await expect(page.get_by_label('Label', exact=True)).to_have_attribute('maxlength', '200')
    await page.locator('.db-artboard-title').first.click()
    await page.locator('.db-control').click()
    await expect(page.get_by_label('Initially checked', exact=True)).to_be_checked()
    assert not state['errors']


async def test_dock_layout_events_keep_view_and_reference_is_deduplicated(board):
    page, store, state = board
    await create(page)
    await title(page)
    await page.locator('.db-zoom').get_by_role('button', name='+', exact=True).click()
    before = await page.locator('.db-world').get_attribute('style')
    await page.evaluate('window.layouts=[];window.addEventListener("dream:design-layout",e=>layouts.push(e.detail));DreamDesignBoard.setDocked(true)')
    assert await page.locator('.db-world').get_attribute('style') == before
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_class(re.compile('.*db-selected.*'))
    await page.evaluate('DreamDesignBoard.setDocked(false)')
    assert await page.locator('.db-world').get_attribute('style') == before
    assert [e['docked'] for e in await page.evaluate('layouts')] == [True, False]
    ref = {'key': 'same-artifact', 'title': 'Reference', 'kind': 'html', 'session': 'old', 'version': '2'}
    await page.evaluate('ref=>DreamDesignBoard.addReference(ref)', ref)
    await saved(page)
    count, revision = len(store.state()['board']['artboards']), store.state()['board']['revision']
    await page.evaluate('ref=>DreamDesignBoard.addReference(ref)', ref)
    assert len(store.state()['board']['artboards']) == count and store.state()['board']['revision'] == revision
    await page.evaluate('DreamDesignBoard.close();DreamDesignBoard.open({docked:true})')
    await expect(page.locator('#design-board')).to_have_class(re.compile('.*db-beside.*'))
    assert not state['errors']


async def test_compact_element_menu_keyboard_and_preview_learnability(board):
    page, _, state = board
    await page.set_viewport_size({'width': 900, 'height': 850})
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await expect(page.get_by_role('button', name='Edit', exact=True)).to_have_attribute('aria-pressed', 'true')
    await expect(page.locator('.db-drawing-tools')).not_to_be_visible()
    await page.get_by_role('button', name='Add element', exact=True).click()
    await expect(page.locator('.db-add-menu')).to_be_visible()
    await page.keyboard.press('ArrowDown')
    await expect(page.get_by_role('button', name='Heading', exact=True)).to_be_focused()
    await page.keyboard.press('Escape')
    await expect(page.locator('.db-add-menu')).not_to_be_visible()
    await add_element(page, 'Dropdown')
    await saved(page)
    await expect(page.get_by_label('Label', exact=True)).to_be_visible()
    await page.get_by_label('Label', exact=True).fill('Choose an agent')
    await page.get_by_label('Label', exact=True).press('Tab')
    await saved(page)
    await page.get_by_role('button', name='Properties', exact=True).click()
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'elements-half-width-edit.png'))
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.locator('.db-world').get_by_role('combobox', name='Choose an agent').select_option('second')
    await page.screenshot(path=str(SHOTS / 'elements-half-width-preview.png'))
    assert await page.locator('#design-board').evaluate('(n)=>n.scrollWidth<=n.clientWidth')
    assert not state['errors']


async def test_unapplied_options_have_separate_recovery_and_survive_close_reopen(board):
    page, store, state = board
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await add_element(page, 'Dropdown')
    await saved(page)
    raw = 'Unfinished label |\nOther | duplicate\nDuplicate | duplicate'
    await page.get_by_label('Options', exact=True).fill(raw)
    await page.get_by_role('button', name='Apply options', exact=True).click()
    async with page.expect_download() as download:
        await page.get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Download JSON', exact=True).click()
    result = await download.value
    assert result.suggested_filename == 'dream-design-board-recovery.json'
    payload = json.loads((await result.path()).read_text())
    assert payload['recovery_format'] == 'dream-design-board-recovery-v1'
    assert payload['board'] == store.state()['board']
    assert payload['unapplied_option_drafts'][0]['options_text'] == raw
    assert 'unapplied_option_drafts' not in payload['board']
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Close', exact=True).click()
    await page.evaluate('DreamDesignBoard.open()')
    await expect(page.get_by_label('Options', exact=True)).to_have_value(raw)
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.get_by_role('button', name='Reload saved', exact=True).click()
    await expect(page.get_by_label('Options', exact=True)).to_have_value(raw)
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Reload saved', exact=True).click()
    node = store.state()['board']['artboards'][0]['children'][0]
    await page.locator(f'[data-layer-id="{node["id"]}"]').click()
    await expect(page.get_by_label('Options', exact=True)).to_have_value('First option | first\nSecond option | second')
    assert not await page.evaluate('DreamDesignBoard.isDirty()')
    assert not state['errors']


async def test_reference_from_closed_preview_adds_and_deduplicates(board):
    page, store, state = board
    await create(page)
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.get_by_role('button', name='Close', exact=True).click()
    ref = {'key': 'preview-reference', 'title': 'Preview reference', 'kind': 'html'}
    assert await page.evaluate('ref=>DreamDesignBoard.addReference(ref)', ref)
    await saved(page)
    assert any(a.get('reference', {}).get('key') == ref['key'] for a in store.state()['board']['artboards'])
    await expect(page.get_by_role('button', name='Edit', exact=True)).to_have_attribute('aria-pressed', 'true')
    revision = store.state()['board']['revision']
    await page.get_by_role('button', name='Preview', exact=True).click()
    await page.get_by_role('button', name='Close', exact=True).click()
    assert await page.evaluate('ref=>DreamDesignBoard.addReference(ref)', ref)
    assert store.state()['board']['revision'] == revision
    assert not state['errors']


async def test_deleted_controls_clear_only_their_unapplied_options(board):
    page, store, state = board
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)
    await add_element(page, 'Dropdown')
    await saved(page)
    first = store.state()['board']['artboards'][0]['children'][0]['id']
    await page.get_by_label('Options', exact=True).fill('First unsaved |')
    await add_element(page, 'Dropdown')
    await expect(page.locator('.db-status')).to_have_text('Board saved · option edits not applied')
    second = store.state()['board']['artboards'][0]['children'][1]['id']
    await page.get_by_label('Options', exact=True).fill('Second unsaved |')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.get_by_role('button', name='Delete', exact=True).click()
    await expect(page.locator('.db-status')).to_have_text('Board saved · option edits not applied')
    assert not any(n['id'] == second for n in store.state()['board']['artboards'][0]['children'])
    assert await page.evaluate('DreamDesignBoard.isDirty()')
    await page.locator(f'[data-layer-id="{first}"]').click()
    await expect(page.get_by_label('Options', exact=True)).to_have_value('First unsaved |')
    await page.get_by_role('button', name='Discard option edits', exact=True).click()
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    assert not await page.evaluate('DreamDesignBoard.isDirty()')
    await expect(page.get_by_role('button', name='Undo board edit')).to_be_enabled()
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('.db-control')).to_have_count(2)
    assert not state['errors']
