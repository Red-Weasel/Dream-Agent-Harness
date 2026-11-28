"""Real scheduler/goal/persistence integration, no inference or owner state."""
import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dream import config
from dream.core import turn_origin
from dream.core.backends.base import Event
from dream.core.providers import get_provider
from dream.core.session_automation_state import AutomationState
from dream.gui.bus import EventBus
from dream.tui.app import App
from dream.tui.session_automation import SessionAutomation,AutomationReady
from dream.tools.context import bind_context
from dream.tools import automation_tools


@pytest.fixture
def app(tmp_path):
    obj=App.__new__(App);obj.workspace=tmp_path;obj.bot=None;obj._session_automation=None
    obj._gui_prompts=asyncio.Queue();obj._deferred_gui_prompt=None;obj._typed_queue=[]
    obj._council_pending=None;obj.tool_count=0;obj.interrupted=False;obj.bus=EventBus()
    obj.messages=[];obj.renderer=SimpleNamespace(system=obj.messages.append,error=obj.messages.append)
    context=SimpleNamespace(session_id='session-a',bot=None,session_automation=None)
    obj.engine=SimpleNamespace(session_id='session-a',provider=get_provider('machx'),model='fixture',profile=None,
        _tool_context=context,session_tokens=0,_mode_getter=lambda:'ask',
        store=SimpleNamespace(session_turns=lambda *a,**k:[{'role':'tool_result','tool_name':'run_bash','content':'test exit 0'}]))
    obj.prompts=[]
    async def ask(prompt):
        obj.prompts.append((str(prompt),turn_origin.current.get()))
        obj.tool_count+=1;obj.engine.session_tokens+=10
        return True
    obj._ask_turn=ask
    async def run(awaitable):return await awaitable
    obj._run_turn=run
    obj._bind_automation()
    yield obj
    runtime=obj._session_automation
    if runtime is not None:runtime.close()


def state(app):return app._automation()


async def test_dynamic_fire_uses_existing_lead_generated_origin_and_one_fallback(app):
    runtime=state(app);job=runtime.command('loop','check authorized work')
    await runtime.run_ready()
    assert len(app.prompts)==1 and app.prompts[0][1]==turn_origin.SCHEDULED
    assert 'schedule_wakeup' in app.prompts[0][0]
    saved=runtime.store.read()
    assert saved['scheduler']['jobs'][0]['runs']==1
    assert runtime.scheduler.listing()[0]['fallback_used']
    assert runtime.current_job is None


async def test_scope_bound_wakeup_and_no_command_execution(app):
    runtime=state(app);runtime.command('loop','/new nosave')
    with bind_context(app.engine._tool_context):
        assert (await automation_tools.schedule_wakeup.handler({'stop':True}))['is_error']
    async def ask(prompt):
        assert turn_origin.current.get()==turn_origin.SCHEDULED
        assert '/new nosave' in prompt
        with bind_context(app.engine._tool_context):
            result=await automation_tools.schedule_wakeup.handler({'delay_seconds':120,'reason':'Build running'})
            assert not result.get('is_error')
        return True
    app._ask_turn=ask
    await runtime.run_ready()
    assert runtime.scheduler.listing()[0]['reason']=='Build running'
    assert app.engine.session_id=='session-a'


@pytest.mark.parametrize('queued',['gui','typed','deferred'])
async def test_owner_queue_precedes_due_automation(app,queued):
    runtime=state(app);runtime.command('loop','check work')
    if queued=='gui':app._gui_prompts.put_nowait('Owner correction')
    elif queued=='typed':app._typed_queue.append('Owner correction')
    else:app._deferred_gui_prompt='Owner correction'
    await runtime.run_ready()
    assert not app.prompts
    assert runtime.scheduler.listing()[0]['state']=='pending'


async def test_goal_verdict_clears_followups_with_real_controller(app):
    runtime=state(app)
    async def evaluate(*args):return {'verdict':'met','reason':'Tool reports exit 0.','model':'fixture','provider':'machx'}
    runtime.goal.evaluator=evaluate
    runtime.command('goal','Tests exit 0')
    await runtime.run_ready()
    assert app.prompts[0][1]==turn_origin.GOAL
    assert runtime.goal.state=='achieved' and not runtime.due()
    assert runtime.store.read()['goal']['condition']==''


