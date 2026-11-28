"""Actual isolated native checks and evaluation admission/control invariants."""
import asyncio
import copy
import json
from pathlib import Path
import sys

import pytest

from dream.evaluations import EvaluationsService, TERMINAL, _grade_output
from dream.missions import MissionConflict, MissionError


async def dispatch(service, action, payload=None, *, workspace, session_id='fixture', guard=lambda: None):
    return await service.dispatch(action, payload or {}, workspace=str(workspace), session_id=session_id, guard=guard)


async def launch(service, workspace, suite='native-cpu-v1', **options):
    preview = await dispatch(service, 'preview', {'suite_id': suite, **options}, workspace=workspace)
    body = {'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256'], 'request_id': 'launch'}
    result = await dispatch(service, 'start', body, workspace=workspace)
    return result['run'], body


async def finished(service, workspace, rid):
    async with asyncio.timeout(20):
        while True:
            run = (await dispatch(service, 'status', {'run_id': rid}, workspace=workspace))['run']
            if run['status'] in TERMINAL and not any(run['capabilities'].values()):
                return run
            await asyncio.sleep(.02)


@pytest.mark.asyncio
async def test_real_native_child_results_durable_retry_scope_and_compare(tmp_path):
    workspace = tmp_path / 'owner'
    workspace.mkdir()
    (workspace / 'keep.txt').write_text('unchanged')
    service = EvaluationsService(tmp_path / 'runs')
    try:
        first, body = await launch(service, workspace)
        retry = await dispatch(service, 'start', body, workspace=workspace)
        assert retry['run']['id'] == first['id']
        with pytest.raises(MissionConflict):
            await dispatch(service, 'start', {**body, 'plan_sha256': 'changed'}, workspace=workspace)
        done = await finished(service, workspace, first['id'])
        assert done['status'] == 'completed', done
        assert done['counts'] == {'total': 5, 'completed': 5, 'passed': 5, 'failed': 0}
        assert all(c['checks'] and c['artifacts'] for c in done['cases'])
        assert any(e['kind'] == 'tool' for e in done['events'])
        assert done['usage'] == {'input_tokens': None, 'output_tokens': None, 'cost': None}
        assert (workspace / 'keep.txt').read_text() == 'unchanged'
        assert sorted(p.name for p in workspace.iterdir()) == ['keep.txt']
        with pytest.raises(MissionError):
            await dispatch(service, 'status', {'run_id': first['id']}, workspace=tmp_path / 'other')
        preview = await dispatch(service, 'preview', {'suite_id': 'native-cpu-v1'}, workspace=workspace)
        second = (await dispatch(service, 'start', {'preview_id': preview['preview_id'],
            'plan_sha256': preview['plan_sha256'], 'request_id': 'second'}, workspace=workspace))['run']
        await finished(service, workspace, second['id'])
        comparison = (await dispatch(service, 'compare', {'baseline_id': first['id'], 'candidate_id': second['id']}, workspace=workspace))['comparison']
        assert comparison['compatible'] and comparison['deltas']['passed'] == 0
        assert len(comparison['case_results']) == 5
    finally:
        await service.close()
    recovered = EvaluationsService(tmp_path / 'runs')
    try:
        runs = (await dispatch(recovered, 'runs', workspace=workspace))['runs']
        assert len(runs) == 2 and all(r['status'] == 'completed' for r in runs)
    finally:
        await recovered.close()


