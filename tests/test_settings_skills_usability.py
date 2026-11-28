"""DREAM-337 Settings page, honest analytics and skill source/usage journeys."""
import copy
import re

import pytest
from playwright.async_api import expect
import test_studio_controls
from test_desktop_chat import chat  # noqa: F401
import test_workspace_library_ui

controls = test_studio_controls.controls
library = test_workspace_library_ui.library


SETTINGS = {'ok': True, 'file': '/fixture/settings.json', 'provider': 'test', 'model': 'fixture',
            'sections': [{'id': 'output', 'title': 'Output', 'intro': 'Response limits.', 'rows': [
                {'key': 'output.max_tokens', 'label': 'Maximum output', 'origin': 'global',
                 'source_text': 'Saved on this computer', 'applies': 'Next turn', 'help': 'Maximum response tokens.',
                 'value': 8192, 'edit': {'kind': 'number', 'value': 8192, 'min': 1, 'max': 99999, 'step': 1}}
            ]}]}


@pytest.fixture
async def settings_ui(controls):
    server, page, api, url, errors = controls
    settings = copy.deepcopy(SETTINGS)
    settings.update(workspace=server._session['workspace'], session_id='skills-settings', settings_session_kind='startup')
    writes = []
    refusal = []

    async def route(request):
        payload = request.request.post_data_json
        if payload['action'] == 'settings_get':
            await request.fulfill(json={'ok': True, 'result': settings})
        elif payload['action'] == 'settings_save':
            assert payload['expected_workspace'] == settings['workspace']
            assert payload['expected_session_id'] == settings['session_id']
            writes.append(payload)
            if refusal:
                await request.fulfill(status=400, json={'error': refusal[0]})
            else:
                settings['sections'][0]['rows'][0]['edit']['value'] = int(payload['value'])
                await request.fulfill(json={'ok': True, 'result': {'key': payload['key'], 'settings': settings, 'applies': 'Next turn'}})
        else:
            await api.route(request)
    await page.route('**/api/control', route)
    await page.goto(url)
    return page, api, errors, writes, refusal


async def test_settings_full_page_retains_drafts_and_save_refusal(settings_ui):
    page, api, errors, writes, refusal = settings_ui
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    await page.locator('#dream-nav-settings').click()
    await expect(page.locator('#dream-controls')).to_be_visible()
    await expect(page.locator('#dc-title')).to_have_text('Settings')
    await expect(page.locator('dialog[open]')).to_have_count(0)
    await expect(page.locator('#dream-nav-settings')).to_have_attribute('aria-current', 'page')
    field = page.get_by_label('Maximum output', exact=True)
    await field.fill('16384')
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('#dream-controls')).to_be_hidden()
    await page.locator('#dream-nav-settings').click()
    await expect(field).to_have_value('16384')
    await page.locator('#dc-tab-runtime').click()
    await page.locator('#dc-tab-settings').click()
    await expect(field).to_have_value('16384')
    refusal.append('Value could not be saved. Try again.')
    await page.locator('[data-key="output.max_tokens"]').get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('.dc-row-error')).to_contain_text('could not be saved')
    await expect(field).to_have_value('16384')
    refusal.clear()
    await page.locator('[data-key="output.max_tokens"]').get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Next turn')
    assert writes[-1]['value'] == '16384'
    assert writes[-1]['scope'] == 'global'
    for width in [1440, 390]:
        await page.set_viewport_size({'width': width, 'height': 1000 if width > 400 else 844})
        await page.screenshot(path=f'/tmp/dream337-settings-{width}.png')
        assert await page.locator('#dream-controls').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    await page.locator('#dc-tab-settings').focus()
    await page.keyboard.press('ArrowRight')
    await expect(page.locator('#dc-tab-accounts')).to_be_focused()
    await expect(page.locator('#dc-tab-accounts')).to_have_attribute('aria-selected', 'true')
    await page.keyboard.press('ArrowLeft')
    await expect(page.locator('#dc-tab-settings')).to_be_focused()
    await expect(field).to_have_value('16384')
    await page.keyboard.press('Escape')
    await expect(page.locator('#dream-controls')).to_be_hidden()
    await expect(page.locator('#dream-nav-chat')).to_have_attribute('aria-current', 'page')
    assert not errors


async def test_extensions_exclude_skills_in_list_filter_and_counts(settings_ui):
    page, _, errors, _, _ = settings_ui
    await page.locator('#dream-nav-settings').click()
    await page.locator('#dc-tab-extensions').click()
    await expect(page.locator('#dc-ext-list [data-extension="mcp:local-index"]')).to_be_visible()
    await expect(page.locator('#dc-ext-list [data-extension^="skill:"]')).to_have_count(0)
    await expect(page.locator('#dc-ext-kind option[value="skill"]')).to_have_count(0)
    assert 'Skills' not in await page.locator('#dc-ext-counts').inner_text()
    assert not errors


def analytics_data():
    failed = {'id': 'tool:memory_read', 'name': 'memory_read', 'kind': 'tool',
              'counts': {'attempted': 382, 'completed': 10, 'failed': 372, 'blocked': 0, 'cancelled': 0},
              'unconfirmed': 0, 'history': 'observed', 'severity': 'critical', 'reason': '372 confirmed failures',
              'last_observed_at': '2026-10-18T10:00:00Z'}
    return {'version': 1, 'rows': [failed], 'totals': {**failed['counts'], 'unconfirmed': 0, 'observed': 1, 'not_observed': 1},
            'high_failures': [failed], 'top_used': [failed], 'never_observed': [{'name': '<img src=x onerror=alert(1)>', 'kind': 'tool'}],
            'warnings': [], 'limitations': ['Historical failure reasons are unknown.'], 'truncated': False}


