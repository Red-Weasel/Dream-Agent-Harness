"""Catalog-backed browser journeys; fixture responses only, no provider calls."""
import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import async_playwright, expect

from test_desktop_chat import chat
from test_chat_workbench import control_fixture
from test_chat_tools_dock import agents_fixture
from test_mission_runs_ui import execution
from test_bots_host import setup, eventually  # noqa: F401
from test_bots_look import browser  # noqa: F401
from test_bots_live import live
from test_deepsleep_ui import BoardAPI, xterm_assets, avatar_asset

STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'


def catalog(provider='codex', transport='shared', state='ready', ids=None):
    return {'ok': True, 'result': {'provider': provider, 'transport': transport,
        'state': state, 'error': 'Fixture account unavailable' if state == 'unavailable' else '',
        'checked_at': '2026-11-04T12:00:00Z', 'models': [
            {'id': name, 'label': name, 'efforts': ['low', 'high'],
             'catalog_source': 'provider_api', 'catalog_freshness': 'recent',
             'availability_checked': state == 'ready', 'capability_status': 'reported'}
            for name in (ids if ids is not None else [provider + '-verified'])]}}


async def mock_catalog(page, handler=None):
    requests = []
    async def route(request):
        req = request.request
        values = req.post_data_json if req.method == 'POST' else {
            key: value[0] for key, value in parse_qs(urlparse(req.url).query).items()}
        requests.append((req.method, values, req.headers.get('x-dream-token')))
        result = await handler(req.method, values) if handler else catalog(**values)
        await request.fulfill(json=result)
    await page.route('**/api/model-catalog*', route)
    return requests


async def test_chat_uses_actual_transport_effort_and_keeps_unknown_on_refresh(chat):
    _, page, prompts, _ = chat
    requests = []
    await control_fixture(page, requests)
    catalog_requests = await mock_catalog(page)
    await page.locator('#cw-main-model').click()
    dialog = page.locator('#cw-dialog')
    await dialog.get_by_label('Main provider').select_option('codex')
    model = dialog.get_by_role('combobox', name='Model', exact=True)
    await expect(model.locator('option[value="codex-verified"]')).to_have_count(1)
    await model.select_option('codex-verified')
    effort = dialog.get_by_role('combobox', name='Effort', exact=True)
    assert await effort.locator('option').evaluate_all('(nodes)=>nodes.map(n=>n.value)') == ['', 'low', 'high']
    await effort.select_option('high')
    assert catalog_requests[-1][1]['transport'] == 'native'
    assert catalog_requests[-1][2]
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    await page.screenshot(path='/tmp/dream423-chat-1440.png')
    await page.set_viewport_size({'width': 390, 'height': 900})
    assert await dialog.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream423-chat-390.png')
    await dialog.get_by_role('button', name='Use as main').click()
    sent = next(row for row in requests if row['action'] == 'agent_configure')
    assert sent['model'] == 'codex-verified' and sent['config']['orchestrator_effort'] == 'high'
    assert not prompts


@pytest.fixture
async def isolated_picker():
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page(viewport={'width': 390, 'height': 844})
        await page.route('http://fixture.test/', lambda r: r.fulfill(body='''
          <script>const TOKEN='fixture';window.DREAM_SESSION={session_id:'one'};</script>
          <form><label>Model<input id="model" aria-label="Model" value="saved-removed"></label>
          <label>Effort<select id="effort"><option value="ultra">ultra</option></select></label>
          <textarea aria-label="Draft">Preserve this draft</textarea></form>''', content_type='text/html'))
        await page.goto('http://fixture.test/')
        await page.add_script_tag(path=str(STATIC / 'model-catalog.js'))
        await page.evaluate("""()=>{window.provider='codex';window.picker=DreamModelCatalog.bind({
          model:document.querySelector('#model'),effort:document.querySelector('#effort'),
          provider:()=>provider,host:document.querySelector('form')});}""")
        yield page
        await browser.close()


