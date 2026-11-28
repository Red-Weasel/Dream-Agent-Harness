"""DREAM-340: explicit roles survive retirement; shared account tests never contact providers."""
import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dream.core.engine import Engine
from dream.core.moe import MoeConfig
from dream.core.providers import get_provider
from dream.gui.bus import EventBus
from dream.tui.app import App


@pytest.fixture
def app(tmp_path):
    obj = App.__new__(App)
    obj.workspace = tmp_path
    obj.provider = 'machx'
    obj.mode = 'ask'
    obj.model = 'local-model'
    obj.provider_label = 'MachX'
    obj.provider_kind = 'machx'
    obj._gui_prompts = asyncio.Queue(maxsize=32)
    obj._deferred_gui_prompt = None
    obj._council_pending = None
    obj._accepting_input = True
    obj._active_loop = None
    obj.interrupted = False
    obj.bus = EventBus()
    obj.renderer = SimpleNamespace(system=lambda text: None)
    obj.engine = SimpleNamespace(_moe=None, model='local-model', provider=get_provider('machx'),
        provider_label='MachX', session_id='session-a', effort=None, shared_signin=False,
        _backend_available=True)
    obj._studio_session_info = lambda: {'session_id': obj.engine.session_id}
    return obj


@pytest.mark.asyncio
async def test_roster_work_without_an_explicit_role_cannot_run(app):
    with pytest.raises(ValueError, match='explicit role'):
        await app._work_council('do work')


@pytest.mark.asyncio
async def test_main_switch_keeps_consumer_task_and_strips_advisors(app):
    owner = asyncio.current_task()
    seen = []
    async def configure(cfg, model=None):
        assert asyncio.current_task() is owner
        seen.append(cfg)
        app.engine._moe = cfg
        app.engine.model = model
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.provider_label = 'Codex'
    app.engine.configure_council = configure
    payload = dict(action='agent_configure', session_id='session-a', model='chosen',
                   config=asdict(MoeConfig('codex', ['anthropic'])))
    waiter = asyncio.create_task(app._runtime_control(payload))
    request = await asyncio.wait_for(app._gui_prompts.get(), 1)
    await app._execute_council_control(request)
    result = await waiter
    assert seen[0].advisors == []
    assert result['config']['orchestrator'] == 'codex'
    assert result['config']['advisors'] == []
    assert result['model'] == 'chosen'
    assert app._council_pending is None
    assert 'Council' not in str(app.bus.conversation.snapshot())


@pytest.mark.asyncio
async def test_agent_admission_requires_current_session_and_explicit_provider(app):
    with pytest.raises(ValueError, match='Select a provider'):
        await app._runtime_control({'action': 'agent_work', 'question': 'work'})
    with pytest.raises(ValueError, match='session changed'):
        await app._runtime_control({'action': 'agent_configure', 'session_id': 'old'})
    assert app._gui_prompts.empty()
    app._accepting_input = False
    with pytest.raises(ValueError, match='Wait'):
        await app._runtime_control({'action': 'agent_work'})


@pytest.mark.asyncio
async def test_pending_configuration_fenced_after_session_change(app):
    app.engine.configure_council = AsyncMock()
    payload = dict(action='agent_configure', session_id='session-a', config=asdict(MoeConfig('codex', [])))
    waiter = asyncio.create_task(app._runtime_control(payload))
    request = await asyncio.wait_for(app._gui_prompts.get(), 1)
    app.engine.session_id = 'session-b'
    await app._execute_council_control(request)
    with pytest.raises(ValueError, match='session changed'):
        await waiter
    app.engine.configure_council.assert_not_called()


def test_saved_config_is_not_mutated_and_shared_provider_is_explicit(tmp_path):
    cfg = MoeConfig('codex', ['anthropic'], advisor_models={'anthropic': 'old'})
    cli = Engine(provider='codex', model='selected', workspace=tmp_path, moe=cfg)
    shared = Engine(provider='codex', model='selected', workspace=tmp_path, shared_signin=True)
    assert cli.provider.kind == 'cli'
    assert cli._moe.advisors == [] and cfg.advisors == ['anthropic']
    assert shared.provider.kind == 'openai' and shared.bot is None
    assert shared._session_provider(get_provider('anthropic')).kind == 'openai'
    assert shared._session_provider(get_provider('machx')).key == 'machx'
    assert shared._session_provider(get_provider('openai')).api_key_env == 'OPENAI_API_KEY'


