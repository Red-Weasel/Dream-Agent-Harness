"""Account pills use verified account states, never Council membership or launch receipts."""
import copy

import pytest
from playwright.async_api import async_playwright, expect

from dream.core.provider_login import LoginRequests
from dream.core.signin import LABELS
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_council_ui import CouncilAPI

FRONTIERS = [('anthropic', 'Claude'), ('grok', 'Grok'), ('antigravity', 'Gemini'), ('codex', 'Codex')]
GEMINI_NOT_INSTALLED = "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."


@pytest.fixture
async def accounts_page(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    server = StudioServer(EventBus(), session={'session_id': 'accounts-fixture', 'workspace': str(tmp_path), 'provider': 'fixture', 'model': 'fixture'})
    url = await server.start()
    council = CouncilAPI()
    requests = LoginRequests(True)
    account = {
        'fail': False,
        'reads': [],
        'writes': [],
        'token': server.token,
        'accounts': [],
    }
    for provider in ('anthropic', 'codex', 'grok', 'antigravity', 'copilot'):
        signin_provider = 'gemini' if provider == 'antigravity' else provider
        account['accounts'].append({
            'provider': provider,
            'signin_provider': signin_provider,
            'label': LABELS[signin_provider],
            'status': 'signed_out',
            'detail': 'Sign in to use this account in Dream and Bots.',
        })
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    # Its row is what the Accounts service gives now: managed by Antigravity, with the sentence for "not installed".
    account['accounts'][3].update(managed_by='antigravity', detail=GEMINI_NOT_INSTALLED)
    async def control(route):
        payload = route.request.post_data_json
        if payload['action'] in ('provider_login', 'provider_login_status'):
            assert route.request.headers['x-dream-token'] == server.token
            council.login_calls.append(payload)
            result = requests.control(payload)
            if payload['action'] == 'provider_login':
                requests.ack(result['id'], result['provider'], 'launched')
            await route.fulfill(json={'ok': True, 'result': result})
        else:
            await council.route(route)
    async def account_route(route):
        request = route.request
        if request.method != 'GET':
            account['writes'].append(request.post_data_json)
            await route.fulfill(status=405, json={'error': 'Unexpected account write'})
            return
        account['reads'].append(request.headers)
        if account['fail']:
            await route.fulfill(status=503, json={'error': 'Account fixture offline'})
            return
        await route.fulfill(json={
            'accounts': copy.deepcopy(account['accounts']),
            'api_keys': [],
        })
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 1100}, reduced_motion='reduce')
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.set_default_timeout(4000)
            await page.route('**/api/control', control)
            await page.route('**/api/accounts', account_route)
            await page.route('**/api/deepsleep', lambda route: route.fulfill(json={'nodes': [], 'links': [], 'receipts': [], 'providers': []}))
            await page.route(
                '**/api/accounts/usage*',
                lambda route: route.fulfill(json={'usage': []}),
            )
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#dream-frontier-codex')).to_have_attribute('data-account-status', 'signed_out')
            yield page, council, requests, account, errors
            await browser.close()
    finally:
        await server.stop()


async def test_pills_are_spaced_login_actions_not_roster_switches(accounts_page):
    page, council, _, account, errors = accounts_page
    root = page.locator('html')
    await expect(root).to_have_attribute('data-dream-view', 'chat')
    await expect(page.locator('#dream-frontiers .dream-frontier-pill')).to_have_count(4)

    positions = []
    for key, label in FRONTIERS:
        pill = page.locator('#dream-frontier-' + key)
        await expect(pill).to_have_attribute('aria-label', f'Sign in to {label} · signed out')
        assert await pill.get_attribute('aria-pressed') is None
        box = await pill.bounding_box()
        assert box is not None
        positions.append(box)
    assert all(
        after['y'] >= before['y'] + before['height'] + 8
        for before, after in zip(positions, positions[1:])
    )

    gemini = page.locator('#dream-frontier-antigravity')
    await gemini.click()
    await expect(root).to_have_attribute('data-dream-view', 'settings')
    await expect(page.get_by_role('tab', name='Accounts', exact=True)).to_have_attribute(
        'aria-selected', 'true'
    )
    panel = page.get_by_role('tabpanel', name='Accounts', exact=True)
    await expect(panel).to_be_visible()
    card = panel.locator('.da-account').filter(
        has=page.get_by_role('heading', name='Gemini', exact=True)
    )
    # DREAM-834: the Gemini card says where its sign-in lives and has no sign-in control; another card still has one.
    await expect(card.get_by_text(GEMINI_NOT_INSTALLED, exact=True)).to_be_visible()
    await expect(card.get_by_role('button')).to_have_count(0)
    claude_card = panel.locator('.da-account').filter(has=page.get_by_role('heading', name='Claude', exact=True))
    await expect(claude_card.get_by_role('button', name='Sign in with browser', exact=True)).to_be_visible()
    await expect(gemini).to_have_attribute('data-account-status', 'signed_out')
    await expect(page.locator('#dream-frontier-feedback')).to_be_hidden()
    assert not any(call['action'] == 'provider_login' for call in council.login_calls)
    assert not any(call['action'] == 'council_configure' for call in council.calls)
    assert not account['writes']
    assert account['reads']
    assert all(headers.get('x-dream-token') == account['token'] for headers in account['reads'])
    assert not errors


