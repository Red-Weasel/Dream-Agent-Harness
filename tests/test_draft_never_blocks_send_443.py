"""DREAM-443: a draft-storage problem never stops Send and is never a dead end.

The owner, 2026-11-14, after the window came back from a crash: Send refused with "Finish uploading, retry, or
remove failed attachments" though no file was attached, and "Retry draft storage" only repeated the same check."""
from playwright.async_api import expect

from test_desktop_chat import chat as _chat
from test_workspace_drafts_425 import drafts as _drafts

chat = _chat
drafts = _drafts


async def clash(create, state):
    """A view that reloads holding unsaved text while another view saved a different draft."""
    page = await create()
    state['a'] = {'text': 'other view', 'files': [], 'revision': 5}
    await page.locator('#input').fill('typed here')
    assert not await page.evaluate('DreamDraftPersistence.flush()')
    await page.reload()
    await expect(page.locator('#workspace-draft-status')).to_contain_text('another view')
    return page


async def test_clash_after_reload_keeps_send_available_and_both_copies(drafts):
    create, state, calls, errors = drafts
    page = await clash(create, state)
    await expect(page.locator('#input')).to_have_value('typed here')
    await expect(page.locator('#workspace-draft-status')).to_contain_text('can still be sent')
    assert await page.evaluate('draftAttachments.ready()') and await page.evaluate('draftAttachments.blocker()') == ''
    await expect(page.locator('#send')).to_be_enabled()
    assert state['a']['text'] == 'other view'            # nothing overwritten unasked
    await page.get_by_role('button', name='Keep what I typed', exact=True).click()
    await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
    assert state['a']['text'] == 'typed here'
    assert not errors


async def test_clash_can_take_the_saved_draft_instead(drafts):
    create, state, calls, errors = drafts
    page = await clash(create, state)
    await page.get_by_role('button', name='Use the saved draft', exact=True).click()
    await expect(page.locator('#input')).to_have_value('other view')
    await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
    assert state['a']['text'] == 'other view' and await page.evaluate('DreamDraftPersistence.flush()')
    assert not errors


async def test_file_problem_names_the_control_that_clears_it(drafts):
    create, state, calls, errors = drafts
    state['a']['files'] = [{'id': 'upload', 'name': 'fixture.txt', 'path': 'uploads/fixture.txt', 'size': 4,
                           'workspace': '/fixture/a', 'session_id': 'old-backend'}]
    page = await create('a', 'new-backend')
    await expect(page.locator('.attachment-state')).to_contain_text('Attach again')
    assert 'beside it to remove it' in await page.evaluate('draftAttachments.blocker()')
    await page.locator('.attachment button[aria-label^="Remove"]').click()
    assert await page.evaluate('draftAttachments.ready()') and await page.evaluate('draftAttachments.blocker()') == ''
    await expect(page.locator('#send')).to_be_enabled()
    assert not errors


async def test_send_goes_even_when_the_draft_cannot_be_saved(chat):
    _, page, prompts, _ = chat
    await page.evaluate("""() => { window.DREAM_SESSION = {...window.DREAM_SESSION, workspace_session_id: 'managed'};
        window.DreamDraftPersistence.flush = () => Promise.resolve(false); }""")
    await page.locator('#input').fill('send this anyway')
    await page.locator('#send').click()
    await expect(page.locator('#input')).to_have_value('')
    assert any('send this anyway' in str(prompt) for prompt in prompts)
