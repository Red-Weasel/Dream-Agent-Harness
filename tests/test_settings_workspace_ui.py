"""DREAM-366: real HTTP/browser settings stay bound to their originating workspace."""
from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright, expect

from dream.core import settings
from dream.core.profiles import read_settings
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tui.app import App
from test_settings_studio import _clean_env, _write  # noqa: F401


@pytest.fixture
async def scoped_page(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    _write({'version': 1, 'output': {'max_tokens': 50000}})
    app = App(provider='machx', workspace=a)
    server = StudioServer(EventBus(), session={'workspace': str(a), 'provider': 'machx'},
                          on_control=app._runtime_control)
    url = await server.start()
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1100, 'height': 900})
            page.set_default_timeout(5000)
            errors, calls = [], []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.on('request', lambda r: calls.append(r.post_data_json)
                    if r.url.endswith('/api/control') and r.method == 'POST' else None)
            await page.route('**/api/accounts', lambda r: r.fulfill(json={'accounts': [], 'api_keys': []}))
            await page.goto(url.replace('/#', '/?companion=1#'))
            yield SimpleNamespace(page=page, app=app, a=a, b=b, errors=errors, calls=calls)
            await browser.close()
    finally:
        await server.stop()


async def switch(s, workspace, *, reset=False):
    s.app.workspace = workspace
    settings.set_workspace(workspace)
    await s.page.evaluate('''({workspace,reset})=>{
      if(reset)window.dispatchEvent(new CustomEvent('dream:project-reset'));
      window.DREAM_SESSION={...window.DREAM_SESSION,workspace,session_id:null};
      window.dispatchEvent(new CustomEvent('dream:session'));
    }''', {'workspace': str(workspace), 'reset': reset})


async def row(s, *, project=True):
    await s.page.locator('#dream-nav-settings').click()
    if project:
        await s.page.locator('[data-settings-scope][value=project]').check()
    return s.page.locator('[data-key="output.max_tokens"]')


async def test_delayed_save_cannot_acknowledge_new_workspace_and_original_draft_returns(scoped_page):
    s = scoped_page
    field = await row(s)
    await field.locator('input').fill('11111')
    entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold(route):
        if route.request.post_data_json.get('action') == 'settings_save':
            entered.set()
            await release.wait()
            response = await route.fetch()
            await route.fulfill(response=response)
            done.set()
        else:
            await route.continue_()

    await s.page.route('**/api/control', hold)
    await field.get_by_role('button', name='Save', exact=True).click()
    await asyncio.wait_for(entered.wait(), 3)
    await switch(s, s.b)
    field = await row(s)
    await expect(field.locator('input')).to_have_value('50000')
    await field.locator('input').fill('22222')
    release.set()
    await asyncio.wait_for(done.wait(), 3)
    await expect(field.locator('input')).to_have_value('22222')
    assert not (s.b / '.dream/settings.json').exists()
    assert not (s.a / '.dream/settings.json').exists()
    sent = next(c for c in s.calls if c['action'] == 'settings_save')
    assert sent['expected_workspace'] == str(s.a)
    assert sent['expected_session_id'] == s.app._settings_startup_id
    await switch(s, s.a)
    field = await row(s)
    await expect(field.locator('input')).to_have_value('11111')
    await field.get_by_role('button', name='Save', exact=True).click()
    await expect(s.page.locator('#dc-feedback')).to_contain_text('output.max_tokens')
    assert json.loads((s.a / '.dream/settings.json').read_text())['output']['max_tokens'] == 11111
    assert not (s.b / '.dream/settings.json').exists()
    assert not s.errors


async def test_settings_reset_and_context_default_use_view_identity(scoped_page):
    s = scoped_page
    field = await row(s, project=False)
    await field.get_by_role('button', name='Use default').click()
    await expect(s.page.locator('#dc-feedback')).to_contain_text('output.max_tokens')
    await s.page.locator('#dc-context-mode').select_option('custom')
    await s.page.locator('#dc-context-limit').fill('65000')
    await s.page.locator('#dc-context-save').click()
    await expect(s.page.locator('#dc-context-message')).to_contain_text('Context default saved')
    saves = [c for c in s.calls if c['action'] == 'settings_save']
    assert {c['key'] for c in saves} == {'output.max_tokens', 'overrides.context_limit'}
    assert all(c['expected_workspace'] == str(s.a) and c['expected_session_id'] == s.app._settings_startup_id for c in saves)
    assert not s.errors


