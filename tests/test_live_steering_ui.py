"""Shipped composer steering control, with an isolated model-free Studio."""
import pytest
from playwright.async_api import expect
from dream.core.backends.base import Event
from test_desktop_companion import studio  # noqa: F401


@pytest.mark.asyncio
async def test_send_hands_a_message_over_mid_turn_keeps_a_failed_draft_and_retries_it(studio, tmp_path):
    """DREAM-765 (the owner, 2026-11-25: [feedback]): once a turn says it takes messages (steering_ready), Send hands one over mid-turn and the separate Steer
    button goes; a refused one keeps its draft, and the retry keeps its id and its turn. Before that, and after the
    turn, Send is what it was."""
    server, page, url, prompts, errors = studio
    corrections = []
    fail = True
    async def steer(text, identifier, target):
        corrections.append((text, identifier, target))
        if fail:
            raise ValueError('Turn is preparing; keep the correction.')
        return {'id': identifier, 'status': 'queued_after_turn'}
    server._on_steer = steer
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    await expect(page.locator('#steer')).to_be_hidden()
    server.bus.publish(Event('turn_start', {}))
    await expect(page.locator('#send')).to_have_text('Queue')          # the turn has not said it takes messages yet
    server.bus.publish(Event('steering_ready', {'session_id': 'original', 'turn': 1}))
    await expect(page.locator('#send')).to_have_text('Send')
    await expect(page.locator('#steer')).to_be_hidden()
    await expect(page.locator('#send')).to_have_attribute('title', 'Send now · the model reads it when its current step finishes')
    await page.locator('#input').fill('Use a blue sky.')
    await page.locator('#send').click()
    await expect(page.locator('#stream')).to_contain_text('Turn is preparing; keep the correction.')
    await expect(page.locator('#input')).to_have_value('Use a blue sky.')
    fail = False
    server.bus.publish(Event('steering_ready', {'session_id': 'replacement', 'turn': 2}))
    await page.wait_for_function("steeringTarget?.session_id === 'replacement'")
    await page.locator('#send').click()
    await expect(page.locator('#input')).to_have_value('')
    await expect(page.locator('#stream')).to_contain_text('It is queued and will be read as soon as the current turn ends')
    assert corrections[0] == corrections[1]
    assert corrections[1][2] == {'session_id': 'original', 'turn': 1}
    assert not prompts
    for width in (390, 720, 1280):
        await page.set_viewport_size({'width': width, 'height': 800})
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), await page.evaluate("() => ({width:innerWidth,scroll:document.documentElement.scrollWidth,over:[...document.querySelectorAll('body *')].filter(n=>n.getBoundingClientRect().right>innerWidth+1&&getComputedStyle(n).display!=='none').slice(0,12).map(n=>[n.id,n.className,n.getBoundingClientRect().right])})")
        await expect(page.locator('#send')).to_be_visible()
    await page.screenshot(path=str(tmp_path / 'steering-control.png'))
    server.bus.publish(Event('turn_end', {'interrupted': True}))
    await expect(page.locator('#steer')).to_be_hidden()
    await page.locator('#input').fill('Next task.')
    await page.locator('#send').click()
    await expect(page.locator('#input')).to_have_value('')
    assert prompts == ['Next task.']
    assert len(corrections) == 2
    assert not errors
