"""HTTP experiment-to-adoption journey with real, model-free checked children."""
import asyncio
import json
from pathlib import Path
import sys

import httpx
import pytest
from starlette.applications import Starlette

from dream import improvement_store
from dream.core.engine import Engine
from dream.evaluations import EvaluationsService, TERMINAL
from dream.gui.evaluation_routes import routes
from dream.improvement_store import AdoptionStore
from dream.mission_runs import JsonWorker
from test_evaluation_routes import Server
from test_improvement_evaluation_runtime import EXPERIMENT_DRIVER, SELECTION


GUIDANCE_MARKER = 'SOLVER_ONLY_END_TO_END_823'


def checked_driver():
    """Keep the checked-runtime fixture; add independent information boundaries."""
    script = EXPERIMENT_DRIVER.replace(
        'Check all boundary conditions and preserve exact decimal totals.',
        GUIDANCE_MARKER + ': Check boundary conditions and preserve exact decimal totals.')
    script = script.replace(
        "assert 'Willow' not in json.dumps(evidence)",
        "assert all(secret not in json.dumps(evidence) + prompt "
        "for secret in ('Willow', '2027-02-19', 'East, Bay', 'discount.py'))")
    script = script.replace(
        "async def ask(self,prompt):\n  await self.tools",
        "async def ask(self,prompt):\n  assert '" + GUIDANCE_MARKER
        + "' not in prompt\n  await self.tools")
    script = script.replace(
        'def backend(e,tools,authorize):',
        'def backend(e,tools,authorize):\n'
        "  assert ('" + GUIDANCE_MARKER + "' in e._assembled_system_prompt) == "
        "bool(m.get('evaluation_guidance',{}).get('prompt'))")
    script = script.replace(
        'reviewer_factory=lambda settings,tools,*args:Reviewer(tools)',
        'reviewer_factory=reviewer')
    script = script.replace(
        'asyncio.run(MissionRuntime',
        "def reviewer(settings,tools,*args):\n assert '" + GUIDANCE_MARKER
        + "' not in repr(args)\n return Reviewer(tools)\nasyncio.run(MissionRuntime")
    return script


