"""MCP availability in Settings, with model-free HTTP fixtures. Skill presets are gone (DREAM-818): the row says what
is saved and what this session has, and offers nothing about a preset."""
import asyncio
import copy
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_studio_controls import controls as _controls, extension, open_controls

controls = _controls


@pytest.fixture
async def mcp_ui(controls):
    server, page, api, url, errors = controls
    server._session_source['session_id'] = 'mcp-a'
    api.rows = [extension('rea', 'mcp')]
    api.runtime['mcp'] = {
        'session_id': 'mcp-a',
        'servers': [{'name': 'rea', 'enabled': True,
                     'state': 'failed', 'reason': 'Startup timed out.',
                     'discovered_count': 0, 'available_count': 0, 'tools': []}],
    }
    preset_requests = []

    async def route(r):
        preset_requests.append(r.request.method)
        await r.fulfill(status=404, json={'error': 'Not found'})

    await page.route('**/api/presets', route)
    return server, page, api, url, errors, preset_requests


async def test_the_row_says_nothing_about_a_preset_and_never_asks_for_one(mcp_ui):
    _, page, api, url, errors, preset_requests = mcp_ui
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Enabled · saved configuration')
    await expect(row).to_contain_text('Connection failed')
    await expect(row).to_contain_text('0 available · 0 discovered')
    await expect(row).not_to_contain_text('reset')              # Preset, preset
    await expect(row).not_to_contain_text('New sessions')
    await expect(row.get_by_role('button')).to_have_count(0)
    assert await row.locator('dt').all_text_contents() == ['Preference', 'This session', 'Tools']
    assert all(c['action'] in ('permission_mode_status', 'settings_get') or
               (c['action'] == 'context_management' and c.get('op') == 'status') for c in api.calls)
    assert preset_requests == [] and errors == []


@pytest.mark.parametrize('state,label', [('connected', 'Connected this session'), ('failed', 'Connection failed'),
                                        ('disabled', 'Disabled for this session'), ('disconnected', 'Disconnected'),
                                        ('not_loaded', 'Not loaded in this session'),
                                        ('unavailable', 'Connected; no tools available in this session')])
async def test_runtime_states_and_responsive(mcp_ui, state, label):
    _, page, api, url, errors, preset_requests = mcp_ui
    live = api.runtime['mcp']['servers'][0]
    live.update(state=state, reason='Startup timed out.' if state == 'failed' else '',
                discovered_count=4, available_count=2 if state == 'connected' else 0,
                tools=['rea__inspect', 'rea__search'] if state == 'connected' else [])
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text(label)
    await expect(row.get_by_role('button')).to_have_count(0)
    if state == 'connected':
        await row.locator('summary').click()
        await expect(row).to_contain_text('rea__inspect')
    if state == 'failed':
        await expect(row).to_contain_text('Startup timed out.')
    if state == 'unavailable':
        await expect(row).to_contain_text('0 available · 4 discovered')
        await expect(row).not_to_contain_text('Session availability not verified')
    for width in (1280, 390):
        await page.set_viewport_size({'width': width, 'height': 900})
        assert await row.evaluate('(e) => e.scrollWidth <= e.clientWidth')
        box = await row.bounding_box()
        assert box['x'] >= 0 and box['x'] + box['width'] <= width
        if state == 'connected':
            folder = Path('/tmp/dream397-ui')
            folder.mkdir(exist_ok=True)
            await page.screenshot(path=str(folder / f'mcp-{width}.png'))
    assert preset_requests == [] and errors == []


async def test_missing_runtime_is_honest(mcp_ui):
    _, page, api, url, errors, preset_requests = mcp_ui
    api.runtime.pop('mcp')
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Session availability not verified')
    await expect(row).to_contain_text('Connection status is unavailable')
    await expect(row.get_by_role('button')).to_have_count(0)
    await expect(page.get_by_role('switch', name='rea enabled')).to_be_checked()
    assert preset_requests == [] and errors == []


async def test_session_switch_rejects_late_runtime_read(mcp_ui):
    _, page, api, url, errors, _ = mcp_ui
    await open_controls(page, url, 'Extensions')
    started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    old = copy.deepcopy(api.runtime)

    async def delayed(route):
        if not started.is_set():
            started.set()
            await release.wait()
            await route.fulfill(json=old)
            delivered.set()
        else:
            await route.fulfill(json=api.runtime)

    await page.route('**/api/runtime', delayed)
    await page.get_by_role('button', name='Refresh controls').click()
    await started.wait()
    api.runtime['mcp'].update(session_id='mcp-b')
    api.runtime['mcp']['servers'][0].update(state='connected', reason='', available_count=2, discovered_count=2)
    await page.evaluate("""() => { window.DREAM_SESSION = {...window.DREAM_SESSION,session_id:'mcp-b'};
        window.dispatchEvent(new CustomEvent('dream:session')); }""")
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Connected this session')
    release.set()
    await delivered.wait()
    await expect(row).to_contain_text('Connected this session')
    await expect(row).not_to_contain_text('Connection failed')
    assert errors == []


async def test_a_disabled_preference_is_shown_as_saved_and_disabled_for_the_session(mcp_ui):
    _, page, api, url, errors, preset_requests = mcp_ui
    api.rows[0].update(enabled=False, default_enabled=False)
    api.runtime['mcp']['servers'][0].update(state='disabled', enabled=False, reason='')
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Disabled · saved configuration')
    await expect(row).to_contain_text('Disabled for this session')
    await expect(row.get_by_role('button')).to_have_count(0)
    await expect(page.get_by_role('switch', name='rea enabled')).not_to_be_checked()
    assert preset_requests == [] and not api.rows[0]['enabled']
    assert errors == []
