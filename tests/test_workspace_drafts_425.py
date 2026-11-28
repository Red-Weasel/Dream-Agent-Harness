"""Run the real draft client against isolated in-memory HTTP fixtures."""
import asyncio
from pathlib import Path
from urllib.parse import unquote

import pytest
from playwright.async_api import async_playwright, expect


SOURCE = (Path(__file__).parents[1] / 'dream/gui/static/attachments.js').read_text()


@pytest.fixture
async def drafts():
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        state = {'a': {'text':'saved A','files':[],'revision':2}, 'b': {'text':'saved B','files':[],'revision':0}}
        calls, errors = [], []

        async def create(identity='a', session='backend-a', managed=True):
            page = await browser.new_page()
            page.set_default_timeout(4000)
            page.on('pageerror', lambda error: errors.append(str(error)))
            async def route(request):
                if request.request.url.endswith('/api/workspace-draft'):
                    if request.request.method == 'PUT':
                        body = request.request.post_data_json
                        calls.append((identity, body))
                        if body['expected_revision'] != state[identity]['revision']:
                            await request.fulfill(status=409, json={'error':'Draft changed in another view.'})
                            return
                        state[identity] = {**body['body'], 'revision':state[identity]['revision']+1}
                    await request.fulfill(json={**state[identity], 'workspace':'/fixture/'+identity,
                                                'conversation_id':identity})
                    return
                await request.fulfill(content_type='text/html', body='''<html><body><footer>
                  <div class="composer"><textarea id="input"></textarea><button id="send">Send</button></div>
                  </footer><script>
                  const TOKEN="test", $=id=>document.getElementById(id), input=$("input"), send=$("send");
                  let sending=false; function grow(){} function sysline(){}
                  window.DREAM_SESSION = ''' + str({'workspace_session_id':identity if managed else None,
                    'workspace':'/fixture/'+identity,'session_id':session}).replace("'", '"').replace('None', 'null') + ';\n' + SOURCE + '</script></body></html>')
            await page.route('**/*', route)
            await page.goto('http://dream.test/')
            if managed:
                await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
            return page

        yield create, state, calls, errors
        await browser.close()


async def test_durable_drafts_reopen_and_remain_conversation_scoped(drafts):
    create, state, calls, errors = drafts
    a = await create('a')
    b = await create('b')
    await expect(a.locator('#input')).to_have_value('saved A')
    await expect(b.locator('#input')).to_have_value('saved B')
    await a.locator('#input').fill('A pending task')
    assert await a.evaluate('DreamDraftPersistence.flush()')
    await a.close()
    reopened = await create('a', 'backend-restarted')
    await expect(reopened.locator('#input')).to_have_value('A pending task')
    await expect(b.locator('#input')).to_have_value('saved B')
    assert state['b']['revision'] == 0
    assert not errors


async def test_typing_during_ack_is_saved_as_next_revision(drafts):
    create, state, calls, errors = drafts
    page = await create()
    entered, release = asyncio.Event(), asyncio.Event()
    async def delay(route):
        if route.request.method != 'PUT':
            await route.fallback(); return
        entered.set()
        await release.wait()
        await route.fallback()
    await page.route('**/api/workspace-draft', delay)
    await page.locator('#input').fill('first')
    await asyncio.wait_for(entered.wait(), 3)
    await page.locator('#input').fill('newer typing')
    release.set()
    assert await page.evaluate('DreamDraftPersistence.flush()')
    assert [data['expected_revision'] for _, data in calls] == [2, 3]
    assert state['a']['text'] == 'newer typing'
    await expect(page.locator('#input')).to_have_value('newer typing')
    assert not errors


async def test_submission_ack_does_not_clear_newer_even_identical_text(drafts):
    create, state, calls, errors = drafts
    page = await create()
    await page.locator('#input').fill('same text')
    await page.evaluate('window.ticket=draftAttachments.captureSubmission()')
    await page.locator('#input').fill('changed')
    await page.locator('#input').fill('same text')
    await page.evaluate('draftAttachments.acknowledgeSubmission(ticket)')
    await expect(page.locator('#input')).to_have_value('same text')
    assert await page.evaluate('DreamDraftPersistence.flush()')
    assert state['a']['text'] == 'same text'
    await page.evaluate('draftAttachments.acknowledgeSubmission(draftAttachments.captureSubmission())')
    assert await page.evaluate('DreamDraftPersistence.flush()')
    assert state['a']['text'] == ''
    assert not errors


