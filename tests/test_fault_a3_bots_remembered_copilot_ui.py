"""Remembered Copilot options stay visible without becoming valid choices."""
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import expect

from test_bots_copilot_ui import copilot
from test_bots_host import setup
from test_bots_live import live
from test_bots_look import browser


async def test_only_current_copilot_rows_can_be_selected(live):
    page = live
    remember = {'id': 'fixture-two', 'label': 'Fixture Two', 'efforts': ['high']}
    current = False

    async def catalog(route):
        request = route.request
        providers = ([request.post_data_json['provider']] if request.method == 'POST'
                     else parse_qs(urlsplit(request.url).query).get('provider'))
        if providers != ['copilot']:
            await route.fallback()
            return
        await route.fulfill(json={'ok': True, 'result': {
            'provider': 'copilot', 'transport': 'shared',
            'state': 'ready' if current else 'unavailable',
            'models': [{**remember, 'catalog_source': 'account'}] if current else [],
            'fallback': [] if current else [{**remember, 'catalog_source': 'remembered', 'seen': '2026-11-01'}],
        }})

    _, actions, _ = await copilot(page)
    await page.route('**/api/model-catalog**', catalog)
    refresh = page.get_by_role('button', name='Refresh GitHub Copilot models', exact=True)
    await refresh.click()
    picker = page.get_by_role('combobox', name='GitHub Copilot model', exact=True)
    option = picker.locator('option[value="fixture-two"]')
    await expect(option).to_have_text('Fixture Two')
    await expect(option).to_be_disabled()
    await expect(picker.locator('option[value="fixture-one"]')).to_be_disabled()
    assert not actions

    current = True
    await refresh.click()
    await expect(option).to_be_enabled()
