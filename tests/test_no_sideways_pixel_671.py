"""DREAM-671: with a preview open beside the chat, the page is exactly as wide as the window at every size, and the
preview still runs down beside the footer (the split is clipped sideways only)."""
import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat


@pytest.mark.parametrize('width,height', [(1000, 760), (1400, 900), (2554, 1338)])
async def test_the_page_is_never_wider_than_the_window_with_a_preview_open(chat, width, height):
    srv, page, _, _ = chat
    await page.set_viewport_size({'width': width, 'height': height})
    await page.evaluate("document.body.classList.add('has-artifact', 'chat-art')")
    await page.evaluate("document.querySelector('#artpanel').classList.add('open')")
    panel = page.locator('#artpanel')
    await expect(panel).to_be_visible()
    sizes = await page.evaluate("""() => { const s = getComputedStyle(document.querySelector('.split'));
      return [innerWidth, document.documentElement.scrollWidth, document.body.scrollWidth, s.overflowX, s.overflowY]; }""")
    assert sizes == [width, width, width, 'clip', 'visible'], sizes
    box = await panel.bounding_box()
    assert box['x'] > 300 and box['width'] > 300 and box['x'] + box['width'] <= width + 1, box
    await page.evaluate("window.scrollTo(5, 0)")                 # nothing to scroll sideways into
    assert await page.evaluate("[scrollX, document.documentElement.scrollLeft]") == [0, 0]
