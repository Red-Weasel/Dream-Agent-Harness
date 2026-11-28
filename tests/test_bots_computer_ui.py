"""Computer client journeys against an explicit fake capability API, no Docker/network."""
import asyncio
import base64
import io
import re

import pytest
from PIL import Image
from playwright.async_api import expect

from test_bots_live import live, create
from test_bots_host import setup
from test_bots_look import browser


@pytest.fixture
async def computer_page(live):
    page = live
    bot = await create(page)
    page.computer_calls = []
    page.computer_failure = None
    page.computer_ttl = 300
    page.acquire_delay = 0
    page.input_delay = 0
    page.computer_viewer = False
    page.viewer_override = None
    page.computer_running = False
    page.status_delay = 0
    page.screen_delay = 0
    page.screen_requests = []
    page.screen_delays = {}
    page.screen_failures = set()
    page.screen_finished = []
    page.status_finished = []
    page.computer_bot = bot
    page.capabilities = {}
    screen = io.BytesIO()
    Image.new('RGB', (1280, 800), '#223344').save(screen, format='PNG')
    async def serve(route):
        req = route.request
        assert req.headers.get('x-dream-token') == page.setup.server.token
        if req.method == 'GET':
            page.screen_requests.append(req.url)
            requested_bot = req.url.split('/api/computer/', 1)[1].split('/', 1)[0]
            delay = page.screen_delays.get(requested_bot, page.screen_delay)
            if delay:
                await asyncio.sleep(delay)
            if page.computer_failure == 'screen' or requested_bot in page.screen_failures:
                await route.fulfill(status=403, json={'error': 'Expired capability'})
            else:
                await route.fulfill(body=screen.getvalue(), content_type='image/png')
            page.screen_finished.append(req.url)
            return
        value = req.post_data_json
        value['_bot'] = req.url.rsplit('/', 1)[-1]
        page.computer_calls.append(value)
        op = value['op']
        if op == 'status':
            if page.computer_failure == 'status':
                await route.fulfill(status=503, json={'error':'Computer unavailable'})
                return
            running = page.computer_running
            if page.status_delay:
                await asyncio.sleep(page.status_delay)
            await route.fulfill(json={'running': running, 'exists': running, 'human_control': False})
            page.status_finished.append(value['_bot'])
            return
        if op == 'start':
            page.computer_running = True
        if page.computer_failure == op:
            await route.fulfill(status=409, json={'error': 'Stop the bot first' if op == 'session' else 'Expired capability'})
            return
        if op in {'input','browser','execute','write','launch'}:
            assert page.capabilities.get(value.get('capability')) is True
        if op == 'input' and page.input_delay:
            await asyncio.sleep(page.input_delay)
        if op == 'release_all':
            page.computer_failure = None
        result = {}
        if op == 'session':
            if value['control'] and page.acquire_delay:
                await asyncio.sleep(page.acquire_delay)
            capability = 'fixture-' + str(len(page.computer_calls))
            page.capabilities[capability] = value['control']
            result = {'capability':capability,'control':value['control'],'expires_in':page.computer_ttl}
            if page.computer_viewer:
                result['viewer'] = page.viewer_override or '/api/computer/' + value['_bot'] + '/view/' + capability
        elif op == 'files':
            result = {'entries':[{'name':'hello.txt','path':'hello.txt','type':'file','size':5}]}
        elif op == 'read':
            result = {'name':'hello.txt','data':base64.b64encode(b'hello').decode(),'mime':'text/plain'}
        elif op == 'execute':
            result = {'stdout':'fixture output','stderr':'','exit_code':0}
        elif op in {'input','browser','execute','write','launch'}:
            assert page.capabilities.get(value.get('capability')) is True
        await route.fulfill(json=result)
    await page.route('**/api/computer/**', serve)
    await page.get_by_role('tab', name='Overview', exact=True).click()
    return page


