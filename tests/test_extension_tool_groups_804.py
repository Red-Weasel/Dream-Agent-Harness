"""Extensions groups are presentation, not a new enablement control."""
from playwright.async_api import expect

from test_studio_controls import controls, extension, no_overflow, open_controls  # noqa: F401


async def test_extensions_group_tools_without_changing_their_switches(controls):
    _, page, api, url, errors = controls
    api.rows += [
        extension('rea', 'mcp'),
        extension('understand-anything', 'plugin'),
        {**extension('rea__list_documents', 'tool'), 'provenance': 'mcp-tool'},
        extension('read_file', 'tool'),
        {**extension('rea__search_strings', 'tool', enabled=False), 'provenance': 'mcp-tool'},
        {**extension('project_outline', 'tool'), 'provenance': 'dream-tool'},
        {**extension('graph_query', 'tool', parent='plugin:understand-anything'), 'provenance': 'plugin-tool'},
        {**extension('understand_anything__summary', 'tool'), 'provenance': 'mcp-tool'},
        {**extension('other__rea_helper', 'tool'), 'provenance': 'mcp-tool'},
    ]
    await open_controls(page, url, 'Extensions')
    rea = page.locator('[data-tool-group="rea"]')
    understand = page.locator('[data-tool-group="understand-anything"]')
    await expect(rea.locator('summary').first).to_have_text('REA tools 1/2 on')
    await expect(understand.locator('summary').first).to_have_text('Understand Anything tools 3/3 on')
    assert not await rea.evaluate('e => e.open')
    assert not await understand.evaluate('e => e.open')
    await expect(page.get_by_role('switch', name='rea enabled', exact=True)).to_be_visible()
    await expect(page.get_by_role('switch', name='understand-anything enabled', exact=True)).to_be_visible()
    await expect(page.get_by_role('switch', name='other__rea_helper enabled')).to_be_visible()
    await expect(page.get_by_role('switch', name='read_file enabled')).to_be_visible()

    kind = page.get_by_label('Extension type')
    await kind.select_option('tool')
    await expect(page.get_by_role('switch', name='rea enabled', exact=True)).to_have_count(0)
    await rea.locator('summary').first.press('Enter')
    await expect(rea.get_by_role('switch', name='rea__list_documents enabled')).to_be_visible()
    await expect(understand.get_by_role('switch', name='project_outline enabled')).to_be_hidden()
    assert not [call for call in api.calls if call['action'] == 'extension']

    mcp_tool = rea.get_by_role('switch', name='rea__list_documents enabled')
    await mcp_tool.press('Space')
    await expect(rea.locator('summary').first).to_have_text('REA tools 0/2 on')
    await expect(mcp_tool).to_be_focused()
    assert api.calls[-1] == {'action': 'extension', 'id': 'tool:rea__list_documents', 'enabled': False}
    await expect(page.get_by_role('switch', name='read_file enabled')).to_have_attribute('aria-checked', 'true')

    search = page.get_by_label('Search extensions')
    await search.fill('graph_query')
    await expect(rea).to_have_count(0)
    await expect(understand.locator('summary').first).to_have_text('Understand Anything tools 1/1 on')
    await expect(understand.get_by_role('switch', name='graph_query enabled')).to_be_visible()
    await search.fill('understand anything')
    await expect(understand.get_by_role('switch')).to_have_count(3)
    await search.clear()
    await expect(rea.get_by_role('switch', name='rea__list_documents enabled')).to_be_visible()
    await expect(understand.get_by_role('switch', name='project_outline enabled')).to_be_hidden()

    await understand.locator('summary').first.click()
    await rea.locator('summary').first.click()
    await page.get_by_role('button', name='Refresh controls').click()
    await expect(understand.get_by_role('switch', name='project_outline enabled')).to_be_visible()
    await expect(rea.get_by_role('switch', name='rea__list_documents enabled')).to_be_hidden()
    await page.set_viewport_size({'width': 390, 'height': 844})
    await no_overflow(page)
    assert len([call for call in api.calls if call['action'] == 'extension']) == 1
    assert not errors
