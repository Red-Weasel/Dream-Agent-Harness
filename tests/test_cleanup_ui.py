"""DREAM-340 owner-facing cleanup journeys against shipped assets, no providers."""
from copy import deepcopy
from pathlib import Path

import pytest
from playwright.async_api import expect
import test_studio_controls

controls = test_studio_controls.controls

ARTIFACTS = Path(__file__).resolve().parents[1] / 'artifacts/dream-cleanup-review-20261018'


async def setup(page):
    calls = []
    state = {'reject': None, 'fail_read': False, 'login_state': 'connected'}
    accounts = {'accounts': [
        {'provider': 'anthropic', 'signin_provider': 'anthropic', 'label': 'Claude', 'status': 'signed_in',
         'detail': 'Shared sign-in already available to Chat and Bots.'},
        {'provider': 'codex', 'label': 'Codex', 'status': 'signed_out', 'detail': 'Connect your account.'}],
        'api_keys': [{'provider': p, 'label': label, 'configured': False, 'saved': False,
                      'detail': 'No saved API key.'} for p, label in [('openai', 'OpenAI'), ('xai', 'xAI')]]}

    async def account_route(route):
        if route.request.method == 'GET':
            if state['fail_read']:
                await route.fulfill(status=503, json={'error': 'Account status unavailable. Retry refresh.'})
            else:
                await route.fulfill(json=deepcopy(accounts))
            return
        payload = route.request.post_data_json
        calls.append(payload)
        if state['reject']:
            await route.fulfill(status=409, json={'error': state['reject']})
            return
        result = {'message': 'Account updated.'}
        if payload['action'] == 'signin_start':
            result = {'provider': payload['provider'], 'login_id': 'fixture-login', 'state': 'pending',
                      'url': 'https://signin.example.test/approve', 'message': 'Approve access in your browser.'}
        elif payload['action'] == 'signin_status':
            result = {'state': state['login_state'], 'message': 'Browser approval verified.'}
            if result['state'] == 'connected':
                accounts['accounts'][1].update(status='signed_in', detail='Shared account connected.')
        elif payload['action'] == 'api_key_save':
            for row in accounts['api_keys']:
                if row['provider'] == payload['provider']:
                    row.update(configured=True, saved=True, detail='Stored in the system keyring.')
        await route.fulfill(json={'ok': True, 'result': result})

    async def agent_route(route):
        await route.fulfill(json={'version': 1, 'revision': 1, 'session_id': 'chat-test', 'available': True,
            'definitions': [{'id': 'reviewer', 'name': 'Reviewer', 'provider': 'codex',
                'instructions': 'Review the changes and report missing verification.',
                'model': '', 'effort': None, 'trigger': 'manual', 'mode': 'review', 'builtin': True}],
            'runs': [], 'choices': [{'key': 'codex', 'label': 'Codex', 'available': True}]})

    # Register before navigation, including popup context routing. No live auth reads.
    await page.route('**/api/accounts', account_route)
    await page.route('**/api/dream-agents', agent_route)
    await page.context.route('https://signin.example.test/**', lambda route: route.fulfill(
        content_type='text/html', body='<title>Fixture approval</title><h1>Approve account access</h1>'))
    return calls, state, accounts


