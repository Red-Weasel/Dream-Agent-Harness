"""DREAM-670: the working/idle line by the message box has its words from the start and is always exactly one line,
so it never moves the prompt area: not a second after load, and not when its words are long in a narrow window."""
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat
WATCH = ('#cw-live', '.composer', '#input', '#stream')


async def boxes(page):
    return {selector: await page.locator(selector).first.bounding_box() for selector in WATCH}


async def test_the_line_is_complete_at_load_and_nothing_moves_when_the_timer_first_runs(chat):
    srv, page, _, _ = chat
    live = page.locator('#cw-live')
    # Read before the page's one-second timer can have run even once: the words are already there.
    assert await page.evaluate("document.querySelector('#cw-live').textContent") == 'Idle · waiting for your message'
    at_load = await boxes(page)
    assert at_load['#cw-live']['height'] >= 16
    await page.wait_for_timeout(1300)                       # the timer has run
    await expect(live).to_have_text('Idle · waiting for your message')
    assert await boxes(page) == at_load


async def test_the_words_do_not_come_from_a_timer(chat):
    """With every interval timer of the page disabled before it loads, the line still has its words and its height."""
    srv, page, _, _ = chat
    await page.add_init_script('window.setInterval = () => 0;')
    await page.reload()
    live = page.locator('#cw-live')
    await expect(live).to_be_attached()
    await expect(live).to_have_text('Idle · waiting for your message')
    assert (await live.bounding_box())['height'] >= 16


async def test_long_words_in_a_narrow_window_stay_on_one_line(chat):
    srv, page, _, _ = chat
    await page.set_viewport_size({'width': 420, 'height': 800})
    live = page.locator('#cw-live')
    await expect(live).to_have_text('Idle · waiting for your message')
    idle = await boxes(page)
    srv.bus.publish(Event('turn_start', {}))
    await expect(live).to_contain_text('Working')
    srv.bus.publish(Event('tool_use', {'id': 't1', 'name': 'a_tool_with_a_very_long_name_' * 6, 'input': {}}))
    await expect(live).to_contain_text('a_tool_with_a_very_long_name_')
    working = await boxes(page)
    assert working['#cw-live']['height'] == idle['#cw-live']['height']
    assert {k: v for k, v in working.items() if k != '#stream'} == {k: v for k, v in idle.items() if k != '#stream'}
    text = live.locator('span').last
    assert await text.evaluate('n => n.scrollWidth > n.clientWidth')            # cut with an ellipsis, not wrapped
    assert await text.evaluate("n => [getComputedStyle(n).whiteSpace, getComputedStyle(n).textOverflow, getComputedStyle(n).overflowX]") \
        == ['nowrap', 'ellipsis', 'hidden']
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    srv.bus.publish(Event('result', {}))
    await expect(live).to_have_text('Idle · waiting for your message')
    assert (await boxes(page))['#cw-live'] == idle['#cw-live']
