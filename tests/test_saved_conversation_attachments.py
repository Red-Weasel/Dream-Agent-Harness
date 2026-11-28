"""Attach a file in a saved conversation with the shipped page, the real server and the real draft store.

The owner's report of 2026-11-10 ("Your draft has not been saved") passed every existing test because none
uploaded a file in a saved conversation without a stand-in for the upload route or the draft store. No model runs.
"""
import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.gui.workspace_state import WorkspaceState


@pytest.fixture
async def saved_conversation(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    workspace = tmp_path / 'project-a'
    workspace.mkdir()
    bus = EventBus()
    store = WorkspaceState(tmp_path / 'private', 'conversation-a', workspace)
    bus.bind_workspace_state(store)
    session = dict(workspace=str(workspace.resolve()), session_id='backend-a',
                   workspace_session_id='conversation-a', provider='test', model='fixture')
    server = StudioServer(bus, session=session, on_prompt=lambda *_: None)
    url = await server.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1200, 'height': 900}, reduced_motion='reduce')
            page.set_default_timeout(6000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
            yield server, store, page, errors
            await browser.close()
    finally:
        await server.stop()
        bus.close_workspace_state()


async def _draft_saves_with(page, store, name):
    saved = await page.evaluate('DreamDraftPersistence.flush()')
    assert saved, await page.locator('#workspace-draft-status').text_content()
    files = store.draft_get('backend-a')['files']
    assert [item['name'] for item in files] == [name] and not files[0]['reattach_required']
    assert await page.evaluate('draftAttachments.ready()')


async def test_file_from_the_plus_button_saves_with_the_draft(saved_conversation):
    server, store, page, errors = saved_conversation
    await page.locator('#file-input').set_input_files({'name': 'notes.txt', 'mimeType': 'text/plain', 'buffer': b'note'})
    await expect(page.locator('.attachment-state')).to_have_text('Ready')
    await _draft_saves_with(page, store, 'notes.txt')
    await expect(page.locator('#send')).to_be_enabled()
    assert not errors, errors


async def test_prompt_optimizer_file_saves_with_the_draft(saved_conversation):
    server, store, page, errors = saved_conversation
    await page.keyboard.press('Control+k')
    await page.locator('#dream-command-search').fill('Optimize prompt')
    await page.locator('#dream-command-list').get_by_role('button', name='Optimize prompt', exact=True).click()
    await page.locator('#po-draft').fill('Explain the supplied evidence.')
    await page.locator('#po-file-input').set_input_files(
        {'name': 'reference.txt', 'mimeType': 'text/plain', 'buffer': b'Version 17.'})
    await expect(page.locator('#po-files')).to_contain_text('Ready')
    await page.locator('#po-quick').click()
    await expect(page.locator('#po-status')).to_contain_text('No model was used')
    await page.locator('#po-use').click()
    ids = await page.evaluate('draftAttachments.ids()')
    assert len(ids) == 1 and ids[0] in server._uploads
    await _draft_saves_with(page, store, 'reference.txt')
    assert not errors, errors
