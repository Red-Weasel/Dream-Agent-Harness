"""DREAM-396 live context rewrite controls, with inert provider responses only."""
import asyncio
import copy
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import expect
from test_studio_controls import controls as _studio_controls

from dream.desktop.startup import context_management_choice
from dream.gui import settings_panel

controls = _studio_controls


@pytest.fixture
async def rewrite_ui(controls):
    server, page, api, url, errors = controls
    state = {'session_id': 'rewrite-fixture', 'supported': True, 'enabled': False, 'available': False,
             'mode': 'off', 'manager': 'companion', 'schedule': 'manual', 'rewrite_at': 50,
             'rewrite_tokens': 64000, 'target': 25, 'companion_model': 'fixture-helper',
             'maintenance': {'state': 'off'}, 'history': []}
    server._session_source['session_id'] = state['session_id']
    writes, failures, pauses = [], [], []

    async def route(r):
        payload = r.request.post_data_json
        if payload.get('action') != 'context_management':
            await api.route(r)
            return
        assert r.request.headers['x-dream-token'] == server.token
        assert payload['session_id'] == state['session_id']
        if payload['op'] != 'status':
            writes.append(payload)
            if failures:
                await r.fulfill(status=409, json={'error': failures[0]})
                return
            if payload['op'] == 'configure':
                state.update({k: v for k, v in payload.items() if k not in ('action', 'op', 'session_id')})
                state['enabled'] = state['mode'] != 'off'
                if state['mode'] != 'off':
                    state['manager'] = state['mode']
            else:
                state['maintenance'] = {'state': 'idle', 'result': 'no_change', 'before': 1200, 'after': 1200,
                                        'revision': 1, 'last_attempt': '2026-10-24T12:00:00Z'}
        response = copy.deepcopy(state)
        if pauses and payload['op'] != 'status':
            await pauses[0].wait()
        await r.fulfill(json={'ok': True, 'result': response})

    await page.route('**/api/control', route)
    await page.goto(url)
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('#ctx-rewrite')).to_be_enabled()
    return server, page, state, writes, failures, pauses, errors


async def test_cycle_preserves_manager_and_explicit_off_without_review(rewrite_ui):
    _, page, state, writes, _, _, errors = rewrite_ui
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Off')
    assert writes == []  # Opening the page only reads status.
    for label, schedule in [('Auto', 'auto'), ('Manual', 'manual'), ('Every turn', 'turn'), ('At 64k', 'threshold')]:
        await page.locator('#ctx-rewrite').focus()
        await page.keyboard.press('Enter')
        await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · ' + label)
        assert writes[-1]['mode'] == 'companion' and writes[-1]['schedule'] == schedule
        assert writes[-1]['companion_model'] == 'fixture-helper'
    await page.locator('#ctx-rewrite').click()
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Off')
    assert writes[-1]['mode'] == 'off' and all(w['op'] == 'configure' for w in writes)
    assert not state['enabled'] and errors == []


async def test_details_drafts_review_failure_and_keyboard(rewrite_ui):
    _, page, state, writes, failures, _, errors = rewrite_ui
    await page.locator('#ctx-rewrite').click()
    await page.locator('#ctx-rewrite-settings').click()
    dialog = page.get_by_role('dialog', name='Context rewrite settings and history')
    await expect(dialog).to_be_visible()
    await dialog.get_by_label('Context rewrite schedule', exact=True).select_option('threshold')
    await dialog.get_by_label('Context rewrite token threshold', exact=True).fill('96000')
    await dialog.get_by_role('button', name='Refresh live context').click()
    await expect(dialog.get_by_label('Context rewrite token threshold', exact=True)).to_have_value('96000')
    failures.append('The session changed. Nothing was applied.')
    await dialog.get_by_role('button', name='Apply to this session').click()
    await expect(dialog.get_by_role('status')).to_contain_text('Nothing was applied')
    assert state['rewrite_tokens'] == 64000
    await expect(dialog.get_by_label('Context rewrite token threshold', exact=True)).to_have_value('96000')
    failures.clear()
    await dialog.get_by_role('button', name='Apply to this session').click()
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · At 96k')
    await dialog.get_by_role('button', name='Review now', exact=True).click()
    await expect(dialog.get_by_label('Last context review', exact=True)).to_contain_text('no change')
    await expect(dialog.get_by_label('Last context review', exact=True)).to_contain_text('1,200 → 1,200')
    assert writes[-1]['op'] == 'review'
    await page.keyboard.press('Escape')
    await expect(dialog).not_to_be_visible()
    await expect(page.locator('#ctx-rewrite-settings')).to_be_focused()
    assert errors == []


