"""Rust audit B91–104: delayed/failing UI responses never discard owner drafts."""
import asyncio

from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401
from test_workspace_library_ui import library  # noqa: F401
from test_skills_workspace_ui import selection  # noqa: F401


async def test_first_listing_failure_is_unavailable_not_empty(selection):
    page, _, _, _ = selection
    gate = asyncio.Event()
    async def fail(route):
        await gate.wait()
        await route.fulfill(status=500, content_type='text/plain', body='Internal Server Error')
    await page.route('**/api/skills', fail)
    await page.locator('#dream-nav-skills').click()
    await expect(page.locator('.skills-list-empty')).to_have_count(0)
    await expect(page.locator('#dream-skills-page .library-count')).not_to_contain_text('0 of 0')
    gate.set()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Request failed (500)')
    await expect(page.locator('.skills-list-empty')).to_have_count(0)


async def test_stale_skill_read_failure_does_not_replace_new_selection_status(selection):
    page, _, _, _ = selection
    gate = asyncio.Event()
    async def fail(route):
        await gate.wait()
        await route.fulfill(status=503, json={'error':'OLD read failed'})
    await page.route('**/api/skills/writing', fail)
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    await page.get_by_role('button', name='New skill', exact=True).click()
    gate.set()
    await page.wait_for_timeout(100)
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Choose a unique skill')
    await expect(page.get_by_role('heading', name='Build a skill')).to_be_visible()


