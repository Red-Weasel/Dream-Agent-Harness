"""Context controls are visible and preserve drafts; all provider/control IO is fake."""
import copy
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_studio_controls import controls as _studio_controls

controls = _studio_controls

ARTIFACTS = Path('artifacts/dream-context-settings-review-20261020')


@pytest.fixture
async def context_ui(controls):
    server, page, api, url, errors = controls
    status = {'window': 32768, 'source': 'Custom limit', 'capacity': 500000,
              'capacity_source': 'Model catalog', 'configured_limit': 32768,
              'can_apply': True, 'reason': '', 'session_id': 'fixture-session'}
    api.runtime['context_settings'] = status
    server._session_source['session_id'] = status['session_id']
    view = {'ok': True, 'provider': 'test', 'model': 'fixture', 'file': '/fixture/settings.json',
            'context_default': {'configured_limit': 32768}, 'sections': [],
            'workspace': server._session['workspace'], 'session_id': status['session_id'],
            'settings_session_kind': 'running'}
    writes, refusal = [], []

    async def route(r):
        payload = r.request.post_data_json
        action = payload['action']
        if action == 'settings_get':
            await r.fulfill(json={'ok': True, 'result': view})
        elif action in {'settings_save', 'context_window'}:
            writes.append(payload)
            if refusal:
                await r.fulfill(status=400, json={'error': refusal[0]})
                return
            if action == 'settings_save':
                view['context_default']['configured_limit'] = payload['value']
                result = {'key': payload['key'], 'settings': copy.deepcopy(view), 'applies': 'New chats'}
            else:
                assert payload['session_id'] == status['session_id']
                status.update(window=min(payload['context_limit'] or 500000, 500000), configured_limit=payload['context_limit'])
                result = copy.deepcopy(status)
            await r.fulfill(json={'ok': True, 'result': result})
        else:
            await api.route(r)
    await page.route('**/api/control', route)
    await page.goto(url)
    await page.locator('#dream-nav-settings').click()
    await expect(page.locator('#dc-context-save')).to_be_enabled()
    return page, api, status, view, writes, refusal, errors


async def test_context_first_visible_save_and_apply_are_distinct(context_ui):
    page, api, status, view, writes, _, errors = context_ui
    await expect(page.locator('#dc-tab-settings')).to_have_attribute('aria-selected', 'true')
    await expect(page.get_by_role('heading', name='Context', exact=True)).to_be_visible()
    await expect(page.locator('#dc-context-window')).to_have_text('32,768 tokens')
    await expect(page.locator('#dc-context-capacity')).to_have_text('500,000 tokens')
    assert await page.locator('#dc-settings').evaluate("e=>e.querySelector('section').id") == 'dc-context-settings'
    await page.locator('#dc-context-mode').select_option('auto')
    await page.locator('#dc-context-save').click()
    await expect(page.locator('#dc-context-message')).to_contain_text('saved for new chats')
    assert writes == [{'action': 'settings_save', 'key': 'overrides.context_limit', 'value': None, 'scope': 'global',
                       'expected_workspace': view['workspace'], 'expected_session_id': view['session_id']}]
    assert status['window'] == 32768
    await page.locator('#dc-context-apply').click()
    await expect(page.locator('#dc-context-window')).to_have_text('500,000 tokens')
    assert writes[-1] == {'action': 'context_window', 'context_limit': None, 'session_id': 'fixture-session'}
    await expect(page.locator('#dc-context-message')).to_contain_text('conversation was kept')
    assert not errors


async def test_context_draft_refresh_failure_busy_and_keyboard(context_ui):
    page, api, status, _, writes, refusal, errors = context_ui
    await page.locator('#dc-context-limit').fill('250000')
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-context-limit')).to_have_value('250000')
    await page.locator('#dream-nav-chat').click()
    await page.locator('#dream-nav-settings').click()
    await expect(page.locator('#dc-context-limit')).to_have_value('250000')
    refusal.append('The current turn is still running. Stop or wait before changing context.')
    await page.locator('#dc-context-apply').click()
    await expect(page.locator('#dc-feedback')).to_contain_text('still running')
    await expect(page.locator('#dc-context-limit')).to_have_value('250000')
    status.update(can_apply=False, reason=refusal[0])
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-context-apply')).to_be_disabled()
    await expect(page.locator('#dc-context-save')).to_be_enabled()
    refusal.clear()
    status.update(can_apply=True, reason='')
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-context-apply')).to_be_enabled()
    await page.locator('#dc-context-apply').focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('#dc-context-window')).to_have_text('250,000 tokens')
    await expect(page.locator('#dc-context-saved')).to_contain_text('32,768')
    assert len(writes) == 2 and not errors


@pytest.mark.parametrize('width,height', [(1440,1000),(390,844)])
async def test_context_responsive_default_settings_capture(context_ui, width, height):
    page, _, _, _, _, _, errors = context_ui
    await page.set_viewport_size({'width':width,'height':height})
    await expect(page.get_by_role('heading', name='Context', exact=True)).to_be_in_viewport()
    await page.locator('#dc-context-mode').select_option('auto')
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert await page.locator('#dream-controls').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    await page.locator('#dc-context-save').scroll_into_view_if_needed()
    await expect(page.locator('#dc-context-save')).to_be_in_viewport()
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(ARTIFACTS/f'settings-{width}.png'))
    assert not errors


async def test_context_standalone_and_runtime_read_failure(context_ui):
    page, api, status, _, writes, _, errors = context_ui
    api.runtime = {'available':False, 'context_settings':{'window':None, 'can_apply':False,
                   'reason':'Start a conversation to apply a context limit.'}}
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-context-reason')).to_contain_text('Start a conversation')
    await expect(page.locator('#dc-context-apply')).to_be_disabled()
    await page.locator('#dc-context-limit').fill('400000')
    await page.locator('#dc-context-save').click()
    await expect(page.locator('#dc-context-saved')).to_contain_text('400,000')
    assert writes[-1]['scope'] == 'global'
    api.fail['runtime'] = (503, 'Runtime is reconnecting')
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-context-reason')).to_contain_text('reconnecting')
    await expect(page.locator('#dc-context-save')).to_be_enabled()
    await expect(page.locator('#dc-context-apply')).to_be_disabled()
    assert not errors


async def test_context_override_notice_and_invalid_custom_limit(context_ui):
    page, _, _, view, writes, _, errors = context_ui
    view['context_default']['notice'] = 'This model has a saved limit of 64,000 tokens that takes priority over the global default.'
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-context-saved')).to_contain_text('64,000 tokens that takes priority')
    await page.locator('#dc-context-limit').fill('2000001')
    await page.locator('#dc-context-apply').click()
    await expect(page.locator('#dc-context-message')).to_contain_text('between 2,048 and 2,000,000')
    assert not writes and not errors
