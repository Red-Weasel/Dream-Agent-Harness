"""App-owned session automation. All model turns run on the existing REPL task."""
from dataclasses import dataclass
import asyncio
import copy
import json
import os
from pathlib import Path
import re
import time

from .. import config
from ..core import turn_origin
from ..core.backends.base import Event
from ..core.session_automation_state import AutomationState
from ..core.session_schedule import SessionScheduler
from ..core.session_goal import (EvaluationInterrupted, GoalController, evaluate_goal, evaluator_identity,
                                 goal_evaluator_settings)

# DREAM-509: worker status rows that mean "still going". Any other status ends the worker, so one that ended
# "unknown" (it returned no output) is not waited for all session. A message receipt says nothing either way.
_WORKER_LIVE=frozenset({'queued','running','waiting','paused','pausing','stopping'})
_WORKER_NOTES=frozenset({'message_received','peer_message_received'})
# DREAM-509: a failed turn is classified from the result event's own fields. Words are read only where those
# name no kind, and as whole words: "Wrote 5030 bytes" is not an HTTP 503.
_INCOMPLETE={'length':'output_length','loop_detected':'loop_detected','incomplete_tool_call':'incomplete_tool_call',
             'generated_tool_json_invalid':'generated_tool_json_invalid'}
_TRANSPORT_CODES=frozenset({'transport_error','incomplete_stream','stream_protocol_error'})
_GENERIC=frozenset({'','success','request_failed','server_error'})
_WORDS=[(r'generated tool json invalid|deepseek41 completion: invalid json parameter','generated_tool_json_invalid'),
        (r'/reconnect\b','disconnected'),   # Claude's connection is gone until the owner reconnects: no retry helps
        (r'\bauthentication|\bunauthorized\b|\binvalid api key\b','auth'),
        (r'\binsufficient (?:credit|quota)|\bcredits exhausted\b','credits'),
        (r'\bcontext (?:length exceeded|overflow)\b','context_overflow'),
        (r'\bmodel (?:not found|unavailable)\b','model_unavailable'),
        (r'\brate limit|\btoo many requests\b','rate_limit'),(r'\busage limit','usage_limit')]
_STATUS=re.compile(r'\b(?:http|status|error)(?: code)?[\s:=(#]{1,3}(\d{3})\b')
_TRANSIENT=re.compile(r'\boverload|\bserver error\b|\bbad gateway\b|\bservice unavailable\b|\bgateway time-?out\b'
                      r'|\btimed out\b|timeout\b|connecterror\b|\bconnection (?:reset|dropped|closed|refused)\b'
                      r'|\bserver disconnected\b|\bstream ended early\b|\bincomplete chunked read\b')


def _status_kind(status):
    if status==401:return 'auth'
    if status==429:return 'rate_limit'
    return 'transient' if status==408 or 500<=status<600 else None


def classify_failure(result,error=''):
    """The kind of a failed turn, for the goal's retry policy (DREAM-509)."""
    data=result if isinstance(result,dict) else {}
    failure=data.get('failure') if isinstance(data.get('failure'),dict) else {}
    subtype,code=str(data.get('subtype') or '').lower(),str(failure.get('code') or '').lower()
    if subtype in _INCOMPLETE:return _INCOMPLETE[subtype]
    if subtype in {'context_overflow','context_stop'} or 'context' in code:return 'context_overflow'
    numbered=re.fullmatch(r'(?:http_)?(\d{3})',code)
    status=int(numbered.group(1)) if numbered else (failure.get('status') if type(failure.get('status')) is int
                                                     else data.get('api_error_status'))
    kind=_status_kind(status) if type(status) is int else None
    if kind is None and (subtype=='stream_error' or code in _TRANSPORT_CODES):kind='transient'
    if kind:return kind
    if subtype not in _GENERIC and not subtype.startswith('error'):
        # A subtype of Dream's own (a limit, a guard, a failed check) is the answer; its prose is not searched.
        return re.sub(r'[^a-z0-9_]+','_',subtype)[:60]
    # A generic failure: read what was said, the server's own words before Dream's.
    errors=data.get('provider_errors') if isinstance(data.get('provider_errors'),list) else []
    said=' \n'.join(item for item in (code,failure.get('message'),data.get('error'),*errors,error)
                    if isinstance(item,str) and item).lower().replace('_',' ')
    for pattern,kind in _WORDS:
        if re.search(pattern,said):return kind
    numbered=_STATUS.search(said)
    kind=_status_kind(int(numbered.group(1))) if numbered else None
    # an explicit server error inside the stream carries no HTTP status; it is the same class as a 5xx
    if kind or subtype=='server_error' or _TRANSIENT.search(said):return kind or 'transient'
    # No policy fits: the pause names the code the turn reported, when it reported one, not "unknown".
    return re.sub(r'[^a-z0-9_]+','_',code or ('' if subtype in {'success','error'} else subtype))[:60] or 'unknown'