async def test_overview_sleep_card_never_autostarts_and_has_no_manual_tools(computer_page):
    page = computer_page
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()
    page.push()
    await page.get_by_role('tab', name='Instructions', exact=True).click()
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()
    assert all(c['op'] == 'status' for c in page.computer_calls)
    assert not page.screen_requests
    assert await page.locator('.bt-panel-body .bt-drow > b').all_inner_texts() == [
        'Engine', 'Permission', 'Skills', 'Apps', 'Files', 'Routines']
    for label in ('Computer tools', 'Go to address', 'Text to type', 'Run command', 'Scroll up',
                  'Stop computer', 'Recover control from another window', 'Start / reconnect'):
        await expect(page.get_by_text(label, exact=True)).to_have_count(0)


async def wake(page):
    await page.get_by_role('button', name='Wake computer', exact=True).click()
    await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_visible()
    await expect(page.locator('.bt-computer-screen')).to_be_visible()


async def expand(page):
    await wake(page)
    await page.get_by_role('button', name='Open computer', exact=True).click()
    await expect(page.get_by_role('dialog', name='Scout computer', exact=True)).to_be_visible()


async def control(page):
    await page.get_by_role('button', name='Take control', exact=True).click()
    await expect(page.get_by_role('button', name='Stop controlling and watch', exact=True)).to_be_visible()


async def test_wake_preview_open_watch_and_real_control_input(computer_page):
    page = computer_page
    await wake(page)
    assert [c['op'] for c in page.computer_calls].count('start') == 1
    assert [c['control'] for c in page.computer_calls if c['op'] == 'session'] == [False]
    await page.get_by_role('button', name='Open computer', exact=True).focus()
    await page.keyboard.press('Enter')
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    await expect(dialog).to_be_visible()
    await expect(dialog.get_by_role('button')).to_have_count(3)
    await expect(dialog.get_by_role('button', name='Fit screen', exact=True)).to_be_visible()
    await expect(dialog.get_by_role('button', name='Minimize computer', exact=True)).to_be_visible()
    await expect(dialog.get_by_role('button', name='Take control', exact=True)).to_be_visible()
    await expect(dialog.locator('input,textarea,select,summary')).to_have_count(0)
    screen = dialog.locator('.bt-computer-screen')
    await screen.click()
    await screen.focus()
    await page.keyboard.type('x')
    await page.mouse.wheel(0, 100)
    assert not any(c['op'] == 'input' for c in page.computer_calls)
    await control(page)
    await expect(screen).to_be_visible()
    await screen.click(position={'x':64,'y':40})
    from test_bots_host import eventually
    await eventually(lambda: any(c['op'] == 'input' for c in page.computer_calls))
    event = next(c for c in page.computer_calls if c['op'] == 'input')['events'][0]
    assert event['type'] == 'click' and 0 <= event['x'] < 1280 and 0 <= event['y'] < 800
    await screen.focus()
    await page.keyboard.press('Enter')
    await eventually(lambda: any(c['op']=='input' and c['events']==[{'type':'key','key':'Return'}] for c in page.computer_calls))
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    await page.get_by_role('button', name='Stop controlling and watch', exact=True).click()
    await expect(page.get_by_role('button', name='Take control', exact=True)).to_be_visible()
    assert any(c['op'] in {'release','end_session'} and c.get('capability') == capability for c in page.computer_calls)
    count = len([c for c in page.computer_calls if c['op']=='input'])
    await screen.focus()
    await page.keyboard.type('y')
    assert len([c for c in page.computer_calls if c['op']=='input']) == count


@pytest.mark.parametrize('close', ['minimize', 'escape'])
async def test_expanded_close_releases_and_returns_preview(computer_page, close):
    page = computer_page
    await expand(page)
    await control(page)
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    if close == 'minimize':
        await page.get_by_role('button', name='Minimize computer', exact=True).click()
    else:
        await page.keyboard.press('Escape')
    await expect(page.get_by_role('dialog')).to_have_count(0)
    await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_visible()
    assert any(c['op'] == 'end_session' and c.get('capability') == capability for c in page.computer_calls)
    assert not any(c['op'] in {'stop','release_all'} for c in page.computer_calls)


