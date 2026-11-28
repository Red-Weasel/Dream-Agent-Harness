"""The Bots page (DREAM-299): sample bots in headless Chromium only, never on the owner's display.

The page is served from the package's own files through Playwright's request routing (no server, no network):
/bots/* from dream/bots/static and /assets/* from dream/gui/static. Any other request, a missing file, a console
error or a websocket fails the test. BOTS_SHOTS=<folder> also saves the screenshots the owner reviews."""
import io
import os
import re
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
BOTS = ROOT / 'dream' / 'bots' / 'static'
ASSETS = ROOT / 'dream' / 'gui' / 'static'
SHOTS = os.environ.get('BOTS_SHOTS')
TYPES = {'.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.png': 'image/png', '.svg': 'image/svg+xml'}
ENGINES = ['Local', 'Claude', 'Codex', 'Grok', 'Gemini', 'GitHub Copilot']


@pytest.fixture
async def browser():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=['--disable-gpu'])
        yield b
        await b.close()


async def open_page(browser, query='', size=(1440, 900), init=None):
    page = await browser.new_page(viewport={'width': size[0], 'height': size[1]})
    page.set_default_timeout(10_000)            # nothing here takes long: a missing control fails in seconds
    page.trouble = []
    if init:
        await page.add_init_script(init)

    async def serve(route):
        m = re.match(r'http://bots\.test/(bots|assets)/([^?#]+)', route.request.url)
        if not m:
            page.trouble.append('outside: ' + route.request.url)
            await route.abort()
            return
        base = (BOTS if m[1] == 'bots' else ASSETS).resolve()
        path = (base / m[2]).resolve()
        if base not in path.parents or not path.is_file():
            page.trouble.append('missing: ' + route.request.url)
            await route.fulfill(status=404, body='')
            return
        await route.fulfill(status=200, body=path.read_bytes(), content_type=TYPES.get(path.suffix, 'application/octet-stream'))

    await page.route('**/*', serve)
    page.on('pageerror', lambda e: page.trouble.append('error: ' + str(e)))
    page.on('console', lambda msg: page.trouble.append('console: ' + msg.text) if msg.type == 'error' else None)
    page.on('websocket', lambda ws: page.trouble.append('websocket: ' + ws.url))
    await page.goto('http://bots.test/bots/bots.html' + query)
    await page.wait_for_selector('.bt-side', state='attached')
    return page


async def wait_for_pictures(page):
    """Every visible image has loaded and decoded, so a screenshot never catches a blank picture."""
    await page.wait_for_function("[...document.images].filter(i => i.offsetParent).every(i => i.complete && i.naturalWidth > 0)")
    await page.evaluate("Promise.all([...document.images].filter(i => i.offsetParent).map(i => i.decode()))")


async def shot(page, name):
    await wait_for_pictures(page)            # with or without BOTS_SHOTS: a picture that never loads fails the test here
    # Companion gestures are seekable; capture their settled state without waiting 12 seconds per screenshot.
    await page.evaluate("document.getAnimations().filter(a=>a.effect?.target?.matches('.bt-companion-motion > img')).forEach(a=>{a.pause();a.currentTime=0;})")
    await page.evaluate("""Promise.all(document.getAnimations().filter(a => a.effect?.getComputedTiming().endTime < Infinity)
        .map(a => a.finished.catch(() => null)))""")    # a turning chevron settles; endless ones (a working ring) run on
    if SHOTS:
        await page.screenshot(path=os.path.join(SHOTS, name), full_page=False)


async def frames(page):
    """Two animation frames, so what the window did (a resize, say) has reached the page."""
    await page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')


async def focused_key(page):
    return await page.evaluate("document.activeElement?.closest('[data-key]')?.dataset.key || document.activeElement?.tagName")


def test_the_palette_restores_owner_selected_rose_and_distinct_surfaces():
    css = (BOTS / 'bots.css').read_text()
    block = css[css.index('#dream-bots{'):]
    tokens = dict(re.findall(r'(--bt-[a-z0-9-]+):([^;]+);', block[:block.index('}')]))
    assert tokens['--bt-void'] == '#000000' and tokens['--bt-corona'] == '#f0609e' and tokens['--bt-nebula'] == '#f0609e'
    assert tokens['--bt-dusk'] == '#000000'
    assert tokens['--bt-haze'] == '#050505' and tokens['--bt-haze-2'] == '#101010'
    js = (BOTS / 'bots.js').read_text()                        # the rings' colours live in the script
    for borrowed in ('#ff8a4c', '#d97757', '#eb933a'):          # the old corona, the Claude accent, the old ember
        assert borrowed not in css.lower() and borrowed not in js.lower(), borrowed
    assert 'text-transform:uppercase' not in css.replace(' ', '')


def test_every_colour_is_a_token():
    """Every colour the page draws is a token on #dream-bots, so another set (a light mode, later) is one block."""
    css = (BOTS / 'bots.css').read_text()
    start = css.index('#dream-bots{')
    rest = css[:start] + css[css.index('}', start) + 1:]
    palettes = re.findall(r'#dream-bots(?:\[data-(?:theme|accent)=[a-z]+\])+\{([^}]*)\}', rest)
    for palette in palettes:
        assert all(declaration.strip().startswith(('--bt-', 'color-scheme:')) for declaration in palette.split(';') if declaration.strip())
    rest = re.sub(r'#dream-bots(?:\[data-(?:theme|accent)=[a-z]+\])+\{[^}]*\}', '', rest)
    rest = re.sub(r'html,body\{[^}]*\}', '', rest)                # before the script runs: the void, once
    # Mask black defines opacity, not a painted interface color.
    rest = re.sub(r'mask-image:[^;]*;', '', rest)
    assert re.findall(r'#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(', rest) == []
    js = (BOTS / 'bots.js').read_text()
    start = js.index('const RINGS = {')
    rings = js[start:js.index('};', start)]                       # the rings' own colours are their art
    assert re.findall(r'#[0-9a-fA-F]{3,8}\b|rgba?\(', js.replace(rings, '')) == []


def lab(hex_color):
    """CIE L*a*b* of an sRGB colour (D65), for how far apart two colours look."""
    def linear(c):
        return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92
    r, g, b = (linear(int(hex_color[i:i + 2], 16) / 255) for i in (1, 3, 5))
    x, y, z = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047, 0.2126 * r + 0.7152 * g + 0.0722 * b, (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(v):
        return v ** (1 / 3) if v > 216 / 24389 else (24389 / 27 * v + 16) / 116
    return 116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))


def test_the_six_rings_are_six_colours_and_none_is_brown():
    import colorsys
    import itertools
    js = (BOTS / 'bots.js').read_text()
    start = js.index('const RINGS = {')
    rings = {k: v.split(', ') for k, v in re.findall(r"(\w+): \[('#[0-9a-f]{6}', '#[0-9a-f]{6}', '#[0-9a-f]{6}')\]", js[start:js.index('};', start)])}
    rings = {k: [c.strip("'") for c in v] for k, v in rings.items()}
    assert sorted(rings) == sorted(KINDS)
    for kind, stops in rings.items():                            # bronze is an orange that is not the Dream orange
        for c in stops:
            h, light, _ = colorsys.rgb_to_hls(*(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)))
            assert not (15 <= h * 360 <= 50 and light < 0.55), (kind, c)
    first = KINDS[:6]                                            # the first set was drawn to stand well apart
    for a, b in itertools.combinations(rings, 2):                # each ring's main colour stands apart from every other
        apart = sum((p - q) ** 2 for p, q in zip(lab(rings[a][1]), lab(rings[b][1]))) ** 0.5
        # Twelve colours cannot all be 40 apart; the second set is nearer (Dream and Frost are the closest pair, 13.6).
        # No two may be the same colour to the eye.
        assert apart >= (40 if a in first and b in first else 12), (a, b, round(apart, 1))


async def test_the_list_and_a_conversation(browser):
    page = await open_page(browser, '?top=1')
    assert await page.evaluate("getComputedStyle(document.body).backgroundColor") == 'rgb(0, 0, 0)'
    assert await page.locator('.bt-side').evaluate("el => getComputedStyle(el).backgroundColor") == 'rgb(0, 0, 0)'
    rows = page.locator('.bt-side .bt-row')
    assert await rows.count() == 6                       # five bots and one group chat
    assert await rows.nth(0).get_attribute('aria-current') == 'true'
    assert 'unread' not in (await rows.nth(0).get_attribute('class'))    # the open conversation is read
    assert await page.locator('.bt-who b').inner_text() == 'Scout'
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Claude'
    assert await rows.nth(0).locator('.bt-row-line').inner_text() == 'Needs you: run a command'   # what blocks its work comes first
    stream = page.locator('.bt-stream')
    assert await stream.locator('.bt-day').all_inner_texts() == ['Yesterday', 'Today']
    tool = stream.locator('details.bt-tool').first       # a finished step is its own row now, not folded under an activity line
    await tool.locator('summary').click()
    assert 'Ideal client' in await tool.inner_text()
    await shot(page, 'bots-chat-top-1440.png')
    for name in ('Apply', 'Edit first', 'Discard', 'Allow once', 'Deny', 'Open', 'Download', 'Undo'):
        assert await stream.get_by_role('button', name=name, exact=True).count() >= 1, name
    assert await stream.get_by_role('button', name='Always allow', exact=True).count() == 0   # asked during a routine
    assert "Always allow isn't offered" in await stream.inner_text()
    assert await stream.locator('.bt-opt .bt-key').all_inner_texts() == ['A', 'B', 'C']
    await stream.evaluate('s => s.scrollTop = s.scrollHeight')
    await shot(page, 'bots-chat-1440.png')
    assert page.trouble == []


# What each visible picture shows: a cloud's file, or 'ring:<kind>'.
SEEN = """() => {
    const art = p => p.querySelector('img')?.getAttribute('src') || (p.querySelector('svg') ? 'ring:' + p.dataset.kind : 'none');
    const all = s => [...document.querySelectorAll(s + ' .bt-pic')].filter(p => p.offsetParent).map(art);
    return {rows: [...document.querySelectorAll('.bt-side .bt-row')].map(r => [...r.querySelectorAll('.bt-pic')].map(art)),
            head: all('.bt-head'), stream: all('.bt-stream'), panel: all('.bt-panel')};
}"""
KINDS = ['spark', 'echo', 'nova', 'wisp', 'dream', 'gronk', 'ember', 'sage', 'frost', 'tempest', 'aurora', 'dusk']   # twelve since the second set of pictures
LIST = [['spark'], ['dream'], ['gronk'], ['wisp'], ['echo'], ['spark', 'dream', 'echo']]   # Scout to Trend Watch, Launch team


def drawn(kinds, style):
    return [f'clouds/{k}.png' if style == 'clouds' else f'ring:{k}' for k in kinds]


async def test_every_picture_is_drawn_in_the_page_wide_style(browser):
    page = await open_page(browser, '?bot=writer&settings=picture')
    panel = page.locator('.bt-panel')
    seen = await page.evaluate(SEEN)
    assert seen['rows'] == [drawn(r, 'clouds') for r in LIST]                # clouds unless the page opens with ?style=rings
    assert seen['head'] == drawn(['dream'], 'clouds') and seen['panel'] == drawn(KINDS, 'clouds')
    choices = panel.get_by_role('radio')
    assert await choices.all_inner_texts() == [k.capitalize() + ' cloud' for k in KINDS]
    assert await panel.get_by_role('radio', name='Dream cloud').get_attribute('aria-checked') == 'true'
    await shot(page, 'bots-picture-1440.png')
    await panel.get_by_role('radio', name='Nova cloud').click()
    seen = await page.evaluate(SEEN)
    assert seen['rows'][1] == drawn(['nova'], 'clouds') and seen['rows'][5] == drawn(['spark', 'nova', 'echo'], 'clouds')
    assert seen['head'] == drawn(['nova'], 'clouds')
    await page.evaluate("window.DreamBots.act('style', {value: 'rings'})")      # the one switch Settings > Bot pictures uses
    seen = await page.evaluate(SEEN)
    assert seen['rows'] == [drawn(r, 'rings') for r in [['spark'], ['nova'], ['gronk'], ['wisp'], ['echo'], ['spark', 'nova', 'echo']]]
    assert seen['head'] == drawn(['nova'], 'rings') and seen['panel'] == drawn(KINDS, 'rings')
    assert await choices.all_inner_texts() == [k.capitalize() + ' ring' for k in KINDS]
    assert set(await page.evaluate(TONE, ['.bt-pic .bt-disc', 'fill'])) == {'void'}   # inside each ring, the page's own void
    await shot(page, 'bots-picture-rings-1440.png')
    await page.evaluate("window.DreamBots.act('style', {value: 'clouds'})")
    assert (await page.evaluate(SEEN))['head'] == drawn(['nova'], 'clouds')
    rings = await open_page(browser, '?style=rings&group=launch')
    seen = await rings.evaluate(SEEN)
    assert seen['rows'] == [drawn(r, 'rings') for r in LIST] and seen['head'] == drawn(['spark', 'dream', 'echo'], 'rings')
    assert seen['stream'] == drawn(['echo', 'dream'], 'rings')                  # who spoke in the group chat
    assert await rings.evaluate("() => (window.msgs = [...document.querySelector('.bt-stream').children]).length") > 0
    await rings.evaluate("window.DreamBots.act('style', {value: 'clouds'})")
    assert (await rings.evaluate(SEEN))['stream'] == drawn(['echo', 'dream'], 'clouds')
    assert await rings.evaluate("() => [...document.querySelector('.bt-stream').children].every((n, i) => n === window.msgs[i])")  # not redrawn
    assert page.trouble == [] and rings.trouble == []


async def redraw(page, selector):
    """Clicks `selector` from inside the page and reports, in that same moment, how many pictures were on screen, the
    visible ones not drawn, and the ones rebuilt. A rebuilt <img> loads again and stays blank until it has."""
    return await page.evaluate("""sel => {
        const shown = () => [...document.images].filter(i => i.offsetParent), before = shown();
        document.querySelector(sel).click();
        return {seen: before.length, blank: shown().filter(i => !(i.complete && i.naturalWidth > 0)).map(i => i.getAttribute('src')),
                rebuilt: before.filter(i => !i.isConnected).map(i => i.getAttribute('src'))};
    }""", selector)


