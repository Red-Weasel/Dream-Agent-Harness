"""Explicit agent roles with scripted dispatch only, no providers or models."""
import asyncio
from uuid import uuid4

import httpx
import pytest

from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.dream_agents import AgentRuntime, DefinitionStore, DEFAULTS

# The ready-made agent these tests save, arm and run (its place in DEFAULTS is not part of any contract).
RESEARCHER = next(d for d in DEFAULTS if d['id'] == 'researcher')
from dream.gui.server import StudioServer


def launch(action='run', **extra):
    return {'action':action, 'id':'researcher', 'revision':0, 'session_id':'session-a', 'request_id':uuid4().hex, **extra}


@pytest.fixture
def runtime(tmp_path):
    calls = []
    session = {'session_id': 'session-a'}
    async def dispatch(payload):
        calls.append(payload)
        if payload['action'] == 'agent_status':
            return {'main_available': True, 'busy': False}
        if payload['action'] == 'session_agent_start':
            return {'run_id': payload['run_id'], 'session_id':payload['session_id'], 'state': 'running'}
        if payload['action'] == 'session_agent_status':
            return {'runs': [{'run_id': c['run_id'], 'session_id':c['session_id'], 'state': 'running'} for c in calls if c['action'] == 'session_agent_start']}
        if payload['action'] == 'session_agent_stop':
            return {'state': 'stopped'}
        if payload['action'] == 'dream_agent_work_stop':
            return {'stopped': True}
    instance = AgentRuntime(EventBus(), session=lambda: session, dispatch=dispatch, store=DefinitionStore(tmp_path/'agents.json'))
    return instance, calls, session


async def tick():
    for _ in range(20):
        await asyncio.sleep(.002)


@pytest.mark.asyncio
async def test_save_select_read_never_launch_and_revision_conflicts(runtime):
    agent, calls, _ = runtime
    definition = {**RESEARCHER, 'name':'My researcher'}
    result = await agent.control({'action':'save','revision':0,'definition':definition})
    assert result['revision'] == 1 and calls == []
    await agent.status()
    # A read starts nothing. It does ask the session which helpers it has (DREAM-805: the panel lists every
    # helper of the conversation, not only the ones started from it), and that look is all it asks.
    assert [call['action'] for call in calls] == ['session_agent_status']
    with pytest.raises(ValueError, match='changed'):
        await agent.control({'action':'save','revision':0,'definition':definition})
    # DREAM-780: an edited agent keeps its place in the list (the Agents page must not reshuffle on save)
    saved = (await agent.status())['definitions']
    place = [d['id'] for d in DEFAULTS].index('researcher')
    assert saved[place]['id'] == 'researcher' and saved[place]['name'] == 'My researcher'
    await agent.close()


@pytest.mark.asyncio
async def test_run_retry_only_once_independent_concurrency_and_scoped_cancel(runtime):
    agent, calls, _ = runtime
    request = launch()
    await agent.control(request)
    await tick()
    await agent.control(request)
    assert sum(c['action']=='session_agent_start' for c in calls) == 1
    second = launch(id='designer')
    await agent.control(second)
    await tick()
    assert agent.runs[second['request_id']]['state'] == 'running'
    await agent.control({'action':'stop','run_id':request['request_id'],'session_id':'session-a'})
    assert agent.runs[request['request_id']]['state'] == 'stopped'
    assert any(c['action']=='session_agent_stop' and c['run_id']==request['request_id'] for c in calls)
    assert agent.runs[second['request_id']]['state']=='running'
    assert not any(c['action'] in {'agent_review','agent_work','bench_start'} for c in calls)
    await agent.close()


async def test_stop_reaches_real_agent_after_cached_completion_and_new_followup(runtime):
    agent, calls, _ = runtime
    request = launch()
    await agent.control(request)
    await tick()
    row = agent.runs[request['request_id']]
    assert row.get('_agent')
    # A follow-up can already be running in BotHost before the UI status poll.
    row['state'] = 'completed'
    await agent.stop(request['request_id'])
    assert any(c['action'] == 'session_agent_stop' and c['run_id'] == request['request_id'] for c in calls)
    assert row['state'] == 'stopped'
    await agent.close()