async def test_expanded_keyboard_focus_scale_and_narrow_render(computer_page):
    page = computer_page
    await expand(page)
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    for width,height in [(1440,1000),(390,900)]:
        await page.set_viewport_size({'width':width,'height':height})
        await page.locator('.bt-computer-screen').evaluate('n=>n.decode()')
        await page.screenshot(path=f'/tmp/dream322-expanded-{width}.png')
        assert await dialog.evaluate('n=>n.scrollWidth <= n.clientWidth + 1')
        size = await page.locator('.bt-computer-screen').bounding_box()
        assert abs(size['width']/size['height'] - 1280/800) < .02
        surface = await page.locator('.bt-computer-viewport').bounding_box()
        assert abs(size['width'] - min(surface['width'], surface['height'] * 1280 / 800)) < 2
        before = len(page.computer_calls)
        await page.get_by_role('button', name='Fit screen', exact=True).click()
        assert not any(c['op'] in {'input', 'resize', 'start'} for c in page.computer_calls[before:])
        await page.get_by_role('button', name='Minimize computer', exact=True).focus()
        await page.keyboard.press('Shift+Tab')
        assert await page.evaluate("!!document.activeElement.closest('dialog')")
    await page.keyboard.press('Escape')
    for width,height in [(1440,1000),(390,900)]:
        await page.set_viewport_size({'width':width,'height':height})
        await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_visible()
        await page.locator('.bt-panel-body').evaluate('n=>n.scrollTop=0')
        bounds = await page.locator('.bt-computer-screen').bounding_box()
        assert bounds['y'] >= 0 and bounds['y'] + bounds['height'] <= height
        await page.screenshot(path=f'/tmp/dream322-preview-{width}.png')
        assert await page.locator('.bt-panel').evaluate('n=>n.scrollWidth <= n.clientWidth + 1')


async def test_failed_takeover_is_not_replayed_or_stolen(computer_page):
    page = computer_page
    await expand(page)
    page.computer_failure = 'session'
    await page.get_by_role('button', name='Take control', exact=True).click()
    await expect(page.locator('.bt-computer [role=alert]')).to_contain_text('Stop the bot first')
    page.push()
    assert len([c for c in page.computer_calls if c['op']=='session' and c['control']]) == 1
    assert not any(c['op']=='release_all' for c in page.computer_calls)
    await page.locator('.bt-computer-screen').focus()
    await page.keyboard.type('x')
    assert not any(c['op']=='input' for c in page.computer_calls)


async def test_close_during_takeover_revokes_late_grant(computer_page):
    page = computer_page
    await expand(page)
    page.acquire_delay = .35
    await page.get_by_role('button', name='Take control', exact=True).click()
    await page.get_by_role('button', name='Minimize computer', exact=True).click()
    from test_bots_host import eventually
    await eventually(lambda: any(page.capabilities.values()))
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    await eventually(lambda: any(c['op']=='end_session' and c.get('capability')==capability for c in page.computer_calls))
    await expect(page.get_by_role('dialog')).to_have_count(0)
    assert not any(c['op']=='input' for c in page.computer_calls)


async def test_screen_failure_revokes_control_and_requires_explicit_retry(computer_page):
    page = computer_page
    await expand(page)
    await control(page)
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    page.computer_failure = 'screen'
    await expect(page.locator('.bt-computer [role=alert]')).to_contain_text('Screen unavailable', timeout=4000)
    from test_bots_host import eventually
    await eventually(lambda: any(c['op']=='end_session' and c.get('capability')==capability for c in page.computer_calls))
    sessions = len([c for c in page.computer_calls if c['op']=='session'])
    page.push()
    await page.keyboard.type('not sent')
    assert not any(c['op']=='input' for c in page.computer_calls)
    assert len([c for c in page.computer_calls if c['op']=='session']) == sessions
    await page.get_by_role('button', name='Minimize computer', exact=True).click()
    page.computer_failure = None
    await page.get_by_role('button', name='Retry computer', exact=True).click()
    await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_visible()
    assert [c for c in page.computer_calls if c['op']=='session'][-1]['control'] is False
    assert len([c for c in page.computer_calls if c['op']=='start']) == 1


