"""Scripted model-free controller evaluation with the real host graders."""
import asyncio
from copy import deepcopy
import json

import pytest

from dream.improvement_experiments import (
    budget_case_count, initial_state, parse_composition, parse_proposal,
    refresh_recommendation, run_experiment, scheduled_cases, validate_options,
)
from dream.improvement_store import EMPTY_BUNDLE
from dream.missions import MissionError
from test_improvement_fixtures import answer


class ScriptedService:
    def __init__(self, root, *, fail=None, invalid=None, unchecked=None, stop_after=None):
        self.root, self.fail, self.invalid, self.unchecked = root, fail, invalid, unchecked
        self.stop_after = stop_after
        self.calls, self.saved = [], []

    async def _boundary(self, run):
        if self.stop_after is not None and len(self.calls) >= self.stop_after:
            raise asyncio.CancelledError

    def _event(self, run, kind, message, case_id=None):
        run.setdefault('events', []).append({'seq': len(run.get('events', [])) + 1,
            'kind': kind, 'message': message, 'case_id': case_id})

    def _save(self, run):
        self.saved.append(deepcopy(run))

    async def _agent_case(self, run, case, fixture, guidance=None, grader=None):
        self.calls.append((deepcopy(case), deepcopy(fixture), deepcopy(guidance)))
        workspace = self.root / case['id']
        workspace.mkdir()
        for name, text in fixture['files'].items():
            (workspace / name).write_text(text)
        if case['stage'] == 'propose':
            body = json.dumps({'candidates': [{'label': f'Candidate {index}', 'hypothesis': 'Check outputs before finishing.',
                'bundle': {**EMPTY_BUNDLE, 'prompt': f'Check output carefully {index}.'}}
                for index in range(run['experiment']['options']['candidates'])]})
        elif case['stage'] == 'compose':
            body = json.dumps({'bundle': {**EMPTY_BUNDLE, 'prompt': 'Inspect and verify every saved output.'},
                               'reason': 'Use observed development contrasts.'})
        else:
            body = answer(fixture)
        if self.invalid == case['stage']:
            body = '{"candidates": [], "candidates": []}'
        if self.fail and self.fail(case):
            body = 'Claimed success with wrong output'
        (workspace / fixture['output']).write_text(body)
        checked = case['id'] != self.unchecked
        case['checks'].append({'name': 'checked execution and independent review', 'passed': checked})
        if checked:
            checks, artifact = grader(fixture['id'], workspace, fixture['output'])
            case['checks'].extend(checks)
            case['artifacts'].append(artifact)
            case['evidence'] = {'schedule_id': case['id'], 'completion_sha256': 'checked-fixture'}
        case['status'] = 'passed' if all(check['passed'] for check in case['checks']) else 'failed'
        case['elapsed_seconds'] = 0.001


@pytest.fixture
def make_run(monkeypatch):
    monkeypatch.setattr('dream.evaluations._source_version', lambda kind: 'fixed-source')

    def make(**options):
        state = initial_state(options)
        return {'id': 'test', 'kind': 'improvement_experiment', 'suite_version': 'fixed-source',
                'fixture_version': state['fixture_version'], 'experiment': state, 'cases': [], 'events': []}
    return make


@pytest.mark.parametrize('options', [
    {'candidates': 0}, {'candidates': 3}, {'candidates': True}, {'repetitions': 4},
    {'repetitions': 0}, {'compose': 'true'}, {'execute': True},
])
def test_options_are_strict_and_bounded(options):
    with pytest.raises(MissionError):
        validate_options(options)


@pytest.mark.parametrize('candidates', [1, 2])
@pytest.mark.parametrize('repetitions', [1, 2, 3])
@pytest.mark.parametrize('compose', [False, True])
def test_budget_includes_every_possible_stage(candidates, repetitions, compose):
    options = dict(candidates=candidates, repetitions=repetitions, compose=compose)
    cases = scheduled_cases(options)
    assert len(cases) == budget_case_count(options)
    assert len({case['id'] for case in cases}) == len(cases)
    assert sum(case['stage'] == 'propose' for case in cases) == 1
    assert sum(case['stage'] == 'compose' for case in cases) == int(compose)