@pytest.mark.asyncio
async def test_shared_lead_uses_existing_transport_without_bot_scope(tmp_path, monkeypatch):
    from dream.core import engine as module
    from dream.core.backends import direct
    monkeypatch.setattr(module, 'resolve_profile', lambda *a, **k: SimpleNamespace(vision_helper=None))
    monkeypatch.setattr(module, 'session_vision', lambda *a: {'enabled': True})
    engine = Engine(provider='codex', model='chosen', workspace=tmp_path, shared_signin=True)
    engine._built_tools = {'tools': []}
    engine._system_prompt = lambda: 'normal Dream prompt'
    engine._can_use_tool = lambda *a: None
    engine._tool_context = SimpleNamespace()
    engine.effort = None
    monkeypatch.setattr('dream.core.subagents.local_subagents', lambda: {})
    sentinel = object()
    calls = []
    monkeypatch.setattr(direct, 'make_transport', lambda *a, **kw: (calls.append((a, kw)) or sentinel))
    monkeypatch.setattr(module, 'OpenAICompatBackend', lambda **kw: SimpleNamespace(**kw))
    backend = await engine._create_backend()
    assert backend.transport is sentinel and backend.worker_messaging is True
    assert backend.system_prompt == 'normal Dream prompt'
    assert calls[0][1]['root'] is None
    assert calls[0][1]['session_id'] == engine.session_id


class Transport:
    def __init__(self, body, status=200):
        self.body, self.status, self.calls, self.closed = body, status, [], False
    async def open(self): pass
    async def aclose(self): self.closed = True
    async def post(self, payload):
        import json
        from dream.core.backends.transports.base import Posted
        self.calls.append(payload)
        return Posted(self.status, json.dumps(self.body), {})


def answer(**message):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': 'Review evidence', **message}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 4}}


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['anthropic', 'codex', 'grok', 'antigravity', 'copilot'])
async def test_shared_review_one_tool_free_call_and_close(monkeypatch, provider):
    from dream.core import bench_calls
    from dream.core.backends import direct
    transport = Transport(answer())
    monkeypatch.setattr(direct, 'make_transport', lambda *a, **kw: transport)
    monkeypatch.setattr(bench_calls.moe, '_consult_cli', AsyncMock(side_effect=AssertionError('CLI fallback')))
    monkeypatch.setattr(bench_calls.moe, '_consult_anthropic', AsyncMock(side_effect=AssertionError('SDK fallback')))
    spec = dict(provider=provider, model='chosen', effort=None, mode='review', prompt='Find problems',
                timeout_seconds=1, session_id='session-a')
    result = await bench_calls.invoke(spec, 'quoted evidence', shared_signin=True)
    assert result['outcome'] == 'ok' and result['usage_source'] == 'provider'
    assert len(transport.calls) == 1 and transport.closed
    assert transport.calls[0]['tools'] == [] and transport.calls[0]['tool_choice'] == 'none'
    assert transport.calls[0]['max_tokens'] == 4096


@pytest.mark.asyncio
@pytest.mark.parametrize('body,status', [(answer(tool_calls=[{'function': {'name':'run_bash'}}]),200),
    ({'error':{'message':'PRIVATE TOKEN'}},401), ({'error':{'message':'rate limit'}},429),
    ({'choices': []},200), (answer(refusal='no'),200)])
async def test_shared_review_refuses_tools_errors_and_malformed_without_retry(monkeypatch, body, status):
    from dream.core import bench_calls
    transport = Transport(body, status)
    monkeypatch.setattr('dream.core.backends.direct.make_transport', lambda *a, **kw: transport)
    spec = dict(provider='codex', model='chosen', effort=None, mode='review', prompt='Review',
                timeout_seconds=1, session_id='session-a')
    result = await bench_calls.invoke(spec, 'evidence', shared_signin=True)
    assert result['outcome'] == 'unavailable'
    assert len(transport.calls) == 1 and transport.closed
    assert 'PRIVATE TOKEN' not in str(result)