@pytest.mark.asyncio
async def test_arm_only_fresh_success_event_once_not_display_replay(runtime):
    agent, calls, _ = runtime
    await agent.control({'action':'save','revision':0,'definition':{**RESEARCHER,'trigger':'after-next-lead-once'}})
    request = {**launch('arm'), 'revision':1}
    await agent.control(request)
    for kind,data in [('turn_end',{}),('result',{'subtype':'success'}),('history',{'events':[]}),
                      ('dream_lead_completed',{'session_id':'stale','generation':1})]:
        agent.bus.publish(Event(kind,data))
    await tick()
    assert not any(c['action']=='session_agent_start' for c in calls)
    agent.bus.publish(Event('dream_lead_completed',{'session_id':'session-a','generation':1}))
    await tick()
    agent.bus.publish(Event('dream_lead_completed',{'session_id':'session-a','generation':1}))
    agent.bus.publish(Event('turn_end',{}))
    await tick()
    assert sum(c['action']=='session_agent_start' for c in calls) == 1
    await agent.close()


@pytest.mark.asyncio
async def test_session_change_and_disconnect_disarm_no_replay(runtime):
    agent, calls, session = runtime
    await agent.control({'action':'save','revision':0,'definition':{**RESEARCHER,'trigger':'after-next-lead-once'}})
    request = {**launch('arm'), 'revision':1}
    await agent.control(request)
    session['session_id'] = 'new'
    assert (await agent.status())['runs'][0]['state'] == 'stale'
    session['session_id'] = 'session-a'
    request = {**launch('arm'), 'revision':1}
    await agent.control(request)
    await agent.disconnect()
    agent.bus.publish(Event('dream_lead_completed',{'session_id':'session-a','generation':1}))
    await tick()
    assert not any(c['action']=='session_agent_start' for c in calls)
    restored = AgentRuntime(agent.bus, session=lambda:session, dispatch=agent.dispatch, store=agent.store)
    assert (await restored.status())['runs'] == []
    await restored.close()
    await agent.close()


@pytest.mark.parametrize('changes', [{'session_id':'other'},{'request_id':'bad'}, {'revision':True}, {'surprise':1}, {'id':'missing'}])
@pytest.mark.asyncio
async def test_malformed_admission_has_no_dispatch(runtime, changes):
    agent, calls, _ = runtime
    with pytest.raises(ValueError):
        await agent.control({**launch(), **changes})
    assert not any(c['action']=='session_agent_start' for c in calls)
    await agent.close()


@pytest.mark.asyncio
async def test_bench_errors_report_actual_outcome(runtime):
    agent, _, _ = runtime
    request=launch()
    await agent.control(request)
    await tick()
    agent.bus.publish(Event('session_agent_activity',{'run_id':request['request_id'],'session_id':'session-a','revision':2,'state':'failed','error':'synthetic failure'}))
    await tick()
    row=(await agent.status())['runs'][0]
    assert row['state']=='failed' and row['error']=='synthetic failure'
    await agent.close()


def test_invalid_store_not_overwritten(tmp_path):
    store=DefinitionStore(tmp_path/'agents.json')
    store.path.write_text('{bad')
    with pytest.raises(ValueError):
        store.change({'action':'save','revision':0,'definition':RESEARCHER})
    assert store.path.read_text()=='{bad'