async def test_real_order_dev_only_editors_and_baseline_wins_ties(tmp_path, make_run):
    run = make_run(candidates=2, repetitions=2, compose=True)
    service = ScriptedService(tmp_path)
    await run_experiment(service, run)
    assert len(service.calls) == budget_case_count(run['experiment']['options']) == 50
    assert all(case['status'] == 'passed' for case in run['cases'])
    first_holdout = next(i for i, case in enumerate(run['cases']) if case['split'] == 'heldout')
    assert all(case['split'] == 'heldout' for case in run['cases'][first_holdout:])
    assert all(call[0]['candidate_id'] == 'baseline' for call in service.calls[:6])
    for case, fixture, guidance in service.calls:
        if case['stage'] in {'propose', 'compose'}:
            evidence = fixture['files']['evidence.json']
            assert all(secret not in evidence for secret in ('Willow', '2027-02-19', 'East, Bay', 'discount.py'))
            assert guidance == EMPTY_BUNDLE
            assert 'expected' not in json.loads(evidence)['development']
    state = run['experiment']
    assert state['recommendation']['candidate_id'] == 'baseline'
    assert not state['recommendation']['eligible']
    assert all(lesson['verdict'] == 'no_observed_effect' for lesson in state['lessons'])
    assert state['observed'] == {'stages': 50, 'input_tokens': None, 'output_tokens': None, 'cost': None}


async def test_candidate_improvement_requires_heldout_gain_and_no_dev_regression(tmp_path, make_run):
    run = make_run(candidates=1, repetitions=2, compose=False)
    service = ScriptedService(tmp_path, fail=lambda case: case['candidate_id'] == 'baseline' and case['fixture_id'] == 'csv')
    await run_experiment(service, run)
    state = run['experiment']
    assert state['recommendation']['candidate_id'] == 'candidate-1' and state['recommendation']['eligible']
    assert state['scoreboard'][0]['heldout']['passed'] == 4
    assert state['scoreboard'][1]['heldout']['passed'] == 6
    assert state['lessons'][0]['verdict'] == 'helped'
    assert len(state['recommendation']['evidence_case_ids']) == 24
    assert 'adopted' not in state and 'active' not in state
    # Same observed gain becomes ineligible if a development family regresses.
    row = next(case for case in run['cases'] if case['candidate_id'] == 'candidate-1'
               and case['split'] == 'development' and case['fixture_id'] == 'repair')
    row['status'] = 'failed'
    refresh_recommendation(run)
    assert not state['recommendation']['eligible']


@pytest.mark.parametrize('invalid', ['propose', 'compose'])
async def test_invalid_editor_never_produces_fake_candidate(tmp_path, make_run, invalid):
    run = make_run(candidates=1, compose=True)
    service = ScriptedService(tmp_path, invalid=invalid)
    await run_experiment(service, run)
    assert run['experiment']['recommendation']['candidate_id'] == 'baseline'
    assert next(case for case in run['cases'] if case['id'] == invalid)['status'] == 'failed'
    assert not any(candidate['id'] == 'composed' for candidate in run['experiment']['candidates'])
    assert any(case['status'] == 'skipped' for case in run['cases'])
    assert all(case['status'] == 'passed' for case in run['cases'] if case['candidate_id'] == 'baseline')


@pytest.mark.parametrize('unchecked', ['propose', 'candidate-1-heldout-csv-1'])
async def test_unchecked_claim_cannot_win(tmp_path, make_run, unchecked):
    run = make_run(candidates=1, compose=False)
    service = ScriptedService(tmp_path, unchecked=unchecked,
        fail=lambda case: case['candidate_id'] == 'baseline' and case['fixture_id'] == 'csv')
    await run_experiment(service, run)
    assert not run['experiment']['recommendation']['eligible']