@pytest.mark.asyncio
async def test_role_workspace_success_restores_main_and_preserves_generated_origin(app, monkeypatch):
    from dream.core import turn_origin
    transitions = []
    async def configure(cfg, model=None):
        transitions.append((cfg.orchestrator, model))
        app.engine._moe = cfg
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.model = model
        app.engine.provider_label = cfg.orchestrator
    async def ask(prompt):
        assert 'Agent work' in prompt and 'Council' not in prompt
        assert turn_origin.owner_words(turn_origin.current.get(), prompt) == 'Inspect tests'
        return True
    app.engine.configure_council = configure
    app._ask = ask
    result = await app._work_council('Inspect tests', selection={'provider':'codex','model':'selected','effort':None})
    assert result == {'completed':['codex'], 'main_restored':True}
    assert transitions == [('codex','selected'), ('machx','local-model')]
    assert app.engine._moe is None
    assert 'Council' not in str(app.bus.conversation.snapshot())


@pytest.mark.asyncio
async def test_role_worker_failure_restores_main_without_replay(app):
    calls = []
    async def configure(cfg, model=None):
        calls.append(cfg.orchestrator)
        app.engine._moe = cfg
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.model = model
        app.engine.provider_label = cfg.orchestrator
    app.engine.configure_council = configure
    app._ask = AsyncMock(return_value=False)
    with pytest.raises(ValueError, match='did not complete'):
        await app._work_council('Inspect tests', selection={'provider':'codex','model':'selected','effort':None})
    assert calls == ['codex', 'machx']
    app._ask.assert_awaited_once()
    assert app.engine._moe is None


@pytest.mark.asyncio
async def test_shared_review_cancellation_closes_transport(monkeypatch):
    from dream.core import bench_calls
    entered = asyncio.Event()
    class Waiting(Transport):
        async def post(self, payload):
            self.calls.append(payload)
            entered.set()
            await asyncio.Event().wait()
    transport = Waiting(answer())
    monkeypatch.setattr('dream.core.backends.direct.make_transport', lambda *a, **kw: transport)
    spec = dict(provider='codex', model='chosen', effort=None, mode='review', prompt='Review',
                timeout_seconds=30, session_id='session-a')
    task = asyncio.create_task(bench_calls.invoke(spec, 'evidence', shared_signin=True))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.closed and len(transport.calls) == 1


@pytest.mark.asyncio
async def test_agent_runtime_real_launch_and_retry_use_owned_action_names(tmp_path, monkeypatch):
    monkeypatch.setattr("dream.core.bench_calls.agent_choices", lambda **kw: [])
    from uuid import uuid4
    from dream.gui.dream_agents import AgentRuntime, DefinitionStore
    calls, runs = [], []
    async def dispatch(payload):
        calls.append(payload)
        if payload['action'] == 'agent_status':
            return {'main_available':True, 'busy':False}
        if payload['action'] == 'session_agent_start':
            row = {'run_id':payload['run_id'], 'session_id':payload['session_id'], 'state':'completed', 'result':'Checked actual project'}
            runs.append(row)
            return row
        if payload['action'] == 'session_agent_status':
            return {'runs':runs}
    runtime = AgentRuntime(EventBus(), session=lambda: {'session_id':'s','shared_signin':True},
                           dispatch=dispatch, store=DefinitionStore(tmp_path/'roles.json'))
    request = {'action':'run','id':'researcher','revision':0,'session_id':'s','request_id':uuid4().hex}
    await asyncio.wait_for(runtime.control(request), 3)
    await asyncio.wait_for(asyncio.gather(*runtime.tasks.values()), 3)
    await asyncio.wait_for(runtime.control(request), 3)
    assert sum(c['action'] == 'session_agent_start' for c in calls) == 1
    assert not any(c['action'].startswith(('council', 'bench')) or c['action']=='agent_review' for c in calls)
    assert runtime.runs[request['request_id']]['state'] == 'completed'
    await asyncio.wait_for(runtime.close(), 3)


@pytest.mark.asyncio
async def test_shared_model_switch_rebuilds_transport_instead_of_reusing_wire_card(tmp_path):
    engine = Engine(provider='anthropic', model='claude-haiku-4-5', workspace=tmp_path, shared_signin=True)
    engine.backend = SimpleNamespace(set_model=AsyncMock())
    engine.configure_council = AsyncMock()
    await engine.set_model('claude-opus-5-5')
    engine.configure_council.assert_awaited_once()
    assert engine.configure_council.call_args.kwargs['model'] == 'claude-opus-5-5'
    assert engine.configure_council.call_args.args[0].orchestrator == 'anthropic'
    engine.backend.set_model.assert_not_called()
