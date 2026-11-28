"""Partial account rows still produce usable header titles."""
import httpx
import pytest
from playwright.async_api import expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_account_pills_ui import FRONTIERS
from test_bots_look import browser


@pytest.fixture
async def account_pills(browser):
    server = StudioServer(EventBus())
    origin = 'http://127.0.0.1:49638'
    page = await browser.new_page(viewport={'width': 1440, 'height': 1100})
    account = {'fail': False, 'accounts': [
        {'provider': key, 'label': label, 'status': 'signed_out'} for key, label in FRONTIERS
    ]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url=origin) as client:
        async def serve(route):
            url = route.request.url
            if not url.startswith(origin + '/'):
                await route.abort()
            elif url == origin + '/api/accounts':
                if account['fail']:
                    await route.fulfill(status=503, json={'error': 'Account fixture offline'})
                else:
                    await route.fulfill(json={'accounts': account['accounts'], 'api_keys': []})
            elif url.startswith(origin + '/api/accounts/usage'):
                await route.fulfill(json={'usage': []})
            elif url.startswith(origin + '/api/'):
                await route.fulfill(json={})
            else:
                response = await client.get(url)
                await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        await page.route('**/*', serve)
        await page.route_web_socket('**/*', lambda _: None)
        await page.goto(origin + '/?companion=1#token=' + server.token)
        await expect(page.locator('#dream-frontier-codex')).to_have_attribute('data-account-status', 'signed_out')
        try:
            yield page, account
        finally:
            await page.close()


async def test_account_tooltip_falls_back_to_provider_and_empty_detail(account_pills):
    page, account = account_pills
    row = next(row for row in account['accounts'] if row['provider'] == 'anthropic')
    row.pop('label', None)
    row['detail'] = 'Fixture account detail.'
    pill = page.locator('#dream-frontier-anthropic')

    await page.evaluate('DreamFrontiers.refresh()')
    await expect(pill).to_have_attribute('title', 'anthropic · Fixture account detail.')

    row.pop('detail')
    await page.evaluate('DreamFrontiers.refresh()')
    await expect(pill).to_have_attribute('title', 'anthropic · ')