async def test_refresh_preserves_saved_model_and_effort_without_inventing_levels(isolated_picker):
    page = isolated_picker
    state = 'cached'
    async def answer(method, values):
        result = catalog(**values, state=state)
        result['result']['models'].append({'id': 'bundled-fiction', 'catalog_source': 'bundled', 'efforts': ['ultra']})
        return result
    requests = await mock_catalog(page, answer)
    await page.evaluate('picker.load()')
    model = page.get_by_role('combobox', name='Model', exact=True)
    await expect(model).to_have_value('saved-removed')
    assert await model.locator('option:checked').evaluate('n=>n.disabled')
    await expect(page.locator('#effort')).to_have_value('ultra')
    assert await page.locator('#effort option:checked').evaluate('n=>n.disabled')
    await expect(model.locator('option[value="bundled-fiction"]')).to_have_count(0)
    assert not await page.evaluate('document.querySelector("#effort").checkValidity()')
    await page.locator('#effort').select_option('')
    assert await page.evaluate('document.querySelector("#effort").checkValidity()')
    assert not await model.evaluate('(node)=>node.checkValidity()')
    await expect(page.get_by_role('status')).to_contain_text('Cached catalog')
    state = 'unavailable'
    await page.get_by_role('button', name='Refresh model catalog').click()
    await expect(page.get_by_role('status')).to_contain_text('Fixture account unavailable')
    await expect(model).to_have_value('saved-removed')
    await expect(page.get_by_role('textbox', name='Draft')).to_have_value('Preserve this draft')
    assert requests[-1][:2] == ('POST', {'provider': 'codex', 'transport': 'shared'})
    # DREAM-439: no typed model ID is ever offered; the saved model stays visible until one is chosen from the list.
    await expect(model.locator('option[value="__custom__"]')).to_have_count(0)
    await expect(page.get_by_role('textbox', name='Custom model ID')).to_have_count(0)
    assert await page.evaluate('picker.model()') == 'saved-removed'
    assert await page.locator('#effort option').evaluate_all('(nodes)=>nodes.map(n=>n.value)') == ['']


async def test_signed_out_catalog_offers_known_models_as_suggestions(isolated_picker):
    page = isolated_picker
    async def answer(method, values):
        result = catalog(**values, state='signed_out')
        result['result'].update(error='Fixture sign-in is absent.', fallback=[
            {'id': 'codex-known', 'label': 'Codex known', 'efforts': ['low'], 'catalog_source': 'bundled', 'suggested': True}])
        return result
    await mock_catalog(page, answer)
    await page.evaluate('picker.load()')
    model = page.get_by_role('combobox', name='Model', exact=True)
    suggestion = model.locator('option[value="codex-known"]')
    await expect(suggestion).to_have_text('Codex known · suggested')
    assert not await suggestion.evaluate('n=>n.disabled')
    # Rows a signed-out provider response carries are not observations; only the known list is offered.
    await expect(model.locator('option[value="codex-verified"]')).to_have_count(0)
    await expect(model.locator('option[value="__custom__"]')).to_have_count(0)
    await expect(page.get_by_role('status')).to_contain_text("Showing Dream's known models")
    await model.select_option('codex-known')
    assert await page.evaluate('picker.model()') == 'codex-known'
    assert await model.evaluate('n=>n.checkValidity()')
    assert await page.locator('#effort option').evaluate_all('(nodes)=>nodes.map(n=>n.value)') == ['', 'low']
    await expect(page.get_by_role('status')).to_contain_text('Suggested by Dream')