async def test_single_repetition_is_not_attributable_and_source_drift_blocks(tmp_path, make_run):
    run = make_run(candidates=1, compose=False)
    service = ScriptedService(tmp_path, fail=lambda case: case['candidate_id'] == 'baseline' and case['fixture_id'] == 'csv')
    await run_experiment(service, run)
    assert run['experiment']['recommendation']['eligible']
    assert run['experiment']['lessons'][0]['verdict'] == 'confounded'
    run['source_changed'] = True
    refresh_recommendation(run)
    assert not run['experiment']['recommendation']['eligible']


async def test_stop_boundary_prevents_future_stage_and_keeps_pending_evidence(tmp_path, make_run):
    run = make_run(candidates=1, compose=False)
    service = ScriptedService(tmp_path, stop_after=3)
    with pytest.raises(asyncio.CancelledError):
        await run_experiment(service, run)
    assert len(service.calls) == 3
    assert run['cases'][3]['status'] == 'pending'
    assert not run['experiment']['recommendation']['eligible']


@pytest.mark.parametrize('mutation', ['task', 'bundle', 'duplicate', 'missing', 'incomplete'])
async def test_mismatched_or_incomplete_observations_cannot_recommend(tmp_path, make_run, mutation):
    run = make_run(candidates=1, compose=False)
    service = ScriptedService(tmp_path, fail=lambda case: case['candidate_id'] == 'baseline' and case['fixture_id'] == 'csv')
    await run_experiment(service, run)
    assert run['experiment']['recommendation']['eligible']
    trial = next(case for case in run['cases'] if case['candidate_id'] == 'candidate-1' and case['split'] == 'heldout')
    if mutation == 'task':
        trial['task_sha256'] = 'other-task'
    elif mutation == 'bundle':
        trial['bundle_sha256'] = 'other-bundle'
    elif mutation == 'duplicate':
        run['cases'].append(deepcopy(trial))
    elif mutation == 'missing':
        run['cases'].remove(trial)
    else:
        trial['status'] = 'running'
    refresh_recommendation(run)
    assert not run['experiment']['recommendation']['eligible']


async def test_nonempty_baseline_is_used_and_multifield_lesson_is_confounded(tmp_path, make_run):
    run = make_run(candidates=1, repetitions=2, compose=False)
    bundle = {**EMPTY_BUNDLE, 'tool_guidance': 'Verify tool outputs.'}
    run['experiment'] = initial_state(run['experiment']['options'], baseline_bundle=bundle)
    service = ScriptedService(tmp_path)
    await run_experiment(service, run)
    baseline_calls = [call for call in service.calls if call[0]['candidate_id'] == 'baseline']
    assert baseline_calls and all(call[2] == bundle for call in baseline_calls)
    # Proposed prompt also removes baseline tool_guidance; attributing either
    # component independently would be misleading despite multiple repetitions.
    lessons = run['experiment']['lessons']
    assert {lesson['component'] for lesson in lessons} == {'prompt', 'tool_guidance'}
    assert all(lesson['verdict'] == 'confounded' for lesson in lessons)


def test_proposals_and_composition_are_strict_data():
    baseline = initial_state()['baseline']
    candidate = {'label': 'Test', 'hypothesis': 'Test evidence', 'bundle': {**EMPTY_BUNDLE, 'prompt': 'Inspect output.'}}
    parsed = parse_proposal(json.dumps({'candidates': [candidate]}), 2, baseline)
    assert parsed[0]['parents'] == ['baseline']
    for body in [
        {'candidates': []}, {'candidates': [candidate, candidate]}, {'candidates': [candidate], 'run': 'code'},
        {'candidates': [{**candidate, 'bundle': {**EMPTY_BUNDLE, 'script': 'run'}}]},
        {'candidates': [{**candidate, 'bundle': EMPTY_BUNDLE}]},
    ]:
        with pytest.raises((ValueError, MissionError)):
            parse_proposal(json.dumps(body), 2, baseline)
    with pytest.raises((ValueError, MissionError)):
        parse_composition('{"bundle":{},"reason":"x","exec":"x"}', parsed)
