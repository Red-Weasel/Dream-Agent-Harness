"""Companion upgrade journeys in private browser/desktop fixtures; no model calls."""
import importlib.util
import shutil
from pathlib import Path

import pytest
from playwright.async_api import expect

from test_bots_host import setup, eventually  # noqa: F401
from test_bots_live import live, create, panel  # noqa: F401
from test_bots_look import browser, open_page, wait_for_pictures  # noqa: F401
from test_chat_webkit import desktop  # noqa: F401
from test_sleepwalk_ui import studio  # noqa: F401
from test_bots_computer_ui import computer_page, control, expand  # noqa: F401
from test_bots_apps_connections_ui import connections  # noqa: F401

SHOTS = Path('/tmp/dream-companion-upgrade-qa')


@pytest.mark.skipif(importlib.util.find_spec('gi') is None or shutil.which('broadwayd') is None,
                    reason='System GTK/WebKit required')
async def test_sleepwalk_editor_native_webkit(studio, desktop):
    _, wk, _, _ = desktop
    SHOTS.mkdir(exist_ok=True)
    await wk.js("document.getElementById('dream-nav-sleepwalk').click()")
    await wk.wait("!!document.querySelector('#dream-sleepwalk-page .sw-template')")
    await wk.js("[...document.querySelectorAll('#dream-sleepwalk-page button')].find(b=>b.textContent==='New automation').click()")
    await wk.wait("!!document.querySelector('#sw-editor[open]')")
    for width, height in [(1100, 800), (1100, 620)]:
        await wk.call('resize', width=width, height=height)
        await wk.wait("document.querySelector('#sw-editor .sw-dialog-body').clientHeight > 200")
        geometry = await wk.js("""(() => {
          const d=document.querySelector('#sw-editor'), b=d.querySelector('.sw-dialog-body'),
            f=d.querySelector('.sw-dialog-foot'), box=n=>{const r=n.getBoundingClientRect();return {top:r.top,bottom:r.bottom,height:r.height}};
          return {dialog:box(d),body:box(b),footer:box(f),viewport:innerHeight,overflow:d.scrollWidth>d.clientWidth};
        })()""")
        assert geometry['body']['height'] >= 200, geometry
        assert geometry['body']['bottom'] <= geometry['footer']['top'] + 1, geometry
        assert geometry['footer']['bottom'] <= geometry['viewport'], geometry
        assert not geometry['overflow'], geometry
        await wk.js("document.querySelector('#sw-editor .sw-dialog-body').scrollTop=10000")
        assert await wk.js("document.querySelector('#sw-editor .sw-dialog-body').scrollTop > 0")
        await wk.call('snapshot', path=str(SHOTS / f'sleepwalk-webkit-{height}.png'))
    await wk.js("[...document.querySelectorAll('#sw-editor button')].find(b=>b.textContent==='Cancel').click()")
    assert not await wk.js("document.querySelector('#sw-editor').open")


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_bounded_group_messages_clouds_and_resize(browser, width, height):
    page = await open_page(browser, '?group=launch', (width, height))
    await wait_for_pictures(page)
    messages = page.locator('.bt-msg.assistant')
    assert await messages.count() >= 2
    boxes = await messages.evaluate_all("""ns=>ns.map(n=>{
      const r=n.getBoundingClientRect(),a=n.querySelector('.bt-pic').getBoundingClientRect();
      return {x:r.x,right:r.right,width:r.width,avatar:a.width,lean:n.classList.contains('leaning-right')};
    })""")
    assert all(b['width'] <= 680 and b['right'] <= width for b in boxes), boxes
    assert [b['lean'] for b in boxes] == [bool(i % 2) for i in range(len(boxes))]
    assert all(b['avatar'] >= (44 if width < 480 else 58) for b in boxes)
    SHOTS.mkdir(exist_ok=True)
    await page.screenshot(path=str(SHOTS / f'group-{width}.png'))
    await page.evaluate("DreamBots.act('select',{kind:'bot',id:'scout'}); DreamBots.act('panel',{view:'home'})")
    await expect(page.locator('.bt-companion-picture > .bt-pic')).to_be_visible()
    assert (await page.locator('.bt-companion-picture > .bt-pic').bounding_box())['width'] >= 132
    badge = await page.locator('.bt-companion-picture > .bt-pic .bt-flag').bounding_box()
    assert badge['width'] == badge['height'] == 12
    if width == 1440:
        grip = page.get_by_role('separator', name='Resize details')
        before = (await page.locator('#bt-panel').bounding_box())['width']
        await grip.focus()
        await page.keyboard.press('ArrowLeft')
        after = (await page.locator('#bt-panel').bounding_box())['width']
        assert after > before
        bounds = await grip.bounding_box()
        await page.mouse.move(bounds['x'] + bounds['width']/2, bounds['y'] + 100)
        await page.mouse.down()
        await page.mouse.move(bounds['x'] - 60, bounds['y'] + 100)
        await page.mouse.up()
        assert (await page.locator('#bt-panel').bounding_box())['width'] > after
    await page.emulate_media(reduced_motion='reduce')
    assert await page.locator('.bt-companion-picture > .bt-pic img').evaluate("n=>getComputedStyle(n).animationName") == 'none'
    await page.screenshot(path=str(SHOTS / f'details-{width}.png'))
    assert page.trouble == []