async def test_changed_session_ignores_late_configuration(rewrite_ui):
    server, page, state, writes, _, pauses, errors = rewrite_ui
    wait = asyncio.Event()
    pauses.append(wait)
    await page.locator('#ctx-rewrite').click()
    await expect(page.locator('#ctx-rewrite')).to_be_disabled()
    assert writes[-1]['session_id'] == 'rewrite-fixture'
    state.update(session_id='second-fixture', mode='off', enabled=False)
    server._session_source['session_id'] = state['session_id']
    await page.evaluate("""window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'second-fixture'};
      window.dispatchEvent(new CustomEvent('dream:session',{detail:window.DREAM_SESSION}));""")
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Off')
    wait.set()
    await expect(page.locator('#ctx-rewrite')).to_be_enabled()
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Off')
    assert errors == []


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_context_controls_responsive_and_unsupported(rewrite_ui, width, height):
    _, page, state, writes, _, _, errors = rewrite_ui
    await page.set_viewport_size({'width': width, 'height': height})
    await page.locator('#ctx-rewrite-settings').click()
    dialog = page.get_by_role('dialog', name='Context rewrite settings and history')
    await expect(dialog).to_be_in_viewport()
    assert await dialog.evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    assert await page.locator('.ctx-rewrite-controls').evaluate('e => e.getBoundingClientRect().right <= innerWidth + 1')
    # The existing 390px provider sidebar extends beyond the viewport; this control must not add overflow.
    assert await page.evaluate("(() => {const e=document.querySelector('.ctx-rewrite-controls'),width=document.documentElement.scrollWidth;e.style.display='none';const baseline=document.documentElement.scrollWidth;e.style.display='';return width<=baseline;})()")
    state.update(supported=False, reason='Native SDK/CLI context is not exposed to Dream.')
    await dialog.get_by_role('button', name='Refresh live context').click()
    await expect(dialog.get_by_role('button', name='Apply to this session')).to_be_disabled()
    await expect(dialog.get_by_role('button', name='Review now', exact=True)).to_be_disabled()
    await expect(dialog.get_by_role('status')).to_contain_text('not exposed')
    capture = Path('/tmp/dream396-ui')
    capture.mkdir(exist_ok=True)
    await page.screenshot(path=str(capture / f'context-rewrite-{width}.png'))
    assert writes == [] and errors == []


@pytest.mark.parametrize('provider', ['anthropic', 'codex', 'grok', 'antigravity', 'copilot'])
def test_shared_signin_launch_uses_explicit_rewrite_choice(provider):
    request = {'context_self_edit': True, 'context_management': {'mode': 'companion', 'schedule': 'step',
               'rewrite_tokens': 96000, 'companion_model': 'helper-model'}}
    choice = {'kind': 'provider', 'provider': provider, 'shared_signin': True}
    value = context_management_choice(request, choice)
    assert value['mode'] == 'companion' and value['schedule'] == 'step' and value['rewrite_tokens'] == 96000
    assert context_management_choice({'context_self_edit': False}, choice)['mode'] == 'off'


@pytest.mark.parametrize('bad', [True, 0, 4000, 2000001, '64000'])
def test_launch_rejects_invalid_threshold_before_work(bad):
    with pytest.raises(ValueError):
        context_management_choice({'context_management': {'mode': 'self', 'rewrite_tokens': bad}},
                                  {'kind': 'attach', 'provider': 'machx'})


def test_native_launch_rejects_enabled_but_allows_explicit_off():
    choice = {'kind': 'provider', 'provider': 'anthropic', 'shared_signin': False}
    with pytest.raises(ValueError, match='Native SDK/CLI'):
        context_management_choice({'context_self_edit': True}, choice)
    assert context_management_choice({'context_self_edit': False}, choice)['mode'] == 'off'


