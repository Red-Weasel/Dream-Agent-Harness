"""Real frontier runtime/receipts with scripted responses, never paid inference."""
import asyncio
import json
from pathlib import Path
import sys

import pytest

from dream.evaluations import EvaluationsService
from dream.mission_runs import JsonWorker
from test_evaluations import dispatch, finished, launch


DRIVER = r'''
import asyncio,json,sys
from pathlib import Path
from dream.mission_worker import MissionBackend,MissionEngine,MissionRuntime,Protocol
from dream.core.backends.base import Event
from dream.core.task_checkpoints import current
manifest=json.loads(Path(sys.argv[1]).read_text())
output=manifest['plan']['tasks'][0]['allowed_paths'][0]
answers={
 'shipping.py':'def shipping(total):\n    return 0 if total >= 50 else 5\n',
 'totals.json':'{"totals":{"North, Central":"12.30","South":"20.00"},"rows":4,"excluded":1}',
 'report.html':'<!doctype html><html lang="en"><head><title>Cedar</title></head><body><h1>Cedar</h1><table><tr><th>Metric</th><th>Count</th></tr><tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr></table><p>Delivery deadline: 2026-11-15</p></body></html>'}
if sys.argv[2]=='wrong' and output=='totals.json':answers[output]='{"totals":{},"rows":0,"excluded":0}'
if sys.argv[2]=='html' and output=='report.html':answers[output]='<html lang="en"><h1>Cedar</h1><table><tr><th>Unrelated</th><th>Count</th></tr><tr><td>Something</td><td>312</td></tr></table><p>Completed 12 Remaining 3 deadline 2026-11-15</p></html>'
class Backend(MissionBackend):
 async def connect(self):pass
 async def disconnect(self):pass
 async def ask(self,prompt):
  assert current() is not None
  for name,args in [('write_file',{'path':output,'text':answers[output]}),('write_progress',{'text':'Saved requested isolated output.'})]:
   result=await self._exec_tool(name,args)
   assert result[1] is False,result
  yield Event('assistant_done','STATUS: DONE')
class Reviewer:
 def __init__(self,tools):self.tools=tools
 async def connect(self):pass
 async def disconnect(self):pass
 async def ask(self,prompt):
  await self.tools[0].handler({'path':str(Path(manifest['execution_workspace'])/output)})
  yield Event('assistant_done','VERDICT: PASS\nGAPS: none')
def engine(m,c):
 def backend(e,tools,authorize):
  return Backend(provider=e.provider,model=e.model,tools=tools,system_prompt=e._assembled_system_prompt,
   permission_cb=authorize,profile=e.profile,discovery_mode='default',ask_tools=frozenset(t.name for t in tools))
 return MissionEngine(m,c,backend_factory=backend)
asyncio.run(MissionRuntime(manifest,Protocol(manifest['run_id']),engine_factory=engine,
 reviewer_factory=lambda settings,tools,*args:Reviewer(tools)).run())
'''


