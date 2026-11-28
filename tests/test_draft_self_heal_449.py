"""DREAM-449: the draft recognises its own saves instead of refusing them as "another view".

The owner, 2026-11-14, after switching models: [feedback] and Send blocked. No other view existed: a save had reached the server while
the page was one revision behind."""
from playwright.async_api import expect

from test_workspace_drafts_425 import drafts as _drafts

drafts = _drafts


async def test_a_save_whose_answer_was_lost_does_not_block_later_saves(drafts):
    create, state, calls, errors = drafts
    page = await create()
    await page.locator('#input').fill('typing')
    assert await page.evaluate('DreamDraftPersistence.flush()')
    # The next save reaches the server but its answer never reaches the page.
    state['a'] = {'text': 'typing more', 'files': [], 'revision': state['a']['revision'] + 1}
    await page.locator('#input').fill('typing more and more')
    assert await page.evaluate('DreamDraftPersistence.flush()')
    await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
    assert state['a']['text'] == 'typing more and more'
    assert not errors


async def test_a_saved_copy_cleared_elsewhere_is_simply_saved_over(drafts):
    create, state, calls, errors = drafts
    page = await create()
    state['a'] = {'text': '', 'files': [], 'revision': 9}
    await page.locator('#input').fill('a new message')
    assert await page.evaluate('DreamDraftPersistence.flush()')
    assert state['a']['text'] == 'a new message' and state['a']['revision'] == 10
    assert not errors


async def test_text_from_a_real_other_view_is_still_never_overwritten(drafts):
    create, state, calls, errors = drafts
    page = await create()
    state['a'] = {'text': 'written somewhere else', 'files': [], 'revision': 6}
    await page.locator('#input').fill('written here')
    assert not await page.evaluate('DreamDraftPersistence.flush()')
    await expect(page.locator('#workspace-draft-status')).to_contain_text('another view')
    assert state['a']['text'] == 'written somewhere else'
    assert await page.evaluate('draftAttachments.ready()')            # and Send is not held (DREAM-443)
    await page.get_by_role('button', name='Keep what I typed', exact=True).click()
    await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
    assert state['a']['text'] == 'written here'
    assert not errors
