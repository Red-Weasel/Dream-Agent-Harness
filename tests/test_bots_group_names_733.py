"""DREAM-733: in a group chat you can tell who is speaking.

Each bot's name has its own colour (by the bot's place in the list of bots, so it is the same in every chat), is
larger and bolder, and sits by the bot's picture on whichever side the message leans. A chat whose messages lean
both ways gets a wider column, so left and right are clearly apart. Real host and a real headless browser.
"""
import re
from pathlib import Path

import pytest
from playwright.async_api import expect

from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser, frames, wait_for_pictures  # noqa: F401

STYLE = Path(__file__).resolve().parents[1] / 'dream' / 'bots' / 'static' / 'bots.css'

# One row per bot message on the page: where its name, picture, bubble and column are, and how the name is drawn.
ROWS = """() => [...document.querySelectorAll('.bt-stream .bt-msg.assistant')].map(n => {
  const box = q => { const r = n.querySelector(q).getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom}; };
  const b = n.querySelector('.bt-by b'), style = getComputedStyle(b);
  return {name: b.textContent, right: n.classList.contains('leaning-right'), colour: style.color, size: style.fontSize,
          weight: style.fontWeight, token: n.querySelector('.bt-by').style.getPropertyValue('--bt-name'),
          label: box('.bt-by b'), picture: box('.bt-pic'), content: box('.bt-message-content'), bubble: box('.bt-bubble'),
          row: (r => ({left: r.left, right: r.right}))(n.getBoundingClientRect())};
})"""
# The colour the page draws ordinary text in, and the stream's reading column (its width inside its side padding).
PAGE = """() => {
  const root = document.querySelector('#dream-bots'), stream = document.querySelector('.bt-stream');
  const probe = root.appendChild(document.createElement('span'));
  probe.style.color = 'var(--bt-text)';
  const text = getComputedStyle(probe).color; probe.remove();
  const style = getComputedStyle(stream);
  return {text, column: stream.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
          col: style.getPropertyValue('--bt-col').trim(), order: DreamBots.data.bots.map(b => b.id)};
}"""


async def group_chat(page, names=('Nova', 'Wisp', 'Sage')):
    bots = [page.setup.store.create(name, '', 'claude') for name in names]
    gid = page.setup.host.create_group('Dreamscape', [bot.id for bot in bots])
    lines = ['I research primary sources and bring clear recommendations to the team.',
             'I turn the shared plan into working features and verify the result.',
             'I check the release notes.', 'Agreed.']
    speakers = [bots[0], bots[1], bots[2], bots[0]]
    page.setup.host._groups[gid]['messages'] = [
        {'id': 'fixture-user', 't': 'msg', 'who': 'you', 'at': 'Now', 'text': 'Introduce yourselves.'},
        *({'id': f'fixture-{index}', 't': 'msg', 'who': bot.id, 'at': 'Now', 'text': line}
          for index, (bot, line) in enumerate(zip(speakers, lines)))]
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'group', id})", gid)
    await expect(page.locator('.bt-msg.assistant')).to_have_count(4)
    await wait_for_pictures(page)
    await frames(page)
    return bots, gid


def test_twelve_name_colours_are_tokens_of_the_page_and_all_different():
    style = STYLE.read_text()
    tokens = dict(re.findall(r'--bt-name-(\d+):(#[0-9a-f]{6})', style))
    assert sorted(tokens, key=int) == [str(n) for n in range(1, 13)]
    assert len(set(tokens.values())) == 12
    assert '.bt-msg.assistant .bt-by b{color:var(--bt-name,var(--bt-text));font-size:14px;font-weight:700' in style


async def test_each_bots_name_has_its_own_colour_by_its_place_in_the_list(live):
    page = live
    bots, _ = await group_chat(page)
    rows, facts = await page.evaluate(ROWS), await page.evaluate(PAGE)
    assert [row['name'] for row in rows] == ['Nova', 'Wisp', 'Sage', 'Nova']
    order = facts['order']                                                 # the page's list of bots
    assert set(order) == {bot.id for bot in bots}
    for row, bot in zip(rows, [bots[0], bots[1], bots[2], bots[0]]):
        assert row['token'] == f'var(--bt-name-{order.index(bot.id) % 12 + 1})', row
        assert row['size'] == '14px' and row['weight'] == '700', row
    colours = [row['colour'] for row in rows]
    assert len({colours[0], colours[1], colours[2]}) == 3, colours        # three bots, three colours
    assert colours[0] == colours[3]                                          # the same bot, the same colour
    assert facts['text'] not in colours, (facts, colours)                    # none is the ordinary text colour
    # The same bot keeps its colour in its own chat.
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bots[1].id)
    page.setup.host._log_new(bots[1].id, {'t': 'msg', 'who': 'bot', 'text': 'Hello from my own chat.'})
    page.push()
    await expect(page.locator('.bt-msg.assistant')).to_have_count(1)
    alone = (await page.evaluate(ROWS))[0]
    assert alone['name'] == 'Wisp' and alone['colour'] == colours[1] and not alone['right']


@pytest.mark.parametrize('width', [2554, 1440])
async def test_the_name_sits_by_the_picture_on_the_side_the_message_leans(live, width):
    page = live
    await page.set_viewport_size({'width': width, 'height': 1338 if width == 2554 else 900})
    await group_chat(page)
    rows = await page.evaluate(ROWS)
    assert [row['right'] for row in rows] == [False, True, False, True]
    for row in rows:
        label, picture, content = row['label'], row['picture'], row['content']
        assert label['right'] - label['left'] > 20, row
        if row['right']:
            # picture at the right; the name ends just before it
            assert picture['left'] >= content['right'] - 1, row
            assert 0 <= picture['left'] - label['right'] <= 20, row
            assert abs(content['right'] - label['right']) <= 20, row
        else:
            # picture at the left; the name starts at the bubble column, next to it
            assert picture['right'] <= content['left'] + 1, row
            assert 0 <= label['left'] - content['left'] <= 20, row
            assert 0 <= label['left'] - picture['right'] <= 20, row
        assert label['bottom'] <= row['bubble']['top'] + 1, row                # above its bubble
    assert not page.errors


async def test_a_chat_that_leans_both_ways_has_a_wider_column_and_one_bot_keeps_the_reading_column(live):
    page = live
    await page.set_viewport_size({'width': 2554, 'height': 1338})
    bots, _ = await group_chat(page)
    rows, facts = await page.evaluate(ROWS), await page.evaluate(PAGE)
    assert facts['col'] == '1180px' and facts['column'] == pytest.approx(1180, abs=1), facts
    assert facts['column'] > 760
    left = min(row['row']['left'] for row in rows if not row['right'])
    right = max(row['row']['right'] for row in rows if row['right'])
    assert right - left == pytest.approx(1180, abs=2), (left, right)            # the two sides use the whole column
    assert await page.locator('.bt-main').evaluate('n => n.scrollWidth <= n.clientWidth')
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bots[0].id)
    page.setup.host._log_new(bots[0].id, {'t': 'msg', 'who': 'bot', 'text': 'Hello from my own chat.'})
    page.push()
    await expect(page.locator('.bt-msg.assistant')).to_have_count(1)
    await expect(page.locator('.bt-msg.leaning-right')).to_have_count(0)
    alone = await page.evaluate(PAGE)
    assert alone['col'] == '760px' and alone['column'] == pytest.approx(760, abs=1), alone
