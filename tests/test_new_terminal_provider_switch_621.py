"""DREAM-621: changing the provider in the New terminal box clears the last provider's model.

Before: after a terminal was created with a chosen model, the box reopened with it; on another provider it showed
as "unverified / not in catalog" and Create refused until the owner cleared it by hand.
"""
from playwright.async_api import expect

from test_deepsleep_native_ui import create, native_page  # noqa: F401


async def _reopen(page):
    await page.get_by_role('button', name='Add terminal', exact=True).click()
    dialog = page.get_by_role('dialog', name='New terminal', exact=True)
    if not await dialog.locator('.ds-terminal-advanced').evaluate('node => node.open'):
        await dialog.locator('.ds-terminal-advanced > summary').click()
    return dialog, dialog.get_by_label('New terminal model', exact=True)


async def test_changing_the_provider_clears_the_other_providers_model(native_page):  # noqa: F811
    page, api, errors = native_page
    await create(page, 'anthropic', 'dream', expand=False)            # picks opus-fixture, as the box requires
    dialog, picker = await _reopen(page)
    await expect(picker).to_have_value('opus-fixture')                 # the box remembers the last choice
    await dialog.get_by_label('New terminal provider').select_option('codex')
    await expect(picker.locator('option', has_text='codex-fixture')).to_be_attached()
    await expect(picker).to_have_value('')
    assert await picker.evaluate('n => n.validationMessage') == ''
    assert not await picker.locator('option', has_text='not in catalog').count()
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).not_to_be_visible()
    made = [call for call in api.calls if call.get('action') == 'create'][-1]
    assert made['provider'] == 'codex' and not made.get('model')
    assert errors == []


async def test_changing_only_the_experience_keeps_the_model(native_page):  # noqa: F811
    page, api, errors = native_page
    await create(page, 'anthropic', 'dream', expand=False)
    dialog, picker = await _reopen(page)
    await dialog.get_by_label('Terminal experience').select_option('native')
    await expect(picker).to_have_value('opus-fixture')
    assert errors == []
