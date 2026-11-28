"""Pointer captures and temporary pan listeners end with the owning gesture."""
import pytest
from playwright.async_api import expect

from test_design_board_ui import saved

pytest_plugins = ['test_design_board_ui']
POINTER_EVENTS = ('pointermove', 'pointerup', 'pointercancel', 'lostpointercapture')


async def listener_counts(cdp):
    obj = await cdp.send('Runtime.evaluate', {
        'expression': 'document.querySelector(".db-viewport")', 'objectGroup': 'pan-audit'})
    try:
        result = await cdp.send('DOMDebugger.getEventListeners', {'objectId': obj['result']['objectId']})
        return {kind: sum(item['type'] == kind for item in result['listeners']) for kind in POINTER_EVENTS}
    finally:
        await cdp.send('Runtime.releaseObjectGroup', {'objectGroup': 'pan-audit'})


async def setup_board(page):
    await page.get_by_role('button', name='Blank board', exact=True).click()
    await saved(page)


async def blank_point(page):
    return await page.locator('.db-viewport').evaluate('''v => {
        const r = v.getBoundingClientRect();
        for (let y = r.top + 12; y < r.bottom - 12; y += 12)
            for (let x = r.left + 12; x < r.right - 12; x += 12) {
                const node = document.elementFromPoint(x, y);
                if (node === v || node.classList.contains('db-world')) return {x, y};
            }
        throw Error('No empty canvas point');
    }''')


async def begin_pan(page):
    point = await blank_point(page)
    await page.mouse.move(point['x'], point['y'])
    await page.mouse.down()
    await page.mouse.move(point['x'] + 8, point['y'] + 8)
    return point


async def test_completed_actual_pans_release_every_temporary_listener(board):
    page, store, state = board
    await setup_board(page)
    cdp = await page.context.new_cdp_session(page)
    baseline = await listener_counts(cdp)
    original = store.path.read_bytes()
    before = await page.locator('.db-world').get_attribute('style')
    for _ in range(30):
        await begin_pan(page)
        await page.mouse.up()
    assert await page.locator('.db-world').get_attribute('style') != before
    assert await listener_counts(cdp) == baseline
    await page.evaluate('DreamDesignBoard.close()')
    assert await listener_counts(cdp) == baseline
    assert store.path.read_bytes() == original
    assert not state['errors']


@pytest.mark.parametrize('ending', ['cancel', 'lost-capture', 'escape', 'close', 'workspace'])
async def test_interrupted_actual_pan_stops_and_cleans_up(board, ending):
    page, store, state = board
    await setup_board(page)
    cdp = await page.context.new_cdp_session(page)
    baseline = await listener_counts(cdp)
    original = store.path.read_bytes()
    await page.locator('.db-viewport').evaluate('''v => {
        v.addEventListener('pointerdown', e => window.panPointerId = e.pointerId);
    }''')
    point = await begin_pan(page)
    assert await page.locator('.db-viewport').evaluate('v => v.hasPointerCapture(window.panPointerId)')
    if ending == 'cancel':
        # Browsers deliver pointercancel for device interruption; start/move use real mouse input.
        await page.locator('.db-viewport').evaluate('''v => v.dispatchEvent(new PointerEvent('pointercancel', {
            pointerId: window.panPointerId, bubbles: true
        }))''')
    elif ending == 'lost-capture':
        await page.locator('.db-viewport').evaluate('v => v.releasePointerCapture(window.panPointerId)')
        # Flush the browser's pending lostpointercapture before inspecting listener cleanup.
        await page.mouse.move(point['x'] + 9, point['y'] + 9)
    elif ending == 'escape':
        await page.keyboard.press('Escape')
        await expect(page.locator('#design-board')).to_be_visible()
    elif ending == 'close':
        await page.evaluate('DreamDesignBoard.close()')
        await expect(page.locator('#design-board')).to_be_hidden()
    else:
        await page.evaluate('window.dispatchEvent(new CustomEvent("dream:project-reset"))')
        await expect(page.locator('.db-alert')).to_contain_text('workspace is changing')
    assert await listener_counts(cdp) == baseline
    assert not await page.locator('.db-viewport').evaluate('v => v.hasPointerCapture(window.panPointerId)')
    if ending in ('close', 'workspace'):
        await page.evaluate('DreamDesignBoard.open()' if ending == 'close' else 'DreamDesignBoard.reload()')
        await saved(page)
    before_hover = await page.locator('.db-world').get_attribute('style')
    await page.mouse.move(point['x'] + 30, point['y'] + 30)
    await page.mouse.up()
    assert await page.locator('.db-world').get_attribute('style') == before_hover
    assert await listener_counts(cdp) == baseline
    assert store.path.read_bytes() == original
    assert not state['errors']


async def test_right_click_never_starts_pan_or_captures_pointer(board):
    page, store, state = board
    await setup_board(page)
    cdp = await page.context.new_cdp_session(page)
    baseline = await listener_counts(cdp)
    original = store.path.read_bytes()
    point = await blank_point(page)
    before = await page.locator('.db-world').get_attribute('style')
    await page.mouse.move(point['x'], point['y'])
    await page.mouse.down(button='right')
    await page.mouse.move(point['x'] + 25, point['y'] + 25)
    await page.mouse.up(button='right')
    assert await page.locator('.db-world').get_attribute('style') == before
    assert await listener_counts(cdp) == baseline
    assert store.path.read_bytes() == original
    assert not state['errors']


async def test_pan_ignores_other_pointers_and_keeps_capture_until_own_pointer_ends(board):
    page, _, state = board
    await setup_board(page)
    cdp = await page.context.new_cdp_session(page)
    baseline = await listener_counts(cdp)
    await page.locator('.db-viewport').evaluate('''v => {
        v.addEventListener('pointerdown', e => { if (e.isTrusted) window.panPointerId = e.pointerId; });
    }''')
    point = await begin_pan(page)
    before = await page.locator('.db-world').get_attribute('style')
    await page.locator('.db-viewport').evaluate('''v => {
        const other = window.panPointerId + 100;
        for (const type of ['pointerdown', 'pointermove', 'pointerup', 'pointercancel', 'lostpointercapture'])
            v.dispatchEvent(new PointerEvent(type, {pointerId: other, button: 0, clientX: 900, clientY: 800}));
    }''')
    assert await page.locator('.db-world').get_attribute('style') == before
    assert await page.locator('.db-viewport').evaluate('v => v.hasPointerCapture(window.panPointerId)')
    await page.mouse.move(point['x'] + 20, point['y'] + 20)
    assert await page.locator('.db-world').get_attribute('style') != before
    await page.mouse.up()
    assert await listener_counts(cdp) == baseline
    assert not state['errors']


async def test_finishing_pan_resumes_a_pending_edit_save(board):
    page, store, state = board
    await setup_board(page)
    await page.clock.install()
    await page.get_by_label('Artboard title', exact=True).fill('Save after pan')
    await page.get_by_label('Artboard title', exact=True).press('Tab')
    point = await begin_pan(page)
    await page.clock.run_for(450)
    assert store.state()['board']['artboards'][0]['title'] != 'Save after pan'
    await page.mouse.move(point['x'] + 16, point['y'] + 16)
    await page.mouse.up()
    await page.clock.run_for(150)
    await saved(page)
    assert store.state()['board']['artboards'][0]['title'] == 'Save after pan'
    assert not state['errors']