async def test_restart_attachment_requires_reattach_not_silent_resend(drafts):
    create, state, calls, errors = drafts
    state['a']['files'] = [{'id':'upload','name':'fixture.txt','path':'uploads/fixture.txt','size':4,
                           'workspace':'/fixture/a','session_id':'old-backend'}]
    page = await create('a', 'new-backend')
    await expect(page.locator('.attachment-state')).to_contain_text('Attach again')
    assert not await page.evaluate('draftAttachments.ready()')
    await expect(page.locator('#send')).to_be_disabled()
    assert not calls and not errors


async def _real_server_rules(page, uploads, confirm=True):
    """Stand in for the two server rules the fixture's permissive routes leave out.

    `/api/upload` names the conversation only for a request that named it (dream/gui/server.py `_upload`), and
    draft storage refuses a file that does not carry its workspace and session (workspace_state.py `draft_save`).
    """
    async def upload(route):
        headers = route.request.headers
        workspace, session = headers.get('x-dream-workspace'), headers.get('x-dream-session')
        uploads.append((workspace, session))
        number = len(uploads)
        record = {'ok':True, 'id':f'file-{number}', 'name':f'notes-{number}.txt', 'size':4,
                  'path':f'uploads/notes-{number}.txt'}
        if confirm and workspace is not None and session is not None:
            record.update(workspace=unquote(workspace), session_id=unquote(session))
        await route.fulfill(json=record)

    async def strict(route):
        if route.request.method == 'PUT':
            for item in route.request.post_data_json['body']['files']:
                if item.get('workspace') != '/fixture/a' or not isinstance(item.get('session_id'), str):
                    await route.fulfill(status=409, json={'error':'Attachment belongs to another workspace.'})
                    return
        await route.fallback()

    await page.route('**/api/upload*', upload)
    await page.route('**/api/workspace-draft', strict)


async def test_picked_file_names_its_conversation_so_the_draft_saves_and_can_be_sent(drafts):
    """The owner's report of 2026-11-10: a file from the + button left Send refused with "Your draft has not
    been saved". The upload never named its conversation, so draft storage refused every draft holding a file."""
    create, state, calls, errors = drafts
    page = await create()
    uploads = []
    await _real_server_rules(page, uploads)
    await page.locator('#file-input').set_input_files({'name':'notes.txt', 'mimeType':'text/plain', 'buffer':b'note'})
    await expect(page.locator('.attachment-state')).to_have_text('Ready')
    saved = await page.evaluate('DreamDraftPersistence.flush()')
    assert saved, await page.locator('#workspace-draft-status').text_content()
    assert uploads == [('%2Ffixture%2Fa', 'backend-a')]
    assert state['a']['files'] == [{'id':'file-1', 'name':'notes-1.txt', 'size':4, 'path':'uploads/notes-1.txt',
                                    'workspace':'/fixture/a', 'session_id':'backend-a'}]
    assert await page.evaluate('draftAttachments.ready()')
    await expect(page.locator('#send')).to_be_enabled()
    await expect(page.locator('#workspace-draft-status')).to_have_text('Draft saved')
    assert not errors


async def test_file_dropped_on_the_prompt_box_joins_the_draft_and_saves(drafts):
    create, state, calls, errors = drafts
    page = await create()
    uploads = []
    await _real_server_rules(page, uploads)
    await page.evaluate('''() => {
        const data = new DataTransfer();
        data.items.add(new File(['note'], 'dropped.txt', {type:'text/plain'}));
        for (const type of ['dragenter', 'dragover', 'drop'])
            input.dispatchEvent(new DragEvent(type, {dataTransfer:data, bubbles:true, cancelable:true}));
    }''')
    await expect(page.locator('.attachment-state')).to_have_text('Ready')
    saved = await page.evaluate('DreamDraftPersistence.flush()')
    assert saved, await page.locator('#workspace-draft-status').text_content()
    assert [item['id'] for item in state['a']['files']] == ['file-1']
    assert state['a']['files'][0]['workspace'] == '/fixture/a'
    assert await page.evaluate('!document.body.classList.contains("file-drag-page")')
    assert not errors


async def test_upload_the_server_did_not_tie_to_the_conversation_is_an_attachment_error_not_a_stuck_draft(drafts):
    create, state, calls, errors = drafts
    page = await create()
    uploads = []
    await _real_server_rules(page, uploads, confirm=False)
    await page.locator('#file-input').set_input_files({'name':'notes.txt', 'mimeType':'text/plain', 'buffer':b'note'})
    await expect(page.locator('.attachment-state')).to_contain_text('did not confirm')
    await expect(page.locator('.attachment button', has_text='Retry')).to_be_visible()
    await expect(page.locator('#send')).to_be_disabled()
    # Removing the file leaves an ordinary text draft that saves; nothing unsavable was ever stored.
    await page.locator('.attachment button[aria-label^="Remove"]').click()
    await page.locator('#input').fill('text only')
    assert await page.evaluate('DreamDraftPersistence.flush()')
    assert state['a']['files'] == [] and state['a']['text'] == 'text only'
    assert not errors


