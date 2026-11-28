"""DREAM-695 (the owner, 2026-11-20): a yellow bar flashed across the bottom of the chat and made everything jump
whenever the page's connection dropped for a moment. A short drop now shows nothing; a lasting one shows a small pill
in the corner; neither moves anything on the page. The prompt area is still locked while disconnected."""
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

SCRIPT = Path(__file__).parents[1] / 'dream/gui/static/workspace-visibility.js'
PAGE = ('<html><head><style>html,body{margin:0;height:100%}body{display:flex;flex-direction:column}'
        '#log{flex:1}footer{height:120px}</style></head>'
        '<body><div id="log">the conversation</div><footer><textarea>Keep my draft</textarea></footer></body></html>')
BOXES = """() => { const box = e => { const b = e.getBoundingClientRect(); return [b.left, b.top, b.width, b.height]; };
  const note = document.getElementById('workspace-offline-note');
  return {log: box(document.getElementById('log')), footer: box(document.querySelector('footer')),
          note: note ? box(note) : null, text: note ? note.textContent : null,
          fixed: note ? getComputedStyle(note).position : null, inert: document.querySelector('footer').inert}; }"""


@pytest.fixture
async def view():
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page(viewport={'width': 2554, 'height': 1338})
        await page.set_content(PAGE)
        await page.add_script_tag(path=str(SCRIPT))
        yield page
        await browser.close()


async def test_a_connection_that_blips_shows_nothing_and_moves_nothing(view):
    before = await view.evaluate(BOXES)
    await view.evaluate('DreamWorkspaceVisibility.setSynchronized(false)')
    await view.wait_for_timeout(400)
    during = await view.evaluate(BOXES)
    assert during['note'] is None and during['inert'] is True                 # locked, and nothing on the screen
    assert (during['log'], during['footer']) == (before['log'], before['footer'])
    await view.evaluate('DreamWorkspaceVisibility.setSynchronized(true)')
    await view.wait_for_timeout(2600)                                          # well past the allowance: still nothing
    after = await view.evaluate(BOXES)
    assert after['note'] is None and after['inert'] is False
    assert (after['log'], after['footer']) == (before['log'], before['footer'])
    assert await view.locator('textarea').input_value() == 'Keep my draft'


async def test_a_disconnect_that_lasts_gets_a_small_pill_in_the_corner_and_still_moves_nothing(view):
    before = await view.evaluate(BOXES)
    await view.evaluate('DreamWorkspaceVisibility.setConnected(false)')
    await view.wait_for_timeout(2900)
    shown = await view.evaluate(BOXES)
    left, top, width, height = shown['note']
    assert shown['fixed'] == 'fixed' and shown['text'] == 'Disconnected · use Reconnect or Recover in the sidebar'
    assert width < 420 and height < 40 and top < 60 and left + width > 2554 - 40     # small, top right
    assert 'Saved' not in shown['text']                                        # it never was a save
    assert (shown['log'], shown['footer']) == (before['log'], before['footer']) and shown['inert'] is True
    await view.evaluate('DreamWorkspaceVisibility.setConnected(true)')
    gone = await view.evaluate(BOXES)
    assert gone['note'] is None and gone['inert'] is False
    assert (gone['log'], gone['footer']) == (before['log'], before['footer'])


async def test_drops_in_quick_succession_never_add_up_to_a_notice(view):
    for _ in range(6):                                                         # six blips of 600 ms, 300 ms apart
        await view.evaluate('DreamWorkspaceVisibility.setSynchronized(false)')
        await view.wait_for_timeout(600)
        await view.evaluate('DreamWorkspaceVisibility.setSynchronized(true)')
        await view.wait_for_timeout(300)
    assert (await view.evaluate(BOXES))['note'] is None
