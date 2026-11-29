"""Every browser gets Dream's whole interface (DREAM-798).

A user ran Dream on another machine and opened the address it printed through a tunnel. They got the older bare
page (a prompt box and a feed) and found by accident that adding `?companion=1` gave them Dream: the whole
interface was switched on only by a word the desktop window adds to its own address. The owner, 2026-11-28,
on reading that: it is wrong.

What must hold: the address Dream prints opens the whole interface in an ordinary browser, and the session key
still leaves the address bar there; the bare page is still there for whoever asks for it by name; the desktop
window's own pane is unchanged; and a page opened without the key, or with an earlier Dream's key, says so
instead of promising to reconnect."""
import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dream(monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    server = StudioServer(EventBus(), on_control=lambda payload: None,
                          session={'provider': 'test', 'model': 'fixture', 'session_id': 'browser-default'})
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
            page.set_default_timeout(6000)
            yield page, url
            await browser.close()
    finally:
        await server.stop()


async def whole(page):
    return await page.evaluate("document.documentElement.classList.contains('companion')")


async def test_the_address_dream_prints_opens_the_whole_interface(dream):
    page, url = dream
    assert 'companion' not in url, "the printed address carries no switch"
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    assert await whole(page)
    await expect(page.locator('#dream-nav-agents')).to_be_visible()     # the menu a user was looking for
    assert 'token' not in page.url, "in a browser the key leaves the address bar"
    await page.reload()                                                 # ...and the tab still has it
    await expect(page.locator('#stat')).to_have_text('Ready')


async def test_the_bare_page_is_there_for_whoever_asks_for_it(dream):
    page, url = dream
    await page.goto(url.replace('/#', '/?companion=0#'))
    await expect(page.locator('#stat')).to_have_text('live')
    assert not await whole(page) and 'token' not in page.url


async def test_the_desktop_windows_own_pane_is_unchanged(dream):
    page, url = dream
    await page.goto(url.replace('/#', '/?companion=1#'))
    await expect(page.locator('#stat')).to_have_text('Ready')
    assert await whole(page) and 'token=' in page.url, "the window recognises its own pane by that address"


@pytest.mark.parametrize('address, title', [
    (lambda url: url.split('#')[0], 'This page was opened without its key'),
    (lambda url: url.split('#')[0] + '#token=the-key-of-an-earlier-dream', 'This page has the key of an earlier Dream'),
])
async def test_a_page_without_dreams_key_says_so(dream, address, title):
    page, url = dream
    await page.goto(address(url))
    await expect(page.locator('#studio-connection-title')).to_have_text(title)
    await expect(page.locator('#studio-connection-detail')).to_contain_text('Open the whole address Dream printed')
    await expect(page.locator('#stat')).to_have_text('No key')
