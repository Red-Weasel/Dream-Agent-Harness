"""Lucid mission journeys against a model-free, revisioned synthetic API.

The production page/assets are served by StudioServer. Backend persistence and
completion authority are covered separately; this fixture verifies UI adoption.
"""
from __future__ import annotations

import asyncio
import copy
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer

pytestmark = pytest.mark.asyncio
STATIC = Path(__file__).resolve().parents[1] / 'dream/gui/static'


@pytest.fixture
async def missions(monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    state = SimpleNamespace(
        workspace='/synthetic/mission-workspace', session_id='mission-ui', calls=[],
        documents=[], revision=0, delay=0, failure='', detail_failure='', handoff_delay=0,
        prompts=[], errors=[], recoveries=[], recovery_available=True,
    )
    srv = StudioServer(EventBus(), on_prompt=state.prompts.append,
                       session={'provider': 'OpenAI', 'model': 'fixture',
                                'session_id': state.session_id, 'workspace': state.workspace})
    url = await srv.start()

    def response(mission=None):
        base = dict(workspace=state.workspace, session_id=state.session_id)
        if mission is not None:
            base['mission'] = copy.deepcopy(mission)
        return base

    async def serve(route):
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(route.request.url)
        action = parsed.path.rsplit('/', 1)[-1]
        payload = route.request.post_data_json if route.request.method == 'POST' else {}
        state.calls.append((action, payload))
        if route.request.method == 'GET':
            query = parse_qs(parsed.query)
            assert query['workspace'] == [state.workspace]
            assert query['session_id'] == [state.session_id]
        key = payload.get('mission_id') or parse_qs(parsed.query).get('mission_id', [''])[0]
        mission = next((m for m in state.documents if m['id'] == key), None)
        if state.delay:
            await asyncio.sleep(state.delay)
        if state.failure or (action == 'detail' and state.detail_failure):
            await route.fulfill(status=409, json={'error': state.failure or state.detail_failure})
            return
        if action == 'list':
            await route.fulfill(json=dict(response(), missions=copy.deepcopy(state.documents),
                                          recoveries=state.recoveries, recovery_available=state.recovery_available))
            return
        if action == 'detail':
            await route.fulfill(json=response(mission))
            return
        assert payload['workspace'] == state.workspace
        assert payload['session_id'] == state.session_id
        if action != 'create' and payload['expected_revision'] != mission['revision']:
            await route.fulfill(status=409, json={'error': 'Mission changed. Refresh before saving.'})
            return
        if action == 'handoff':
            value = dict(response(), mission_id=mission['id'], revision=mission['revision'],
                         text='Continue mission: ' + mission['goal'])
            if state.handoff_delay:
                await asyncio.sleep(state.handoff_delay)
            await route.fulfill(json=value)
            return
        if action == 'create':
            mission = {k: payload[k] for k in ['title', 'goal', 'acceptance', 'decisions']}
            mission.update(id='mission-' + str(len(state.documents) + 1), tasks=[])
            state.documents.append(mission)
        elif action == 'update':
            mission.update({k: payload[k] for k in ['title', 'goal', 'acceptance', 'decisions']})
        elif action == 'task_add':
            task = {k: payload[k] for k in ['title', 'notes', 'owner', 'deliverable', 'depends_on']}
            task.update(id=len(mission['tasks']) + 1, status='open', column='open', position=len(mission['tasks']))
            mission['tasks'].append(task)
        elif action == 'task_link':
            mission['tasks'].append(dict(id=payload['task_id'], title='Existing task', notes='', owner='',
                                         deliverable='', depends_on=[], status='done', column='reported_done',
                                         position=len(mission['tasks'])))
        elif action == 'task_order':
            for task in mission['tasks']:
                task['position'] = payload['task_ids'].index(task['id'])
            mission['tasks'].sort(key=lambda t: t['position'])
        elif action == 'task_update':
            task = next(t for t in mission['tasks'] if t['id'] == payload['task_id'])
            if payload.get('status') == 'active' and payload.get('depends_on'):
                await route.fulfill(status=409, json={'error': 'Complete prerequisite tasks before starting this task.'})
                return
            task.update({k: v for k, v in payload.items() if k in ['title', 'notes', 'owner', 'deliverable', 'depends_on', 'status']})
            task['column'] = {'done': 'reported_done', 'active': 'active', 'blocked': 'blocked', 'open': 'open'}[task['status']]
        else:
            raise AssertionError(action)
        state.revision += 1
        mission['revision'] = 'revision-' + str(state.revision)
        await route.fulfill(json=response(mission))

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            state.page = page = await browser.new_page(viewport={'width': 1600, 'height': 1000})
            page.set_default_timeout(5000)
            page.on('pageerror', lambda e: state.errors.append(str(e)))
            await page.route('**/api/missions/**', serve)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            # The entrypoint stylesheet wiring belongs to the integration owner.
            if not await page.locator('link[href*="nested-missions.css"]').count():
                await page.add_style_tag(path=str(STATIC / 'nested-missions.css'))
            await page.locator('#dream-nav-nested').click()
            await page.locator('#nd-tab-workflows').click()
            await expect(page.get_by_role('button', name='New mission', exact=True)).to_be_enabled()
            yield state
            assert state.errors == []
            assert state.prompts == []
            await browser.close()
    finally:
        await srv.stop()


async def create_mission(s, title='Ship the dashboard'):
    page = s.page
    await page.get_by_role('button', name='New mission', exact=True).click()
    await page.get_by_role('textbox', name='Mission title', exact=True).fill(title)
    await page.get_by_role('textbox', name='Goal', exact=True).fill('Deliver a usable dashboard')
    await page.get_by_role('textbox', name='Success criteria', exact=True).fill('Keyboard and narrow layouts work')
    await page.get_by_role('textbox', name='Accepted decisions', exact=True).fill('Use the existing components')
    await page.get_by_role('button', name='Create mission', exact=True).click()
    await expect(page.locator('.nd-mission-heading h2')).to_have_text(title)


async def add_task(s, title='Build the layout'):
    page = s.page
    await page.get_by_role('button', name='Add task', exact=True).click()
    await page.get_by_role('textbox', name='Task title', exact=True).fill(title)
    await page.get_by_role('textbox', name='Owner (planning label)', exact=True).fill('UI team')
    await page.get_by_role('textbox', name='Deliverable', exact=True).fill('Reviewed component')
    await page.get_by_role('button', name='Create task', exact=True).click()
    await expect(page.locator('.nd-mission-task').filter(has_text=title)).to_be_visible()


async def test_create_edit_reload_and_link_preserve_saved_plan(missions):
    s = missions
    await expect(s.page.get_by_text('Start a mission', exact=True)).to_be_visible()
    await create_mission(s)
    await add_task(s)
    await s.page.get_by_role('button', name='Edit mission', exact=True).click()
    await s.page.get_by_role('textbox', name='Mission title', exact=True).fill('Dashboard release')
    await s.page.get_by_role('button', name='Save mission', exact=True).click()
    await expect(s.page.locator('.nd-mission-heading h2')).to_have_text('Dashboard release')
    await s.page.reload()
    await expect(s.page.locator('#stat')).to_have_text('Ready')
    await s.page.locator('#dream-nav-nested').click()
    await s.page.locator('#nd-tab-workflows').click()
    await expect(s.page.locator('.nd-mission-task')).to_have_count(1)
    await s.page.get_by_role('button', name='Link existing task', exact=True).click()
    await s.page.get_by_role('spinbutton', name='Existing task ID').fill('42')
    await s.page.get_by_role('button', name='Link task', exact=True).click()
    await expect(s.page.locator('[data-column=reported_done]')).to_contain_text('Existing task')
    assert s.documents[0]['acceptance'] == 'Keyboard and narrow layouts work'
    assert s.documents[0]['decisions'] == 'Use the existing components'


async def test_dependency_refusal_preserves_fields_and_keyboard_retry(missions):
    s = missions
    await create_mission(s)
    await add_task(s, 'First task')
    await add_task(s, 'Second task')
    await s.page.locator('.nd-mission-task').filter(has_text='Second task').click()
    await s.page.get_by_role('textbox', name='Notes', exact=True).fill('Keep this detail after rejection')
    await s.page.get_by_role('checkbox', name='#1 First task').check()
    await s.page.get_by_role('combobox', name='Task status', exact=True).select_option('active')
    await s.page.get_by_role('button', name='Save task', exact=True).press('Enter')
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('Complete prerequisite')
    await expect(s.page.get_by_role('textbox', name='Notes', exact=True)).to_have_value('Keep this detail after rejection')
    await s.page.get_by_role('combobox', name='Task status', exact=True).select_option('blocked')
    await s.page.get_by_role('button', name='Save task', exact=True).press('Enter')
    await expect(s.page.locator('[data-column=blocked]')).to_contain_text('Second task')
    await expect(s.page.locator('[data-task-id="2"]')).to_be_focused()


async def test_reorder_accessible_buttons_and_dirty_guard(missions):
    s = missions
    await create_mission(s)
    await add_task(s, 'First task')
    await add_task(s, 'Second task')
    await s.page.locator('.nd-mission-task').filter(has_text='Second task').click()
    await s.page.get_by_role('button', name='Move earlier', exact=True).press('Enter')
    await expect(s.page.locator('.nd-mission-task').first).to_contain_text('Second task')
    await s.page.locator('.nd-mission-task').filter(has_text='Second task').click()
    await expect(s.page.get_by_role('button', name='Move earlier', exact=True)).to_be_disabled()
    await s.page.get_by_role('textbox', name='Notes', exact=True).fill('Unsaved text')
    await s.page.get_by_role('button', name='Move later', exact=True).click()
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('Save or cancel')
    await expect(s.page.get_by_role('textbox', name='Notes', exact=True)).to_have_value('Unsaved text')


async def test_refresh_preserves_focused_form_and_conflict(missions):
    s = missions
    await create_mission(s)
    await s.page.get_by_role('button', name='Edit mission', exact=True).click()
    goal = s.page.get_by_role('textbox', name='Goal', exact=True)
    await goal.fill('Unsaved goal')
    s.documents[0]['revision'] = 'changed-elsewhere'
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-mission-notice')).to_contain_text('Saved data changed')
    await expect(goal).to_have_value('Unsaved goal')
    await s.page.get_by_role('button', name='Save mission', exact=True).click()
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('Mission changed')
    await expect(goal).to_have_value('Unsaved goal')


async def test_handoff_appends_to_newer_draft_without_dispatch(missions):
    s = missions
    await create_mission(s)
    await s.page.locator('#input').fill('Owner draft')
    s.handoff_delay = .3
    await s.page.get_by_role('button', name='Add continuation to draft', exact=True).click()
    await s.page.locator('#input').fill('Newer owner draft')
    await expect(s.page.locator('#input')).to_have_value('Newer owner draft\n\nContinue mission: Deliver a usable dashboard')
    assert len([a for a, _ in s.calls if a == 'handoff']) == 1


async def test_handoff_refuses_new_revision_and_preserves_draft(missions):
    s = missions
    await create_mission(s)
    s.handoff_delay = .3
    await s.page.locator('#input').fill('Keep me')
    await s.page.get_by_role('button', name='Add continuation to draft', exact=True).click()
    await s.page.wait_for_timeout(80)
    s.documents[0]['revision'] = 'new-revision'
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('mission changed')
    await expect(s.page.locator('#input')).to_have_value('Keep me')


async def test_session_change_discards_late_handoff_and_old_forms(missions):
    s = missions
    await create_mission(s)
    s.handoff_delay = .4
    await s.page.locator('#input').fill('Keep this session draft')
    await s.page.get_by_role('button', name='Add continuation to draft', exact=True).click()
    await s.page.wait_for_timeout(80)
    s.session_id = 'another-session'
    s.workspace = '/synthetic/other-workspace'
    s.documents = []
    await s.page.evaluate("""() => {
      window.DREAM_SESSION = {...window.DREAM_SESSION, session_id:'another-session', workspace:'/synthetic/other-workspace'};
      window.dispatchEvent(new CustomEvent('dream:session'));
    }""")
    await expect(s.page.get_by_text('Start a mission', exact=True)).to_be_visible()
    await s.page.wait_for_timeout(450)
    await expect(s.page.locator('#input')).to_have_value('Keep this session draft')
    await expect(s.page.locator('.nd-mission-heading')).to_have_count(0)


async def test_hiding_view_aborts_handoff_and_keeps_edit_on_return(missions):
    s = missions
    await create_mission(s)
    s.handoff_delay = .3
    await s.page.locator('#input').fill('Unchanged')
    await s.page.get_by_role('button', name='Add continuation to draft', exact=True).click()
    await s.page.locator('#nd-tab-agents').click()
    await s.page.wait_for_timeout(400)
    await expect(s.page.locator('#input')).to_have_value('Unchanged')
    await s.page.locator('#nd-tab-workflows').click()
    await s.page.get_by_role('button', name='Edit mission', exact=True).click()
    await s.page.get_by_role('textbox', name='Goal', exact=True).fill('Local draft')
    await s.page.locator('#nd-tab-agents').click()
    await s.page.locator('#nd-tab-workflows').click()
    await expect(s.page.get_by_role('textbox', name='Goal', exact=True)).to_have_value('Local draft')


async def test_readonly_recovery_and_untrusted_strings(missions):
    s = missions
    await create_mission(s, '<img src=x onerror="window.injected=true">')
    s.recoveries = [dict(run_id='r1', goal='<script>bad</script>', status='interrupted',
                        recorded_status='running', ownership='free', continuation='reconcile',
                        requires_reconciliation=True, summary='Check external effects', requirements=['review'])]
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await s.page.get_by_text('Run recovery records · 1', exact=True).click()
    await s.page.get_by_text('<script>bad</script>', exact=True).click()
    await expect(s.page.locator('.nd-mission-recovery')).to_contain_text('Required')
    assert await s.page.locator('.nd-missions img,.nd-missions script').count() == 0
    assert await s.page.evaluate('window.injected') is None
    assert await s.page.locator('.nd-mission-recovery button').count() == 0


async def test_load_failure_retry_and_unavailable_composer(missions):
    s = missions
    s.failure = 'Storage unavailable. Try again.'
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('Storage unavailable')
    s.failure = ''
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-mission-error')).to_be_hidden()
    await create_mission(s)
    await s.page.locator('#input').evaluate('(n) => n.disabled = true')
    await s.page.get_by_role('button', name='Add continuation to draft', exact=True).click()
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('chat draft is available')
    assert not any(a == 'handoff' for a, _ in s.calls)


@pytest.mark.parametrize('width', [1600, 900, 480])
async def test_responsive_keyboard_and_screenshot(missions, width):
    s = missions
    await s.page.set_viewport_size({'width': width, 'height': 1000})
    await create_mission(s)
    await add_task(s)
    await s.page.locator('.nd-mission-task').press('Enter')
    await expect(s.page.get_by_role('textbox', name='Task title', exact=True)).to_be_focused()
    await s.page.get_by_role('textbox', name='Task title', exact=True).press('Tab')
    await expect(s.page.get_by_role('textbox', name='Owner (planning label)', exact=True)).to_be_focused()
    box = await s.page.locator('.nd-mission-inspector').bounding_box()
    assert box['x'] >= 0 and box['x'] + box['width'] <= width + 1
    assert await s.page.locator('.nd-missions').evaluate('(n) => n.scrollWidth <= n.clientWidth + 1')
    folder = os.environ.get('LUCID_MISSION_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await s.page.screenshot(path=str(Path(folder) / f'missions-{width}.png'))
        await s.page.get_by_role('button', name='Cancel edit', exact=True).click()
        await s.page.locator('.nd-mission-heading').scroll_into_view_if_needed()
        await s.page.screenshot(path=str(Path(folder) / f'missions-board-{width}.png'))


async def test_real_api_sqlite_taskstore_reload_and_continuation(tmp_path, monkeypatch):
    """Exercise shipped UI through real authenticated routes and SQLite, no mocks of mission HTTP."""
    from dream import config
    from dream.missions import MissionService
    from dream.projects import recovery

    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'memory.sqlite')
    monkeypatch.setattr(recovery, 'list_recoveries', lambda workspace: [])
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    prompts = []
    srv = StudioServer(EventBus(), on_prompt=prompts.append,
                       session={'provider': 'OpenAI', 'model': 'fixture',
                                'session_id': 'real-mission-ui', 'workspace': str(workspace)})
    url = await srv.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1600, 'height': 1000})
            page.set_default_timeout(5000)
            failures = []
            page.on('pageerror', lambda e: failures.append(str(e)))
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            await page.locator('#dream-nav-nested').click()
            await page.locator('#nd-tab-workflows').click()
            s = SimpleNamespace(page=page)
            await create_mission(s)
            await add_task(s, 'Build')
            await add_task(s, 'Review')
            await page.locator('.nd-mission-task[data-task-id="2"]').click()
            await page.get_by_role('checkbox', name='#1 Build').check()
            await page.get_by_role('combobox', name='Task status').select_option('active')
            await page.get_by_role('button', name='Save task', exact=True).click()
            await expect(page.locator('.nd-mission-error')).to_contain_text('dependencies')
            await expect(page.get_by_role('textbox', name='Task title')).to_have_value('Review')
            await page.get_by_role('combobox', name='Task status').select_option('blocked')
            await page.get_by_role('button', name='Save task', exact=True).click()
            await expect(page.locator('[data-column=blocked]')).to_contain_text('Review')
            svc = MissionService(workspace, config.DB_PATH)
            saved = svc.detail(svc.list()[0]['id'])
            assert saved['tasks'][1]['depends_on'] == [saved['tasks'][0]['id']]
            assert saved['tasks'][1]['status'] == 'blocked'
            await page.reload()
            await expect(page.locator('#stat')).to_have_text('Ready')
            await page.locator('#dream-nav-nested').click()
            await page.locator('#nd-tab-workflows').click()
            await expect(page.locator('[data-column=blocked]')).to_contain_text('Review')
            await page.locator('#input').fill('Keep my request')
            await page.get_by_role('button', name='Add continuation to draft', exact=True).click()
            await expect(page.locator('#input')).to_have_value(re.compile(r'^Keep my request\n\n.+', re.S))
            assert 'Deliver a usable dashboard' in await page.locator('#input').input_value()
            assert prompts == [] and failures == []
            await browser.close()
    finally:
        await srv.stop()


