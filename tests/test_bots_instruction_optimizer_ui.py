"""Instruction proposals use the visible editor and remain unsaved until explicit Save."""
import pytest
from playwright.async_api import expect
from test_bots_host import setup  # noqa: F401
from test_bots_live import live, create  # noqa: F401
from test_bots_look import browser  # noqa: F401


async def test_optimizer_reviews_unsaved_text_and_keeps_cancel_and_save_separate(live):
    page = live
    bot = await create(page)
    seen = []
    async def draft(selected, request, **kwargs):
        seen.append((selected.id, request, kwargs))
        return {'instructions':'Improved draft','skills':[],'routines':[]}
    page.setup.host._setup_drafter = draft
    saved = page.setup.store.read(bot, 'instructions')
    editor = page.locator('[data-key="ed:instructions"]')
    await editor.fill('Unsaved owner instructions')
    await page.get_by_role('button', name='Optimize instructions', exact=True).click()
    dialog = page.get_by_role('dialog', name='Optimize instructions')
    await dialog.get_by_label('What should improve?').fill('Make it precise')
    await dialog.get_by_role('button', name='Optimize instructions', exact=True).click()
    await expect(dialog.get_by_label('Draft instructions')).to_have_value('Improved draft')
    assert seen[-1][2] == {'current_instructions':'Unsaved owner instructions','instructions_only':True}
    assert page.setup.store.read(bot, 'instructions') == saved
    await dialog.get_by_role('button', name='Cancel', exact=True).click()
    await expect(editor).to_have_value('Unsaved owner instructions')
    await page.get_by_role('button', name='Optimize instructions', exact=True).click()
    dialog = page.get_by_role('dialog', name='Optimize instructions')
    await dialog.get_by_role('button', name='Optimize instructions', exact=True).click()
    await expect(dialog.get_by_label('Draft instructions')).to_have_value('Improved draft')
    await dialog.get_by_label('Draft instructions').fill('Owner reviewed draft')
    await dialog.get_by_role('button', name='Use draft', exact=True).click()
    await expect(editor).to_have_value('Owner reviewed draft')
    assert page.setup.store.read(bot, 'instructions') == saved
    assert not any(m['t'] == 'setup' for m in page.setup.host.messages(bot.id))
    await page.get_by_role('button', name='Save changes', exact=True).click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_have_value('Owner reviewed draft')
    assert page.setup.store.read(bot, 'instructions') == 'Owner reviewed draft'


async def test_optimizer_error_keeps_visible_draft(live):
    page = live
    await create(page)
    async def draft(*args, **kwargs):
        raise ValueError('Fixture response is invalid')
    page.setup.host._setup_drafter = draft
    editor = page.locator('[data-key="ed:instructions"]')
    await editor.fill('Keep this draft')
    await page.get_by_role('button', name='Optimize instructions', exact=True).click()
    dialog = page.get_by_role('dialog', name='Optimize instructions')
    await dialog.get_by_role('button', name='Optimize instructions', exact=True).click()
    await expect(dialog.get_by_role('alert')).to_contain_text('Fixture response is invalid')
    await dialog.get_by_role('button', name='Cancel', exact=True).click()
    await expect(editor).to_have_value('Keep this draft')