async def test_nested_and_response_style_saves_are_fenced(scoped_page):
    s = scoped_page
    await s.page.locator('#dream-nav-nested').click()
    cap = s.page.get_by_label('Max agents', exact=True)
    await expect(cap).to_be_enabled()
    await cap.fill('7')
    async with s.page.expect_response(lambda r: r.url.endswith('/api/control') and r.request.post_data_json.get('action') == 'settings_save'):
        await cap.press('Enter')
    await expect(cap).not_to_have_attribute('aria-busy', 'true')
    await s.page.locator('#dream-nav-memory').click()
    await s.page.locator('.lucid-style[data-style="weasel-ee"]').click()
    await s.page.get_by_role('button', name='Use for new sessions', exact=True).click()
    await expect(s.page.locator('#dream-memory-page .library-status')).to_contain_text('from the next session')
    saves = [c for c in s.calls if c['action'] == 'settings_save']
    assert {c['key'] for c in saves} == {'nested.max_agents', 'behaviour.response_style'}
    assert all(c['expected_workspace'] == str(s.a) and c['expected_session_id'] == s.app._settings_startup_id for c in saves)
    assert not s.errors


async def test_old_settings_read_body_cannot_replace_new_project_draft(scoped_page):
    s = scoped_page
    # Delay JSON body consumption, not just the HTTP headers: identity must be
    # checked after parsing. A real server response has already been received.
    await s.page.evaluate('''()=>{
      const original=window.fetch;
      window.holdSettingsBody=true;
      window.fetch=async(...args)=>{
        const response=await original(...args);
        if(String(args[0])==='/api/control' && JSON.parse(args[1]?.body||'{}').action==='settings_get' && window.holdSettingsBody){
          window.holdSettingsBody=false;
          const read=response.json.bind(response);
          response.json=async()=>{const result=await read();window.settingsBodyEntered=true;await new Promise(r=>window.releaseSettingsBody=r);return result;};
        }
        return response;
      };
    }''')
    await s.page.locator('#dream-nav-settings').click()
    await s.page.wait_for_function('window.settingsBodyEntered===true')
    await switch(s, s.b, reset=True)
    field = await row(s)
    await expect(field.locator('input')).to_have_value('50000')
    await field.locator('input').fill('22222')
    await s.page.evaluate('window.releaseSettingsBody()')
    await s.page.wait_for_timeout(80)
    await expect(field.locator('input')).to_have_value('22222')
    await field.get_by_role('button', name='Save', exact=True).click()
    await expect(s.page.locator('#dc-feedback')).to_contain_text('output.max_tokens')
    assert json.loads((s.b / '.dream/settings.json').read_text())['output']['max_tokens'] == 22222
    assert not (s.a / '.dream/settings.json').exists()
    assert not s.errors


async def test_old_save_acknowledgement_and_context_drafts_remain_scoped(scoped_page):
    s = scoped_page
    field = await row(s)
    await field.locator('input').fill('11111')
    entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold(route):
        if route.request.post_data_json.get('action') == 'settings_save':
            response = await route.fetch()  # A has saved; only its acknowledgement is delayed.
            entered.set()
            await release.wait()
            await route.fulfill(response=response)
            done.set()
        else:
            await route.continue_()

    await s.page.locator('#dc-context-mode').select_option('custom')
    await s.page.locator('#dc-context-limit').fill('65000')
    await s.page.route('**/api/control', hold)
    await field.get_by_role('button', name='Save', exact=True).click()
    await asyncio.wait_for(entered.wait(), 3)
    await switch(s, s.b)
    field = await row(s)
    await field.locator('input').fill('22222')
    await expect(s.page.locator('#dc-context-mode')).to_have_value('auto')
    await s.page.locator('#dc-context-mode').select_option('custom')
    await s.page.locator('#dc-context-limit').fill('75000')
    release.set()
    await asyncio.wait_for(done.wait(), 3)
    await expect(field.locator('input')).to_have_value('22222')
    await expect(s.page.locator('#dc-context-limit')).to_have_value('75000')
    await switch(s, s.a)
    await row(s)
    await expect(s.page.locator('#dc-context-limit')).to_have_value('65000')
    # Refresh must not replace a newly edited recovered context draft with its older snapshot.
    await s.page.locator('#dc-context-limit').fill('66000')
    await s.page.locator('#dc-refresh').click()
    await expect(s.page.locator('#dc-context-limit')).to_have_value('66000')
    assert json.loads((s.a / '.dream/settings.json').read_text())['output']['max_tokens'] == 11111
    assert not (s.b / '.dream/settings.json').exists()
    assert not s.errors