async def test_unmanaged_tab_uploads_as_before_without_naming_a_conversation(drafts):
    create, state, calls, errors = drafts
    page = await create(managed=False)
    uploads = []
    await _real_server_rules(page, uploads)
    await page.locator('#file-input').set_input_files({'name':'notes.txt', 'mimeType':'text/plain', 'buffer':b'note'})
    await expect(page.locator('.attachment-state')).to_have_text('Ready')
    assert uploads == [(None, None)]
    assert await page.evaluate('draftAttachments.ready()') and await page.evaluate('draftAttachments.ids()') == ['file-1']
    assert not errors


async def test_save_failure_is_visible_keeps_text_and_blocks_eviction(drafts):
    create, state, calls, errors = drafts
    page = await create()
    async def fail(route):
        await route.fulfill(status=507, json={'error':'Disk full. Your draft is not saved.'})
    await page.route('**/api/workspace-draft', fail)
    await page.locator('#input').fill('keep this')
    assert not await page.evaluate('DreamDraftPersistence.flush()')
    await expect(page.locator('#workspace-draft-status')).to_contain_text('Disk full')
    await expect(page.locator('#input')).to_have_value('keep this')
    assert await page.evaluate('DreamDraftPersistence.status().dirty')
    assert state['a']['text'] == 'saved A'
    await page.unroute('**/api/workspace-draft', fail)
    assert await page.evaluate('DreamDraftPersistence.flush()')
    assert state['a']['text'] == 'keep this'
    assert not errors


async def test_foreign_response_never_clears_or_applies_draft(drafts):
    create, state, calls, errors = drafts
    page = await create()
    await page.route('**/api/workspace-draft', lambda r:r.fulfill(json={
        'conversation_id':'b','workspace':'/fixture/b','revision':3,'text':'foreign','files':[]}))
    await page.locator('#input').fill('my draft')
    assert not await page.evaluate('DreamDraftPersistence.flush()')
    await expect(page.locator('#input')).to_have_value('my draft')
    await expect(page.locator('#workspace-draft-status')).to_contain_text('another conversation')
    assert not errors


async def test_matching_revision_with_wrong_content_is_not_acknowledged(drafts):
    create, state, calls, errors = drafts
    page = await create()
    await page.route('**/api/workspace-draft', lambda r:r.fulfill(json={
        'conversation_id':'a','workspace':'/fixture/a','revision':3,'text':'wrong content','files':[]}))
    await page.locator('#input').fill('my draft')
    assert not await page.evaluate('DreamDraftPersistence.flush()')
    await expect(page.locator('#input')).to_have_value('my draft')
    await expect(page.locator('#workspace-draft-status')).to_contain_text('did not match')
    assert await page.evaluate('DreamDraftPersistence.status().dirty')
    assert not errors


async def test_other_view_conflict_preserves_both_versions(drafts):
    create, state, calls, errors = drafts
    first = await create()
    second = await create()
    await first.locator('#input').fill('first view')
    assert await first.evaluate('DreamDraftPersistence.flush()')
    await second.locator('#input').fill('second view')
    assert not await second.evaluate('DreamDraftPersistence.flush()')
    await expect(second.locator('#workspace-draft-status')).to_contain_text('another view')
    await expect(second.locator('#input')).to_have_value('second view')
    assert state['a']['text'] == 'first view'
    assert not errors


async def test_legacy_session_storage_and_metadata_do_not_mutate_provider(drafts):
    create, state, calls, errors = drafts
    legacy = await create(managed=False)
    await legacy.locator('#input').fill('legacy draft')
    await legacy.reload()
    await expect(legacy.locator('#input')).to_have_value('legacy draft')
    assert not await legacy.evaluate('DreamDraftPersistence.flush()')
    managed = await create()
    await managed.evaluate('DreamDraftPersistence.setMetadata({model:"fixture-model",effort:"high"})')
    assert await managed.evaluate('DreamDraftPersistence.flush()')
    assert state['a']['model'] == 'fixture-model' and state['a']['effort'] == 'high'
    assert await managed.evaluate('DREAM_SESSION.model === undefined')
    assert not errors
