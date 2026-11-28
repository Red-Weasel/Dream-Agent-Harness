"""Real authenticated Lucid routes and durable registry; fixture workers never load a model."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright, expect

from dream import config
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.memory.project import project_key
from dream.mission_runs import MissionRunService
from dream.missions import MissionService
from dream.projects import recovery

pytestmark = pytest.mark.asyncio


class FixtureWorker:
    pid = None

    def __init__(self, manifest):
        self.manifest = manifest
        self.commands = []
        self.queue = asyncio.Queue()
        self.sequence = 0

    async def emit(self, kind, **data):
        self.sequence += 1
        await self.queue.put(dict(kind=kind, run_id=self.manifest['run_id'],
                                  seq=self.sequence, data=data))

    async def events(self):
        while (frame := await self.queue.get()) is not None:
            yield frame

    async def send(self, action, data, run_id):
        assert run_id == self.manifest['run_id']
        self.commands.append((action, data))

    async def close(self):
        await self.queue.put(None)


@pytest.fixture
async def execution(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'memory.sqlite')
    monkeypatch.setattr(recovery, 'list_recoveries', lambda workspace: [])
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / 'result.txt').write_text('original\n')
    svc = MissionService(workspace)
    mission = svc.mutate('create', {'title': 'Reviewed feature', 'goal': 'Deliver a checked result'})
    mission = svc.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                    'title': 'Write output', 'deliverable': 'result.txt'})
    state = SimpleNamespace(workspace=workspace, mission=mission, workers=[], requests=[], errors=[], prompts=[])

    def factory(manifest):
        worker = FixtureWorker(json.loads(manifest.read_text()))
        state.workers.append(worker)
        return worker

    state.service = MissionRunService(tmp_path / 'runs', factory)
    server = StudioServer(EventBus(), on_prompt=state.prompts.append,
                          session={'provider': 'codex', 'model': 'fixture-model', 'profile': 'frontier',
                                   'reasoning_effort': 'medium', 'session_id': 'run-ui', 'workspace': str(workspace)})
    server._mission_runs = state.service
    state.server = server
    url = await server.start()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--disable-gpu'])
            state.page = page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
            page.set_default_timeout(7000)
            page.on('pageerror', lambda exc: state.errors.append(str(exc)))
            page.on('request', lambda req: state.requests.append(req) if '/api/missions/run_' in req.url else None)
            await page.route('**/api/model-catalog*', model_list)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            await page.locator('#dream-nav-nested').click()
            await page.locator('#nd-tab-workflows').click()
            await expect(page.locator('.nd-mission-heading')).to_contain_text('Reviewed feature')
            yield state
            assert state.errors == []
            assert state.prompts == []
            await browser.close()
    finally:
        await server.stop()


async def model_list(route):
    """The provider's model list, as the page asks for it: a mission's models are chosen from it (DREAM-439)."""
    from urllib.parse import parse_qs, urlparse
    query = parse_qs(urlparse(route.request.url).query, keep_blank_values=True)
    asked = (route.request.post_data_json if route.request.method == 'POST'
             else {key: value[0] for key, value in query.items()})
    await route.fulfill(json={'ok': True, 'result': {
        'provider': asked.get('provider'), 'transport': asked.get('transport'), 'state': 'ready',
        'models': [{'id': name, 'label': name, 'efforts': ['low', 'medium', 'high'], 'catalog_source': 'fixture_provider',
                    'availability_checked': True} for name in ('fixture-model', 'fixture-gemini')]}})


async def sent(worker, name):
    """The worker's last command, once it is the one a click just asked for (the request is asynchronous)."""
    for _ in range(250):
        if worker.commands and worker.commands[-1][0] == name:
            return worker.commands[-1]
        await asyncio.sleep(0.02)
    raise AssertionError((name, worker.commands))


async def prepare(s):
    page = s.page
    await page.get_by_role('button', name='Review launch', exact=True).click()
    await page.get_by_role('combobox', name='Mission provider').select_option('codex')
    await page.get_by_role('combobox', name='Mission model').select_option('fixture-model')
    await page.get_by_role('combobox', name='Mission profile').select_option('frontier')
    await page.get_by_role('combobox', name='Reasoning effort').select_option('medium')
    task = page.get_by_role('group', name=f"#{s.mission['tasks'][0]['id']} Write output", exact=True)
    await task.get_by_role('textbox', name='Allowed file paths — one per line').fill('result.txt')
    await task.get_by_role('button', name='Add file check').click()
    await task.get_by_role('textbox', name='File path', exact=True).fill('result.txt')
    await task.get_by_role('combobox', name='Check', exact=True).select_option('text')
    await task.get_by_role('textbox', name='Expected value').fill('complete\n')
    await task.get_by_role('button', name='Add test command').click()
    await task.get_by_role('textbox', name='Program', exact=True).fill('python')
    await task.get_by_role('textbox', name='Arguments — one per line').fill('-m\nunittest')