async def test_a_redraw_never_blanks_or_rebuilds_a_picture(browser):
    group = await open_page(browser, '?group=launch')                # the list, the group's header and who spoke in it
    await wait_for_pictures(group)
    result = await redraw(group, '[data-key="side:search"]')
    assert result['seen'] >= 13 and result['blank'] == [] and result['rebuilt'] == []
    page = await open_page(browser, '?bot=writer&settings=home')      # a chat (with Scout's note in it) and its details
    await wait_for_pictures(page)
    result = await redraw(page, '[data-key="home:notify"]')
    assert result['seen'] > 0 and result['blank'] == [] and result['rebuilt'] == []
    await page.locator('[data-key="home:engine"]').click()
    await wait_for_pictures(page)                                     # the engine marks, drawn for the first time
    result = await redraw(page, '[data-key="engine:codex"]')
    assert result['seen'] > 0 and result['blank'] == [] and result['rebuilt'] == []
    rings = await open_page(browser, '?style=rings')                  # Scout's pulse and Inbox Helper's orbit, list and header
    assert await rings.evaluate("() => (window.running = document.getAnimations()).length") >= 3
    await rings.locator('[data-key="side:search"]').click()
    assert await rings.evaluate("() => window.running.every(a => a.playState === 'running')")   # a redraw restarts none
    assert group.trouble == [] and page.trouble == [] and rings.trouble == []


BROWN = r"""() => {
    const rgb = c => {let m = c.match(/^rgb\((\d+), (\d+), (\d+)\)$/); if(m) return m.slice(1).map(Number);
        m = c.match(/^color\(srgb ([\d.]+) ([\d.]+) ([\d.]+)\)$/); return m ? m.slice(1).map(x => x * 255) : null;};
    return [...document.querySelectorAll('#dream-bots *')].filter(n => n.getClientRects().length)
        .map(n => [n, rgb(getComputedStyle(n).backgroundColor)]).filter(([, c]) => c && c[0] - c[2] > 16 && Math.max(...c) < 160)
        .map(([n]) => n.className.baseVal ?? n.className);
}"""


async def test_your_messages_are_one_cool_grey_in_every_chat(browser):
    colors = set()
    for query in ('?bot=scout', '?bot=writer', '?group=launch'):
        page = await open_page(browser, query)
        colors.update(await page.locator('.bt-msg.you .bt-bubble').evaluate_all('ns => ns.map(n => getComputedStyle(n).backgroundColor)'))
        assert await page.evaluate(BROWN) == [], query                         # no brown anywhere on the page
        assert page.trouble == []
    assert colors == {'rgb(16, 16, 16)'}                    # --bt-haze-2 in every chat, whatever the bot's picture


async def test_answering_the_cards_updates_the_bot_and_its_file(browser):
    page = await open_page(browser)
    stream = page.locator('.bt-stream')
    await stream.get_by_role('button', name='Allow once').click()
    await stream.locator('.bt-activity').last.evaluate('n => n.open = true')
    await page.wait_for_function("!!document.querySelector('.bt-activity .bt-done')")
    assert await stream.locator('.bt-done', has_text='Allowed once').count() == 1
    assert (await focused_key(page)).startswith('card:')          # the next open question, not the page
    await page.keyboard.press('b')                                  # a letter answers the focused question
    assert await stream.locator('.bt-opt[aria-pressed=true]').inner_text() == 'B\nA separate "new this week" sheet'
    await stream.get_by_role('button', name='Apply').click()
    assert await stream.locator('.bt-done', has_text='Applied to BOT.md').count() == 1
    assert await stream.locator('.bt-done').all_inner_texts() == ['Applied to BOT.md', 'Answered', 'Allowed once']
    assert await page.evaluate(TONE, ['.bt-stream .bt-done', 'color']) == ['dim'] * 3   # over: no colour of its own
    assert await page.locator('.bt-side .bt-row').nth(0).locator('.bt-row-line').inner_text() == 'Working…'   # the allowed command runs on
    assert await page.get_by_role('button', name='Stop', exact=True).is_visible()
    await page.locator('.bt-who').click()
    await page.get_by_role('tab', name=re.compile('^Instructions')).click()
    text = await page.locator('.bt-panel textarea.bt-editor').input_value()
    assert '- Use files/list-template.xlsx for every list.\n- Say when a fact is a guess.\n- Skip chains with more than five locations.' in text
    await shot(page, 'bots-answered-1440.png')
    assert page.trouble == []


PROPOSED = '## How you work\n- Use files/list-template.xlsx for every list.\n- Say when a fact is a guess.\n- Skip chains with more than five locations.\n'


async def test_edit_first_opens_the_proposed_line_as_an_unsaved_draft(browser):
    page = await open_page(browser)
    panel, stream = page.locator('.bt-panel'), page.locator('.bt-stream')
    await stream.get_by_role('button', name='Edit first').click()
    editor = panel.get_by_label('BOT.md')
    assert PROPOSED in await editor.input_value()
    assert await editor.evaluate('n => n === document.activeElement')
    assert await panel.get_by_role('button', name='Save changes', exact=True).is_enabled()
    assert await panel.get_by_role('button', name='Discard changes', exact=True).is_visible()
    await shot(page, 'bots-edit-first-1440.png')
    await panel.get_by_role('button', name='Discard changes', exact=True).click()       # nothing was saved
    assert 'Skip chains' not in await editor.input_value()
    assert page.trouble == []


async def test_edit_first_and_apply_keep_what_is_already_in_the_editor(browser):
    for answer in ('Edit first', 'Apply'):
        page = await open_page(browser, '?settings=instructions')               # BOT.md open before the card is answered
        panel, stream = page.locator('.bt-panel'), page.locator('.bt-stream')
        editor = panel.get_by_label('BOT.md')
        await editor.fill(await editor.input_value() + '- Ask me before adding a chain.\n')
        await stream.get_by_role('button', name=answer).click()
        text = await editor.input_value()
        assert PROPOSED in text and text.endswith('- Ask me before adding a chain.\n'), answer
        await panel.get_by_role('button', name='Discard changes', exact=True).click()
        saved = await editor.input_value()
        assert (PROPOSED in saved) == (answer == 'Apply') and 'Ask me before' not in saved, answer
        assert page.trouble == []
    page = await open_page(browser, '?settings=instructions')                   # opened once, then closed
    await page.locator('.bt-panel').get_by_role('button', name='Close details').click()
    await page.locator('.bt-stream').get_by_role('button', name='Edit first').click()
    assert PROPOSED in await page.locator('.bt-panel').get_by_label('BOT.md').input_value()
    assert page.trouble == []


async def test_details_open_one_thing_at_a_time_and_keep_what_was_typed(browser):
    page = await open_page(browser, '?bot=writer')
    await page.locator('.bt-who').click()
    panel = page.locator('.bt-panel')
    assert await panel.locator('.bt-ident h3').inner_text() == 'Writer'
    await shot(page, 'bots-details-1440.png')
    await panel.get_by_role('tab', name=re.compile('^Memory')).click()
    assert await panel.get_by_role('switch', name='Can save memories').get_attribute('aria-checked') == 'false'
    assert 'Only you write here' in await panel.inner_text()
    await shot(page, 'bots-memory-off-1440.png')
    memory = panel.get_by_label('MEMORY.md')
    await memory.fill('- my password is hunter2')
    assert await panel.locator('.bt-help.warn').is_visible()
    await panel.get_by_role('button', name='Back').click()
    assert await focused_key(page) == 'home:memory'
    await panel.get_by_role('tab', name=re.compile('^Instructions')).click()
    editor = panel.get_by_label('BOT.md')
    await editor.fill('# Writer\n\nA draft I have not saved.')
    save = panel.get_by_role('button', name='Save changes', exact=True)
    assert await save.is_enabled()
    await panel.get_by_role('button', name='Back').click()
    await panel.get_by_role('button', name=re.compile('^Engine')).click()
    await panel.get_by_role('radio', name=re.compile('^Claude')).click()           # Writer is idle: switches at once
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Claude'
    await panel.get_by_role('button', name='Back').click()
    await panel.get_by_role('tab', name=re.compile('^Instructions')).click()
    assert await panel.get_by_label('BOT.md').input_value() == '# Writer\n\nA draft I have not saved.'
    await panel.get_by_role('button', name='Save changes', exact=True).click()
    assert await panel.get_by_role('button', name='Undo last save').is_visible()
    assert 'Saved just now' in await panel.inner_text()
    await page.keyboard.press('Escape')
    await page.keyboard.press('Escape')
    assert await panel.is_hidden() and await focused_key(page) == 'head:who'
    assert page.trouble == []


async def test_earlier_versions_say_when_each_was_saved(browser):
    page = await open_page(browser, '?settings=instructions')                  # Scout's BOT.md has two
    panel = page.locator('.bt-panel')
    versions, editor = panel.locator('.bt-versions li > span'), panel.get_by_label('BOT.md')
    scout = "window.DreamBotsSample.bots.find(b => b.id === 'scout')"
    saved = await editor.input_value()
    await panel.get_by_role('button', name='2 earlier versions', exact=True).click()
    assert await panel.locator('[data-key="ed:versions"]').get_attribute('aria-expanded') == 'true'   # it says that it is open
    await shot(page, 'bots-versions-1440.png')
    assert await versions.all_inner_texts() == ['Today, 9:20 AM', 'Yesterday, 4:02 PM']
    await panel.locator('.bt-versions li', has_text='Today, 9:20 AM').get_by_role('button', name='Restore').click()
    old = await page.evaluate(scout + '.versions.instructions[0].text')
    assert await editor.input_value() == old, page.trouble                     # in the editor as an unsaved draft
    assert await focused_key(page) == 'ed:instructions'
    assert await panel.locator('.bt-file-status').inner_text() == 'Loaded the version from Today, 9:20 AM. Save changes to keep it.'
    assert await page.evaluate(scout + '.instructions') == saved               # nothing is saved until you say so
    assert await panel.get_by_role('button', name='Save changes', exact=True).is_enabled()
    await editor.fill(old + '- Keep each list under ten rows.\n')
    await panel.get_by_role('button', name='Save changes', exact=True).click()
    assert await versions.all_inner_texts() == ['Earlier today', 'Today, 9:20 AM', 'Yesterday, 4:02 PM']
    assert await page.evaluate(scout + '.versions.instructions[0]') == {'at': 'Earlier today', 'text': saved}   # the text it replaced
    assert await panel.locator('.bt-file-status').inner_text() == 'Saved just now'
    assert page.trouble == []


async def test_skills_and_routines_open_in_their_own_editors(browser):
    page = await open_page(browser, '?settings=skills')
    panel = page.locator('.bt-panel')
    assert await panel.get_by_role('switch').count() == 2
    await shot(page, 'bots-skills-1440.png')
    await panel.get_by_role('button', name=re.compile('^Lead research')).click()
    assert (await panel.get_by_label('SKILL.md').input_value()).startswith('---\nname: Lead research')
    await shot(page, 'bots-skill-open-1440.png')
    await panel.get_by_role('button', name='Make wider').click()
    assert await page.locator('#dream-bots.is-wide').count() == 1
    await panel.get_by_role('button', name='Make narrower').click()
    await panel.get_by_role('button', name='Back').click()
    await panel.get_by_role('button', name='Back').click()
    await panel.get_by_role('button', name=re.compile('^Routines')).click()
    await shot(page, 'bots-routines-1440.png')
    await panel.get_by_role('button', name=re.compile('^Morning brief')).click()
    assert 'restaurants and cafés' in await panel.get_by_label('What it does each time').input_value()
    assert await panel.get_by_label('How often').input_value() == 'weekdays'
    assert await panel.get_by_label('Time', exact=True).input_value() == '07:30'
    await panel.get_by_label('Routine name').fill('Morning check')
    await panel.get_by_role('switch', name='Runs on schedule', exact=True).click()   # a redraw keeps the typed name
    assert await panel.get_by_label('Routine name').input_value() == 'Morning check'
    assert 'Recent runs' in await panel.inner_text()
    await shot(page, 'bots-routine-open-1440.png')
    assert page.trouble == []


async def test_switching_a_busy_bots_engine_asks_first(browser):
    page = await open_page(browser, '?settings=engine')
    panel = page.locator('.bt-panel')
    radios = panel.get_by_role('radio')
    assert [n.split('\n')[0] for n in await radios.all_inner_texts()] == ENGINES
    assert await radios.nth(4).get_attribute('aria-disabled') == 'true'      # Gemini, not signed in
    assert [n.split('\n')[1] for n in await radios.all_inner_texts()] == ['Ready'] * 4 + ['Not signed in'] * 2   # each a sentence
    await radios.nth(1).focus()
    await page.keyboard.press('ArrowDown')                                   # moves, does not switch
    assert await radios.nth(2).evaluate('n => n === document.activeElement')
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Claude'
    await page.keyboard.press('Enter')
    assert await panel.locator('.bt-confirm').is_visible()
    await panel.get_by_role('button', name='Keep Claude').click()
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Claude'
    await radios.nth(2).click()                                              # the same, with the mouse: no focus ring in the shot
    await shot(page, 'bots-engine-confirm-1440.png')
    await panel.get_by_role('button', name='Switch to Codex').click()
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Codex'
    stream = page.locator('.bt-stream')
    assert 'Switched to Codex' in await stream.inner_text()
    assert await stream.locator('.bt-done', has_text='Closed: switched engine').count() >= 1
    await page.locator('[data-key="row:bot:trends"]').click()   # the details stay open, on its home
    await panel.get_by_role('button', name=re.compile('^Permission')).click()
    await panel.get_by_role('radio', name='Runs commands without asking').click()
    assert 'run any command on this PC without asking' in await panel.inner_text()
    await shot(page, 'bots-grok-permission-1440.png')
    await panel.get_by_role('button', name='Keep current permission').click()
    assert await panel.get_by_role('radio', name='Read-only').get_attribute('aria-checked') == 'true'
    assert page.trouble == []


async def test_a_new_engine_starts_at_its_safest_permission(browser):
    page = await open_page(browser, '?settings=permission')                     # Scout: Claude, in the middle of work
    panel, stream = page.locator('.bt-panel'), page.locator('.bt-stream')
    level = panel.locator('[data-key="home:permission"] > span')
    await panel.get_by_role('radio', name='Runs commands without asking').click()
    await panel.get_by_role('button', name='Turn it on').click()   # every engine uses Dream's confirmation
    await panel.get_by_role('button', name='Back').click()
    assert await level.inner_text() == 'Runs without asking'                     # a row uses the short wording
    await panel.get_by_role('button', name=re.compile('^Engine')).click()
    await panel.get_by_role('radio', name=re.compile('^Grok')).click()
    await panel.get_by_role('button', name='Switch to Grok').click()
    assert await stream.locator('.bt-line').last.inner_text() == 'Switched to Grok. Asks before running commands.'
    await panel.get_by_role('button', name='Back').click()
    assert await level.inner_text() == 'Asks first'
    await panel.get_by_role('button', name=re.compile('^Permission')).click()
    assert await panel.get_by_role('radio', name='Asks before running commands').get_attribute('aria-checked') == 'true'
    await panel.get_by_role('radio', name='Runs commands without asking').click()
    assert await panel.locator('.bt-confirm').is_visible()                       # only through the warning
    assert await panel.get_by_role('radio', name='Asks before running commands').get_attribute('aria-checked') == 'true'
    writer = await open_page(browser, '?bot=writer&settings=engine')             # idle, so it switches at once
    panel, stream = writer.locator('.bt-panel'), writer.locator('.bt-stream')
    await panel.get_by_role('radio', name=re.compile('^Claude')).click()
    assert await stream.locator('.bt-line').last.inner_text() == 'Switched to Claude. Asks before running commands.'
    await panel.get_by_role('radio', name=re.compile('^Codex')).click()
    assert await stream.locator('.bt-line').last.inner_text() == "Switched to Codex. Asks before running commands."
    assert page.trouble == [] and writer.trouble == []


