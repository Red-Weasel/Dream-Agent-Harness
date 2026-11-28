"""The real Dream shell keeps the board, Chat and its composer in usable space."""
import re
import asyncio
from chat_more import bar_action
from pathlib import Path

from playwright.async_api import expect

from dream import config
from test_chat_artifact_panel import COFFEE, build as _build
from test_design_board_integration import select_title

build = _build


async def test_board_load_completion_does_not_override_newer_navigation(build, tmp_path, monkeypatch):
    _, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    requested, release = asyncio.Event(), asyncio.Event()

    async def delayed(route):
        if route.request.method == 'GET':
            requested.set()
            await release.wait()
        await route.continue_()

    await page.route('**/api/design-board', delayed)
    await page.locator('#chat-design-board').click()
    await asyncio.wait_for(requested.wait(), 5)
    await page.locator('#dream-nav-home').click()
    release.set()
    await expect(page.locator('.db-status')).to_have_text('Start a board')
    await expect(page.locator('html')).to_have_attribute('data-dream-view', 'home')
    await expect(page.locator('#design-board')).not_to_be_visible()
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('#design-board')).to_be_visible()
    assert prompts == [] and errors == []


async def geometry(page):
    # Viewport media rules can apply before the resize event and its layout frame.
    await page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    return await page.evaluate("""() => {
      const rect=id=>{const r=document.getElementById(id).getBoundingClientRect();
        return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width,height:r.height};};
      return {board:rect('design-board'),input:rect('input'),main:rect('main'),send:rect('send')};
    }""")


async def test_chat_entry_real_split_navigation_draft_and_viewport_preserved(build, tmp_path, monkeypatch):
    _, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await page.set_viewport_size({'width': 1440, 'height': 960})
    await page.locator('#input').fill('Keep my existing message')
    await page.locator('#chat-design-board').click()
    await page.get_by_role('button', name='Start with Lucid cards', exact=True).click()
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    await expect(page.locator('html')).to_have_class(re.compile(r'.*dream-board-docked.*'))
    box = await geometry(page)
    assert box['main']['right'] <= box['board']['left'] - 8, box
    assert box['input']['right'] <= box['board']['left'] - 8, box
    assert box['send']['right'] <= box['board']['left'] - 8, box
    assert box['input']['width'] >= 280 and box['board']['width'] >= 400, box
    await expect(page.locator('#design-board')).to_have_attribute('role', 'region')
    await select_title(page)
    transform = await page.locator('.db-world').get_attribute('style')
    await page.get_by_role('button', name='Expand board', exact=True).click()
    await expect(page.locator('#design-board')).to_have_attribute('role', 'dialog')
    await page.get_by_role('button', name='Beside chat', exact=True).click()
    assert await page.locator('.db-world').get_attribute('style') == transform
    await page.get_by_label('Design feedback', exact=True).fill('Keep the colors and reduce padding.')
    await page.get_by_role('button', name='Add to chat draft', exact=True).click()
    await expect(page.locator('#design-board')).to_be_visible()
    await expect(page.locator('#input')).to_be_focused()
    draft = await page.locator('#input').input_value()
    assert draft.startswith('Keep my existing message\n\n')
    assert 'Keep the colors and reduce padding.' in draft
    await page.locator('#dream-nav-home').click()
    await expect(page.locator('#design-board')).not_to_be_visible()
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('#design-board')).to_be_visible()
    await expect(page.locator('#input')).to_have_value(draft)
    output = Path('artifacts/dream358-board-workspace')
    output.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(output / 'chat-board-desktop.png'))
    await page.set_viewport_size({'width': 900, 'height': 900})
    await expect(page.locator('#design-board')).to_have_class(re.compile(r'.*db-compact.*'))
    box = await geometry(page)
    assert box['input']['right'] <= box['board']['left'] - 8, box
    assert box['board']['width'] >= 400, box
    await page.screenshot(path=str(output / 'chat-board-900.png'))
    await page.set_viewport_size({'width': 720, 'height': 800})
    await page.get_by_role('button', name='Back to chat', exact=True).click()
    await expect(page.locator('#design-board')).not_to_be_visible()
    await expect(page.locator('#input')).to_have_value(draft)
    await expect(page.locator('html')).not_to_have_class(re.compile(r'.*dream-board-docked.*'))
    assert prompts == [] and errors == []


async def test_viewer_add_reference_deduplicates_and_opening_it_restores_viewer(build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    await scripted.turn('Make a page', [('write_file', {'path': 'coffee/index.html', 'content': COFFEE})])
    initial_prompts = list(prompts)
    await (await bar_action(page, '#artifact-design-board')).click()
    await expect(page.locator('.db-reference')).to_contain_text('Coffee Shop')
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    count = await page.locator('.db-artboard').count()
    await page.get_by_role('button', name='Open artifact', exact=True).click()
    await expect(page.locator('#design-board')).not_to_be_visible()
    await expect(page.frame_locator('#artbody iframe').locator('#h')).to_have_text('Beans & Steam')
    await (await bar_action(page, '#artifact-design-board')).click()
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    await expect(page.locator('.db-artboard')).to_have_count(count)
    assert (scripted.ws / 'coffee/index.html').read_text() == COFFEE
    assert prompts == initial_prompts and errors == []