async def test_name_changes_only_frontmatter_without_destroying_description(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await page.get_by_role('button', name='New skill', exact=True).click()
    name = page.get_by_label('Skill name', exact=True)
    text = page.get_by_label('Skill Markdown', exact=True)
    await name.fill('first-name')
    await name.fill('')
    await name.fill('review')
    assert 'name: review\ndescription: Describe' in await text.input_value()
    body = '---\ndescription: Keep this\n---\n\nname: body-example\n'
    await text.fill(body)
    await name.fill('new-review')
    await expect(text).to_have_value(body)


async def test_profile_draft_survives_refresh_and_selection_and_deleted_choice(selection):
    page, state, _, _ = selection
    await page.route('**/api/presets', lambda r:r.fulfill(json={'presets':[{'name':'Saved','items':{'skills':['writing']}}],'sha256':'p1'}))
    await page.locator('#dream-nav-skills').click()
    await page.get_by_label('Skill profile', exact=True).select_option('Saved')
    await page.get_by_role('button', name='Save as profile', exact=True).click()
    name = page.get_by_label('Profile name', exact=True)
    await name.fill('My unsaved profile')
    await page.get_by_role('button', name='Activate writing', exact=True).click()
    await expect(name).to_have_value('My unsaved profile')
    await page.route('**/api/presets', lambda r:r.fulfill(json={'presets':[],'sha256':'p2'}))
    await page.locator('#dream-skills-page').get_by_role('button', name='Refresh', exact=True).click()
    await expect(name).to_have_value('My unsaved profile')
    await page.get_by_role('button', name='Cancel', exact=True).click()
    await expect(page.get_by_label('Skill profile', exact=True)).to_have_value('')
    await expect(page.get_by_role('button', name='Apply profile', exact=True)).to_be_disabled()
    assert state['names'] == ['writing']


async def test_save_blocks_discard_and_destination_but_preserves_typing_and_new_metadata(selection):
    page, _, _, _ = selection
    gate = asyncio.Event()
    writes = []
    item = {'name':'writing','content':'---\nname: writing\ndescription: Write\n---\nOriginal',
            'sha256':'v1','managed':False,'origin':'installed','save_mode':'personal','save_modes':['global','personal']}
    async def handler(route):
        if route.request.method == 'GET':
            await route.fulfill(json=item)
            return
        writes.append(route.request.post_data_json)
        await gate.wait()
        await route.fulfill(json={**item,'managed':True,'origin':'copy','sha256':'v2',
                                  'content':writes[-1]['content'],'save_modes':['personal']})
    await page.route('**/api/skills/writing', handler)
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    text = page.get_by_label('Skill Markdown', exact=True)
    await text.fill(item['content']+'\nSaved version')
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.get_by_role('button', name='Discard changes', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Close instructions', exact=True)).to_be_disabled()
    await expect(page.get_by_label('Skill save destination', exact=True)).to_be_disabled()
    newer = item['content']+'\nStill typing'
    await text.fill(newer)
    gate.set()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('newer edits')
    await expect(text).to_have_value(newer)
    await expect(page.locator('.skill-save-destination')).to_have_text('Updates this skill.')
    await expect(page.get_by_label('Skill save destination', exact=True)).to_have_count(0)
    await expect(page.get_by_role('button', name='Remove your version', exact=True)).to_be_visible()
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Skill saved')
    assert writes[-1]['expected_sha256'] == 'v2'
    assert writes[-1]['content'] == newer


async def test_new_skill_name_is_locked_until_save_finishes(selection):
    page, _, _, _ = selection
    gate = asyncio.Event()
    async def create(route):
        if route.request.method != 'POST':
            await route.fallback()
            return
        data = route.request.post_data_json
        await gate.wait()
        await route.fulfill(json={**data,'sha256':'new1','managed':True,'origin':'yours','save_modes':['personal']})
    await page.route('**/api/skills', create)
    await page.locator('#dream-nav-skills').click()
    await page.get_by_role('button', name='New skill', exact=True).click()
    await page.get_by_label('Skill name', exact=True).fill('created')
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.get_by_label('Skill name', exact=True)).not_to_be_editable()
    gate.set()
    await expect(page.get_by_role('button', name='Delete', exact=True)).to_be_visible()


async def test_save_refresh_supersedes_older_refresh(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    gate = asyncio.Event()
    calls = []
    async def listing(route):
        calls.append(route)
        if len(calls) == 1:
            await gate.wait()
            await route.fulfill(json={'skills':[{'name':'writing','description':'OLD listing','managed':False}]})
        else:
            await route.fulfill(json={'skills':[{'name':'writing','description':'NEW listing','managed':True}]})
    await page.route('**/api/skills', listing)
    await page.locator('#dream-skills-page').get_by_role('button', name='Refresh', exact=True).click()
    await page.get_by_label('Skill Markdown', exact=True).fill('saved text')
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('[data-key=writing]')).to_contain_text('NEW listing')
    gate.set()
    await page.wait_for_timeout(100)
    await expect(page.locator('[data-key=writing]')).to_contain_text('NEW listing')
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Skill saved')


async def test_usage_matches_catalog_name_not_raw_id_and_keyboard_viewports(selection):
    page, _, _, _ = selection
    item = {'name':'Code Review','description':'Check code','content':'Instructions','managed':False}
    await page.route('**/api/skills', lambda r:r.fulfill(json={'skills':[item]}))
    await page.route('**/api/skills/Code%20Review', lambda r:r.fulfill(json=item))
    await page.route('**/api/extensions', lambda r:r.fulfill(json={'extensions':[
        {'kind':'skill','id':'skill:code review','name':'Code Review','provenance':'test-package','usage':{'counts':{'opened':3}}}]}))
    await page.locator('#dream-nav-skills').click()
    await page.get_by_label('Search skills', exact=True).focus()
    await page.keyboard.press('ArrowDown')
    await page.keyboard.press('Enter')
    await expect(page.get_by_label('Skill source and usage')).to_contain_text('3 opened')
    for width in (1440, 390):
        await page.set_viewport_size({'width':width,'height':1000})
        await page.get_by_label('Skill Markdown', exact=True).scroll_into_view_if_needed()
        assert await page.locator('#dream-skills-page').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        await page.screenshot(path=f'/tmp/dream412-skills-{width}.png', full_page=True)


async def test_save_failure_unlocks_controls_and_keeps_exact_draft(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    await page.route('**/api/skills/writing', lambda r:r.fulfill(status=409, json={'error':'File changed; reload before saving.'}))
    text = page.get_by_label('Skill Markdown', exact=True)
    await text.fill('My complete unsaved draft')
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('.library-save-error')).to_contain_text('File changed')
    await expect(text).to_have_value('My complete unsaved draft')
    await expect(page.get_by_role('button', name='Save skill', exact=True)).to_be_enabled()
    await expect(page.get_by_role('button', name='Discard changes', exact=True)).to_be_enabled()
    await page.screenshot(path='/tmp/dream412-skills-save-error.png', full_page=True)


async def test_read_answer_after_close_does_not_reopen_instructions(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    gate = asyncio.Event()
    async def delayed(route):
        await gate.wait()
        await route.fulfill(json={'name':'writing','content':'Late answer'})
    await page.route('**/api/skills/writing', delayed)
    await page.locator('[data-key=writing]').click()
    await page.get_by_role('button', name='Close instructions', exact=True).click()
    gate.set()
    await page.wait_for_timeout(100)
    await expect(page.get_by_role('heading', name='Instructions you can shape')).to_be_visible()
    await expect(page.get_by_label('Skill Markdown', exact=True)).to_have_count(0)


async def test_profile_failure_preserves_name_and_cancel_restores_keyboard_focus(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await page.get_by_role('button', name='Save as profile', exact=True).click()
    name = page.get_by_label('Profile name', exact=True)
    await name.fill('Keep this name')
    await page.route('**/api/presets', lambda r:r.fulfill(status=503, content_type='text/plain', body='Temporarily unavailable'))
    await page.get_by_role('button', name='Save profile', exact=True).focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Request failed (503)')
    await expect(name).to_have_value('Keep this name')
    await expect(name).to_be_editable()
    await expect(page.get_by_role('button', name='Save profile', exact=True)).to_be_enabled()
    await page.get_by_role('button', name='Cancel', exact=True).focus()
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('button', name='Save as profile', exact=True)).to_be_focused()


async def test_save_refresh_failure_still_reports_saved_and_keeps_current_revision(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    text = page.get_by_label('Skill Markdown', exact=True)
    await text.fill('Saved despite catalog failure')
    await page.route('**/api/skills', lambda r:r.fulfill(status=503, json={'error':'Catalog unavailable'}))
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Skill saved. Library refresh failed')
    await expect(text).to_have_value('Saved despite catalog failure')
    await expect(page.locator('.library-savebar [role=status]')).to_have_text('No unsaved changes')
    await expect(page.get_by_role('button', name='Save skill', exact=True)).to_be_enabled()


async def test_refresh_does_not_undo_newer_session_selection_event(selection):
    page, _, _, _ = selection
    await page.locator('#dream-nav-skills').click()
    await expect(page.get_by_role('button', name='Activate writing', exact=True)).to_be_enabled()
    gate = asyncio.Event()
    async def old_selection(route):
        await gate.wait()
        await route.fulfill(json={'session_id':'chat-test','revision':'old','names':[]})
    await page.route('**/api/skill-selection', old_selection)
    await page.locator('#dream-skills-page').get_by_role('button', name='Refresh', exact=True).click()
    await page.evaluate("window.dispatchEvent(new CustomEvent('dream:skills-selection',{detail:{session_id:'chat-test',revision:'new',names:['writing']}}))")
    gate.set()
    await expect(page.get_by_role('button', name='Deactivate writing', exact=True)).to_be_enabled()


async def test_delayed_delete_cannot_clear_newer_skill_draft(selection):
    page, _, _, _ = selection
    item = {'name':'personal','description':'My skill','content':'Original A','sha256':'a1','managed':True,'origin':'yours'}
    gate, started = asyncio.Event(), asyncio.Event()
    removed = []
    async def remove(route):
        removed.append(route.request.post_data_json)
        started.set()
        await gate.wait()
        await route.fulfill(json={'restored':False})
    await page.route('**/api/skills', lambda r:r.fulfill(json={'skills':[item,{'name':'writing','description':'Another skill','managed':False}]}))
    await page.route('**/api/skills/personal', lambda r:r.fulfill(json=item))
    await page.route('**/api/skills/personal/remove', remove)
    page.on('dialog', lambda dialog:dialog.accept())
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=personal]').click()
    await page.get_by_role('button', name='Delete', exact=True).click()
    await asyncio.wait_for(started.wait(), 3)
    await page.locator('[data-key=writing]').click()
    text = page.get_by_label('Skill Markdown', exact=True)
    await expect(page.get_by_label('Skill name', exact=True)).to_have_value('writing')
    await text.fill('Do not lose my newer B draft')
    gate.set()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('trash')
    await expect(text).to_have_value('Do not lose my newer B draft')
    await expect(page.locator('.library-savebar [role=status]')).to_have_text('Unsaved changes')
    await page.get_by_role('button', name='Close instructions', exact=True).click()
    await expect(text).to_have_value('Do not lose my newer B draft')
    assert removed == [{'expected_sha256':'a1'}]


async def test_pending_delete_locks_original_editor_and_failure_restores_draft(selection):
    page, _, _, _ = selection
    item = {'name':'personal','description':'My skill','content':'Original A','sha256':'a1','managed':True,'origin':'yours'}
    gate, started = asyncio.Event(), asyncio.Event()
    async def remove(route):
        started.set()
        await gate.wait()
        await route.fulfill(status=409, json={'error':'Skill changed on disk'})
    await page.route('**/api/skills', lambda r:r.fulfill(json={'skills':[item]}))
    await page.route('**/api/skills/personal', lambda r:r.fulfill(json=item))
    await page.route('**/api/skills/personal/remove', remove)
    page.on('dialog', lambda dialog:dialog.accept())
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=personal]').click()
    text = page.get_by_label('Skill Markdown', exact=True)
    await text.fill('Unsaved A draft remains after failed deletion')
    await page.get_by_role('button', name='Delete', exact=True).click()
    await asyncio.wait_for(started.wait(), 3)
    await expect(text).not_to_be_editable()
    await expect(page.get_by_role('button', name='Save skill', exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Discard changes', exact=True)).to_be_disabled()
    gate.set()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Skill changed on disk')
    await expect(text).to_have_value('Unsaved A draft remains after failed deletion')
    await expect(text).to_be_editable()
    await expect(page.get_by_role('button', name='Delete', exact=True)).to_be_enabled()
    await expect(page.get_by_role('button', name='Save skill', exact=True)).to_be_enabled()