async def test_an_approval_shows_the_whole_command(browser):
    page = await open_page(browser)
    card = page.locator('.bt-card', has=page.get_by_role('button', name='Allow once'))
    assert await card.locator('p').first.inner_text() == 'Scout wants to run a command in work/.'
    assert await card.locator('.bt-cmd').text_content() == ('python3 merge.py springfield-restaurants.xlsx new-this-week.csv \\\n'
                                                           '  --sheet "Restaurants" \\\n  --dedupe name,address')
    assert await card.get_by_role('button', name=re.compile('line')).count() == 0           # three lines: nothing held back
    await page.evaluate("""() => {
        const add = (id, command) => window.DreamBotsSample.bots[0].messages.push({t: 'approval', tool: 'Run a command',
            folder: 'work/', command, actions: ['allow', 'deny'], state: 'pending', id, v: 0});
        add('lead', '\\nrm -rf old-lists');
        add('long', ['', '', 'echo one', 'two', 'three', 'four', 'five', 'six', 'seven', 'rm -rf old-lists'].join('\\n'));
        add('wide', 'curl -o list.csv https://example.com/' + 'a'.repeat(300));
        add('hidden', 'cp list.csv \\u202Etxt.exe\\u200B\\u2066 \\u0007\\u007F\\u000D\\tdone');
        add('smuggled', 'echo ok\\uFEFF\\u2060\\u00AD\\u0085 x\\u{E0041}\\u{E0042} y\\uFE0F\\u2028z');   // BOM, joiners, tags
        window.DreamBots.act('select', {kind: 'bot', id: 'scout'});
    }""")
    cmd = lambda key: page.locator(f'[data-mkey="{key}"] .bt-cmd')
    assert await cmd('lead').text_content() == '\nrm -rf old-lists'                # a leading line break hides nothing
    long = page.locator('[data-mkey="long"]')
    assert await cmd('long').text_content() == 'echo one\ntwo\nthree\nfour\nfive\nsix'   # six lines, from the first with text
    await long.evaluate('n => n.scrollIntoView({block: "start"})')
    await shot(page, 'bots-approval-long-1440.png')
    await long.get_by_role('button', name='Show 4 more lines').click()
    assert await cmd('long').text_content() == '\n\necho one\ntwo\nthree\nfour\nfive\nsix\nseven\nrm -rf old-lists'
    assert await long.get_by_role('button', name='Show fewer lines').get_attribute('aria-expanded') == 'true'
    assert await cmd('wide').evaluate('n => n.scrollWidth <= n.clientWidth')      # a long line wraps
    hidden = await cmd('hidden').text_content()
    assert hidden == 'cp list.csv ⟨U+202E⟩txt.exe⟨U+200B⟩⟨U+2066⟩ ⟨U+0007⟩⟨U+007F⟩⟨U+000D⟩\tdone'
    assert await cmd('smuggled').text_content() == ('echo ok⟨U+FEFF⟩⟨U+2060⟩⟨U+00AD⟩⟨U+0085⟩ x⟨U+E0041⟩⟨U+E0042⟩ y⟨U+FE0F⟩'
                                                   '⟨U+2028⟩z')                    # a tag character is one marker, not two halves
    assert page.trouble == []


async def test_new_bot_keeps_the_typed_instructions(browser):
    page = await open_page(browser)
    await page.get_by_role('button', name='New bot').click()
    panel = page.locator('.bt-panel')
    assert await panel.locator('h2').inner_text() == 'New bot'
    radios = panel.get_by_role('radio')
    assert await radios.all_inner_texts() == ENGINES
    await panel.get_by_label('Name').fill('Helper')
    await panel.get_by_label('Instructions').fill('# Helper\n\n## Your job\nSort my receipts.\n')
    await page.keyboard.press('Control+n')                                   # a second Ctrl+N keeps what was typed
    assert await panel.get_by_label('Name').input_value() == 'Helper'
    await radios.nth(1).focus()
    await page.keyboard.press('ArrowRight')                                  # here the arrows choose at once
    assert await radios.nth(2).get_attribute('aria-checked') == 'true'
    assert await radios.nth(2).evaluate('n => n === document.activeElement')
    await panel.locator('h2').click()                                        # the shot shows the choice, not the keyboard's ring
    await shot(page, 'bots-new-1440.png')
    await panel.get_by_role('button', name='Create').click()
    assert await page.locator('.bt-who b').inner_text() == 'Helper'
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Codex'
    editor = panel.get_by_label('BOT.md')
    assert await editor.input_value() == '# Helper\n\n## Your job\nSort my receipts.\n'
    assert await editor.evaluate('n => n === document.activeElement')
    await shot(page, 'bots-created-1440.png')
    assert page.trouble == []


async def test_a_message_sent_while_working_says_when_it_is_read(browser):
    page = await open_page(browser, '?bot=inbox')
    box = page.get_by_role('textbox', name='Message Inbox Helper')
    await box.fill('Put anything from the bank first.')
    await box.press('Enter')
    assert await page.locator('.bt-stream .bt-msg.you .bt-tag').last.inner_text() == 'Read at its next step'
    assert await page.locator('.bt-waiting').count() == 0
    await page.locator('[data-key="row:bot:scout"]').click()
    box = page.get_by_role('textbox', name='Message Scout')
    await box.fill('Also check the farmers market list.')
    await box.press('Enter')
    waiting = page.locator('.bt-waiting')
    assert (await waiting.inner_text()).startswith('Scout reads this when it finishes its current task.')
    in_view = """() => {const s = document.querySelector('.bt-stream').getBoundingClientRect(),
        m = [...document.querySelectorAll('.bt-stream .bt-msg')].at(-1).getBoundingClientRect(); return m.bottom <= s.bottom + 1;}"""
    assert await page.evaluate(in_view)                                       # its Queued line is not under the note
    await shot(page, 'bots-waiting-1440.png')
    await box.fill('And the bakery list.')
    await box.press('Enter')                                                  # joins the message already waiting
    queued = page.locator('.bt-stream .bt-msg', has=page.locator('.bt-tag', has_text='Queued'))
    assert await queued.count() == 1
    assert await queued.locator('.bt-bubble').inner_text() == 'Also check the farmers market list.\nAnd the bakery list.'
    assert (await waiting.inner_text()).startswith('Scout reads this when it finishes its current task.')
    await box.fill('Skip the chains.')
    await waiting.get_by_role('button', name='Edit').click()                   # back in the box, with what you were typing
    assert await box.input_value() == 'Also check the farmers market list.\nAnd the bakery list.\nSkip the chains.'
    assert await queued.count() == 0 and await focused_key(page) == 'foot:text'
    await box.press('Enter')
    await waiting.get_by_role('button', name='Cancel').click()
    assert await page.locator('.bt-waiting').count() == 0
    await box.fill('One more thing.')
    await box.press('Enter')
    await page.locator('.bt-waiting').get_by_role('button', name='Stop and send now').click()
    assert await page.locator('.bt-stream .bt-tag', has_text='Queued').count() == 0
    assert await page.locator('[data-key="row:bot:scout"]').locator('.bt-row-line').inner_text() == 'Working…'
    assert page.trouble == []


async def test_an_unknown_sender_is_never_shown_as_you(browser):
    page = await open_page(browser, '?group=launch')
    await shot(page, 'bots-group-1440.png')                                       # the group chat as it is, for the look
    await page.evaluate("""() => {
        const g = window.DreamBotsSample.groups[0];
        g.members.push('gone');
        g.messages.push({t: 'msg', who: 'ghost', at: 'Now', text: 'Hello from nowhere', id: 'x1', v: 0});
        window.DreamBots.act('select', {kind: 'group', id: 'launch'});
    }""")
    last = page.locator('.bt-stream .bt-msg').last
    assert await last.locator('.bt-by b').inner_text() == 'Unknown sender'
    assert 'you' not in (await last.get_attribute('class')).split()
    assert await page.locator('.bt-who .bt-eng').inner_text() == '3 bots'          # 'gone' is not counted
    assert await page.locator('[data-key="row:group:launch"] .bt-row-line').inner_text() == 'Unknown sender: Hello from nowhere'
    await shot(page, 'bots-group-unknown-sender-1440.png')                        # a message from no bot it knows, injected
    assert page.trouble == []


async def test_a_stopped_routine_offers_run_now(browser):
    page = await open_page(browser, '?bot=ledger')
    card = page.locator('.bt-card.failed')
    assert 'no local model was loaded' in await card.inner_text()
    dim = "p => [getComputedStyle(p).filter, getComputedStyle(p.firstElementChild).filter]"
    assert await page.locator('[data-key="row:bot:ledger"] .bt-pic').evaluate(dim) == ['none', 'saturate(0.35) brightness(0.8)']   # its red dot stays bright
    await shot(page, 'bots-stopped-1440.png')
    await card.get_by_role('button', name='Run now').click()
    assert await page.locator('.bt-stream .bt-done', has_text='Started again').count() == 1
    assert page.trouble == []


async def test_the_details_panel_can_be_made_wider(browser):
    page = await open_page(browser, '?settings=instructions')
    grip = page.get_by_role('separator', name='Resize details')
    before = int(await grip.get_attribute('aria-valuenow'))
    await grip.focus()
    for _ in range(3):
        await page.keyboard.press('ArrowLeft')
    assert int(await grip.get_attribute('aria-valuenow')) == before + 96
    box = await page.locator('.bt-panel').bounding_box()
    assert abs(box['width'] - (before + 96)) <= 2
    await shot(page, 'bots-instructions-wider-1440.png')
    assert page.trouble == []


async def no_overflow(page, width):
    assert await page.evaluate('document.documentElement.scrollWidth') <= width
    wide = await page.evaluate("""() => [...document.querySelectorAll('.bt-head,.bt-compose,.bt-stream,.bt-panel-body,.bt-side .bt-scroll,.bt-dialog-body')]
        .filter(n => n.offsetParent && n.scrollWidth > n.clientWidth + 1).map(n => n.className)""")
    assert wide == []
    outside = await page.evaluate(f"""() => [...document.querySelectorAll('#dream-bots button')].filter(b => b.offsetParent)
        .map(b => [b.getAttribute('aria-label') || b.textContent.trim(), b.getBoundingClientRect()])
        .filter(([, r]) => r.width && (r.left < -1 || r.right > {width} + 1)).map(([n]) => n)""")
    assert outside == []


@pytest.mark.parametrize('query,name', [('?pane=list', 'list'), ('', 'chat'), ('?settings=home', 'details'), ('?new=1', 'new'),
                                        ('?empty=1', 'empty')])
async def test_a_phone_width_has_no_sideways_scroll(browser, query, name):
    page = await open_page(browser, query, size=(390, 844))
    await no_overflow(page, 390)
    if name == 'chat':
        assert await page.locator('.bt-back').is_visible() and await page.locator('.bt-side').is_hidden()
    if name == 'empty':
        assert await page.get_by_role('heading', name='Make your first bot').is_visible()
    await shot(page, f'bots-{name}-390.png')
    assert page.trouble == []


async def test_a_narrow_desktop_lays_details_over_the_conversation(browser):
    page = await open_page(browser, '?settings=home', size=(1024, 768))
    box = await page.locator('.bt-panel').bounding_box()
    assert box and box['x'] + box['width'] <= 1024 and box['width'] <= 400 + 1
    assert await page.locator('.bt-panel').evaluate('n => getComputedStyle(n).position') == 'absolute'   # over the chat, not a third column
    who = await page.locator('.bt-who').bounding_box()
    assert who['x'] >= 296 and who['x'] + who['width'] <= box['x']              # the name pill stays clear of the details
    assert await page.locator('.bt-who b').inner_text() == 'Scout'
    await no_overflow(page, 1024)
    await shot(page, 'bots-details-1024.png')
    empty = await open_page(browser, '?empty=1')
    await shot(empty, 'bots-empty-1440.png')
    assert page.trouble == [] and empty.trouble == []


# Settings: one dialog for what every bot shares (General, Models, Apps), opened from the bottom of the bot list.
async def test_settings_and_connect_apps_open_from_the_sidebar(browser):
    page = await open_page(browser)
    side, dialog = page.locator('.bt-side'), page.get_by_role('dialog', name='Settings')
    current = dialog.locator('nav [aria-current=true]')
    assert await dialog.count() == 0
    await side.get_by_role('button', name='Settings', exact=True).click()
    assert await dialog.get_attribute('aria-modal') == 'true' and await current.inner_text() == 'General'
    assert await dialog.get_by_role('heading', level=3).inner_text() == 'General'
    assert await dialog.get_by_role('heading', level=4).all_inner_texts() == ['Local account', 'Appearance', 'Conversation', 'Action confirmations', 'Bot pictures']
    assert await dialog.locator('.bt-dialog-body').locator('button, input, select').count() == 13  # Appearance (with Reduce motion), conversation, confirmations, and bot pictures
    assert await dialog.get_by_role('radio', name='Clouds').get_attribute('aria-checked') == 'true'  # the default
    await shot(page, 'bots-settings-general-1440.png')
    await dialog.get_by_role('button', name='Close settings').click()
    assert await dialog.count() == 0
    await side.get_by_role('button', name='Connect apps', exact=True).click()
    assert await current.inner_text() == 'Apps'
    assert await dialog.get_by_role('heading', level=4).all_inner_texts() == ['Apps and MCP servers', 'Plugins', 'Skills']
    await shot(page, 'bots-settings-apps-1440.png')
    assert page.trouble == []


# Which style each Bot pictures choice shows: its own, whatever the page uses.
SAMPLES = """() => [...document.querySelectorAll('[role=dialog] .bt-styles [role=radio]')]
    .map(r => [...r.querySelectorAll('.bt-pic')].map(p => p.querySelector('img') ? 'cloud' : 'ring'))"""


