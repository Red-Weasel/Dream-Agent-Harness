"""DREAM-412: Settings refresh/search stay usable with drafts and failed reads."""
import pytest
from playwright.async_api import expect

from dream.core import settings
from dream.gui import settings_panel
from test_settings_navigation import organized_settings, controls  # noqa: F401
from test_settings_workspace_ui import scoped_page, switch, row  # noqa: F401
from test_settings_studio import _clean_env  # noqa: F401


async def test_settings_event_can_open_extensions(scoped_page):
    page = scoped_page.page
    await page.evaluate("window.dispatchEvent(new CustomEvent('dream:settings-open', {detail: {section: 'extensions'}}))")
    await expect(page.locator('#dc-tab-extensions')).to_have_attribute('aria-selected', 'true')
    await expect(page.locator('#dc-extensions')).to_be_visible()


async def test_refresh_reads_new_values_without_discarding_draft(organized_settings):
    page, writes, refusal, errors = organized_settings
    field = page.locator('[data-key="output.max_tokens"] input')
    await field.fill('12345')
    refusal.append('Workspace changed. Refresh Settings and try again.')
    await field.press('Enter')
    await expect(page.locator('.dc-row-error')).to_contain_text('Refresh Settings')
    refusal.clear()
    settings_panel.save('overrides.auto_filer', True)
    async with page.expect_request(lambda r: r.url.endswith('/api/control') and r.post_data_json.get('action') == 'settings_get', timeout=1500):
        await page.locator('#dc-refresh').click()
    await expect(field).to_have_value('12345')
    await expect(page.locator('[data-key="overrides.auto_filer"] [role=switch]')).to_have_attribute('aria-checked', 'true')
    await field.press('Enter')
    await expect(page.locator('#dc-feedback')).to_contain_text('output.max_tokens')
    assert not errors


async def test_profile_save_redraws_defaults_and_keeps_other_drafts(organized_settings):
    page, writes, refusal, errors = organized_settings
    field = page.locator('[data-key="output.max_tokens"] input')
    await field.fill('12345')
    await page.locator('#dc-profile-section > summary').click()
    await page.locator('#dc-profile').select_option('frontier')
    await page.get_by_role('button', name='Save for next session').click()
    await expect(page.locator('[data-key="overrides.auto_filer"] [role=switch]')).to_have_attribute('aria-checked', 'true')
    await expect(field).to_have_value('12345')
    assert not errors


async def test_search_ignores_source_and_save_controls(organized_settings):
    page, _, _, errors = organized_settings
    search = page.get_by_role('searchbox', name='Find a setting')
    await search.fill('source and when it applies')
    await expect(page.locator('[data-key]:visible')).to_have_count(0)
    await search.fill('output.max_tokens')
    await expect(page.locator('[data-key="output.max_tokens"]')).to_be_visible()
    assert not errors


@pytest.mark.parametrize("transport_failure", [False, True])
async def test_first_unavailable_read_has_context_state_and_working_search(scoped_page, transport_failure):
    s = scoped_page
    async def unavailable(route):
        if route.request.post_data_json.get('action') != 'settings_get':
            return await route.continue_()
        if transport_failure:
            return await route.fulfill(status=503, json={'error': 'Settings file cannot be read'})
        response = await route.fetch()
        data = await response.json()
        data['result'].update(ok=False, error='Settings file cannot be read')
        await route.fulfill(response=response, json=data)
    await s.page.route('**/api/control', unavailable)
    await s.page.locator('#dream-nav-settings').click()
    await expect(s.page.locator('#dc-settings-state')).to_contain_text('cannot be read')
    await expect(s.page.locator('#dc-context-saved')).to_contain_text('unavailable')
    await expect(s.page.locator('#dc-context-save')).to_be_disabled()
    await s.page.get_by_role('searchbox', name='Find a setting').fill('Image input')
    await expect(s.page.locator('#dc-context-settings')).to_be_hidden()
    await expect(s.page.locator('#dc-vision')).to_be_visible()
    assert not s.errors


async def test_global_only_workspace_resets_save_scope_and_keeps_old_draft(scoped_page):
    s = scoped_page
    field = await row(s)
    await field.locator('input').fill('12345')
    s.app.workspace = None
    settings.set_workspace(None)
    await s.page.evaluate("""()=>{window.DREAM_SESSION={...window.DREAM_SESSION,workspace:null,session_id:null};window.dispatchEvent(new CustomEvent('dream:session'));}""")
    await expect(s.page.locator('[data-settings-scope]')).to_have_count(0)
    await expect(s.page.locator('[data-key="overrides.auto_filer"]')).to_have_count(1)
    field = s.page.locator('[data-key="output.max_tokens"]')
    await field.locator('input').fill('23456')
    await field.locator('input').press('Enter')
    await expect(s.page.locator('#dc-feedback')).to_contain_text('output.max_tokens')
    assert [call for call in s.calls if call['action'] == 'settings_save'][-1]['scope'] == 'global'
    await switch(s, s.a)
    field = await row(s)
    await expect(field.locator('input')).to_have_value('12345')
    assert not s.errors


