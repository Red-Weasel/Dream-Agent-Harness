"""Lead/role actions retain serialized lifecycles after Council retirement.

Further retirement, transport and permission coverage: test_council_retirement.py.
"""
import asyncio
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest
from rich.console import Console

from dream.core.backends.base import Event
from dream.core.moe import MoeConfig
from dream.core.providers import get_provider
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tui.app import App


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("dream.core.bench_calls.agent_choices", lambda **kw: [{"key": "codex", "available": True}])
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
    obj._interrupt_target = None
    obj._active_loop = None
    obj.interrupted = False
    obj.moe = None
    obj.bus = EventBus()
    obj.bus.publish(Event('user', 'Keep my existing conversation'))
    obj.renderer = SimpleNamespace(console=Console(record=True), system=lambda text: None)
    obj.engine = SimpleNamespace(_moe=None, model='local-model', provider=get_provider('machx'),
                                 provider_label='MachX', session_id='original-session', effort=None,
                                 vision_status=lambda: {'state': 'off', 'enabled': False, 'source': 'fixture'})
    return obj


async def test_configure_runs_on_consumer_task_and_preserves_history(app):
    owner = asyncio.current_task()
    async def configure(cfg, model=None):
        assert asyncio.current_task() is owner, 'Provider lifetime crossed into HTTP task'
        app.engine._moe = cfg
        app.engine.model = model
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.provider_label = 'ChatGPT · Codex'
    app.engine.configure_council = configure
    cfg = asdict(MoeConfig('codex', ['machx']))
    waiter = asyncio.create_task(app._runtime_control({'action': 'agent_configure', 'config': cfg, 'model': 'chosen'}))
    try:
        request = await asyncio.wait_for(app._gui_prompts.get(), 1)
        assert app.provider == 'machx'
        await app._execute_council_control(request)
        result = await waiter
        assert result['config']['orchestrator'] == 'codex'
        assert app.provider == 'codex' and app.model == 'chosen'
        assert app.engine.session_id == 'original-session'
        assert app.bus.conversation.snapshot()['events'][0]['data'] == 'Keep my existing conversation'
        assert app._council_pending is None
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize('busy', ['turn', 'queued', 'pending'])
async def test_mutation_refuses_busy_session_without_queuing(app, busy):
    if busy == 'turn':
        app._accepting_input = False
    elif busy == 'queued':
        app._gui_prompts.put_nowait('already queued')
    else:
        app._council_pending = object()
    before = app._gui_prompts.qsize()
    with pytest.raises(ValueError, match='Wait|busy'):
        await app._runtime_control({'action': 'agent_configure', 'config': asdict(MoeConfig('codex', []))})
    assert app._gui_prompts.qsize() == before


async def test_new_prompt_cannot_race_pending_handoff(app):
    app._council_pending = object()
    with pytest.raises(ValueError, match='agent|Agent|Council|council'):
        app._queue_gui_prompt('do work')
    assert app._gui_prompts.empty()


async def test_configuration_failure_is_visible_and_selection_stays(app):
    async def reject(*args, **kwargs):
        raise RuntimeError('provider login failed; previous provider restored')
    app.engine.configure_council = reject
    waiter = asyncio.create_task(app._runtime_control({'action': 'agent_configure', 'config': asdict(MoeConfig('codex', []))}))
    try:
        request = await asyncio.wait_for(app._gui_prompts.get(), 1)
        await app._execute_council_control(request)
        with pytest.raises(ValueError, match='login failed'):
            await waiter
        assert app.provider == 'machx'
        assert app._council_pending is None
        assert any('login failed' in str(row['data']) for row in app.bus.conversation.snapshot()['events'])
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_council_endpoint_requires_authentication(app):
    srv = StudioServer(app.bus, on_control=app._runtime_control)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app), base_url='http://127.0.0.1') as client:
        denied = await client.post('/api/control', json={'action': 'agent_configure', 'config': {}})
        assert denied.status_code == 401
        assert app._gui_prompts.empty()