async def test_expiry_requires_explicit_reconnect_without_start(computer_page):
    page = computer_page
    await expand(page)
    page.computer_ttl = .1
    await control(page)
    await expect(page.locator('.bt-computer [role=status]')).to_contain_text('expired', timeout=4000)
    await page.get_by_role('button', name='Minimize computer', exact=True).click()
    page.computer_ttl = 300
    await page.get_by_role('button', name='Retry computer', exact=True).click()
    await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_visible()
    assert len([c for c in page.computer_calls if c['op']=='start']) == 1


async def test_rapid_keyboard_is_ordered_and_failed_input_not_replayed(computer_page):
    page = computer_page
    await expand(page)
    await control(page)
    page.input_delay = .04
    await page.locator('.bt-computer-screen').focus()
    await page.keyboard.type('abc123')
    from test_bots_host import eventually
    await eventually(lambda: len([c for c in page.computer_calls if c['op']=='input']) == 6)
    assert [c['events'][0]['text'] for c in page.computer_calls if c['op']=='input'] == list('abc123')
    page.computer_failure = 'input'
    await page.keyboard.type('xyz')
    await expect(page.locator('.bt-computer [role=alert]')).to_contain_text('Expired capability')
    page.push()
    assert len([c for c in page.computer_calls if c['op']=='input']) == 7


@pytest.mark.parametrize('release', ['watch', 'iframe_escape'])
async def test_same_origin_viewer_only_gets_control_after_grant(computer_page, release):
    page = computer_page
    page.computer_viewer = True
    async def viewer(route):
        assert 'token=' in route.request.url
        await route.fulfill(content_type='text/html',body='<p>Private RFB fixture</p><canvas tabindex="0"></canvas>')
    await page.route('**/api/computer/*/view/*', viewer)
    await expand(page)
    iframe = page.locator('.bt-computer-remote')
    await expect(iframe).to_be_hidden()
    await control(page)
    await expect(iframe).to_be_visible()
    await expect(page.frame_locator('.bt-computer-remote').get_by_text('Private RFB fixture')).to_be_visible()
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    assert capability in await iframe.get_attribute('src')
    if release == 'watch':
        await page.get_by_role('button', name='Stop controlling and watch', exact=True).click()
    else:
        canvas = page.frame_locator('.bt-computer-remote').locator('canvas')
        await canvas.focus()
        await canvas.press('Escape')
        await expect(page.get_by_role('dialog')).to_have_count(0)
    await expect(iframe).to_be_hidden()
    await expect(iframe).not_to_have_attribute('src', re.compile('.+'))
    assert any(c['op'] in {'release','end_session'} and c.get('capability')==capability for c in page.computer_calls)


async def test_navigation_releases_control_and_stale_grant_cannot_cross_bots(computer_page):
    page = computer_page
    await expand(page)
    page.acquire_delay = .35
    await page.get_by_role('button', name='Take control', exact=True).click()
    # Model a normal incoming selection change while the grant request is in flight.
    other = page.setup.store.create('Other bot', '', 'claude')
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'bot',id})", other.id)
    from test_bots_host import eventually
    await eventually(lambda: any(page.capabilities.values()))
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    await eventually(lambda: any(c['op']=='end_session' and c.get('capability')==capability for c in page.computer_calls))
    await expect(page.get_by_role('dialog')).to_have_count(0)
    assert not any(c['op']=='input' for c in page.computer_calls)


@pytest.mark.parametrize('viewer_path', ['https://outside.invalid/view/cap', '/api/computer/other-bot/view/cap'])
async def test_untrusted_viewer_never_loads_or_receives_token(computer_page, viewer_path):
    page = computer_page
    await expand(page)
    page.computer_viewer = True
    page.viewer_override = viewer_path
    escaped = []
    async def outside(route):
        escaped.append(route.request.url)
        await route.abort()
    await page.route('https://outside.invalid/**', outside)
    await control_or_error(page)
    assert not escaped
    await expect(page.locator('.bt-computer-remote')).to_be_hidden()
    await expect(page.locator('.bt-computer-remote')).not_to_have_attribute('src', re.compile('.+'))
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    from test_bots_host import eventually
    await eventually(lambda: any(c['op']=='end_session' and c.get('capability')==capability for c in page.computer_calls))


