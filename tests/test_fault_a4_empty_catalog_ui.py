"""An empty provider response gets the empty-catalog explanation."""
import pytest
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import expect

from test_bots_host import setup
from test_bots_live import live
from test_bots_look import browser


@pytest.mark.parametrize('fallback', [[], [{'id': 'remembered', 'catalog_source': 'remembered'}]])
async def test_empty_catalog_is_reported_as_empty(live, fallback):
    page = live

    async def catalog(route):
        request = route.request
        providers = ([request.post_data_json['provider']] if request.method == 'POST'
                     else parse_qs(urlsplit(request.url).query).get('provider'))
        if providers != ['codex']:
            await route.fallback()
            return
        await route.fulfill(json={'ok': True, 'result': {
            'provider': 'codex', 'transport': 'shared', 'state': 'empty',
            'models': [], 'fallback': fallback,
        }})

    await page.route('**/api/model-catalog**', catalog)
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    row = page.locator('.bt-mrow').filter(has=page.get_by_role('combobox', name='Codex model', exact=True))
    source = row.locator('.bt-model-source')
    await expect(source).to_contain_text(
        'Provider returned no models. Refresh to retry, or choose provider default.'
    )
    await expect(source).not_to_contain_text('Catalog unavailable')
