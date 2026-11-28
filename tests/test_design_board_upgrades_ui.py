"""Model-free browser journeys for exchange, batch layout and reusable designs."""
import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.design_board import BoardError, DesignBoardStore, template_document
from test_chat_artifact_panel import build as _shell_build

shell_build = _shell_build

STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'
SHOTS = Path('artifacts/dream361-board-upgrades')


@pytest.fixture
async def upgraded_board(tmp_path):
    store = DesignBoardStore(tmp_path, root=tmp_path / 'private-boards')
    state = {'posts': [], 'fail': False, 'errors': []}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page(viewport={'width': 1440, 'height': 960})
        page.set_default_timeout(5000)
        page.on('pageerror', lambda error: state['errors'].append(str(error)))

        async def route(request):
            if not request.request.url.endswith('/api/design-board'):
                await request.fulfill(content_type='text/html', body='<textarea id="input"></textarea>')
                return
            if request.request.method == 'GET':
                await request.fulfill(json=store.state())
                return
            data = request.request.post_data_json
            state['posts'].append(data)
            if state['fail']:
                await request.fulfill(status=409, json={'error': 'A newer revision exists.'})
                return
            try:
                action, revision = data['action'], data['expected_revision']
                assert data['workspace'] == str(tmp_path)
                if action == 'create':
                    result = store.create(data['template'], revision)
                elif action == 'save':
                    result = store.save(data['document'], revision)
                elif action in ('import', 'import_preview'):
                    method = store.import_document if action == 'import' else store.import_preview
                    result = method(data['document'], revision)
                elif action == 'template_save':
                    result = store.template_save(data['name'], revision, data.get('target_ids'), data.get('template_id'))
                elif action == 'template_insert':
                    result = store.template_insert(data['template_id'], revision, data.get('parent_id'))
                elif action == 'template_delete':
                    result = store.template_delete(data['template_id'], revision)
                elif action == 'style_save':
                    result = store.style_save(data['name'], data['style'], revision, data.get('template_id'))
                elif action == 'style_apply':
                    result = store.style_apply(data['template_id'], data['target_ids'], revision)
                else:
                    result = getattr(store, action)(revision)
                await request.fulfill(json=result)
            except BoardError as error:
                await request.fulfill(status=409, json={'error': str(error)})

        await page.route('http://board.test/**', route)
        await page.goto('http://board.test/')
        await page.add_style_tag(path=str(STATIC / 'design-board.css'))
        await page.add_script_tag(content='const TOKEN="fixture"; window.DREAM_SESSION=' + json.dumps(
            {'workspace': str(tmp_path), 'session_id': 'fixture'}) + ';')
        await page.add_script_tag(path=str(STATIC / 'design-board.js'))
        await page.evaluate('DreamDesignBoard.open()')
        yield page, store, state
        await browser.close()


async def create(page):
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await expect(page.locator('.db-status')).to_have_text('All changes saved')


async def saved(page):
    await expect(page.locator('.db-status')).to_have_text('All changes saved')


async def more(page, name):
    await page.get_by_role('button', name='More', exact=True).click()
    await page.locator('.db-more-menu').get_by_role('button', name=name, exact=True).click()


async def upload(page, document, name='board.json'):
    await page.get_by_label('Board JSON file', exact=True).set_input_files(
        {'name': name, 'mimeType': 'application/json', 'buffer': json.dumps(document).encode()})


async def select(page, identifier, modifiers=None):
    await page.locator(f'[data-layer-id="{identifier}"]').click(modifiers=modifiers or [])


async def test_import_empty_preview_cancel_failure_and_undo(upgraded_board):
    page, store, state = upgraded_board
    document = template_document('lucid')
    await page.locator('.db-empty').get_by_role('button', name='Import board', exact=True).click()
    await upload(page, document)
    await expect(page.locator('.db-import-summary')).to_contain_text('3 artboards')
    assert store.state()['board'] is None
    await page.get_by_role('button', name='Close panel').click()
    assert store.state()['board'] is None
    await more(page, 'Import board')
    await upload(page, document)
    await expect(page.get_by_role('button', name='Replace board')).to_be_enabled()
    state['fail'] = True
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-task-error')).to_contain_text('newer revision')
    assert store.state()['board'] is None
    state['fail'] = False
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-artboard')).to_have_count(3)
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    await more(page, 'Import board')
    await upload(page, template_document('blank'))
    await expect(page.get_by_role('button', name='Replace board')).to_be_enabled()
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-artboard')).to_have_count(1)
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('.db-artboard')).to_have_count(3)
    assert not state['errors']


