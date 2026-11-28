"""HTTP -> durable registry -> real child/Engine/runner -> checked integration.

Only provider responses are scripted. No credentials, external endpoint, model,
owner process or owner database participates.
"""
import asyncio
from pathlib import Path
import sys

import httpx
import pytest
from starlette.applications import Starlette

from dream import config
from dream.gui.mission_run_routes import routes
from dream.mission_runs import JsonWorker, MissionRunService
from dream.missions import MissionService


DRIVER = '''
import asyncio,json,sys
from pathlib import Path
from dream.mission_worker import MissionBackend,MissionEngine,MissionRuntime,Protocol
from dream.core.backends.base import Event
from dream.core.task_checkpoints import current

manifest=json.loads(Path(sys.argv[1]).read_text())
class Backend(MissionBackend):
 async def connect(self): pass
 async def disconnect(self): pass
 async def ask(self,prompt):
  assert current() is not None
  for name,args in [('write_file',{'path':'result.txt','text':'checked output'}),
                    ('write_progress',{'text':'Saved the requested result in the isolated workspace.'})]:
   result=await self._exec_tool(name,args)
   assert result[1] is False,result
  yield Event('assistant_done','STATUS: DONE')
class Reviewer:
 def __init__(self,tools):self.tools=tools
 async def connect(self):pass
 async def disconnect(self):pass
 async def ask(self,prompt):
  await self.tools[0].handler({'path':str(Path(manifest['execution_workspace'])/'result.txt')})
  yield Event('assistant_done','VERDICT: PASS\\nGAPS: none')
def engine(m,c):
 def backend(e,tools,authorize):
  return Backend(provider=e.provider,model=e.model,tools=tools,
    system_prompt=e._assembled_system_prompt,permission_cb=authorize,profile=e.profile,
    discovery_mode='default',ask_tools=frozenset(t.name for t in tools))
 return MissionEngine(m,c,backend_factory=backend)
asyncio.run(MissionRuntime(manifest,Protocol(manifest['run_id']),engine_factory=engine,
 reviewer_factory=lambda settings,tools,*args:Reviewer(tools)).run())
'''


@pytest.mark.parametrize('diverged', [False, True])
async def test_real_child_checked_output_requires_explicit_current_integration(tmp_path, monkeypatch, diverged):
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'origin-missions.sqlite')
    workspace = tmp_path / 'source'
    workspace.mkdir()
    source = workspace / 'result.txt'
    source.write_text('owner uncommitted bytes')
    missions = MissionService(workspace)
    mission = missions.mutate('create', {'title': 'Build result', 'goal': 'Produce checked output'})
    mission = missions.mutate('task_add', {'mission_id': mission['id'],
        'expected_revision': mission['revision'], 'title': 'Write result'})
    driver = tmp_path / 'fixture-worker.py'
    driver.write_text(DRIVER)
    launched = []

    async def factory(manifest):
        # Script files stay outside the source snapshot and are fixed by this test.
        program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        process = await asyncio.create_subprocess_exec(sys.executable, '-c', program,
            str(driver), str(manifest), cwd=str(Path(__file__).resolve().parents[1]),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=65537)
        launched.append(process)
        return JsonWorker(process)

    service = MissionRunService(tmp_path / 'runs', worker_factory=factory)
    failures = []
    dispatch = service.dispatch

    async def observed_dispatch(*args, **kwargs):
        try:
            return await dispatch(*args, **kwargs)
        except Exception as exc:
            failures.append((type(exc).__name__, str(exc)))
            raise

    service.dispatch = observed_dispatch

    class Server:
        _session = {'workspace': str(workspace), 'session_id': 'chat-kept-usable'}
        _mission_runs = service

        def _workspace(self):
            return workspace

        def _authorized(self, request):
            return request.headers.get('x-dream-token') == 'fixture'

    identity = dict(Server._session)
    body = {**identity, 'mission_id': mission['id'], 'expected_revision': mission['revision'],
        'options': {'provider': 'codex', 'model': 'gpt-fixture', 'profile': 'balanced',
                    'effort': 'high', 'mode': 'accept-edits', 'max_dispatches': 4, 'max_wall_seconds': 60},
        'tasks': [{'task_id': mission['tasks'][0]['id'], 'allowed_paths': ['result.txt'],
                   'acceptance': [{'path': 'result.txt', 'text': 'checked output'}]}]}
    app = Starlette(routes=routes(Server()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                                headers={'x-dream-token': 'fixture'}) as client:
        try:
            preview = await client.post('/api/missions/run_preview', json=body)
            assert preview.status_code == 200, preview.text
            launch = {**body, 'request_id': 'launch-once', 'preview_id': preview.json()['preview_id'],
                      'plan_sha256': preview.json()['plan_sha256']}
            response = await client.post('/api/missions/run_start', json=launch)
            assert response.status_code == 200, response.text
            run_id = response.json()['run_id']
            retry = await client.post('/api/missions/run_start', json=launch)
            assert retry.json()['run_id'] == run_id and len(launched) == 1

            async def completion():
                while True:
                    response = await client.get('/api/missions/run_status', params={**identity, 'run_id': run_id})
                    assert response.status_code == 200, (response.text, failures)
                    run = response.json()['run']
                    if run['status'] not in {'starting', 'running', 'pausing', 'paused'}:
                        return run
                    await asyncio.sleep(.02)

            run = await asyncio.wait_for(completion(), 15)
            if run['status'] != 'accepted':
                await asyncio.wait_for(launched[0].wait(), 5)
                diagnostic = (await launched[0].stderr.read()).decode()[-2000:]
                pytest.fail(f'Fixture runtime not accepted: {run!r}; {diagnostic}')
            assert source.read_text() == 'owner uncommitted bytes'
            assert run['receipts'] and run['schedule_id']
            reviewed = await client.get('/api/missions/run_review', params={**identity, 'run_id': run_id})
            assert reviewed.status_code == 200, reviewed.text
            review = reviewed.json()['review']
            assert any(change['path'] == 'result.txt' for change in review['changes'])
            if diverged:
                source.write_text('new owner edit')
            integrated = await client.post('/api/missions/run_integrate', json={**identity,
                'mission_id': mission['id'], 'expected_revision': mission['revision'],
                'run_id': run_id, 'request_id': 'apply-reviewed', 'review_sha256': review['review_sha256']})
            assert integrated.status_code == (409 if diverged else 200), integrated.text
            assert source.read_text() == ('new owner edit' if diverged else 'checked output')
        finally:
            await service.close()
            assert all(process.returncode is not None for process in launched)