async def test_repl_consumes_structured_control_without_sending_model_prompt(app):
    owner = asyncio.current_task()
    async def configure(cfg, model=None):
        assert asyncio.current_task() is owner
        app.engine._moe = cfg
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.provider_label = 'Codex'
        app.engine.model = 'default-model'
    app.engine.configure_council = configure
    async def noop():
        pass
    app.start = noop
    app._shutdown = noop
    app.renderer.sep = lambda: None
    requests = []
    async def incoming():
        if requests:
            raise EOFError
        pending = asyncio.create_task(app._runtime_control({'action': 'agent_configure',
                                      'config': asdict(MoeConfig('codex', ['machx']))}))
        requests.append(pending)
        return await asyncio.wait_for(app._gui_prompts.get(), 2)
    app._next_input = incoming
    await app.run()
    result = await requests[0]
    assert result['config']['orchestrator'] == 'codex'
    assert app.provider == 'codex'
    assert app._council_pending is None


async def test_native_low_effort_is_readable_in_terminal(app):
    app.engine.store = None
    app.engine.effort = 'low'
    await app._command('/effort')
    assert 'low' in app.renderer.console.export_text()


def test_native_low_effort_does_not_break_footer(tmp_path):
    obj = App(provider='codex', workspace=tmp_path)
    obj.show_monitor = False
    obj.engine = SimpleNamespace(last_context_tokens=None, session_tokens=0, total_cost_usd=0,
                                 effort='low')
    assert obj._status_data()['effort'] == 'low'


async def test_claude_terminal_effort_reconfigures_on_lifecycle_task(app):
    owner = asyncio.current_task()
    app.provider = app.provider_kind = 'anthropic'
    app.engine.provider = get_provider('anthropic')
    app.engine.store = None
    app.engine.effort = None
    async def configure(cfg, model=None):
        assert asyncio.current_task() is owner
        app.engine._moe = cfg
        app.engine.effort = cfg.orchestrator_effort
    app.engine.configure_council = configure
    def obsolete_setter(level):
        raise AssertionError('Sync setter cannot apply a connected Claude SDK effort')
    app.engine.set_effort = obsolete_setter
    await app._command('/effort high')
    assert app.engine.effort == 'high'
    assert app.moe.orchestrator_effort == 'high'


def test_disconnected_main_is_visible_in_council_status(app):
    app.engine._backend_available = False
    status = app._council_status()
    assert status['main_available'] is False
    assert 'disconnected' in status['warning'].lower()


@pytest.mark.parametrize('command,expected', [('high', 'high'), ('med', 'medium'), ('max', 'max')])
async def test_terminal_effort_is_retained_by_council_roster_edit(app, command, expected):
    from dream.core.engine import Engine
    app.provider = app.provider_kind = 'codex'
    app.engine.provider = get_provider('codex')
    app.engine.store = None
    app.engine._moe = MoeConfig('codex', ['gemini'])
    app.engine.backend = SimpleNamespace(set_effort=lambda value: None)
    app.engine.set_effort = Engine.set_effort.__get__(app.engine)
    await app._command('/effort ' + command)
    status = app._council_status()
    assert status['config']['orchestrator_effort'] == expected
    assert status['config']['advisors'] == []
    assert app.engine._moe.advisors == ['gemini']  # Reading status never mutates saved legacy data.


async def test_http_waiter_disconnect_does_not_cancel_handoff(app):
    started, finish = asyncio.Event(), asyncio.Event()
    async def configure(cfg, model=None):
        started.set()
        await finish.wait()
        app.engine._moe = cfg
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.provider_label = 'Codex'
    app.engine.configure_council = configure
    waiter = asyncio.create_task(app._runtime_control({'action': 'agent_configure',
                                  'config': asdict(MoeConfig('codex', []))}))
    request = await asyncio.wait_for(app._gui_prompts.get(), 1)
    consumer = asyncio.create_task(app._execute_council_control(request))
    try:
        await asyncio.wait_for(started.wait(), 1)
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        assert not request.future.cancelled()
        finish.set()
        await consumer
        assert request.future.result()['config']['orchestrator'] == 'codex'
        assert app.provider == 'codex' and app._council_pending is None
    finally:
        finish.set()
        await asyncio.gather(consumer, return_exceptions=True)