@dataclass(frozen=True)
class AutomationReady:
    session_id: str


class SessionAutomation:
    def __init__(self, app):
        self.app, self.engine = app, app.engine
        self.session_id, self.workspace = self.engine.session_id, str(Path(app.workspace).resolve())
        self.scheduler = SessionScheduler(self.session_id, self.workspace, config.DATA_DIR,
                            clock=time.time, disabled=os.environ.get('DREAM_DISABLE_CRON')=='1')
        self.goal = GoalController(self.session_id, self.workspace,
                                  evaluator=self._evaluate,clock=time.time,timeout_source=self._evaluator_timeout)
        self.current_job, self.last_error, self.closed = None, None, False
        self.last_result=None   # DREAM-509: the turn's result event, whose subtype and failure say why it failed
        self.goal_inflight=False
        self.before_tools, self.before_tokens = 0, 0
        self.background = {}
        self.store = AutomationState(self.session_id)
        try:
            saved = self.store.read()
            if saved:self._restore(saved)
        except BaseException:
            self.store.close();raise

    def current(self):
        if (self.closed or self.app.engine is not self.engine
                or self.app.engine.session_id != self.session_id
                or str(Path(self.app.workspace).resolve()) != self.workspace):
            raise ValueError('The automation session changed; no stale action was applied')
        self.scheduler.disabled=os.environ.get('DREAM_DISABLE_CRON')=='1'
        if os.environ.get('DREAM_DISABLE_GOALS')=='1' and self.goal.state in {'active','evaluating','waiting_background'}:
            self.goal.pause('Goals disabled by DREAM_DISABLE_GOALS.')
        return self

    def _restore(self, saved):
        if saved.get('workspace')!=self.workspace or saved.get('moved_to'):
            raise ValueError('Automation checkpoint belongs to another workspace or was already resumed')
        self.scheduler.restore(saved['scheduler'])
        self.goal.restore(saved['goal'])
        if saved.get('goal_inflight'):
            self.goal.pause('Prior goal turn outcome is unconfirmed. Inspect effects before resuming.')

    def snapshot(self):
        return {'schema':1,'session_id':self.session_id,'workspace':self.workspace,
                'scheduler':self.scheduler.snapshot(),'goal':self.goal.snapshot(),'goal_inflight':self.goal_inflight}

    def status(self):
        goal=self.goal.status()
        if goal.get('condition') and not goal.get('model'):
            try: goal.update(evaluator_identity(self.engine))
            except ValueError as exc: goal['evaluator_warning']=str(exc)
        jobs=[{**j,'status':j['state']} for j in self.scheduler.listing()]
        return {'session_id':self.session_id,'available':not self.closed,
                'disabled':self.scheduler.disabled,'goals_disabled':os.environ.get('DREAM_DISABLE_GOALS')=='1','jobs':jobs,'goal':goal}

    def changed(self):
        self.current()
        try:self.store.write(self.snapshot())
        except (OSError,ValueError):
            self.app._automation_warning='Automation checkpoint could not be saved. No further automatic turn will run in this process. Inspect state before retrying.'
            self.app._automation_failed_session = (self.engine, self.session_id)
            self.closed=True;self.store.close()
            raise
        self.app.bus.publish(Event('automation',self.status()))

    def close(self):
        try:
            if not self.closed:self.store.write(self.snapshot())
        except (OSError, ValueError):
            self.app._automation_failed_session = (self.engine, self.session_id)
            self.app._automation_warning = 'Automation checkpoint could not be saved at shutdown. Inspect prior effects before explicitly resuming.'
        finally:
            self.closed=True;self.store.close()

    def clear_for_new_session(self):
        self.goal.clear()
        for job in self.scheduler.listing():
            if job['state'] not in {'expired','completed','cancelled','stopped'}:
                self.scheduler.delete(job['id'])
        self.changed();self.close()

    def resume_from(self, source_id):
        if source_id==self.session_id:return
        if self.scheduler.listing() or self.goal.status().get('condition'):
            raise ValueError('Clear this session’s automation before resuming another session’s jobs')
        source=AutomationState(source_id)
        try:
            saved=source.read()
            if saved is None:return
            if saved.get('workspace')!=self.workspace or saved.get('moved_to'):
                raise ValueError('Automation was already resumed or belongs to another workspace')
            adopted=copy.deepcopy(saved);adopted['session_id']=self.session_id
            for key in ('scheduler','goal'):adopted[key]['session_id']=self.session_id
            # Validate in detached objects before consuming the source. Claiming
            # the source first avoids duplicate fires if the destination write fails.
            probe_scheduler=SessionScheduler(self.session_id,self.workspace,config.DATA_DIR,clock=time.time,disabled=self.scheduler.disabled)
            probe_goal=GoalController(self.session_id,self.workspace,evaluator=self._evaluate,clock=time.time,
                                      timeout_source=self._evaluator_timeout)
            probe_scheduler.restore(adopted['scheduler']);probe_goal.restore(adopted['goal'])
            if adopted.get('goal_inflight'):probe_goal.pause('Prior goal turn outcome is unconfirmed. Inspect effects before resuming.')
            source.write({**saved,'moved_to':self.session_id})
            self.scheduler,self.goal=probe_scheduler,probe_goal
            self.changed()
        finally:source.close()

    def observe(self,event):
        if event.kind=='error':self.last_error=str(event.data)[:2000]
        elif event.kind=='result' and isinstance(event.data,dict):self.last_result=event.data
        elif event.kind=='agent_activity' and isinstance(event.data,dict):
            row=event.data;key=row.get('run_id') or row.get('task_id');status=row.get('status')
            # DREAM-509: only a worker's own status rows say whether it lives. A request or tool row carries
            # that call's status ("failed" there is a failed tool call, with the worker still at work).
            if key and isinstance(status,str) and row.get('kind','status')=='status' and status not in _WORKER_NOTES:
                if status in _WORKER_LIVE:self.background[key]=row.get('name') or row.get('agent') or key
                else:self.background.pop(key,None)

    def begin_turn(self, owner=False):
        self.current();self.last_error=self.last_result=None
        self.before_tools=getattr(self.app,'tool_count',0)
        self.before_tokens=getattr(self.engine,'session_tokens',0)
        if owner and self.goal.status().get('condition'):
            self.goal.owner_input();self.changed()

    def failure_kind(self):
        # Only recognized failure evidence gets a retry/reset policy; anything else pauses under its own name.
        return classify_failure(self.last_result,self.last_error or '')

    def background_work(self):
        found=list(self.background.values())
        backend=getattr(self.engine,'backend',None)
        for worker in getattr(backend,'_workers',{}).values():
            task=getattr(worker,'task',None)
            if (task is not None and not task.done()) or getattr(worker,'state',None) in {'running','paused','pausing','stopping'}:
                found.append(str(getattr(worker,'activity',{}).get('agent','Worker')))
        slots=getattr(backend,'_agent_slots',None)
        found.extend(str(item) for item in getattr(slots,'_background',()))
        return found[:50]

    def owner_pending(self):
        return (not self.app._gui_prompts.empty() or bool(getattr(self.app,'_typed_queue',None))
                or getattr(self.app,'_deferred_gui_prompt',None) is not None)

    async def after_turn(self, success, *, interrupted=False):
        if self.closed or self.app.engine is not self.engine:return
        if self.owner_pending():return
        state=self.goal.status()
        if not state.get('condition') or state['state'] in {'cleared','achieved','failed','paused'}:return
        # The evaluator sees only surfaced session transcript, never fresh file
        # reads or hidden thoughts. Its implementation bounds the excerpt further.
        rows=self.engine.store.session_turns(self.session_id,limit=200,latest=True)
        evidence=[{'role':r['role'],'content':r.get('content',''),'tool':r.get('tool_name','')} for r in rows
                  if r['role'] in {'user','assistant','tool','tool_use','tool_result','error','system'}]
        result=await self.goal.after_turn(evidence,success=success,interrupted=interrupted,
                    tool_calls=max(0,getattr(self.app,'tool_count',0)-self.before_tools),
                    background=self.background_work(),failure=None if success else self.failure_kind(),
                    tokens=max(0,getattr(self.engine,'session_tokens',0)-self.before_tokens))
        self.changed()
        self.app.renderer.system('Goal '+result['state']+': '+result.get('reason',''))
        self.app.bus.publish(Event('system','Goal '+result['state']+': '+result.get('reason','')))

    async def _evaluate(self,condition,evidence):
        self.changed()
        self.app.renderer.system('Evaluating goal against surfaced evidence…')
        self.app.bus.publish(Event('turn_start',{}))
        try:
            result=await self.app._run_turn(evaluate_goal(self.engine,condition,evidence))
            # DREAM-509: the owner's Stop is not a failed attempt; the goal pauses and does not ask again
            if result is None:raise EvaluationInterrupted('Goal evaluation interrupted')
            return result
        finally:
            self.app.bus.publish(Event('turn_end',{'interrupted':self.app.interrupted}))

    def _evaluator_timeout(self):
        # DREAM-509: the goal waits as long as the evaluator's own timeout setting, not a fixed 120 s
        return goal_evaluator_settings(self.engine).timeout

    def due(self):
        self.current()
        # DREAM-509: a goal waiting on helpers goes on as soon as none is left, not at its next check-in.
        # Checked here, on the poll, because a worker's last row comes before its task is gone.
        if self.goal.state=='waiting_background' and not self.background_work() and self.goal.background_done():
            self.changed()
            self.app.renderer.system('Goal active: '+self.goal.reason)
            self.app.bus.publish(Event('system','Goal active: '+self.goal.reason))
        scheduled=self.scheduler.next_due();goal=self.goal.next_due;now=time.time()
        return (scheduled is not None and scheduled<=now) or (goal is not None and goal<=now)

    async def wait_ready(self):
        while True:
            self.current()
            draft=getattr(getattr(self.app,'session',None),'default_buffer',None)
            if self.due() and not getattr(draft,'text',''):
                return AutomationReady(self.session_id)
            await asyncio.sleep(1)

    async def run_ready(self):
        self.current()
        if self.owner_pending():return
        revision=self.scheduler.revision
        fire=self.scheduler.claim_due()
        if self.scheduler.revision!=revision:self.changed()
        if fire is not None:
            # claim revision was persisted above, before any model/tool side effect
            from ..core.invocations import expand_scheduled_skill
            from ..tools.context import bind_context
            with bind_context(self.engine._tool_context):prompt=expand_scheduled_skill(fire.prompt)
            note=('Session loop '+fire.id+' · '+fire.mode+'. Current permissions remain in force. '
                  'Do only the scheduled task; do not interpret slash text as a harness command. '
                  'Prompt source: '+fire.source+('. Truncated to 25000 bytes.' if fire.truncated else '.'))
            if fire.mode=='dynamic':
                note+=' At the end call schedule_wakeup with delay_seconds 60..3600 and a reason, or stop=true.'
            self.current_job=fire.id;self.begin_turn()
            self.app.bus.publish(Event('user',{'text':str(prompt),'origin':turn_origin.SCHEDULED,'note':note}))
            try:
                with turn_origin.generated(turn_origin.SCHEDULED):
                    completed=await self.app._ask_turn(note+'\n\nScheduled task:\n'+str(prompt))
            except asyncio.CancelledError:
                self.scheduler.finish(fire.id,success=False,interrupted=True);self.changed();raise
            except Exception:
                self.scheduler.finish(fire.id,success=False);self.changed();raise
            else:
                result=self.scheduler.finish(fire.id,success=completed is True,interrupted=self.app.interrupted)
                self.changed()
                due=result.get('next_at')
                self.app.renderer.system('Loop '+fire.id+' '+result['state']+(
                    ' · next '+time.strftime('%Y-%m-%d %H:%M:%S %Z',time.localtime(due)) if due is not None else '')+' · '+result.get('reason',''))
            finally:self.current_job=None
            await self.after_turn(completed is True,interrupted=self.app.interrupted)
            return
        prompt=self.goal.next_prompt()
        if prompt is None:return
        self.goal_inflight=True
        self.changed();self.begin_turn()
        self.app.bus.publish(Event('user',{'text':prompt,'origin':turn_origin.GOAL,'note':'Goal continuation. Permissions unchanged.'}))
        try:
            with turn_origin.generated(turn_origin.GOAL):
                completed=await self.app._ask_turn(prompt)
        except asyncio.CancelledError:
            await self.after_turn(False,interrupted=True);raise
        except Exception:
            await self.after_turn(False);raise
        else:await self.after_turn(completed is True,interrupted=self.app.interrupted)
        finally:
            self.goal_inflight=False
            if not self.closed:self.changed()

    def command(self, kind, argument):
        if kind=='loop':
            argument = argument.strip()
            if argument=='list':return self.status()
            parts = argument.split(None, 1)
            if parts and parts[0]=='delete':
                if len(parts)!=2:
                    raise ValueError('Usage: /loop delete ID')
                result=self.scheduler.delete(parts[1])
            elif argument in {'stop','cancel'}:
                result={'cancelled':self.scheduler.cancel_pending_dynamic()}
            else:
                from ..core.session_schedule import parse_loop
                if self.engine.provider.kind == 'cli' and parse_loop(argument)[0] is None:
                    raise ValueError('Self-paced loops need lead-scoped scheduler tools. This CLI bridge cannot identify delegated callers; use /loop 5m TASK instead.')
                result=self.scheduler.create_loop(argument)
        elif kind=='goal':
            value=argument.strip()
            if not value:return self.status()['goal']
            if value.lower() in {'clear','stop','off','reset','none','cancel'}:result=self.goal.clear()
            else:
                if os.environ.get('DREAM_DISABLE_GOALS')=='1':raise ValueError('Goals are disabled by DREAM_DISABLE_GOALS')
                goal_evaluator_settings(self.engine)  # fail before work if tool-free evaluation unsupported
                result=self.goal.set(value);result.update(evaluator_identity(self.engine))
        else:raise ValueError('Unknown automation command')
        self.changed();return result

    def control(self,payload):
        self.current();action=payload.get('action')
        if action=='automation_status':return self.status()
        if payload.get('session_id')!=self.session_id:raise ValueError('Automation session changed. Refresh before retrying.')
        if action=='automation_delete':self.scheduler.delete(payload.get('id'))
        elif action=='automation_pause_goal':self.goal.pause()
        elif action=='automation_clear_goal':self.goal.clear()
        elif action=='automation_resume_goal':
            if os.environ.get('DREAM_DISABLE_GOALS')=='1':raise ValueError('Goals disabled by DREAM_DISABLE_GOALS.')
            self.goal.owner_input()
        elif action=='automation_cancel_dynamic':self.scheduler.cancel_pending_dynamic()
        elif action=='automation_stop_all':
            self.goal.pause()
            for job in self.scheduler.listing():
                if job['state'] not in {'expired','completed','cancelled','stopped'}:self.scheduler.delete(job['id'])
        else:raise ValueError('Unknown automation action')
        self.changed();return self.status()