async def control_or_error(page):
    await page.get_by_role('button', name='Take control', exact=True).click()
    await expect(page.locator('.bt-computer [role=alert]')).to_contain_text('Invalid computer viewer')


async def test_failed_wake_requires_read_reconciliation_without_replay(computer_page):
    page = computer_page
    page.computer_failure = 'start'
    await page.get_by_role('button', name='Wake computer', exact=True).click()
    await expect(page.locator('.bt-computer [role=alert]')).not_to_be_empty()
    page.push()
    assert len([c for c in page.computer_calls if c['op']=='start']) == 1
    assert not any(c['op']=='session' for c in page.computer_calls)
    # A start might have reached the server even when its response was lost.
    page.computer_failure = None
    await page.get_by_role('button', name='Retry computer', exact=True).click()
    await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_visible()
    assert len([c for c in page.computer_calls if c['op']=='start']) == 1
    assert [c['control'] for c in page.computer_calls if c['op']=='session'] == [False]


async def test_stale_status_after_bot_selection_cannot_wake_old_bot(computer_page):
    page = computer_page
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()
    other = page.setup.store.create('Other bot', '', 'claude')
    page.push()
    await page.get_by_role('tab', name='Instructions', exact=True).click()
    page.status_delay = .3
    page.computer_running = True
    before = len(page.computer_calls)
    await page.get_by_role('tab', name='Overview', exact=True).click()
    from test_bots_host import eventually
    await eventually(lambda: any(c['op']=='status' for c in page.computer_calls[before:]))
    page.computer_running = False
    page.status_delay = 0
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", other.id)
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await expect(page.get_by_role('region', name='Other bot computer', exact=True)).to_be_visible()
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()
    await eventually(lambda: page.status_finished.count(page.computer_bot.id) >= 2)
    assert not any(c['op'] in {'start','session'} for c in page.computer_calls)
    await expect(page.get_by_role('region', name='Scout computer', exact=True)).to_have_count(0)


async def test_stale_screen_error_cannot_replace_another_bots_preview(computer_page):
    page = computer_page
    await wake(page)
    page.screen_delays[page.computer_bot.id] = .5
    page.screen_failures.add(page.computer_bot.id)
    request_count = len(page.screen_requests)
    from test_bots_host import eventually
    await eventually(lambda: len(page.screen_requests) > request_count)
    pending_url = page.screen_requests[-1]
    other = page.setup.store.create('Other bot', '', 'claude')
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", other.id)
    await page.get_by_role('tab', name='Overview', exact=True).click()
    region = page.get_by_role('region', name='Other bot computer', exact=True)
    await expect(region.locator('.bt-computer-screen')).to_be_visible()
    await eventually(lambda: pending_url in page.screen_finished)
    await expect(region.get_by_role('alert')).to_be_hidden()
    await expect(region.locator('.bt-computer-screen')).to_be_visible()
    await expect(page.get_by_role('region', name='Scout computer', exact=True)).to_have_count(0)
    assert len([c for c in page.computer_calls if c['op']=='start']) == 1


async def test_navigation_from_granted_control_releases_only_own_capability(computer_page):
    page = computer_page
    await expand(page)
    await control(page)
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    other = page.setup.store.create('Other bot', '', 'claude')
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", other.id)
    await expect(page.get_by_role('dialog')).to_have_count(0)
    from test_bots_host import eventually
    await eventually(lambda: any(c['op']=='end_session' and c.get('capability')==capability for c in page.computer_calls))
    assert not any(c['op'] in {'stop', 'release_all'} for c in page.computer_calls)
    await page.keyboard.type('not sent')
    assert not any(c['op']=='input' for c in page.computer_calls)