async def test_goal_pause_during_current_turn_does_not_reactivate(app):
    runtime=state(app);runtime.command('goal','Tests pass')
    async def ask(prompt):
        runtime.control({'action':'automation_pause_goal','session_id':'session-a'})
        return True
    app._ask_turn=ask
    runtime.goal.evaluator=AsyncMock(side_effect=AssertionError('Paused goal evaluated'))
    await runtime.run_ready()
    assert runtime.goal.state=='paused' and not runtime.due()
    runtime.goal.evaluator.assert_not_called()


def test_state_lock_symlink_and_oversized_checkpoints(app,tmp_path):
    runtime=state(app)
    with pytest.raises(ValueError,match='another Dream'):AutomationState('session-a')
    runtime.close();app._session_automation=None
    directory=config.DATA_DIR/'session-automation';path=directory/'session-a.json'
    path.unlink(missing_ok=True);target=tmp_path/'secret';target.write_text('unchanged')
    path.symlink_to(target)
    store=AutomationState('session-a')
    try:
        with pytest.raises(OSError):store.read()
    finally:store.close()
    assert target.read_text()=='unchanged'


def test_resume_transfers_only_fixed_jobs_once_and_same_workspace(app):
    old=state(app);old.command('loop','5m check deploy');old.command('loop','self paced')
    old.close();app._session_automation=None
    app.engine=copy.copy(app.engine);app.engine.session_id='session-b';app._bind_automation()
    new=state(app);new.resume_from('session-a')
    assert [j['mode'] for j in new.scheduler.listing()]==['fixed']
    assert new.store.read()['session_id']=='session-b'
    new.close();app._session_automation=None
    source=AutomationState('session-a')
    try:assert source.read()['moved_to']=='session-b'
    finally:source.close()


def test_stale_tool_callback_does_not_target_new_engine(app):
    previous=app.engine;callback=previous._tool_context.session_automation
    app.engine=copy.copy(previous);app.engine.session_id='other'
    with bind_context(previous._tool_context):
        with pytest.raises(ValueError,match='stale'):callback()


def test_checkpoint_failure_disables_future_automatic_work(app,monkeypatch):
    runtime=state(app)
    monkeypatch.setattr(runtime.store,'write',lambda *_: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):runtime.command('loop','check work')
    assert runtime.closed
    assert 'checkpoint' in app._automation_status()['warning'].lower()


async def test_deleted_running_job_can_finish_without_resurrection(app):
    runtime=state(app);job=runtime.command('loop','Check work')
    async def ask(prompt):
        runtime.control({'action':'automation_delete','session_id':'session-a','id':job['id']})
        return True
    app._ask_turn=ask
    await runtime.run_ready()
    assert runtime.scheduler.listing()[0]['state']=='cancelled' and not runtime.due()


async def test_persisted_claim_precedes_side_effect(app):
    runtime=state(app);runtime.command('loop','Check work')
    async def ask(prompt):
        assert runtime.store.read()['scheduler']['jobs'][0]['state']=='running'
        return True
    app._ask_turn=ask
    await runtime.run_ready()


async def test_typed_input_wins_simultaneously_ready_timer(app):
    runtime=state(app);runtime.command('loop','Check work')
    app.session=SimpleNamespace(prompt_async=AsyncMock(return_value='Owner correction'))
    result=await app._typed_or_gui({})
    assert str(result)=='Owner correction' and not app.prompts
    assert runtime.scheduler.listing()[0]['state']=='pending'


def test_checkpoint_failure_is_sticky_even_after_storage_recovers(app,monkeypatch):
    runtime=state(app);runtime.command('loop','5m check work')
    with monkeypatch.context() as patch:
        patch.setattr(runtime.store,'write',lambda *_: (_ for _ in ()).throw(OSError('disk full')))
        with pytest.raises(OSError):runtime.command('loop','delete '+runtime.scheduler.listing()[0]['id'])
    with bind_context(app.engine._tool_context):
        with pytest.raises(ValueError,match='checkpoint failure'):app.engine._tool_context.session_automation()
    assert app._session_automation is None


