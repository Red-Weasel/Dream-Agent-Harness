"""Actual parent/child execution, checked dependency deliveries and integration.

The fixture replaces model responses, not task claims, file tools, managed
receipts, command containment, parent/child protocols or completion verification.
"""
import asyncio
import json
import os
from pathlib import Path
import signal
import sys

import httpx
import pytest
from starlette.applications import Starlette

from dream import config
from dream.gui.mission_run_routes import routes
from dream.mission_runs import JsonWorker, MissionRunService, _process_ticks
from dream.missions import MissionService


SWARM_DRIVER = r'''
import asyncio,json,os,sys,time
from pathlib import Path
from dream.mission_runs import JsonWorker,_process_ticks
from dream.mission_worker import MissionBackend,MissionEngine,MissionRuntime,MissionPhaseRunner,Protocol
from dream.core.backends.base import Event
manifest=json.loads(Path(sys.argv[1]).read_text());mode=sys.argv[2];log=Path(sys.argv[3])
driver=Path(__file__).resolve();trusted=str(Path(__import__('dream').__file__).resolve().parent.parent)
def record(kind,task=None):
 with log.open('a') as stream:
  stream.write(json.dumps({'kind':kind,'task':task,'time':time.monotonic(),
   'role':manifest.get('swarm',{}).get('role','worker'),'run':manifest['run_id'],'pid':os.getpid(),
   'start_ticks':_process_ticks(os.getpid())})+'\n')
original_finish=MissionPhaseRunner._finish
def finish(self,status,message=''):
 if status not in ('done','stopped'):
  record('diagnostic',{'status':status,'message':message})
 return original_finish(self,status,message)
MissionPhaseRunner._finish=finish
class Reviewer:
 def __init__(self,tools,m):self.tools,self.manifest=tools,m
 async def connect(self):pass
 async def disconnect(self):pass
 async def ask(self,prompt):
  for task in self.manifest['plan']['tasks']:
   for p in task['acceptance']:
    await self.tools[0].handler({'path':str(Path(self.manifest['execution_workspace'])/p['path'])})
  yield Event('assistant_done','VERDICT: PASS\nGAPS: none')
def engine(m,c):
 def backend(e,tools,authorize):
  class Backend(MissionBackend):
   async def connect(self):self.fixture_stopped=asyncio.Event()
   async def disconnect(self):pass
   async def interrupt(self):self.fixture_stopped.set()
   async def ask(self,prompt):
    task=m['plan']['tasks'][e.phase_index()];tid=task['task_id'];record('begin',tid)
    await asyncio.sleep(.35)
    if 'wait for coordinator interruption' in task['goal'] and not m.get('resume') and m.get('swarm',{}).get('role')=='worker':
     record('holding',tid)
     await self.fixture_stopped.wait()
    if 'exercise team mailbox' in task['goal'] and m.get('swarm',{}).get('role')=='worker':
     result=await self._exec_tool('list_team_context',{});assert result[1] is False,result
     context=json.loads(result[0].split('\n',1)[1]);peers=context['tasks']
     own=context['your_claim']['task_ids'][0]
     peer=next(p['task_id'] for p in peers if p['task_id']!=own)
     note='Observed dependency detail from task '+str(own)
     result=await self._exec_tool('send_team_message',{'recipient_task_id':peer,'text':note,'message_id':'fixture-note'})
     assert result[1] is False,result
     for attempt in range(100):
      result=await self._exec_tool('read_team_messages',{});assert result[1] is False,result
      messages=json.loads(result[0].split('\n',1)[1])['messages']
      if messages:break
      await asyncio.sleep(.02)
     assert messages and messages[0]['sender_task_id']==peer and messages[0]['authority']=='advisory',messages
     record('message',tid)
    if 'requires alpha.txt' in task['goal']:
     result=await self._exec_tool('read_file',{'path':'alpha.txt'})
     assert result[1] is False and 'alpha' in result[0],result
    writable='write_file' in self.tools_by_name
    for p in task['acceptance']:
     name='write_file' if writable else 'read_file'
     args={'path':p['path'],'text':p.get('text','fixture result')} if writable else {'path':p['path']}
     result=await self._exec_tool(name,args);assert result[1] is False,result
    if 'exercise permission' in task['goal'] and m.get('swarm',{}).get('role')=='worker':
     result=await self._exec_tool('run_bash',{'command':'printf permission-fixture','timeout':5})
     if 'permission allow' in task['goal']:assert result[1] is False,result
     else:assert result[1] is True,result
     record('permission',tid)
    result=await self._exec_tool('write_progress',{'text':'Inspected the assigned outputs and acceptance criteria. Advisory findings: none.'})
    assert result[1] is False,result
    record('end',tid)
    yield Event('assistant_done','STATUS: DONE')
  return Backend(provider=e.provider,model=e.model,tools=tools,
   system_prompt=e._assembled_system_prompt,permission_cb=authorize,profile=e.profile,
   discovery_mode='default',ask_tools=frozenset(t.name for t in tools))
 return MissionEngine(m,c,backend_factory=backend)
async def main():
 import dream.mission_worker as worker_module
 import dream.mission_swarm_worker as swarm_module
 if mode=='child':
  worker_module.MissionRuntime=lambda m,p:MissionRuntime(m,p,engine_factory=engine,
   reviewer_factory=lambda settings,tools,*args:Reviewer(tools,manifest))
 else:
  from dream.mission_swarm_worker import SwarmRuntime
  async def launch(path):
   program='import runpy,sys;sys.path.insert(0,'+repr(trusted)+');sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
   child=await asyncio.create_subprocess_exec(sys.executable,'-I','-c',program,str(driver),str(path),'child',str(log),
    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=65537)
   return JsonWorker(child)
  swarm_module.SwarmRuntime=lambda m,p:SwarmRuntime(m,p,child_launcher=launch)
 await worker_module.serve(manifest)
asyncio.run(main())
'''


