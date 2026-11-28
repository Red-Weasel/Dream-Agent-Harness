"""Authenticated evaluations UI journeys with a private deterministic service.

These exercise browser/request boundaries, not provider quality or model training.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright, expect

from dream import config
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.missions import MissionError
from dream.projects import recovery

pytestmark = pytest.mark.asyncio


def run_record(run_id='eval-current', status='running'):
    return dict(id=run_id, suite_id='software-core', suite_version='1', kind='software_check',
                status=status, created_at='2026-10-23T12:00:00Z',
                counts=dict(total=2, completed=1, passed=1, failed=0), elapsed_seconds=2.5,
                usage=dict(input_tokens=None, output_tokens=None, cost=None),
                cases=[dict(id='read', title='Read a known file', status='passed',
                            checks=[dict(name='Contents match', passed=True)],
                            artifacts=[dict(path='result.txt', sha256='fixture-digest')]),
                       dict(id='verify', title='Verify the result', status='running', checks=[], artifacts=[])],
                events=[dict(seq=1, at='12:00:01', kind='tool', tool='read_file',
                             case_id='read', message='Fixture file read and checked')],
                capabilities=dict(pause=status == 'running', resume=status == 'paused',
                                  stop=status in ('running', 'paused')))


class FixtureEvaluations:
    def __init__(self):
        self.calls = []
        self.runs = []
        self.fail_preview = False
        self.fail_reads = False
        self.hold_control = None
        self.preview_suite = None
        self.preview_payload = None

    async def close(self):
        pass

    async def dispatch(self, action, payload, **scope):
        self.calls.append((action, deepcopy(payload), scope['workspace'], scope['session_id']))
        scope['guard']()
        if self.fail_reads and action == 'runs':
            raise MissionError('Storage temporarily unavailable. Refresh to retry.')
        if action == 'catalog':
            return dict(suites=[
                dict(id='software-core', title='Harness software checks', kind='software_check',
                     description='Checks tools using private fixtures.', available=True, cases=[]),
                dict(id='agent-core', title='Agent tool evaluation', kind='agent_evaluation',
                     description='Checks a selected agent.', available=True, cases=[]),
                dict(id='tool-action-comparison-v1', title='Auto versus Required actions', kind='action_comparison',
                     description='Matched fixture tasks.', available=True, cases=[]),
                dict(id='training-log', title='Watch a training metrics log', kind='training',
                     description='Read an existing metrics file.', available=True, cases=[]),
                dict(id='optimization', title='Optimization', kind='optimization',
                     available=False, reason='No optimization adapter is connected.', cases=[]),
            ], capabilities=dict(training=False, optimization=False))
        if action == 'runs':
            return dict(runs=deepcopy(self.runs))
        if action == 'status':
            return dict(run=deepcopy(next(r for r in self.runs if r['id'] == payload['run_id'])))
        if action == 'preview':
            self.preview_suite = payload['suite_id']
            self.preview_payload = deepcopy(payload)
            if self.fail_preview:
                raise MissionError('The selected model is unavailable. Your settings are kept.')
            return dict(preview_id='preview-private', plan_sha256='fixture-plan',
                        plan=dict(suite_id=payload['suite_id'],
                                  kind='action_comparison' if payload['suite_id'] == 'tool-action-comparison-v1' else 'software_check' if payload['suite_id'] == 'software-core' else 'training' if payload['suite_id'] == 'training-log' else 'agent_evaluation',
                                  source=payload.get('source'), selection=payload.get('selection'), limits=payload.get('limits'), experiment=payload.get('experiment'),
                                  cases=['read', 'verify']))
        if action == 'start':
            record = run_record()
            if self.preview_suite == 'tool-action-comparison-v1':
                record.update(kind='action_comparison', suite_id=self.preview_suite,
                              selection=self.preview_payload['selection'],
                              experiment=self.preview_payload['experiment'],
                              limits=self.preview_payload['limits'],
                              comparison=dict(arms={}))
            if self.preview_suite == 'training-log':
                record.update(kind='training', suite_id='training-log', control_scope='monitor',
                              training=dict(points=[dict(step=1, loss=0.8), dict(step=2, reward=0.3)],
                                            source=dict(path='metrics.jsonl', total_points=2)))
            self.runs.insert(0, record)
            return dict(run=deepcopy(record))
        if action == 'control':
            if self.hold_control:
                await self.hold_control.wait()
            record = next(r for r in self.runs if r['id'] == payload['run_id'])
            status = dict(pause='paused', resume='running', stop='stopped')[payload['action']]
            record['status'] = status
            record['capabilities'] = run_record(record['id'], status)['capabilities']
            return dict(run=deepcopy(record))
        if action == 'compare':
            return dict(comparison=dict(compatible=True, case_results=[dict(id='read', baseline='passed', candidate='passed')],
                                        deltas=dict(passed=0, input_tokens=None, cost=None)))
        raise AssertionError(action)


MODELS = (
    'fixture-model', 'my-selected-model', 'local-fixture', 'draft-model',
    'new-session-model', 'reviewed-action-model', 'another-model',
)


async def model_list(route):
    """The provider's model list, as the page asks for it: the evaluation's model is chosen from it (DREAM-439)."""
    from urllib.parse import parse_qs, urlparse
    query = parse_qs(urlparse(route.request.url).query, keep_blank_values=True)
    asked = (route.request.post_data_json if route.request.method == 'POST'
             else {key: value[0] for key, value in query.items()})
    models = (*MODELS, 'synthetic-fixture') if asked.get('provider') == 'machx' else MODELS
    await route.fulfill(json={'ok': True, 'result': {
        'provider': asked.get('provider'), 'transport': asked.get('transport'), 'state': 'ready',
        'models': [{'id': name, 'label': name, 'efforts': ['low', 'medium', 'high'], 'catalog_source': 'fixture_provider',
                    'availability_checked': True} for name in models]}})


@pytest.fixture
async def evaluations(tmp_path, monkeypatch, request):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'memory.sqlite')
    monkeypatch.setattr(recovery, 'list_recoveries', lambda workspace: [])
    workspace = tmp_path / 'project'
    workspace.mkdir()
    if getattr(request, 'param', None) == 'real':
        from dream.evaluations import EvaluationsService
        service = EvaluationsService(tmp_path / 'evaluations')
    else:
        service = FixtureEvaluations()
    state = SimpleNamespace(service=service, errors=[], requests=[], prompts=[], workspace=workspace)
    server = StudioServer(EventBus(), on_prompt=state.prompts.append,
                          session=dict(provider='codex', model='fixture-model', profile='frontier',
                                       reasoning_effort='medium', session_id='eval-ui', workspace=str(workspace)))
    server._evaluations = service
    state.server = server
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
            state.page = page
            page.set_default_timeout(7000)
            page.on('pageerror', lambda error: state.errors.append(str(error)))
            page.on('request', lambda request: state.requests.append(request) if '/api/evaluations/' in request.url else None)
            await page.route('**/api/model-catalog*', model_list)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            await page.locator('#dream-nav-nested').click()
            await page.locator('#nd-tab-evaluations').click()
            await expect(page.get_by_role('button', name='Preview evaluation', exact=True)).to_be_enabled()
            yield state
            assert state.errors == []
            assert state.prompts == []
            await browser.close()
    finally:
        await server.stop()


async def launch(state):
    await state.page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(state.page.get_by_role('button', name='Start evaluation', exact=True)).to_be_visible()
    assert not state.service.runs
    await state.page.get_by_role('button', name='Start evaluation', exact=True).click()
    await expect(state.page.locator('#nd-eval-run-status')).to_contain_text('running')


async def test_review_start_live_evidence_and_scoped_controls(evaluations):
    state = evaluations
    assert all(c[0] in ('catalog', 'runs') for c in state.service.calls)
    await launch(state)
    page = state.page
    await expect(page.locator('.nd-eval-facts')).to_contain_text('Not reported')
    await page.get_by_text('Read a known file', exact=False).click()
    await expect(page.locator('.nd-eval-evidence').first).to_contain_text('fixture-digest')
    await page.get_by_text('Live trace', exact=True).click()
    await expect(page.locator('.nd-eval-trace')).to_contain_text('read_file')
    await page.get_by_role('button', name='Pause evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('paused')
    await page.get_by_role('button', name='Resume evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('running')
    await page.get_by_role('button', name='Stop evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('stopped')
    for request in state.requests:
        assert request.headers['x-dream-token']
        if request.method == 'POST':
            assert request.post_data_json['workspace'] == str(state.workspace)
            assert request.post_data_json['session_id'] == 'eval-ui'
            assert request.post_data_json['request_id']
    assert {call[1]['run_id'] for call in state.service.calls if call[0] == 'control'} == {'eval-current'}


async def test_model_preview_failure_preserves_draft_and_poll_preserves_focus(evaluations):
    state = evaluations
    page = state.page
    await page.get_by_label('Evaluation suite', exact=True).select_option('agent-core')
    model = page.get_by_role('combobox', name='Model', exact=True)
    await model.select_option('my-selected-model')
    await model.focus()
    await page.wait_for_timeout(2800)
    await expect(model).to_be_focused()
    await expect(model).to_have_value('my-selected-model')
    state.service.fail_preview = True
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.locator('.nd-eval-error')).to_contain_text('unavailable')
    await expect(model).to_have_value('my-selected-model')
    assert not state.service.runs
    state.service.fail_preview = False
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('button', name='Start evaluation', exact=True)).to_be_visible()
    payload = [c[1] for c in state.service.calls if c[0] == 'preview'][-1]
    assert payload['selection']['model'] == 'my-selected-model'
    assert payload['limits'] == {'max_dispatches_per_case': 8, 'max_wall_seconds_per_case': 180}
    await model.select_option('another-model')
    await expect(page.get_by_role('button', name='Start evaluation', exact=True)).to_be_hidden()


async def test_read_failure_keeps_evidence_and_refresh_recovers(evaluations):
    state = evaluations
    await launch(state)
    state.service.fail_reads = True
    await state.page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await expect(state.page.locator('.nd-eval-error')).to_contain_text('Storage temporarily unavailable')
    await expect(state.page.locator('#nd-eval-run-status')).to_contain_text('running')
    state.service.fail_reads = False
    await state.page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await expect(state.page.locator('.nd-eval-error')).to_be_hidden()


async def test_selected_run_baseline_and_pending_control(evaluations):
    state = evaluations
    state.service.runs = [run_record('candidate'), run_record('baseline', 'completed')]
    await state.page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await state.page.get_by_label('Baseline run', exact=True).select_option('baseline')
    await state.page.get_by_role('button', name='Compare runs', exact=True).click()
    await expect(state.page.locator('.nd-eval-compare')).to_contain_text('Comparable suite')
    assert [c[1] for c in state.service.calls if c[0] == 'compare'] == [dict(baseline_id='baseline', candidate_id='candidate')]
    state.service.hold_control = asyncio.Event()
    await state.page.get_by_role('button', name='Pause evaluation', exact=True).click()
    await expect(state.page.get_by_role('button', name='Pause evaluation', exact=True)).to_be_disabled()
    await expect(state.page.get_by_label('Saved runs', exact=True)).to_be_disabled()
    await expect(state.page.locator('#nd-eval-run-status')).to_contain_text('running')
    state.service.hold_control.set()
    await expect(state.page.locator('#nd-eval-run-status')).to_contain_text('paused')
    assert state.service.runs[1]['status'] == 'completed'


async def test_scope_change_clears_review_and_keyboard_tabs(evaluations):
    state = evaluations
    page = state.page
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('button', name='Start evaluation', exact=True)).to_be_visible()
    await page.evaluate("window.DREAM_SESSION = {...window.DREAM_SESSION, session_id:'another-session'}; window.dispatchEvent(new Event('dream:session'))")
    await expect(page.get_by_role('button', name='Start evaluation', exact=True)).to_be_hidden()
    assert not state.service.runs
    await page.locator('#nd-tab-evaluations').focus()
    await page.keyboard.press('Home')
    await expect(page.locator('#nd-tab-agents')).to_be_focused()
    await page.keyboard.press('End')                                # DREAM-747: Train is the last tab now
    await expect(page.locator('#nd-tab-train')).to_be_focused()
    await page.keyboard.press('ArrowLeft')
    await expect(page.locator('#nd-tab-evaluations')).to_be_focused()
    await expect(page.locator('#nd-evaluations')).to_be_visible()


@pytest.mark.parametrize('width', [480, 1440])
async def test_responsive_controls_and_unavailable_optimization(evaluations, width):
    state = evaluations
    page = state.page
    await page.set_viewport_size({'width': width, 'height': 1000})
    await launch(state)
    await page.get_by_text('New evaluation', exact=True).click()
    await page.get_by_label('Evaluation suite', exact=True).select_option('optimization')
    await expect(page.get_by_role('button', name='Preview evaluation', exact=True)).to_be_disabled()
    await expect(page.locator('#nd-evaluations')).to_contain_text('No optimization adapter')
    await page.get_by_label('Evaluation suite', exact=True).select_option('software-core')
    await page.get_by_text('New evaluation', exact=True).click()
    await page.locator('#nd-evaluations').scroll_into_view_if_needed()
    assert await page.locator('#nd-evaluations').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    folder = os.environ.get('EVALUATION_UI_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(Path(folder) / f'evaluations-{width}.png'))


async def test_training_monitor_uses_reported_values_and_monitor_controls(evaluations):
    state = evaluations
    page = state.page
    await page.get_by_label('Evaluation suite', exact=True).select_option('training-log')
    await page.get_by_label('Training metrics file (relative to workspace)', exact=True).fill('metrics.jsonl')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_contain_text('does not control the training process')
    payload = [c[1] for c in state.service.calls if c[0] == 'preview'][-1]
    assert payload['source'] == {'path': 'metrics.jsonl'}
    assert 'selection' not in payload
    await page.get_by_role('button', name='Start evaluation', exact=True).click()
    await expect(page.locator('.nd-eval-training')).to_contain_text('0.8')
    await expect(page.locator('.nd-eval-training')).to_contain_text('Not reported')
    await expect(page.get_by_role('img', name='Reported loss by training step', exact=True)).to_have_count(1)
    await expect(page.get_by_role('img', name='Reported reward by training step', exact=True)).to_have_count(1)
    await expect(page.get_by_role('button', name='Pause monitor', exact=True)).to_be_enabled()
    state.service.runs[0]['training']['points'].append(dict(step=3, loss=0.6, reward=0.5))
    await page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await expect(page.locator('.nd-eval-training tbody tr')).to_have_count(3)
    await expect(page.locator('.nd-eval-plots')).to_contain_text('Latest: 0.6 at step 3')
    state.service.runs[0]['training']['points'] = [dict(step=1, reward=-0.5), dict(step=2, reward=-0.25)]
    await page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    reward_plot = page.get_by_role('img', name='Reported reward by training step', exact=True)
    await expect(reward_plot.locator('text').first).to_have_text('0')
    await page.get_by_role('button', name='Stop monitor', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('stopped')


async def test_saved_run_identity_uses_captured_agent_settings_not_launch_draft(evaluations):
    state = evaluations
    await launch(state)
    state.service.runs[0].update(kind='agent_evaluation', suite_id='agent-core',
        selection=dict(provider='codex', model='captured-agent', profile='frontier', reasoning_effort='high'),
        runtime_profile=dict(assumed_context=1000000, output_tokens=8192),
        limits=dict(max_dispatches_per_case=8, max_wall_seconds_per_case=180))
    await state.page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await expect(state.page.locator('.nd-eval-run-identity')).to_contain_text('captured-agent')
    await state.page.get_by_text('Captured run settings', exact=True).click()
    await expect(state.page.locator('.nd-eval-settings-facts')).to_contain_text('1000000')
    await expect(state.page.locator('.nd-eval-settings-facts')).to_contain_text('Context (assumed)')


@pytest.mark.parametrize('evaluations', ['real'], indirect=True)
async def test_real_native_software_worker_to_browser(evaluations):
    """Actual native checks, registry and authenticated routes; no mocked results."""
    state = evaluations
    page = state.page
    await expect(page.get_by_label('Evaluation suite', exact=True)).to_have_value('native-cpu-v1')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('button', name='Start evaluation', exact=True)).to_be_visible()
    assert not state.service.tasks
    await page.get_by_role('button', name='Start evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('completed', timeout=20000)
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('5 of 5')
    await expect(page.locator('.nd-eval-case[data-status=passed]')).to_have_count(5)
    await page.locator('.nd-eval-case summary').first.click()
    await expect(page.locator('.nd-eval-evidence').first).not_to_contain_text('None reported yet.')
    await expect(page.locator('.nd-eval-facts')).to_contain_text('Not reported')


@pytest.mark.parametrize('evaluations', ['real'], indirect=True)
async def test_real_training_log_append_visible_without_starting_training(evaluations):
    state = evaluations
    page = state.page
    log = state.workspace / 'metrics.jsonl'
    log.write_text('{"step":1,"loss":0.8}\n')
    await page.get_by_label('Evaluation suite', exact=True).select_option('training-log')
    await page.get_by_label('Training metrics file (relative to workspace)', exact=True).fill('metrics.jsonl')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    assert not state.service.tasks
    await page.get_by_role('button', name='Start evaluation', exact=True).click()
    await expect(page.locator('.nd-eval-training tbody tr')).to_have_count(1, timeout=15000)
    await expect(page.get_by_role('img', name='Reported loss by training step', exact=True)).to_have_count(1)
    await expect(page.get_by_role('img', name='Reported reward by training step', exact=True)).to_have_count(0)
    assert not state.service.workers
    with log.open('a') as stream:
        stream.write('{"step":2,"loss":0.6,"reward":0.5}\n')
    await expect(page.locator('.nd-eval-training tbody tr')).to_have_count(2, timeout=15000)
    await expect(page.locator('.nd-eval-training tbody tr').last).to_contain_text('0.6')
    await expect(page.get_by_role('img', name='Reported reward by training step', exact=True)).to_have_count(1)
    await expect(page.locator('.nd-eval-plots')).to_contain_text('Latest: 0.5 at step 2')
    await page.get_by_role('button', name='Stop monitor', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('stopped', timeout=10000)
    assert log.read_text() == '{"step":1,"loss":0.8}\n{"step":2,"loss":0.6,"reward":0.5}\n'


async def test_local_selection_stays_explicit_and_session_changes_keep_draft(evaluations):
    state, page = evaluations, evaluations.page
    await page.evaluate("window.DREAM_SESSION = {...window.DREAM_SESSION, provider:'machx',model:'local-fixture'}; window.dispatchEvent(new Event('dream:session'))")
    await page.get_by_label('Evaluation suite', exact=True).select_option('agent-core')
    await expect(page.get_by_label('Provider', exact=True)).to_have_value('machx')
    await expect(page.get_by_role('button', name='Preview evaluation', exact=True)).to_be_disabled()
    await expect(page.locator('#nd-evaluations')).to_contain_text('no fallback will be used')
    await page.get_by_label('Evaluation suite', exact=True).select_option('tool-action-comparison-v1')
    await expect(page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True)).to_have_value('local-fixture')
    await expect(page.get_by_label('Local endpoint', exact=True)).to_have_value('')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    assert not [c for c in state.service.calls if c[0] == 'preview']
    await page.get_by_label('Local endpoint', exact=True).fill('http://127.0.0.1:11435/v1')
    await page.get_by_label('Paired repetitions', exact=True).select_option('3')
    await page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True).select_option('draft-model')
    await page.evaluate("window.DREAM_SESSION = {...window.DREAM_SESSION, provider:'grok',model:'new-session-model'}; window.dispatchEvent(new Event('dream:session'))")
    await expect(page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True)).to_have_value('draft-model')
    await expect(page.get_by_label('Provider', exact=True)).to_have_value('machx')
    await page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True).focus()
    await page.wait_for_timeout(2800)
    await expect(page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True)).to_be_focused()
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_be_visible()
    payload = [c[1] for c in state.service.calls if c[0] == 'preview'][-1]
    assert payload['selection']['provider'] == 'machx'
    assert payload['selection']['endpoint'] == 'http://127.0.0.1:11435/v1'
    assert payload['limits']['max_requests_per_case'] == 8
    assert payload['experiment'] == {'repetitions': 3, 'discovery_mode': 'descriptions'}
    await page.get_by_role('button', name='Use current model', exact=True).click()
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_be_hidden()
    await expect(page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True)).to_have_value('new-session-model')
    await expect(page.get_by_label('Provider', exact=True)).to_have_value('grok')
    await expect(page.get_by_label('Paired repetitions', exact=True)).to_have_value('3')
    assert not state.service.runs


async def test_action_review_select_edits_invalidate_and_failure_retains_draft(evaluations):
    state, page = evaluations, evaluations.page
    await page.get_by_label('Evaluation suite', exact=True).select_option('tool-action-comparison-v1')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_contain_text('identical prompts and tools')
    await page.get_by_label('Tool discovery', exact=True).select_option('default')
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_be_hidden()
    state.service.fail_preview = True
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.locator('.nd-eval-error')).to_contain_text('unavailable')
    await expect(page.get_by_label('Tool discovery', exact=True)).to_have_value('default')
    assert not state.service.runs
    await page.get_by_label('Provider', exact=True).focus()
    await page.keyboard.press('Tab')
    await expect(page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True)).to_be_focused()


@pytest.mark.parametrize('width', [480, 1440])
async def test_action_results_current_progress_scoped_stop_and_responsive(evaluations, width):
    state, page = evaluations, evaluations.page
    await page.set_viewport_size({'width': width, 'height': 1000})
    await page.get_by_label('Evaluation suite', exact=True).select_option('tool-action-comparison-v1')
    await page.get_by_label('Provider', exact=True).select_option('machx')
    await page.get_by_label('Local endpoint', exact=True).fill('http://127.0.0.1:11435/v1')
    folder = os.environ.get('EVALUATION_UI_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await page.locator('#nd-evaluations').scroll_into_view_if_needed()
        await page.screenshot(path=str(Path(folder) / f'action-setup-{width}.png'))
    record = run_record('paired-eval')
    arm = dict(total=3, passed=1, task_passed=2, protocol_passed=1, failed=1, requests=4, tool_calls=3, ask_calls=1, finish_calls=1,
               input_tokens=None, output_tokens=36, elapsed_seconds=2.2, protocol_failures=1, structured_calls=3, recovered_calls=1, forbidden_attempts=0, tool_errors=0)
    record.update(kind='action_comparison', suite_id='tool-action-comparison-v1',
                  selection=dict(provider='machx', model='local-fixture', endpoint='http://127.0.0.1:11435/v1'),
                  comparison=dict(arms=dict(auto=arm, required={**arm, 'passed': 2, 'protocol_passed': 2, 'protocol_failures': 0}),
                                  limitation='Fixed fixture evidence; model quality is not established.'))
    record['cases'][1].update(metrics={**arm, 'protocol_failure': 'The provider returned plain text in Required mode.',
                                       'failure_detail': 'request_failed · request · ConnectError: the engine refused the connection'})
    state.service.runs = [record, run_record('unrelated-run')]
    await page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await page.get_by_text('New evaluation', exact=True).click()
    await expect(page.locator('.nd-eval-latest')).to_contain_text('Current case: Verify the result')
    await expect(page.locator('.nd-eval-latest')).to_contain_text('Fixture file read and checked')
    await expect(page.get_by_role('region', name='Auto results', exact=True)).to_contain_text('Host task success: 2 / 3 planned trials')
    await expect(page.get_by_role('region', name='Required action results', exact=True)).to_contain_text('Protocol compliance: 2 / 3 planned trials')
    await expect(page.get_by_role('region', name='Auto results', exact=True)).to_contain_text('Not reported')
    await expect(page.locator('.nd-eval-action-results')).to_contain_text('Ask calls')
    await expect(page.locator('.nd-eval-action-results')).to_contain_text('Finish calls')
    await expect(page.locator('.nd-eval-action-results')).to_contain_text('Structured calls')
    await expect(page.locator('.nd-eval-action-results')).to_contain_text('Recovered text calls')
    await page.get_by_text('Verify the result', exact=False).last.click()
    await expect(page.locator('.nd-eval-evidence').last).to_contain_text('plain text in Required mode')
    # DREAM-691: the engine's own reason is shown with the case, and only where there is one
    await expect(page.locator('.nd-eval-evidence').last).to_contain_text('What the engine reported')
    await expect(page.locator('.nd-eval-evidence').last).to_contain_text('ConnectError: the engine refused the connection')
    await expect(page.locator('.nd-eval-action-results')).not_to_contain_text('What the engine reported')
    await expect(page.locator('#nd-evaluations')).to_contain_text('only this evaluation')
    await page.get_by_role('button', name='Stop evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('stopped')
    assert state.service.runs[1]['status'] == 'running'
    assert await page.locator('#nd-evaluations').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    folder = os.environ.get('EVALUATION_UI_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await page.locator('.nd-eval-action-results').scroll_into_view_if_needed()
        await page.screenshot(path=str(Path(folder) / f'action-evaluations-{width}.png'))


async def test_action_start_uses_reviewed_plan_and_captured_settings(evaluations):
    state, page = evaluations, evaluations.page
    await page.get_by_label('Evaluation suite', exact=True).select_option('tool-action-comparison-v1')
    await page.get_by_role('form', name='Configure evaluation').get_by_label('Model', exact=True).select_option('reviewed-action-model')
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    await expect(page.get_by_role('region', name='Reviewed evaluation')).to_be_visible()
    assert not state.service.runs
    await page.get_by_role('button', name='Start evaluation', exact=True).click()
    await expect(page.locator('#nd-eval-run-status')).to_contain_text('running')
    await expect(page.locator('.nd-eval-run-identity')).to_contain_text('reviewed-action-model')
    await expect(page.locator('.nd-eval-action-results')).to_be_visible()
    await expect(page.locator('.nd-eval-action-results')).to_contain_text('Not reported')
    payload = [c[1] for c in state.service.calls if c[0] == 'start'][-1]
    assert payload['preview_id'] == 'preview-private'
    assert payload['plan_sha256'] == 'fixture-plan'
    assert 'selection' not in payload