def test_settings_controls_cover_text_choices_and_token_range():
    rows = {name: settings_panel._row('behaviour.' + name, value, 'default', {}) for name, value in {
        'context_manager': 'self', 'context_schedule': 'manual', 'context_rewrite_tokens': 64000,
        'context_rewrite_at': 50, 'context_target': 25, 'context_companion_model': ''}.items()}
    assert rows['context_manager']['edit']['choices'] == ['self', 'companion']
    assert 'step' in rows['context_schedule']['edit']['choices']
    assert rows['context_rewrite_tokens']['edit']['max'] == 2000000
    # DREAM-439: the companion is a dropdown of the session provider's known models, never a text box.
    assert rows['context_companion_model']['edit']['kind'] == 'choice'
    assert rows['context_companion_model']['edit']['choices'] == ['']
    assert rows['context_companion_model']['edit']['labels'][''] == 'Same as conversation model'
    from dream.core.model_picker import known_models
    known = [row['id'] for row in known_models('anthropic', 'shared')]
    edit = settings_panel._row('behaviour.context_companion_model', 'saved-helper', 'default', {}, provider='anthropic')['edit']
    assert known and edit['choices'] == ['', *known, 'saved-helper'] and edit['value'] == 'saved-helper'
    assert 'saved' in edit['labels']['saved-helper']


async def test_saved_companion_choice_is_visible_and_session_fenced(controls):
    server, page, api, url, errors = controls
    server._session_source['session_id'] = 'settings-fixture'
    row = settings_panel._row('behaviour.context_companion_model', '', 'default', {}, provider='anthropic')
    chosen = row['edit']['choices'][1]
    view = {'ok': True, 'provider': 'anthropic', 'model': 'fixture', 'file': '/fixture/settings.json',
            'workspace': server._session['workspace'], 'session_id': 'settings-fixture',
            'settings_session_kind': 'running',
            'sections': [{'id': 'behaviour', 'title': 'Context behavior', 'rows': [row]}]}
    writes = []

    async def route(r):
        payload = r.request.post_data_json
        if payload['action'] == 'settings_get':
            await r.fulfill(json={'ok': True, 'result': view})
        elif payload['action'] == 'settings_save':
            writes.append(payload)
            row['value'] = row['edit']['value'] = payload['value']
            await r.fulfill(json={'ok': True, 'result': {'key': row['key'], 'settings': view,
                                                       'applies': 'Saved default; live Chat is unchanged.'}})
        else:
            await api.route(r)
    await page.route('**/api/control', route)
    await page.goto(url)
    await page.locator('#dream-nav-settings').click()
    section = page.locator('[data-section="behaviour"]')
    await section.locator('summary').first.click()
    control = section.get_by_role('combobox', name='Ctx Rewrite: companion model', exact=True)
    await expect(control).to_be_visible()
    await expect(control).to_have_value('')
    await expect(control.locator('option:checked')).to_have_text('Same as conversation model')
    await expect(section.get_by_role('textbox', name='Ctx Rewrite: companion model')).to_have_count(0)
    await control.select_option(chosen)
    await section.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#dc-feedback')).to_contain_text('Saved default')
    assert writes == [{'action': 'settings_save', 'key': 'behaviour.context_companion_model',
                       'value': chosen, 'scope': 'global',
                       'expected_workspace': view['workspace'], 'expected_session_id': 'settings-fixture'}]
    assert errors == []