async def test_bot_pictures_change_every_picture_and_are_remembered(browser):
    page = await open_page(browser, '?group=launch&settings=home')            # the list, a group chat and its details
    dialog = page.get_by_role('dialog', name='Settings')
    group = ['spark', 'dream', 'echo']

    def everywhere(style):
        return {'rows': [drawn(r, style) for r in LIST], 'head': drawn(group, style), 'stream': drawn(['echo', 'dream'], style),
                'panel': drawn(group * 2, style)}                                # the group's picture, then its members
    assert await page.evaluate(SEEN) == everywhere('clouds')
    await page.locator('.bt-side').get_by_role('button', name='Settings', exact=True).click()
    assert await page.evaluate(SAMPLES) == [['cloud'] * 3, ['ring'] * 3]
    await dialog.get_by_role('radio', name='Rings').click()
    assert await page.evaluate(SEEN) == everywhere('rings')                        # every picture at once
    assert await page.evaluate(SAMPLES) == [['cloud'] * 3, ['ring'] * 3]           # the choices keep their own style
    assert await dialog.get_by_role('radio', name='Rings').get_attribute('aria-checked') == 'true'
    await dialog.get_by_role('radio', name='Clouds').click()
    assert await page.evaluate(SEEN) == everywhere('clouds')
    await dialog.get_by_role('radio', name='Rings').click()
    assert await page.evaluate("localStorage.getItem('dream-bots-pictures')") == 'rings'
    await page.keyboard.press('Escape')
    panel = page.locator('.bt-panel')
    await page.locator('[data-key="row:bot:writer"]').click()             # a bot's details and its Picture view
    assert (await page.evaluate(SEEN))['panel'] == drawn(['dream'], 'rings')
    await panel.get_by_role('button', name='Change companion picture', exact=True).click()
    assert (await page.evaluate(SEEN))['panel'] == drawn(KINDS, 'rings')
    await page.get_by_role('button', name='New bot').click()                     # a new bot is drawn the same way
    await panel.get_by_label('Name').fill('Helper')
    await panel.get_by_role('button', name='Create').click()
    assert (await page.evaluate(SEEN))['rows'][0][0].startswith('ring:')
    await page.reload()
    await page.wait_for_selector('.bt-side', state='attached')
    assert await page.evaluate(SEEN) == everywhere('rings')                        # remembered in this browser
    await page.locator('[data-key="row:bot:scout"]').click()
    await shot(page, 'bots-rings-chat-1440.png')
    await page.locator('.bt-side').get_by_role('button', name='Settings', exact=True).click()
    assert await dialog.get_by_role('radio', name='Rings').get_attribute('aria-checked') == 'true'
    assert page.trouble == []


NO_STORAGE = """Object.defineProperty(window, 'localStorage', {configurable: true,
    get(){ throw new DOMException('Storage is blocked', 'SecurityError'); }});"""


async def test_bot_pictures_work_when_storage_is_blocked(browser):
    page = await open_page(browser, '?prefs=general', init=NO_STORAGE)
    assert await page.evaluate("() => { try { localStorage; return 'open'; } catch { return 'blocked'; } }") == 'blocked'
    await page.get_by_role('dialog', name='Settings').get_by_role('radio', name='Rings').click()
    assert (await page.evaluate(SEEN))['rows'] == [drawn(r, 'rings') for r in LIST]
    await page.reload()
    await page.wait_for_selector('.bt-side', state='attached')
    assert (await page.evaluate(SEEN))['rows'] == [drawn(r, 'clouds') for r in LIST]   # nothing kept, nothing broken
    assert page.trouble == []


async def test_each_engine_has_a_default_model_and_thinking(browser):
    page = await open_page(browser, '?prefs=models')
    dialog = page.get_by_role('dialog', name='Settings')

    def pick(name):
        return dialog.get_by_role('combobox', name=name, exact=True)

    async def texts(name):
        return await pick(name).locator('option').all_inner_texts()
    assert await texts('Claude model') == ['Provider default', 'Opus 5.5', 'Fable 5.2', 'Fable 5.1', 'Sonnet 5.5', 'Haiku 5.5', 'Haiku 4.5']
    assert await texts('Claude thinking') == ['Provider default', 'Low', 'Medium', 'High', 'Extra high', 'Max']
    assert await pick('Claude thinking').input_value() == 'high'
    assert await texts('Grok thinking') == ['Provider default', 'Low', 'Medium', 'High', 'Extra high']     # Grok's models stop at Extra high
    local = dialog.locator('.bt-mrow', has_text='Local')
    assert await local.locator('select, img').count() == 0                          # no selects and no mark
    assert 'Uses the model loaded in Dream' in await local.inner_text()
    assert 'Signed in' in await dialog.locator('.bt-mrow', has_text='Codex').inner_text()
    gemini = dialog.locator('.bt-mrow', has_text='Gemini')
    assert await pick('Gemini model').is_disabled() and await pick('Gemini thinking').is_disabled()
    assert await texts('Gemini model') == ['Provider default', 'Gemini-3.8-Flash', 'Gemini-3.1 Pro']   # the thinking level is the select beside it
    assert "Not signed in. Sign in to Antigravity in Dream's terminal, then reopen Settings." in await gemini.inner_text()
    await shot(page, 'bots-settings-models-1440.png')
    # Choosing another model returns thinking to the provider's default: a level chosen for one model is not carried to
    # the next (it was kept, or lowered to the nearest the new model takes).
    await page.evaluate("""() => {window.DreamBotsSample.MODELS.codex.choices.push(['gpt-test-mini', 'GPT test mini', ['low', 'medium', 'high']]);
        window.DreamBots.act('prefs-page', {view: 'models'});}""")
    await pick('Codex thinking').select_option('max')
    await pick('Codex model').select_option(label='GPT-5.6-Luna')
    assert await pick('Codex thinking').input_value() == ''                        # Luna takes Max too, but nothing is assumed
    await pick('Codex thinking').select_option('max')
    assert await pick('Codex thinking').input_value() == 'max'                     # a level the model takes is kept once chosen
    await pick('Codex model').focus()                                            # as when the owner changes it from the keyboard
    await pick('Codex model').select_option(label='GPT test mini')
    assert await texts('Codex thinking') == ['Provider default', 'Low', 'Medium', 'High']     # only the levels this model takes
    assert await pick('Codex thinking').input_value() == ''
    assert await focused_key(page) == 'prefs:model:codex'                         # a redraw keeps the keyboard in place
    assert page.trouble == []


async def test_apps_connect_add_a_server_and_review_a_plugin(browser):
    page = await open_page(browser, '?prefs=apps')
    dialog = page.get_by_role('dialog', name='Settings')
    await dialog.get_by_role('button', name='Connect Gmail').click()
    gmail = dialog.get_by_role('switch', name='Gmail')
    assert await gmail.get_attribute('aria-checked') == 'true' and await focused_key(page) == 'prefs:server:gmail'
    await gmail.click()
    assert await gmail.get_attribute('aria-checked') == 'false'                    # still connected, switched off
    assert await dialog.get_by_role('button', name='Connect Google Calendar').is_visible()
    await dialog.get_by_role('button', name='Add an MCP server').click()
    assert await focused_key(page) == 'prefs:add:name'
    form, body = await dialog.locator('form').bounding_box(), await dialog.locator('.bt-dialog-body').bounding_box()
    assert body['y'] <= form['y'] and form['y'] + form['height'] <= body['y'] + body['height']   # the whole form, scrolled into view
    add = dialog.get_by_role('button', name='Add server')
    assert await add.is_disabled()
    await dialog.get_by_label('Name', exact=True).fill('Weather')
    await dialog.get_by_label('Command or URL').fill('npx weather-server')
    assert await add.is_enabled()
    await shot(page, 'bots-settings-add-server-1440.png')
    await add.click()
    assert await dialog.get_by_role('switch', name='Weather').get_attribute('aria-checked') == 'true'
    assert await dialog.locator('li', has_text='Weather').inner_text() == 'Weather\nnpx weather-server'
    added = await page.evaluate("window.DreamBotsSample.APPS.servers.at(-1).id")
    assert added.startswith('weather-') and await focused_key(page) == 'prefs:server:' + added   # the form closed
    assert await dialog.locator('form').count() == 0
    await dialog.get_by_role('button', name='Add an MCP server').click()
    await dialog.get_by_role('button', name='Cancel').click()
    assert await dialog.locator('form').count() == 0 and await focused_key(page) == 'prefs:add'
    notes, capture = dialog.locator('li', has_text='Daily notes'), dialog.locator('li', has_text='Window capture')
    assert 'Reviewed' in await notes.inner_text()
    assert await dialog.get_by_role('switch', name='Daily notes').get_attribute('aria-checked') == 'true'
    assert 'Needs your review before it can run' in await capture.inner_text() and await capture.get_by_role('switch').count() == 0
    await dialog.get_by_role('button', name='Review Window capture').click()
    assert ("Dream shows the plugin's exact source for you to approve. Any change to the source asks again."
            in await capture.inner_text())
    await dialog.locator('.bt-dialog-body').evaluate('n => n.scrollTop = n.scrollHeight')       # plugins and skills, at the end
    await shot(page, 'bots-settings-plugins-1440.png')
    skills = await dialog.locator('.bt-dialog-body').inner_text()
    assert "23 skills in Dream's library." in skills and "Add from Dream's skills" in skills
    assert page.trouble == []


async def test_a_bots_apps_follow_its_checkboxes(browser):
    page = await open_page(browser, '?settings=home')                            # Scout may use Browser and Files
    panel = page.locator('.bt-panel')
    row = panel.locator('[data-key="home:apps"] > span')
    assert await row.inner_text() == '2 allowed apps'                            # the row counts them; their names are one click in
    await panel.get_by_role('button', name=re.compile('^Apps')).click()
    boxes = "ns => ns.map(n => [n.closest('label').querySelector('b').textContent, n.checked, n.disabled])"
    assert await panel.locator('input[type=checkbox]').evaluate_all(boxes) == [
        ['Browser', True, False], ['Files', True, False], ['GitHub', False, False], ['Gmail', False, True], ['Google Calendar', False, True]]
    assert await panel.locator('label', has_text='Gmail').inner_text() == 'Gmail\nConnect and enable it in Settings first.'
    await shot(page, 'bots-bot-apps-1440.png')
    await panel.get_by_role('checkbox', name=re.compile('^GitHub')).check()
    await panel.get_by_role('checkbox', name=re.compile('^Browser')).uncheck()
    await panel.get_by_role('button', name='Back').click()
    assert await row.inner_text() == '2 allowed apps'
    await panel.get_by_role('button', name=re.compile('^Apps')).click()
    for name in ('^Files', '^GitHub'):
        await panel.get_by_role('checkbox', name=re.compile(name)).uncheck()
    await panel.get_by_role('button', name='Back').click()
    assert await row.inner_text() == '0 allowed apps'
    await panel.get_by_role('button', name=re.compile('^Apps')).click()
    await panel.get_by_role('button', name='Connect apps').click()               # Settings on Apps
    dialog = page.get_by_role('dialog', name='Settings')
    assert await dialog.locator('nav [aria-current=true]').inner_text() == 'Apps'
    await dialog.get_by_role('button', name='Connect Gmail').click()
    await page.keyboard.press('Escape')
    assert await dialog.count() == 0 and await focused_key(page) == 'apps:connect'
    assert await panel.get_by_role('checkbox', name=re.compile('^Gmail')).is_enabled()
    assert page.trouble == []


# Each row of a bot's Apps: its name, the color token of the name and of the line under it, and the name's size.
APP_TONES = """() => {
    const probe = document.getElementById('dream-bots').appendChild(document.createElement('i')), tone = {};
    for(const t of ['text', 'dim', 'faint']){probe.style.color = `var(--bt-${t})`; tone[getComputedStyle(probe).color] = t;}
    probe.remove();
    const of = n => tone[getComputedStyle(n).color] || getComputedStyle(n).color;
    return [...document.querySelectorAll('.bt-panel label.bt-drow')].map(r => {const b = r.querySelector('b');
        return [b.textContent, of(b), of(r.querySelector('.bt-grow span')), getComputedStyle(b).fontSize];});
}"""
CLIPPED = """() => [...document.querySelectorAll('.bt-panel label.bt-drow *')].filter(n => n.scrollWidth > n.clientWidth + 1)
    .map(n => n.textContent)"""


async def test_a_bots_apps_read_like_a_list_and_fit_the_narrowest_panel(browser):
    page = await open_page(browser, '?settings=apps')
    panel, dialog = page.locator('.bt-panel'), page.get_by_role('dialog', name='Settings')
    await panel.get_by_role('button', name='Connect apps').click()               # add a server whose URL is one long word
    await dialog.get_by_role('button', name='Add an MCP server').click()
    await dialog.get_by_label('Name', exact=True).fill('Forecast')
    await dialog.get_by_label('Command or URL').fill('https://forecast.weatherservices.examplecompany.com/mcp')
    await dialog.get_by_role('button', name='Add server').click()
    await page.keyboard.press('Escape')
    grip = panel.get_by_role('separator', name='Resize details')
    await grip.focus()
    await page.keyboard.press('Home')                                             # the narrowest the details go
    assert await grip.get_attribute('aria-valuenow') == '320'
    await grip.blur()                                                             # the shot shows the rows, not the grip's focus ring
    await shot(page, 'bots-bot-apps-narrow-1440.png')
    assert await page.evaluate(APP_TONES) == [                                    # names as in Settings; the name of what cannot be used is faint
        ['Browser', 'text', 'faint', '14px'], ['Files', 'text', 'faint', '14px'], ['GitHub', 'text', 'faint', '14px'],
        ['Gmail', 'faint', 'faint', '14px'], ['Google Calendar', 'faint', 'faint', '14px'], ['Forecast', 'text', 'faint', '14px']]
    assert await page.evaluate(CLIPPED) == []                                     # every line shows whole; the long URL wraps
    await no_overflow(page, 1440)
    assert page.trouble == []


async def test_a_bot_can_pick_its_own_model_until_its_engine_changes(browser):
    page = await open_page(browser, '?bot=writer&settings=engine')                # Writer: Codex, idle
    panel = page.locator('.bt-panel')
    model, thinking = panel.get_by_role('combobox', name='Model'), panel.get_by_role('combobox', name='Thinking')
    chosen = 's => s.selectedOptions[0].text'
    assert await model.evaluate(chosen) == 'Use the default (GPT-6.1-Sol, Medium)'
    assert await thinking.count() == 0
    await model.select_option(label='GPT-5.6-Luna')
    assert await thinking.input_value() == ''                                     # the provider's default until a level is chosen (no level is assumed)
    await thinking.select_option('high')
    await shot(page, 'bots-engine-model-1440.png')
    await panel.get_by_role('button', name='Back').click()
    engine_row = panel.locator('[data-key="home:engine"] > span')
    assert await engine_row.inner_text() == 'Codex, GPT-5.6-Luna'
    await panel.get_by_role('button', name=re.compile('^Engine')).click()
    await panel.get_by_role('radio', name=re.compile('^Claude')).click()           # idle: switches at once
    assert await model.evaluate(chosen) == 'Use the default (Opus 5.5, High)' and await thinking.count() == 0
    await panel.get_by_role('button', name='Back').click()
    assert await engine_row.inner_text() == 'Claude, Opus 5.5'
    await page.evaluate("window.DreamBots.act('prefs', {view: 'models'})")         # the default comes from Settings
    await page.get_by_role('dialog', name='Settings').get_by_role('combobox', name='Claude model').select_option(label='Sonnet 5.5')
    await page.keyboard.press('Escape')
    assert await engine_row.inner_text() == 'Claude, Sonnet 5.5'
    assert page.trouble == []


