"""B121: plugin-disabled skills expose the real blocker and explicit settings route."""
from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401
from test_workspace_library_ui import library  # noqa: F401
from test_skills_workspace_ui import selection  # noqa: F401


async def test_disabled_parent_is_explained_without_enabling_it(selection):
    page, _, _, _ = selection
    row = {'name': 'writing', 'description': 'Write clearly', 'origin': 'plugin',
           'plugin': 'sample', 'parent_enabled': False, 'enabled': False,
           'extension_id': 'skill:writing', 'content': 'Plugin skill instructions',
           'sha256': 'v1', 'managed': False}
    mutations = []
    await page.route('**/api/skills', lambda r: r.fulfill(json={'skills': [row]}))
    await page.route('**/api/skills/writing', lambda r: r.fulfill(json=row))
    await page.route('**/api/extensions', lambda r: r.fulfill(json={'extensions': []}))
    async def control(route):
        mutations.append(route.request.post_data_json)
        await route.fulfill(json={'ok': True})
    await page.route('**/api/control', control)
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    await expect(page.locator('.skill-plugin-status')).to_contain_text('sample')
    await expect(page.locator('.skill-plugin-status')).to_contain_text('off')
    await expect(page.get_by_role('button', name='Turn on', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Draft a task', exact=True)).to_be_disabled()
    await page.get_by_role('button', name='Open plugin settings', exact=True).click()
    await expect(page.get_by_role('tab', name='Extensions', exact=True)).to_have_attribute('aria-selected', 'true')
    assert mutations == [], 'opening settings must not silently enable the parent or the skill'


async def test_enabled_parent_uses_server_skill_identity(selection):
    page, _, _, _ = selection
    row = {'name': 'Writing', 'description': 'Write clearly', 'origin': 'plugin',
           'plugin': 'sample', 'parent_enabled': True, 'enabled': False,
           'extension_id': 'skill:writing', 'content': 'Plugin skill instructions',
           'sha256': 'v1', 'managed': False}
    mutations = []
    await page.route('**/api/skills', lambda r: r.fulfill(json={'skills': [row]}))
    await page.route('**/api/skills/Writing', lambda r: r.fulfill(json=row))
    await page.route('**/api/extensions', lambda r: r.fulfill(json={'extensions': []}))
    async def control(route):
        mutations.append(route.request.post_data_json)
        row['enabled'] = True
        await route.fulfill(json={'ok': True})
    await page.route('**/api/control', control)
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=Writing]').click()
    await page.get_by_role('button', name='Turn on', exact=True).click()
    await expect(page.get_by_role('button', name='Turn off', exact=True)).to_be_visible()
    assert mutations == [{'action': 'extension', 'id': 'skill:writing', 'enabled': True}]