async def test_identity_and_group_instructions_persist_with_failed_save_retry(live):
    page = live
    bot = await create(page)
    await panel(page, 'home')
    await page.get_by_role('button', name='Edit name and title', exact=True).click()
    dialog = page.get_by_role('dialog', name='Edit name and title', exact=True)
    await dialog.get_by_label('Name', exact=True).fill('Nova')
    await dialog.get_by_label('Title', exact=True).fill('Research and creative intelligence')
    page.fail_action = 'identity-save'
    await dialog.get_by_role('button', name='Save changes', exact=True).click()
    await expect(dialog.get_by_role('alert')).to_contain_text('Your entries are kept')
    assert page.setup.store.get(bot.id).name == 'Scout'
    await expect(dialog.get_by_label('Title', exact=True)).to_have_value('Research and creative intelligence')
    page.fail_action = None
    await dialog.get_by_role('button', name='Save changes', exact=True).click()
    await expect(dialog).to_have_count(0)
    saved = page.setup.store.get(bot.id)
    assert saved.name == 'Nova' and saved.label == 'Research and creative intelligence'
    assert saved.id == bot.id
    other = page.setup.store.create('Writer', '', 'claude')
    group = page.setup.host.create_group('Launch', [bot.id, other.id])
    page.push()
    await page.evaluate("id=>DreamBots.act('select',{kind:'group',id})", group)
    await panel(page, 'home')
    await page.get_by_role('button', name='Edit group', exact=True).click()
    dialog = page.get_by_role('dialog', name='Group settings', exact=True)     # its Instructions tab opens first
    instructions = 'Prepare the release. Introduce yourselves in 2–3 sentences.'
    await dialog.get_by_label('Group purpose and instructions').fill(instructions)
    await dialog.get_by_role('button', name='Save changes', exact=True).click()
    await expect(dialog).to_have_count(0)
    saved_group = next(g for g in page.setup.host.snapshot()['groups'] if g['id'] == group)
    assert saved_group['instructions'] == instructions
    assert saved_group['members'] == [bot.id, other.id]
    await page.get_by_role('button', name='Edit group', exact=True).click()
    await expect(page.get_by_label('Group purpose and instructions')).to_have_value(instructions)