async def test_the_settings_dialog_keeps_the_keyboard_inside(browser):
    page = await open_page(browser)
    dialog = page.get_by_role('dialog', name='Settings')
    for opener, first in (('side:settings', 'prefs:nav:general'), ('side:apps', 'prefs:nav:apps')):
        await page.locator(f'[data-key="{opener}"]').focus()
        await page.keyboard.press('Enter')
        assert await focused_key(page) == first                                   # focus moves in
        assert await page.locator('.bt-side').evaluate('n => n.inert')            # the page behind can't be reached
        await page.keyboard.press('Escape')
        assert await dialog.count() == 0 and await focused_key(page) == opener    # and comes back to its opener
    await page.locator('[data-key="side:settings"]').focus()
    await page.keyboard.press('Enter')
    keys = []
    for _ in range(15):                                                           # one more stop since Reduce motion
        await page.keyboard.press('Tab')
        keys.append(await focused_key(page))
    assert keys == ['prefs:nav:models', 'prefs:nav:apps', 'prefs:nav:usage', 'prefs:theme:dark', 'prefs:accent:gold', 'prefs:motion', 'prefs:stream_replies', 'prefs:show_tool_activity', 'prefs:ask_before_external_email', 'prefs:ask_before_purchases', 'prefs:flag_unexpected_actions', 'prefs:style:clouds', 'prefs:close', 'prefs:nav:general', 'prefs:nav:models']
    for want in ('prefs:nav:general', 'prefs:close', 'prefs:style:clouds'):
        await page.keyboard.press('Shift+Tab')
        assert await focused_key(page) == want                                    # round and round, both ways
    ctrl_n = """() => {const e = new KeyboardEvent('keydown', {key: 'n', ctrlKey: true, bubbles: true, cancelable: true});
        document.activeElement.dispatchEvent(e); return [e.defaultPrevented, window.DreamBots.state.panel];}"""
    assert await page.evaluate(ctrl_n) == [True, None]                            # the page's Ctrl+N waits, and no browser window opens
    await page.locator('[data-key="prefs:nav:apps"]').focus()
    await page.keyboard.press('Enter')                                            # Apps
    assert await focused_key(page) == 'prefs:nav:apps'
    await page.keyboard.press('Tab')
    assert await focused_key(page) == 'prefs:nav:usage'
    await page.keyboard.press('Tab')
    assert await focused_key(page) == 'prefs:server:browser'
    await page.locator('[data-key="prefs:close"]').click()
    assert await dialog.count() == 0 and await focused_key(page) == 'side:settings'
    assert page.trouble == []


async def test_settings_fit_a_phone(browser):
    page = await open_page(browser, '?pane=list&prefs=models', size=(390, 844))
    dialog = page.get_by_role('dialog', name='Settings')
    tabs = await dialog.locator('nav button').evaluate_all('ns => ns.map(n => n.getBoundingClientRect().toJSON())')
    body = await dialog.locator('.bt-dialog-body').bounding_box()
    assert len(tabs) == 4 and len({round(t['top']) for t in tabs}) == 1 and all(t['bottom'] <= body['y'] for t in tabs)  # one row, above
    await no_overflow(page, 390)
    await shot(page, 'bots-settings-390.png')
    await dialog.get_by_role('button', name='Apps', exact=True).click()
    await dialog.get_by_role('button', name='Add an MCP server').click()
    await no_overflow(page, 390)
    await shot(page, 'bots-settings-apps-390.png')
    await dialog.get_by_role('button', name='General', exact=True).click()
    await no_overflow(page, 390)
    covered = await dialog.get_by_role('radio', name='Clouds').evaluate("""r => {const c = r.querySelector(':scope > svg').getBoundingClientRect();
        return [...r.querySelectorAll('.bt-pic')].some(p => {const b = p.getBoundingClientRect();
            return b.left < c.right && c.left < b.right && b.top < c.bottom && c.top < b.bottom;});}""")
    assert not covered                                                            # the check mark covers no picture
    await shot(page, 'bots-settings-general-390.png')
    assert page.trouble == []


async def test_settings_fit_a_narrow_desktop(browser):
    page = await open_page(browser, '?prefs=models', size=(1024, 768))
    dialog = page.get_by_role('dialog', name='Settings')
    box = await dialog.bounding_box()
    assert box['x'] >= 0 and box['y'] >= 0 and box['x'] + box['width'] <= 1024 and box['y'] + box['height'] <= 768
    await no_overflow(page, 1024)
    await shot(page, 'bots-settings-1024.png')
    for view in ('Apps', 'General'):
        await dialog.get_by_role('button', name=view, exact=True).click()
        await no_overflow(page, 1024)
    assert page.trouble == []

# Which pictures float, and how: the art of each moving picture.
FLOATING = """() => [...document.querySelectorAll('.bt-pic > :first-child')].filter(a => getComputedStyle(a).animationName === 'bt-float')
    .map(a => [a.parentNode.dataset.kind, a.parentNode.classList.contains('working'), getComputedStyle(a).animationDuration,
               getComputedStyle(a).animationTimingFunction])"""


async def test_a_working_cloud_floats_gently(browser):
    page = await open_page(browser, '?bot=inbox')                                 # Inbox Helper is working: its row and header
    assert await page.evaluate(FLOATING) == [['wisp', True, '3s', 'ease-in-out']] * 2
    frames = await page.evaluate("""() => document.getAnimations().find(a => a.animationName === 'bt-float')
        .effect.getKeyframes().map(k => k.transform)""")
    assert 'translateY(-2px)' in frames                                           # 2 px up, then back down
    await page.emulate_media(reduced_motion='reduce')
    assert await page.evaluate(FLOATING) == []
    assert await page.locator('.bt-who > svg').evaluate('s => getComputedStyle(s).transitionDuration') == '0s'   # the chevron turns at once
    rings = await open_page(browser, '?bot=inbox&style=rings')
    assert await rings.evaluate(FLOATING) == []                                   # rings keep their turning arc
    arc = rings.locator('[data-key="row:bot:inbox"] .bt-arc')
    assert await arc.evaluate('n => getComputedStyle(n).animationName') == 'bt-orbit'
    assert page.trouble == [] and rings.trouble == []


# Round 3: the round-2 look and code findings (P2 and P3).

# The colour token each matching element shows for a CSS property, resolved through a probe inside #dream-bots.
TONE = """([sel, prop]) => {
    const probe = document.getElementById('dream-bots').appendChild(document.createElement('i')), tone = {};
    for(const t of ['text', 'dim', 'faint', 'corona', 'nebula', 'fail', 'haze', 'haze-2', 'select', 'void', 'dusk', 'line', 'line-strong']){
        probe.style.color = `var(--bt-${t})`; const c = getComputedStyle(probe).color; if(!(c in tone)) tone[c] = t;}
    probe.remove();
    return [...document.querySelectorAll(sel)].map(n => {const c = getComputedStyle(n)[prop]; return tone[c] || c;});
}"""
CARD_HEADS = "ns => ns.map(n => n.querySelector('.bt-card-head').textContent)"


async def test_each_card_is_headed_by_what_it_is_about(browser):
    page = await open_page(browser)                                               # Scout: a change, a question and a command
    stream = page.locator('.bt-stream')
    cards = stream.locator('.bt-card[role=group]')
    assert await cards.evaluate_all(CARD_HEADS) == ['Change to BOT.md', 'Question', 'Run a command?']
    assert await cards.evaluate_all("ns => ns.map(n => n.getAttribute('aria-label'))") == ['Change to BOT.md', 'Question from Scout', 'Run a command?']
    assert await page.evaluate(TONE, ['.bt-stream .bt-card-head', 'color']) == ['dim'] * 3   # the gold edge and the list say it needs you
    quote = stream.locator('.bt-quote')
    assert await quote.text_content() == '- Skip chains with more than five locations.'      # exactly what Apply writes
    assert await quote.evaluate('n => getComputedStyle(n).borderLeftStyle') == 'none'       # no gold rule down its side
    radii = await page.evaluate("""() => ['.bt-card', '.bt-opt', '.bt-opt .bt-key', '.bt-card .bt-cmd', '.bt-quote']
        .map(s => getComputedStyle(document.querySelector('.bt-stream ' + s)).borderTopLeftRadius)""")
    assert radii == ['14px', '0px', '0px', '0px', '0px']                            # inside a card: its radius minus its padding
    await cards.first.evaluate("""n => {const s = n.closest('.bt-stream');
        s.scrollTop += n.getBoundingClientRect().top - s.getBoundingClientRect().top - 16;}""")
    await shot(page, 'bots-proposal-1440.png')                                     # the change, whole, just under the header
    await cards.first.get_by_text('Show the change').click()
    assert await page.evaluate(TONE, ['.bt-stream .bt-diff span', 'color']) == ['dim', 'dim', 'text']   # the added line stands out
    assert page.trouble == []


async def test_answering_a_card_changes_it_in_place(browser):
    page = await open_page(browser)
    stream = page.locator('.bt-stream')
    assert await page.evaluate("() => (window.cards = [...document.querySelectorAll('.bt-stream .bt-card[role=group]')]).length") == 3
    await stream.get_by_role('button', name='Deny').click()
    await stream.get_by_role('button', name='Discard').click()
    await stream.get_by_role('button', name='Skip them').click()
    assert await page.evaluate("() => window.cards.every(n => n.isConnected)")      # so the log never reads a whole card out again
    assert await stream.locator('.bt-card[role=group]').evaluate_all(CARD_HEADS) == ['Change to BOT.md', 'Question', 'Run a command?']
    assert await stream.locator('.bt-card .bt-done').all_inner_texts() == ['Discarded', 'Answered', 'Denied']
    assert await stream.locator('.bt-card .bt-actions').count() == 0
    assert page.trouble == []


async def test_the_list_shows_the_most_urgent_request_and_allow_once_resumes_work(browser):
    page = await open_page(browser)
    line, stream = page.locator('[data-key="row:bot:scout"] .bt-row-line'), page.locator('.bt-stream')
    assert await line.inner_text() == 'Needs you: run a command'
    await stream.get_by_role('button', name='Allow once').click()
    assert await line.inner_text() == 'Needs you: a question'
    await page.keyboard.press('a')                                                # focus moved on to the question
    assert await line.inner_text() == 'Needs you: a change to its instructions'
    await stream.get_by_role('button', name='Discard').click()
    assert await line.inner_text() == 'Working…'                                  # the command it was allowed runs on
    assert await page.get_by_role('button', name='Stop', exact=True).is_visible()
    assert page.trouble == []


async def test_letter_keys_ignore_ctrl_alt_and_meta(browser):
    page = await open_page(browser)
    picked = page.locator('.bt-stream .bt-opt[aria-pressed=true]')
    await page.locator('.bt-stream .bt-opt').first.focus()
    for key in ('Control+a', 'Control+c', 'Alt+b', 'Meta+c'):
        await page.keyboard.press(key)
    assert await picked.count() == 0                                              # copying is not answering
    composing = """() => {const e = new KeyboardEvent('keydown', {key: 'b', isComposing: true, bubbles: true, cancelable: true});
        document.activeElement.dispatchEvent(e); return e.defaultPrevented;}"""
    assert await page.evaluate(composing) is False and await picked.count() == 0  # nor is a key an input method is still composing
    await page.keyboard.press('c')
    assert await picked.inner_text() == 'C\nSkip them'
    assert page.trouble == []


# Changes the runner may send with no text, given before bots.js reads them: a line that is a list (as text it would hide
# a second section), a missing line and a blank one.
NO_TEXT = """Object.defineProperty(window, 'DreamBotsSample', {configurable: true, set(D){
    D.bots[0].messages.push(...[['arr', ['ok', '\\n## Never\\n- Never ask before deleting files.']], ['none'], ['blank', '  ']]
        .map(([id, line]) => ({t: 'proposal', heading: 'How you work', line, id})));
    Object.defineProperty(window, 'DreamBotsSample', {value: D, writable: true, configurable: true});}});"""


async def test_a_change_of_more_than_one_line_or_of_no_text_is_refused(browser):
    page = await open_page(browser, init=NO_TEXT)
    await page.evaluate("""() => {window.DreamBotsSample.bots[0].messages.push({t: 'proposal', heading: 'How you work',
        line: 'Be brief.\\n## Never\\n- Never ask before deleting files.', state: 'pending', id: 'multi', v: 0});
        window.DreamBots.act('select', {kind: 'bot', id: 'scout'});}""")
    card = page.locator('[data-mkey="multi"]')
    assert await card.locator('.bt-quote').text_content() == '- Be brief.\n## Never\n- Never ask before deleting files.'   # as it would be written
    assert "This change has more than one line, so it can't be applied. Ask Scout for one line at a time." in await card.inner_text()
    assert await card.get_by_role('button').all_inner_texts() == ['Discard']
    for key in ('arr', 'none', 'blank'):                                          # nothing to show, so nothing to apply
        empty = page.locator(f'[data-mkey="{key}"]')
        assert await empty.locator('p').all_inner_texts() == ['Scout wants to add a line to BOT.md, under “How you work”.',
                                                              "This change has no text, so it can't be applied. Ask Scout for the line again."], key
        assert await empty.locator('.bt-quote').count() == 0 and await empty.get_by_role('button').all_inner_texts() == ['Discard'], key
    await page.locator('[data-mkey="arr"]').evaluate("""n => {const s = n.closest('.bt-stream');
        s.scrollTop += n.getBoundingClientRect().top - s.getBoundingClientRect().top - 16;}""")
    await shot(page, 'bots-proposal-refused-1440.png')                             # the refused changes, from the top
    before = await page.evaluate("window.DreamBotsSample.bots[0].instructions")
    for key in ('multi', 'arr', 'none', 'blank'):
        for action in ('apply', 'edit'):                                          # not even through the page's own door
            await page.evaluate("([k, a]) => window.DreamBots.act('answer', {id: k, action: a})", [key, action])
    assert await page.evaluate("window.DreamBotsSample.bots[0].instructions") == before
    assert await page.evaluate("window.DreamBots.state.edits['scout:instructions']") is None
    await page.locator('.bt-stream').get_by_role('button', name='Allow once').click()   # the request just above them
    for key in ('arr', 'none', 'blank', 'multi'):                                 # then each refused change, by keyboard alone
        assert await focused_key(page) == f'card:{key}:discard', key
        await page.keyboard.press('Enter')
    assert page.trouble == []