async def test_analytics_confirmed_failure_empty_history_and_retry(settings_ui):
    page, _, errors, _, _ = settings_ui
    data = analytics_data()
    await page.route('**/api/analytics', lambda route: route.fulfill(json=data))
    await page.locator('#dream-nav-settings').click()
    await page.locator('#dc-tab-analytics').click()
    await expect(page.locator('#dc-analytics-content')).to_contain_text('372 confirmed failures')
    await expect(page.locator('[data-severity=critical]')).to_have_count(2)
    assert await page.locator('#dc-analytics-content img').count() == 0
    data['never_observed'][0]['name'] = 'web_search'
    await page.locator('#dc-refresh').click()
    await expect(page.locator('.dc-health-unused')).to_contain_text('web_search')
    for width in [1440, 390]:
        await page.set_viewport_size({'width': width, 'height': 1000 if width > 400 else 844})
        await page.mouse.move(0,0)
        await page.screenshot(path=f'/tmp/dream337-analytics-{width}.png')
        assert await page.locator('#dream-controls').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    await page.route('**/api/analytics', lambda route: route.fulfill(status=503, json={'error': 'History is unavailable'}))
    await page.locator('#dc-refresh').click()
    await expect(page.locator('#dc-analytics-state')).to_contain_text('History is unavailable')
    await expect(page.locator('#dc-analytics-content')).to_be_hidden()
    data.update(rows=[], high_failures=[], top_used=[], never_observed=[])
    data['totals'] = {key: 0 for key in data['totals']}
    await page.route('**/api/analytics', lambda route: route.fulfill(json=data))
    await page.locator('#dc-analytics-state').get_by_role('button', name='Retry').click()
    await expect(page.locator('#dc-analytics-content')).to_contain_text('No recorded activity yet')
    assert await page.locator('[data-severity=critical]').count() == 0
    assert not errors


async def test_skill_usage_is_local_safe_and_editor_survives_failed_metadata(library):
    _, page, prompts, _, writes = library
    catalog = {'extensions': [{'id': 'skill:writing', 'name': 'writing', 'kind': 'skill',
                              'path': '/fixture/skills/writing/SKILL.md', 'provenance': 'dream-owned',
                              'capabilities': ['read_file', 'view_image'],
                              'usage': {'state': 'observed', 'counts': {'opened': 10, 'file_read': 6},
                                        'last_observed_at': '2026-10-18T10:00:00Z'}}]}
    await page.route('**/api/extensions', lambda r: r.fulfill(json=catalog))
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    await expect(page.locator('.skill-activity')).to_contain_text('10 opened')
    await expect(page.locator('.skill-activity')).to_contain_text('6 file read')
    await expect(page.locator('.skill-activity')).to_contain_text('dream-owned')
    for width in [1440, 390]:
        await page.set_viewport_size({'width': width, 'height': 1000 if width > 400 else 844})
        await page.locator('.skill-editor-heading').evaluate('e=>e.scrollIntoView({block:"start"})')
        await page.screenshot(path=f'/tmp/dream337-skill-usage-{width}.png')
        assert await page.locator('#dream-skills-page').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    await page.route('**/api/extensions', lambda r: r.fulfill(status=503, json={'error': 'Catalog offline'}))
    await page.get_by_role('button', name='Discard changes', exact=True).click()
    await expect(page.locator('.skill-activity')).to_contain_text('Catalog offline')
    await page.get_by_label('Skill Markdown', exact=True).fill('---\nname: writing\ndescription: Edited\n---\n\nKeep my draft')
    await page.locator('.skill-activity').get_by_role('button', name='Retry activity').click()
    await expect(page.get_by_label('Skill Markdown', exact=True)).to_have_value(re.compile('Keep my draft'))
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('.library-status').first).to_contain_text('Skill saved')
    assert writes[-1]['save_mode'] == 'personal'
    assert not prompts


async def test_skill_global_destination_is_explicit(library):
    _, page, _, _, writes = library
    data = {'name': 'writing', 'description': 'Write clearly', 'origin': 'bundled', 'managed': False,
            'content': '---\nname: writing\ndescription: Write clearly\n---\n\nRead before editing.',
            'sha256': 'v1', 'save_mode': 'global', 'save_modes': ['global', 'personal'],
            'global_target': '/fixture/global/writing/SKILL.md', 'edit_target': '/fixture/personal/writing/SKILL.md'}

    async def detail(route):
        if route.request.method == 'GET':
            await route.fulfill(json=data)
        else:
            await route.fallback()
    await page.route('**/api/skills/writing', detail)
    await page.route('**/api/extensions', lambda r: r.fulfill(json={'extensions': []}))
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    await expect(page.get_by_label('Skill save destination')).to_have_value('global')
    await expect(page.locator('.skill-save-destination')).to_have_text('Updates the global skill file.')
    await page.locator('.skill-save-location summary').click()
    await expect(page.locator('.skill-save-location')).to_contain_text('/fixture/global/writing/SKILL.md')
    await page.get_by_label('Skill Markdown', exact=True).fill(data['content']+'\nGlobal change')
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Global skill file saved')
    assert writes[-1]['save_mode'] == 'global'