async def test_late_provider_response_cannot_replace_newer_catalog_or_draft(isolated_picker):
    page = isolated_picker
    pending = asyncio.Event()
    async def answer(method, values):
        if values['provider'] == 'codex':
            await pending.wait()
        return catalog(**values)
    await mock_catalog(page, answer)
    await page.evaluate('void picker.load()')
    await expect(page.get_by_role('status')).to_contain_text('Loading')
    await page.evaluate("provider='anthropic';void picker.load()")
    model = page.get_by_role('combobox', name='Model', exact=True)
    await expect(model.locator('option[value="anthropic-verified"]')).to_have_count(1)
    async with page.expect_response('**/api/model-catalog?provider=codex&transport=shared'):
        pending.set()
    await page.evaluate('()=>new Promise(requestAnimationFrame)')
    await expect(model.locator('option[value="codex-verified"]')).to_have_count(0)
    await expect(model).to_have_value('saved-removed')
    await model.select_option('anthropic-verified')
    await model.focus()
    await page.keyboard.press('Tab')
    await expect(page.locator('#effort')).to_be_focused()


async def test_changed_session_fences_response_and_leaves_refresh_reachable(isolated_picker):
    page = isolated_picker
    pending = asyncio.Event()
    async def answer(method, values):
        await pending.wait()
        return catalog(**values)
    await mock_catalog(page, answer)
    await page.evaluate('void picker.load()')
    await expect(page.get_by_role('status')).to_contain_text('Loading')
    await page.evaluate("DREAM_SESSION={session_id:'two'}")
    pending.set()
    await expect(page.get_by_role('status')).to_contain_text('session or provider changed')
    await expect(page.get_by_role('button', name='Refresh model catalog')).to_be_enabled()
    await expect(page.get_by_role('combobox', name='Model', exact=True)).to_have_value('saved-removed')
    await page.get_by_role('button', name='Refresh model catalog').click()
    await expect(page.get_by_role('combobox', name='Model', exact=True).locator('option[value="codex-verified"]')).to_have_count(1)