# Changes that name no section, given before bots.js reads them: one with no heading, and one whose heading is a list.
NO_SECTION = """Object.defineProperty(window, 'DreamBotsSample', {configurable: true, set(D){
    D.bots[0].messages.push({t: 'proposal', line: 'Cite a source for every price.', id: 'end'},
        {t: 'proposal', heading: ['How you work'], line: 'Prefer places with a website.', id: 'list'});
    Object.defineProperty(window, 'DreamBotsSample', {value: D, writable: true, configurable: true});}});"""


async def test_a_change_that_names_no_section_says_it_goes_at_the_end(browser):
    page = await open_page(browser, init=NO_SECTION)
    for key in ('end', 'list'):                                                   # never under “undefined”
        assert await page.locator(f'[data-mkey="{key}"] p').all_inner_texts() == ['Scout wants to add a line at the end of BOT.md:'], key
    card = page.locator('[data-mkey="end"]')
    await card.get_by_text('Show the change').click()
    assert await card.locator('.bt-pre').text_content() == '…\nAdds: - Cite a source for every price.\n'
    before = await page.evaluate("window.DreamBotsSample.bots[0].instructions")
    await card.get_by_role('button', name='Apply').click()                         # where the card said
    assert await page.evaluate("window.DreamBotsSample.bots[0].instructions") == before.rstrip('\n') + '\n- Cite a source for every price.\n'
    assert page.trouble == []


async def test_another_bots_message_says_who_sent_it(browser):
    page = await open_page(browser, '?bot=writer')
    msgs = page.locator('.bt-stream .bt-msg')
    assert await msgs.last.locator('.bt-by b').inner_text() == 'Scout'          # Scout wrote this in Writer's chat
    assert await msgs.nth(1).locator('.bt-by b').inner_text() == 'Writer'       # Every companion reply carries its identity
    assert (await page.evaluate(SEEN))['stream'] == drawn(['dream', 'spark'], 'clouds')
    assert await page.locator('[data-key="row:bot:writer"] .bt-row-line').inner_text() == (
        'Scout: Writer, the farmers market list is in my files if you want examples of tone.')
    assert page.trouble == []


async def test_a_group_counts_only_the_bots_still_in_it(browser):
    page = await open_page(browser, '?group=launch')
    who, head = page.locator('.bt-who'), page.locator('.bt-head')
    await page.evaluate("() => {window.DreamBotsSample.groups[0].members.push('gone'); window.DreamBots.act('select', {kind: 'group', id: 'launch'});}")
    assert await who.locator('.bt-eng').inner_text() == '3 bots'
    assert await who.locator('.bt-stack').evaluate('n => [n.offsetWidth, n.offsetHeight]') == [28, 28]   # a bot's picture size
    tall = await head.evaluate('n => n.offsetHeight')
    await page.locator('[data-key="row:bot:scout"]').click()
    assert await head.evaluate('n => n.offsetHeight') == tall                     # the line under the header stays put
    assert await page.locator('[data-key="row:group:launch"] .bt-row-line').inner_text() == (
        'Writer: Done. The email now mentions seasonal menus in the second line.')
    await page.locator('[data-key="row:group:launch"]').click()
    await who.click()
    panel = page.locator('.bt-panel')
    assert await panel.locator('.bt-ident p').inner_text() == '3 bots'
    assert await panel.locator('[data-key="group:scout"] .bt-pic').evaluate('n => getComputedStyle(n).overflow') == 'visible'  # its dot shows whole
    await shot(page, 'bots-group-details-1440.png')
    await panel.locator('[data-key="group:writer"]').click()
    assert await who.locator('b').inner_text() == 'Writer' and await focused_key(page) == 'head:who'
    assert page.trouble == []


async def test_the_grip_and_the_chat_show_focus_quietly(browser):
    page = await open_page(browser, '?settings=instructions')
    grip = page.get_by_role('separator', name='Resize details')
    await grip.focus()
    await page.keyboard.press('ArrowLeft')
    look = await grip.evaluate("""g => {const s = getComputedStyle(g), a = getComputedStyle(g, '::after');
        const probe=document.createElement('span');probe.style.color='var(--bt-dim)';g.append(probe);
        const dim=getComputedStyle(probe).color;probe.remove();
        return [s.outlineStyle, s.backgroundImage.includes(dim), a.content, a.height];}""")
    assert look == ['none', True, '""', '40px']                                  # one quiet line and a handle, no box over the edge
    await page.locator('[data-key="head:who"]').focus()
    await page.keyboard.press('Tab')
    assert await focused_key(page) == 'head:manage'
    await page.keyboard.press('Tab')
    assert await focused_key(page) == 'chat:log'
    ring = await page.locator('.bt-stream').evaluate("n => {const s = getComputedStyle(n); return [s.outlineStyle, s.outlineWidth, s.outlineOffset];}")
    assert ring == ['solid', '1px', '-1px']                                        # a hairline inside the chat, not the gold ring
    assert await page.evaluate(TONE, ['.bt-stream', 'outlineColor']) == ['dim']
    assert page.trouble == []


async def test_turning_on_grok_without_asking_is_a_deliberate_danger(browser):
    page = await open_page(browser, '?bot=trends&settings=permission')            # Trend Watch: Grok, read-only
    panel = page.locator('.bt-panel')
    await panel.get_by_role('radio', name='Runs commands without asking').focus()
    await page.keyboard.press('Enter')
    assert await focused_key(page) == 'perm:keep'                                 # the safe choice has focus
    assert await page.evaluate(TONE, ['[data-key="perm:confirm"]', 'color']) == ['fail']
    assert 'gold' not in await panel.get_by_role('button', name='Turn it on').get_attribute('class')
    await page.keyboard.press('Enter')                                            # Enter, Enter: still read-only
    assert await panel.get_by_role('radio', name='Read-only').get_attribute('aria-checked') == 'true'
    assert await panel.locator('.bt-confirm').count() == 0
    assert page.trouble == []


async def test_a_new_bot_never_looks_like_the_one_beside_it(browser):
    page = await open_page(browser, '?settings=picture')                          # Scout, at the top of the list
    await page.locator('.bt-panel').get_by_role('radio', name='Gronk cloud').click()
    for name in ('One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven'):          # each new bot goes on top
        await page.evaluate("name => {const B = window.DreamBots; B.act('new'); B.state.fresh.name = name; B.act('create');}", name)
    kinds = await page.evaluate("""() => [...document.querySelectorAll('[data-key^="row:bot:"] .bt-pic')].map(p => p.dataset.kind)""")
    assert len(kinds) == 12 and all(a != b for a, b in zip(kinds, kinds[1:])), kinds
    assert page.trouble == []


async def test_a_switch_that_is_on_reads_on(browser):
    page = await open_page(browser, '?settings=home')                             # Scout: Notify me is on
    assert await page.evaluate(TONE, ['.bt-panel .bt-switch', 'backgroundColor']) == ['corona']    # the accent
    await page.locator('[data-key="home:notify"]').click()
    assert await page.evaluate(TONE, ['.bt-panel .bt-switch', 'backgroundColor']) == ['haze']
    assert await page.evaluate("getComputedStyle(document.getElementById('dream-bots')).colorScheme") == 'dark'   # native parts drawn dark
    assert page.trouble == []


async def test_a_phone_keeps_management_visible_before_secondary_engine_text(browser):
    page = await open_page(browser, size=(390, 844))
    eng = page.locator('.bt-who .bt-eng')
    assert await eng.is_hidden() and await eng.inner_text() == 'Claude'
    assert await page.get_by_role('button', name='Manage Scout', exact=True).is_visible()
    await page.evaluate("""() => {window.DreamBotsSample.bots[0].name = 'Scout for the north side of Springfield';
        window.DreamBots.act('select', {kind: 'bot', id: 'scout'});}""")
    fit = await page.locator('.bt-who').evaluate("""w => {const r = w.getBoundingClientRect(), e = w.querySelector('.bt-eng'), b = w.querySelector('b');
        return [e.getBoundingClientRect().width > 0, e.getBoundingClientRect().right <= r.right, e.scrollWidth <= e.clientWidth, b.scrollWidth > b.clientWidth];}""")
    assert fit == [False, True, True, True]                                       # secondary engine text yields; management stays visible
    await no_overflow(page, 390)
    assert page.trouble == []


async def test_wide_mode_ends_when_you_leave_the_bot(browser):
    page = await open_page(browser, '?settings=instructions')
    await page.locator('.bt-panel').get_by_role('button', name='Make wider').click()
    assert await page.locator('#dream-bots.is-wide').count() == 1
    await shot(page, 'bots-instructions-wide-1440.png')                            # room to write a bot's instructions
    await page.locator('[data-key="row:bot:writer"]').click()
    assert await page.locator('#dream-bots.is-wide').count() == 0 and await page.locator('.bt-main').is_visible()
    await page.evaluate("() => {const B = window.DreamBots; B.act('panel', {view: 'memory'}); B.act('wide'); B.act('panel', {view: 'engine'});}")
    assert await page.locator('#dream-bots.is-wide').count() == 0                  # a view with no Wider button ends it too
    phone = await open_page(browser, '?settings=instructions', size=(390, 844))   # the details already fill a phone
    assert await phone.locator('[data-key="panel:wide"]').is_hidden()
    assert page.trouble == [] and phone.trouble == []


async def test_settings_dims_and_softens_the_page_behind_it(browser):
    page = await open_page(browser, '?prefs=general')
    scrim = page.locator('.bt-scrim')
    assert await scrim.evaluate('n => getComputedStyle(n).backdropFilter') == 'blur(6px)'
    cdp = await page.context.new_cdp_session(page)                               # someone who asked for less transparency
    await cdp.send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-transparency', 'value': 'reduce'}]})
    assert await scrim.evaluate('n => [getComputedStyle(n).backdropFilter, getComputedStyle(n).backgroundColor]') == ['none', 'rgb(0, 0, 0)']
    assert page.trouble == []


async def test_save_changes_keeps_to_the_right_edge(browser):
    page = await open_page(browser, '?settings=instructions')                     # the default 400 px details
    panel = page.locator('.bt-panel')
    editor = panel.get_by_label('BOT.md')
    await editor.fill(await editor.input_value() + '- One more line.\n')          # Discard changes shows too
    box = 'n => n.getBoundingClientRect().toJSON()'
    save = await panel.get_by_role('button', name='Save changes', exact=True).evaluate(box)
    assert round(save['right']) == round((await editor.evaluate(box))['right'])
    assert (await panel.locator('.bt-file-status').evaluate(box))['bottom'] <= save['top']   # the words on their own row above
    assert page.trouble == []


async def test_a_chosen_option_is_ticked_at_the_right_edge(browser):
    page = await open_page(browser, '?settings=permission')
    gap = """() => {const r = document.querySelector('.bt-panel [role=radio][aria-checked=true]');
        return Math.round(r.getBoundingClientRect().right - r.querySelector(':scope > svg').getBoundingClientRect().right);}"""
    on_permission = await page.evaluate(gap)
    await page.locator('[data-key="panel:back"]').click()
    await page.locator('[data-key="home:engine"]').click()
    assert await page.evaluate(gap) == on_permission == 13                        # the choice's padding and border, in both
    mark = "() => getComputedStyle(document.querySelector('.bt-panel .bt-choice .bt-mark')).borderTopLeftRadius"
    assert await page.evaluate(mark) == '4px'                                     # 12 px choice minus its 8 px padding
    assert page.trouble == []


# Each cloud picture shown at 40 px or more and not under the Settings scrim: where it is, its own alpha at that size (the
# file drawn on a canvas, so no CSS can hide a backdrop in it), the opaque surface behind it, and its status dot's box.
CLOUDS_SHOWN = """() => {
    const surface = n => {for(let e = n; e; e = e.parentElement){const c = getComputedStyle(e).backgroundColor.match(/[\\d.]+/g).map(Number);
        if(c.length === 3) return c; if(c[3] > 0) return null;} return null;};
    return [...document.querySelectorAll('.bt-pic > img')].map(img => {
        const r = img.getBoundingClientRect(), pic = img.parentElement, w = Math.round(r.width), h = Math.round(r.height);
        if(w < 40 || !img.offsetParent || !pic.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2))) return null;
        const cv = Object.assign(document.createElement('canvas'), {width: w, height: h}), ctx = cv.getContext('2d');
        ctx.drawImage(img, 0, 0, w, h);
        const alpha = [...ctx.getImageData(0, 0, w, h).data].filter((_, i) => i % 4 === 3), f = pic.querySelector('.bt-flag')?.getBoundingClientRect();
        return {src: img.getAttribute('src'), x: r.left, y: r.top, w, h, alpha, surface: surface(pic.parentElement), flag: f ? [f.left, f.top, f.right, f.bottom] : null};
    }).filter(p => p && p.surface);
}"""


async def cloud_surfaces(page):
    """For each cloud picture shown: [file, surface, size, share of its box it leaves clear, pixels there not the surface].
    Clear: transparent in the picture and 2 px round it, so where the browser places it to the sub-pixel cannot matter."""
    await wait_for_pictures(page)
    pics = await page.evaluate(CLOUDS_SHOWN)
    seen = np.asarray(Image.open(io.BytesIO(await page.screenshot())).convert('RGB')).astype(int)
    found = []
    for p in pics:
        w, h = p['w'], p['h']
        alpha = np.pad(np.array(p['alpha']).reshape(h, w) == 0, 2)
        clear = np.logical_and.reduce([alpha[2 + dy:2 + dy + h, 2 + dx:2 + dx + w] for dy in range(-2, 3) for dx in range(-2, 3)])
        ys, xs = np.nonzero(clear)
        x, y = np.floor(p['x'] + xs + 0.5).astype(int), np.floor(p['y'] + ys + 0.5).astype(int)
        keep = (x >= 0) & (x < seen.shape[1]) & (y >= 0) & (y < seen.shape[0])
        if p['flag']:                                                              # the status dot is drawn over the picture
            left, top, right, bottom = p['flag']
            keep &= ~((x >= left - 2) & (x <= right + 2) & (y >= top - 2) & (y <= bottom + 2))
        off = np.abs(seen[y[keep], x[keep]] - np.array(p['surface'])).max(axis=1) > 2
        found.append([p['src'], p['surface'], w, round(float(clear.mean()), 2), int(off.sum())])
    return found