async def test_only_verified_accounts_turn_green_and_status_is_in_tooltip(accounts_page):
    page, _, _, account, errors = accounts_page
    rows = {row['provider']: row for row in account['accounts']}
    signed_in_detail = 'Saved sign-in shared with Bots. Model access has not been tested.'
    unknown_detail = 'System keyring unavailable or locked. Unlock it and retry.'
    rows['anthropic'].update(status='signed_in', detail=signed_in_detail)
    rows['grok'].update(status='unknown', detail=unknown_detail)

    claude = page.locator('#dream-frontier-anthropic')
    await claude.click()
    panel = page.get_by_role('tabpanel', name='Accounts', exact=True)
    await expect(panel).to_be_visible()
    await page.evaluate('DreamFrontiers.refresh()')

    expected = {
        'anthropic': ('signed in', 'rgb(88, 201, 138)'),
        'grok': ('account unverified', 'rgb(242, 193, 78)'),
        'antigravity': ('signed out', 'rgb(255, 85, 102)'),
        'codex': ('signed out', 'rgb(255, 85, 102)'),
    }
    for key, pill_label in FRONTIERS:
        row = rows[key]
        status_label, color = expected[key]
        pill = page.locator('#dream-frontier-' + key)
        await expect(pill).to_have_attribute('data-account-status', row['status'])
        await expect(pill).to_have_attribute('aria-label', f'Sign in to {pill_label} · {status_label}')
        await expect(pill).to_have_attribute('title', f"{row['label']} · {row['detail']}")
        await expect(pill.locator('.dream-account-light')).to_have_css('background-color', color)
        identity = page.locator('#dream-account-' + key)
        await expect(identity).to_have_count(1)
        await expect(identity).to_be_hidden()
        await expect(identity).to_be_empty()

    assert await page.evaluate('DreamFrontiers.state().controls.anthropic.signed_in') is True
    assert await page.evaluate('DreamFrontiers.state().controls.grok.signed_in') is False

    status = panel.locator('.da-status')
    refresh = panel.get_by_role('button', name='Refresh accounts', exact=True)
    account['fail'] = True
    await refresh.click()
    await expect(status).to_have_text('Account fixture offline')
    await expect(claude).to_have_attribute('data-account-status', 'unknown')
    await expect(claude).to_have_attribute(
        'aria-label', 'Sign in to Claude · account status could not be refreshed'
    )
    await expect(claude).not_to_have_attribute('title', f'Claude · {signed_in_detail}')
    await expect(claude.locator('.dream-account-light')).to_have_css(
        'background-color', 'rgb(242, 193, 78)'
    )
    await expect(claude).to_be_enabled()

    account['fail'] = False
    signed_out_detail = 'Sign in to use this account in Dream and Bots.'
    rows['anthropic'].update(status='signed_out', detail=signed_out_detail)
    await refresh.click()
    await expect(claude).to_have_attribute('data-account-status', 'signed_out')
    await expect(claude).to_have_attribute('title', f'Claude · {signed_out_detail}')
    await expect(claude.locator('.dream-account-light')).to_have_css(
        'background-color', 'rgb(255, 85, 102)'
    )
    await expect(status).to_be_empty()
    assert not errors


async def test_keyboard_login_and_deepsleep_navigation(accounts_page):
    page, council, requests, account, errors = accounts_page
    root = page.locator('html')
    codex = page.locator('#dream-frontier-codex')
    feedback = page.locator('#dream-frontier-feedback')
    accounts_tab = page.get_by_role('tab', name='Accounts', exact=True)

    await expect(root).to_have_attribute('data-dream-view', 'chat')
    await codex.focus()
    await expect(codex).to_be_focused()
    await page.keyboard.press('Enter')
    await expect(root).to_have_attribute('data-dream-view', 'settings')
    await expect(accounts_tab).to_have_attribute('aria-selected', 'true')
    await expect(feedback).to_be_hidden()
    assert not council.login_calls
    assert not account['writes']

    await page.locator('#dc-close').click()
    await expect(root).to_have_attribute('data-dream-view', 'chat')
    await page.get_by_role('button', name='Go to Factory', exact=True).click()
    await expect(root).to_have_attribute('data-dream-view', 'deepsleep')
    await expect(page.locator('#dream-deepsleep')).to_be_visible()
    await expect(codex).to_be_visible()
    await codex.focus()
    await expect(codex).to_be_focused()
    await page.keyboard.press('Enter')

    await expect(feedback).to_be_visible()
    await expect(feedback).to_have_text(
        'A separate sign-in window is open for ChatGPT (Codex). '
        'Finish there or in your browser, then close that window. '
        'Dream did not check whether you are signed in.'
    )
    assert council.login_calls == [
        {'action': 'provider_login', 'provider': 'codex'},
        {'action': 'provider_login_status', 'id': requests.status()['request']['id']},
    ]
    await expect(root).to_have_attribute('data-dream-view', 'deepsleep')
    await expect(codex).to_have_attribute('data-account-status', 'signed_out')

    await page.get_by_role('button', name='Go to Chat', exact=True).click()
    await expect(root).to_have_attribute('data-dream-view', 'chat')
    await expect(page.locator('#dream-deepsleep')).to_be_hidden()
    await expect(page.locator('#input')).to_be_visible()
    await expect(page.locator('#input')).to_have_attribute('placeholder', 'Message Dream')
    assert not errors


@pytest.mark.parametrize('width,height', [(1440, 1100), (390, 844)])
async def test_account_pill_rendering_and_viewport(accounts_page, width, height, tmp_path):
    page, _, _, account, errors = accounts_page
    account['accounts'][0].update(status='signed_in', username='Researcher', detail='Verified account.')
    await page.evaluate('DreamFrontiers.refresh()')
    await page.set_viewport_size({'width': width, 'height': height})
    await page.locator('#dream-frontier-anthropic').scroll_into_view_if_needed()
    await expect(page.locator('#dream-frontier-anthropic')).to_be_visible()
    await page.screenshot(path=str(tmp_path / f'dream-account-pills-{width}.png'))
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors
