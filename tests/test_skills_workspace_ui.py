"""DREAM-324: paired skill selection, keyboard and failure recovery. The profile picker, Apply profile and Save as
profile went with skill presets (DREAM-818)."""
import pytest
from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401
from test_workspace_library_ui import library  # noqa: F401
from dream import config


@pytest.fixture
async def selection(library):
    _, page, prompts, _, _ = library
    state = {'session_id':'chat-test', 'revision':'r1', 'names':[], 'source':'No skills selected'}
    writes=[]
    async def route(request):
        if request.request.method == 'POST':
            body=request.request.post_data_json
            assert body['session_id']=='chat-test' and body['revision']==state['revision']
            writes.append(body)
            state.update(names=body['names'],revision='r'+str(len(writes)+1))
        await request.fulfill(json=state)
    await page.route('**/api/skill-selection',route)
    return page,state,writes,prompts


async def test_keyboard_activation_is_current_session_and_preserves_startup(selection):
    page,state,writes,prompts=selection
    await page.locator('#dream-nav-skills').click()
    toggle=page.get_by_role('button',name='Activate writing',exact=True)
    await expect(toggle).to_be_enabled()
    await page.locator('[data-key=writing]').focus()
    await page.keyboard.press('Tab')
    await expect(toggle).to_be_focused()
    await page.keyboard.press('Enter')
    toggle=page.get_by_role('button',name='Deactivate writing',exact=True)
    await expect(toggle).to_have_attribute('aria-pressed','true')
    await expect(toggle).to_be_focused()
    assert state['names']==['writing'] and not (config.DATA_DIR/'config'/'presets.json').exists()
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('button',name='Activate writing',exact=True)).to_have_attribute('aria-pressed','false')
    assert state['names']==[] and len(writes)==2 and prompts==[]


async def test_the_page_has_no_profile_or_preset_controls_and_asks_for_none(selection):
    page,state,writes,prompts=selection
    asked=[]
    async def presets_route(route):
        asked.append(route.request.method)
        await route.fulfill(status=404,json={'error':'Not found'})
    await page.route('**/api/presets',presets_route)
    await page.locator('#dream-nav-skills').click()
    await page.get_by_role('button',name='Activate writing',exact=True).click()
    await expect(page.get_by_role('button',name='Deactivate writing',exact=True)).to_be_visible()
    skills=page.locator('#dream-skills-page')
    await expect(skills.locator('.skills-profile-toolbar, .skills-profile-form, .skills-profile-state')).to_have_count(0)
    await expect(skills.get_by_label('Skill profile',exact=True)).to_have_count(0)
    for gone in ('Apply profile','Save as profile','Save profile','Use for next session'):
        await expect(skills.get_by_role('button',name=gone,exact=True)).to_have_count(0)
    await expect(skills.locator('.skills-selection')).not_to_contain_text('rofile')     # Profile, profile
    await expect(skills.locator('.skills-selection')).not_to_contain_text('reset')      # Preset, preset
    await expect(skills.locator('.skills-selection')).to_contain_text('New sessions start with every enabled skill active.')
    # The first thing in the column is the search, with no empty row or separator above it.
    first=skills.locator('.skills-selection > *').first
    await expect(first).to_have_class('skills-search-toolbar')
    assert asked==[] and len(writes)==1 and prompts==[]


async def test_failed_apply_keeps_truthful_state_and_refresh_failure_disables(selection):
    page,state,writes,_=selection
    await page.locator('#dream-nav-skills').click()
    await page.route('**/api/skill-selection',lambda r:r.fulfill(status=400,json={'error':'Wait until the current turn finishes.'}) if r.request.method=='POST' else r.fulfill(json=state))
    await page.get_by_role('button',name='Activate writing',exact=True).click()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('current turn')
    await expect(page.get_by_role('button',name='Activate writing',exact=True)).to_have_attribute('aria-pressed','false')
    assert writes==[]
    await page.route('**/api/skill-selection',lambda r:r.fulfill(status=503,json={'error':'Session disconnected'}))
    await page.locator('#dream-skills-page').get_by_role('button',name='Refresh',exact=True).click()
    await expect(page.get_by_role('button',name='Activate writing',exact=True)).to_be_disabled()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('disconnected')


async def test_drafting_task_does_not_activate_or_send(selection):
    page,state,writes,prompts=selection
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=writing]').click()
    await expect(page.locator('.skills-draft-help')).to_contain_text('Activate this skill')
    await page.get_by_role('button',name='Draft a task',exact=True).click()
    await expect(page.locator('#input')).to_have_value('Use the writing skill.')
    assert state['names']==[] and writes==[] and prompts==[]


async def test_shared_rows_align_at_desktop_and_mobile_and_override_note(selection):
    page,state,_,_=selection
    rows=[{'name':'writing','description':'Write clear instructions and review wording','managed':True},
          {'name':'review','description':'Check a long description that wraps onto several lines on a narrow screen.','managed':False}]
    await page.route('**/api/skills',lambda r:r.fulfill(json={'skills':rows,'notes':['Using your edited handoff skill']}))
    await page.locator('#dream-nav-skills').click()
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Using your edited')
    await expect(page.locator('#dream-skills-page .library-status')).to_have_attribute('data-error','false')
    for width,height in [(1920,1080),(1440,1000),(390,844)]:
        await page.set_viewport_size({'width':width,'height':height})
        for pair in await page.locator('.skills-list-empty').all():
            assert not await pair.is_visible()
        positions=await page.locator('.skills-table .skills-pair').evaluate_all('(rows)=>rows.map(r=>[...r.children].map(c=>{const b=c.getBoundingClientRect();return {top:b.top,height:b.height}}))')
        assert all(abs(a['top']-b['top'])<1 and abs(a['height']-b['height'])<1 for a,b in positions)
        assert await page.locator('#dream-skills-page').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        detail=page.locator('#dream-skills-page .library-detail')
        await expect(detail).to_be_visible()
        if width >= 1440:
            selector_box=await page.locator('.skills-selection').bounding_box()
            detail_box=await detail.bounding_box()
            assert selector_box['width'] <= 640
            assert detail_box['x'] >= selector_box['x']+selector_box['width']
            assert abs(detail_box['y']-selector_box['y']) < 1
        await page.screenshot(path=f'/tmp/dream326-skills-{width}.png',full_page=True)
        if width == 390:
            await page.locator('.skills-table').scroll_into_view_if_needed()
            await page.screenshot(path='/tmp/dream324-skills-390-rows.png',full_page=True)
    await page.get_by_label('Search skills',exact=True).fill('nothing matches')
    await expect(page.locator('.skills-list-empty')).to_contain_text('No matching skills')


async def test_a_plugin_skill_defaults_to_an_explicit_personal_copy(library):
    _, page, prompts, _, writes = library
    plugin = {'name': 'greet-people', 'description': 'Greets people', 'source': 'plugin', 'origin': 'plugin',
              'managed': False, 'enabled': True, 'sha256': 'p1',
              'content': '---\nname: greet-people\ndescription: Greets people\n---\n\nSay hello.'}
    rows = [plugin]
    await page.route('**/api/skills', lambda r: r.fulfill(json={'skills': rows}))
    await page.route('**/api/skills/greet-people', lambda r: r.fulfill(json=plugin) if r.request.method == 'GET'
                     else (writes.append(r.request.post_data_json), r.fulfill(json={**plugin, 'origin': 'copy', 'managed': True,
                                                                                     'content': r.request.post_data_json['content'], 'sha256': 'c1'}))[1])
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key=greet-people]').click()
    editor = page.get_by_label('Skill Markdown', exact=True)
    await expect(page.locator('.skill-save-destination')).to_have_text('Saves a personal copy.')
    await expect(editor).to_be_editable()
    await editor.fill(plugin['content'] + '\nMy way.')
    await page.get_by_role('button', name='Save skill').click()
    await expect(page.get_by_role('button', name='Remove your version')).to_be_visible()
    assert writes[-1] == {'name': 'greet-people', 'content': plugin['content'] + '\nMy way.', 'expected_sha256': 'p1', 'save_mode': 'personal'}
    assert prompts == []


async def test_skill_editor_stays_beside_selection_and_close_restores_empty(selection):
    page,_,_,_=selection
    await page.set_viewport_size({'width':1920,'height':1080})
    await page.locator('#dream-nav-skills').click()
    detail=page.locator('#dream-skills-page .library-detail')
    await expect(detail.get_by_role('heading',name='Instructions you can shape')).to_be_visible()
    await page.locator('[data-key=writing]').focus()
    await page.keyboard.press('Enter')
    editor=page.get_by_label('Skill Markdown',exact=True)
    await expect(editor).to_be_visible()
    assert 'Full instructions beyond the catalog.' in await editor.input_value()
    selector_box=await page.locator('.skills-selection').bounding_box()
    editor_box=await detail.bounding_box()
    assert editor_box['x'] >= selector_box['x']+selector_box['width']
    assert abs(editor_box['y']-selector_box['y']) < 1
    await page.screenshot(path='/tmp/dream326-skills-editor-1920.png',full_page=True)
    await editor.fill('Unsaved draft remains here')
    await page.get_by_role('button',name='Close instructions').click()
    await expect(editor).to_have_value('Unsaved draft remains here')
    await expect(page.locator('#dream-skills-page .library-status')).to_contain_text('Save this draft')
    await page.get_by_role('button',name='Discard changes').click()
    await page.get_by_role('button',name='Activate writing',exact=True).click()
    await page.get_by_role('button',name='Read writing',exact=True).click()
    await expect(editor).to_be_visible()
    await page.get_by_role('button',name='Close instructions').click()
    await expect(detail.get_by_role('heading',name='Instructions you can shape')).to_be_visible()
    await page.set_viewport_size({'width':390,'height':844})
    await page.locator('[data-key=writing]').click()
    await expect(editor).to_be_visible()
    assert await page.locator('#dream-skills-page').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    await page.screenshot(path='/tmp/dream326-skills-editor-390.png',full_page=True)
