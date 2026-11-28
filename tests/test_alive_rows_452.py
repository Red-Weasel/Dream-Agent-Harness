"""DREAM-452: a Thinking or tool row whose work is still going visibly moves (three dots, a running clock, a pulsing
icon), also when the model sends no thinking text; Codex's reported reasoning reaches the Thinking row."""
import os
import re

from playwright.async_api import expect

from dream.core.backends.base import Event
from dream.core.backends.cli_agent import CodexAdapter
from test_desktop_chat import chat as _chat

chat = _chat
ANIMATION = "el => getComputedStyle(el).animationName"


async def test_thinking_row_moves_and_counts_while_the_model_thinks_without_text(chat):
    srv, page, _, _ = chat
    srv.bus.publish(Event('turn_start', {}))
    srv.bus.publish(Event('thinking_delta', ''))            # a model that reports no thinking text
    row = page.locator('#stream .think').last
    await expect(row).to_have_attribute('data-active', 'true')
    dots = row.locator('summary .feed-alive i')
    await expect(dots).to_have_count(3)
    await expect(dots.first).to_be_visible()
    assert await dots.first.evaluate(ANIMATION) == 'feed-alive'
    assert await row.locator('summary > [data-dream-activity-icon]').evaluate(ANIMATION) == 'dream-activity-alive'
    await expect(row.locator('summary .feed-clock')).to_have_text(re.compile(r'^\d+ s$'), timeout=4000)
    if os.environ.get('DREAM_SHOT_452'):
        await page.screenshot(path=os.environ['DREAM_SHOT_452'])
    srv.bus.publish(Event('tool_use', {'id': 't1', 'name': 'run_bash', 'input': {'command': 'make'}}))
    await expect(row).to_have_attribute('data-active', 'false')
    await expect(row.locator('.feed-alive')).to_have_count(0)                  # finished thinking: nothing moves
    assert await row.locator('summary > [data-dream-activity-icon]').evaluate(ANIMATION) == 'none'


async def test_tool_row_moves_until_its_result_arrives(chat):
    srv, page, _, _ = chat
    srv.bus.publish(Event('turn_start', {}))
    srv.bus.publish(Event('tool_use', {'id': 't1', 'name': 'run_bash', 'input': {'command': 'make'}}))
    row = page.locator('#stream .tool').last
    await expect(row.locator('.badge')).to_have_text('Running')
    await expect(row.locator('summary .feed-alive i')).to_have_count(3)
    assert await row.locator('summary .feed-alive i').first.evaluate(ANIMATION) == 'feed-alive'
    await expect(row.locator('summary .feed-clock')).to_have_text(re.compile(r'^\d+ s$'), timeout=4000)
    srv.bus.publish(Event('tool_result', {'id': 't1', 'name': 'run_bash', 'content': 'ok', 'is_error': False}))
    await expect(row.locator('.badge')).to_have_text('Completed')
    await expect(row.locator('.feed-alive')).to_have_count(0)
    await expect(row.locator('summary .feed-clock')).to_have_text(re.compile(r'^\d+ s$'))   # how long it took stays


async def test_reduced_motion_keeps_the_dots_as_a_fade(chat):
    srv, page, _, _ = chat
    await page.emulate_media(reduced_motion='reduce')
    srv.bus.publish(Event('turn_start', {}))
    srv.bus.publish(Event('thinking_delta', ''))
    dot = page.locator('#stream .think summary .feed-alive i').first
    await expect(dot).to_be_visible()
    assert await dot.evaluate(ANIMATION) == 'feed-alive-fade'


def test_codex_reasoning_reaches_the_thinking_row():
    adapter = CodexAdapter()
    events = adapter.translate({'type': 'item.completed', 'item': {
        'id': 'item_0', 'type': 'reasoning', 'text': '**Comparing the two powers**'}}, {})
    assert [(e.kind, e.data) for e in events] == [('thinking_delta', '**Comparing the two powers**\n\n')]
    assert adapter.translate({'type': 'item.completed', 'item': {'id': 'item_1', 'type': 'reasoning', 'text': ''}}, {}) == []