@pytest.mark.asyncio
@pytest.mark.parametrize('wrong', [False, True, 'html'])
async def test_actual_child_checked_evidence_plus_hidden_host_grading(tmp_path, wrong):
    driver = tmp_path / 'driver.py'
    driver.write_text(DRIVER)
    children = []
    manifests = []
    async def factory(path):
        manifests.append(json.loads(Path(path).read_text()))
        program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', program, str(driver), str(path),
            'html' if wrong == 'html' else 'wrong' if wrong else 'correct', cwd=str(Path(__file__).resolve().parents[1]),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=65537)
        children.append(child)
        return JsonWorker(child)
    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)
    try:
        run, _ = await launch(service, tmp_path, 'frontier-files-v1',
            selection={'provider': 'codex', 'model': 'fixture', 'profile': 'balanced'},
            limits={'max_dispatches_per_case': 4, 'max_wall_seconds_per_case': 30})
        done = await finished(service, tmp_path, run['id'])
        errors = [(await p.stderr.read()).decode()[-1500:] for p in children]
        assert done['counts']['passed'] == (2 if wrong else 3), (done, errors)
        assert done['status'] == ('failed' if wrong else 'completed'), (done, errors)
        assert all(p.returncode == 0 for p in children)
        assert all(c['evidence']['completion_sha256'] for c in done['cases'])
        assert all(c['checks'][0]['passed'] for c in done['cases'])
        assert all(c['artifacts'][0]['sha256'] for c in done['cases'])
        assert len(manifests) == 3
        assert len({m['execution_workspace'] for m in manifests}) == 3
        assert all('12.30' not in json.dumps(m) for m in manifests)
        assert done['usage']['cost'] is None
        if wrong:
            assert not done['cases'][2 if wrong == 'html' else 1]['checks'][1 if wrong is True else 2]['passed']
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_immediate_stop_before_first_task_step_is_terminal(tmp_path):
    service = EvaluationsService(tmp_path / 'runs')
    try:
        run, _ = await launch(service, tmp_path)
        await dispatch(service, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop-now'}, workspace=tmp_path)
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == 'stopped' and done['counts']['completed'] == 0
        assert not service.workers
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_cancel_during_owned_worker_start_closes_child(tmp_path):
    service = EvaluationsService(tmp_path / 'runs')
    started, release = asyncio.Event(), asyncio.Event()
    class Child:
        closed = False
        async def close(self):
            self.closed = True
    child = Child()
    async def factory(_):
        started.set()
        await release.wait()
        return child
    try:
        task = asyncio.create_task(service._launch_worker(factory, None))
        await started.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert child.closed
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_agent_pause_at_case_boundary_and_resume(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def factory(path):
        manifest = json.loads(Path(path).read_text())
        calls.append(manifest)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        # A child claiming success without checked receipts must fail, not spoof a pass.
        frame = {'kind': 'result', 'run_id': manifest['run_id'], 'seq': 1,
                 'data': {'status': 'done', 'accepted': True}}
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', 'print(' + repr(json.dumps(frame)) + ')',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        return JsonWorker(child, manifest['run_id'])
    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)
    try:
        run, _ = await launch(service, tmp_path, 'frontier-files-v1',
            selection={'provider': 'codex', 'model': 'fixture', 'profile': 'balanced'})
        await asyncio.wait_for(entered.wait(), 5)
        response = await dispatch(service, 'control', {'run_id': run['id'], 'action': 'pause', 'request_id': 'pause'}, workspace=tmp_path)
        assert response['run']['pause_requested']
        release.set()
        async with asyncio.timeout(5):
            while (state := (await dispatch(service, 'status', {'run_id': run['id']}, workspace=tmp_path))['run'])['status'] != 'paused':
                await asyncio.sleep(.01)
        assert len(calls) == 1 and state['counts']['passed'] == 0
        assert state['capabilities']['resume']
        await dispatch(service, 'control', {'run_id': run['id'], 'action': 'resume', 'request_id': 'resume'}, workspace=tmp_path)
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == 'failed' and done['counts']['failed'] == 3 and len(calls) == 3
    finally:
        release.set()
        await service.close()


@pytest.mark.asyncio
async def test_training_monitor_real_append_pause_resume_stop(tmp_path):
    source = tmp_path / 'metrics.jsonl'
    source.write_text('{"step":1,"loss":0.5,"private":"do-not-expose"}\n')
    service = EvaluationsService(tmp_path / 'runs')
    try:
        run, _ = await launch(service, tmp_path, 'training-log', source={'path': source.name})
        async with asyncio.timeout(5):
            while not (state := (await dispatch(service, 'status', {'run_id': run['id']}, workspace=tmp_path))['run'])['training']['points']:
                await asyncio.sleep(.01)
        assert state['training']['points'] == [{'step': 1, 'loss': 0.5}]
        assert 'do-not-expose' not in json.dumps(state)
        assert state['control_scope'] == 'monitor' and state['counts']['total'] == 0
        await dispatch(service, 'control', {'run_id': run['id'], 'action': 'pause', 'request_id': 'pause'}, workspace=tmp_path)
        async with asyncio.timeout(5):
            while (await dispatch(service, 'status', {'run_id': run['id']}, workspace=tmp_path))['run']['status'] != 'paused':
                await asyncio.sleep(.01)
        with source.open('a') as stream:
            stream.write('{"step":2,"reward":1.5}\n{"event":"completed"}\n')
        await asyncio.sleep(.6)
        assert len(service.live[run['id']]['training']['points']) == 1
        await dispatch(service, 'control', {'run_id': run['id'], 'action': 'resume', 'request_id': 'resume'}, workspace=tmp_path)
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == 'completed'
        assert done['training']['points'][-1] == {'step': 2, 'reward': 1.5}
        assert 'private' in source.read_text()  # Monitor never rewrites producer data.
        assert not service._compare(service.live[run['id']], service.live[run['id']])['compatible']
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_native_terminal_status_waits_for_owned_child_cleanup(tmp_path, monkeypatch, failure):
    service = EvaluationsService(tmp_path / 'runs')
    entered, finish, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    class DrainingWorker:
        async def close(self):
            entered.set()
            await finish.wait()
    worker = DrainingWorker()
    async def software(run):
        service.workers[run['id']] = worker
        started.set()
        if failure:
            raise ValueError('fixture failure')
        await asyncio.Event().wait()
    monkeypatch.setattr(service, '_software', software)
    try:
        run, _ = await launch(service, tmp_path)
        await asyncio.wait_for(started.wait(), 5)
        if not failure:
            await dispatch(service, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop'}, workspace=tmp_path)
        await asyncio.wait_for(entered.wait(), 5)
        state = (await dispatch(service, 'status', {'run_id': run['id']}, workspace=tmp_path))['run']
        assert state['status'] == 'stopping'
        assert not any(e['kind'] in {'stopped', 'failed'} for e in state['events'])
        finish.set()
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == ('failed' if failure else 'stopped')
    finally:
        finish.set()
        await service.close()
