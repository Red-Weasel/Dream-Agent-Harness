"""MCP availability and explicit preset repair, with model-free HTTP fixtures."""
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
        'session_id': 'mcp-a', 'preset': 'Software Development',
        'servers': [{'name': 'rea', 'enabled': True, 'included': False,
                     'state': 'excluded', 'reason': 'Excluded by the session preset.',
                     'discovered_count': 0, 'available_count': 0, 'tools': []}],
    }
    presets = {'active': 'Software Development', 'session': 'Software Development',
               'sha256': 'a' * 64, 'names': ['Default', 'Software Development'],
               'presets': [{'name': 'Default', 'items': None},
                           {'name': 'Software Development', 'items': {'mcp': [], 'plugins': []}}]}
    writes, failures = [], []

    async def route(r):
        assert r.request.headers['x-dream-token'] == server.token
        if r.request.method == 'POST':
            payload = r.request.post_data_json
            writes.append(payload)
            if failures:
                await r.fulfill(status=409, json={'error': failures[0]})
                return
            assert payload == {'op': 'assign', 'preset': presets['active'], 'kind': 'mcp',
                               'item': 'rea', 'on': True, 'sha256': presets['sha256']}
            selected = next(p for p in presets['presets'] if p['name'] == payload['preset'])
            selected['items']['mcp'].append(payload['item'])
            presets['sha256'] = 'b' * 64
        await r.fulfill(json=presets)

    await page.route('**/api/presets', route)
    return server, page, api, url, errors, presets, writes, failures


async def test_explicit_include_keyboard_and_current_session_unchanged(mcp_ui):
    _, page, api, url, errors, _, writes, _ = mcp_ui
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Enabled · saved configuration')
    await expect(row).to_contain_text('Excluded by this session’s preset')
    await expect(row).to_contain_text('0 available · 0 discovered')
    assert writes == []
    await row.get_by_role('button', name='Include in Software Development').focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('#dc-feedback')).to_contain_text('This session is unchanged')
    await expect(row).to_contain_text('This session still excludes the server')
    await expect(row.get_by_role('button')).to_have_count(0)
    assert len(writes) == 1 and api.runtime['mcp']['servers'][0]['included'] is False
    assert all(c['action'] in ('permission_mode_status', 'settings_get') or
               (c['action'] == 'context_management' and c.get('op') == 'status') for c in api.calls)
    assert errors == []


async def test_conflict_and_saved_preset_different_from_session(mcp_ui):
    _, page, _, url, errors, presets, writes, failures = mcp_ui
    presets['active'] = 'Design'
    presets['presets'].append({'name': 'Design', 'items': {'mcp': [], 'plugins': []}})
    failures.append('Preset file changed. Reload before editing.')
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('preset: Software Development')
    await expect(row).to_contain_text('Preset: Design · excluded')
    await row.get_by_role('button', name='Include in Design').click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Preset file changed')
    await expect(row).to_contain_text('Preset: Design · excluded')
    assert writes[0]['preset'] == 'Design' and presets['presets'][-1]['items']['mcp'] == []
    assert errors == []


@pytest.mark.parametrize('state,label', [('connected', 'Connected this session'), ('failed', 'Connection failed'),
                                        ('disabled', 'Disabled for this session'), ('disconnected', 'Disconnected'),
                                        ('not_loaded', 'Not loaded in this session'),
                                        ('unavailable', 'Connected; no tools available in this session')])
async def test_runtime_states_default_and_responsive(mcp_ui, state, label):
    _, page, api, url, errors, presets, writes, _ = mcp_ui
    presets['active'] = 'Default'
    live = api.runtime['mcp']['servers'][0]
    live.update(state=state, included=True, reason='Startup timed out.' if state == 'failed' else '',
                discovered_count=4, available_count=2 if state == 'connected' else 0,
                tools=['rea__inspect', 'rea__search'] if state == 'connected' else [])
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text(label)
    await expect(row).to_contain_text('Preset: Default · included')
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
    assert writes == [] and errors == []


async def test_missing_runtime_and_presets_are_honest_and_retryable(mcp_ui):
    _, page, api, url, errors, _, writes, _ = mcp_ui
    api.runtime.pop('mcp')
    await page.route('**/api/presets', lambda route: route.fulfill(status=503, json={'error': 'Unavailable'}))
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Session availability not verified')
    await expect(row).to_contain_text('Saved preset unavailable')
    await expect(row.get_by_role('button')).to_have_count(0)
    await expect(page.get_by_role('switch', name='rea enabled')).to_be_checked()
    assert writes == [] and errors == []


async def test_session_switch_rejects_late_runtime_read(mcp_ui):
    _, page, api, url, errors, _, _, _ = mcp_ui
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
    api.runtime['mcp'].update(session_id='mcp-b', preset='Default')
    api.runtime['mcp']['servers'][0].update(state='connected', available_count=2, discovered_count=2)
    await page.evaluate("""() => { window.DREAM_SESSION = {...window.DREAM_SESSION,session_id:'mcp-b'};
        window.dispatchEvent(new CustomEvent('dream:session')); }""")
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Connected this session')
    release.set()
    await delivered.wait()
    await expect(row).to_contain_text('Connected this session')
    await expect(row).not_to_contain_text('Excluded by this session’s preset')
    assert errors == []


async def test_late_include_ack_cannot_replace_new_session_view(mcp_ui):
    _, page, api, url, errors, presets, _, _ = mcp_ui
    await open_controls(page, url, 'Extensions')
    started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    response = copy.deepcopy(presets)
    response['presets'][1]['items']['mcp'] = ['rea']

    async def delayed(route):
        if route.request.method != 'POST':
            await route.fallback()
            return
        started.set()
        await release.wait()
        await route.fulfill(json=response)
        delivered.set()

    await page.route('**/api/presets', delayed)
    await page.get_by_role('button', name='Include in Software Development').click()
    await started.wait()
    presets['active'] = 'Default'
    api.runtime['mcp'].update(session_id='mcp-b', preset='Default')
    api.runtime['mcp']['servers'][0].update(state='connected', available_count=2, discovered_count=2)
    await page.evaluate("""() => { window.DREAM_SESSION = {...window.DREAM_SESSION,session_id:'mcp-b'};
        window.dispatchEvent(new CustomEvent('dream:session')); }""")
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Preset: Default · included')
    release.set()
    await delivered.wait()
    await expect(row).to_contain_text('Preset: Default · included')
    await expect(page.locator('#dc-feedback')).not_to_contain_text('rea included')
    assert errors == []


async def test_disabled_preference_requires_separate_enable(mcp_ui):
    _, page, api, url, errors, _, writes, _ = mcp_ui
    api.rows[0].update(enabled=False, default_enabled=False)
    api.runtime['mcp']['servers'][0].update(state='disabled', enabled=False)
    await open_controls(page, url, 'Extensions')
    row = page.get_by_role('region', name='rea availability')
    await expect(row).to_contain_text('Disabled · saved configuration')
    await row.get_by_role('button', name='Include in Software Development').click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Enable the server preference')
    await expect(page.get_by_role('switch', name='rea enabled')).not_to_be_checked()
    assert len(writes) == 1 and not api.rows[0]['enabled']
    assert errors == []
