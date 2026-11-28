"""Approved companion drawer, using the real host with private model-free fixtures."""
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live, create  # noqa: F401
from test_bots_look import browser, wait_for_pictures  # noqa: F401


@pytest.mark.parametrize('width', [1440, 390])
async def test_companion_tabs_identity_drafts_and_resize(live, width):
    page = live
    await page.set_viewport_size({'width': width, 'height': 900})
    bot = await create(page)
    tabs = page.get_by_role('tablist', name='Bot details')
    await expect(tabs).to_be_visible()
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await expect(page.locator('.bt-companion-picture')).to_be_visible()
    assert await page.locator('.bt-panel-body .bt-drow > b').all_inner_texts() == [
        'Engine', 'Permission', 'Skills', 'Apps', 'Files', 'Routines']
    actions = [page.get_by_role('button', name=name, exact=True) for name in ('Open folder', 'Duplicate', 'Delete bot')]
    assert await actions[0].evaluate('(n, names) => names.every(name => [...n.parentElement.querySelectorAll("button")].some(b=>b.textContent.trim()===name))', ['Open folder', 'Duplicate', 'Delete bot'])
    await page.get_by_role('button', name='Edit name and title', exact=True).click()
    dialog = page.get_by_role('dialog', name='Edit name and title')
    await dialog.get_by_label('Name', exact=True).fill('Nova')
    await dialog.get_by_label('Title', exact=True).fill('Research and creative intelligence')
    await dialog.get_by_role('button', name='Save changes', exact=True).click()
    await expect(page.locator('.bt-companion-identity h3')).to_have_text('Nova')
    await expect(page.locator('.bt-companion-title')).to_have_text('Research and creative intelligence')
    assert page.setup.store.get(bot.id).label == 'Research and creative intelligence'
    await expect(page.locator('[data-key="foot:text"]')).to_have_attribute('placeholder', 'Message Nova')
    if width == 1440:
        grip = page.get_by_role('separator', name='Resize details')
        before = int(await grip.get_attribute('aria-valuenow'))
        await grip.focus()
        await page.keyboard.press('ArrowLeft')
        assert int(await grip.get_attribute('aria-valuenow')) == before + 32
    await page.get_by_role('tab', name='Overview', exact=True).focus()
    await page.keyboard.press('ArrowRight')
    await expect(page.get_by_role('tab', name='Instructions', exact=True)).to_be_focused()
    draft = page.get_by_role('textbox', name='BOT.md', exact=True)
    await draft.fill('A draft kept across tabs and a rejected save.')
    await page.get_by_role('tab', name='Memory', exact=True).click()
    await page.get_by_role('textbox', name='MEMORY.md', exact=True).fill('Private memory draft')
    await page.get_by_role('tab', name='Instructions').click()
    await expect(draft).to_have_value('A draft kept across tabs and a rejected save.')
    page.fail_action = 'save'
    await page.get_by_role('button', name='Save changes', exact=True).click()
    await expect(page.get_by_role('alert')).to_contain_text('Fixture rejected this write')
    await expect(draft).to_have_value('A draft kept across tabs and a rejected save.')
    await page.get_by_role('button', name='Dismiss error', exact=True).click()
    page.fail_action = None
    await page.get_by_role('button', name='Save changes', exact=True).click()
    await eventually(lambda: page.setup.store.read(bot,'instructions') == 'A draft kept across tabs and a rejected save.')
    await page.get_by_role('tab', name='Overview', exact=True).click()
    assert await page.locator('.bt-panel').evaluate('n => n.scrollWidth <= n.clientWidth')
    await wait_for_pictures(page)
    await page.evaluate("document.getAnimations().filter(a=>a.effect?.target?.matches('.bt-companion-motion > img')).forEach(a=>{a.pause();a.currentTime=0;})")
    folder = Path('/tmp/dream-companion-details-review')
    folder.mkdir(exist_ok=True)
    await page.screenshot(path=str(folder / f'overview-{width}.png'))
    await page.get_by_role('tab', name='Instructions').click()
    await page.screenshot(path=str(folder / f'instructions-{width}.png'))
