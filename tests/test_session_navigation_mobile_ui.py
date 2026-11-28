"""Phone navigation remains reachable without widening the document."""
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import expect

from test_session_navigation_ui import navigation


async def test_phone_can_reach_settings_and_agents_without_page_overflow(navigation, tmp_path):
    page, api, reads, errors = navigation
    agent_methods = []

    async def agents(route):
        agent_methods.append(route.request.method)
        await route.fulfill(json={
            'session_id': 'navigation-fixture', 'available': True, 'runs': [],
            'choices': [{'key': 'codex', 'label': 'Codex', 'available': True}],
        })

    asked = []

    async def catalogue(route):
        assert route.request.method == 'GET'
        query = parse_qs(urlsplit(route.request.url).query)
        asked.append(query)
        if query != {'provider': ['codex'], 'transport': ['native']}:
            # Settings asks for the session's own provider's list too; that is not this journey's subject
            await route.fulfill(json={'ok': True, 'result': {
                'provider': query['provider'][0], 'transport': query['transport'][0], 'state': 'unavailable',
                'models': [], 'error': 'No model list in this fixture.'}})
            return
        await route.fulfill(json={'ok': True, 'result': {
            'provider': 'codex', 'transport': 'native', 'state': 'ready',
            'models': [{'id': 'fixture-model', 'label': 'fixture-model', 'efforts': ['high'],
                        'catalog_source': 'fixture_provider', 'availability_checked': True}],
        }})

    await page.route('**/api/dream-agents', agents)
    await page.route('**/api/model-catalog*', catalogue)
    await page.set_viewport_size({'width': 390, 'height': 844})
    settings = page.locator('#dream-nav-settings')
    await settings.click()
    await expect(page.get_by_role('tab', name='General', exact=True)).to_have_attribute('aria-selected', 'true')
    await expect(page.locator('#dc-settings')).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    await page.keyboard.press('Escape')
    await expect(settings).to_be_focused()
    await expect(page.locator('html')).to_have_attribute('data-dream-view', 'chat')

    tools = page.get_by_role('button', name='Tools', exact=True)
    await tools.click()
    dock = page.get_by_role('complementary', name='Chat tools', exact=True)
    await expect(dock).to_be_visible()
    tab = dock.get_by_role('tab', name='Dream Agents', exact=True)
    await expect(tab).to_have_attribute('aria-selected', 'true')
    await expect(tab).to_be_focused()
    launcher = dock.get_by_role('form', name='Start an agent', exact=True)
    codex = launcher.get_by_role('group', name='Provider', exact=True).get_by_role('button', name='Codex', exact=True)
    await expect(codex).to_be_visible()
    await codex.click()                    # DREAM-780: the agent's own model is the default; a provider shows Model and Effort
    model = launcher.get_by_role('combobox', name='Model', exact=True)
    await expect(model).to_be_visible()
    await expect(model).to_be_in_viewport()
    await expect(model.locator('option[value="fixture-model"]')).to_be_enabled()
    await expect(launcher.get_by_role('combobox', name='Reasoning effort', exact=True)).to_be_visible()
    await expect(launcher.get_by_role('textbox', name='Prompt for this agent', exact=True)).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert await dock.locator('.ct-content').evaluate('el => el.scrollWidth <= el.clientWidth + 1')
    await page.screenshot(path=str(tmp_path / 'dream-agents-navigation-mobile.png'))
    await page.keyboard.press('Escape')
    await expect(dock).to_be_hidden()
    await expect(tools).to_be_focused()
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert reads and agent_methods and set(agent_methods) == {'GET'}
    assert {'provider': ['codex'], 'transport': ['native']} in asked, asked      # the launcher asked for its list
    assert not any(c['action'] in ('council_configure', 'council_ask', 'council_work') for c in api.calls)
    assert not errors
