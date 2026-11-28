"""Model-free browser journeys for experiment evidence and deliberate adoption.

Evaluation traffic uses StudioServer with a deterministic service. Adoption responses
are intercepted here to exercise uncertain responses and stale UI boundaries; the
real durable store/HTTP contract has separate integration coverage.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import expect

from test_evaluations_ui import FixtureEvaluations, evaluations, run_record

pytestmark = pytest.mark.asyncio
# Import the existing private StudioServer/browser fixture without duplicating it.
assert evaluations


def experiment_record(*, winner=True):
    record = run_record('experiment-1', 'completed')
    baseline = dict(id='baseline', label='Current guidance', bundle=dict(prompt='', tool_guidance='', skills=''),
                    bundle_sha256='b' * 64, hypothesis='', parents=[])
    candidate = dict(id='candidate-1', label='Check the result',
                     hypothesis='Checking the written result may avoid missing requirements.',
                     bundle=dict(prompt='Read the saved file before finishing.', tool_guidance='', skills='<img src=x onerror=alert(1)>'),
                     bundle_sha256='c' * 64, parents=[])
    record.update(kind='improvement_experiment', suite_id='improvement-files-v1',
                  selection=dict(provider='codex', model='fixture-model', profile='frontier', reasoning_effort='medium'),
                  runtime_profile=dict(assumed_context=1000000, output_tokens=8192),
                  experiment=dict(options=dict(candidates=1, repetitions=1, compose=False), stage='complete',
                                  baseline=baseline, candidates=[candidate],
                                  scoreboard=[dict(candidate_id='baseline', label='Current guidance',
                                                   development=dict(passed=1, total=2, observed=2),
                                                   heldout=dict(passed=1, total=2, observed=2), eligible=False,
                                                   reasons=['Current guidance remains an option.']),
                                              dict(candidate_id='candidate-1', label='Check the result',
                                                   development=dict(passed=2, total=2, observed=2),
                                                   heldout=dict(passed=2, total=2, observed=2), eligible=winner,
                                                   reasons=[] if winner else ['No held-out improvement.'])],
                                  recommendation=dict(candidate_id='candidate-1' if winner else 'baseline',
                                                      eligible=winner, reasons=['Held-out checks improved.'] if winner else ['Tie: keep the current guidance.'],
                                                      evidence_case_ids=['read']),
                                  lessons=[dict(candidate_id='candidate-1', component='prompt', verdict='confounded',
                                                reason='Several guidance sections changed together.', evidence_case_ids=['read'])]))
    record['cases'][0].update(candidate_id='candidate-1', stage='validate', split='heldout', repetition=1)
    return record


class ExperimentService(FixtureEvaluations):
    async def dispatch(self, action, payload, **scope):
        if action == 'catalog':
            result = await super().dispatch(action, payload, **scope)
            result['suites'].append(dict(id='improvement-files-v1', title='Improvement experiments',
                                        kind='improvement_experiment', available=True, description='Test bounded guidance changes.'))
            return result
        if action == 'preview' and payload['suite_id'] == 'improvement-files-v1':
            result = await super().dispatch(action, payload, **scope)
            result['plan'].update(kind='improvement_experiment', experiment=dict(budget=dict(max_cases=14)),
                                  limits={**payload['limits'], 'max_cases': 14, 'total_max_dispatches': 112,
                                          'total_max_wall_seconds': 2730})
            return result
        if action == 'start' and self.preview_suite == 'improvement-files-v1':
            self.calls.append((action, deepcopy(payload), scope['workspace'], scope['session_id']))
            self.runs.insert(0, experiment_record())
            return dict(run=deepcopy(self.runs[0]))
        return await super().dispatch(action, payload, **scope)


@pytest.fixture
async def improvements(evaluations):
    state = evaluations
    state.service = ExperimentService()
    state.server._evaluations = state.service
    state.adoption = dict(revision=0, active=None, can_rollback=False)
    state.adoption_calls = []
    state.fail_mutation = False
    state.fail_before_save = False
    state.hold_mutation = None

    async def handle(route):
        request = route.request
        action = urlsplit(request.url).path.rsplit('/', 1)[-1]
        if action not in ('adoption', 'adopt', 'rollback'):
            await route.continue_()
            return
        payload = request.post_data_json if request.method == 'POST' else {k: v[0] for k, v in parse_qs(urlsplit(request.url).query).items()}
        state.adoption_calls.append((action, deepcopy(payload)))
        if state.hold_mutation and action != 'adoption':
            await state.hold_mutation.wait()
        if action != 'adoption':
            if state.fail_before_save:
                state.fail_before_save = False
                await route.fulfill(status=503, json=dict(error='Storage temporarily unavailable.'))
                return
            if payload['expected_revision'] != state.adoption['revision']:
                await route.fulfill(status=409, json=dict(error='Guidance changed. Review the current revision.'))
                return
            state.adoption['revision'] += 1
            state.adoption['active'] = dict(deepcopy(state.service.runs[0]['experiment']['candidates'][0]), candidate_id='candidate-1') if action == 'adopt' else None
            state.adoption['can_rollback'] = action == 'adopt'
            if state.fail_mutation:
                state.fail_mutation = False
                await route.fulfill(status=503, json=dict(error='Response interrupted after saving.'))
                return
        await route.fulfill(json=dict(adoption=deepcopy(state.adoption), workspace=payload['workspace'], session_id=payload['session_id']))

    await state.page.route('**/api/evaluations/*', handle)
    state.server._session['session_id'] = 'experiment-ui'
    await state.page.evaluate("window.DREAM_SESSION={...window.DREAM_SESSION,session_id:'experiment-ui'};window.dispatchEvent(new Event('dream:session'))")
    await expect(state.page.get_by_label('Evaluation suite', exact=True).locator('option[value="improvement-files-v1"]')).to_have_count(1)
    yield state


async def show_run(state, *, winner=True):
    state.service.runs = [experiment_record(winner=winner)]
    await state.page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    await expect(state.page.get_by_role('region', name='Guidance adoption')).to_contain_text('Revision 0')


async def test_experiment_preview_is_explicit_bounded_and_keeps_selection(improvements):
    state, page = improvements, improvements.page
    await page.get_by_label('Evaluation suite', exact=True).select_option('improvement-files-v1')
    await page.get_by_label('Candidate bundles', exact=True).select_option('1')
    await page.get_by_label('Repetitions per task', exact=True).select_option('3')
    await page.get_by_label('Try a composed candidate', exact=True).uncheck()
    await page.get_by_role('button', name='Preview evaluation', exact=True).click()
    review = page.get_by_role('region', name='Reviewed evaluation')
    await expect(review).to_contain_text('14 trial and proposal stages')
    await expect(review).to_contain_text('112 managed dispatches')
    await expect(review).to_contain_text('2730 seconds')
    assert not state.service.runs
    payload = next(c[1] for c in state.service.calls if c[0] == 'preview')
    assert payload['experiment'] == dict(candidates=1, repetitions=3, compose=False)
    assert payload['selection']['model'] == 'fixture-model'
    await page.get_by_role('button', name='Start experiment', exact=True).click()
    await expect(page.locator('.nd-eval-experiment')).to_contain_text('Held-out checks improved.')
    assert not [c for c in state.adoption_calls if c[0] == 'adopt']


async def test_candidate_review_keyboard_adoption_and_rollback(improvements):
    state, page = improvements, improvements.page
    await show_run(state)
    section = page.get_by_role('region', name='Guidance adoption')
    adopt = page.get_by_role('button', name='Adopt reviewed candidate', exact=True)
    await expect(adopt).to_be_disabled()
    await expect(section).to_contain_text('new ordinary frontier Chat sessions')
    await expect(section).to_contain_text('Bots, Missions, local models and permissions do not change')
    await section.get_by_text('Check the result', exact=True).click()
    await section.get_by_text('skills · changed', exact=True).click()
    await expect(section).to_contain_text('<img src=x onerror=alert(1)>')
    assert await section.locator('img').count() == 0
    checkbox = page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True)
    await checkbox.focus()
    await page.keyboard.press('Space')
    await expect(adopt).to_be_enabled()
    await adopt.click()
    await expect(section).to_contain_text('Revision 1')
    await expect(section).to_contain_text('Active: candidate-1')
    payload = next(c[1] for c in state.adoption_calls if c[0] == 'adopt')
    assert payload['expected_revision'] == 0
    assert payload['bundle_sha256'] == 'c' * 64
    assert payload['run_id'] == 'experiment-1'
    assert payload['request_id']
    await expect(checkbox).not_to_be_checked()
    await checkbox.check()
    await page.get_by_role('button', name='Restore previous guidance', exact=True).click()
    await expect(section).to_contain_text('Revision 2. No approved guidance is active.')
    rollback = next(c[1] for c in state.adoption_calls if c[0] == 'rollback')
    assert rollback['selection'] == state.service.runs[0]['selection']
    assert rollback['expected_revision'] == 1


async def test_baseline_wins_and_evidence_links_expand_real_case(improvements):
    state, page = improvements, improvements.page
    await show_run(state, winner=False)
    await expect(page.locator('.nd-eval-experiment')).to_contain_text('Keep current guidance. Tie:')
    await expect(page.get_by_role('button', name='Adopt reviewed candidate', exact=True)).to_be_hidden()
    await page.locator('.nd-eval-experiment').get_by_role('link', name='Read a known file', exact=True).first.click()
    await expect(page.locator('.nd-eval-case').first.locator('details').first).to_have_attribute('open', '')
    await expect(page.locator('.nd-eval-evidence').first).to_contain_text('heldout')
    await expect(page.locator('.nd-eval-case summary').first).to_be_focused()


async def test_uncertain_adoption_refreshes_saved_revision_without_claiming_success(improvements):
    state, page = improvements, improvements.page
    await show_run(state)
    state.fail_mutation = True
    await page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True).check()
    await page.get_by_role('button', name='Adopt reviewed candidate', exact=True).click()
    await expect(page.get_by_role('region', name='Guidance adoption')).to_contain_text('Revision 1')
    await expect(page.locator('.nd-eval-notice')).to_contain_text('Guidance change not confirmed')
    await expect(page.locator('.nd-eval-error')).to_contain_text('Response interrupted')
    assert [c[0] for c in state.adoption_calls][-2:] == ['adopt', 'adoption']
    await expect(page.get_by_role('button', name='Adopt reviewed candidate', exact=True)).to_be_disabled()


async def test_uncertain_retry_reuses_request_id_after_refresh(improvements):
    state, page = improvements, improvements.page
    await show_run(state)
    state.fail_before_save = True
    review = page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True)
    await review.check()
    await page.get_by_role('button', name='Adopt reviewed candidate', exact=True).click()
    await expect(page.locator('.nd-eval-error')).to_contain_text('Storage temporarily unavailable')
    await expect(page.get_by_role('region', name='Guidance adoption')).to_contain_text('Revision 0')
    assert [c[0] for c in state.adoption_calls][-2:] == ['adopt', 'adoption']
    await review.check()
    await page.get_by_role('button', name='Adopt reviewed candidate', exact=True).click()
    await expect(page.get_by_role('region', name='Guidance adoption')).to_contain_text('Revision 1')
    calls = [c[1] for c in state.adoption_calls if c[0] == 'adopt']
    assert len(calls) == 2
    assert calls[0]['request_id'] == calls[1]['request_id']


async def test_stale_revision_requires_review_of_refreshed_state(improvements):
    state, page = improvements, improvements.page
    await show_run(state)
    state.adoption['revision'] = 4
    await page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True).check()
    await page.get_by_role('button', name='Adopt reviewed candidate', exact=True).click()
    await expect(page.locator('.nd-eval-error')).to_contain_text('Guidance changed')
    await expect(page.get_by_role('region', name='Guidance adoption')).to_contain_text('Revision 4')
    assert state.adoption['active'] is None
    await expect(page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True)).not_to_be_checked()


async def test_closed_view_cannot_receive_late_adoption_success(improvements):
    state, page = improvements, improvements.page
    await show_run(state)
    state.hold_mutation = asyncio.Event()
    await page.get_by_label('I reviewed the bundle, trial evidence and scope below.', exact=True).check()
    await page.get_by_role('button', name='Adopt reviewed candidate', exact=True).click()
    await page.get_by_role('tab', name='Agents', exact=True).click()
    state.hold_mutation.set()
    await page.wait_for_timeout(100)
    assert await page.locator('.nd-eval-notice').text_content() != 'Guidance adopted for new matching Chat sessions.'


@pytest.mark.parametrize('width', [480, 1440])
async def test_experiment_responsive_render(improvements, width):
    state, page = improvements, improvements.page
    await show_run(state)
    await page.set_viewport_size(dict(width=width, height=1000))
    await page.get_by_text('New evaluation', exact=True).click()
    await page.locator('.nd-eval-experiment').scroll_into_view_if_needed()
    assert await page.locator('#nd-evaluations').evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    folder = Path('/tmp/dream393-ui')
    folder.mkdir(exist_ok=True)
    await page.screenshot(path=str(folder / f'improvement-{width}.png'))


async def test_rollback_review_identifies_exact_previous_bundle(improvements):
    state, page = improvements, improvements.page
    previous = dict(candidate_id='candidate-older', bundle_sha256='d' * 64,
                    bundle=dict(prompt='Earlier approved guidance.', tool_guidance='', skills=''))
    state.adoption.update(revision=3, active=dict(candidate_id='candidate-current', bundle_sha256='e' * 64,
                                                bundle=dict(prompt='Current approved guidance.', tool_guidance='', skills='')),
                          previous=previous, can_rollback=True)
    state.service.runs = [experiment_record()]
    await page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    section = page.get_by_role('region', name='Guidance adoption')
    await expect(section).to_contain_text('Revision 3')
    await section.get_by_text('Previous guidance to restore', exact=True).click()
    await expect(section).to_contain_text('d' * 64)
    previous_details = section.locator('details').filter(has=page.get_by_text('Previous guidance to restore', exact=True))
    await previous_details.get_by_text('prompt', exact=True).click()
    await expect(previous_details).to_contain_text('Earlier approved guidance.')
    await expect(page.get_by_role('button', name='Restore previous guidance', exact=True)).to_be_disabled()


async def test_dormant_same_text_can_be_reviewed_under_new_runtime_settings(improvements):
    state = improvements
    state.service.runs = [experiment_record()]
    candidate = state.service.runs[0]['experiment']['candidates'][0]
    state.adoption.update(revision=1, active={**deepcopy(candidate), 'candidate_id': candidate['id']},
                          can_rollback=True, previous=None, runtime_compatible=False)
    page = state.page
    await page.get_by_role('button', name='Refresh evaluations', exact=True).click()
    section = page.get_by_role('region', name='Guidance adoption')
    await expect(section).to_contain_text('Inactive with current runtime settings')
    await section.get_by_role('checkbox').check()
    await expect(page.get_by_role('button', name='Adopt reviewed candidate', exact=True)).to_be_enabled()