@pytest.mark.asyncio
async def test_http_checked_experiment_artifact_fences_adoption_retry_and_rollback(tmp_path, monkeypatch):
    workspace = tmp_path / 'owner'
    workspace.mkdir()
    (workspace / 'keep.txt').write_bytes(b'Owner work must remain byte-for-byte unchanged.\x00')
    original = {p.relative_to(workspace): p.read_bytes() for p in workspace.rglob('*') if p.is_file()}
    store = AdoptionStore(tmp_path / 'private-guidance')
    monkeypatch.setattr(improvement_store, 'default_root', lambda: store.root)
    existing_engine = Engine(workspace=workspace, **SELECTION)
    assert existing_engine._improvement_guidance() == ''

    driver = tmp_path / 'checked_driver.py'
    driver.write_text(checked_driver())
    children, manifests, frames = [], [], []

    class CapturingWorker(JsonWorker):
        async def events(self):
            async for frame in super().events():
                frames.append(frame)
                yield frame

    async def factory(path):
        manifests.append(json.loads(Path(path).read_text()))
        program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', program, str(driver), str(path),
            cwd=str(Path(__file__).resolve().parents[1]), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=65537)
        children.append(child)
        return CapturingWorker(child)

    service = EvaluationsService(tmp_path / 'private-evaluations', worker_factory=factory, adoption_store=store)
    server = Server(workspace)
    server._evaluations = service
    server._improvement_store = store
    identity = server._session.copy()
    app = Starlette(routes=routes(server))

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                                    headers={'x-dream-token': 'fixture-token'}) as client:
            async def post(action, body):
                response = await client.post('/api/evaluations/' + action, json={**identity, **body})
                assert response.status_code == 200, response.text
                return response.json()

            async def adoption():
                response = await client.get('/api/evaluations/adoption',
                    params={**identity, 'selection': json.dumps(SELECTION)})
                assert response.status_code == 200, response.text
                return response.json()['adoption']

            preview = await post('preview', {'suite_id': 'improvement-files-v1', 'selection': SELECTION,
                'experiment': {'candidates': 1, 'repetitions': 1, 'compose': False},
                'limits': {'max_dispatches_per_case': 4, 'max_wall_seconds_per_case': 30}})
            assert not children, 'Preview must not start provider or worker activity.'
            start_body = {'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256'],
                          'request_id': 'start-once'}
            started = await post('start', start_body)
            run_id = started['run']['id']
            assert (await post('start', start_body))['run']['id'] == run_id
            async with asyncio.timeout(90):
                while True:
                    response = await client.get('/api/evaluations/status', params={**identity, 'run_id': run_id})
                    assert response.status_code == 200, response.text
                    run = response.json()['run']
                    if run['status'] in TERMINAL and service.tasks[run_id].done():
                        break
                    await asyncio.sleep(.025)
            stderr = [(await child.stderr.read()).decode()[-2000:] for child in children]
            assert run['status'] == 'completed', (run, stderr, frames)
            assert len(children) == len(run['cases']) == 13
            assert all(child.returncode == 0 for child in children), stderr
            assert not service.workers
            assert run['counts'] == {'total': 13, 'completed': 13, 'passed': 11, 'failed': 2}
            assert all(case['checks'][0]['passed'] for case in run['cases'])
            assert all('_completion' not in case for case in run['cases'])
            assert {(case['candidate_id'], case['fixture_id']) for case in run['cases']
                    if case['status'] == 'failed'} == {('baseline', 'csv')}
            assert run['experiment']['recommendation']['eligible']
            assert run['experiment']['recommendation']['candidate_id'] == 'candidate-1'
            assert run['usage'] == {'input_tokens': None, 'output_tokens': None, 'cost': None}
            assert len({manifest['execution_workspace'] for manifest in manifests}) == 13
            assert all(manifest['options']['mode'] == 'accept-edits' for manifest in manifests)
            assert all(GUIDANCE_MARKER not in json.dumps(manifest['plan']) for manifest in manifests)
            assert (await adoption())['active'] is None, 'An eligible result must never auto-adopt.'

            candidate = run['experiment']['candidates'][0]
            adopt_body = {'run_id': run_id, 'candidate_id': candidate['id'],
                          'bundle_sha256': candidate['bundle_sha256'], 'expected_revision': 0,
                          'request_id': 'approve-reviewed-candidate'}
            # The same recommendation cannot authorize changed or missing output bytes.
            heldout = next(case for case in run['cases'] if case.get('candidate_id') == 'candidate-1'
                           and case.get('split') == 'heldout' and case.get('fixture_id') == 'csv')
            output = service.root / run_id / heldout['id'] / 'workspace' / 'totals.json'
            saved = output.read_bytes()
            saved_mode = output.stat().st_mode & 0o777
            for replacement in (b'{"forged":true}', None):
                if replacement is None:
                    output.unlink()
                else:
                    output.write_bytes(replacement)
                try:
                    denied = await client.post('/api/evaluations/adopt', json={**identity, **adopt_body})
                    assert denied.status_code == 409, denied.text
                    assert 'evidence' in denied.text.lower() or 'artifact' in denied.text.lower()
                    state = await adoption()
                    assert state['revision'] == 0 and state['active'] is None
                finally:
                    output.write_bytes(saved)
                    output.chmod(saved_mode)

            for override, headers, expected in (
                ({'session_id': 'another-conversation'}, {}, 409),
                ({}, {'origin': 'https://unrelated.invalid'}, 403),
                ({}, {'x-dream-token': 'wrong-token'}, 401),
            ):
                denied = await client.post('/api/evaluations/adopt',
                    json={**identity, **adopt_body, **override}, headers=headers)
                assert denied.status_code == expected, denied.text
            accepted = (await post('adopt', adopt_body))['adoption']
            assert accepted['revision'] == 1
            assert accepted['active']['bundle'] == candidate['bundle']
            assert (await post('adopt', adopt_body))['adoption'] == accepted
            assert (await adoption())['revision'] == 1
            assert existing_engine._improvement_guidance() == ''
            new_engine = Engine(workspace=workspace, **SELECTION)
            guidance = new_engine._improvement_guidance()
            assert GUIDANCE_MARKER in guidance
            assert 'permissions' in guidance

            rollback_body = {'selection': SELECTION, 'expected_revision': 1, 'request_id': 'rollback-once'}
            rolled_back = (await post('rollback', rollback_body))['adoption']
            assert rolled_back['revision'] == 2 and rolled_back['active'] is None
            assert (await post('rollback', rollback_body))['adoption'] == rolled_back
            assert new_engine._improvement_guidance() == guidance
            assert Engine(workspace=workspace, **SELECTION)._improvement_guidance() == ''
            # Completed workspace history remains explicitly reviewable on return;
            # the old conversation cannot submit a stale request into the new one.
            previous_identity = dict(identity)
            server._session['session_id'] = 'returning-owner'
            identity['session_id'] = 'returning-owner'
            again = {**adopt_body, 'expected_revision': 2, 'request_id': 'returning-adoption'}
            stale = await client.post('/api/evaluations/adopt', json={**previous_identity, **again})
            assert stale.status_code == 409
            restored = (await post('adopt', again))['adoption']
            assert restored['revision'] == 3 and restored['runtime_compatible']
            assert restored['active']['bundle'] == candidate['bundle']
            final = (await post('rollback', {'selection': SELECTION, 'expected_revision': 3,
                'request_id': 'returning-rollback'}))['adoption']
            assert final['revision'] == 4 and final['active'] is None
            assert {p.relative_to(workspace): p.read_bytes() for p in workspace.rglob('*') if p.is_file()} == original
    finally:
        await service.close()