async def test_failed_refresh_keeps_draft_for_successful_retry(organized_settings):
    page, _, _, errors = organized_settings
    field = page.locator('[data-key="output.max_tokens"] input')
    await field.fill('12345')
    async def fail(route):
        if route.request.post_data_json.get('action') == 'settings_get':
            return await route.fulfill(status=503, json={'error': 'Settings temporarily unavailable'})
        await route.fallback()
    await page.route('**/api/control', fail)
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-settings-state')).to_contain_text('temporarily unavailable')
    await expect(page.locator('#dc-context-save')).to_be_disabled()
    await page.unroute('**/api/control', fail)
    await page.locator('#dc-settings-state').get_by_role('button', name='Retry').click()
    await expect(field).to_be_visible()
    await expect(field).to_have_value('12345')
    await expect(page.locator('#dc-context-save')).to_be_enabled()
    assert not errors


async def test_delayed_refresh_keeps_keyboard_focus_and_latest_draft(organized_settings):
    page, _, _, errors = organized_settings
    field = page.locator('[data-key="output.max_tokens"] input')
    await field.fill("12345")
    await page.evaluate("""()=>{const original=window.fetch;window.fetch=async(...args)=>{
      const response=await original(...args);
      if(String(args[0])==='/api/control' && JSON.parse(args[1]?.body||'{}').action==='settings_get'){
        const read=response.json.bind(response);response.json=async()=>{const data=await read();
          window.readWaiting=true;await new Promise(r=>window.releaseRead=r);return data;};}
      return response;};}""")
    await page.locator("#dc-refresh").click()
    await page.wait_for_function("window.readWaiting")
    await field.fill("23456")
    await field.press("Tab")
    save = page.locator('[data-key="output.max_tokens"]').get_by_role("button", name="Save", exact=True)
    await expect(save).to_be_focused()
    await page.evaluate("window.oldSettingInput=document.querySelector('[data-key=\"output.max_tokens\"] input');window.releaseRead()")
    await page.wait_for_function("!window.oldSettingInput.isConnected")
    await expect(field).to_have_value("23456")
    await expect(save).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(page.locator("#dc-feedback")).to_contain_text("output.max_tokens")
    assert not errors


@pytest.mark.parametrize('transport_failure', [False, True])
async def test_confirmed_profile_survives_failed_refresh_and_active_runtime_poll(organized_settings, controls, transport_failure):
    import copy
    from test_studio_controls import RUNTIME
    page, _, _, errors = organized_settings
    server, _, api, _, _ = controls
    api.runtime = copy.deepcopy(RUNTIME)
    api.runtime['settings']['profile'] = 'balanced'
    await page.locator('#dc-profile-section > summary').click()
    await expect(page.locator('#dc-profile')).to_have_value('balanced')
    await page.locator('#dc-profile').select_option('frontier')

    async def fail_read(route):
        if route.request.post_data_json.get('action') != 'settings_get':
            return await route.fallback()
        if transport_failure:
            return await route.fulfill(status=503, json={'error': 'Settings temporarily unavailable'})
        view = {**settings_panel.view(provider='machx', model=None),
                'workspace': server._session['workspace'], 'session_id': 'startup:navigation-fixture',
                'settings_session_kind': 'startup', 'ok': False, 'error': 'Settings temporarily unavailable'}
        await route.fulfill(json={'ok': True, 'result': view})

    await page.route('**/api/control', fail_read)
    await page.get_by_role('button', name='Save for next session').click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Saved frontier')
    await expect(page.locator('#dc-settings-state')).to_contain_text('temporarily unavailable')
    # Advanced uses the same loadRuntime/renderRuntime path as a background poll.
    async with page.expect_response('**/api/runtime'):
        await page.locator('#dc-tab-runtime').click()
    await expect(page.locator('#dc-runtime-content')).to_be_visible()
    await expect(page.locator('#dc-profile')).to_have_value('frontier')
    await expect(page.locator('#dc-profile')).to_be_disabled()
    await page.unroute('**/api/control', fail_read)
    await page.locator('#dc-tab-settings').click()
    await expect(page.locator('#dc-profile')).to_be_enabled()
    await expect(page.locator('#dc-profile')).to_have_value('frontier')
    await expect(page.locator('[data-key="overrides.auto_filer"] [role=switch]')).to_have_attribute('aria-checked', 'true')
    assert not errors