async def test_worker_same_tool_context_cannot_schedule_or_wake_parent(app):
    from dream.core.backends.openai_compat import _AGENT_ACTIVITY
    runtime=state(app);runtime.command('loop','Check work');runtime.current_job=runtime.scheduler.listing()[0]['id']
    token=_AGENT_ACTIVITY.set({'run_id':'worker-fixture','agent':'reviewer'})
    try:
        with bind_context(app.engine._tool_context):
            result=await automation_tools.cron_create.handler({'cron':'*/5 * * * *','prompt':'side task'})
            wake=await automation_tools.schedule_wakeup.handler({'stop':True})
        assert result['is_error'] and wake['is_error']
        assert len(runtime.scheduler.listing())==1
    finally:_AGENT_ACTIVITY.reset(token)


def test_mutated_session_identity_invalidates_old_callback(app):
    callback=app.engine._tool_context.session_automation
    app.engine.session_id='new-session'
    with bind_context(app.engine._tool_context):
        with pytest.raises(ValueError,match='stale'):callback()


async def test_owner_correction_waits_ahead_of_evaluation(app):
    runtime=state(app);runtime.command('goal','Tests pass')
    app._ask=AsyncMock(return_value=True)
    runtime.goal.evaluator=AsyncMock(return_value={'verdict':'met','reason':'All checks passed.'})
    app._gui_prompts.put_nowait('Actually keep the failing case')
    await app._ask_owner('Initial task')
    runtime.goal.evaluator.assert_not_called()
    assert app._gui_prompts.get_nowait()=='Actually keep the failing case'
    await app._ask_owner('Actually keep the failing case')
    runtime.goal.evaluator.assert_awaited_once()


async def test_real_commands_register_goal_loop_and_preserve_worker(app):
    from rich.console import Console
    import io
    app.renderer.console=Console(file=io.StringIO());app.renderer.info=app.messages.append
    await app._command('/loop 7m check deploy')
    assert state(app).scheduler.listing()[0]['interval_seconds']==420
    await app._command('/goal Tool check exits 0')
    assert state(app).goal.condition=='Tool check exits 0'
    app._loop=AsyncMock()
    await app._command('/work Original durable task')
    app._loop.assert_awaited_once_with('Original durable task')
    await app._command('/clear')
    assert state(app).goal.state=='cleared'


async def test_headless_goal_uses_same_lead_and_exits_on_verdict(app,capsys):
    app.start=AsyncMock();app._shutdown=AsyncMock()
    runtime=state(app)
    runtime.goal.evaluator=AsyncMock(return_value={'verdict':'met','reason':'Tool proves check.'})
    result=await app.run_goal('Tests exit 0')
    assert result['state']=='achieved' and len(app.prompts)==1
    assert 'DREAM_GOAL_RESULT_JSON:' in capsys.readouterr().out
    app._shutdown.assert_awaited_once_with(allow_consolidation=False)


def test_cli_bridge_refuses_dynamic_mode_and_scheduler_tool_context(app):
    app.engine.provider=get_provider('codex')
    runtime=state(app)
    with pytest.raises(ValueError,match='CLI bridge'):runtime.command('loop','check work')
    runtime.command('loop','5m check work')
    with bind_context(app.engine._tool_context):
        with pytest.raises(ValueError,match='CLI bridges'):app.engine._tool_context.session_automation()


async def test_sdk_delegates_cannot_use_preapproved_scheduler_tools(app):
    from dream.core.backends.anthropic import AnthropicBackend,sdk_options,consult_options
    from dream import config
    from claude_agent_sdk import PermissionResultDeny,PermissionResultAllow
    name=config.tool_id('schedule_wakeup')
    options=sdk_options(system_prompt='fixture',mcp_servers={},preapproved_tool_ids=[name],agents={},
        can_use_tool=AsyncMock(),model=None,effort=None,cwd=str(app.workspace))
    assert name not in options.allowed_tools
    assert name in json.loads(options.settings)['permissions']['ask']
    backend=AnthropicBackend(system_prompt='fixture',mcp_server={},preapproved_tool_ids=[],agents={},
        permission_cb=AsyncMock(return_value=True),model=None)
    assert isinstance(await backend._permission_handler(name,{},SimpleNamespace(agent_id='worker')),PermissionResultDeny)
    assert isinstance(await backend._permission_handler(name,{},SimpleNamespace(agent_id=None)),PermissionResultAllow)


