"""Explicit Council controls, executed on the App's provider lifecycle task."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace

from rich.text import Text

from ..core import turn_origin
from ..core.backends.base import Event


@dataclass
class CouncilRequest:
    payload: dict
    future: asyncio.Future


class CouncilControls:
    def _publish_council_activity(self, task_id, member, state, detail='', *, model=None):
        if model is None:
            model = self.engine.model if self.engine.provider.key == member else (self.engine._moe.advisor_models.get(member) if self.engine._moe else None)
        row = {'task_id': task_id, 'member': member, 'role': 'active worker',
               'state': state, 'detail': str(detail)[:1000],
               'workspace': str(self.workspace), 'model': model,
               'observed_at': datetime.now(timezone.utc).isoformat(),
               'source': 'Dream Agents lifecycle', 'ownership': 'sequential workspace writer'}
        rows = getattr(self, '_council_activity', [])
        self._council_activity = [r for r in rows if r['task_id'] != task_id][-31:] + [row]
        self.bus.publish(Event('council_activity', dict(row)))

    def _council_busy(self):
        return (not getattr(self, '_accepting_input', False)
                or getattr(self, '_council_pending', None) is not None
                or not self._gui_prompts.empty()
                or getattr(self, '_deferred_gui_prompt', None) is not None
                or getattr(self, '_active_loop', None) is not None)

    def _current_council_config(self):
        from ..core.moe import MoeConfig
        cfg = self.engine._moe or MoeConfig(self.engine.provider.key, [])
        active_effort = getattr(self.engine, 'effort', cfg.orchestrator_effort)
        if active_effort:
            if self.engine.provider.key in {'openai', 'xai'}:
                from ..core import effort
                if effort.normalize(active_effort) is not None:
                    active_effort = effort.for_openai(active_effort)['reasoning_effort']
            elif self.engine.provider.key == 'anthropic':
                active_effort = {'med': 'medium', 'ultra': 'max'}.get(active_effort, active_effort)
            elif active_effort == 'med':
                active_effort = 'medium'
        return replace(cfg, orchestrator_effort=active_effort, advisors=[], advisor_models={}, advisor_efforts={})

    def _council_status(self):
        from ..core.bench_calls import agent_choices
        cfg = self._current_council_config()
        backend = getattr(self.engine, 'backend', None)
        capability_status = getattr(backend, 'capability_status', None)
        capabilities = capability_status() if self.engine.provider.key == 'machx' and callable(capability_status) else None
        available = getattr(self.engine, '_backend_available', True)
        return {'config': asdict(cfg), 'model': self.engine.model,
                'main_transport': 'shared' if (bool(getattr(self.engine, 'shared_signin', False))
                    or self.engine.provider.kind == 'openai') else 'native',
                'choices': agent_choices(shared_signin=bool(getattr(self.engine, 'shared_signin', False)), model=self.engine.model, capabilities=capabilities),
                'busy': self._council_busy(), 'main_available': available,
                'activity': list(getattr(self, '_council_activity', [])),
                'warning': getattr(self, '_council_work_warning', '') if available else 'The main agent is disconnected after an incomplete handoff. Start a new Dream application to recover.'}

    async def _queue_council_control(self, payload):
        if self._council_busy():
            raise ValueError('Wait for the current turn, queued input or agent action to finish.')
        if payload.get('action') == 'agent_work':
            if self._direct_work_selection(payload) is None:
                raise ValueError('Select a provider and session for this role.')
        if payload.get('action') == 'agent_configure' and payload.get('session_id') is not None:
            if payload['session_id'] != self.engine.session_id:
                raise ValueError('The session changed; refresh the lead agent selection.')
        future = asyncio.get_running_loop().create_future()
        # A disconnected HTTP client must not cancel a provider handoff midway.
        # Its outcome remains in the transcript and refreshed Council status.
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        request = CouncilRequest(dict(payload), future)
        self._council_pending = request
        self._gui_prompts.put_nowait(request)
        return await asyncio.shield(future)

    def _stop_dream_agent_work(self, payload):
        """Cancel only the exact Council work request admitted for this role."""
        request = getattr(self, '_council_pending', None)
        if (not isinstance(payload, dict) or payload.get('action') != 'agent_work'
                or request is None or request.payload != payload or request.future.done()):
            return {'stopped': False}
        active = getattr(self, '_executing_council_request', None)
        if active is not request:
            request.future.cancel()
            self._council_pending = None
            return {'stopped': True}
        target = getattr(self, '_turn_interrupt_target', None)
        if target is None or target.done():
            target = getattr(self, '_interrupt_target', None)
        if target is None or target.done():
            return {'stopped': False}
        target.cancel()
        return {'stopped': True}

    async def _execute_council_control(self, request):
        self._executing_council_request = request
        self.bus.publish(Event('turn_start', {}))
        result = None
        failure = None
        try:
            payload = request.payload
            if payload['action'] == 'agent_configure':
                from ..core.council_config import parse_config
                cfg = replace(parse_config(payload.get('config')), advisors=[], advisor_models={}, advisor_efforts={})
                if payload.get('session_id') is not None and payload['session_id'] != self.engine.session_id:
                    raise ValueError('The session changed; refresh the lead agent selection.')
                await self.engine.configure_council(cfg, model=payload.get('model'))
                self._council_work_warning = ''
                self.moe = self.engine._moe
                self.provider = self.engine.provider.key
                self.model = self.engine.model
                self.provider_label = self.engine.provider_label
                self.provider_kind = self.engine.provider.key
                text = f'Lead agent updated: {self.provider_label}.'
                self.renderer.system(text)
                self.bus.publish(Event('system', text))
            elif payload['action'] == 'agent_work':
                # Provider connect/disconnect must remain on this lifecycle task;
                # _ask owns cancellation of each member's generation task.
                selection = self._direct_work_selection(payload)
                result = await self._work_council(payload.get('question'), payload.get('advisor'),
                                                  selection=selection)
            else:
                raise ValueError('Unknown agent action')
        except asyncio.CancelledError:
            failure = ValueError('Dream closed before the agent action completed. Check its state before retrying.')
            raise
        except Exception as exc:
            failure = ValueError(str(exc))
            self.bus.publish(Event('error', str(exc)))
        finally:
            self._executing_council_request = None
            self._council_pending = None
            self.bus.publish(Event('hello', self._studio_session_info()))
            self.bus.publish(Event('turn_end', {}))
            if not request.future.done():
                if failure:
                    request.future.set_exception(failure)
                else:
                    if result is None:
                        result = self._council_status()
                        result['busy'] = False
                    request.future.set_result(result)

    def _sync_council_main(self):
        self.moe = self.engine._moe
        self.provider = self.engine.provider.key
        self.model = self.engine.model
        self.provider_label = self.engine.provider_label
        self.provider_kind = self.engine.provider.key

    def _direct_work_selection(self, payload):
        """Explicit bench workspace turn; legacy roster requests stay unchanged."""
        if not {'provider', 'model', 'effort', 'session_id'}.intersection(payload):
            return None
        from ..core.council_config import provider_choices, validate_effort, validate_model
        if set(payload) - {'action', 'provider', 'model', 'effort', 'session_id', 'question'}:
            raise ValueError('Direct workspace work accepts provider, model, effort, session_id and question only.')
        engine = self.engine
        session = payload.get('session_id')
        if not isinstance(session, str) or not session or session != getattr(engine, 'session_id', None):
            raise ValueError('The active session changed; review it before launching workspace work.')
        if not getattr(engine, '_backend_available', True) or getattr(engine, '_handoff_unavailable', ''):
            raise ValueError('The main agent is disconnected; recover its session before starting workspace work.')
        question = payload.get('question')
        if not isinstance(question, str) or not question.strip() or len(question) > 8000:
            raise ValueError('Enter a workspace task of 1–8000 characters.')
        provider = payload.get('provider')
        if not isinstance(provider, str):
            raise ValueError('Choose a workspace task provider.')
        from ..core.bench_calls import agent_choices, shared_model, SHARED_PROVIDERS
        shared = bool(getattr(engine, 'shared_signin', False))
        choice = next((c for c in agent_choices(shared_signin=shared) if c['key'] == provider), None)
        if choice is None or not choice['available']:
            raise ValueError('Workspace task provider is unavailable. ' + (choice.get('note', '') if choice else ''))
        raw_model = payload.get('model', '')
        if not isinstance(raw_model, str):
            raise ValueError('Model must be text.')
        model = validate_model(raw_model, allow_empty=True) if raw_model else ''
        if shared and provider in SHARED_PROVIDERS:
            model = shared_model(provider, model)
        effort = payload.get('effort')
        if effort is not None:
            validate_effort(provider, effort, model or None)
        return {'provider': provider, 'model': model, 'effort': effort}

    async def _work_council(self, question, advisor=None, *, selection=None):
        """Give members full editing turns, then hand back to the original main.

        Shared workspace writers take turns. Each uses the ordinary turn and
        permission path; private read-only consultations remain independent.
        Do not move provider handoffs into a child task (SDK cancel scopes).
        """
        if not isinstance(question, str) or not question.strip() or len(question) > 8000:
            raise ValueError('Enter an agent task of 1–8000 characters.')
        original = self.engine._moe
        absent_roster = original is None
        if selection is None:
            raise ValueError('Select an explicit role provider in Chat > Dream Agents.')
        members = [selection['provider']]
        original_model = self.engine.model
        original = self._current_council_config()
        completed = []
        switched = False
        task_id = None
        member = None
        try:
            for member in members:
                task_id = uuid.uuid4().hex
                model = selection['model'] if selection else original.advisor_models.get(member, '')
                effort = selection['effort'] if selection else original.advisor_efforts.get(member)
                self._publish_council_activity(task_id, member, 'queued', model=model)
                cfg = replace(original, orchestrator=member,
                              orchestrator_effort=effort)
                await self.engine.configure_council(cfg, model=model)
                switched = True
                self._sync_council_main()
                label = f'Agent work · {self.provider_label} · {self.model or "provider default"}'
                self.renderer.system(label)
                self.bus.publish(Event('system', label))
                session_info = getattr(self, '_studio_session_info', None)
                if callable(session_info):
                    self.bus.publish(Event('hello', session_info()))
                prompt = (f'{label}\nYou are taking an active work turn in the current workspace. '
                          'Follow the user task below; use available tools when needed and verify work you perform. '
                          'Inspect existing files and prior agent work before editing; preserve unrelated changes. '
                          'Report actual changes, checks and any unfinished work for the main agent.\n\n'
                          f'User task:\n{question.strip()}')
                self._publish_council_activity(task_id, member, 'running')
                # Dream's wrapper around the owner's task: marked, and the Fresh start handoff lists the task
                # in the owner's own words (turn_origin.owner_words).
                with turn_origin.generated(turn_origin.COUNCIL):
                    success = await self._ask(prompt)
                if self.interrupted:
                    raise ValueError('Agent work interrupted; inspect partial work before retrying.')
                if success is not True:
                    raise ValueError('Agent did not complete successfully; inspect partial work before retrying.')
                completed.append(member)
                self._publish_council_activity(task_id, member, 'completed')
                task_id = None
        except BaseException as exc:
            if task_id:
                state = 'interrupted' if isinstance(exc, asyncio.CancelledError) or self.interrupted else 'failed'
                self._publish_council_activity(task_id, member, state, str(exc))
            raise
        finally:
            if switched:
                try:
                    await self.engine.configure_council(original, model=original_model or '')
                    if absent_roster:
                        # configure_council accepts a config object; preserve an
                        # originally unconfigured Council after restoring main.
                        self.engine._moe = None
                except BaseException as exc:
                    self._sync_council_main()
                    self._council_work_warning = 'The original main could not be restored. Check the current selection and existing work before continuing.'
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    raise RuntimeError('Agent work ended but could not restore the original main. '
                                       'Check Dream Agents and existing files before continuing; no task was replayed.') from exc
            self._sync_council_main()
        self._council_work_warning = ''
        text = 'Agent work finished. Control returned to the main agent; review the transcript and changed files.'
        self.bus.publish(Event('system', text))
        return {'completed': completed, 'main_restored': True}
