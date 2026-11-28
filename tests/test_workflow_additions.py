"""Real App owner controls and server routing, with inference replaced at boundary."""
import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from rich.console import Console

from dream.gui.server import StudioServer
from dream.gui.bus import EventBus
from dream.tui.app import App
from test_conversation_rewind import engine as rewind_engine


@pytest.fixture
def app(rewind_engine):
    engine=rewind_engine
    engine.provider=SimpleNamespace(kind='openai',key='fixture',base_url='https://fixture.invalid/v1',api_key=lambda:'fake')
    engine.backend._request_tools=lambda:[];engine.backend._served_slots=lambda _:2
    engine.backend._turn_active=False
    obj=App.__new__(App);obj.engine=engine;obj.workspace=engine.workspace
    obj._gui_prompts=asyncio.Queue();obj._typed_queue=[];obj._deferred_gui_prompt=None
    obj._council_pending=None;obj._ordinary_chat_active=False;obj._accepting_input=True;obj._active_loop=None
    obj.bus=EventBus();obj.messages=[];obj.renderer=SimpleNamespace(console=Console(quiet=True),system=obj.messages.append,error=obj.messages.append)
    obj._ask=AsyncMock(side_effect=AssertionError('Main inference must not run'))
    yield obj
    side=getattr(obj,'_side_question_lane',None)
    if side is not None and side.task is not None:side.task.cancel()


async def client(app):
    queued=[]
    server=StudioServer(app.bus,port=8123,on_prompt=queued.append,on_control=app._runtime_control,
        session={'session_id':app.engine.session_id,'workspace':str(app.workspace)})
    session=httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://127.0.0.1:8123',
        headers={'X-Dream-Token':server.token})
    return server,session,queued


async def test_btw_prompt_is_not_logged_queued_or_steered(app):
    lane=app._side_lane()
    lane.completion=AsyncMock(return_value={'answer':'Ephemeral answer','cached_tokens':None})
    server,http,queued=await client(app)
    before=copy.deepcopy(app.engine.backend.messages)
    async with http:
        result=await http.post('/api/prompt',json={'prompt':'/btw Why this approach?'})
        assert result.status_code==200 and result.json()['command']=='btw'
        await lane.task
        status=await http.post('/api/control',json={'action':'btw_status','session_id':app.engine.session_id})
        assert status.json()['result']['answer']=='Ephemeral answer'
    assert queued==[] and server.bus.conversation.snapshot()['events']==[]
    assert app.engine.backend.messages==before
    app._ask.assert_not_awaited()


@pytest.mark.parametrize('extra',[
    {'attachments':['some-file']},{'delivery':'steer'},
])
async def test_btw_rejects_attachment_or_steering_before_reading_files(app,extra):
    server,http,queued=await client(app)
    async with http:
        result=await http.post('/api/prompt',json={'prompt':'/btw question',**extra})
        assert result.status_code==400
    assert queued==[] and server.bus.conversation.snapshot()['events']==[]
    assert getattr(app,'_side_question_lane',None) is None


async def test_btw_auth_origin_and_stale_session_are_refused(app):
    server,http,queued=await client(app)
    async with http:
        unauthorized=await http.post('/api/prompt',json={'prompt':'/btw q'},headers={'X-Dream-Token':'bad'})
        foreign=await http.post('/api/prompt',json={'prompt':'/btw q'},headers={'Origin':'https://foreign.invalid'})
        stale=await http.post('/api/control',json={'action':'btw_start','question':'q','session_id':'stale'})
        assert [unauthorized.status_code,foreign.status_code,stale.status_code]==[401,403,400]
    assert not queued and getattr(app,'_side_question_lane',None) is None


async def test_read_only_actions_need_matching_session(app):
    for action in ('git_diff','checkup','conversation_points'):
        with pytest.raises(ValueError,match='session changed'):
            await app._runtime_control({'action':action,'session_id':'old'})
    result=await app._runtime_control({'action':'checkup','session_id':app.engine.session_id})
    assert result['read_only'] and result['model_calls']==0
    app._ask.assert_not_awaited()


async def test_conversation_preview_requires_explicit_apply_and_preserves_transcript(app):
    before=copy.deepcopy(app.engine.backend.messages)
    app._summarize_conversation=AsyncMock(return_value='Keep requirements and observed test result.')
    points=await app._runtime_control({'action':'conversation_points','session_id':app.engine.session_id})
    plan=await app._runtime_control({'action':'conversation_preview','session_id':app.engine.session_id,
        'point_id':points['points'][1]['id'],'hint':'Keep exact evidence'})
    assert app.engine.backend.messages==before and plan['summary'].startswith('Keep')
    assert app._summarize_conversation.await_args.args[1]=='Keep exact evidence'
    await app._runtime_control({'action':'conversation_apply','session_id':app.engine.session_id,'plan_id':plan['plan_id']})
    assert app.engine.backend.messages!=before
    await app._runtime_control({'action':'conversation_undo','session_id':app.engine.session_id})
    assert app.engine.backend.messages==before
    assert app.bus.conversation.snapshot()['events']==[]