async def launch(s):
    await prepare(s)
    await s.page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
    await expect(s.page.get_by_role('form', name='Confirm mission launch')).to_be_visible()
    assert not s.workers
    await s.page.get_by_role('checkbox', name='I reviewed the model, limits, file checks and command arguments.').check()
    await s.page.get_by_role('button', name='Start mission', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_be_visible()
    assert len(s.workers) == 1
    worker = s.workers[0]
    await worker.emit('ready', workspace=worker.manifest['execution_workspace'],
                      project=project_key(worker.manifest['execution_workspace']), session_id='isolated-ui')
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_have_text('running')
    return worker


async def test_review_then_start_real_registry_and_permission_pause(execution):
    s = execution
    worker = await launch(s)
    manifest = worker.manifest
    assert manifest['options']['mode'] == 'accept-edits'
    assert manifest['plan']['tasks'][0]['commands'] == [{'argv': ['python', '-m', 'unittest'], 'timeout': 120}]
    assert manifest['plan']['tasks'][0]['acceptance'] == [{'path': 'result.txt', 'text': 'complete\n'}]
    assert manifest['execution_workspace'] != str(s.workspace)
    assert (s.workspace / 'result.txt').read_text() == 'original\n'
    # Every production execution request was authenticated and fenced.
    for req in s.requests:
        assert req.headers.get('x-dream-token')
        if req.method == 'POST':
            assert req.post_data_json['workspace'] == str(s.workspace)
            assert req.post_data_json['session_id'] == 'run-ui'
            assert req.post_data_json['mission_id'] == s.mission['id']
            assert req.post_data_json['request_id']
    folder = os.environ.get('LUCID_RUN_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await s.page.locator('.nd-mission-runs').scroll_into_view_if_needed()
        await s.page.screenshot(path=str(Path(folder) / 'run-active-1440.png'))
    await worker.emit('permission', permission_id='shell-1', description='Run reviewed test', argv=['python', '-m', 'unittest'])
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await s.page.get_by_role('button', name='Review permission', exact=True).click()
    await expect(s.page.get_by_role('form', name='Review mission permission')).to_contain_text('shell-1')
    await s.page.get_by_role('button', name='Deny', exact=True).click()
    assert (await sent(worker, 'permission'))[1]['allowed'] is False
    await s.page.get_by_role('button', name='Pause mission', exact=True).click()
    await sent(worker, 'pause')
    await worker.emit('paused')
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_have_text('paused')
    await s.page.get_by_role('button', name='Review recovery', exact=True).click()
    await s.page.get_by_role('textbox', name='Recovery notes', exact=True).fill('Checked recorded test request; no effects.')
    await s.page.get_by_role('checkbox', name='I reviewed the recorded actions and their possible effects.').check()
    await s.page.get_by_role('button', name='Resume mission', exact=True).click()
    await sent(worker, 'resume')


async def test_stale_snapshot_refuses_start_and_preserves_launch_settings(execution):
    s = execution
    await prepare(s)
    await s.page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
    await expect(s.page.get_by_role('form', name='Confirm mission launch')).to_be_visible()
    (s.workspace / 'result.txt').write_text('new owner work\n')
    await s.page.get_by_role('checkbox', name='I reviewed the model, limits, file checks and command arguments.').check()
    await s.page.get_by_role('button', name='Start mission', exact=True).click()
    await expect(s.page.locator('.nd-mission-error').first).to_be_visible()
    assert not s.workers
    await s.page.get_by_role('button', name='Back to launch settings').click()
    await expect(s.page.get_by_role('textbox', name='Expected value')).to_have_value('complete\n')
    await expect(s.page.get_by_role('textbox', name='Arguments — one per line')).to_have_value('-m\nunittest')
    assert (s.workspace / 'result.txt').read_text() == 'new owner work\n'


@pytest.mark.parametrize('width', [1440, 900, 480])
async def test_keyboard_responsive_drafts_and_screenshot(execution, width):
    s = execution
    await s.page.set_viewport_size({'width': width, 'height': 1000})
    await prepare(s)
    model = s.page.get_by_role('combobox', name='Mission model')
    await model.focus()
    await model.press('Tab')
    await expect(s.page.get_by_role('combobox', name='Mission profile')).to_be_focused()
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.get_by_role('textbox', name='Expected value')).to_have_value('complete\n')
    box = await s.page.locator('.nd-mission-inspector').bounding_box()
    assert box['x'] >= 0 and box['x'] + box['width'] <= width + 1
    assert await s.page.locator('.nd-missions').evaluate('(n) => n.scrollWidth <= n.clientWidth + 1')
    folder = os.environ.get('LUCID_RUN_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await s.page.locator('.nd-mission-inspector').scroll_into_view_if_needed()
        await s.page.screenshot(path=str(Path(folder) / f'run-launch-{width}.png'))
    assert not s.workers


async def test_review_diff_does_not_integrate_unchecked_work(execution):
    s = execution
    worker = await launch(s)
    copy = Path(worker.manifest['execution_workspace']) / 'result.txt'
    copy.write_text('changed but unchecked\n')
    await worker.emit('result', status='failed', accepted=False, reason='Checks failed')
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_have_text('failed')
    await s.page.get_by_role('button', name='Review changes', exact=True).click()
    form = s.page.get_by_role('form', name='Review isolated changes')
    await expect(form).to_contain_text('-original')
    await expect(form).to_contain_text('+changed but unchecked')
    await expect(form.get_by_role('button', name='Integrate reviewed changes')).to_be_disabled()
    assert (s.workspace / 'result.txt').read_text() == 'original\n'


async def test_workspace_switch_keeps_launch_draft_without_late_preview(execution):
    s = execution
    await prepare(s)
    original = await s.page.evaluate('({...window.DREAM_SESSION})')
    await s.page.evaluate("""() => {
      window.DREAM_SESSION = {...window.DREAM_SESSION, workspace: '/different-project', session_id: 'different'};
      window.dispatchEvent(new Event('dream:session'));
    }""")
    await expect(s.page.get_by_role('form', name='Review mission launch')).to_have_count(0)
    await s.page.evaluate("""session => {
      window.DREAM_SESSION = session;
      window.dispatchEvent(new Event('dream:session'));
    }""", original)
    await expect(s.page.get_by_role('button', name='Review launch', exact=True)).to_be_enabled()
    await s.page.get_by_role('button', name='Review launch', exact=True).click()
    await expect(s.page.get_by_role('textbox', name='Expected value')).to_have_value('complete\n')
    await expect(s.page.get_by_role('textbox', name='Allowed file paths — one per line')).to_have_value('result.txt')
    assert not s.workers


async def test_run_listing_filters_missions_and_stop_stays_separate(execution):
    s = execution
    worker = await launch(s)
    await s.page.get_by_role('button', name='Stop mission', exact=True).click()
    await sent(worker, 'stop')
    await worker.emit('result', status='stopped', accepted=False)
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_have_text('stopped')
    # Another mission in the same repository must not adopt this run.
    svc = MissionService(s.workspace)
    other = svc.mutate('create', {'title': 'Other mission', 'goal': 'Separate work'})
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await s.page.locator('#nd-mission-picker').select_option(other['id'])
    await expect(s.page.get_by_role('region', name='Mission execution')).to_contain_text('No runs for this mission.')
    assert len(s.workers) == 1


async def test_unowned_run_has_actionable_leave_unfinished(execution):
    s = execution
    await launch(s)
    root = s.service.root
    await s.service.close()

    def forbidden(_):
        raise AssertionError('Recovery must not automatically launch a worker')

    s.service = s.server._mission_runs = MissionRunService(root, forbidden)
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_have_text('needs attention')
    await s.page.get_by_role('button', name='Review recovery', exact=True).click()
    await expect(s.page.get_by_role('button', name='Resume mission', exact=True)).to_be_disabled()
    await s.page.get_by_role('button', name='Leave unfinished', exact=True).click()
    await expect(s.page.locator('.nd-mission-error').first).to_contain_text('Add recovery notes')
    await s.page.get_by_role('textbox', name='Recovery notes', exact=True).fill('Inspected the original instance; preserve the unfinished copy.')
    await s.page.get_by_role('checkbox', name='I understand that an unconfirmed process may still be running.').check()
    await s.page.get_by_role('button', name='Leave unfinished', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_have_text('unfinished')
    await expect(s.page.locator('.nd-mission-notice')).to_contain_text('No unconfirmed process was stopped.')
    assert len(s.workers) == 1
    assert (s.workspace / 'result.txt').read_text() == 'original\n'


@pytest.mark.parametrize('width', [1440, 480])
async def test_swarm_settings_limits_membership_and_retained_drafts(execution, width):
    s = execution
    await s.page.set_viewport_size({'width': width, 'height': 1000})
    await prepare(s)
    style = s.page.get_by_role('combobox', name='Execution style')
    await expect(style).to_have_value('sequence')
    await expect(s.page.get_by_role('spinbutton', name='Maximum simultaneous workers')).to_have_count(0)
    await style.select_option('swarm')
    await expect(s.page.get_by_role('spinbutton', name='Maximum simultaneous workers')).to_have_value('2')
    await expect(s.page.get_by_role('spinbutton', name='Maximum workers per provider')).to_have_value('2')
    await s.page.get_by_text('Worker override — optional', exact=True).click()
    await s.page.get_by_role('combobox', name='Task worker provider').select_option('gemini')
    await s.page.get_by_role('combobox', name='Task worker model').select_option('fixture-gemini')
    await s.page.get_by_role('button', name='Add team captain', exact=True).click()
    captain = s.page.get_by_role('group', name='Team captain', exact=True).first
    await captain.get_by_role('textbox', name='Captain ID', exact=True).fill('review-team')
    await captain.get_by_role('checkbox', name='#1 Write output', exact=True).check()
    await s.page.get_by_role('button', name='Add team captain', exact=True).click()
    other = s.page.get_by_role('group', name='Team captain', exact=True).nth(1)
    await other.get_by_role('textbox', name='Captain ID', exact=True).fill('second-team')
    await expect(other.get_by_role('checkbox', name='#1 Write output', exact=True)).to_be_disabled()
    await other.get_by_role('button', name='Remove captain', exact=True).click()
    await style.select_option('sequence')
    await expect(s.page.get_by_role('textbox', name='Captain ID')).to_have_count(0)
    await style.select_option('swarm')
    await expect(s.page.get_by_role('combobox', name='Task worker model')).to_have_value('fixture-gemini')
    await expect(s.page.get_by_role('textbox', name='Captain ID')).to_have_value('review-team')
    await expect(s.page.get_by_text('These selections need at least 6 dispatches:', exact=False)).to_be_visible()
    for _ in range(3):
        await s.page.get_by_role('button', name='Add team captain', exact=True).click()
    await expect(s.page.get_by_role('button', name='Add team captain', exact=True)).to_be_disabled()
    for index in [3, 2, 1]:
        await s.page.get_by_role('group', name='Team captain', exact=True).nth(index).get_by_role('button', name='Remove captain', exact=True).click()
    await expect(s.page.get_by_role('button', name='Add team captain', exact=True)).to_be_enabled()
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.get_by_role('textbox', name='Captain ID')).to_have_value('review-team')
    assert await s.page.locator('.nd-missions').evaluate('(n) => n.scrollWidth <= n.clientWidth + 1')
    folder = os.environ.get('LUCID_RUN_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await style.scroll_into_view_if_needed()
        await s.page.screenshot(path=str(Path(folder) / f'swarm-settings-{width}.png'))
    assert not s.workers


async def prepare_swarm(s):
    svc = MissionService(s.workspace)
    first = s.mission['tasks'][0]['id']
    s.mission = svc.mutate('task_add', {'mission_id': s.mission['id'], 'expected_revision': s.mission['revision'],
                                       'title': 'Review output', 'depends_on': [first]})
    second = s.mission['tasks'][1]['id']
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await prepare(s)
    await s.page.get_by_role('combobox', name='Execution style').select_option('swarm')
    group = s.page.get_by_role('group', name=f'#{second} Review output', exact=True)
    await group.get_by_role('textbox', name='Allowed file paths — one per line').fill('review.txt')
    await group.get_by_role('button', name='Add file check').click()
    await group.get_by_role('textbox', name='File path', exact=True).fill('review.txt')
    await group.get_by_text('Worker override — optional', exact=True).click()
    await group.get_by_role('combobox', name='Task worker provider').select_option('gemini')
    await group.get_by_role('combobox', name='Task worker model').select_option('fixture-gemini')
    await s.page.get_by_role('button', name='Add team captain', exact=True).click()
    captain = s.page.get_by_role('group', name='Team captain', exact=True)
    await captain.get_by_role('textbox', name='Captain ID', exact=True).fill('quality')
    await captain.get_by_role('checkbox', name=f'#{second} Review output', exact=True).check()
    return first, second


async def test_swarm_preview_budget_refusal_preserves_worker_overrides(execution):
    s = execution
    await prepare_swarm(s)
    await s.page.get_by_role('spinbutton', name='Maximum dispatches', exact=True).fill('9')
    await s.page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
    await expect(s.page.locator('.nd-mission-error').first).to_be_visible()
    await expect(s.page.get_by_role('combobox', name='Task worker model')).to_have_value('fixture-gemini')
    await expect(s.page.get_by_role('textbox', name='Captain ID')).to_have_value('quality')
    assert not s.workers
    await s.page.get_by_role('spinbutton', name='Maximum dispatches', exact=True).fill('64')
    await s.page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
    confirm = s.page.get_by_role('form', name='Confirm mission launch')
    await expect(confirm).to_be_visible()
    await expect(confirm).to_contain_text('fixture-gemini')
    await expect(confirm).to_contain_text('quality')
    assert not s.workers


@pytest.mark.parametrize('width', [1440, 480])
async def test_swarm_observed_assignments_parent_controls_and_screenshot(execution, width):
    from dream.mission_swarm_store import SwarmStore

    s = execution
    first, second = await prepare_swarm(s)
    await s.page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
    await s.page.get_by_role('checkbox', name='I reviewed the model, limits, file checks and command arguments.').check()
    await s.page.get_by_role('button', name='Start mission', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_be_visible()
    assert len(s.workers) == 1
    worker = s.workers[0]
    assert worker.manifest['options']['strategy'] == 'swarm'
    assert worker.manifest['options']['concurrency'] == 2
    assert worker.manifest['options']['per_provider_limit'] == 2
    assert worker.manifest['plan']['tasks'][1]['worker']['provider'] == 'gemini'
    await worker.emit('ready', workspace=worker.manifest['execution_workspace'],
                      project=project_key(worker.manifest['execution_workspace']), session_id='coordinator-ui')
    store = SwarmStore(worker.manifest['state_dir'])
    store.create(worker.manifest)
    claim = store.reserve_task(first)
    assert claim and store.reserve_task(second) is None
    store.grant_dispatch(claim['claim_token'], 'worker', 'fixture-first-dispatch')
    observed = store.snapshot()
    # A fixture worker reports an advisory assessment; this grants no checked
    # task or mission completion. Durable task claims above are real.
    observed['captains'] = [{'id': 'quality', 'status': 'running', 'task_ids': [second],
                             'provider': 'codex', 'model': 'fixture-model',
                             'assessment': 'Fixture advisory assessment; final checks remain required.'}]
    await worker.emit('coordination', **observed)
    await s.page.get_by_role('button', name='Refresh', exact=True).click()
    await expect(s.page.locator(f'.nd-assignment[data-task-id="{first}"]')).to_contain_text(claim['claim_token'])
    await expect(s.page.locator(f'.nd-mission-task[data-task-id="{first}"]')).to_contain_text('Execution: running')
    await expect(s.page.locator(f'.nd-assignment[data-task-id="{second}"]')).to_contain_text(f'Waiting for: #{first} Write output')
    # Execution progress must not rewrite the saved planning statuses.
    saved = MissionService(s.workspace).detail(s.mission['id'])
    assert all(task['column'] == 'open' for task in saved['tasks'])
    await s.page.set_viewport_size({'width': width, 'height': 1000})
    await s.page.get_by_text('Captain quality · running', exact=True).click()
    await expect(s.page.locator('.nd-captain-assessment')).to_contain_text('Read-only advisory assessment')
    assert await s.page.locator('.nd-missions').evaluate('(n) => n.scrollWidth <= n.clientWidth + 1')
    folder = os.environ.get('LUCID_RUN_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await s.page.get_by_role('region', name='Task execution assignments').scroll_into_view_if_needed()
        await s.page.screenshot(path=str(Path(folder) / f'swarm-assignments-{width}.png'))
    await s.page.get_by_role('button', name='Pause mission', exact=True).click()
    await sent(worker, 'pause')
    assert len(s.workers) == 1


async def test_swarm_provider_limit_tracks_total_until_owner_overrides(execution):
    s = execution
    await prepare_swarm(s)
    total = s.page.get_by_label('Maximum simultaneous workers', exact=True)
    provider = s.page.get_by_label('Maximum workers per provider', exact=True)
    await total.fill('5')
    await expect(provider).to_have_value('5')
    await provider.fill('1')
    await total.fill('6')
    await expect(provider).to_have_value('1')
    await s.page.get_by_role('form', name='Review mission launch').get_by_role('button', name='Review launch', exact=True).click()
    await s.page.get_by_role('checkbox', name='I reviewed the model, limits, file checks and command arguments.').check()
    await s.page.get_by_role('button', name='Start mission', exact=True).click()
    await expect(s.page.locator('.nd-run-status')).to_be_visible()
    assert s.workers[0].manifest['options']['concurrency'] == 6
    assert s.workers[0].manifest['options']['per_provider_limit'] == 1