class AutomationControls:
    def _automation(self,create=True):
        current=getattr(self,'_session_automation',None)
        if current is not None:
            if (current.engine is self.engine and current.session_id==self.engine.session_id
                    and current.workspace==str(Path(self.workspace).resolve()) and not current.closed):return current.current()
            current.close();self._session_automation=None
        if not create:return None
        if getattr(self, '_automation_failed_session', None) == (self.engine, self.engine.session_id):
            raise ValueError('Automation stopped after a checkpoint failure. Start a new session and explicitly resume after inspecting prior effects.')
        if getattr(self,'bot',None) is not None:raise ValueError('Session automation is not available in bot sessions')
        current=SessionAutomation(self);self._session_automation=current
        return current

    async def run_goal(self, condition):
        """Headless completion goal, using the same serial controller as chat."""
        runtime = None
        try:
            await self.start()
            runtime = self._automation()
            runtime.command('goal', condition)
            while True:
                from ..tools.widgets import end_requested
                if runtime.owner_pending():
                    runtime.goal.pause('Owner input is waiting. Continue in an interactive session.');runtime.changed()
                if end_requested():
                    runtime.goal.pause('The lead requested the session to end.');runtime.changed()
                status = runtime.goal.status()
                if status['state'] in {'achieved', 'failed', 'cleared', 'paused'}:
                    return status
                if runtime.due():
                    await runtime.run_ready()
                else:
                    await asyncio.sleep(1)
        finally:
            if runtime is not None:
                print('DREAM_GOAL_RESULT_JSON: ' + json.dumps(runtime.goal.status(), sort_keys=True), flush=True)
            await self._shutdown(allow_consolidation=False)

    async def _ask_owner(self,prompt,origin=None,**kwargs):
        from contextlib import nullcontext
        automation=self._automation(False)
        if automation is not None:automation.begin_turn(owner=True)
        try:
            with turn_origin.generated(origin) if origin else nullcontext():
                completed=await self._ask(prompt,**kwargs)
        except Exception:
            if automation is not None:await automation.after_turn(False,interrupted=self.interrupted)
            raise
        else:
            if automation is not None:await automation.after_turn(completed is True,interrupted=self.interrupted)
        return completed

    def _bind_automation(self):
        context=getattr(self.engine,'_tool_context',None)
        engine=self.engine
        session_id=engine.session_id
        def bound():
            if self.engine is not engine or engine.session_id != session_id or getattr(self,'_council_pending',None) is not None:
                raise ValueError('Scheduling belongs to the current owner lead, not a stale or Council context')
            if engine.provider.kind == 'cli':raise ValueError('Scheduler tools are unavailable through CLI bridges without delegated-caller identity. Use /loop commands or Automation controls.')
            from ..tools.context import ctx
            from ..core.backends.openai_compat import active_worker
            if active_worker() is not None:raise ValueError('Scheduling is available to the session lead only, not a delegated worker')
            if ctx() is not context:raise ValueError('Scheduling is not available to this worker context')
            return self._automation().current()
        if context is not None:context.session_automation=bound

    def _automation_reset(self):
        current=self._automation(False)
        if current is not None:current.clear_for_new_session()
        self._session_automation=None

    def _automation_status(self):
        current=self._automation(False)
        return current.status() if current else {'session_id':self.engine.session_id,'available':True,
                  'disabled':os.environ.get('DREAM_DISABLE_CRON')=='1','goals_disabled':os.environ.get('DREAM_DISABLE_GOALS')=='1','jobs':[],
                  'warning':getattr(self,'_automation_warning',''),
                  'goal':{'state':'cleared','condition':'','reason':''}}