async def test_hiding_during_save_restores_editor_and_checks_revision(missions):
    s = missions
    await create_mission(s)
    await s.page.get_by_role('button', name='Edit mission', exact=True).click()
    await s.page.get_by_role('textbox', name='Goal', exact=True).fill('Pending edit')
    s.delay = .3
    await s.page.get_by_role('button', name='Save mission', exact=True).click()
    await s.page.locator('#nd-tab-agents').click()
    await s.page.wait_for_timeout(400)
    s.delay = 0
    await s.page.locator('#nd-tab-workflows').click()
    await expect(s.page.get_by_role('textbox', name='Goal', exact=True)).to_be_enabled()
    await expect(s.page.get_by_role('textbox', name='Goal', exact=True)).to_have_value('Pending edit')
    await expect(s.page.get_by_role('button', name='Cancel edit', exact=True)).to_be_enabled()
    await s.page.get_by_role('button', name='Cancel edit', exact=True).click()
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-mission-goal')).to_have_text('Pending edit')


async def test_create_retries_keep_one_request_identity(missions):
    s = missions
    await s.page.get_by_role('button', name='New mission', exact=True).click()
    await s.page.get_by_role('textbox', name='Mission title', exact=True).fill('Retry-safe mission')
    await s.page.get_by_role('textbox', name='Goal', exact=True).fill('Keep one mission')
    s.failure = 'Save acknowledgement unavailable'
    await s.page.get_by_role('button', name='Create mission', exact=True).click()
    await expect(s.page.locator('.nd-mission-error')).to_contain_text('acknowledgement')
    first = [p for a, p in s.calls if a == 'create'][-1]['request_id']
    assert len(first) == 36
    s.failure = ''
    await s.page.get_by_role('button', name='Create mission', exact=True).click()
    await expect(s.page.locator('.nd-mission-heading h2')).to_have_text('Retry-safe mission')
    assert [p for a, p in s.calls if a == 'create'][-1]['request_id'] == first