async def capture(page, name):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(ARTIFACTS / name))


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_chat_pills_hide_retired_controls_and_keep_keyboard_geometry(controls, width, height):
    server, page, api, url, errors = controls
    await setup(page)
    await page.set_viewport_size({'width': width, 'height': height})
    await page.goto(url)
    await page.get_by_role('button', name='Tools', exact=True).click()
    dock = page.locator('#chat-tools-dock')
    tabs = dock.get_by_role('tab')
    assert await tabs.all_text_contents() == ['Dream Agents', 'Prompt optimizer', 'Design',
        'Checkpoints', 'Metrics', 'Diff', 'Side question', 'Checkup']
    assert await page.locator('#dream-council, #ct-tab-conversation, #ct-tab-automation').count() == 0
    assert await page.locator('script[src="/assets/council.js"], script[src="/assets/session-automation.js"]').count() == 0
    # Dream Agents is the owner's launcher (agent, provider, model, effort, prompt): no saved definitions or
    # instructions to edit there any more. DREAM-780: Model and Effort show once a provider is picked; until then
    # the agent runs on its own model.
    for name in ('Agent', 'Provider', 'Prompt for this agent'):
        await expect(dock.get_by_label(name, exact=True)).to_be_visible()
    await dock.locator('.ct-provider-pill[data-provider="codex"]').click()
    for name in ('Model', 'Reasoning effort'):
        await expect(dock.get_by_label(name, exact=True)).to_be_visible()
    assert await dock.get_by_label('Instructions', exact=True).count() == 0
    await tabs.first.focus()
    await page.keyboard.press('ArrowRight')
    await expect(page.get_by_role('tab', name='Prompt optimizer', exact=True)).to_be_focused()
    await expect(dock.locator('#po-draft')).to_be_visible()
    await page.keyboard.press('Home')
    await expect(tabs.first).to_be_focused()
    assert await tabs.first.evaluate('n=>getComputedStyle(n).borderTopLeftRadius') == '6px'   # DREAM-780: a flat tab strip, not round pills
    assert await dock.evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    if width > 900:
        edge = page.get_by_role('separator', name='Resize tools panel')
        await edge.focus()
        before = float(await edge.get_attribute('aria-valuenow'))
        await page.keyboard.press('ArrowLeft')
        assert float(await edge.get_attribute('aria-valuenow')) > before
        await page.wait_for_function("""() => {
            const m=document.querySelector('#main').getBoundingClientRect();
            const c=document.querySelector('.composer').getBoundingClientRect();
            return Math.abs((m.left+m.right-c.left-c.right)/2)<2;
        }""")
    else:
        # on a phone the eight tabs either wrap or sit on one strip that scrolls sideways (as now): none is cut off
        boxes = await tabs.evaluate_all('nodes=>nodes.map(n=>n.getBoundingClientRect().top)')
        assert len(set(boxes)) > 1 or await tabs.first.evaluate('n=>n.parentElement.scrollWidth>n.parentElement.clientWidth')
        await tabs.last.scroll_into_view_if_needed()
        await expect(tabs.last).to_be_in_viewport()
        assert await page.locator('#main').evaluate('n=>n.inert')
    await capture(page, f'chat-tools-{width}.png')
    await page.keyboard.press('Escape')
    await expect(dock).to_be_hidden()
    await expect(page.get_by_role('button', name='Tools', exact=True)).to_be_focused()
    assert not errors


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_accounts_share_signed_in_status_and_browser_approval(controls, width, height):
    server, page, api, url, errors = controls
    calls, _, _ = await setup(page)
    await page.set_viewport_size({'width': width, 'height': height})
    await page.goto(url)
    await page.locator('#dream-nav-settings').click()
    await page.get_by_role('tab', name='Accounts', exact=True).click()
    signed_in = page.locator('.da-account').filter(has=page.get_by_role('heading', name='Claude', exact=True))
    await expect(signed_in).to_contain_text('Signed in')
    await expect(page.locator('#dream-frontier-anthropic')).to_have_attribute('data-account-status', 'signed_in')
    await expect(signed_in.get_by_role('button', name='Sign out', exact=True)).to_be_visible()
    assert await signed_in.get_by_role('button', name='Sign in with browser').count() == 0
    codex = page.locator('.da-account').filter(has=page.get_by_role('heading', name='Codex', exact=True))
    async with page.expect_popup() as opened:
        await codex.get_by_role('button', name='Sign in with browser').click()
    popup = await opened.value
    await expect(popup.get_by_role('heading', name='Approve account access')).to_be_visible()
    assert await popup.evaluate('window.opener===null')
    await expect(codex).to_contain_text('Signed in')
    assert calls[0] == {'action': 'signin_start', 'provider': 'codex', 'method': 'browser'}
    assert any(c['action'] == 'signin_status' for c in calls)
    assert await page.locator('#dream-controls').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert await page.evaluate("DreamFrontiers.state().controls.codex.signed_in") is True
    await capture(page, f'accounts-{width}.png')
    await page.get_by_label('xAI API key', exact=True).scroll_into_view_if_needed()
    await capture(page, f'api-keys-{width}.png')
    await popup.close()
    assert not errors


async def test_api_keys_mask_clear_and_refusal_does_not_claim_saved(controls):
    _, page, api, url, errors = controls
    calls, state, _ = await setup(page)
    await page.goto(url)
    await page.locator('#dream-nav-settings').click()
    await page.get_by_role('tab', name='Accounts', exact=True).click()
    for provider, label in [('openai', 'OpenAI'), ('xai', 'xAI')]:
        field = page.get_by_label(label + ' API key', exact=True)
        await expect(field).to_have_attribute('type', 'password')
        secret = 'fixture-only-secret-' + provider
        await field.fill(secret)
        await page.get_by_role('button', name='Refresh accounts').click()
        await expect(field).to_have_value(secret)
        await field.locator('xpath=ancestor::form').get_by_role('button', name='Save key', exact=True).click()
        await expect(field).to_have_value('')
        await expect(field.locator('xpath=ancestor::form')).to_contain_text('Configured')
        assert calls[-1] == {'action': 'api_key_save', 'provider': provider, 'key': secret}
        assert secret not in await page.content()
        assert secret not in await page.evaluate('JSON.stringify({...localStorage})')
        assert secret not in await page.evaluate('JSON.stringify({...sessionStorage})')
    state['reject'] = 'Keyring locked. Unlock it and save again.'
    field = page.get_by_label('OpenAI API key', exact=True)
    await field.fill('refused-fixture-secret')
    await field.locator('xpath=ancestor::form').get_by_role('button', name='Save key', exact=True).click()
    await expect(page.locator('.da-status')).to_have_text(state['reject'])
    await expect(field).to_have_value('')
    assert 'refused-fixture-secret' not in await page.content()
    await capture(page, 'accounts-save-refused.png')
    state['fail_read'] = True
    await page.get_by_role('button', name='Refresh accounts').click()
    await expect(page.locator('.da-status')).to_contain_text('Account status unavailable')
    assert not errors


