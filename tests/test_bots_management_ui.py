"""Visible per-bot management, using saved assets and isolated CPU browsers."""
from pathlib import Path

import pytest
from playwright.async_api import expect

from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live, create  # noqa: F401
from test_bots_look import browser, open_page, focused_key, wait_for_pictures  # noqa: F401


SHOTS = Path('/tmp/dream309g-ui')


async def capture(page, name):
    SHOTS.mkdir(exist_ok=True)
    await wait_for_pictures(page)
    await page.screenshot(path=str(SHOTS / (name + '.png')))


@pytest.mark.parametrize('width', [320, 390, 720, 1440])
async def test_management_is_visible_and_ordered_at_every_width(browser, width):
    page = await open_page(browser, size=(width, 900))
    manage = page.get_by_role('button', name='Manage Scout', exact=True)
    await expect(manage).to_be_visible()
    assert await manage.inner_text() == 'Manage bot'
    assert await manage.get_attribute('aria-controls') == 'bt-panel'
    await expect(manage).to_have_attribute('aria-expanded', 'false')
    await page.evaluate("DreamBots.data.bots[0].name = 'A very long bot name that must yield to management'; DreamBots.render()")
    bounds = await page.locator('.bt-head').evaluate("""n => {
        const a=n.querySelector('.bt-who').getBoundingClientRect(), b=n.querySelector('[data-key="head:manage"]').getBoundingClientRect();
        return {overlap:a.right>b.left, outside:b.right>innerWidth, overflow:n.scrollWidth>n.clientWidth};
    }""")
    assert bounds == dict(overlap=False, outside=False, overflow=False)
    await capture(page, f'header-{width}')
    await page.locator('[data-key="head:manage"]').click()
    await expect(page.locator('[data-key="head:manage"]')).to_have_attribute('aria-expanded', 'true')
    cards = page.locator('.bt-panel-body > .bt-rows')
    assert await cards.nth(0).locator('button > b').all_inner_texts() == ['Engine', 'Permission', 'Skills', 'Apps', 'Files', 'Routines']
    assert await page.get_by_role('tablist', name='Bot details').get_by_role('tab').all_inner_texts() == ['Overview', 'Instructions', 'Memory']
    assert await page.locator('.bt-panel').evaluate('n => n.scrollWidth <= n.clientWidth')
    if width == 720:
        assert await page.locator('.bt-head').evaluate("n => n.querySelector('.bt-who').getBoundingClientRect().left >= n.getBoundingClientRect().left")
    await capture(page, f'management-{width}')
    assert page.trouble == []


@pytest.mark.parametrize('width', [320, 720, 1440])
async def test_keyboard_management_back_close_and_drafts(browser, width):
    page = await open_page(browser, size=(width, 900))
    manage = page.get_by_role('button', name='Manage Scout', exact=True)
    await manage.focus()
    await page.keyboard.press('Enter')
    assert await focused_key(page) == 'home:instructions'
    await page.keyboard.press('Enter')
    await page.get_by_role('textbox', name='BOT.md', exact=True).fill('A retained instruction draft')
    await page.keyboard.press('Escape')
    assert await focused_key(page) == 'home:instructions'
    await page.locator('[data-key="home:memory"]').click()
    await page.get_by_role('textbox', name='MEMORY.md', exact=True).fill('A retained memory draft')
    await page.keyboard.press('Escape')
    assert await focused_key(page) == 'home:memory'
    await page.keyboard.press('Escape')
    assert await focused_key(page) == 'head:manage'
    await expect(manage).to_have_attribute('aria-expanded', 'false')
    await page.keyboard.press('Space')
    for field, text in [('instructions', 'A retained instruction draft'), ('memory', 'A retained memory draft')]:
        await page.locator(f'[data-key="home:{field}"]').click()
        await expect(page.locator(f'[data-key="ed:{field}"]')).to_have_value(text)
        await page.get_by_role('button', name='Back', exact=True).click()
    await page.get_by_role('button', name='Close details', exact=True).click()
    assert await focused_key(page) == 'head:manage'
    await page.locator('.bt-who').click()
    await page.get_by_role('button', name='Close details', exact=True).click()
    assert await focused_key(page) == 'head:who'
    assert page.trouble == []