async def test_agents_use_native_catalog(chat):
    # DREAM-461: the rebuilt launcher picks a provider, then a model from its native catalog, then effort.
    _, page, prompts, _ = chat
    actions = await agents_fixture(page)
    reads = await mock_catalog(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    await page.locator('.ct-provider-pill[data-provider="anthropic"]').click()
    form = page.get_by_role('form', name='Start an agent')
    model = form.get_by_role('combobox', name='Model', exact=True)
    await expect(model.locator('option[value="anthropic-verified"]')).to_have_count(1)
    await model.select_option('anthropic-verified')
    await form.get_by_role('combobox', name='Reasoning effort', exact=True).select_option('low')
    await page.locator('#ct-agent-prompt').fill('Inspect the workspace and report evidence.')
    await page.get_by_role('button', name='Send to agent', exact=True).click()
    assert actions[-1]['action'] == 'launch_agent' and actions[-1]['provider'] == 'anthropic'   # DREAM-780: a saved agent, on the picked model
    assert actions[-1]['model'] == 'anthropic-verified' and actions[-1]['effort'] == 'low'
    # DREAM-439: a Claude agent runs on Claude's own sign-in, so its list is read the native way.
    assert reads and all(row[1]['transport'] == 'native' for row in reads)
    assert not prompts


async def test_lucid_mission_and_worker_catalogs_follow_provider(execution):
    page = execution.page
    reads = await mock_catalog(page)
    await page.get_by_role('button', name='Review launch', exact=True).click()
    model = page.get_by_role('combobox', name='Mission model', exact=True)
    await expect(model.locator('option[value="codex-verified"]')).to_have_count(1)
    await model.select_option('codex-verified')
    await page.get_by_role('combobox', name='Reasoning effort', exact=True).select_option('high')
    await page.get_by_role('combobox', name='Mission provider').select_option('gemini')
    await expect(model.locator('option[value="antigravity-verified"]')).to_have_count(1)
    await expect(model).to_have_value('codex-verified')
    assert await model.locator('option:checked').evaluate('n=>n.disabled')
    assert all(row[1]['transport'] == 'shared' for row in reads)
    await page.get_by_role('combobox', name='Execution style').select_option('swarm')
    await page.get_by_text('Worker override — optional', exact=True).click()
    worker_effort = page.get_by_role('combobox', name='Task worker effort', exact=True)
    assert not await worker_effort.evaluate('n=>n.checkValidity()')
    await model.select_option('antigravity-verified')
    await expect(worker_effort.locator('option[value="high"]')).to_have_count(1)
    assert await worker_effort.evaluate('n=>n.checkValidity()')
    assert not execution.workers


async def test_factory_transport_changes_without_replacing_model():
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page(viewport={'width': 390, 'height': 900})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        api = BoardAPI()
        await page.route('**/api/deepsleep', api.route)
        await page.route('**/api/projects', lambda r: r.fulfill(json={'projects': []}))
        await page.route('**/assets/avatars/*', avatar_asset)
        await page.route('http://dream.test/', lambda r: r.fulfill(body="<html data-dream-view='deepsleep'><script>const TOKEN='fixture';</script><body></body></html>",content_type='text/html'))
        reads = await mock_catalog(page)
        await page.goto('http://dream.test/')
        terminal_js, fit_js, terminal_css = xterm_assets()
        for path in [terminal_css, STATIC / 'deepsleep.css', STATIC / 'deepsleep-drawer.css']:
            await page.add_style_tag(path=str(path))
        for path in [terminal_js, fit_js, STATIC / 'model-catalog.js', STATIC / 'deepsleep-drawer.js', STATIC / 'deepsleep-activity.js', STATIC / 'deepsleep-flow.js', STATIC / 'deepsleep.js']:
            await page.add_script_tag(path=str(path))
        await page.get_by_role('button', name='Add terminal', exact=True).click()
        model = page.get_by_role('combobox', name='New terminal model')
        await expect(model.locator('option[value="anthropic-verified"]')).to_have_count(1)
        await model.select_option('anthropic-verified')
        await page.locator('.ds-terminal-advanced > summary').click()
        await page.get_by_label('Terminal experience').select_option('dream')
        await expect(page.get_by_role('button', name='Refresh new terminal model catalog')).to_be_enabled()
        assert reads[-1][1]['transport'] == 'shared'
        await expect(model).to_have_value('anthropic-verified')
        assert any(row[1]['transport'] == 'native' for row in reads)
        dialog = page.get_by_role('dialog', name='New terminal', exact=True)
        assert await dialog.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path='/tmp/dream423-factory-390.png')
        assert not api.calls and not errors
        await browser.close()


async def test_bots_catalog_error_preserves_creation_draft_and_refresh_is_explicit(live):
    page = live
    state = 'ready'
    async def answer(method, values):
        return catalog(**values, state=state)
    reads = await mock_catalog(page, answer)
    await page.get_by_role('button', name='New bot', exact=True).first.click()
    await page.locator('[data-key="new:name"]').fill('Fixture draft')
    model = page.get_by_role('combobox', name='New bot model', exact=True)
    await expect(model.locator('option[value="anthropic-verified"]')).to_have_count(1)
    await model.select_option('anthropic-verified')
    await page.get_by_role('combobox', name='New bot effort').select_option('high')
    state = 'unavailable'
    await page.get_by_role('button', name='Refresh Claude models').click()
    await expect(page.locator('.bt-panel .bt-model-source')).to_contain_text('Fixture account unavailable')
    await expect(model).to_have_value('anthropic-verified')
    assert await model.locator('option:checked').evaluate('n=>n.disabled')
    await expect(page.locator('[data-key="new:name"]')).to_have_value('Fixture draft')
    assert reads[-1][0] == 'POST' and reads[-1][1]['transport'] == 'shared'
    await expect(page.locator('[data-key="new:create"]')).to_be_disabled()
    await page.get_by_role('combobox', name='New bot effort').select_option('')
    await expect(page.locator('[data-key="new:create"]')).to_be_disabled()
    assert not [action for action in page.actions if action['type'] == 'create']