async def test_nested_pending_save_does_not_clear_new_cap_and_restores_old_draft(scoped_page):
    s = scoped_page
    await s.page.locator('#dream-nav-nested').click()
    cap = s.page.get_by_label('Max agents', exact=True)
    await expect(cap).to_be_enabled()
    entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold(route):
        if route.request.post_data_json.get('action') == 'settings_save':
            entered.set()
            await release.wait()
            response = await route.fetch()
            await route.fulfill(response=response)
            done.set()
        else:
            await route.continue_()

    await s.page.route('**/api/control', hold)
    await cap.fill('7')
    await cap.press('Enter')
    await asyncio.wait_for(entered.wait(), 3)
    await switch(s, s.b)
    await expect(cap).to_be_enabled()
    await expect(cap).to_have_value('')
    await cap.fill('9')
    release.set()
    await asyncio.wait_for(done.wait(), 3)
    await expect(cap).to_have_value('9')
    await switch(s, s.a)
    await expect(cap).to_be_enabled()
    await expect(cap).to_have_value('7')
    async with s.page.expect_response(lambda r: r.url.endswith('/api/control') and r.request.post_data_json.get('action') == 'settings_save'):
        await cap.press('Enter')
    await expect(cap).not_to_have_attribute('aria-busy', 'true')
    assert settings.max_agents() == 7
    assert not s.errors


async def test_styles_missing_identity_never_issue_unfenced_save(scoped_page):
    s = scoped_page

    async def strip_identity(route):
        if route.request.post_data_json.get('action') == 'settings_get':
            response = await route.fetch()
            data = await response.json()
            data['result'].pop('session_id')
            await route.fulfill(response=response, json=data)
        else:
            await route.continue_()

    await s.page.route('**/api/control', strip_identity)
    await s.page.locator('#dream-nav-memory').click()
    await s.page.locator('.lucid-style[data-style="weasel-ee"]').click()
    await expect(s.page.get_by_role('button', name='Use for new sessions', exact=True)).to_be_disabled()
    await expect(s.page.get_by_role('region', name='Response style', exact=True)).to_contain_text('workspace identity is unavailable')
    assert not [c for c in s.calls if c['action'] == 'settings_save']
    assert not s.errors


async def test_old_runtime_body_cannot_replace_new_context_status(scoped_page):
    s = scoped_page
    await s.page.evaluate('''()=>{
      const original=window.fetch;window.holdRuntimeBody=true;
      window.fetch=async(...args)=>{
        const response=await original(...args);
        if(String(args[0])==='/api/runtime'){
          const read=response.json.bind(response),old=window.holdRuntimeBody;
          window.holdRuntimeBody=false;
          response.json=async()=>{const result=await read();
            result.context_settings={window:old?33000:88000,can_apply:false,source:old?'Old workspace':'Current workspace'};
            if(old){window.runtimeBodyEntered=true;await new Promise(r=>window.releaseRuntimeBody=r);}
            return result;
          };
        }
        return response;
      };
    }''')
    await row(s)
    await s.page.wait_for_function('window.runtimeBodyEntered===true')
    await switch(s, s.b)
    await row(s)
    await expect(s.page.locator('#dc-context-window')).to_have_text('88,000 tokens')
    await s.page.evaluate('window.releaseRuntimeBody()')
    await s.page.wait_for_timeout(80)
    await expect(s.page.locator('#dc-context-window')).to_have_text('88,000 tokens')
    await expect(s.page.locator('#dc-context-source')).to_contain_text('Current workspace')
    assert not s.errors


async def test_response_style_queued_save_stays_bound_to_old_workspace(scoped_page):
    s = scoped_page
    before = settings.response_style()
    await s.page.locator('#dream-nav-memory').click()
    await s.page.locator('.lucid-style[data-style="weasel-ee"]').click()
    entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold(route):
        if route.request.post_data_json.get('action') == 'settings_save':
            entered.set()
            await release.wait()
            response = await route.fetch()
            await route.fulfill(response=response)
            done.set()
        else:
            await route.continue_()

    await s.page.route('**/api/control', hold)
    await s.page.get_by_role('button', name='Use for new sessions', exact=True).click()
    await asyncio.wait_for(entered.wait(), 3)
    await switch(s, s.b)
    await expect(s.page.locator('.lucid-style')).to_have_count(5)
    release.set()
    await asyncio.wait_for(done.wait(), 3)
    await expect(s.page.locator('.lucid-style[data-style="weasel-ee"]')).not_to_have_class(re.compile(r'.*lucid-active.*'))
    assert settings.response_style() == before
    assert not (s.b / '.dream/settings.json').exists()
    assert not s.errors


