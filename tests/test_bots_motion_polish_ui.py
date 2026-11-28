"""Companion motion, owner art and compact real connection setup journeys."""
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_bots_host import setup  # noqa: F401
from test_bots_live import live, create  # noqa: F401
from test_bots_look import browser, open_page, wait_for_pictures  # noqa: F401

SHOTS = Path('/tmp/dream-motion-polish-review')


@pytest.mark.parametrize('width', [1440, 390])
async def test_twelve_clouds_motion_pause_and_owner_layers(browser, width):
    page = await open_page(browser, size=(width, 900))
    await page.get_by_role('button', name='Manage Scout', exact=True).click()
    await page.get_by_role('button', name='Change companion picture', exact=True).click()
    pictures = page.get_by_role('radiogroup', name='Picture', exact=True)
    await expect(pictures.get_by_role('radio')).to_have_count(12)
    for name in ['Ember', 'Sage', 'Frost', 'Tempest', 'Aurora', 'Dusk']:
        await pictures.get_by_role('radio', name=name + ' cloud', exact=True).click()
        await expect(pictures.get_by_role('radio', name=name + ' cloud', exact=True)).to_have_attribute('aria-checked', 'true')
    await wait_for_pictures(page)
    SHOTS.mkdir(exist_ok=True)
    await page.screenshot(path=str(SHOTS / f'cloud-picker-{width}.png'))
    await page.get_by_role('button', name='Back', exact=True).click()
    avatar = page.locator('.bt-companion-picture img')
    assert await avatar.evaluate("n=>getComputedStyle(n).animationIterationCount") == 'infinite'
    assert await avatar.evaluate("n=>getComputedStyle(n).animationName") == 'bt-dusk'
    assert await avatar.evaluate("n=>{const a=n.getAnimations()[0];a.pause();a.currentTime=0;const first=getComputedStyle(n).transform;a.currentTime=3400;return first!==getComputedStyle(n).transform}")
    # Resume the test-controlled animation before testing the viewer pause switch.
    await avatar.evaluate('n=>n.getAnimations()[0].play()')
    await page.evaluate("DreamBots.act('prefs', {view:'general'})")
    pause = page.get_by_role('switch', name='Animate companions and avatar', exact=True)
    await expect(pause).to_have_attribute('aria-checked', 'true')
    await pause.focus()
    await page.keyboard.press('Space')
    await expect(pause).to_have_attribute('aria-checked', 'false')
    await page.get_by_role('button', name='Close settings', exact=True).click()
    assert await avatar.evaluate("n=>getComputedStyle(n).animationPlayState") == 'paused'
    await page.reload()
    assert await page.locator('#dream-bots').get_attribute('data-motion') == 'paused'
    # Messages carry two decorative layers; only the annulus rotates.
    owner = page.locator('.bt-msg.you .bt-owner-avatar').first
    await expect(owner).to_be_attached()
    # Both grow from the old message-cloud base; the owner art gets the larger
    # multiplier so its visible ring no longer sits below cloud size.
    cloud = page.locator('.bt-msg.assistant>.bt-pic').first
    cloud_box, owner_box = await cloud.bounding_box(), await owner.bounding_box()
    assert abs(cloud_box['width'] - (52.8 if width < 480 else 69.6)) < .1
    assert abs(owner_box['width'] - (57.2 if width < 480 else 75.4)) < .1
    assert owner_box['width'] > cloud_box['width']
    assert await owner.locator('.bt-owner-girl').evaluate("n=>getComputedStyle(n).animationName") == 'none'
    assert await owner.locator('.bt-owner-ring').evaluate("n=>getComputedStyle(n).animationName") == 'bt-owner-orbit'
    await page.emulate_media(reduced_motion='reduce')
    assert await owner.locator('.bt-owner-ring').evaluate("n=>getComputedStyle(n).animationName") == 'none'
    await wait_for_pictures(page)
    assert await page.locator('#dream-bots').evaluate('n=>n.scrollWidth <= n.clientWidth')
    await owner.scroll_into_view_if_needed()
    await owner.screenshot(path=str(SHOTS / f'owner-avatar-{width}.png'))
    await page.screenshot(path=str(SHOTS / f'conversation-{width}.png'))
    assert not page.trouble
    await page.close()


@pytest.mark.parametrize('width', [1440, 390])
async def test_secondary_google_guides_keep_honest_setup(live, width):
    page = live
    await page.set_viewport_size({'width': width, 'height': 900})
    await create(page)
    from dream.bots.google_connections import catalog, setup_guide
    existing = page.setup.host._apps
    page.setup.host._apps = lambda: {**existing(), 'catalog': [
        {**row, 'guide': setup_guide(row['id'])} for row in catalog()]}
    page.setup.host._apps_cache = None
    page.push()
    await page.evaluate("DreamBots.act('prefs', {view:'apps'})")
    # Setup guides remain available as secondary help, not account connections.
    await expect(page.locator('.bt-connection-card')).to_have_count(0)
    help_section = page.locator('details.bt-app-setup-guides')
    await expect(help_section).not_to_have_attribute('open', '')
    await expect(page.get_by_role('heading', name='Saved connections', exact=True)).to_be_visible()
    await help_section.locator('summary').click()
    await expect(help_section).to_contain_text('Setup instructions only')
    await wait_for_pictures(page)
    for row in await help_section.locator('.bt-app-setup-guide').all():
        assert await row.locator('img').evaluate('n=>n.naturalWidth > 0')
        assert await row.evaluate('n=>n.scrollWidth <= n.clientWidth')
    assert await page.locator('#dream-bots').evaluate('n=>n.scrollWidth <= n.clientWidth')
    SHOTS.mkdir(exist_ok=True)
    await page.screenshot(path=str(SHOTS / f'connections-{width}.png'))
    start = page.get_by_role('button', name='Gmail setup guide', exact=True)
    await start.focus()
    await page.keyboard.press('Enter')
    guide = page.get_by_role('dialog', name='Gmail setup guide', exact=True)
    await expect(guide).to_contain_text('This guide does not connect an account')
    await expect(guide).to_contain_text('Direct Google sign-in is not available')
    await expect(guide.get_by_role('button', name='Configure custom MCP', exact=True)).to_have_count(0)
    # Opening setup must not silently enable/publish a connection.
    assert not any(a['type'] in ['server-create', 'server-toggle', 'server-oauth-start'] for a in page.actions)
