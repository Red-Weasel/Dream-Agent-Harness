"""Header account states recover after a failed account read."""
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


async def test_failed_account_read_marks_all_pills_unknown_until_recovery(account_pills):
    page, account = account_pills
    claude = page.locator('#dream-frontier-anthropic')
    row = next(row for row in account['accounts'] if row['provider'] == 'anthropic')
    signed_in_detail = 'Saved sign-in shared with Bots. Model access has not been tested.'
    row.update(label='Claude', status='signed_in', detail=signed_in_detail)

    await claude.click()
    panel = page.get_by_role('tabpanel', name='Accounts', exact=True)
    refresh = panel.get_by_role('button', name='Refresh accounts', exact=True)
    await expect(claude).to_have_attribute('data-account-status', 'signed_in')
    await expect(claude).to_have_attribute('title', f'Claude · {signed_in_detail}')
    await expect(claude.locator('.dream-account-light')).to_have_css('background-color', 'rgb(88, 201, 138)')

    account['fail'] = True
    await refresh.click()
    await expect(panel.locator('.da-status')).to_have_text('Account fixture offline')
    for key, label in FRONTIERS:
        pill = page.locator('#dream-frontier-' + key)
        await expect(pill).to_have_attribute('data-account-status', 'unknown')
        await expect(pill).to_have_attribute('aria-label', f'Sign in to {label} · account status could not be refreshed')
        await expect(pill.locator('.dream-account-light')).to_have_css('background-color', 'rgb(242, 193, 78)')
    await expect(claude).not_to_have_attribute('title', f'Claude · {signed_in_detail}')
    await expect(claude).to_be_enabled()

    account['fail'] = False
    signed_out_detail = 'Sign in to use this account in Dream and Bots.'
    row.update(status='signed_out', detail=signed_out_detail)
    await refresh.click()
    await expect(claude).to_have_attribute('data-account-status', 'signed_out')
    await expect(claude).to_have_attribute('title', f'Claude · {signed_out_detail}')
    await expect(claude.locator('.dream-account-light')).to_have_css('background-color', 'rgb(255, 85, 102)')
    await expect(panel.locator('.da-status')).to_have_text('')