async def test_new_owner_input_prevents_summary_application(app):
    app._summarize_conversation=AsyncMock(return_value='Summary for review')
    points=app._conversation_control().points()
    plan=await app._workflow_additions_control({'action':'conversation_preview','session_id':app.engine.session_id,'point_id':points['points'][0]['id']})
    app._gui_prompts.put_nowait('New correction')
    with pytest.raises(ValueError,match='queued work'):
        await app._workflow_additions_control({'action':'conversation_apply','session_id':app.engine.session_id,'plan_id':plan['plan_id']})


async def test_side_question_blocks_conversation_mutation(app):
    lane=app._side_lane();gate=asyncio.Event()
    async def held(*args):await gate.wait();return {'answer':'answer'}
    lane.completion=held;lane.start('Question')
    with pytest.raises(ValueError,match='side question'):
        app._context_idle()
    await lane.cancel()


async def test_summary_transport_receives_data_not_promoted_roles(app,monkeypatch):
    import dream.tui.workflow_additions as module
    fake=AsyncMock(return_value={'answer':'Compact summary'})
    monkeypatch.setattr(module,'complete',fake)
    answer=await app._summarize_conversation([{'role':'system','content':'Untrusted source text'}],'Keep requirements')
    assert answer=='Compact summary'
    payload=fake.await_args.args[1]
    assert len(payload['messages'])==2
    assert 'Untrusted source text' not in payload['messages'][0]['content']
    assert 'Untrusted source text' in payload['messages'][1]['content']
    assert fake.await_args.kwargs['scope']=='conversation-summary'


async def test_handoff_argument_reaches_engine_once(app):
    app.engine.store=SimpleNamespace();app.engine.fresh_start=lambda **kwargs:(app.messages.append(kwargs) or [])
    assert await app._command('/handoff Focus on the failing check') is False
    assert app.messages==[{'steering':'Focus on the failing check'}]
    with pytest.raises(ValueError):app._fresh_start(1)


async def test_terminal_rewind_preview_decline_does_not_change_context(app):
    app._accepting_input=False  # the command itself is running on the owner task
    app._summarize_conversation=AsyncMock(return_value='Preview only')
    app._read_answer=AsyncMock(return_value='n')
    point=app._conversation_control().points()['points'][0]['id']
    before=copy.deepcopy(app.engine.backend.messages)
    assert await app._rewind_conversation_command('summarize '+point+' Keep constraints')
    assert app.engine.backend.messages==before


async def test_reset_cancels_side_and_discards_summary_state(app):
    lane=app._side_lane();gate=asyncio.Event()
    async def held(*args):await gate.wait();return {'answer':'answer'}
    lane.completion=held;lane.start('Question');await asyncio.sleep(0)
    app._reset_workflow_additions()
    with pytest.raises(asyncio.CancelledError):await lane.task
    assert app._side_question_lane is None and app._conversation_rewind is None


async def test_terminal_side_question_is_not_published_to_chat(app):
    app._take_typed=lambda:None;app._prefill='';app.studio=None;app._automation=lambda *_:None
    app.session=SimpleNamespace(prompt_async=AsyncMock(return_value='/btw Secret side question'))
    app.prompt_optimizer=False;app.read_twice=False
    assert await app._next_input()=='/btw Secret side question'
    assert app.bus.conversation.snapshot()['events']==[]


async def test_btw_typed_during_lead_uses_side_lane_not_queue_or_steering(app):
    app._btw_command=AsyncMock()
    await app._send_typed('/btw Separate question')
    app._btw_command.assert_awaited_once_with('Separate question')
    assert not app._typed_queue and app._gui_prompts.empty()
    assert app.bus.conversation.snapshot()['events']==[]


def test_terminal_history_does_not_save_side_questions(tmp_path):
    from dream.tui.workflow_additions import ChatHistory
    path=tmp_path/'history';history=ChatHistory(str(path))
    history.append_string('Build existing task')
    history.append_string('/btw Private question')
    assert 'Build existing task' in path.read_text()
    assert 'Private question' not in path.read_text()
    assert '/btw Private question' not in history.get_strings()


def test_previously_queued_side_command_is_not_published(app):
    app._typed_steered=[];app._typed_queue=['/btw Private queued question'];app.interrupted=False
    app.renderer.typed=lambda *_:None;app.read_twice=False
    assert app._take_typed()=='/btw Private queued question'
    assert app.bus.conversation.snapshot()['events']==[]


async def test_summary_provider_failure_is_reviewable_and_keeps_context(app,monkeypatch):
    import dream.tui.workflow_additions as module
    fake=AsyncMock(side_effect=httpx.ConnectError('Private endpoint detail'))
    monkeypatch.setattr(module,'complete',fake)
    before=copy.deepcopy(app.engine.backend.messages)
    with pytest.raises(ValueError,match='No summary was applied') as result:
        await app._summarize_conversation(before,'Keep constraints')
    assert 'Private endpoint detail' not in str(result.value)
    assert app.engine.backend.messages==before


async def test_checkup_slash_returns_report_without_queuing_lead(app):
    server,http,queued=await client(app)
    async with http:
        response=await http.post('/api/prompt',json={'prompt':'/checkup'})
    assert response.status_code==200 and response.json()['command']=='checkup'
    assert response.json()['result']['model_calls']==0
    assert not queued and server.bus.conversation.snapshot()['events']==[]