async def test_live_companion_is_chosen_from_session_provider_list(rewrite_ui):
    _, page, state, writes, _, _, errors = rewrite_ui
    reads = []

    async def catalog(route):
        req = route.request
        values = req.post_data_json if req.method == 'POST' else {
            key: value[0] for key, value in parse_qs(urlparse(req.url).query).items()}
        reads.append(values)
        await route.fulfill(json={'ok': True, 'result': {
            'provider': values['provider'], 'transport': values['transport'], 'state': 'signed_out',
            'error': 'Fixture sign-in absent.', 'models': [], 'fallback': [
                {'id': 'codex-known', 'label': 'Codex known', 'efforts': [], 'catalog_source': 'bundled', 'suggested': True}]}})
    await page.route('**/api/model-catalog**', catalog)
    state.update(provider='codex', model='fixture-main', mode='companion', manager='companion', enabled=True)
    await page.locator('#ctx-rewrite-settings').click()
    dialog = page.get_by_role('dialog', name='Context rewrite settings and history')
    companion = dialog.get_by_role('combobox', name='Context companion model', exact=True)
    # DREAM-439: the list is the session provider's; a signed-out list falls back to Dream's known models.
    await expect(companion.locator('option[value="codex-known"]')).to_have_text('Codex known · suggested')
    await expect(companion).to_have_value('fixture-helper')
    await expect(companion.locator('option[value="fixture-helper"]')).to_have_text('fixture-helper · saved')
    await expect(dialog.get_by_role('textbox', name='Context companion model')).to_have_count(0)
    assert reads and all(values == {'provider': 'codex', 'transport': 'shared'} for values in reads)
    await companion.select_option('codex-known')
    await dialog.get_by_role('button', name='Apply to this session').click()
    for _ in range(100):
        if writes:
            break
        await asyncio.sleep(.05)
    assert writes[-1]['op'] == 'configure' and writes[-1]['companion_model'] == 'codex-known'
    assert errors == []


async def test_real_edit_previews_owner_and_safe_text_survive_refresh(rewrite_ui, tmp_path):
    from dream.core.context_file import ContextFile
    from test_context_file import conversation, replace_block

    _, page, state, writes, _, _, errors = rewrite_ui
    messages = conversation()
    messages[2]['content'] = 'Original <script>window.contextCanary=1</script>\n' + 'x' * 2100
    mirror = ContextFile(tmp_path, state['session_id'])
    mirror.publish(messages)
    after = 'Kept <img src=x onerror="window.contextCanary=2"> essential result.'
    replace_block(mirror, 'm000003', after)
    reconciled = mirror.reconcile(messages)
    assert reconciled.record['changes'][0]['truncated'] is True
    state.update(mirror.view(), mode='self', manager='self', schedule='manual', available=True,
                 enabled=True, provider='codex', model='fixture-main', tokens=reconciled.record['tokens_after'], window=250000,
                 maintenance={'state': 'idle', 'result': 'applied',
                              'before': reconciled.record['tokens_before'], 'after': reconciled.record['tokens_after'],
                              'revision': 1, 'last_attempt': '2026-10-24T12:00:00Z'})
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    await page.locator('#ctx-rewrite-settings').click()
    dialog = page.get_by_role('dialog', name='Context rewrite settings and history')
    await expect(dialog.get_by_label('Context owner', exact=True)).to_contain_text('codex · fixture-main')
    await expect(dialog.get_by_label('Context file path', exact=True)).to_have_text(str(mirror.path))
    edit = dialog.locator('[data-context-edit="1"]')
    await edit.locator('summary').click()
    await expect(edit.get_by_label('Before context edit', exact=True)).to_contain_text('<script>window.contextCanary=1</script>')
    await expect(edit.get_by_label('After context edit', exact=True)).to_have_text(after)
    await expect(edit).to_contain_text('Preview truncated')
    assert await edit.locator('script,img').count() == 0
    assert await page.evaluate('window.contextCanary === undefined')
    await dialog.get_by_role('button', name='Refresh live context').click()
    await expect(edit).to_have_attribute('open', '')
    await expect(edit.get_by_label('After context edit', exact=True)).to_have_text(after)
    await edit.scroll_into_view_if_needed()
    capture = Path('/tmp/dream396-ui')
    capture.mkdir(exist_ok=True)
    await page.screenshot(path=str(capture / 'context-rewrite-real-edit-1440.png'))
    assert writes == [] and errors == []


@pytest.mark.parametrize('provider', ['machx', 'anthropic', 'codex', 'grok', 'antigravity'])
def test_checkbox_only_launch_is_automatic_and_explicit_manual_is_preserved(provider):
    choice = {'kind': 'attach' if provider == 'machx' else 'provider',
              'provider': provider, 'shared_signin': True}
    assert context_management_choice({'context_self_edit': True}, choice)['schedule'] == 'auto'
    explicit = {'context_management': {'mode': 'self', 'schedule': 'manual'}}
    assert context_management_choice(explicit, choice)['schedule'] == 'manual'
