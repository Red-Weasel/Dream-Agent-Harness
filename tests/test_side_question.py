"""Side-lane protocol and isolation, with no provider or model process."""
import asyncio
import copy
import json
from types import SimpleNamespace

import httpx
import pytest

from dream.core.side_question import SideQuestion,complete,prefix
from dream.core.inference_coordination import EndpointCoordinator,local_endpoint,CoordinationError


@pytest.fixture
def engine(tmp_path,monkeypatch):
    root=tmp_path/'leases';root.mkdir(mode=0o700);monkeypatch.setenv('DREAM_INFERENCE_LEASE_DIR',str(root))
    provider=SimpleNamespace(kind='openai',key='fixture',base_url='https://fixture.invalid/v1',api_key=lambda:'fixture')
    backend=SimpleNamespace(messages=[{'role':'system','content':'Current system'},
        {'role':'user','content':'Build existing task'},{'role':'assistant','content':'Tests pass.'}],
        _request_tools=lambda:[{'type':'function','function':{'name':'run_bash','parameters':{}}}],
        _served_slots=lambda _:2,_turn_active=False)
    return SimpleNamespace(provider=provider,backend=backend,model='loaded-fixture',session_id='side-fixture',workspace=tmp_path)


def response(text='Side answer.',**fields):
    data={'model':'loaded-fixture','choices':[{'finish_reason':'stop','message':{'content':text}}],
          'usage':{'prompt_tokens':100,'completion_tokens':4,'prompt_tokens_details':{'cached_tokens':80}}}
    data.update(fields);return httpx.Response(200,json=data)


async def test_prefix_and_side_answer_never_mutate_main_history_or_call_tools(engine):
    before=copy.deepcopy(engine.backend.messages);seen=[]
    async def handler(request):
        payload=json.loads(request.content);seen.append(payload)
        assert payload['tool_choice']=='none' and payload['model']==engine.model
        assert payload['messages'][:-1]==before
        return response()
    async def completion(owner,payload):return await complete(owner,payload,transport=httpx.MockTransport(handler))
    lane=SideQuestion(engine,engine.workspace,completion=completion);lane.start('Why this design?');await lane.task
    assert engine.backend.messages==before and lane.result['state']=='completed'
    assert lane.result['cached_tokens']==80 and len(seen)==1
    assert not hasattr(engine,'store')  # no transcript writer is needed by this path


def test_inflight_prepared_prefix_is_copied_exactly(engine):
    prepared={'model':engine.model,'messages':[{'role':'system','content':'Frozen head'},
        {'role':'user','content':'Current work'}],'tools':[{'type':'function','function':{'name':'frozen'}}]}
    engine.backend._inspect_notes={1:(prepared,{'recipient':'lead'})}
    result=prefix(engine)
    assert result['messages']==prepared['messages'] and result['tools']==prepared['tools']
    result['messages'][0]['content']='changed'
    assert prepared['messages'][0]['content']=='Frozen head'


def test_incomplete_tool_group_uses_only_completed_prefix(engine):
    engine.backend.messages.extend([{'role':'assistant','tool_calls':[{'id':'a'}]},
                                    {'role':'tool','tool_call_id':'other','content':'result'}])
    assert len(prefix(engine)['messages'])==3


@pytest.mark.parametrize('kind',['cli','anthropic'])
def test_opaque_adapter_refuses_before_creating_task(engine,kind):
    engine.provider.kind=kind;lane=SideQuestion(engine,engine.workspace)
    with pytest.raises(ValueError,match='CLI/SDK'):lane.start('Side question')
    assert lane.task is None


async def test_only_one_side_lane_and_cancel_preserves_main(engine):
    entered=asyncio.Event()
    async def held(*args):entered.set();await asyncio.Event().wait()
    lane=SideQuestion(engine,engine.workspace,completion=held);lane.start('one');await entered.wait()
    with pytest.raises(ValueError,match='already running'):lane.start('two')
    await lane.cancel();assert lane.result['state']=='cancelled'
    assert engine.backend.messages[-1]['content']=='Tests pass.'


async def test_late_answer_after_model_change_is_discarded(engine):
    gate=asyncio.Event()
    async def held(*args):await gate.wait();return {'answer':'old-model result'}
    lane=SideQuestion(engine,engine.workspace,completion=held);lane.start('one')
    engine.model='new';gate.set();await lane.task
    assert lane.result['state']=='cancelled' and not lane.result['answer']


