"""Export geometry and paste-only draft recovery in an isolated Chromium board."""
import asyncio
from pathlib import Path

from playwright.async_api import expect

from test_design_board_ui import create, saved, title

pytest_plugins = ['test_design_board_ui']


async def paste_plain_text(page, text):
    await page.keyboard.press('Control+a')
    await page.locator('[contenteditable="true"]').evaluate('''(node, text) => {
        const data = new DataTransfer();
        data.setData('text/plain', text);
        data.setData('text/html', '<strong>Untrusted clipboard markup</strong>');
        node.dispatchEvent(new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: data}));
    }''', text)


async def test_paste_only_draft_warns_before_unload_then_saves_and_undoes(board):
    page, store, state = board
    await create(page)
    await title(page)
    await page.locator('[data-node-id="agent-1-title"]').dblclick()
    await paste_plain_text(page, 'Pasted <literal> title')
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Pasted <literal> title')
    assert await page.locator('[data-node-id="agent-1-title"] *').count() == 0
    assert await page.evaluate('DreamDesignBoard.isDirty()')
    await expect(page.locator('.db-status')).to_have_text('Unsaved changes')
    await expect(page.get_by_role('button', name='Undo board edit')).to_be_disabled()
    await expect(page.get_by_role('button', name='Add to chat draft')).to_be_disabled()
    assert await page.evaluate('''() => {
        const event = new Event('beforeunload', {cancelable: true});
        window.dispatchEvent(event);
        return event.defaultPrevented;
    }''')
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Builder'
    # Native typing resumes at the pasted text's caret, not at the start of the layer.
    await page.keyboard.type('!')
    await page.keyboard.press('Control+Enter')
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Pasted <literal> title!'
    await page.get_by_role('button', name='Undo board edit').click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Builder')
    await page.get_by_role('button', name='Redo board edit').click()
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Pasted <literal> title!')
    await page.locator('[data-node-id="agent-1-title"]').dblclick()
    await paste_plain_text(page, 'Cancel this pasted replacement')
    await page.keyboard.press('Escape')
    await saved(page)
    await expect(page.locator('[data-node-id="agent-1-title"]')).to_have_text('Pasted <literal> title!')
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Pasted <literal> title!'
    assert not state['errors']


async def test_paste_during_prior_save_cannot_be_marked_saved_by_old_response(board):
    page, store, state = board
    await create(page)
    await title(page)
    arrived, release = asyncio.Event(), asyncio.Event()
    first = True

    async def hold_first_save(route):
        nonlocal first
        data = route.request.post_data_json if route.request.method == 'POST' else None
        if not first or not data or data['action'] != 'save':
            await route.fallback()
            return
        first = False
        result = store.save(data['document'], data['expected_revision'])
        arrived.set()
        await release.wait()
        await route.fulfill(json=result)

    await page.route('http://board.test/api/design-board', hold_first_save)
    await page.get_by_label('Font size', exact=True).fill('35')
    await page.get_by_label('Font size', exact=True).press('Tab')
    await asyncio.wait_for(arrived.wait(), timeout=5)
    try:
        await page.locator('[data-node-id="agent-1-title"]').dblclick()
        await paste_plain_text(page, 'Pasted while saving')
    finally:
        release.set()
    await expect(page.locator('.db-status')).to_have_text('Saving latest changes…')
    assert await page.evaluate('DreamDesignBoard.isDirty()')
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Builder'
    await page.keyboard.press('Control+Enter')
    await saved(page)
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Pasted while saving'
    assert not state['errors']


async def test_export_preserves_parent_local_frames_in_flow_and_framed_groups(board):
    page, store, state = board
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [
        {'id': 'spacer', 'type': 'text', 'name': 'Spacer', 'text': 'Before group',
         'locked': False, 'style': {'height': 80}},
        {'id': 'flowgroup', 'type': 'group', 'name': 'Flowing group', 'locked': False,
         'style': {'width': 300, 'height': 200, 'background': '#333333'}, 'children': [
             {'id': 'innergroup', 'type': 'group', 'name': 'Framed group', 'locked': False,
              'style': {}, 'frame': {'x': 30, 'y': 40, 'width': 200, 'height': 100}, 'children': [
                  {'id': 'framed', 'type': 'text', 'name': 'Framed child', 'text': 'Inside parent',
                   'locked': False, 'style': {}, 'frame': {'x': 10, 'y': 20, 'width': 160, 'height': 50}}
              ]}
         ]}
    ]
    store.save(document, document['revision'])
    await page.evaluate('DreamDesignBoard.reload()')
    await saved(page)
    geometry = '''(node, attribute) => {
        const parent = node.parentElement, childBox = node.getBoundingClientRect(), parentBox = parent.getBoundingClientRect();
        const scale = parentBox.width / parent.offsetWidth;
        return {parent: node.offsetParent.getAttribute(attribute), left: node.offsetLeft, top: node.offsetTop,
            renderedX: Math.round((childBox.left - parentBox.left) / scale),
            renderedY: Math.round((childBox.top - parentBox.top) / scale)};
    }'''
    live = {node: await page.locator(f'[data-node-id="{node}"]').evaluate(geometry, 'data-node-id')
            for node in ('innergroup', 'framed')}
    async with page.expect_download() as download:
        await page.get_by_role('button', name='More', exact=True).click()
        await page.get_by_role('button', name='Export HTML', exact=True).click()
    exported_html = Path(await (await download.value).path()).read_text()
    offline = await page.context.browser.new_page()
    try:
        await offline.set_content(exported_html)
        exported = {node: await offline.locator(f'[data-export-node="{node}"]').evaluate(geometry, 'data-export-node')
                    for node in ('innergroup', 'framed')}
        assert exported == live
    finally:
        await offline.close()
    assert not state['errors']
