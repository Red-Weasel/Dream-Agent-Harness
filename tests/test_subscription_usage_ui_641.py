"""DREAM-641: the Accounts screen shows what each signed-in subscription has used and has left, and the route that
feeds it asks nobody without a sign-in. The real page and server; the providers' answers are fixtures."""
from playwright.async_api import expect
from starlette.testclient import TestClient

import test_studio_controls
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_cleanup_ui import setup

controls = test_studio_controls.controls

USAGE = {'usage': [
    {'provider': 'anthropic', 'label': 'Claude', 'state': 'ready', 'error': None, 'plan': None, 'models': [], 'limit_reached': False,
     'checked_at': '2026-11-19T18:00:00+00:00', 'windows': [
         {'id': 'seven_day', 'label': 'Weekly', 'used_percent': 31.0, 'left_percent': 69.0,
          'resets_at': '2026-11-21T20:59:59+00:00', 'window_minutes': 10080, 'models': ''},
         {'id': 'five_hour', 'group': 'Short limits', 'label': '5-hour', 'used_percent': 140.0, 'left_percent': 0.0, 'resets_at': None,
          'window_minutes': 300, 'models': 'Everything on the plan'}]},
    {'provider': 'codex', 'label': 'ChatGPT · Codex', 'state': 'ready', 'error': None, 'plan': 'pro', 'models': ['gpt-6-astra'],
     'limit_reached': False, 'checked_at': '2026-11-19T18:00:00+00:00', 'windows': [
         {'id': 'primary_window', 'label': 'Weekly', 'used_percent': 19.0, 'left_percent': 81.0,
          'resets_at': '2026-11-22T05:38:24+00:00', 'window_minutes': 10080, 'models': ''}]}]}


async def _open(page, url, usage, asked):
    async def usage_route(route):
        asked.append(route.request.url.rsplit('/', 1)[-1])
        await route.fulfill(json=usage)
    await page.route('**/api/accounts/usage*', usage_route)
    await page.goto(url)
    assert asked == []                                     # a window that merely loaded asks no provider anything
    await page.evaluate('window.DreamAccounts.open()')


async def test_a_signed_in_subscription_shows_each_limit_with_what_is_left_and_when_it_resets(controls):
    server, page, api, url, errors = controls
    calls, state, accounts = await setup(page)
    asked = []
    await _open(page, url, USAGE, asked)
    claude = page.locator('.da-account', has_text='Claude').locator('.da-usage')
    await expect(claude.locator('.da-usage-row')).to_have_count(2)
    weekly, five = claude.locator('.da-usage-row').nth(0), claude.locator('.da-usage-row').nth(1)
    await expect(weekly.locator('.da-usage-label')).to_have_text('Weekly')
    await expect(weekly.locator('.da-usage-left')).to_contain_text('69% left · resets ')
    assert await weekly.locator('.da-usage-bar > span').evaluate('n=>n.style.width') == '31%'
    assert await weekly.locator('.da-usage-bar').get_attribute('aria-label') == 'Weekly: 31% used'
    await expect(five.locator('.da-usage-left')).to_have_text('0% left')            # no reset time: none is invented
    assert await five.locator('.da-usage-bar > span').evaluate('n=>n.style.width') == '100%'
    assert await five.get_attribute('title') == 'Covers: Everything on the plan'
    await expect(claude.locator('.da-usage-group')).to_have_text('Short limits')       # a family is named once, above its windows
    assert await five.locator('.da-usage-bar').get_attribute('aria-label') == 'Short limits 5-hour: 140% used'
    # every name is whole and visible, in this 800-pixel window too (it was squeezed to nothing beside the bar)
    assert await claude.locator('.da-usage-label').evaluate_all('ns=>ns.filter(n=>n.scrollWidth>n.clientWidth+1||n.clientWidth<20).length') == 0
    assert await claude.locator('.da-usage-bar').evaluate_all('ns=>ns.every(n=>n.getBoundingClientRect().width>100)')
    await expect(claude.locator('.da-usage-covers')).to_have_text('Everything on the plan')     # said once, in plain sight
    # Codex is signed out in this fixture's account list: its usage is not shown under a signed-out card
    assert await page.locator('.da-account', has_text='Codex').locator('.da-usage').count() == 0
    assert asked == ['usage'] and not [c for c in calls if c.get('action') == 'usage'] and errors == []

    accounts['accounts'][1].update(status='signed_in', detail='Shared account connected.')
    await page.get_by_role('button', name='Refresh accounts').click()
    codex = page.locator('.da-account', has_text='Codex').locator('.da-usage')
    await expect(codex.locator('.da-usage-title')).to_have_text('Usage · pro plan')
    await expect(codex.locator('.da-usage-left')).to_contain_text('81% left')
    await expect(codex.locator('.da-help')).to_have_text('Available now: gpt-6-astra')
    assert asked == ['usage', 'usage?refresh=1'] and errors == []
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')


async def test_a_provider_that_would_not_say_is_reported_as_such_and_a_failed_read_leaves_the_accounts_usable(controls):
    server, page, api, url, errors = controls
    await setup(page)
    asked = []
    await _open(page, url, {'usage': [{'provider': 'anthropic', 'label': 'Claude', 'state': 'unavailable', 'windows': [],
                                       'error': 'The provider did not return usable usage information.', 'plan': None,
                                       'models': [], 'limit_reached': False, 'checked_at': ''}]}, asked)
    box = page.locator('.da-account', has_text='Claude').locator('.da-usage')
    await expect(box).to_have_text('The provider did not return usable usage information.')
    await page.unroute('**/api/accounts/usage*')
    await page.route('**/api/accounts/usage*', lambda route: route.fulfill(status=503, json={'error': 'Usage is unavailable.'}))
    await page.get_by_role('button', name='Refresh accounts').click()
    await expect(page.locator('.da-account', has_text='Claude').get_by_role('button', name='Sign out')).to_be_enabled()
    await expect(box).to_have_count(1)                     # the last reading stays; nothing is cleared by a failed read
    assert errors == []


def test_the_usage_route_needs_the_local_token_and_asks_no_provider_without_a_sign_in(tmp_path, monkeypatch):
    import httpx
    sent = []

    class NoNetwork(httpx.AsyncClient):
        async def send(self, request, **kwargs):
            sent.append(str(request.url))
            raise httpx.ConnectError('no network in this test')
    monkeypatch.setattr(httpx, 'AsyncClient', NoNetwork)
    from dream.core import subscription_usage
    monkeypatch.setattr(subscription_usage, 'usage', subscription_usage.SubscriptionUsage())
    srv = StudioServer(EventBus(), session={'workspace': str(tmp_path), 'session_id': 's1'})
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        assert client.get('/api/accounts/usage').status_code == 401
        assert client.get('/api/accounts/usage', headers={'X-Dream-Token': srv.token, 'Origin': 'https://elsewhere.example'}).status_code == 403
        reply = client.get('/api/accounts/usage?refresh=1', headers={'X-Dream-Token': srv.token})
        assert reply.status_code == 200 and reply.headers['cache-control'] == 'no-store'
        rows = reply.json()['usage']
    assert [row['provider'] for row in rows] == ['anthropic', 'codex', 'antigravity', 'grok']      # Grok since DREAM-659
    assert all(row['state'] in {'signed_out', 'unavailable'} and row['windows'] == [] for row in rows)
    assert sent == []