@pytest.mark.parametrize('scenario', ['parallel', 'dependency', 'conflict', 'captain', 'mailbox', 'allow', 'deny', 'crash'])
async def test_http_swarm_real_children_and_checked_combination(tmp_path, monkeypatch, scenario):
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'missions.sqlite')
    workspace = tmp_path / 'source'
    workspace.mkdir()
    (workspace / 'owner.txt').write_text('preserve dirty input')
    missions = MissionService(workspace)
    mission = missions.mutate('create', {'title': 'Checked swarm', 'goal': 'Produce combined checked files'})
    task_ids = []
    for index in range(2):
        task = {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                'title': 'Produce alpha' if index == 0 else 'Produce beta'}
        if index == 1 and scenario in {'dependency', 'crash'}:
            task.update(depends_on=[task_ids[0]], notes='requires alpha.txt before creating beta')
            if scenario == 'crash':
                task['notes'] += '; wait for coordinator interruption'
        if scenario == 'mailbox':
            task['notes'] = 'exercise team mailbox before producing the assigned output'
        if scenario in {'allow', 'deny'}:
            task['notes'] = 'exercise permission ' + scenario
        mission = missions.mutate('task_add', task)
        task_ids.append(mission['tasks'][-1]['id'])
    selected = []
    for index, task_id in enumerate(task_ids):
        path = 'shared.txt' if scenario == 'conflict' else ('alpha.txt' if index == 0 else 'beta.txt')
        selected.append({'task_id': task_id, 'allowed_paths': [path],
                         'acceptance': [{'path': path, 'text': 'alpha' if index == 0 else 'beta'}]})
    options = {'provider': 'codex', 'model': 'fixture-model', 'profile': 'balanced', 'effort': 'high',
               'mode': 'accept-edits', 'strategy': 'swarm', 'concurrency': 2,
               'per_provider_limit': 2, 'max_dispatches': 24, 'max_wall_seconds': 120}
    if scenario == 'captain':
        options['captains'] = [{'id': 'review-team', 'task_ids': task_ids, 'provider': 'codex',
                                'model': 'fixture-model', 'profile': 'balanced', 'effort': 'high'}]
    driver, log = tmp_path / 'fixture-swarm.py', tmp_path / 'timing.jsonl'
    driver.write_text(SWARM_DRIVER)
    processes = []
    trusted = str(Path(__file__).resolve().parents[1])

    async def factory(manifest):
        program = 'import runpy,sys;sys.path.insert(0,' + repr(trusted) + ');sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', program,
            str(driver), str(manifest), 'parent', str(log), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=65537)
        processes.append(process)
        return JsonWorker(process)

    service = MissionRunService(tmp_path / 'runs', worker_factory=factory)

    class Server:
        _session = {'workspace': str(workspace), 'session_id': 'unrelated-chat'}
        _mission_runs = service

        def _workspace(self):
            return workspace

        def _authorized(self, request):
            return request.headers.get('x-dream-token') == 'fixture'

    identity = dict(Server._session)
    body = {**identity, 'mission_id': mission['id'], 'expected_revision': mission['revision'],
            'tasks': selected, 'options': options}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=routes(Server()))),
        base_url='http://testserver', headers={'x-dream-token': 'fixture'}) as client:
        try:
            preview = await client.post('/api/missions/run_preview', json=body)
            assert preview.status_code == 200, preview.text
            started = await client.post('/api/missions/run_start', json={**body, 'request_id': 'start',
                'preview_id': preview.json()['preview_id'], 'plan_sha256': preview.json()['plan_sha256']})
            assert started.status_code == 200, started.text
            run_id = started.json()['run_id']

            async def terminal():
                answered = set()
                while True:
                    status = await client.get('/api/missions/run_status', params={**identity, 'run_id': run_id})
                    assert status.status_code == 200, status.text
                    run = status.json()['run']
                    for permission in run.get('permissions', []):
                        permission_id = permission.get('permission_id') or permission.get('request_id')
                        if permission_id not in answered:
                            decision = await client.post('/api/missions/run_permission', json={**body,
                                'run_id': run_id, 'request_id': 'permission-' + str(len(answered)),
                                'permission_id': permission_id,
                                'decision': 'allow' if scenario == 'allow' else 'deny'})
                            assert decision.status_code == 200, decision.text
                            answered.add(permission_id)
                    if run['status'] not in {'preparing', 'starting', 'running', 'pausing', 'paused'}:
                        return run
                    await asyncio.sleep(.025)

            if scenario == 'crash':
                async def holding():
                    while not log.exists() or not any(json.loads(line)['kind'] == 'holding' for line in log.read_text().splitlines()):
                        await asyncio.sleep(.025)
                await asyncio.wait_for(holding(), 15)
                processes[0].kill()  # Only the coordinator spawned by this fixture.
                await asyncio.wait_for(processes[0].wait(), 5)
                interrupted = await asyncio.wait_for(terminal(), 5)
                assert interrupted['status'] in {'interrupted', 'needs_attention'}, interrupted

                async def children_gone():
                    identities = {(r['pid'], r['start_ticks']) for r in map(json.loads, log.read_text().splitlines())}
                    while True:
                        alive = []
                        for pid, ticks in identities:
                            if _process_ticks(pid) != ticks:
                                continue
                            try:
                                state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
                                if state != 'Z':
                                    alive.append(pid)
                            except FileNotFoundError:
                                pass
                        if not alive:
                            return
                        await asyncio.sleep(.025)
                await asyncio.wait_for(children_gone(), 10)
                status = await client.get('/api/missions/run_status', params={**identity, 'run_id': run_id})
                saved = status.json()['run']['recovery']
                assert saved['available'], saved
                resumed = await client.post('/api/missions/run_resume', json={**body, 'run_id': run_id,
                    'request_id': 'resume-crashed-coordinator', 'note': 'Reviewed the isolated worker journals after fixture coordinator crash.',
                    'reconciled_actions': {r['id']: 'Inspected fixture effect.' for r in saved['actions']},
                    'reconciled_checks': {r['id']: 'Inspected fixture check.' for r in saved['checks']}})
                assert resumed.status_code == 200, resumed.text
            run = await asyncio.wait_for(terminal(), 30)
            assert not (workspace / 'alpha.txt').exists()
            assert not (workspace / 'shared.txt').exists()
            assert (workspace / 'owner.txt').read_text() == 'preserve dirty input'
            if scenario == 'conflict':
                assert run['status'] == 'needs_attention', run
                refused = await client.post('/api/missions/run_integrate', json={**body,
                    'run_id': run_id, 'request_id': 'no-apply', 'review_sha256': 'forged'})
                assert refused.status_code == 409
            else:
                if run['status'] != 'accepted':
                    await asyncio.wait_for(processes[0].wait(), 5)
                    diagnostic = (await processes[0].stderr.read()).decode()[-1500:]
                    summary = {key: run.get(key) for key in ('status', 'reason', 'result')}
                    summary['events'] = run.get('events', [])[-3:]
                    pytest.fail(f'Swarm not accepted: {summary!r}; {diagnostic}')
                assert run['receipts']
                review = await client.get('/api/missions/run_review', params={**identity, 'run_id': run_id})
                applied = await client.post('/api/missions/run_integrate', json={**body, 'run_id': run_id,
                    'request_id': 'apply', 'review_sha256': review.json()['review']['review_sha256']})
                assert applied.status_code == 200, applied.text
                assert (workspace / 'alpha.txt').read_text() == 'alpha'
                assert (workspace / 'beta.txt').read_text() == 'beta'
            records = [json.loads(line) for line in log.read_text().splitlines()]
            workers = [r for r in records if r['role'] == 'worker']
            assert {r['task'] for r in workers if r['kind'] == 'begin'} == set(task_ids)
            if scenario == 'parallel':
                starts = [r['time'] for r in workers if r['kind'] == 'begin']
                ends = [r['time'] for r in workers if r['kind'] == 'end']
                assert max(starts) < min(ends), 'independent workers did not execute concurrently'
            if scenario == 'dependency':
                end = next(r['time'] for r in workers if r['task'] == task_ids[0] and r['kind'] == 'end')
                begin = next(r['time'] for r in workers if r['task'] == task_ids[1] and r['kind'] == 'begin')
                assert end < begin
            if scenario == 'captain':
                assert any(r['role'] == 'captain' for r in records)
            if scenario == 'mailbox':
                assert {r['task'] for r in workers if r['kind'] == 'message'} == set(task_ids)
            if scenario == 'crash':
                assert sum(r['kind'] == 'begin' and r['task'] == task_ids[0] for r in workers) == 1
                assert sum(r['kind'] == 'begin' and r['task'] == task_ids[1] for r in workers) == 2
            if scenario in {'allow', 'deny'}:
                assert {r['task'] for r in workers if r['kind'] == 'permission'} == set(task_ids)
                assert run['permissions'] == []
            assert any(r['role'] == 'final' for r in records) == (scenario != 'conflict')
        finally:
            await service.close()
            assert all(process.returncode is not None for process in processes)
            if log.exists():
                # A failed crash assertion must not leave its disposable child
                # fixture running. PID plus start time excludes unrelated reuse.
                for record in map(json.loads, log.read_text().splitlines()):
                    if _process_ticks(record['pid']) == record['start_ticks']:
                        try:
                            os.kill(record['pid'], signal.SIGKILL)
                        except ProcessLookupError:
                            pass
