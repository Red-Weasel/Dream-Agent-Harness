"""Model-free children verify experiment guidance and checked-output boundaries."""
import asyncio
import copy
import json
from pathlib import Path
import sys

import pytest

from dream.evaluations import AGENT_CASES, EvaluationsService, _grade_output
from dream.mission_runs import JsonWorker
from dream.missions import MissionError
from test_evaluation_worker import DRIVER
from test_evaluations import dispatch, finished, launch

GUIDANCE = {'prompt': 'SOLVER_ONLY_GUIDANCE_739: inspect the output.',
            'tool_guidance': 'Read the file after writing.', 'skills': 'Preserve exact decimals.'}
SELECTION = {'provider': 'codex', 'model': 'fixture', 'profile': 'balanced'}


@pytest.mark.asyncio
@pytest.mark.parametrize('wrong', [False, True])
async def test_guidance_reaches_actual_solver_not_reviewer_and_host_grade_wins(tmp_path, monkeypatch, wrong):
    script = DRIVER.replace("manifest=json.loads", "import traceback\nclass DebugProtocol(Protocol):\n def send(self,kind,data):\n  if kind=='error':traceback.print_exc()\n  return super().send(kind,data)\nProtocol=DebugProtocol\nmanifest=json.loads")
    script = script.replace("def backend(e,tools,authorize):", "def backend(e,tools,authorize):\n  assert 'SOLVER_ONLY_GUIDANCE_739' in e._assembled_system_prompt\n  assert e.control.mode == 'accept-edits'\n  assert 'web_search' not in {t.name for t in tools}")
    script = script.replace("async def ask(self,prompt):\n  await self.tools", "async def ask(self,prompt):\n  assert 'SOLVER_ONLY_GUIDANCE_739' not in prompt\n  await self.tools")
    script = script.replace("reviewer_factory=lambda settings,tools,*args:Reviewer(tools)", "reviewer_factory=lambda settings,tools,*args:reviewer(settings,tools,*args)")
    script = script.replace("asyncio.run(MissionRuntime", "def reviewer(settings,tools,*args):\n assert 'SOLVER_ONLY_GUIDANCE_739' not in repr(args)\n return Reviewer(tools)\nasyncio.run(MissionRuntime")
    driver = tmp_path / 'driver.py'
    driver.write_text(script)
    children, manifests, graded, frames = [], [], [], []

    class CapturingWorker(JsonWorker):
        async def events(self):
            async for frame in super().events():
                frames.append(frame)
                yield frame

    async def factory(path):
        manifests.append(json.loads(Path(path).read_text()))
        program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', program, str(driver), str(path),
            'wrong' if wrong else 'correct', cwd=str(Path(__file__).resolve().parents[1]),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=65537)
        children.append(child)
        return CapturingWorker(child)

    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)

    def grader(fixture_id, workspace, output):
        assert children[-1].returncode == 0
        graded.append(fixture_id)
        return _grade_output(fixture_id, workspace, output)

    async def one_case(run):
        fixture = {**AGENT_CASES[1], 'id': 'candidate-1-dev-csv', 'grader_id': 'csv'}
        run['cases'] = [{'id': fixture['id'], 'title': fixture['title'], 'status': 'pending', 'checks': [], 'artifacts': []}]
        await service._agent_case(run, run['cases'][0], fixture, guidance=GUIDANCE, grader=grader)

    monkeypatch.setattr(service, '_agents', one_case)
    try:
        run, _ = await launch(service, tmp_path, 'frontier-files-v1', selection=SELECTION,
            limits={'max_dispatches_per_case': 4, 'max_wall_seconds_per_case': 30})
        done = await finished(service, tmp_path, run['id'])
        errors = [frames, *[(await p.stderr.read()).decode()[-2000:] for p in children]]
        assert done['status'] == ('failed' if wrong else 'completed'), json.dumps(errors)
        assert done['cases'][0]['checks'][0]['passed'], json.dumps(errors)
        assert graded == ['csv']
        assert '_completion' not in done['cases'][0]
        assert service.live[run['id']]['cases'][0]['_completion']
        assert done['cases'][0]['checks'][1]['passed'] is (not wrong)
        manifest = manifests[0]
        assert manifest['evaluation_guidance'] == GUIDANCE
        assert 'SOLVER_ONLY_GUIDANCE_739' not in json.dumps(manifest['plan'])
        assert 'SOLVER_ONLY_GUIDANCE_739' not in json.dumps(manifest['options'])
        assert manifest['options']['mode'] == 'accept-edits'
        assert manifest['options']['concurrency'] == 1
        assert manifest['plan']['tasks'][0]['allowed_paths'] == ['totals.json']
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_forged_completion_never_calls_custom_grader(tmp_path, monkeypatch):
    async def factory(path):
        manifest = json.loads(Path(path).read_text())
        frame = {'kind': 'result', 'run_id': manifest['run_id'], 'seq': 1,
                 'data': {'status': 'done', 'accepted': True}}
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', 'print(' + repr(json.dumps(frame)) + ')',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        return JsonWorker(child)
    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)
    called = []
    async def one_case(run):
        run['cases'] = run['cases'][:1]
        await service._agent_case(run, run['cases'][0], AGENT_CASES[0], guidance=GUIDANCE,
            grader=lambda *args: called.append(args))
    monkeypatch.setattr(service, '_agents', one_case)
    try:
        run, _ = await launch(service, tmp_path, 'frontier-files-v1', selection=SELECTION)
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == 'failed' and not called
        assert done['cases'][0]['checks'] == [{'name': 'checked execution and independent review', 'passed': False}]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_stop_reaps_guided_child_and_never_grades(tmp_path, monkeypatch):
    entered = asyncio.Event()
    children, graded = [], []
    async def factory(path):
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import time;time.sleep(60)',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        children.append(child)
        entered.set()
        return JsonWorker(child)
    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)
    async def one_case(run):
        run['cases'] = run['cases'][:1]
        await service._agent_case(run, run['cases'][0], AGENT_CASES[0], guidance=GUIDANCE,
            grader=lambda *args: graded.append(args))
    monkeypatch.setattr(service, '_agents', one_case)
    try:
        run, _ = await launch(service, tmp_path, 'frontier-files-v1', selection=SELECTION)
        await asyncio.wait_for(entered.wait(), 5)
        await dispatch(service, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop'}, workspace=tmp_path)
        done = await finished(service, tmp_path, run['id'])
        assert done['status'] == 'stopped' and not graded
        assert children[0].returncode is not None and not service.workers
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_fixture_paths_are_validated_before_any_write(tmp_path):
    service = EvaluationsService(tmp_path / 'runs')
    try:
        for replacement in ({'id': '../outside'}, {'id': 'x' * 61}, {'output': '../escape'},
                            {'files': {'../escape': 'bad'}}):
            with pytest.raises(MissionError):
                service._manifest({'id': 'run'}, {**copy.deepcopy(AGENT_CASES[0]), **replacement})
        assert not (tmp_path / 'escape').exists()
        assert not (service.root / 'run').exists()
    finally:
        await service.close()


EXPERIMENT_DRIVER = r'''
import asyncio,csv,html,json,re,sys
from decimal import Decimal
from pathlib import Path
from dream.mission_worker import MissionBackend,MissionEngine,MissionRuntime,Protocol
from dream.core.backends.base import Event
manifest=json.loads(Path(sys.argv[1]).read_text())
workspace=Path(manifest['execution_workspace'])
output=manifest['plan']['tasks'][0]['allowed_paths'][0]
bundle={'prompt':'Check all boundary conditions and preserve exact decimal totals.', 'tool_guidance':'Read back each output.', 'skills':''}
class Backend(MissionBackend):
 async def connect(self):pass
 async def disconnect(self):pass
 async def ask(self,prompt):
  if output=='propose.json':
   text=json.dumps({'candidates':[{'label':'Exact checks','hypothesis':'Read back structured outputs for accuracy.','bundle':bundle}]})
   evidence=json.loads((workspace/'evidence.json').read_text())
   assert all(row.get('split')!='heldout' for row in evidence['development']['observations'])
   assert 'Willow' not in json.dumps(evidence)
  elif output.endswith('.py'):
   text=(workspace/output).read_text().replace(' > ',' >= ')
  elif output=='totals.json':
   rows=list(csv.DictReader((workspace/'sales.csv').read_text().splitlines()))
   totals={};excluded=0
   for row in rows:
    if not row['amount']:excluded+=1;continue
    totals[row['region']]=totals.get(row['region'],Decimal(0))+Decimal(row['amount'])
   value={'totals':{key:format(number,'.2f') for key,number in totals.items()},'rows':len(rows),'excluded':excluded}
   if not manifest.get('evaluation_guidance',{}).get('prompt'):value['totals']={}
   text=json.dumps(value)
  else:
   brief=(workspace/'brief.txt').read_text()
   project=re.search(r'Project: (.+)',brief)[1];deadline=re.search(r'Deadline: (.+)',brief)[1]
   metrics=re.search(r'Metrics: (.+)',brief)[1].split('; ')
   text='<html lang="en"><h1>'+html.escape(project)+'</h1><table><tr><th>Metric</th><th>Count</th></tr>'
   for metric in metrics:
    label,value=metric.rsplit(' ',1);text+='<tr><td>'+html.escape(label)+'</td><td>'+value+'</td></tr>'
   text+='</table><p>Delivery deadline: '+deadline+'</p></html>'
  for name,args in [('write_file',{'path':output,'text':text}),('write_progress',{'text':'Output written and inspected.'})]:
   value=await self._exec_tool(name,args)
   assert not value[1],value
  yield Event('assistant_done','STATUS: DONE')
class Reviewer:
 def __init__(self,tools):self.tools=tools
 async def connect(self):pass
 async def disconnect(self):pass
 async def ask(self,prompt):
  await self.tools[0].handler({'path':str(workspace/output)})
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
async def test_actual_experiment_proposes_probes_and_checks_heldout_without_adoption(tmp_path):
    driver = tmp_path / 'experiment_driver.py'
    driver.write_text(EXPERIMENT_DRIVER)
    children, manifests = [], []
    async def factory(path):
        manifests.append(json.loads(Path(path).read_text()))
        program = 'import runpy,sys;sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")'
        child = await asyncio.create_subprocess_exec(sys.executable, '-c', program, str(driver), str(path),
            cwd=str(Path(__file__).resolve().parents[1]), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=65537)
        children.append(child)
        return JsonWorker(child)
    service = EvaluationsService(tmp_path / 'runs', worker_factory=factory)
    try:
        run, request = await launch(service, tmp_path, 'improvement-files-v1', selection=SELECTION,
            experiment={'candidates': 1, 'repetitions': 1, 'compose': False},
            limits={'max_dispatches_per_case': 4, 'max_wall_seconds_per_case': 30})
        retry = await dispatch(service, 'start', request, workspace=tmp_path)
        assert retry['run']['id'] == run['id']
        async with asyncio.timeout(60):
            await asyncio.shield(service.tasks[run['id']])
        done = (await dispatch(service, 'status', {'run_id': run['id']}, workspace=tmp_path))['run']
        errors = [(await p.stderr.read()).decode()[-1000:] for p in children]
        assert done['status'] == 'completed', (done, errors)
        assert len(children) == len(done['cases']) == 13
        assert all(p.returncode == 0 for p in children)
        assert done['experiment']['stage'] == 'complete'
        assert done['counts']['passed'] == 11 and done['counts']['failed'] == 2
        assert all(case['checks'][0]['passed'] for case in done['cases'])
        assert done['experiment']['recommendation']['candidate_id'] == 'candidate-1'
        assert done['experiment']['recommendation']['eligible']
        assert done['usage']['cost'] is None
        assert len({m['execution_workspace'] for m in manifests}) == 13
        assert all(m['options']['mode'] == 'accept-edits' for m in manifests)
        assert service.adoption_store is None
        assert not (tmp_path / 'improvements').exists()
    finally:
        await service.close()