async def test_same_workspace_different_session_drafts_do_not_mix(scoped_page):
    s = scoped_page
    session = ['session-a']

    async def identity(route):
        if route.request.post_data_json.get('action') == 'settings_get':
            response = await route.fetch()
            data = await response.json()
            data['result'].update(session_id=session[0], settings_session_kind='running')
            await route.fulfill(response=response, json=data)
        else:
            await route.continue_()

    async def change_session(value):
        session[0] = value
        await s.page.evaluate('''value=>{window.DREAM_SESSION={...window.DREAM_SESSION,session_id:value};
          window.dispatchEvent(new CustomEvent('dream:session'));}''', value)

    await s.page.route('**/api/control', identity)
    await change_session('session-a')
    field = await row(s)
    await field.locator('input').fill('11111')
    await change_session('session-b')
    field = await row(s)
    await expect(field.locator('input')).to_have_value('50000')
    await field.locator('input').fill('22222')
    await change_session('session-a')
    field = await row(s)
    await expect(field.locator('input')).to_have_value('11111')
    await change_session('session-b')
    field = await row(s)
    await expect(field.locator('input')).to_have_value('22222')
    assert not [c for c in s.calls if c['action'] == 'settings_save']
    assert not s.errors


@pytest.mark.parametrize('width', [390, 1440])
async def test_recovered_settings_remain_keyboard_accessible(scoped_page, width):
    s = scoped_page
    await s.page.set_viewport_size({'width': width, 'height': 900})
    field = await row(s)
    await field.locator('input').fill('11111')
    await switch(s, s.b, reset=True)
    await row(s)
    await switch(s, s.a)
    field = await row(s)
    await expect(field.locator('input')).to_have_value('11111')
    await field.locator('input').focus()
    await s.page.keyboard.press('Tab')
    await expect(field.get_by_role('button', name='Save', exact=True)).to_be_focused()
    await s.page.screenshot(path=f'/tmp/dream366-settings-recovered-{width}.png')
    await s.page.keyboard.press('Enter')
    await expect(s.page.locator('#dc-feedback')).to_contain_text('output.max_tokens')
    await expect(field.locator('input')).to_be_focused()
    assert not await s.page.evaluate('document.documentElement.scrollWidth>innerWidth')
    await s.page.keyboard.press('Escape')
    await expect(s.page.locator('#dream-controls')).not_to_be_visible()
    assert not s.errors


async def test_restored_profile_draft_stays_editable_before_an_engine_exists(scoped_page):
    s = scoped_page
    await row(s)
    await s.page.locator('#dc-profile-section > summary').click()
    profile = s.page.locator('#dc-profile')
    await expect(profile).to_be_enabled()
    await profile.select_option('lean')
    await s.page.locator('#dc-vision').select_option('false')
    await s.page.locator('#dc-profile-form details > summary').click()
    await s.page.locator('#dc-output_tokens').fill('1234')
    await switch(s, s.b)
    await row(s)
    await expect(profile).to_be_enabled()
    await expect(profile).to_have_value('auto')
    await switch(s, s.a)
    await row(s)
    await expect(profile).to_have_value('lean')
    await expect(s.page.locator('#dc-vision')).to_have_value('false')
    await expect(s.page.locator('#dc-output_tokens')).to_have_value('1234')
    await expect(profile).to_be_enabled()
    await expect(s.page.locator('#dc-profile-form').get_by_role('button', name='Save for next session')).to_be_enabled()
    # The restored draft remains live: editing is possible and refresh does not
    # overwrite it with either the server defaults or the older quarantined value.
    await profile.select_option('balanced')
    await s.page.locator('#dc-refresh').click()
    await expect(profile).to_have_value('balanced')
    await expect(profile).to_be_enabled()
    assert not [c for c in s.calls if c['action'] in {'profile', 'settings_save'}]
    await s.page.locator('#dc-profile-form').get_by_role('button', name='Save for next session').click()
    await expect(s.page.locator('#dc-feedback')).to_contain_text('Saved balanced for new sessions')
    saved = read_settings()
    assert saved['profile'] == 'balanced'
    assert saved['overrides']['output_tokens'] == 1234
    assert saved['overrides']['vision'] is False
    assert not s.errors