async def test_empty_memory_edit_failed_save_and_retry_are_accessible(live):
    page = live
    bot = await create(page)
    await page.get_by_role('button', name='Close details', exact=True).click()
    await page.get_by_role('button', name='Manage Scout', exact=True).click()
    await page.locator('[data-key="home:memory"]').click()
    switch = page.get_by_role('switch', name='Can save memories', exact=True)
    await expect(switch).to_have_attribute('aria-checked', 'false')
    memory = page.get_by_role('textbox', name='MEMORY.md', exact=True)
    await expect(memory).to_be_editable()
    await memory.fill('Owner-written memory')
    page.fail_action = 'save'
    await page.get_by_role('button', name='Save changes', exact=True).click()
    await expect(page.get_by_role('alert')).to_contain_text('Fixture rejected this write')
    await page.set_viewport_size({'width': 320, 'height': 900})
    await capture(page, 'memory-failed-save-320')
    await page.get_by_role('button', name='Dismiss error', exact=True).click()
    await page.get_by_role('button', name='Back', exact=True).click()
    await page.get_by_role('button', name='Close details', exact=True).click()
    await page.get_by_role('button', name='Manage Scout', exact=True).click()
    await page.locator('[data-key="home:memory"]').click()
    await expect(memory).to_have_value('Owner-written memory')
    assert page.setup.store.read(bot, 'memory') != 'Owner-written memory'
    page.fail_action = None
    await page.get_by_role('button', name='Save changes', exact=True).click()
    await eventually(lambda: page.setup.store.read(bot, 'memory') == 'Owner-written memory')
    assert not page.setup.store.get(bot.id).can_save
    await capture(page, 'memory-saved-320')
    await page.get_by_role('button', name='Back', exact=True).click()
    await page.locator('[data-key="home:skills"]').click()
    await expect(page.get_by_text('No skills added yet. Add a playbook from Dream or write one for this bot.', exact=True)).to_be_visible()
    await expect(page.get_by_role('button', name='New skill', exact=True)).to_be_visible()
    await expect(page.get_by_role('button', name="Add from Dream's skills", exact=True)).to_be_visible()
    await page.get_by_role('button', name='Back', exact=True).click()
    await page.locator('[data-key="home:apps"]').click()
    await expect(page.locator('.bt-panel').get_by_role('button', name='Connect apps', exact=True)).to_be_visible()
    await expect(page.get_by_text('No apps connected yet. Connect an app, then allow this bot to use it.', exact=True)).to_be_visible()
    await capture(page, 'empty-apps-320')
    await page.locator('.bt-panel').get_by_role('button', name='Connect apps', exact=True).click()
    await expect(page.get_by_role('dialog', name='Settings', exact=True)).to_be_visible()


async def test_missing_connection_retained_access_is_visible_and_revocable(browser):
    page = await open_page(browser, size=(390, 900))
    await page.evaluate("""() => {
        DreamBots.data.APPS.servers = DreamBots.data.APPS.servers.filter(s => s.id !== 'browser');
        DreamBots.render();
    }""")
    await page.get_by_role('button', name='Manage Scout', exact=True).click()
    await expect(page.locator('[data-key="home:apps"]')).to_contain_text('unavailable')
    await page.locator('[data-key="home:apps"]').click()
    box = page.locator('[data-key="apps:browser"]')
    await expect(box).to_be_checked()
    await expect(box).to_be_enabled()
    await expect(page.locator('label').filter(has=box)).to_contain_text('Connection no longer configured')
    await capture(page, 'missing-connection-390')
    await box.click()
    assert await focused_key(page) == 'apps:connect'
    assert 'browser' not in await page.evaluate('DreamBots.data.bots[0].apps')
    await page.evaluate("DreamBots.act('app-toggle', {id:'browser'})")
    assert 'browser' not in await page.evaluate('DreamBots.data.bots[0].apps')
    assert page.trouble == []


async def test_rejected_revocation_restores_checkbox_and_keeps_grant(live):
    page = live
    bot = await create(page)
    bot.apps = ['offline']
    page.setup.store.save_settings(bot)
    page.setup.host._apps = lambda: {'servers': [{'id': 'offline', 'name': 'Offline app', 'state': 'off'}], 'plugins': [], 'skills': 0}
    page.setup.host._apps_cache = None
    page.push()
    await page.get_by_role('button', name='Close details', exact=True).click()
    await page.get_by_role('button', name='Manage Scout', exact=True).click()
    await page.locator('[data-key="home:apps"]').click()
    box = page.locator('[data-key="apps:offline"]')
    await expect(box).to_be_checked()
    page.fail_action = 'app-toggle'
    await box.click()
    await expect(page.get_by_role('alert')).to_contain_text('Fixture rejected this write')
    await expect(box).to_be_checked()
    await expect(box).to_be_enabled()
    assert page.setup.store.get(bot.id).apps == ['offline']
