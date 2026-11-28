"""Council workers use the real turn path on the provider lifecycle task."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.core.moe import MoeConfig
from dream.tui.council import CouncilControls


@pytest.fixture
def worker(tmp_path):
    class Worker(CouncilControls):
        pass
    obj = Worker()
    obj.workspace = tmp_path
    obj.mode = 'auto'
    obj.events, obj.calls = [], []
    obj.bus = SimpleNamespace(publish=obj.events.append)
    obj.renderer = SimpleNamespace(system=lambda text: None)
    obj.engine = SimpleNamespace(_moe=MoeConfig('machx', ['codex', 'gemini'],
        advisor_models={'codex': 'gpt-6-astra', 'gemini': 'gemini-model'},
        advisor_efforts={'codex': 'high'}), model='local', effort=None,
        provider=SimpleNamespace(key='machx'), provider_label='Local', _backend_available=True)
    obj.interrupted = False
    obj.owner = None
    async def configure(cfg, model=None):
        if obj.owner is None:
            obj.owner = asyncio.current_task()
        assert asyncio.current_task() is obj.owner
        obj.calls.append(('configure', cfg.orchestrator, model, cfg.orchestrator_effort))
        obj.engine._moe = cfg
        obj.engine.provider = SimpleNamespace(key=cfg.orchestrator)
        obj.engine.provider_label = cfg.orchestrator
        obj.engine.model = model
        obj.engine.effort = cfg.orchestrator_effort
    async def ask(prompt):
        obj.calls.append(('work', obj.engine.provider.key, prompt, obj.mode, obj.workspace))
        return True
    obj.engine.configure_council = configure
    obj._ask = ask
    return obj


# Work goes to an explicitly selected provider, model and effort (Chat > Dream Agents), not to a saved roster.
SELECTED = {'provider': 'codex', 'model': 'gpt-6-astra', 'effort': 'high'}


async def test_selected_member_edits_then_main_restored(worker):
    cfg = worker.engine._moe
    result = await worker._work_council('Polish the existing animation', selection=SELECTED)
    assert [c[:2] for c in worker.calls] == [('configure', 'codex'), ('work', 'codex'), ('configure', 'machx')]
    assert worker.calls[0][2:] == ('gpt-6-astra', 'high')
    assert worker.calls[1][3:] == ('auto', worker.workspace)
    assert 'Polish the existing animation' in worker.calls[1][2]
    # the main is back; the saved roster is not carried (retired with the Council dialog)
    restored = worker.engine._moe
    assert restored.orchestrator == cfg.orchestrator == 'machx' and worker.engine.model == 'local'
    assert (restored.advisors, restored.advisor_models, restored.advisor_efforts) == ([], {}, {})
    assert worker.provider == 'machx'
    assert result['completed'] == ['codex']


@pytest.mark.parametrize('member', [None, 'codex'])
async def test_without_an_explicit_selection_nothing_is_handed_off(worker, member):
    """The relay over the saved roster, and naming one of its members, are retired with the Council dialog."""
    with pytest.raises(ValueError, match='Select an explicit role provider in Chat > Dream Agents'):
        await worker._work_council('Improve and verify the saved result', member)
    assert worker.calls == [] and worker.engine.provider.key == 'machx'


@pytest.mark.parametrize('failure', ['exception', 'incomplete', 'interrupted'])
async def test_failure_never_starts_next_worker_and_restores_main(worker, failure):
    async def fail(prompt):
        worker.calls.append(('work', worker.engine.provider.key))
        if failure == 'exception':
            raise RuntimeError('provider failed')
        worker.interrupted = failure == 'interrupted'
        return False
    worker._ask = fail
    with pytest.raises((ValueError, RuntimeError)):
        await worker._work_council('Polish', selection=SELECTED)
    assert [c[1] for c in worker.calls if c[0] == 'work'] == ['codex']
    assert worker.engine.provider.key == 'machx'


@pytest.mark.parametrize('question,member', [('', 'codex'), ('x'*8001, 'codex'), ('Polish', 'unknown')])
async def test_invalid_work_rejected_before_handoff(worker, question, member):
    with pytest.raises(ValueError):
        await worker._work_council(question, member)
    assert not worker.calls


async def test_restore_failure_explicit_no_replay(worker):
    configure = worker.engine.configure_council
    async def reject_restore(cfg, model=None):
        if cfg.orchestrator == 'machx':
            raise RuntimeError('reconnect failed')
        await configure(cfg, model)
    worker.engine.configure_council = reject_restore
    with pytest.raises(RuntimeError, match='restore|return|reconnect'):
        await worker._work_council('Polish', selection=SELECTED)
    assert len([c for c in worker.calls if c[0] == 'work']) == 1


async def test_stream_reports_terminal_failure_without_workflow():
    from dream.tui.app import App
    from dream.core.backends.base import Event
    obj = App.__new__(App)
    obj._render_event = lambda event: None
    async def failed(prompt):
        yield Event('result', {'subtype': 'error', 'is_error': True})
    obj.engine = SimpleNamespace(ask=failed)
    assert await obj._stream('task') is False
    async def success(prompt):
        yield Event('result', {'subtype': 'success'})
    obj.engine.ask = success
    assert await obj._stream('task') is True
    async def missing(prompt):
        yield Event('text', 'not a terminal receipt')
    obj.engine.ask = missing
    assert await obj._stream('task') is False


async def test_restore_normalizes_legacy_effort_and_default_model(worker):
    worker.engine.effort = 'med'
    worker.engine.model = None
    await worker._work_council('Polish', selection=SELECTED)
    assert worker.calls[-1] == ('configure', 'machx', '', 'medium')


async def test_cancellation_restores_main_on_lifecycle_task(worker):
    async def cancel(prompt):
        raise asyncio.CancelledError()
    worker._ask = cancel
    with pytest.raises(asyncio.CancelledError):
        await worker._work_council('Polish', selection=SELECTED)
    assert worker.engine.provider.key == 'machx'

async def test_work_activity_has_stable_task_identity_and_lifecycle(worker):
    await worker._work_council('Polish existing output', selection=SELECTED)
    rows=[event.data for event in worker.events if event.kind=='council_activity']
    assert [row['state'] for row in rows]==['queued','running','completed']
    assert len({row['task_id'] for row in rows})==1
    assert rows[-1]['member']=='codex'
    assert rows[0]['model']=='gpt-6-astra'
    assert rows[-1]['workspace']==str(worker.workspace)
    assert all(row['observed_at'] for row in rows)

async def test_failed_worker_activity_is_terminal(worker):
    async def fail(prompt):
        raise RuntimeError('fixture provider failed')
    worker._ask=fail
    with pytest.raises(RuntimeError):
        await worker._work_council('Polish', selection=SELECTED)
    rows=[event.data for event in worker.events if event.kind=='council_activity']
    assert rows[-1]['state']=='failed'
    assert 'fixture provider failed' in rows[-1]['detail']


@pytest.fixture
def direct_worker(worker, monkeypatch):
    from dream.core import council_config
    monkeypatch.setattr(council_config, 'provider_choices', lambda **_: [
        {'key': 'codex', 'available': True}, {'key': 'anthropic', 'available': True},
        {'key': 'machx', 'available': True}, {'key': 'grok', 'available': False, 'note': 'CLI missing'}])
    worker.engine._moe = None
    worker.engine.session_id = 'session-a'
    worker.engine._tool_context = SimpleNamespace()
    worker._gui_prompts = asyncio.Queue()
    worker._accepting_input = True
    worker._council_pending = None
    worker._studio_session_info = lambda: {'session_id': worker.engine.session_id}
    return worker


def direct_request(**changes):
    # `agent_work`: the control's name since Chat > Dream Agents; `council_work` is no longer a control (DREAM-740)
    return dict(action='agent_work', provider='codex', model='gpt-6-astra', effort='high',
                session_id='session-a', question='Implement the requested dashboard', **changes)


async def execute_direct(worker, payload):
    waiter = asyncio.create_task(worker._queue_council_control(payload))
    try:
        request = await asyncio.wait_for(worker._gui_prompts.get(), 1)
        await worker._execute_council_control(request)
        return await waiter
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize('permission', ['ask', 'accept_edits', 'auto'])
async def test_direct_work_without_roster_restores_main_and_preserves_permission(direct_worker, permission):
    obj = direct_worker
    obj.mode = permission
    result = await execute_direct(obj, direct_request())
    assert result == {'completed': ['codex'], 'main_restored': True}
    assert [c[:2] for c in obj.calls] == [('configure', 'codex'), ('work', 'codex'), ('configure', 'machx')]
    assert obj.calls[0][2:] == ('gpt-6-astra', 'high')
    assert obj.calls[1][3:] == (permission, obj.workspace)
    assert obj.engine._moe is None
    assert obj.engine.model == 'local' and obj.engine.effort is None
    assert obj.mode == permission


async def test_direct_same_provider_changes_model_temporarily_and_restores_the_main(direct_worker):
    obj = direct_worker
    cfg = obj.engine._moe = MoeConfig('anthropic', ['codex'], advisor_models={'codex': 'saved'},
                                     advisor_efforts={'codex': 'low'})
    obj.engine.provider = SimpleNamespace(key='anthropic')
    obj.engine.model, obj.engine.effort = 'claude-sonnet-5-5', 'medium'
    await execute_direct(obj, {**direct_request(), 'provider': 'anthropic', 'model': 'claude-opus-5-5'})
    assert obj.calls[0] == ('configure', 'anthropic', 'claude-opus-5-5', 'high')
    assert obj.calls[-1] == ('configure', 'anthropic', 'claude-sonnet-5-5', 'medium')
    # the saved roster is not carried (retired with the Council dialog); the main's own choice is what returns
    assert obj.engine._moe.orchestrator == cfg.orchestrator == 'anthropic'
    assert (obj.engine._moe.advisors, obj.engine._moe.advisor_models, obj.engine._moe.advisor_efforts) == ([], {}, {})


@pytest.mark.parametrize('change', [
    {'provider': 'unknown'}, {'provider': 'grok'}, {'provider': None}, {'provider': 'gemini'},
    {'model': 'bad\nmodel'}, {'model': None}, {'effort': 'bogus'}, {'session_id': 'other'},
    {'session_id': None}, {'question': ''}, {'advisor': 'codex'}, {'surprise': True},
])
async def test_direct_invalid_or_unavailable_rejected_before_queue(direct_worker, change):
    with pytest.raises(ValueError):
        await asyncio.wait_for(direct_worker._queue_council_control({**direct_request(), **change}), .5)
    assert direct_worker._gui_prompts.empty() and not direct_worker.calls


@pytest.mark.parametrize('reason', ['busy', 'disconnected'])
async def test_direct_busy_or_disconnected_refused(direct_worker, reason):
    if reason == 'busy':
        direct_worker._accepting_input = False
    else:
        direct_worker.engine._backend_available = False
    with pytest.raises(ValueError):
        await asyncio.wait_for(direct_worker._queue_council_control(direct_request()), .5)
    assert direct_worker._gui_prompts.empty() and not direct_worker.calls


async def test_direct_session_change_between_acceptance_and_execution_refuses(direct_worker):
    obj = direct_worker
    waiter = asyncio.create_task(obj._queue_council_control(direct_request()))
    try:
        request = await asyncio.wait_for(obj._gui_prompts.get(), 1)
        obj.engine.session_id = 'new-session'
        await obj._execute_council_control(request)
        with pytest.raises(ValueError, match='session'):
            await waiter
        assert not obj.calls
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_direct_http_disconnect_does_not_cancel_accepted_work(direct_worker):
    obj = direct_worker
    waiter = asyncio.create_task(obj._queue_council_control(direct_request()))
    request = await asyncio.wait_for(obj._gui_prompts.get(), 1)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert not request.future.cancelled()
    await obj._execute_council_control(request)
    assert request.future.result()['main_restored'] is True
    assert len([call for call in obj.calls if call[0] == 'work']) == 1
    assert obj.engine.provider.key == 'machx' and obj._council_pending is None


async def test_direct_failed_generation_restores_absent_roster(direct_worker):
    async def fail(prompt):
        raise RuntimeError('fixture generation failed')
    direct_worker._ask = fail
    with pytest.raises(ValueError, match='generation failed'):
        await execute_direct(direct_worker, direct_request())
    assert direct_worker.engine._moe is None
    assert direct_worker.engine.provider.key == 'machx'


async def test_direct_cancelled_generation_restores_main_before_propagating(direct_worker):
    obj = direct_worker
    async def cancel(prompt):
        raise asyncio.CancelledError()
    obj._ask = cancel
    waiter = asyncio.create_task(obj._queue_council_control(direct_request()))
    request = await asyncio.wait_for(obj._gui_prompts.get(), 1)
    try:
        with pytest.raises(asyncio.CancelledError):
            await obj._execute_council_control(request)
        with pytest.raises(ValueError, match='closed'):
            await waiter
        assert obj.engine.provider.key == 'machx' and obj.engine._moe is None
        assert obj._council_pending is None
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_direct_restore_failure_visible_and_does_not_replay(direct_worker):
    obj = direct_worker
    original = obj.engine.configure_council
    async def configure(cfg, model=None):
        if cfg.orchestrator == 'machx':
            obj.engine._backend_available = False
            raise RuntimeError('fixture reconnect failed')
        await original(cfg, model)
    obj.engine.configure_council = configure
    with pytest.raises(ValueError, match='restore'):
        await execute_direct(obj, direct_request())
    assert len([c for c in obj.calls if c[0] == 'work']) == 1
    assert obj._council_work_warning and obj.engine.provider.key == 'codex'
    with pytest.raises(ValueError, match='disconnected'):
        await obj._queue_council_control(direct_request())


async def test_direct_handoff_disconnect_failure_never_starts_generation(direct_worker):
    async def disconnect_failed(*args, **kwargs):
        direct_worker.engine._backend_available = False
        direct_worker.engine._handoff_unavailable = 'Council disconnect failed. Restart Dream.'
        raise RuntimeError(direct_worker.engine._handoff_unavailable)
    direct_worker.engine.configure_council = disconnect_failed
    with pytest.raises(ValueError, match='disconnect failed'):
        await execute_direct(direct_worker, direct_request())
    assert not direct_worker.calls
    rows = [ev.data for ev in direct_worker.events if ev.kind == 'council_activity']
    assert [row['state'] for row in rows] == ['queued', 'failed']
