from playwright.async_api import expect
from test_studio_controls import controls, open_controls


async def test_extension_switch_retains_keyboard_focus_after_save(controls):
    _, page, api, url, errors = controls
    for row in api.rows:
        if row['name'] == 'illuminati-handshake':
            row.update(kind='tool', id='tool:' + row['name'])
    await open_controls(page, url, 'Extensions')
    toggle = page.get_by_role('switch', name='illuminati-handshake enabled')
    await toggle.focus()
    await toggle.press('Space')
    await expect(toggle).to_have_attribute('aria-checked', 'false')
    await expect(toggle).to_be_focused()
    assert not errors