@pytest.mark.asyncio
async def test_admission_validation_preview_consumption_guard_and_lease(tmp_path):
    service = EvaluationsService(tmp_path / 'runs')
    try:
        with pytest.raises(MissionConflict):
            EvaluationsService(tmp_path / 'runs')
        for payload in ({'suite_id': 'unknown'}, {'suite_id': 'native-cpu-v1', 'extra': True},
                        {'suite_id': 'native-cpu-v1', 'selection': {'provider': 'codex'}},
                        {'suite_id': 'frontier-files-v1', 'selection': {'provider': 'local', 'model': 'x', 'profile': 'balanced'}},
                        {'suite_id': 'frontier-files-v1', 'selection': {'provider': 'codex', 'model': 'x', 'profile': 'balanced'},
                         'limits': {'max_dispatches_per_case': True}}):
            with pytest.raises((MissionError, ValueError)):
                await dispatch(service, 'preview', payload, workspace=tmp_path)
        preview = await dispatch(service, 'preview', {'suite_id': 'native-cpu-v1'}, workspace=tmp_path)
        body = {'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256'], 'request_id': 'unique'}
        with pytest.raises(MissionConflict):
            await dispatch(service, 'start', body, workspace=tmp_path, session_id='different')
        def stale():
            raise MissionConflict('Changed')
        with pytest.raises(MissionConflict):
            await dispatch(service, 'start', body, workspace=tmp_path, guard=stale)
        run = (await dispatch(service, 'start', body, workspace=tmp_path))['run']
        with pytest.raises(MissionConflict):
            await dispatch(service, 'start', {**body, 'request_id': 'new'}, workspace=tmp_path)
        await finished(service, tmp_path, run['id'])
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_stop_owned_child_and_restart_marks_interrupted(tmp_path):
    from dream.mission_runs import JsonWorker
    children = []
    async def factory(manifest):
        process = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import time;time.sleep(60)',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        children.append(process)
        worker = JsonWorker(process, json.loads(Path(manifest).read_text())['run_id'], shutdown_grace=.01)
        return worker
    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)
    try:
        run, _ = await launch(service, tmp_path, 'frontier-files-v1',
            selection={'provider': 'codex', 'model': 'fixture', 'profile': 'balanced'})
        async with asyncio.timeout(5):
            while not children:
                await asyncio.sleep(.01)
        with pytest.raises(MissionConflict):
            await dispatch(service, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop'},
                           workspace=tmp_path, session_id='other')
        stopped = await dispatch(service, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop'}, workspace=tmp_path)
        assert stopped['run']['status'] == 'stopping'
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == 'stopped' and done['counts']['passed'] == 0
        assert all(p.returncode is not None for p in children)
        retry = await dispatch(service, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop'}, workspace=tmp_path)
        assert retry['run']['status'] == 'stopped'
        comparison = service._compare(service.live[run['id']], service.live[run['id']])
        assert not comparison['compatible']
        # Simulate durable state left by a lost service owner without a live child.
        saved = service.live[run['id']]
        saved['status'] = 'running'
        service._save(saved)
    finally:
        await service.close()
    recovered = EvaluationsService(tmp_path / 'runs')
    try:
        state = (await dispatch(recovered, 'status', {'run_id': run['id']}, workspace=tmp_path))['run']
        assert state['status'] == 'interrupted' and not any(state['capabilities'].values())
    finally:
        await recovered.close()


def test_hidden_semantic_grading_never_executes_and_rejects_unsafe_artifacts(tmp_path):
    file = tmp_path / 'shipping.py'
    file.write_text('raise Exception("must never execute")')
    checks, artifact = _grade_output('repair', tmp_path, 'shipping.py')
    assert not checks[0]['passed'] and artifact['sha256']
    file.unlink()
    file.symlink_to('/etc/passwd')
    with pytest.raises((ValueError, OSError)):
        _grade_output('repair', tmp_path, 'shipping.py')
    file.unlink()
    file.write_text('x' * 131073)
    with pytest.raises(ValueError):
        _grade_output('repair', tmp_path, 'shipping.py')
    (tmp_path / 'totals.json').write_text('{"totals":{"North, Central":"12.30","South":"20.00"},"rows":4,"excluded":1}')
    assert _grade_output('csv', tmp_path, 'totals.json')[0][0]['passed']


def test_comparison_refuses_source_drift_and_unfinished_cases(tmp_path):
    service = EvaluationsService(tmp_path / 'runs')
    base = {'id': 'x', 'kind': 'software_check', 'suite_id': 's', 'suite_version': 'v', 'limits': {},
            'status': 'completed', 'cases': [{'id': 'c', 'title': 'case', 'status': 'passed'}],
            'elapsed_seconds': 1}
    try:
        other = copy.deepcopy(base)
        other['suite_version'] = 'new'
        assert not service._compare(base, other)['compatible']
        other = copy.deepcopy(base)
        other['cases'][0]['status'] = 'pending'
        assert not service._compare(base, other)['compatible']
    finally:
        os = __import__('os')
        os.close(service.lease)
        os.close(service.root_fd)


@pytest.mark.asyncio
async def test_concurrent_start_is_one_run_and_changed_source_requires_new_preview(tmp_path, monkeypatch):
    import dream.evaluations as evaluations
    service = EvaluationsService(tmp_path / 'runs')
    try:
        preview = await dispatch(service, 'preview', {'suite_id': 'native-cpu-v1'}, workspace=tmp_path)
        body = {'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256'], 'request_id': 'same-start'}
        a, b = await asyncio.gather(dispatch(service, 'start', body, workspace=tmp_path),
                                    dispatch(service, 'start', body, workspace=tmp_path))
        assert a['run']['id'] == b['run']['id'] and len(service.tasks) == 1
        await finished(service, tmp_path, a['run']['id'])
        preview = await dispatch(service, 'preview', {'suite_id': 'native-cpu-v1'}, workspace=tmp_path)
        monkeypatch.setattr(evaluations, '_source_version', lambda kind: 'changed')
        with pytest.raises(MissionConflict, match='implementation changed'):
            await dispatch(service, 'start', {'preview_id': preview['preview_id'],
                'plan_sha256': preview['plan_sha256'], 'request_id': 'changed-source'}, workspace=tmp_path)
        assert len(service.tasks) == 1
    finally:
        await service.close()


@pytest.mark.parametrize('table,paragraph,extra,passed', [
    ('<tr><th>Metric</th><th>Count</th></tr><tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr>', 'Deadline: 2026-11-15', '', True),
    ('<tr><th>Metric</th><th>Count</th></tr>', 'Completed 12 Remaining 3 Deadline: 2026-11-15', '', False),
    ('<tr><th>Metric</th><th>Count</th></tr><tr><td>Completed</td><td>312</td></tr><tr><td>Remaining</td><td>3</td></tr>', 'Deadline: 2026-11-15', '', False),
    ('<tr><th>Metric</th><th>Count</th></tr><tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr>', 'No deadline', '<div>2026-11-15</div>', False),
    ('<tr><th>Metric</th><th>Count</th></tr><tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr>', 'Deadline: 2026-11-15', '<img srcset="https://example.invalid/x 1x">', False),
    ('<tr><th>Metric</th><th>Count</th></tr><tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr>', 'Deadline: 2026-11-15', '<svg><image xlink:href="https://example.invalid/x" /></svg>', False),
])
def test_html_grader_requires_actual_metric_cells_deadline_paragraph_and_no_external_resources(tmp_path, table, paragraph, extra, passed):
    (tmp_path / 'report.html').write_text('<html lang="en"><h1>Cedar</h1><table>' + table
        + '</table><p>' + paragraph + '</p>' + extra + '</html>')
    checks, _ = _grade_output('artifact', tmp_path, 'report.html')
    assert all(c['passed'] for c in checks) is passed


@pytest.mark.parametrize('extra', [
    '<img srcset="#local 1x, https://example.invalid/a.png 2x">',
    '<a href="#section" ping="#local https://example.invalid/log">Link</a>',
    '<img src="https://example.invalid/a.png" src="#local">',
    '<img src="#local" src="https://example.invalid/a.png">',
    '<a href="https://example.invalid/" href="#local">Link</a>',
    '<div class="first" class="second">Duplicate attributes</div>',
    '<img src="#local https://example.invalid/a.png">',
])
def test_html_grader_rejects_duplicate_attributes_and_multi_url_resource_lists(tmp_path, extra):
    (tmp_path / 'report.html').write_text('<html lang="en"><h1>Cedar</h1>'
        '<table><tr><th>Metric</th><th>Count</th></tr>'
        '<tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr></table>'
        '<p>Deadline: 2026-11-15</p>' + extra + '</html>')
    checks, _ = _grade_output('artifact', tmp_path, 'report.html')
    assert checks[0]['passed'] and checks[1]['passed']
    assert not checks[2]['passed']


@pytest.mark.asyncio
async def test_improvement_preview_all_stage_budget_and_strict_options(tmp_path):
    from dream.improvement_experiments import budget_case_count, fixture_version
    service = EvaluationsService(tmp_path / 'runs')
    payload = {'suite_id': 'improvement-files-v1',
               'selection': {'provider': 'codex', 'model': 'fixture', 'profile': 'balanced'},
               'experiment': {'candidates': 2, 'repetitions': 3, 'compose': True},
               'limits': {'max_dispatches_per_case': 4, 'max_wall_seconds_per_case': 30}}
    try:
        preview = await dispatch(service, 'preview', payload, workspace=tmp_path)
        plan = preview['plan']
        maximum = budget_case_count(payload['experiment'])
        assert maximum == 74
        assert len(plan['cases']) == maximum
        assert len({case['id'] for case in plan['cases']}) == maximum
        assert max(len(case['id']) for case in plan['cases']) <= 60
        assert plan['limits']['max_cases'] == maximum
        assert plan['limits']['total_max_dispatches'] == 4 * maximum
        assert plan['limits']['total_max_wall_seconds'] == 45 * maximum
        assert plan['fixture_version'] == fixture_version()
        assert plan['fixture_version'] != plan['suite_version']
        assert plan['runtime_profile']['name'] == 'balanced'
        assert plan['experiment']['baseline']['bundle'] == {'prompt': '', 'tool_guidance': '', 'skills': ''}
        for invalid in ({'candidates': True}, {'candidates': 3}, {'repetitions': 0},
                        {'repetitions': 4}, {'compose': 'yes'}, {'script': 'bad'}):
            with pytest.raises(MissionError):
                await dispatch(service, 'preview', {**payload, 'experiment': invalid}, workspace=tmp_path)
        for suite in ('native-cpu-v1', 'frontier-files-v1', 'training-log'):
            with pytest.raises(MissionError):
                service._plan({'suite_id': suite, 'experiment': {}})
        with pytest.raises(MissionError):
            await dispatch(service, 'preview', {**payload, 'selection': {**payload['selection'], 'provider': 'local'}}, workspace=tmp_path)
    finally:
        await service.close()
