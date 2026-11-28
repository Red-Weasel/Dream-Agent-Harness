"""A Copilot catalog refresh also updates the host state displayed by Bots."""
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import expect

from test_bots_copilot_ui import copilot
from test_bots_host import setup
from test_bots_live import live
from test_bots_look import browser


async def test_successful_catalog_refresh_reads_bots_state_once(live):
    page = live
    model, _, _ = await copilot(page)
    state_reads = []
    page.on('request', lambda request: state_reads.append(request.url) if request.url.endswith('/api/state') else None)
    choices = [['fixture-one', 'Fixture One', ['high']]]

    async def catalog(route):
        request = route.request
        refreshed = request.method == 'POST'
        if not refreshed and parse_qs(urlsplit(request.url).query).get('provider') != ['copilot']:
            await route.fallback()
            return
        if refreshed:
            assert request.post_data_json == {'provider': 'copilot', 'transport': 'shared'}
            model.update(choices=choices, catalog_problem='')
        await route.fulfill(json={'ok': True, 'result': {
            'provider': 'copilot', 'transport': 'shared',
            'state': 'ready' if refreshed else 'empty',
            'models': [{'id': ident, 'label': label, 'efforts': efforts, 'catalog_source': 'account'}
                       for ident, label, efforts in choices] if refreshed else [],
        }})

    await page.route('**/api/model-catalog**', catalog)
    limits = page.get_by_role('form', name='GitHub Copilot limits')
    ready = "DreamBots.data.ENGINES.find(engine => engine.id === 'copilot').ready"
    await expect(limits).to_have_count(0)
    assert await page.evaluate(ready) is False
    await page.get_by_role('button', name='Refresh GitHub Copilot models', exact=True).click()

    await expect(limits).to_be_visible()
    assert await page.evaluate(ready) is True
    picker = page.get_by_role('combobox', name='GitHub Copilot model', exact=True)
    await expect(picker.locator('option[value="fixture-one"]')).to_be_enabled()
    assert len(state_reads) == 1
