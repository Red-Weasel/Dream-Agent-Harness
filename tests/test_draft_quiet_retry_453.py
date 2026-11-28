"""DREAM-453: a draft-storage failure that passes by itself is retried quietly.

The owner's window, 2026-11-14: a red "Draft storage returned an unreadable response. Your text is kept here." line
with a "Retry draft storage" button stayed under the message box until the next keystroke."""
import sqlite3
from pathlib import Path

from playwright.async_api import expect

from test_desktop_chat import chat as _chat
from test_workspace_drafts_425 import drafts as _drafts

chat = _chat
drafts = _drafts


async def test_an_unreadable_answer_is_retried_without_a_red_line_or_a_button(drafts):
    create, state, calls, errors = drafts
    page = await create()
    left = {'failures': 1}

    async def fail_once(route):
        if route.request.method == 'PUT' and left['failures']:
            left['failures'] -= 1
            await route.fulfill(status=500, content_type='text/plain', body='Internal Server Error')
        else:
            await route.fallback()
    await page.route('**/api/workspace-draft', fail_once)
    await page.locator('#input').fill('keep this')
    assert not await page.evaluate('DreamDraftPersistence.flush()')
    status = page.locator('#workspace-draft-status')
    await expect(status).to_contain_text('Draft not saved yet')
    await expect(status).to_have_attribute('data-state', 'pending')            # not the red error state
    await expect(status.locator('button')).to_have_count(0)
    await expect(page.locator('#input')).to_have_value('keep this')
    await expect(status).to_have_text('Draft saved', timeout=6000)             # its own retry, two seconds later
    assert state['a']['text'] == 'keep this'


async def test_a_storage_fault_is_answered_readably_so_the_page_can_retry(chat):
    srv, page, _, _ = chat

    class Store:
        conversation_id = srv._session.get('workspace_session_id')
        workspace = str(Path(srv._session.get('workspace', '')).resolve())

        def draft_get(self, session_id):
            raise sqlite3.OperationalError('database is locked')
    before = getattr(srv.bus, 'workspace_state', None)
    srv.bus.workspace_state = Store()
    try:
        answer = await page.evaluate("fetch('/api/workspace-draft', {headers:{'X-Dream-Token':TOKEN}})"
                                     ".then(async r => [r.status, await r.json()])")
    finally:
        srv.bus.workspace_state = before
    assert answer[0] == 503 and 'busy' in answer[1]['error']