@pytest.mark.parametrize('viewer_mode', [False, True], ids=['screenshot', 'iframe'])
async def test_expanded_computer_fills_view_and_minimizes_without_stopping(computer_page, viewer_mode):
    page = computer_page
    page.computer_viewer = viewer_mode
    if viewer_mode:
        async def viewer(route):
            await route.fulfill(content_type='text/html', body='<p>Private desktop viewer fixture</p>')
        await page.route('**/api/computer/*/view/*', viewer)
    await expand(page)      # Wake computer, then Open computer: the panel's current flow
    dialog = page.get_by_role('dialog')
    await expect(dialog).to_be_visible()
    SHOTS.mkdir(exist_ok=True)
    screen = page.locator('.bt-computer-remote' if viewer_mode else '.bt-computer-screen')
    if viewer_mode:
        await control(page)         # the live viewer is shown only once control is granted
    await expect(screen).to_be_visible()
    if viewer_mode:
        await expect(page.frame_locator('.bt-computer-remote').get_by_text('Private desktop viewer fixture')).to_be_visible()
    for width, height in [(1440, 900), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        bounds = await dialog.bounding_box()
        assert bounds['width'] >= width * .90 and bounds['height'] >= height * .90, bounds
        for part in [screen, page.get_by_role('button', name='Fit screen', exact=True),
                     page.get_by_role('button', name='Minimize computer', exact=True)]:
            box = await part.bounding_box()
            assert box and box['width'] > 0 and box['height'] > 0, box
            assert box['x'] >= 0 and box['y'] >= 0, box
            assert box['x'] + box['width'] <= width + 1, box
            assert box['y'] + box['height'] <= height + 1, box
        screen_box = await screen.bounding_box()
        assert screen_box['height'] >= 100, screen_box
        if not viewer_mode:
            assert abs(screen_box['width'] / screen_box['height'] - 1.6) < .02, screen_box
        assert await dialog.evaluate('n=>n.scrollHeight<=n.clientHeight+1 && n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path=str(SHOTS / f'computer-expanded-{width}-{"iframe" if viewer_mode else "screenshot"}.png'))
    await page.get_by_role('button', name='Minimize computer', exact=True).click()
    await expect(dialog).to_have_count(0)
    assert not any(c['op'] == 'stop' for c in page.computer_calls)


async def test_google_catalog_explains_setup_before_connection(connections, monkeypatch):
    page = connections.page
    from dream.bots.google_connections import catalog, setup_guide
    existing = page.setup.host._apps
    page.setup.host._apps = lambda: {**existing(), 'catalog': [
        {**row, 'guide': setup_guide(row['id'])} for row in catalog()]}
    connections.push()
    await page.get_by_role('button', name='Close settings', exact=True).click()
    await page.evaluate("DreamBots.act('prefs', {view:'apps'})")
    guides = page.locator('details.bt-app-setup-guides')          # folded under one line until asked for
    await guides.locator('summary').click()
    await expect(guides.get_by_role('button', name='Gmail setup guide', exact=True)).to_be_visible()
    await expect(guides.get_by_role('button', name='Google Calendar setup guide', exact=True)).to_be_visible()
    await expect(guides.locator('img')).to_have_count(2)
    SHOTS.mkdir(exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'google-setup-cards-1440.png'))
    await guides.get_by_role('button', name='Gmail setup guide', exact=True).click()
    guide = page.get_by_role('dialog', name='Gmail setup guide', exact=True)
    await expect(guide).to_contain_text('Direct Google sign-in is not available in Dream yet.')
    await expect(guide).to_contain_text('This guide does not connect an account')
    await page.screenshot(path=str(SHOTS / 'gmail-setup-guide-1440.png'))
    await guide.get_by_role('button', name='Close', exact=True).click()
    await page.get_by_role('button', name='Add an MCP server', exact=True).click()
    dialog = page.get_by_role('dialog', name='Add an MCP server', exact=True)
    await dialog.get_by_label('Server ID', exact=True).fill('gmail')
    await dialog.get_by_label('Transport', exact=True).select_option('http')
    await dialog.get_by_label('Endpoint URL', exact=True).fill('https://gmail.com')
    # Exercise the real host -> validation path. Publication is forbidden even if
    # validation regresses, so this negative journey cannot change connection state.
    import copy
    from unittest.mock import AsyncMock
    from dream.bots import apps
    before = copy.deepcopy(connections.rows)
    publish = AsyncMock(side_effect=AssertionError('Invalid website must not reach publication'))
    monkeypatch.setattr(apps, 'add_connection', publish)
    page.setup.server.on_act = page.setup.host.act
    await dialog.get_by_role('button', name='Add server', exact=True).click()
    await expect(dialog.get_by_role('alert')).to_contain_text('Google website, not an MCP endpoint')
    await expect(dialog.get_by_role('alert')).to_contain_text('Open the Gmail or Google Calendar setup guide')
    await expect(dialog.get_by_label('Server ID', exact=True)).to_have_value('gmail')
    await expect(dialog.get_by_label('Endpoint URL', exact=True)).to_have_value('https://gmail.com')
    assert connections.rows == before
    publish.assert_not_called()
    await page.screenshot(path=str(SHOTS / 'gmail-website-error-1440.png'))