@pytest.mark.parametrize('choice',[
    {'finish_reason':'tool_calls','message':{'tool_calls':[{'id':'x'}],'content':'no'}},
    {'finish_reason':'stop','message':{'tool_calls':[{'id':'x'}],'content':'no'}},
    {'finish_reason':'length','message':{'content':'cut'}},
    {'finish_reason':'stop','message':{'refusal':'No','content':'No'}},
])
async def test_tool_attempts_refusals_and_partial_answers_are_rejected(engine,choice):
    async def handler(_):return response(choices=[choice])
    with pytest.raises(ValueError,match='tool-free'):
        await complete(engine,prefix(engine),transport=httpx.MockTransport(handler))


async def test_one_lane_busy_refuses_without_http(engine):
    engine.provider.base_url='http://127.0.0.1:54321/v1';engine.backend._served_slots=lambda _:1;engine.backend._turn_active=True
    calls=[]
    async def handler(request):calls.append(request);return response()
    with pytest.raises(ValueError,match='one lane'):
        await complete(engine,prefix(engine),transport=httpx.MockTransport(handler))
    assert not calls


async def test_held_local_slot_prevents_extra_dispatch(engine):
    engine.provider.base_url='http://127.0.0.1:54321/v1';engine.backend._served_slots=lambda _:1
    coordinator=EndpointCoordinator(local_endpoint(engine.provider.base_url),model=engine.model)
    calls=[]
    async def handler(request):calls.append(request);return response()
    async with coordinator.request():
        with pytest.raises((CoordinationError,TimeoutError)):
            await complete(engine,prefix(engine),transport=httpx.MockTransport(handler),timeout=.03)
    assert not calls


async def test_cancel_after_dispatch_keeps_uncertainty_fence(engine):
    engine.provider.base_url='http://127.0.0.1:54321/v1';entered=asyncio.Event()
    async def handler(_):entered.set();await asyncio.Event().wait()
    task=asyncio.create_task(complete(engine,prefix(engine),transport=httpx.MockTransport(handler)))
    await entered.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    coordinator=EndpointCoordinator(local_endpoint(engine.provider.base_url),model=engine.model,slots=1)
    assert coordinator.status()['state']=='uncertain'
    with pytest.raises(CoordinationError):
        async with coordinator.request(timeout=.03):pass


async def test_cache_omission_is_unknown(engine):
    async def handler(_):return response(usage={})
    result=await complete(engine,prefix(engine),transport=httpx.MockTransport(handler))
    assert result['cached_tokens'] is None


async def test_waiting_request_cannot_switch_provider_destination(engine,monkeypatch):
    from contextlib import asynccontextmanager
    import dream.core.side_question as module
    waiting,release=asyncio.Event(),asyncio.Event();seen=[]
    @asynccontextmanager
    async def lease(frozen,**kwargs):
        waiting.set();await release.wait();yield {'sent':False,'complete':False}
    monkeypatch.setattr(module,'request_lease',lease)
    async def handler(request):
        seen.append((str(request.url),request.headers['authorization'],json.loads(request.content)['model']))
        return response()
    task=asyncio.create_task(complete(engine,prefix(engine),transport=httpx.MockTransport(handler)))
    await waiting.wait()
    engine.provider=SimpleNamespace(kind='openai',key='other',base_url='https://other.invalid/v1',api_key=lambda:'other-key')
    engine.model='other-model';release.set();await task
    assert seen==[('https://fixture.invalid/v1/chat/completions','Bearer fixture','loaded-fixture')]


async def test_side_start_freezes_identity_before_task_runs(engine):
    seen=[]
    async def completion(frozen,payload):
        seen.append((frozen.provider.base_url,frozen.provider.api_key(),payload['model']))
        return {'answer':'answer'}
    lane=SideQuestion(engine,engine.workspace,completion=completion);lane.start('Question')
    engine.provider.base_url='https://other.invalid/v1';engine.provider.api_key=lambda:'new-key'
    await lane.task
    assert seen==[('https://fixture.invalid/v1','fixture','loaded-fixture')]
    assert lane.result['state']=='cancelled' and not lane.result['answer']


async def test_side_completion_respects_configured_output_ceiling(engine):
    engine.backend._request_output_limit=128
    async def handler(request):
        assert json.loads(request.content)['max_tokens']==128
        return response()
    await complete(engine,prefix(engine),transport=httpx.MockTransport(handler))