@pytest.mark.parametrize('declared',[('*',),('cron_create','read_file','schedule_wakeup')])
def test_http_worker_toolset_excludes_scheduler_even_when_declared(declared):
    from dream.core.backends.openai_compat import OpenAICompatBackend
    backend=OpenAICompatBackend.__new__(OpenAICompatBackend)
    backend.tools=[automation_tools.cron_create,SimpleNamespace(name='read_file')]
    backend.tools_by_name={t.name:t for t in backend.tools};backend._subagents={}
    backend._peer_enabled_here=lambda:False
    names=backend._subagent_tool_names(SimpleNamespace(tool_names=declared))
    assert 'cron_create' not in names and 'schedule_wakeup' not in names


async def test_evaluator_receives_real_store_tool_result_roles(app):
    runtime=state(app);runtime.command('goal','Tests exit 0')
    async def evaluator(condition,evidence):
        assert evidence == [{'role':'tool_result','content':'test exit 0','tool':'run_bash'}]
        return {'verdict':'met','reason':'run_bash returned test exit 0.'}
    runtime.goal.evaluator=evaluator
    await runtime.run_ready()
    assert runtime.goal.state=='achieved'


def test_paused_goal_transfer_stays_paused(app):
    old=state(app);old.command('goal','Tests pass');old.goal.pause();old.changed();old.close()
    app._session_automation=None;app.engine=copy.copy(app.engine);app.engine.session_id='session-b'
    new=state(app);new.resume_from('session-a')
    assert new.goal.state=='paused' and not new.due()


@pytest.mark.parametrize('disabled',[False,True])
def test_scheduled_skill_expands_only_if_auto_invocable(app,tmp_path,monkeypatch,disabled):
    from dream.core.invocations import expand_scheduled_skill
    from dream.skills.loader import FileSkill
    from dream.tools import installed_skill_tools
    root=tmp_path/'review-build';root.mkdir();manifest=root/'SKILL.md'
    manifest.write_text('---\nname: review-build\ndescription: Review existing build output.\n---\nRead the existing build result and report failures.')
    skill=FileSkill('review-build','Review build',manifest,root,'fixture',disable_model_invocation=disabled)
    monkeypatch.setattr(installed_skill_tools,'installed',lambda **kwargs:[skill])
    with bind_context(app.engine._tool_context):
        expanded=expand_scheduled_skill('/review-build current task')
        assert (expanded=='/review-build current task') is disabled
        assert expand_scheduled_skill('/clear')=='/clear'
        assert expand_scheduled_skill('/plugin side-effect task')=='/plugin side-effect task'
        assert expand_scheduled_skill('/uninstalled task')=='/uninstalled task'
    if not disabled:assert 'Read the existing build result' in expanded


async def test_fixed_iteration_also_evaluates_active_goal_before_extra_turn(app):
    runtime=state(app);runtime.command('loop','1m check work');runtime.command('goal','Tests pass')
    runtime.scheduler.clock=lambda:runtime.scheduler.listing()[0]['created_at']+60
    runtime.goal.evaluator=AsyncMock(return_value={'verdict':'met','reason':'The scheduled check passed.'})
    await runtime.run_ready()
    assert len(app.prompts)==1 and app.prompts[0][1]==turn_origin.SCHEDULED
    assert runtime.goal.state=='achieved'


async def test_headless_end_request_pauses_without_starting_work(app,monkeypatch,capsys):
    from dream.tools import widgets
    monkeypatch.setattr(widgets,'end_requested',lambda:True)
    app.start=AsyncMock();app._shutdown=AsyncMock()
    result=await app.run_goal('Tests pass')
    assert result['state']=='paused' and not app.prompts


