"""Sleepwalk catalog journeys use routed fixtures, never a provider or runner."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import async_playwright, expect

STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'


@pytest.fixture
async def sleepwalk_picker():
    state = SimpleNamespace(writes=[], catalogs=[], errors=[], gate=None, catalog_state='ready')
    choices = [{'key': key, 'label': key, 'available': True, 'isolated': key != 'gemini',
                'models': [{'id': key + '-bundled', 'efforts': ['high', 'ultra']}],
                'efforts': ['high', 'ultra']} for key in ['codex', 'anthropic', 'openai', 'gemini']]
    saved = {'id': 'saved', 'title': 'Saved automation', 'icon': 'spark', 'instructions': 'Keep the original instructions.',
             'enabled': False, 'triggers': [{'every': 'day', 'at': '08:00'}], 'attachments': [],
             'runner': {'provider': 'codex', 'model': 'saved-removed', 'effort': 'ultra'}}
    overview = {'automations': [saved], 'runners': choices, 'templates': [], 'icons': ['spark'],
                'connectors': [], 'problems': [], 'background': 'unavailable',
                'default_runner': {'provider': 'codex', 'model': 'codex-bundled', 'effort': 'high'}}
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        page = state.page = await browser.new_page(viewport={'width': 1100, 'height': 900})
        page.set_default_timeout(4000)
        page.on('pageerror', lambda error: state.errors.append(str(error)))
        async def route(route):
            request = route.request
            url = urlparse(request.url)
            if url.path == '/':
                await route.fulfill(content_type='text/html', body='''<!doctype html><html><head><style>
                  :root{--sans:Arial,sans-serif;--bg:#111;--bg2:#191919;--raised:#242424;--fg:#ededed;--dim:#aaa8a4;--faint:#aaa8a4;--line:#373737;--line-strong:#555}
                  body{margin:0;font:14px Arial;background:var(--bg);color:var(--fg)}
                  button,input,textarea,select{font:inherit;color:var(--fg);background:var(--raised);border:1px solid var(--line);padding:7px;box-sizing:border-box}button{cursor:pointer}
                  </style></head><body><div class="split"></div><script>const TOKEN='fixture-token',COMPANION=true;window.DREAM_SESSION={session_id:'fixture'};</script></body></html>''')
            elif url.path == '/api/model-catalog':
                values = request.post_data_json if request.method == 'POST' else {
                    key: value[0] for key, value in parse_qs(url.query).items()}
                state.catalogs.append((request.method, values, request.headers.get('x-dream-token')))
                if values['provider'] == 'codex' and state.gate:
                    await state.gate.wait()
                await route.fulfill(json={'ok': True, 'result': {**values, 'state': state.catalog_state,
                    'models': [{'id': values['provider'] + '-reported', 'label': values['provider'] + ' reported model',
                                'efforts': ['low', 'high'], 'catalog_source': 'provider_fixture',
                                'catalog_freshness': 'current', 'availability_checked': True, 'capability_status': 'reported'}],
                    'error': 'Fixture catalog unavailable' if state.catalog_state == 'unavailable' else ''}})
            elif url.path == '/api/sleepwalk':
                await route.fulfill(json=overview)
            elif url.path == '/api/sleepwalk/runs':
                await route.fulfill(json={'runs': [], 'problems': []})
            elif url.path == '/api/sleepwalk/save':
                state.writes.append(request.post_data_json)
                await route.fulfill(json={'automation': request.post_data_json['automation']})
            else:
                state.errors.append('Unexpected request: ' + url.path)
                await route.abort()
        await page.route('**/*', route)
        await page.goto('http://sleepwalk.test/')
        for name in ['library.css', 'sleepwalk.css', 'chat-workbench.css']:
            await page.add_style_tag(path=str(STATIC / name))
        for name in ['model-catalog.js', 'sleepwalk.js']:
            await page.add_script_tag(path=str(STATIC / name))
        await page.evaluate("document.documentElement.dataset.dreamView='sleepwalk'")
        await expect(page.get_by_role('heading', name='Saved automation')).to_be_visible()
        yield state
        assert not state.errors
        await browser.close()


@pytest.mark.parametrize('width', [1100, 390])
async def test_new_runner_uses_native_catalog_without_autofill_and_saves_only_explicitly(sleepwalk_picker, width):
    state, page = sleepwalk_picker, sleepwalk_picker.page
    await page.set_viewport_size({'width': width, 'height': 900})
    await page.get_by_role('button', name='New automation').click()
    editor = page.get_by_role('dialog', name='Automation editor')
    model, effort = editor.get_by_role('combobox', name='Model', exact=True), editor.get_by_role('combobox', name='Effort', exact=True)
    await expect(model.locator('option[value="codex-reported"]')).to_have_count(1)
    await expect(model).to_have_value('')
    await expect(effort).to_have_value('')
    await expect(model.locator('option[value="codex-bundled"]')).to_have_count(0)
    await editor.get_by_role('combobox', name='Runner').focus()
    await page.keyboard.press('Tab')
    await expect(model).to_be_focused()
    await model.select_option('codex-reported')
    await effort.select_option('high')
    await editor.get_by_role('combobox', name='Runner').select_option('anthropic')
    await expect(model.locator('option[value="anthropic-reported"]')).to_have_count(1)
    await expect(model).to_have_value('codex-reported')
    await expect(effort).to_have_value('high')
    assert await model.locator('option:checked').evaluate('n=>n.disabled')
    assert await effort.locator('option:checked').evaluate('n=>n.disabled')
    assert all(values['transport'] == 'native' for _, values, _ in state.catalogs)
    await model.select_option('anthropic-reported')
    await expect(effort).to_have_value('')
    await effort.select_option('low')
    await editor.get_by_label('Automation name').fill('Explicit fixture')
    await editor.get_by_label('Instructions').fill('Read fixture notes.')
    assert not state.writes
    await model.scroll_into_view_if_needed()
    assert await editor.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path=f'/tmp/dream423-sleepwalk-{width}.png')
    await editor.get_by_role('button', name='Save', exact=True).click()
    await expect(editor).to_be_hidden()
    assert state.writes[-1]['automation']['runner'] == {'provider': 'anthropic', 'model': 'anthropic-reported', 'effort': 'low'}


async def test_catalog_failure_and_refresh_preserve_saved_selection_and_block_unsupported_effort(sleepwalk_picker):
    state, page = sleepwalk_picker, sleepwalk_picker.page
    state.catalog_state = 'unavailable'
    await page.locator('.sw-card', has_text='Saved automation').get_by_role('button', name='Edit').click()
    editor = page.get_by_role('dialog', name='Automation editor')
    model, effort = editor.get_by_role('combobox', name='Model', exact=True), editor.get_by_role('combobox', name='Effort', exact=True)
    await expect(editor.locator('.model-catalog-status')).to_contain_text('Fixture catalog unavailable')
    await expect(model).to_have_value('saved-removed')
    await expect(effort).to_have_value('ultra')
    await editor.get_by_label('Instructions').fill('Keep this edited draft.')
    await editor.get_by_role('button', name='Save', exact=True).click()
    assert not state.writes
    await expect(editor.get_by_role('alert')).to_contain_text('Choose a model and effort')
    state.catalog_state = 'ready'
    await editor.get_by_role('button', name='Refresh model catalog').click()
    await expect(model.locator('option[value="codex-reported"]')).to_have_count(1)
    await expect(model).to_have_value('saved-removed')
    await expect(effort).to_have_value('ultra')
    await expect(editor.get_by_label('Instructions')).to_have_value('Keep this edited draft.')
    assert state.catalogs[-1] == ('POST', {'provider': 'codex', 'transport': 'native'}, 'fixture-token')
    await effort.select_option('')
    await editor.get_by_role('button', name='Save', exact=True).click()
    assert not state.writes
    await model.select_option('codex-reported')
    await editor.get_by_role('button', name='Save', exact=True).click()
    await expect(editor).to_be_hidden()
    assert state.writes[-1]['automation']['runner'] == {'provider': 'codex', 'model': 'codex-reported', 'effort': None}


async def test_late_native_response_keeps_chosen_model_and_http_requires_explicit_model(sleepwalk_picker):
    state, page = sleepwalk_picker, sleepwalk_picker.page
    state.gate = asyncio.Event()
    await page.get_by_role('button', name='New automation').click()
    editor = page.get_by_role('dialog', name='Automation editor')
    await expect(editor.locator('.model-catalog-status')).to_contain_text('Loading')
    model = editor.get_by_role('combobox', name='Model', exact=True)
    # DREAM-439: no typed model ID is offered, even while the list is loading.
    await expect(model.locator('option[value="__custom__"]')).to_have_count(0)
    await expect(editor.get_by_role('textbox', name='Custom model ID')).to_have_count(0)
    await editor.get_by_role('combobox', name='Runner').select_option('anthropic')
    await expect(model.locator('option[value="anthropic-reported"]')).to_have_count(1)
    await model.select_option('anthropic-reported')
    async with page.expect_response('**/api/model-catalog?provider=codex&transport=native'):
        state.gate.set()
    await page.evaluate('()=>new Promise(requestAnimationFrame)')
    await expect(model).to_have_value('anthropic-reported')
    await expect(model.locator('option[value="codex-reported"]')).to_have_count(0)
    await editor.get_by_role('combobox', name='Runner').select_option('openai')
    await expect(model.locator('option[value="openai-reported"]')).to_have_count(1)
    assert state.catalogs[-1][1] == {'provider': 'openai', 'transport': 'shared'}
    await model.select_option('')
    await editor.get_by_label('Automation name').fill('HTTP fixture')
    await editor.get_by_label('Instructions').fill('Read fixture notes.')
    await editor.get_by_role('button', name='Save', exact=True).click()
    assert not state.writes
    assert not await model.evaluate('n=>n.checkValidity()')
    await model.select_option('openai-reported')
    await editor.get_by_role('button', name='Save', exact=True).click()
    await expect(editor).to_be_hidden()
    assert state.writes[-1]['automation']['runner'] == {'provider': 'openai', 'model': 'openai-reported', 'effort': None}


async def test_legacy_gemini_never_uses_antigravity_catalog(sleepwalk_picker):
    state, page = sleepwalk_picker, sleepwalk_picker.page
    await page.get_by_role('button', name='New automation').click()
    editor = page.get_by_role('dialog', name='Automation editor')
    await editor.get_by_role('combobox', name='Runner').select_option('gemini')
    await expect(editor.locator('.model-catalog-status')).to_contain_text('legacy Gemini CLI runner')
    assert not any(values['provider'] == 'antigravity' for _, values, _ in state.catalogs)
    assert not state.writes