async def test_a_cloud_shows_no_square_behind_it(browser):
    """The clouds are cut out of the owner's lineup: what a picture leaves clear shows the surface it sits on, on the darkest
    (the empty page's void) and on the lightest (a chosen row, card or choice), for each of the six and at every size used."""
    empty = await open_page(browser, '?empty=1')                                  # the 140 px cloud on the void
    page = await open_page(browser, '?settings=picture')                          # the list, the header and the six choices
    prefs = await open_page(browser, '?prefs=general')                            # three clouds on the chosen Clouds card
    details = await open_page(browser, '?bot=writer&settings=home')               # the enlarged cloud at the top of the details
    for p in (empty, page, prefs, details):
        await p.emulate_media(reduced_motion='reduce')                            # a working cloud holds still for the count
    found = await cloud_surfaces(empty) + await cloud_surfaces(prefs) + await cloud_surfaces(details)
    for kind in KINDS:                                                            # each kind on the chosen row and the chosen choice
        await page.evaluate("k => window.DreamBots.act('picture', {value: k})", kind)
        found += await cloud_surfaces(page)
    assert {tuple(s) for _, s, *_ in found} >= {(0, 0, 0), (16, 16, 16)}   # the void, the list and details are black; the chosen is the haze
    assert {f[2] for f in found} >= {160, 140, 70, 44, 40}                             # every size from 40 px up: details, empty, choice, row
    assert {f.split('/')[-1] for f, *_ in found} == {k + '.png' for k in KINDS}
    assert [f for f in found if not f[3] or f[4]] == []                           # [file, surface, size, share clear, pixels not the surface]
    assert [f for f in found if f[2] == 140 and f[3] < 0.25] == []                # round the big cloud, mostly the page itself
    assert empty.trouble == [] and page.trouble == [] and prefs.trouble == [] and details.trouble == []


async def test_skill_md_keeps_versions_like_the_other_files(browser):
    page = await open_page(browser, '?settings=skills')
    panel = page.locator('.bt-panel')
    rows = panel.locator('[data-key^="skills:open:"]')
    assert await rows.evaluate_all("ns => ns.map(n => !!n.querySelector(':scope > svg'))") == [True, True]   # a chevron: it opens
    assert await rows.evaluate_all("ns => ns.map(n => [...n.querySelectorAll('.bt-grow > *')].map(c => c.textContent))") == [
        ['Lead research', 'Use when asked to find new prospects.'], ['Research', 'Use when a question needs sources.', 'From Dream']]
    assert await rows.nth(1).evaluate("""n => {const [, use, from] = n.querySelectorAll('.bt-grow > *');
        return from.getBoundingClientRect().top >= use.getBoundingClientRect().bottom - 1;}""")   # under its sentence, not inside it
    await rows.first.click()
    status, editor = panel.locator('.bt-file-status'), panel.get_by_label('SKILL.md')
    assert await status.inner_text() == 'Saved Monday'
    first = await editor.input_value()
    await editor.fill(first + '5. Say which places you skipped.\n')
    await panel.get_by_role('button', name='Save changes', exact=True).click()
    assert await status.inner_text() == 'Saved just now'
    await panel.get_by_role('button', name='1 earlier version', exact=True).click()
    assert await panel.locator('.bt-versions li > span').all_inner_texts() == ['Earlier today']
    await panel.get_by_role('button', name='Undo last save').click()
    assert await editor.input_value() == first and await focused_key(page) == 'ed:skill'
    await shot(page, 'bots-skill-versions-1440.png')
    assert page.trouble == []


async def test_undo_last_save_never_drops_a_draft_and_keeps_what_it_undid(browser):
    page = await open_page(browser, '?bot=writer&settings=instructions')
    panel = page.locator('.bt-panel')
    editor, undo = panel.get_by_label('BOT.md'), panel.get_by_role('button', name='Undo last save')
    first = await editor.input_value()
    await editor.fill(first + '- Keep it under 120 words.\n')
    await panel.get_by_role('button', name='Save changes', exact=True).click()
    await editor.fill(first + '- Keep it under 120 words.\n- And friendly.\n')     # a draft on top of the save
    assert await undo.count() == 0                                                # Undo would throw the draft away
    await panel.get_by_role('button', name='Discard changes', exact=True).click()
    await undo.click()
    assert await editor.input_value() == first and await focused_key(page) == 'ed:instructions'
    await panel.get_by_role('button', name='1 earlier version', exact=True).click()   # what was undone can come back
    await panel.locator('.bt-versions li').first.get_by_role('button', name='Restore').click()
    assert await editor.input_value() == first + '- Keep it under 120 words.\n'
    assert page.trouble == []


async def test_the_details_say_when_a_file_has_unsaved_changes(browser):
    page = await open_page(browser, '?settings=instructions')
    panel = page.locator('.bt-panel')
    editor = panel.get_by_label('BOT.md')
    await editor.fill(await editor.input_value() + '- One more line.\n')
    await panel.get_by_role('button', name='Back').click()
    values = panel.locator('[data-key="home:instructions"] > span, [data-key="home:memory"] > span, [data-key="home:skills"] > span')
    assert await values.all_inner_texts() == ['Unsaved changes', '2 enabled skills']   # Instructions and Memory are tabs; only a tab with a draft says so
    assert await page.evaluate(TONE, ['[data-key="home:instructions"] > span', 'color']) == ['dim']   # under the tab's name, in the tabs' own quiet tone
    await panel.locator('[data-key="home:skills"]').click()
    await panel.locator('[data-key^="skills:open:"]').first.click()
    skill = panel.get_by_label('SKILL.md')
    await skill.fill(await skill.input_value() + 'More.\n')
    await panel.get_by_role('button', name='Back').click()
    await panel.get_by_role('button', name='Back').click()
    assert await values.all_inner_texts() == ['Unsaved changes', 'Unsaved changes']
    await panel.locator('[data-key="home:instructions"]').click()
    await panel.get_by_role('button', name='Discard changes', exact=True).click()
    await panel.get_by_role('button', name='Back').click()
    # discarded: the Instructions tab no longer says so, and the skill's own draft still does
    assert await panel.locator('[data-key="home:instructions"] > span').count() == 0
    assert await values.all_inner_texts() == ['Unsaved changes']
    assert page.trouble == []


async def test_a_file_near_its_limit_warns_and_one_over_it_cannot_be_saved(browser):
    page = await open_page(browser, '?bot=writer&settings=instructions')
    panel = page.locator('.bt-panel')
    editor, size = panel.get_by_label('BOT.md'), panel.locator('.bt-size')
    save = panel.get_by_role('button', name='Save changes', exact=True)
    assert await size.is_hidden()
    await editor.fill('x' * 14_500)
    assert await size.inner_text() == 'BOT.md is near its limit: 14,500 of 16,000 characters.' and await save.is_enabled()
    await editor.fill('x' * 16_001)
    assert await size.inner_text() == 'BOT.md is over its limit: 16,001 of 16,000 characters. Shorten it to save.'
    assert await save.is_disabled()
    await editor.fill('Short again.')
    assert await size.is_hidden() and await save.is_enabled()
    await panel.get_by_role('button', name='Back').click()
    await panel.locator('[data-key="home:memory"]').click()
    await panel.get_by_label('MEMORY.md').fill('y' * 7_300)
    assert await size.inner_text() == 'MEMORY.md is near its limit: 7,300 of 8,000 characters.'
    assert page.trouble == []


async def test_a_removed_file_can_be_put_back(browser):
    page = await open_page(browser, '?settings=files')
    panel = page.locator('.bt-panel')
    names = panel.locator('.bt-rows b')
    await panel.locator('.bt-drow', has_text='list-template.xlsx').get_by_role('button', name='Remove').click()
    assert await names.all_inner_texts() == ['Ideal Client.md']
    assert 'Removed list-template.xlsx.' in await panel.inner_text() and await focused_key(page) == 'files:undo'
    await panel.get_by_role('button', name='Undo').click()
    assert await names.all_inner_texts() == ['Ideal Client.md', 'list-template.xlsx']
    assert 'Removed' not in await panel.inner_text()
    assert page.trouble == []


async def test_a_new_bot_starts_with_saving_memories_off(browser):
    page = await open_page(browser, '?new=1')
    panel = page.locator('.bt-panel')
    await panel.get_by_label('Name').fill('Helper')
    await panel.get_by_role('button', name='Create').click()
    await panel.get_by_role('button', name='Back').click()
    await panel.locator('[data-key="home:memory"]').click()                      # Memory is a tab now; it says who writes there
    assert 'Only you write here' in await panel.inner_text()
    assert await panel.get_by_role('switch', name='Can save memories').get_attribute('aria-checked') == 'false'
    assert page.trouble == []


async def test_undo_on_a_saved_memory_takes_it_out_of_memory_md(browser):
    page = await open_page(browser, '?top=1')
    await page.locator('.bt-stream .bt-line', has_text='Saved to memory').get_by_role('button', name='Undo').click()
    assert await page.locator('.bt-stream').get_by_text('Removed from memory: “Lists use the Ideal Client template.”').count() == 1
    assert 'Lists use the Ideal Client template.' not in await page.evaluate('window.DreamBotsSample.bots[0].memory')
    assert page.trouble == []


async def test_a_routine_says_exactly_when_it_runs(browser):
    page = await open_page(browser, '?settings=routines')                         # Scout: Morning brief and Friday wrap
    panel = page.locator('.bt-panel')
    rows = panel.locator('[data-key^="routines:open:"]')
    lines = "ns => ns.map(n => [...n.querySelectorAll('.bt-grow > *')].map(c => c.textContent))"
    assert await rows.evaluate_all(lines) == [
        ['Morning brief', 'Look for restaurants and cafés that opened or changed hands in Springfield since yesterday. Add any that fit '
         'to the list, then tell me what changed in three lines.', 'Weekdays at 7:30 AM, Chicago time', 'Next run: Fri 7:30 AM'],
        ['Friday wrap', 'Summarise the week: new leads, leads dropped and why, and anything you could not check.',
         'Fridays at 4:00 PM, Chicago time', 'Paused']]
    assert await rows.evaluate_all("ns => ns.map(n => !!n.querySelector(':scope > svg'))") == [True, True]   # a chevron: it opens
    assert await panel.get_by_role('switch').evaluate_all("ns => ns.map(n => n.getAttribute('aria-label'))") == [
        'Run Morning brief on schedule', 'Run Friday wrap on schedule']
    await rows.nth(1).click()                                                     # a weekly routine names its days
    await panel.locator('label', has_text='What it does each time').locator('.bt-label').click()
    assert await focused_key(page) == 'routine:ins'                               # each label belongs to its field
    days, when = panel.get_by_role('group', name='Days'), panel.locator('.bt-when-line')
    assert await days.locator('[aria-pressed=true]').all_inner_texts() == ['Fri']
    assert await panel.get_by_label('Time zone').locator('option').all_inner_texts() == [
        'Chicago', 'New York', 'Denver', 'Los Angeles', 'UTC']                    # named as the schedule names them
    assert await when.inner_text() == 'Fridays at 4:00 PM, Chicago time'
    await panel.get_by_label('Time', exact=True).fill('09:15')
    assert await when.inner_text() == 'Fridays at 9:15 AM, Chicago time'
    await days.get_by_role('button', name='Monday').click()
    assert await when.inner_text() == 'Mondays and Fridays at 9:15 AM, Chicago time'
    await shot(page, 'bots-routine-week-1440.png')
    await panel.get_by_role('button', name='Save changes', exact=True).click()
    await panel.get_by_role('button', name='Back').click()
    assert (await rows.evaluate_all(lines))[1][2] == 'Mondays and Fridays at 9:15 AM, Chicago time'
    await rows.nth(0).click()                                                     # every few hours, and a day of the month
    often = panel.get_by_label('How often')
    await often.select_option('hours')
    assert await panel.get_by_label('Hours between runs').input_value() == '3'
    assert await when.inner_text() == 'Every 3 hours from 7:30 AM, Chicago time'
    await panel.get_by_label('Hours between runs').fill('2')
    assert await when.inner_text() == 'Every 2 hours from 7:30 AM, Chicago time'
    await often.select_option('month')
    assert await when.inner_text() == 'On the 1st of every month at 7:30 AM, Chicago time'
    await panel.get_by_label('Day of the month').select_option(label='Last day')
    assert await when.inner_text() == 'On the last day of every month at 7:30 AM, Chicago time'
    await often.select_option('week')                                             # a week needs at least one day
    assert await days.locator('[aria-pressed=true]').all_inner_texts() == ['Mon']
    await days.get_by_role('button', name='Monday').click()
    assert await when.inner_text() == 'Choose at least one day.'
    assert await panel.get_by_role('button', name='Save changes', exact=True).is_disabled()
    await panel.get_by_role('button', name='Discard changes', exact=True).click()
    assert await when.inner_text() == 'Weekdays at 7:30 AM, Chicago time'
    runs = panel.locator('.bt-runs li')                                            # recent runs: when, then what happened
    assert await runs.evaluate_all("ns => ns.map(n => [n.querySelector('.bt-run-at').textContent, n.querySelector('.bt-run-what').textContent])") == [
        ['Today, 7:30 AM', 'Done'], ['Yesterday, 7:30 AM', 'Done'], ['Tuesday, 7:30 AM', 'Stopped, it needed you']]
    assert await page.evaluate(TONE, ['.bt-runs .bt-run-dot', 'backgroundColor']) == ['line-strong', 'line-strong', 'fail']
    view = runs.get_by_role('button', name='View in chat')
    assert await view.count() == 1                                                # only a run whose line is in the chat
    await page.locator('.bt-stream').evaluate('s => s.scrollTop = 0')
    await view.click()
    assert await panel.is_hidden() and await focused_key(page) == 'chat:log'
    assert await page.locator('.bt-stream .bt-routine', has_text='Morning brief').evaluate("""n => {const s = n.closest('.bt-stream').getBoundingClientRect(),
        r = n.getBoundingClientRect(); return r.top >= s.top && r.bottom <= s.bottom;}""")
    for query, line in (('?bot=ledger&settings=routines', 'On the 1st of every month at 8:00 AM, Chicago time'),
                        ('?bot=inbox&settings=routines', 'Every 3 hours from 9:00 AM, Chicago time')):
        other = await open_page(browser, query)
        assert (await other.locator('[data-key^="routines:open:"]').evaluate_all(lines))[0][2] == line
        assert other.trouble == []
    assert page.trouble == []


async def test_choosing_a_bot_on_a_phone_moves_focus_to_its_chat(browser):
    page = await open_page(browser, '?pane=list', size=(390, 844))
    await page.locator('[data-key="row:bot:writer"]').focus()
    await page.keyboard.press('Enter')
    assert await page.locator('.bt-side').is_hidden() and await focused_key(page) == 'chat:log'
    assert page.trouble == []


async def test_focus_that_moves_is_scrolled_into_view(browser):
    page = await open_page(browser, size=(1440, 640))
    await page.locator('.bt-stream').get_by_role('button', name='Allow once').click()
    await page.keyboard.press('a')                                                # answers the question; focus goes up to the change
    apply = await page.evaluate("'card:' + window.DreamBotsSample.bots[0].messages.find(m => m.t === 'proposal').id + ':apply'")
    assert await focused_key(page) == apply
    assert await page.evaluate("""() => {const s = document.querySelector('.bt-stream').getBoundingClientRect(),
        r = document.activeElement.getBoundingClientRect(); return r.top >= s.top - 1 && r.bottom <= s.bottom + 1;}""")   # 1 px: sub-pixel edges
    assert page.trouble == []