async def test_refused_signin_keeps_account_signed_out_and_closes_blank_popup(controls):
    _, page, _, url, errors = controls
    calls, state, _ = await setup(page)
    state['reject'] = 'Sign-in unavailable. Unlock the keyring and retry.'
    await page.goto(url)
    await page.locator('#dream-frontier-codex').click()
    codex = page.locator('.da-account').filter(has=page.get_by_role('heading', name='Codex', exact=True))
    async with page.expect_popup() as opened:
        await codex.get_by_role('button', name='Sign in with browser').click()
    popup = await opened.value
    await expect(page.locator('.da-status')).to_have_text(state['reject'])
    await expect(codex).to_contain_text('Signed out')
    assert popup.is_closed()
    assert calls == [{'action': 'signin_start', 'provider': 'codex', 'method': 'browser'}]
    await expect(page.locator('#dream-frontier-codex')).to_have_attribute('data-account-status', 'signed_out')
    assert not errors


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_settings_legacy_diagnostics_and_duplicates_hidden_without_mutation(controls, width, height):
    server, page, _, url, errors = controls
    await setup(page)
    def row(key, label, edit=None):
        return {'key': key, 'label': label, 'edit': edit, 'value': 4096,
                'help': 'Fixture preference.', 'origin': 'default', 'source_text': 'Default',
                'applies': 'Next conversation'}
    number = {'kind': 'number', 'min': 1, 'max': 100000, 'step': 1, 'value': 4096}
    view = {'ok': True, 'file': 'runtime-settings.json', 'provider': 'test', 'model': 'fixture',
        'workspace': server._session['workspace'], 'session_id': 'cleanup-settings', 'settings_session_kind': 'startup',
        'sections': [
            {'id': section, 'title': label, 'rows': [row(section + '.setting', label, number)]}
            for section, label in [('roles', 'Roles'), ('council', 'Council'), ('engine', 'Local engine layout'),
                                   ('permissions', 'Permissions'), ('media', 'Media')]] + [
            {'id': 'output', 'title': 'Output & reasoning', 'intro': 'Control response limits.', 'rows': [
                row('output.max_tokens', 'Max output tokens', number),
                row('output.ceiling', 'Output a turn may use now'),
                row('behaviour.response_style', 'Response style', {'kind': 'choice', 'choices': ['default'], 'value': 'default'})]}]}
    calls = []
    async def settings_route(route):
        body = route.request.post_data_json
        if body.get('action') == 'settings_get':
            await route.fulfill(json={'ok': True, 'result': view})
        else:
            calls.append(body)
            await route.fallback()
    await page.route('**/api/control', settings_route)
    await page.set_viewport_size({'width': width, 'height': height})
    await page.goto(url)
    await page.locator('#dream-nav-settings').click()
    content = page.locator('#dc-settings-content')
    await expect(content.get_by_label('Max output tokens', exact=True)).to_be_visible()
    assert await content.locator('[data-key]').count() == 1
    for text in ['Roles', 'Council', 'Local engine layout', 'Permissions', 'Media', 'Response style', 'Output a turn may use now']:
        assert text not in await content.inner_text()
    assert not any(c.get('action') == 'settings_save' for c in calls)
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    await capture(page, f'settings-clean-{width}.png')
    assert not errors


async def test_factory_signin_keeps_native_flow_without_opening_shared_accounts(controls):
    _, page, _, url, errors = controls
    calls, _, _ = await setup(page)
    native = []
    async def route(request):
        payload = request.request.post_data_json
        if payload.get('action') == 'provider_login':
            native.append(payload)
            await request.fulfill(json={'ok': True, 'result': {'status': 'launched', 'message': 'Native sign-in window opened.'}})
        else:
            await request.fallback()
    await page.route('**/api/control', route)
    await page.goto(url)
    await page.evaluate("document.documentElement.dataset.dreamView='deepsleep'")
    await page.evaluate("DreamFrontiers.login('codex')")
    assert native == [{'action': 'provider_login', 'provider': 'codex'}]
    assert not any(call.get('action') == 'signin_start' for call in calls)
    assert await page.evaluate('document.documentElement.dataset.dreamView') == 'deepsleep'
    assert await page.evaluate('DreamFrontiers.state().message') == 'Native sign-in window opened.'
    assert not errors
