"""Explicit account renewal through shipped browser controls, with isolated HTTP."""
# Imported pytest fixtures are injected by argument name.
# ruff: noqa: F811
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import expect

from test_bots_host import setup  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401

ASSETS = Path(__file__).resolve().parents[1] / 'dream/gui/static'
MESSAGE = 'ChatGPT sign-in refreshed. Interrupted work remains paused.'


@pytest.mark.parametrize('fails', [False, True, 'retired'])
async def test_shared_refresh_and_relogin_without_signout(browser, fails):
    page = await browser.new_page(viewport={'width': 390, 'height': 844})
    page.set_default_timeout(2500)
    entered, release = asyncio.Event(), asyncio.Event()
    actions = []
    async def serve(route):
        req = route.request
        if req.url.endswith('/api/accounts'):
            if req.method == 'GET':
                await route.fulfill(json={'accounts': [{'provider': 'codex', 'label': 'ChatGPT',
                    'status': 'signed_out' if fails == 'retired' and actions else 'signed_in', 'detail': 'Saved ChatGPT sign-in'}], 'api_keys': []})
                return
            action = req.post_data_json
            actions.append(action)
            if action['action'] == 'signin_refresh':
                entered.set()
                await release.wait()
                await route.fulfill(status=400 if fails else 200, json={'error': 'Sign-in expired. Sign in again.'} if fails else {'ok': True, 'result': {'message': MESSAGE}})
                return
            assert action['action'] in ('signin_start', 'signin_status', 'signin_cancel')
            await route.fulfill(json={'ok': True, 'result': {'provider': 'codex', 'login_id': 'fixture',
                'state': 'pending', 'mode': 'browser', 'message': 'Approve sign-in', 'url': 'https://auth.example.test/login'}})
        elif req.url.endswith('/accounts.js'):
            await route.fulfill(path=ASSETS / 'accounts.js', content_type='text/javascript')
        elif req.url.endswith('/accounts.css'):
            await route.fulfill(path=ASSETS / 'accounts.css', content_type='text/css')
        else:
            await route.fulfill(content_type='text/html', body='<meta charset="utf-8"><style>:root{--fg:#eee;--sans:Arial,sans-serif}body{background:#000;color:#eee;font-family:var(--sans)}</style><link rel="stylesheet" href="/accounts.css"><main id="dc-accounts"></main><script>const TOKEN="fixture";window.open=()=>null;</script><script src="/accounts.js"></script>')
    await page.route('**/*', serve)
    await page.goto('http://accounts.test/')
    await page.get_by_role('button', name='Refresh accounts', exact=True).click()
    assert actions == []  # Reading saved status never renews credentials.
    refresh = page.get_by_role('button', name='Refresh sign-in', exact=True)
    await expect(refresh).to_be_visible()
    await refresh.evaluate('n=>{n.click();n.click();}')
    await asyncio.wait_for(entered.wait(), 3)
    await expect(page.get_by_role('button', name='Refreshing sign-in…')).to_be_disabled()
    await expect(page.get_by_role('button', name='Sign in again', exact=True)).to_be_disabled()
    assert len(actions) == 1
    release.set()
    await expect(page.get_by_role('status')).to_have_text('Could not refresh ChatGPT sign-in. Use Sign in again. Interrupted work remains paused.' if fails else MESSAGE)
    if fails == 'retired':
        await expect(refresh).to_have_count(0)
        await expect(page.get_by_text('Signed out', exact=True)).to_be_visible()
    else:
        await expect(refresh).to_be_enabled()
    assert actions == [{'action': 'signin_refresh', 'provider': 'codex'}]
    await page.screenshot(path=f'/tmp/dream389-shared-{fails}-390.png')
    await page.set_viewport_size({'width': 1440, 'height': 900})
    await page.screenshot(path=f'/tmp/dream389-shared-{fails}-1440.png')
    again = page.get_by_role('button', name='Sign in again', exact=True)
    await again.focus()
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('button', name='Cancel sign-in')).to_be_visible()
    if fails != 'retired':
        await expect(refresh).to_be_disabled()
    await expect(page.get_by_role('button', name='Sign in again', exact=True)).to_be_disabled()
    assert actions[1] == {'action': 'signin_start', 'provider': 'codex', 'method': 'browser'}
    assert not any(a['action'] == 'signout' for a in actions)
    await page.close()


@pytest.mark.parametrize('fails', [False, True, 'retired'])
async def test_bots_refresh_and_relogin_without_work_dispatch(live, fails):
    page = live
    entered, release = asyncio.Event(), asyncio.Event()
    requests = []
    async def account_action(route):
        action = route.request.post_data_json
        if not action['type'].startswith('signin-'):
            await route.fallback()
            return
        requests.append(action)
        if action['type'] == 'signin-refresh':
            entered.set()
            await release.wait()
            if fails == 'retired':
                page.setup.engines._cloud['codex']['signed'] = False
            await route.fulfill(status=400 if fails else 200, json={'error': 'Sign-in expired. Sign in again.'} if fails else {'ok': True, 'message': MESSAGE})
        else:
            await route.fulfill(json={'ok': True, 'login_id': 'fixture', 'state': 'pending', 'mode': 'device',
                'message': 'Approve sign-in', 'url': 'https://auth.example.test/login', 'user_code': 'FIXTURE'})
    await page.route('**/api/act', account_action)
    await page.evaluate('window.open=()=>null')
    await page.get_by_role('button', name='Settings', exact=True).click()
    await page.get_by_role('button', name='Models', exact=True).click()
    await page.get_by_role('searchbox', name='Search providers').fill('codex')
    refresh = page.get_by_role('button', name='Refresh sign-in', exact=True)
    await expect(refresh).to_be_visible()
    assert requests == []
    await refresh.evaluate('n=>{n.click();n.click();}')
    await asyncio.wait_for(entered.wait(), 3)
    await expect(page.get_by_role('button', name='Refreshing sign-in…')).to_be_disabled()
    await expect(page.get_by_role('button', name='Sign in again', exact=True)).to_be_disabled()
    release.set()
    row = page.locator('.bt-mrow').filter(has=page.get_by_text('Codex', exact=True))
    # the row's other status line says where its model list came from (DREAM-423); this is the sign-in one
    await expect(row.locator('p[role=status]:not(.bt-model-source)')).to_contain_text('Sign in again' if fails else MESSAGE)
    assert len(requests) == 1
    assert requests[0]['p'] == {'engine': 'codex'}
    for width in (1440, 390):
        await page.set_viewport_size({'width': width, 'height': 900})
        await page.screenshot(path=f'/tmp/dream389-bots-{fails}-{width}.png')
    await page.get_by_role('button', name='Sign in again', exact=True).focus()
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('button', name='Cancel sign-in', exact=True)).to_be_visible()
    if fails != 'retired':
        await expect(refresh).to_be_disabled()
    assert await row.locator('.bt-bar').first.locator('button').evaluate_all('ns=>ns.every(n=>n.disabled)')
    assert requests[1]['type'] == 'signin-start'
    assert requests[1]['p'] == {'engine': 'codex', 'method': 'device'}
    assert page.setup.fleet == []
    assert not any(a['type'] in ('send', 'run', 'recovery-resume', 'signout') for a in page.actions)