async def test_repl_automatic_turn_honors_session_end(app,monkeypatch):
    from contextlib import nullcontext
    import dream.tui.app as module
    runtime=state(app);runtime.command('loop','Check work')
    app.start=AsyncMock();app._shutdown=AsyncMock();app.renderer.sep=lambda:None
    app._sigint_cancels=lambda _:nullcontext();app._next_input=AsyncMock(return_value=AutomationReady('session-a'))
    monkeypatch.setattr(module,'end_requested',lambda:True)
    await app.run()
    assert len(app.prompts)==1
    app._next_input.assert_awaited_once();app._shutdown.assert_awaited_once()


async def test_headless_owner_input_pauses_instead_of_spinning(app):
    app.start=AsyncMock();app._shutdown=AsyncMock()
    app._gui_prompts.put_nowait('Owner correction')
    result=await asyncio.wait_for(app.run_goal('Tests pass'),timeout=1)
    assert result['state']=='paused' and 'Owner input' in result['reason']
    assert not app.prompts


@pytest.mark.parametrize('error', [
    'MachX generated_tool_json_invalid: error: deepseek41 completion: invalid JSON parameter',
    'MachX server_error: error: deepseek41 completion: invalid JSON parameter',
])
async def test_persistent_generated_json_failure_pauses_with_specific_reason_without_replay(app, error):
    runtime = state(app)
    runtime.command('goal', 'Preserve the completed work and finish verification')
    runtime.last_error = error
    assert runtime.failure_kind() == 'generated_tool_json_invalid'
    # DREAM-509: a rejected tool-JSON turn is continued at once; only the fourth in a row pauses, with the reason
    for _ in range(3):
        await runtime.after_turn(False)
        assert runtime.goal.state == 'active' and runtime.due()
    await runtime.after_turn(False)
    assert runtime.goal.state == 'paused'
    assert 'generated_tool_json_invalid' in runtime.goal.reason
    assert not runtime.due()
    assert app.prompts == []


# --- DREAM-509: why a goal turn failed is read from its result event, and decides whether the goal goes on ----

@pytest.mark.parametrize('result,kind',[
    ({'is_error':True,'subtype':'length'},'output_length'),
    ({'is_error':True,'subtype':'loop_detected'},'loop_detected'),
    ({'is_error':True,'subtype':'incomplete_tool_call'},'incomplete_tool_call'),
    ({'is_error':True,'subtype':'generated_tool_json_invalid','failure':{'code':'server_error',
      'message':'error: deepseek41 completion: invalid JSON parameter'}},'generated_tool_json_invalid'),
])
async def test_incomplete_goal_turn_continues_at_once_and_the_fourth_pauses(app,result,kind):
    runtime=state(app);runtime.command('goal','Finish the build')
    runtime.goal.evaluator=AsyncMock(side_effect=AssertionError('A failed turn was evaluated'))
    async def ask(prompt):
        app.prompts.append((str(prompt),turn_origin.current.get()))
        runtime.observe(Event('error','Response incomplete; no collected tool calls ran.'))
        runtime.observe(Event('result',dict(result)))
        return False
    app._ask_turn=ask
    await runtime.run_ready()
    assert runtime.failure_kind()==kind
    assert runtime.goal.state=='active' and runtime.due()
    await runtime.run_ready()
    assert len(app.prompts)==2 and kind in app.prompts[1][0] and app.prompts[1][1]==turn_origin.GOAL
    await runtime.run_ready()
    assert runtime.goal.state=='active' and runtime.due()
    await runtime.run_ready()
    assert runtime.goal.state=='paused' and kind in runtime.goal.reason and not runtime.due()
    assert len(app.prompts)==4
    assert runtime.store.read()['goal']['condition']=='Finish the build'