@pytest.mark.asyncio
async def test_http_token_origin_size_and_unavailable_execution(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_AGENTS_PATH',str(tmp_path/'roles.json'))
    from dream.gui import analytics
    monkeypatch.setattr(analytics,'status',lambda: {'version':1,'rows':[]})
    server=StudioServer(EventBus(),session={'session_id':'session-a'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://127.0.0.1') as client:
        assert (await client.get('/api/dream-agents')).status_code==401
        assert (await client.get('/api/analytics')).status_code==401
        headers={'x-dream-token':server.token}
        assert (await client.get('/api/analytics',headers=headers)).status_code==200
        assert (await client.get('/api/dream-agents',headers=headers)).json()['available'] is False
        assert (await client.post('/api/dream-agents',headers=headers,json=launch())).status_code==400
        assert (await client.post('/api/dream-agents',headers={**headers,'origin':'https://evil.invalid'},json=launch())).status_code==403
        assert (await client.post('/api/dream-agents',headers=headers,content='x'*32769)).status_code==413
        assert (await client.post('/api/dream-agents?token='+server.token,json=launch())).status_code==401
        assert (await client.post('/api/dream-agents',headers=headers,json=[])).status_code==400
    await server.stop()


@pytest.mark.asyncio
async def test_queued_old_completion_cannot_consume_new_arm(runtime):
    agent,calls,session=runtime
    session['lead_completed_generation']=5
    await agent.control({'action':'save','revision':0,'definition':{**RESEARCHER,'trigger':'after-next-lead-once'}})
    await agent.control({**launch('arm'),'revision':1})
    agent.bus.publish(Event('dream_lead_completed',{'session_id':'session-a','generation':5}))
    await tick()
    assert not any(c['action']=='session_agent_start' for c in calls)
    agent.bus.publish(Event('dream_lead_completed',{'session_id':'session-a','generation':6}))
    await tick()
    assert sum(c['action']=='session_agent_start' for c in calls)==1
    await agent.close()


@pytest.mark.asyncio
async def test_dropped_event_disarms_instead_of_guessing(runtime):
    agent,calls,_=runtime
    await agent.control({'action':'save','revision':0,'definition':{**RESEARCHER,'trigger':'after-next-lead-once'}})
    await agent.control({**launch('arm'),'revision':1})
    await tick()
    agent.subscription.dropped+=1
    agent.bus.publish(Event('dream_lead_completed',{'session_id':'session-a','generation':1}))
    await tick()
    assert (await agent.status())['runs'][0]['state']=='unknown'
    assert not any(c['action']=='session_agent_start' for c in calls)
    await agent.close()


@pytest.mark.asyncio
async def test_busy_lead_does_not_force_model_swap_and_unknown_dispatch_is_not_retried(runtime):
    agent,calls,_=runtime
    original=agent.dispatch
    async def busy(payload):
        if payload['action']=='agent_status':
            return {'main_available':True,'busy':True}
        return await original(payload)
    agent.dispatch=busy
    first=launch()
    await agent.control(first)
    await tick()
    assert agent.runs[first['request_id']]['state']=='running'
    await agent.stop(first['request_id'])
    async def uncertain(payload):
        if payload['action']=='agent_status':
            return {'main_available':True,'busy':False}
        raise RuntimeError('private internals')
    agent.dispatch=uncertain
    await agent.control(launch())
    await tick()
    row=(await agent.status())['runs'][-1]
    assert row['state']=='unknown' and 'private internals' not in row['error']
    await agent.close()


@pytest.mark.asyncio
async def test_workspace_dispatch_uses_existing_gate_and_scoped_stop(runtime):
    agent,calls,_=runtime
    await agent.control({'action':'save','revision':0,'definition':{**RESEARCHER,'mode':'work'}})
    entered=asyncio.Event()
    async def dispatch(payload):
        calls.append(payload)
        if payload['action']=='agent_status':
            return {'main_available':True,'busy':False}
        if payload['action']=='session_agent_start':
            entered.set()
            await asyncio.Event().wait()
        if payload['action']=='session_agent_stop':
            return {'stopped':True}
    agent.dispatch=dispatch
    request={**launch(),'revision':1}
    await agent.control(request)
    await asyncio.wait_for(entered.wait(),1)
    await agent.control({'action':'stop','run_id':request['request_id'],'session_id':'session-a'})
    scoped=next(c for c in calls if c['action']=='session_agent_stop')
    assert scoped['run_id']==request['request_id'] and scoped['session_id']=='session-a'
    assert (await agent.status())['runs'][0]['state']=='stopped'
    assert not any(c['action']=='interrupt' for c in calls)
    await agent.close()


@pytest.mark.asyncio
async def test_actual_council_scoped_stop_refuses_unrelated_and_handles_queue():
    from dream.tui.council import CouncilControls, CouncilRequest
    owner=CouncilControls()
    payload={'action':'agent_work','session_id':'session-a','provider':'anthropic','model':'','effort':None,'question':'Review changes'}
    future=asyncio.get_running_loop().create_future()
    request=CouncilRequest(payload,future)
    owner._council_pending=request
    assert owner._stop_dream_agent_work({**payload,'question':'Different'})=={'stopped':False}
    assert not future.done()
    assert owner._stop_dream_agent_work(payload)=={'stopped':True}
    assert future.cancelled() and owner._council_pending is None
    owner._council_pending=CouncilRequest(payload,asyncio.get_running_loop().create_future())
    owner._executing_council_request=owner._council_pending
    owner._turn_interrupt_target=None
    owner._interrupt_target=None
    assert owner._stop_dream_agent_work(payload)=={'stopped':False}
    task=asyncio.create_task(asyncio.Event().wait())
    owner._turn_interrupt_target=task
    assert owner._stop_dream_agent_work(payload)=={'stopped':True}
    await asyncio.gather(task,return_exceptions=True)
    assert task.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize('success,generated,interrupted',[(True,False,False),(False,False,False),(True,True,False),(True,False,True)])
async def test_actual_owner_turn_sets_completion_only_on_eligible_success(success,generated,interrupted):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from dream.tui.app import App
    from dream.core import turn_origin
    owner=App.__new__(App)
    def noop(*a, **kwargs):
        pass
    async def async_noop(*a,**kw): pass
    async def follow(): return True
    async def prepare(prompt): return prompt
    async def stream(prompt): return success
    async def run_turn(coroutine): return await coroutine
    owner.engine=SimpleNamespace(session_id='session-a',interrupt=async_noop)
    owner.bus=EventBus()
    owner.renderer=SimpleNamespace(live_begin=noop,working=noop,system=noop,live_end=noop,end_line=noop)
    owner.meter=SimpleNamespace(turn_start=noop,turn_end=noop)
    owner.friction=SimpleNamespace(turn_boundary=noop)
    owner.mindmap=SimpleNamespace(age_turn=noop)
    owner.interrupted=interrupted
    owner._pending_activity={}
    owner._pending_changed_files={}
    owner._follow_local_model=follow
    owner._project_prompt=prepare
    owner._stream=stream
    owner._run_turn=run_turn
    owner._seal_checkpoint=async_noop
    owner._studio_session_info=lambda: {'session_id':'session-a'}
    with turn_origin.generated(turn_origin.COUNCIL) if generated else nullcontext():
        result=await owner._ask_turn('Review the files')
    assert bool(getattr(owner,'_pending_lead_completed',None)) is (success and not generated and not interrupted)
    assert result is (success and not interrupted)


@pytest.mark.asyncio
async def test_actual_input_loop_emits_completion_only_at_idle_boundary():
    from types import SimpleNamespace
    from contextlib import nullcontext
    from dream.tui.app import App
    owner=App.__new__(App)
    async def noop(): pass
    owner.start=owner._shutdown=noop
    owner._sigint_cancels=lambda target:nullcontext()
    owner.renderer=SimpleNamespace(sep=lambda:None)
    owner.bus=EventBus()
    owner._pending_lead_completed={'session_id':'session-a','generation':4}
    seen=[]
    async def next_input():
        seen.append((owner._accepting_input,owner._lead_completed_generation))
        raise EOFError()
    owner._next_input=next_input
    with owner.bus.subscribe() as events:
        await owner.run()
        event=await events.get()
    assert seen==[(True,4)]
    assert event.kind=='dream_lead_completed' and event.data['generation']==4
    assert owner._pending_lead_completed is None


@pytest.mark.asyncio
async def test_lost_terminal_bench_event_reconciles_exact_receipt_before_admission(runtime):
    agent,calls,_=runtime
    request=launch()
    await agent.control(request)
    await tick()
    original=agent.dispatch
    async def dispatch(payload):
        if payload['action']=='session_agent_status':
            return {'runs':[{'run_id':'unrelated','state':'running'},
                            {'run_id':request['request_id'],'session_id':'session-a','state':'completed','result':'Verified result'}]}
        return await original(payload)
    agent.dispatch=dispatch
    # No terminal bus event was delivered. The authoritative exact-id receipt
    # must recover completion before the next explicit run is admitted.
    second=launch()
    await agent.control(second)
    assert agent.runs[request['request_id']]['state']=='completed'
    assert agent.runs[request['request_id']]['result']=='Verified result'
    await agent.close()


@pytest.mark.asyncio
async def test_missing_bench_receipt_is_unknown_and_blocks_another_launch(runtime):
    agent,calls,_=runtime
    request=launch()
    await agent.control(request)
    await tick()
    original=agent.dispatch
    async def dispatch(payload):
        if payload['action']=='session_agent_status':
            return {'runs':[{'run_id':'other','state':'completed'}]}
        return await original(payload)
    agent.dispatch=dispatch
    assert (await agent.status())['runs'][0]['state']=='unknown'
    with pytest.raises(ValueError,match='unconfirmed agent'):
        await agent.control(launch())
    assert sum(c['action']=='session_agent_start' for c in calls)==1
    await agent.control({'action':'stop','run_id':request['request_id'],'session_id':'session-a'})
    assert agent.runs[request['request_id']]['state']=='stopped'
    await agent.close()


@pytest.mark.asyncio
async def test_late_bench_status_cannot_reactivate_stopped_run(runtime):
    agent,_,_=runtime
    request=launch()
    await agent.control(request)
    await tick()
    original=agent.dispatch
    entered,release=asyncio.Event(),asyncio.Event()
    async def dispatch(payload):
        if payload['action']=='session_agent_status':
            entered.set()
            await release.wait()
            return {'runs':[{'run_id':request['request_id'],'session_id':'session-a','state':'running'}]}
        return await original(payload)
    agent.dispatch=dispatch
    refreshing=asyncio.create_task(agent.status())
    await asyncio.wait_for(entered.wait(),1)
    await agent.control({'action':'stop','run_id':request['request_id'],'session_id':'session-a'})
    release.set()
    assert (await refreshing)['runs'][0]['state']=='stopped'
    await agent.close()