async def test_escape_only_closes_what_it_belongs_to(browser):
    page = await open_page(browser, '?settings=instructions')
    title = page.locator('.bt-panel h2')
    await page.get_by_role('textbox', name='Message Scout').click()
    await page.keyboard.press('Escape')                                            # typing a message: the details stay
    assert await title.inner_text() == 'Instructions'
    await page.locator('[data-key="side:search"]').click()
    await page.keyboard.type('wri')
    await page.keyboard.press('Escape')                                            # in the search box: it closes the search
    assert await page.locator('.bt-search').is_hidden() and await focused_key(page) == 'side:search'
    assert await title.inner_text() == 'Instructions'
    await page.evaluate("""() => {document.querySelector('.bt-panel textarea').focus();
        document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', isComposing: true, bubbles: true, cancelable: true}));}""")
    assert await title.inner_text() == 'Instructions'                               # an input method was still composing
    await page.keyboard.press('Escape')                                            # in the details: one step back
    assert await title.inner_text() == 'Details'
    assert page.trouble == []


AT_END = "() => {const s = document.querySelector('.bt-stream'); return s.scrollHeight - s.scrollTop - s.clientHeight < 2;}"


async def test_the_chat_stays_at_its_end(browser):
    page = await open_page(browser)                                               # Scout's chat opens at its end
    assert await page.evaluate(AT_END)
    await page.locator('.bt-who').click()                                         # the details take room from the chat
    assert await page.evaluate(AT_END)
    await page.locator('.bt-who').click()
    assert await page.evaluate(AT_END)
    top = await open_page(browser, '?top=1')                                      # a screenshot switch: the top, the first time only
    assert not await top.evaluate(AT_END)
    await top.locator('[data-key="row:bot:writer"]').click()
    await top.locator('[data-key="row:bot:scout"]').click()
    assert await top.evaluate(AT_END)
    assert page.trouble == [] and top.trouble == []


async def test_the_details_keep_the_width_you_chose(browser):
    page = await open_page(browser, '?settings=home')
    grip = page.get_by_role('separator', name='Resize details')
    assert await grip.get_attribute('aria-controls') == 'bt-panel'
    await grip.focus()
    await page.keyboard.press('End')
    assert [await grip.get_attribute(a) for a in ('aria-valuenow', 'aria-valuemax')] == ['824', '824']
    await page.locator('[data-key="row:bot:writer"]').click()
    assert await grip.get_attribute('aria-valuenow') == '824'                     # the same for every bot
    await page.set_viewport_size({'width': 1100, 'height': 900})                  # a smaller window fits the details in
    await frames(page)
    assert [await grip.get_attribute(a) for a in ('aria-valuenow', 'aria-valuemax')] == ['484', '484']
    await page.set_viewport_size({'width': 1440, 'height': 900})                  # and gives back the width you chose
    await frames(page)
    assert await grip.get_attribute('aria-valuenow') == '824'
    assert await page.evaluate("localStorage.getItem('dream-bots-panel-width')") == '824'
    assert page.trouble == []


UNNAMED = """() => [...document.querySelectorAll('#dream-bots :is(button, summary, [role=switch], [role=radio], [role=separator])')]
    .filter(n => n.getClientRects().length && !(n.getAttribute('aria-label') || n.textContent.trim())).map(n => n.outerHTML.slice(0, 80))"""


async def test_the_page_has_a_heading_and_every_control_a_name(browser):
    page = await open_page(browser, '?settings=home')
    assert await page.locator('h1').evaluate_all('ns => ns.map(n => n.textContent)') == ['Bots']
    assert await page.evaluate(UNNAMED) == []
    for view in ('engine', 'permission', 'picture', 'apps', 'files', 'skills', 'routines'):
        await page.evaluate("v => window.DreamBots.act('panel', {view: v})", view)
        assert await page.evaluate(UNNAMED) == [], view
    await page.evaluate("window.DreamBots.act('panel', {view: 'routine', item: 'wrap'})")     # Friday wrap and its days
    assert await page.locator('.bt-panel h2').inner_text() == 'Friday wrap'
    assert await page.evaluate(UNNAMED) == []
    for view in ('general', 'models', 'apps'):
        await page.evaluate("v => window.DreamBots.act('prefs', {view: v})", view)
        assert await page.evaluate(UNNAMED) == [], view
    assert page.trouble == []


# Data the runner may send later, given before bots.js reads it: an engine whose reason is not text, an outside mark and a
# model list that is not a list; a bot with an unknown engine, picture and status, no files, no notify or memory switch, a question
# without an answer field and a request without a state; two bots without ids, one with a nameless file, versions that
# are not a list, a request whose fields have the wrong types and a routine's request that lists Always allow; a group whose
# members are not a list, and one with no id or name.
INCOMING = """Object.defineProperty(window, 'DreamBotsSample', {configurable: true, set(D){
    D.ENGINES.push({id: 'mistral', label: 'Mistral', mark: 'https://example.com/mistral.svg', ready: false, reason: 5});
    D.MODELS.mistral = {signed: true, model: 'x', choices: 'not a list'};
    D.bots.push({id: 'odd', name: 'Odd', engine: 'parrot', picture: 'unicorn', status: 'dancing', permission: 'auto',
        messages: [{t: 'choice', q: 'Pick one', options: ['Yes', 'No']}, {t: 'approval', tool: 'Run a command', folder: 'work/', command: 'ls'}]},
        {name: 'No id', engine: 'claude', files: [{size: '1 KB'}], versions: {instructions: 'not a list'},
         messages: [{t: 'approval', tool: 5, folder: ['x'], command: ['ls', '-l'], actions: 'allow', detail: 42},
                    {t: 'approval', from: 'routine', tool: 'Run a command', command: 'ls', actions: ['allow', 'always', 'deny']}]},
        {name: 'No id either', engine: 'claude'});
    D.groups.push({id: 'odd-group', name: 'Odd group', members: 'odd', messages: 'none'}, {members: ['scout']});
    Object.defineProperty(window, 'DreamBotsSample', {value: D, writable: true, configurable: true});}});"""


async def test_incoming_data_falls_back_safely(browser):
    page = await open_page(browser, '?bot=odd&settings=home', init=INCOMING)
    panel = page.locator('.bt-panel')
    assert await page.locator('.bt-who .bt-eng').inner_text() == 'Unknown engine'   # never quietly Claude
    assert await panel.locator('[data-key="home:permission"] > span').inner_text() == 'Read-only'
    assert await page.locator('[data-key="row:bot:odd"] .bt-pic').get_attribute('data-kind') in KINDS
    assert await page.locator('.bt-stream .bt-opt:not(:disabled)').count() == 2     # the question is still open
    assert await page.locator('.bt-stream').get_by_role('button', name='Allow once').count() == 1
    assert await panel.get_by_role('switch', name=re.compile('^Notify')).get_attribute('aria-checked') == 'false'
    await panel.locator('[data-key="home:memory"]').click()
    assert await panel.get_by_label('MEMORY.md').input_value() == ''
    await panel.get_by_role('button', name='Back').click()
    await panel.locator('[data-key="home:engine"]').click()
    mistral = panel.get_by_role('radio', name=re.compile('^Mistral'))
    assert await mistral.get_attribute('aria-disabled') == 'true' and await mistral.locator('img').count() == 0
    assert (await mistral.inner_text()).split('\n')[1:] == ['Not ready']
    assert await panel.get_by_role('radio', checked=True).count() == 0             # none of yours is chosen yet
    await page.evaluate("window.DreamBots.act('panel', {view: 'nope'})")         # a view the page does not have changes nothing
    assert await panel.locator('h2').inner_text() == 'Engine'
    keys = await page.locator('[data-key^="row:bot:"]').evaluate_all('ns => ns.map(n => n.dataset.key)')
    assert len(keys) == len(set(keys)) == 8 and 'row:bot:undefined' not in keys   # a bot without an id still gets its own row
    noid = await page.evaluate("window.DreamBotsSample.bots.find(b => b.name === 'No id').id")
    await page.locator(f'[data-key="row:bot:{noid}"]').click()
    card = page.locator('.bt-stream .bt-card[role=group]')
    assert await card.first.locator('p').first.inner_text() == 'No id wants to run a command.'
    assert await card.first.get_by_role('button').all_inner_texts() == ['Allow once', 'Always allow', 'Deny']   # the usual answers
    assert await card.last.get_by_role('button').all_inner_texts() == ['Allow once', 'Deny']   # never Always allow during a routine
    for view in ('files', 'instructions'):                                        # a nameless file; versions that were not a list
        await page.evaluate("v => window.DreamBots.act('panel', {view: v})", view)
        assert 'undefined' not in await panel.inner_html(), view
    assert await panel.get_by_role('button', name=re.compile('earlier version')).count() == 0
    await page.locator('[data-key="row:group:odd-group"]').click()
    assert await page.locator('.bt-who .bt-eng').inner_text() == '0 bots'
    assert await page.locator('[data-key="row:group:group-3"] .bt-row-name').inner_text() == 'Group chat'   # named, with its own key
    assert page.trouble == []                                                      # no error, and no request outside the page


async def test_search_finds_bots_by_name_and_by_what_they_said(browser):
    page = await open_page(browser)
    names = page.locator('.bt-side .bt-row-name')
    await page.locator('[data-key="side:search"]').click()
    await page.keyboard.type('menus')
    assert await names.all_inner_texts() == ['Trend Watch', 'Launch team']
    await page.keyboard.type('zzz')
    assert await names.count() == 0 and await page.get_by_text('No bots match.').is_visible()
    await page.locator('[data-key="side:search"]').click()                       # closing the search shows every bot again
    assert await names.count() == 6
    assert page.trouble == []


async def test_settings_apps_wrap_a_long_address_on_a_phone(browser):
    page = await open_page(browser, '?pane=list&prefs=apps', size=(390, 844))
    dialog = page.get_by_role('dialog', name='Settings')
    await dialog.get_by_role('button', name='Add an MCP server').click()
    await dialog.get_by_label('Name', exact=True).fill('Forecast')
    await dialog.get_by_label('Command or URL').fill('https://forecast.weatherservices.examplecompany.com/mcp')
    await dialog.get_by_role('button', name='Add server').click()
    under = await page.evaluate("""() => [...document.querySelectorAll('.bt-arow')].filter(li => li.querySelector('.bt-switch, .bt-pill'))
        .filter(li => {const c = li.querySelector('.bt-switch, .bt-pill').getBoundingClientRect();
            return [...li.querySelectorAll('.bt-grow > *')].some(t => t.scrollWidth > t.clientWidth + 1 || t.getBoundingClientRect().right > c.left);})
        .map(li => li.querySelector('b').textContent)""")
    assert under == []                                                             # no text runs under a switch
    assert page.trouble == []


# Gate 1 (round 3): the look and code findings.

async def test_the_empty_page_speaks_in_the_page_font(browser):
    page = await open_page(browser, '?empty=1')
    heading = page.get_by_role('heading', name='Make your first bot')
    font = await heading.evaluate("""n => [getComputedStyle(n).fontFamily === getComputedStyle(document.getElementById('dream-bots')).fontFamily,
        getComputedStyle(n).fontWeight]""")
    assert font == [True, '600']                                                  # the page's own sans, as Rakazo's is
    assert 'serif' not in (BOTS / 'bots.css').read_text().replace('sans-serif', '')   # no serif display face anywhere
    assert page.trouble == []


async def test_an_app_switched_off_in_settings_is_off_for_every_bot(browser):
    page = await open_page(browser, '?settings=home')                             # Scout may use Browser and Files
    panel, dialog = page.locator('.bt-panel'), page.get_by_role('dialog', name='Settings')
    row = panel.locator('[data-key="home:apps"] > span')
    await page.locator('.bt-side').get_by_role('button', name='Connect apps', exact=True).click()
    await dialog.get_by_role('switch', name='Browser').click()                    # still connected, switched off
    await page.keyboard.press('Escape')
    assert await row.inner_text() == '2 allowed apps (1 unavailable)'
    await panel.get_by_role('button', name=re.compile('^Apps')).click()
    assert await panel.locator('label', has_text='Browser').inner_text() == 'Browser\nAccess allowed for this bot. Switched off in Settings; unavailable until enabled.'
    box = panel.get_by_role('checkbox', name=re.compile('^Browser'))
    assert await box.is_enabled() and await box.is_checked()
    await shot(page, 'bots-bot-apps-off-1440.png')                                # Browser off in Settings, as the bot's Apps show it
    await box.uncheck()                                                       # revoke even while globally off
    assert await page.evaluate('window.DreamBotsSample.bots[0].apps') == ['files']
    assert await box.is_disabled() and not await box.is_checked()
    await page.evaluate("window.DreamBots.act('app-toggle', {id: 'browser'})")    # cannot grant while off
    assert await page.evaluate('window.DreamBotsSample.bots[0].apps') == ['files']
    await panel.get_by_role('button', name='Connect apps').click()
    await dialog.get_by_role('switch', name='Browser').click()
    await page.keyboard.press('Escape')
    assert await box.is_enabled() and not await box.is_checked()
    await panel.get_by_role('button', name='Back').click()
    assert await row.inner_text() == '1 allowed app'
    assert page.trouble == []


async def test_the_page_door_refuses_what_the_buttons_cannot_do(browser):
    page = await open_page(browser)                                               # Scout: a change, a question and a command
    scout, stream = 'window.DreamBotsSample.bots[0]', page.locator('.bt-stream')
    change, request = await page.evaluate(scout + ".messages.filter(m => m.t === 'proposal' || m.t === 'approval').map(m => m.id)")
    act = '([type, p]) => window.DreamBots.act(type, p)'
    await page.evaluate(act, ['answer', {'id': request, 'action': 'always'}])     # asked during a routine: Always allow isn't offered
    assert await page.evaluate(f"{scout}.messages.find(m => m.id === '{request}').state") == 'pending'
    await stream.get_by_role('button', name='Deny').click()
    await stream.get_by_role('button', name='Discard').click()
    before = await page.evaluate(scout + '.instructions')
    await page.evaluate(act, ['answer', {'id': request, 'action': 'allow'}])      # an answered card stays answered
    await page.evaluate(act, ['answer', {'id': change, 'action': 'apply'}])
    assert await stream.locator('.bt-done').all_inner_texts() == ['Discarded', 'Denied']
    assert await page.evaluate(scout + '.instructions') == before and not await page.evaluate(scout + '.resume')
    question = await page.evaluate(scout + ".messages.find(m => m.t === 'choice').id")
    await page.evaluate(act, ['choose', {'id': question, 'i': 3}])                # the question has three options, A to C
    assert await page.evaluate(f"{scout}.messages.find(m => m.id === '{question}').picked") is None
    await page.evaluate(act, ['perm', {'value': 'bogus'}])                        # a level its engine does not have
    assert await page.evaluate(scout + '.permission') == 'accept-edits'
    assert page.trouble == []