async def test_shutdown_resolves_queued_control_and_closes_input(app, monkeypatch):
    from dream import config
    from dream.gui import preview
    monkeypatch.setattr(config, 'CONSOLIDATE_ON_EXIT', False)
    monkeypatch.setattr(preview, '_PREVIEW', None)
    app.studio = app.gpu = None
    app.renderer.info = lambda text: None
    async def answer(*args):
        return 'n'
    async def stop(**kwargs):
        assert kwargs == {'consolidate': False}
    app._read_answer = answer
    app.engine.stop = stop
    waiter = asyncio.create_task(app._runtime_control({'action': 'agent_configure',
                                  'config': asdict(MoeConfig('codex', []))}))
    await asyncio.wait_for(app._gui_prompts.get(), 1)
    await app._shutdown()
    with pytest.raises(ValueError, match='closed before'):
        await waiter
    assert app._council_pending is None
    assert app._accepting_input is False


@pytest.mark.parametrize('provider', ['gemini', 'grok'])
async def test_unsupported_terminal_effort_is_reported_without_mutation(app, provider):
    app.provider_kind = app.provider = provider
    app.engine.store = None
    app.engine.effort = None
    def reject(level):
        raise ValueError('Effort is not implemented for this provider')
    app.engine.set_effort = reject
    await app._command('/effort high')
    assert app.engine.effort is None
    assert 'could not change effort' in app.renderer.console.export_text()


async def test_cancel_role_work_restores_lead_and_releases_input_slot(app):
    started, finished = asyncio.Event(), asyncio.Event()
    async def configure(cfg, model=None):
        app.engine._moe = cfg
        app.engine.provider = get_provider(cfg.orchestrator)
        app.engine.provider_label = cfg.orchestrator
        app.engine.model = model
    async def generation():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    async def ask(prompt):
        await app._run_turn(generation())
        return not app.interrupted
    app.engine.configure_council = configure
    app._ask = ask
    waiter = asyncio.create_task(app._runtime_control({'action': 'agent_work', 'question': 'Slow question',
        'provider': 'codex', 'model': 'selected', 'session_id': 'original-session'}))
    try:
        request = await asyncio.wait_for(app._gui_prompts.get(), 1)
        consumer = asyncio.create_task(app._execute_council_control(request))
        await asyncio.wait_for(started.wait(), 1)
        assert (await app._runtime_control({'action': 'interrupt'}))['interrupted'] is True
        await asyncio.wait_for(consumer, 2)
        with pytest.raises(ValueError, match='interrupted'):
            await waiter
        assert finished.is_set() and app._council_pending is None
        assert app.provider == 'machx' and app.engine._moe is None
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_active_work_control_uses_lifecycle_and_restores_main(app):
    owner = asyncio.current_task()
    cfg = MoeConfig('machx', ['codex'], advisor_models={'codex': 'gpt-6-astra'})
    app.engine._moe = cfg
    calls = []
    async def configure(selection, model=None):
        assert asyncio.current_task() is owner
        app.engine._moe = selection
        app.engine.provider = get_provider(selection.orchestrator)
        app.engine.provider_label = selection.orchestrator
        app.engine.model = model
    async def ask(prompt):
        calls.append(app.engine.provider.key)
        return True
    app.engine.configure_council = configure
    app._ask = ask
    waiter = asyncio.create_task(app._runtime_control({'action': 'agent_work', 'question': 'Polish', 'provider': 'codex', 'model': 'gpt-6-astra', 'session_id': 'original-session'}))
    request = await asyncio.wait_for(app._gui_prompts.get(), 1)
    await app._execute_council_control(request)
    assert (await waiter) == {'completed': ['codex'], 'main_restored': True}
    assert calls == ['codex'] and app.engine._moe.orchestrator == cfg.orchestrator
    assert app.engine._moe.advisors == [] and cfg.advisors == ['codex']
    assert app._council_pending is None
    assert app.provider == 'machx'