@pytest.mark.parametrize('result,error,kind',[
    ({'is_error':True,'subtype':'request_failed','failure':{'code':'http_500','message':'boom'}},'','transient'),
    ({'is_error':True,'subtype':'request_failed','failure':{'code':'server_error','message':'engine unavailable'}},
     'MachX HTTP 503: {"error":{"code":"server_error","message":"engine unavailable"}}','transient'),
    ({'is_error':True,'subtype':'stream_error','failure':{'code':'transport_error','exception_type':'ReadTimeout'}},
     '','transient'),
    ({'is_error':True,'subtype':'request_failed','failure':{'code':'incomplete_stream'}},'','transient'),
    ({'is_error':True,'subtype':'error_during_execution','api_error_status':529},'','transient'),
    ({'is_error':True,'subtype':'request_failed','failure':{'code':'http_429'}},'','rate_limit'),
    ({'is_error':True,'subtype':'context_overflow'},'','context_overflow'),
    ({'is_error':True,'subtype':'tool_round_limit'},'An earlier request timed out.','tool_round_limit'),
    (None,'Wrote 5030 bytes to report.txt','unknown'),
    (None,'MachX HTTP 503: engine unavailable','transient'),
    (None,'Claude is disconnected. Use /reconnect; nothing was replayed.','disconnected'),
])
def test_failure_kind_reads_result_fields_before_words(app,result,error,kind):
    runtime=state(app)
    if result is not None:runtime.observe(Event('result',result))
    if error:runtime.observe(Event('error',error))
    assert runtime.failure_kind()==kind


async def test_transport_failure_backs_off_and_context_overflow_keeps_the_condition(app):
    runtime=state(app);runtime.command('goal','Finish the build')
    runtime.observe(Event('result',{'is_error':True,'subtype':'stream_error','failure':{'code':'transport_error'}}))
    await runtime.after_turn(False)
    status=runtime.goal.status()
    assert status['state']=='active' and 55<status['next_in_s']<=60 and not runtime.due()
    runtime.observe(Event('result',{'is_error':True,'subtype':'context_overflow'}))
    await runtime.after_turn(False)
    assert runtime.goal.state=='paused' and 'context' in runtime.goal.reason
    assert runtime.store.read()['goal']['condition']=='Finish the build'


async def test_stopped_evaluation_pauses_without_asking_again(app):
    runtime=state(app);runtime.command('goal','Tests pass')
    calls=[]
    async def run(awaitable):
        calls.append(1);awaitable.close();app.interrupted=True
        return None
    app._run_turn=run
    await runtime.run_ready()
    assert runtime.goal.state=='paused' and 'interruption' in runtime.goal.reason
    assert len(calls)==1 and not runtime.due()


# --- DREAM-509: a goal that waits on a helper goes on when the helper ends, however it ended -------------------

@pytest.mark.parametrize('ending',['completed','unknown'])
async def test_goal_continues_when_the_listed_worker_ends(app,ending):
    runtime=state(app);runtime.command('goal','Tests pass')
    runtime.goal.evaluator=AsyncMock(return_value={'verdict':'not_met','reason':'Still failing.'})
    row={'run_id':'worker-1','agent':'reviewer','phase':'subagent','kind':'status'}
    runtime.observe(Event('agent_activity',{**row,'status':'running'}))
    await runtime.run_ready()                       # the goal turn ends with the worker still listed
    assert runtime.goal.state=='waiting_background' and not runtime.due()
    runtime.goal.evaluator.assert_not_called()
    # a tool row carries its call's status: a failed tool call does not end the worker
    runtime.observe(Event('agent_activity',{**row,'kind':'tool_result','status':'failed'}))
    assert runtime.background_work()==['reviewer'] and not runtime.due()
    runtime.observe(Event('agent_activity',{**row,'status':ending}))
    assert runtime.background_work()==[]
    assert runtime.due() and runtime.goal.state=='active'
    await runtime.run_ready()
    assert len(app.prompts)==2 and app.prompts[1][1]==turn_origin.GOAL
    runtime.goal.evaluator.assert_awaited_once()


def test_a_failed_requests_http_status_field_decides_the_kind():
    # DREAM-509 integration: the status rides in the failure record, so a 503 whose body names its own error code
    # is transient without reading the error's wording, and a 401 is an auth failure.
    from dream.tui.session_automation import classify_failure
    busy = {'is_error': True, 'subtype': 'request_failed',
            'failure': {'code': 'engine_overloaded_custom', 'message': 'try later', 'status': 503}}
    assert classify_failure(busy, '') == 'transient'
    denied = {'is_error': True, 'subtype': 'request_failed', 'failure': {'code': 'nope', 'status': 401}}
    assert classify_failure(denied, '') == 'auth'
    assert classify_failure({'is_error': True, 'subtype': 'empty_reply'}, '') == 'empty_reply'