async def test_import_rejects_invalid_and_large_json_without_changes(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    before = store.state()
    await more(page, 'Import board')
    await upload(page, {'schema_version': 1, 'html': '<script>fetch("https://example.test")</script>'})
    await expect(page.locator('.db-task-error')).to_be_visible()
    await expect(page.get_by_role('button', name='Replace board')).to_be_disabled()
    await page.get_by_label('Board JSON file').set_input_files(
        {'name': 'huge.json', 'mimeType': 'application/json', 'buffer': b' ' * (8 * 1024 * 1024 + 1)})
    await expect(page.locator('.db-task-error')).to_contain_text('8 MiB')
    assert store.state() == before
    assert not state['errors']


async def test_download_normal_board_roundtrips_and_recovery_restores_option_text(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    async with page.expect_download() as download:
        await more(page, 'Download JSON')
    downloaded = json.loads(Path(await (await download.value).path()).read_text())
    await more(page, 'Import board')
    await upload(page, downloaded)
    await expect(page.get_by_role('button', name='Replace board')).to_be_enabled()
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-artboard')).to_have_count(3)
    recovered = template_document('blank')
    recovered['artboards'][0]['children'] = [{'id': 'dropdown', 'type': 'control', 'name': 'Role', 'locked': False,
        'style': {}, 'control': {'kind': 'select', 'label': 'Role', 'options': [{'label': 'A', 'value': 'a'}]}}]
    recovery = {'recovery_format': 'dream-design-board-recovery-v1', 'board': recovered,
                'unapplied_option_drafts': [{'node_id': 'dropdown', 'options_text': 'Unfinished |'}]}
    await more(page, 'Import board')
    await upload(page, recovery)
    await expect(page.locator('.db-import-summary')).to_contain_text('1 unapplied')
    await page.get_by_role('button', name='Replace board').click()
    await select(page, 'dropdown')
    await expect(page.get_by_label('Options', exact=True)).to_have_value('Unfinished |')
    assert await page.evaluate('DreamDesignBoard.isDirty()')
    assert store.state()['board']['artboards'][0]['children'][0]['control']['options'] == [{'label': 'A', 'value': 'a'}]
    assert not state['errors']


async def test_multiselect_group_ungroup_one_undo_and_typing_shortcuts(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-title')
    await select(page, 'agent-1-status', ['Shift'])
    await expect(page.locator('.db-selection-count')).to_have_text('2 selected')
    before = store.state()['board']
    await page.locator('.db-viewport').focus()
    await page.keyboard.press('Control+g')
    await saved(page)
    header = store.state()['board']['artboards'][0]['children'][0]
    assert header['children'][1]['type'] == 'group'
    group_id = header['children'][1]['id']
    assert [n['id'] for n in header['children'][1]['children']] == ['agent-1-title', 'agent-1-status']
    assert store.state()['board']['revision'] == before['revision'] + 1
    await page.keyboard.press('Control+Shift+g')
    await saved(page)
    assert [n['id'] for n in store.state()['board']['artboards'][0]['children'][0]['children']] == [
        'agent-1-eyebrow', 'agent-1-title', 'agent-1-status']
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator(f'[data-node-id="{group_id}"]')).to_have_count(1)
    await select(page, 'agent-1-title')
    await page.get_by_label('Text', exact=True).focus()
    await page.keyboard.press('Control+a')
    await page.keyboard.type('Keep native typing')
    await page.keyboard.press('Control+c')
    await page.keyboard.press('Tab')
    await saved(page)
    assert not state['errors']


async def test_copy_paste_duplicate_preserves_annotations_and_remaps_ids(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    document = store.state()['board']
    document['notes'] = [{'id': 'note-1', 'artboard_id': 'agent-1', 'node_id': 'agent-1-title', 'text': 'Keep this'}]
    document['artboards'][0]['markup'] = [{'id': 'mark-1', 'type': 'pen', 'points': [[1, 1], [9, 9]],
                                         'color': '#ffffff', 'width': 2, 'node_id': 'agent-1-title'}]
    store.save(document, document['revision'])
    await page.evaluate('DreamDesignBoard.reload()')
    await select(page, 'agent-1-header')
    await page.locator('.db-selection-tools').get_by_role('button', name='Duplicate', exact=True).click()
    await saved(page)
    copied = store.state()['board']
    assert len(copied['artboards'][0]['children']) == len(document['artboards'][0]['children']) + 1
    cloned_group = copied['artboards'][0]['children'][-1]
    cloned_title = cloned_group['children'][1]['id']
    assert cloned_title != 'agent-1-title'
    assert copied['notes'][-1]['node_id'] == cloned_title
    assert copied['artboards'][0]['markup'][-1]['node_id'] == cloned_title
    assert copied['notes'][-1]['id'] != 'note-1'
    await page.locator('.db-viewport').focus()
    await page.keyboard.press('Control+c')
    await select(page, 'agent-2-header')
    await page.locator('.db-viewport').focus()
    await page.keyboard.press('Control+v')
    await saved(page)
    assert store.state()['board']['notes'][-1]['artboard_id'] == 'agent-2'
    assert not state['errors']


async def test_locked_descendant_batch_refusal_cross_parent_and_delete_cancel(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-title')
    await page.get_by_role('button', name='Lock layer', exact=True).click()
    await saved(page)
    before = store.state()
    await select(page, 'agent-1-header')
    await select(page, 'agent-1-task', ['Control'])
    await page.locator('.db-viewport').focus()
    await page.keyboard.press('Delete')
    await expect(page.locator('.db-status')).to_contain_text('locked')
    assert store.state() == before
    await select(page, 'agent-1-status')
    await select(page, 'agent-2-status', ['Shift'])
    await page.locator('.db-viewport').focus()
    await page.keyboard.press('Control+g')
    await expect(page.locator('.db-status')).to_contain_text('same group')
    assert store.state() == before
    page.once('dialog', lambda dialog: dialog.dismiss())
    await page.keyboard.press('Delete')
    assert store.state() == before
    await page.keyboard.press('Escape')
    await expect(page.locator('#design-board')).to_be_visible()
    await expect(page.locator('.db-selection-tools')).not_to_be_visible()
    assert not state['errors']


async def test_templates_save_insert_detached_update_delete_style(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-header')
    await more(page, 'Templates & styles')
    await page.get_by_label('Template name').fill('Agent identity')
    await page.get_by_role('button', name='Save template', exact=True).click()
    await expect(page.locator('.db-template-item')).to_have_count(1)
    await page.get_by_role('button', name='Close panel').click()
    await select(page, 'agent-2')
    await more(page, 'Templates & styles')
    await page.locator('.db-template-item').get_by_role('button', name='Insert', exact=True).click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    inserted = store.state()['board']['artboards'][1]['children'][-1]
    assert inserted['id'] != 'agent-1-header'
    assert inserted['children'][1]['text'] == 'Builder'
    await select(page, 'agent-1-title')
    await more(page, 'Templates & styles')
    await page.get_by_label('Template name').fill('Heading style')
    await page.get_by_label('Save scope').select_option('style')
    await page.get_by_role('button', name='Save template', exact=True).click()
    await expect(page.locator('.db-template-item')).to_have_count(2)
    await page.get_by_role('button', name='Close panel').click()
    await select(page, 'agent-2-status')
    await more(page, 'Templates & styles')
    await page.locator('.db-template-item', has_text='Heading style').get_by_role('button', name='Apply to selection').click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    assert store.state()['board']['artboards'][1]['children'][0]['children'][2]['style']['fontSize'] == 30
    await more(page, 'Templates & styles')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.locator('.db-template-item', has_text='Heading style').get_by_role('button', name='Update', exact=True).click()
    await expect(page.locator('.db-status')).to_have_text('Template saved')
    page.once('dialog', lambda dialog: dialog.accept())
    await page.locator('.db-template-item', has_text='Agent identity').get_by_role('button', name='Delete template').click()
    await expect(page.locator('.db-template-item')).to_have_count(1)
    assert not state['errors']


async def test_artboard_arrange_and_narrow_keyboard_screenshots(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    await select(page, 'agent-1')
    await select(page, 'agent-2', ['Shift'])
    await select(page, 'agent-3', ['Shift'])
    await page.locator('.db-selection-tools').get_by_role('button', name='Arrange', exact=True).click()
    await page.get_by_role('button', name='Distribute horizontally').click()
    await saved(page)
    boards = store.state()['board']['artboards']
    assert boards[1]['x'] - boards[0]['x'] == boards[2]['x'] - boards[1]['x']
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'selection-desktop.png'))
    for width in (900, 480):
        await page.set_viewport_size({'width': width, 'height': 900})
        await more(page, 'Templates & styles')
        await expect(page.get_by_label('Template name')).to_be_visible()
        rect = await page.locator('.db-task-dialog').bounding_box()
        assert rect['x'] >= 0 and rect['x'] + rect['width'] <= width
        await page.screenshot(path=str(SHOTS / f'templates-{width}.png'))
        await page.keyboard.press('Escape')
        await expect(page.locator('.db-task-dialog')).to_have_count(0)
        await expect(page.locator('#design-board')).to_be_visible()
    assert not state['errors']


async def test_own_large_pretty_export_can_be_imported(upgraded_board):
    page, store, state = upgraded_board
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [
        {'id': f'text-{i}', 'type': 'text', 'name': 'Text', 'locked': False, 'text': 'x' * 420,
         'style': {'color': '#ffffff', 'fontSize': 16, 'fontFamily': 'sans-serif',
                   'fontWeight': 400, 'padding': 0, 'borderRadius': 0}}
        for i in range(400)]
    store.save(document, 1)
    await page.evaluate('DreamDesignBoard.reload()')
    async with page.expect_download() as download:
        await more(page, 'Download JSON')
    path = Path(await (await download.value).path())
    assert path.stat().st_size > 300 * 1024
    await more(page, 'Import board')
    await page.get_by_label('Board JSON file').set_input_files(str(path))
    await expect(page.locator('.db-import-summary')).to_contain_text('400 layers')
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    assert len(store.state()['board']['artboards'][0]['children']) == 400
    assert not state['errors']


async def test_new_element_replaces_multiselection_and_redo_prunes_stale_selection(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-title')
    await select(page, 'agent-1-status', ['Control'])
    await page.get_by_role('button', name='Add element', exact=True).click()
    await page.locator('.db-add-menu').get_by_role('button', name='Text', exact=True).click()
    await saved(page)
    await expect(page.locator('.db-selection-count')).to_have_text('1 selected')
    title_style = store.state()['board']['artboards'][0]['children'][0]['children'][1]['style']
    new_node = store.state()['board']['artboards'][0]['children'][0]['children'][-1]
    await expect(page.locator(f'[data-layer-id="{new_node["id"]}"]')).to_have_attribute('aria-pressed', 'true')
    await expect(page.locator('[data-layer-id="agent-1-title"]')).to_have_attribute('aria-pressed', 'false')
    await page.locator('.db-selection-tools').get_by_role('button', name='Duplicate', exact=True).click()
    await saved(page)
    nodes = store.state()['board']['artboards'][0]['children'][0]['children']
    assert len(nodes) == 5 and nodes[-1]['text'] == new_node['text']
    assert nodes[1]['style'] == title_style
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('.db-selection-tools')).not_to_be_visible()
    await page.get_by_role('button', name='Redo board edit').click()
    await expect(page.locator('.db-selection-tools')).not_to_be_visible()
    await page.evaluate('DreamDesignBoard.reload()')
    await expect(page.locator('.db-selection-count')).to_have_text('1 selected')
    assert not state['errors']


async def test_import_refuses_dirty_draft_and_stale_preview(upgraded_board):
    page, store, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-title')
    state['fail'] = True
    await page.get_by_label('Text', exact=True).fill('Owner draft stays')
    await page.get_by_label('Text', exact=True).press('Tab')
    await expect(page.locator('.db-alert')).to_be_visible()
    await more(page, 'Import board')
    await upload(page, template_document('blank'))
    await expect(page.locator('.db-task-error')).to_contain_text('draft is kept')
    await page.get_by_role('button', name='Close panel').click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Owner draft stays')
    state['fail'] = False
    await page.get_by_role('button', name='Retry save').click()
    await saved(page)
    await more(page, 'Import board')
    await upload(page, template_document('blank'))
    await expect(page.get_by_role('button', name='Replace board')).to_be_enabled()
    changed = store.state()['board']
    changed['title'] = 'A later edit'
    store.save(changed, changed['revision'])
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-task-error')).to_be_visible()
    assert store.state()['board']['title'] == 'A later edit'
    assert len(store.state()['board']['artboards']) == 3
    assert not state['errors']


async def test_resize_keeps_camera_center_and_unsaved_text_with_reachable_zoom(upgraded_board):
    page, _, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-title')
    await page.locator('.db-viewport').hover(position={'x': 100, 'y': 100})
    await page.mouse.wheel(110, 40)
    await page.get_by_label('Text', exact=True).fill('Unfinished text stays through resize')

    async def camera():
        return await page.evaluate('''async()=>{
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
          const viewport=document.querySelector('.db-viewport'),world=document.querySelector('.db-world');
          const matrix=new DOMMatrixReadOnly(getComputedStyle(world).transform);
          return {x:(viewport.clientWidth/2-matrix.e)/matrix.a,
                  y:(viewport.clientHeight/2-matrix.f)/matrix.d,scale:matrix.a};
        }''')

    before = await camera()
    await page.set_viewport_size({'width': 900, 'height': 900})
    after = await camera()
    assert abs(before['x'] - after['x']) < 1
    assert abs(before['y'] - after['y']) < 1
    assert before['scale'] == after['scale']
    await expect(page.get_by_label('Text', exact=True)).to_have_value('Unfinished text stays through resize')
    assert await page.evaluate('DreamDesignBoard.isDirty()')
    await page.get_by_role('button', name='Properties', exact=True).click()
    await saved(page)
    await page.set_viewport_size({'width': 480, 'height': 900})
    await page.get_by_role('button', name='Fit selection', exact=True).click()
    await expect(page.locator('.db-text-tools')).not_to_be_visible()
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'properties-480.png'))
    await page.get_by_role('button', name='Text formatting', exact=True).click()
    await expect(page.get_by_label('Font family', exact=True)).to_be_focused()
    await expect(page.locator('.db-text-tools')).to_be_visible()
    assert not state['errors']


async def test_dense_markup_pretty_export_roundtrips_with_canonical_limit(upgraded_board):
    page, store, state = upgraded_board
    document = store.create('blank', 0)['board']
    document['artboards'][0]['markup'] = [
        {'id': f'mark-{i}', 'type': 'pen', 'points': [[0, 0]] * 512, 'color': '#ffffff', 'width': 1}
        for i in range(83)]
    store.save(document, 1)
    await page.evaluate('DreamDesignBoard.reload()')
    async with page.expect_download() as download:
        await more(page, 'Download JSON')
    path = Path(await (await download.value).path())
    assert path.stat().st_size > 2 * 1024 * 1024
    await more(page, 'Import board')
    await page.get_by_label('Board JSON file').set_input_files(str(path))
    await expect(page.get_by_role('button', name='Replace board')).to_be_enabled()
    await page.get_by_role('button', name='Replace board').click()
    await expect(page.locator('.db-task-dialog')).to_have_count(0)
    assert len(store.state()['board']['artboards'][0]['markup']) == 83
    assert not state['errors']


# Exercise docking through Dream's actual split-layout event handler as well as
# the isolated editor: queued ResizeObservers must not replay old dimensions.
async def test_dock_camera_roundtrip_remains_exact_after_layout_frames(shell_build, tmp_path, monkeypatch):
    from dream import config
    from test_design_board_integration import select_title

    _, page, prompts, errors = shell_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await page.set_viewport_size({'width': 1440, 'height': 960})
    await page.locator('#chat-design-board').click()
    await create(page)
    await select_title(page)

    async def settled_style():
        return await page.evaluate('''async()=>{
          for(let i=0;i<4;i++)await new Promise(requestAnimationFrame);
          return document.querySelector('.db-world').getAttribute('style');
        }''')

    await settled_style()
    await page.locator('.db-viewport').hover(position={'x': 50, 'y': 100})
    await page.mouse.wheel(75, 35)
    original = await settled_style()
    for _ in range(3):
        await page.get_by_role('button', name='Expand board', exact=True).click()
        await settled_style()
        await page.get_by_role('button', name='Beside chat', exact=True).click()
        assert await page.locator('.db-world').get_attribute('style') == original
        assert await settled_style() == original
    # A narrower dock remains recoverable and its new camera also roundtrips.
    await page.set_viewport_size({'width': 900, 'height': 900})
    narrow = await settled_style()
    await page.get_by_role('button', name='Expand board', exact=True).click()
    await settled_style()
    await page.get_by_role('button', name='Beside chat', exact=True).click()
    assert await settled_style() == narrow
    assert prompts == [] and errors == []


async def test_first_dock_preserves_pan_and_zoom_after_observers(upgraded_board):
    page, _, state = upgraded_board
    await create(page)
    await select(page, 'agent-1-title')
    await page.locator('.db-zoom').get_by_role('button', name='+', exact=True).click()
    original = await page.locator('.db-world').get_attribute('style')
    for docked in (True, False, True):
        await page.evaluate('(docked)=>DreamDesignBoard.setDocked(docked)', docked)
        assert await page.locator('.db-world').get_attribute('style') == original
        await page.evaluate('''async()=>{
          for(let i=0;i<4;i++)await new Promise(requestAnimationFrame);
        }''')
        assert await page.locator('.db-world').get_attribute('style') == original
    assert not state['errors']
