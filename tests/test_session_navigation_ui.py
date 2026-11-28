"""Shipped Studio navigation over controlled HTTP fixtures, no provider calls.

Root runs these browser tests; authoring this file does not execute Chromium.
"""
import asyncio

import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_council_ui import CouncilAPI


@pytest.fixture
async def navigation(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    server = StudioServer(EventBus(), session={'session_id': 'navigation-fixture',
        'workspace': str(tmp_path), 'provider': 'fixture', 'model': 'main-model'})
    url = await server.start()
    api = CouncilAPI()
    settings_reads = []
    async def control(route):
        payload = route.request.post_data_json
        if payload['action'] == 'settings_get':
            settings_reads.append(payload)
            await route.fulfill(json={'ok': True, 'result': {
                'ok': True, 'provider': 'fixture', 'model': 'main-model', 'file': '/fixture/settings.json',
                'sections': [{'id': 'fixture', 'title': 'Fixture settings', 'intro': 'Controlled settings view', 'rows': []}]}})
        else:
            await api.route(route)
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1280, 'height': 940}, reduced_motion='reduce')
            page.set_default_timeout(5000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.route('**/api/control', control)
            await page.route('**/api/runtime', lambda route: route.fulfill(json={
                'provider': 'fixture', 'model': 'main-model', 'profile': {'name': 'fixture'},
                'workspace': str(tmp_path), 'performance': {'supported': False}}))
            await page.route('**/api/extensions', lambda route: route.fulfill(json={
                'extensions': [], 'counts': {}, 'warnings': []}))
            await page.goto(url.replace('/#', '/?companion=1#'))
            try:
                yield page, api, settings_reads, errors
            finally:
                for gate in api.pause.values():
                    gate.set()
                await browser.close()
    finally:
        await server.stop()


@pytest.mark.parametrize('previous', ['Advanced', 'Extensions'])
async def test_sidebar_settings_selects_general_after_another_settings_tab(navigation, previous):
    # Settings is a page now (it was a dialog): leaving it is going to another page, and coming back by the
    # sidebar shows General, not the tab that was open before.
    page, api, reads, errors = navigation
    sidebar = page.locator('#dream-nav-settings')
    await sidebar.click()
    await page.get_by_role('tab', name=previous, exact=True).click()
    await expect(page.get_by_role('tab', name=previous, exact=True)).to_have_attribute('aria-selected', 'true')
    await page.locator('#dream-nav-chat').click()
    await expect(page.locator('html')).to_have_attribute('data-dream-view', 'chat')
    await sidebar.focus()
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('tab', name='General', exact=True)).to_have_attribute('aria-selected', 'true')
    await expect(page.locator('#dc-settings')).to_be_visible()             # General's own panel, read afresh
    await expect(page.locator('#dc-settings')).to_contain_text('Find a setting')
    assert reads and not any(call['action'] == 'council_configure' for call in api.calls)
    assert not errors