async def test_polling_preserves_focus_and_stops_when_hidden(missions):
    s = missions
    await create_mission(s)
    await s.page.clock.install()
    await s.page.get_by_role('button', name='Edit mission', exact=True).click()
    goal = s.page.get_by_role('textbox', name='Goal', exact=True)
    await goal.fill('Typing in the editor')
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-mission-notice')).to_contain_text('Your open edit is kept')
    await goal.focus()
    count = len([a for a, _ in s.calls if a == 'list'])
    await s.page.clock.fast_forward(11000)
    await expect(s.page.locator('#nd-workflows')).to_have_attribute('aria-busy', 'false')
    assert len([a for a, _ in s.calls if a == 'list']) > count
    await expect(goal).to_be_focused()
    await expect(goal).to_have_value('Typing in the editor')
    await s.page.locator('#nd-tab-agents').click()
    count = len(s.calls)
    await s.page.clock.fast_forward(60000)
    assert len(s.calls) == count


async def test_failed_project_switch_drops_pending_handoff_then_recovers(missions):
    s = missions
    await create_mission(s)
    s.handoff_delay = .3
    await s.page.locator('#input').fill('Existing draft')
    await s.page.get_by_role('button', name='Add continuation to draft', exact=True).click()
    await s.page.evaluate("""() => {
      window.DREAM_PROJECT_SWITCHING = true;
      document.querySelector('footer').inert = true;
    }""")
    await s.page.wait_for_timeout(400)
    await s.page.evaluate("""() => {
      window.DREAM_PROJECT_SWITCHING = false;
      document.querySelector('footer').inert = false;
    }""")
    await expect(s.page.get_by_role('button', name='Add continuation to draft', exact=True)).to_be_enabled()
    await expect(s.page.locator('#input')).to_have_value('Existing draft')


async def test_drag_reorders_only_within_current_column(missions):
    s = missions
    await create_mission(s)
    await add_task(s, 'First task')
    await add_task(s, 'Second task')
    await s.page.locator('[data-task-id="2"]').drag_to(s.page.locator('[data-task-id="1"]'))
    await expect(s.page.locator('.nd-mission-task').first).to_contain_text('Second task')
    assert s.documents[0]['tasks'][0]['id'] == 2
