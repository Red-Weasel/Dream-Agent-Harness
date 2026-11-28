"""DREAM-340 editable Settings, relocated controls and unchanged persistence."""
from __future__ import annotations

import copy
import json

import pytest
from playwright.async_api import expect

from dream.core import profiles, settings
from dream.environment import NUMERIC_SETTINGS
from dream.gui import settings_panel
from test_studio_controls import controls as _studio_controls

controls = _studio_controls


@pytest.fixture(autouse=True)
def clean_settings_environment(monkeypatch):
    for name in {*NUMERIC_SETTINGS, *(env for env, _ in profiles.PROFILE_ENVS.values()),
                 'DREAM_MAX_TOKENS', 'DREAM_PROFILE', 'DREAM_COMPACT_AT', 'DREAM_SINGLE_SLOT_VERIFIER'}:
        monkeypatch.delenv(name, raising=False)


def rows(view):
    return {row['key']: row for section in view['sections'] for row in section['rows']}


def test_projection_has_only_editable_settings_and_no_duplicate_controls(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Opening Settings must not discover providers or inspect engine state')
    monkeypatch.setattr(settings_panel, '_providers', forbidden)
    monkeypatch.setattr(settings_panel, 'engine_layout', forbidden)
    view = settings_panel.view(provider='machx', model=None, mode='auto')
    shown = rows(view)
    assert view['ok']
    assert all(row['edit'] for row in shown.values())
    assert not set(section['id'] for section in view['sections']) & settings_panel._RELOCATED_SECTIONS
    assert not set(shown) & settings_panel._RELOCATED_KEYS
    assert 'output.max_tokens' in shown
    assert 'behaviour.context_self_edit' in shown
    assert 'output.ceiling' not in shown
    assert 'providers' not in view
    assert sum(len(section['rows']) for section in view['sections']) == len(shown)
    assert view['relocated']['nested.max_agents']['edit']['kind'] == 'number'


def test_hiding_rows_does_not_change_saved_or_effective_values():
    settings_panel.save('roles.reviewer', {'provider': 'codex', 'model': 'fixture-reviewer'})
    settings_panel.save('behaviour.response_style', 'professional')
    settings_panel.save('nested.max_agents', 2)
    settings_panel.save('overrides.context_limit', 32000)
    before = profiles.settings_path().read_bytes()
    effective = settings.effective(provider='machx', model=None)
    for _ in range(2):
        view = settings_panel.view(provider='machx', model=None)
        assert view['relocated']['nested.max_agents']['value'] == 2
    assert profiles.settings_path().read_bytes() == before
    assert settings.effective(provider='machx', model=None) == effective
    # Relocated editors retain the same validated writer.
    settings_panel.save('nested.max_agents', 3)
    saved = json.loads(profiles.settings_path().read_text())
    assert saved['nested']['max_agents'] == 3
    assert saved['roles']['reviewer']['model'] == 'fixture-reviewer'
    assert saved['behaviour']['response_style'] == 'professional'
    assert saved['overrides']['context_limit'] == 32000


def test_locked_controls_are_hidden_and_nested_metadata_remains_available(monkeypatch):
    monkeypatch.setenv('DREAM_MAX_TOKENS', '8192')
    view = settings_panel.view(provider='machx', model=None)
    assert 'output.max_tokens' not in rows(view)
    nested = view['relocated']['nested.max_agents']
    assert nested['key'] == 'nested.max_agents'
    assert nested['edit']['kind'] == 'number'


def test_remaining_save_validation_and_scopes_preserve_stored_values(tmp_path):
    settings.set_workspace(tmp_path)
    settings_panel.save('output.max_tokens', '8192')
    before = profiles.settings_path().read_bytes()
    with pytest.raises(ValueError, match='output.max_tokens'):
        settings_panel.save('output.max_tokens', 'invalid')
    assert profiles.settings_path().read_bytes() == before
    settings_panel.save('output.max_tokens', '4096', 'project')
    shown = rows(settings_panel.view(provider='machx', model=None))
    assert shown['output.max_tokens']['value'] == 4096
    assert shown['output.max_tokens']['scopes'] == ['global', 'project']
    assert shown['numeric.max_tool_rounds']['scopes'] == ['global']


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_clean_settings_render_save_refusal_and_accounts_keyboard(controls, width, height, tmp_path):
    server, page, api, url, errors = controls
    identity = {'workspace': server._session['workspace'], 'session_id': 'startup:cleanup-fixture',
                'settings_session_kind': 'startup'}
    view = {**settings_panel.view(provider='machx', model=None), **identity}
    original = copy.deepcopy(view)
    writes = []
    refuse = [True]

    async def route(request):
        payload = request.request.post_data_json
        if payload['action'] == 'settings_get':
            await request.fulfill(json={'ok': True, 'result': view})
        elif payload['action'] == 'settings_save':
            writes.append(payload)
            if refuse[0]:
                await request.fulfill(status=400, json={'error': 'The settings file is busy. Try again.'})
            else:
                result = settings_panel.save(payload['key'], payload['value'], payload['scope'])
                result['settings'] = {**settings_panel.view(provider='machx', model=None), **identity}
                await request.fulfill(json={'ok': True, 'result': result})
        else:
            await api.route(request)
    await page.route('**/api/control', route)
    await page.set_viewport_size({'width': width, 'height': height})
    await page.goto(url)
    await page.locator('#dream-nav-settings').click()
    content = page.locator('#dc-settings-content')
    for section in settings_panel._RELOCATED_SECTIONS:
        await expect(content.locator(f'#dc-settings-{section}')).to_have_count(0)
    for key in settings_panel._RELOCATED_KEYS:
        await expect(content.locator(f'[data-key="{key}"]')).to_have_count(0)
    await expect(content.locator('.dc-locked')).to_have_count(0)
    field = content.get_by_label('Max output tokens', exact=True)
    await field.fill('8192')
    await content.locator('[data-key="output.max_tokens"]').get_by_role('button', name='Save', exact=True).click()
    await expect(content.locator('.dc-row-error')).to_contain_text('file is busy')
    await expect(field).to_have_value('8192')
    await expect(field).to_have_attribute('aria-invalid', 'true')
    refuse[0] = False
    await content.locator('[data-key="output.max_tokens"]').get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Saved')
    assert writes[-1] == {'action': 'settings_save', 'key': 'output.max_tokens', 'value': '8192', 'scope': 'global',
                          'expected_workspace': identity['workspace'], 'expected_session_id': identity['session_id']}
    assert view == original
    assert await page.locator('#dream-controls').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    await page.screenshot(path=f'/tmp/dream340-settings-{width}.png')
    await page.evaluate("window.accountsOpened=0; window.addEventListener('dream:accounts-open',()=>window.accountsOpened++)")
    await page.locator('#dc-tab-settings').focus()
    await page.keyboard.press('ArrowRight')
    await expect(page.locator('#dc-tab-accounts')).to_be_focused()
    await expect(page.locator('#dc-accounts')).to_be_visible()
    assert await page.evaluate('window.accountsOpened') >= 1
    assert not errors
