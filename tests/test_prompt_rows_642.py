"""DREAM-642 (owner, 2026-11-19): text never reflows the rows under the prompt box.

[feedback]

This is the check. The real page, measured: with context rewriting off (the sentence that did it), after a result
message, and with a long counts line, the rows under the prompt box stay where they are. A new piece of text in
that area that moves anything fails here."""
import pytest
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_context_recovery_actions_ui import recovery_ui  # noqa: F401
from test_context_rewrite_ui import controls, rewrite_ui  # noqa: F401

ROWS = """()=>{const box=s=>{const n=document.querySelector(s);if(!n||n.offsetParent===null&&getComputedStyle(n).position!=='fixed')return null;
  const r=n.getBoundingClientRect();return {left:Math.round(r.left),top:Math.round(r.top),right:Math.round(r.right),bottom:Math.round(r.bottom),width:Math.round(r.width),height:Math.round(r.height)};};
  return {bench:box('#cw-bench'),controls:box('.ctx-rewrite-controls'),chip:box('#cw-context'),help:box('#ctx-rewrite-action-help'),
          measures:box('.cw-measures'),counts:box('.cw-counts'),perf:box('#perf'),pill:box('#chat-design-board'),composer:box('.composer'),
          said:box('#ctx-rewrite-feedback'),inner:[innerWidth,innerHeight]};}"""


async def _settle(server, page, state, size):
    await page.set_viewport_size({'width': size[0], 'height': size[1]})
    server.bus.publish(Event('hello', {'session_id': state['session_id'], 'provider': 'Codex', 'model': 'gpt-6.2-sol',
                                       'workspace': '/fixture/workspace'}))
    server.bus.publish(Event('activity_counts', {'created': 10, 'edited': 69, 'deleted': 0, 'tools': 371}))
    server.bus.publish(Event('stats', {'prompt_tokens': 173171, 'window': 500000}))
    await expect(page.locator('#chat-design-board')).to_be_visible()
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Off')
    return await page.evaluate(ROWS)


@pytest.mark.parametrize('size', [(2553, 1348), (1440, 900)])
async def test_rewriting_off_adds_no_row_under_the_prompt_box(rewrite_ui, size):
    server, page, state, writes, failures, pauses, errors = rewrite_ui
    assert state['mode'] == 'off'
    rows = await _settle(server, page, state, size)
    # one row: the context buttons sit on the Agents row beside the context chip, not on a row of their own
    assert rows['bench']['height'] <= 52, rows
    assert abs(rows['controls']['top'] - rows['chip']['top']) <= 6, rows
    assert rows['controls']['height'] <= 36, rows
    # the guidance takes no room (it is there for screen readers, and the disabled button's tooltip says it)
    assert rows['help']['width'] <= 1 and rows['help']['height'] <= 1, rows
    await expect(page.locator('#ctx-rewrite-action-help')).to_contain_text('Choose Auto or Manual')
    assert 'Rewriting is off' in await page.locator('#ctx-review-now').get_attribute('title')
    assert await page.locator('#ctx-review-now').get_attribute('aria-describedby') == 'ctx-rewrite-action-help'
    assert await page.locator('#ctx-rewrite-feedback').is_hidden()          # and no empty message box
    # turning rewriting on changes nothing about where things are
    await page.locator('#ctx-rewrite').click()
    await expect(page.locator('#ctx-review-now')).to_be_enabled()
    on = await page.evaluate(ROWS)
    assert on['bench'] == rows['bench'] and on['measures'] == rows['measures'] and on['pill'] == rows['pill'], (rows, on)
    assert errors == []


@pytest.mark.parametrize('size', [(2553, 1348), (1440, 900)])
async def test_a_result_message_floats_and_moves_nothing_then_goes_away(recovery_ui, rewrite_ui, size):
    page, state, writes, calls, recovery_failures, waits, errors = recovery_ui
    server = rewrite_ui[0]
    before = await _settle(server, page, state, size)
    await page.locator('#ctx-compact-now').click()
    said = page.locator('#ctx-rewrite-feedback')
    await expect(said).to_contain_text('compact completed')
    await expect(said).to_be_visible()
    after = await page.evaluate(ROWS)
    for part in ('bench', 'controls', 'chip', 'measures', 'pill', 'composer'):
        assert after[part] == before[part], (part, before[part], after[part])
    box = after['said']
    assert box and box['left'] >= 0 and box['top'] >= 0 and box['right'] <= size[0] and box['bottom'] <= size[1], after
    assert await said.evaluate("n=>getComputedStyle(n).position") == 'fixed'
    # a refusal is said the same way
    recovery_failures.append('Stop the turn first.')
    await page.locator('#ctx-compact-now').click()
    await expect(said).to_contain_text('Stop the turn first')
    assert (await page.evaluate(ROWS))['bench'] == before['bench']
    recovery_failures.clear()
    await page.locator('#ctx-compact-now').click()
    await expect(said).to_contain_text('compact completed')
    await expect(said).to_be_hidden(timeout=9000)                            # it does not stay over the page
    assert errors == []


@pytest.mark.parametrize('size', [(2553, 1348), (1440, 900), (700, 900)])
async def test_a_long_counts_line_wraps_beside_the_design_board_pill_not_it_under_the_line(rewrite_ui, size):
    server, page, state, writes, failures, pauses, errors = rewrite_ui
    short = await _settle(server, page, state, size)
    await page.evaluate("""()=>{document.querySelector('#perf').textContent='prefill 593 tok/s · decode 319.0 tok/s · context 173,171 / 500,000 (167K cached) · '
      +'a much longer line of measurements than the row has room for, as a local engine can report · '.repeat(3);}""")
    long = await page.evaluate(ROWS)
    # the pill is pinned to the right end of the line's first row, wherever the (bottom-anchored) block now starts
    assert long['pill']['right'] == short['pill']['right'], (short, long)
    assert long['pill']['top'] - long['measures']['top'] == short['pill']['top'] - short['measures']['top'] <= 8, (short, long)
    assert long['measures']['height'] > short['measures']['height']           # the long text did wrap ...
    for part in ('counts', 'perf'):
        assert long[part]['right'] <= long['pill']['left'], (part, long)      # ... beside the pill, never under or over it
    assert long['bench']['height'] == short['bench']['height'], (short, long)  # and the row of buttons is still one row
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert errors == []
