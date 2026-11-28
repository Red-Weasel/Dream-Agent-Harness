"""Cleanup failure isolation with fake resources; no Engine startup or models."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.core.engine import Engine


STEPS = ('programs', 'session_end', 'registration', 'backend', 'mcp', 'bridge',
         'craft', 'computer', 'browser', 'store')


def fixture_engine(monkeypatch, failures=None):
    failures = failures or {}
    engine = Engine.__new__(Engine)
    calls, warnings = [], []
    owner = asyncio.current_task()

    def sync_step(name):
        assert asyncio.current_task() is owner, 'SDK resources require the owner task'
        calls.append(name)
        if name in failures:
            raise failures[name]

    def step(name):
        async def close(*args, **kwargs):
            sync_step(name)
            return []
        return close

    engine._started = engine._backend_available = True
    engine.session_id = 'cleanup-fixture'
    engine._cli_mcp_name = None
    engine._turn_index = 1
    engine._stop_tool_programs = step('programs')
    engine._record_hooks = lambda report: None
    engine._deregister_persistent_mcp = step('registration')
    engine.backend = SimpleNamespace(disconnect=step('backend'))
    engine._mcp = SimpleNamespace(stop=step('mcp'))
    engine._stop_tool_bridge = step('bridge')
    engine._tool_context = SimpleNamespace(craft_apps=SimpleNamespace(close=step('craft')),
                                          computer=SimpleNamespace(aclose=step('computer')))
    engine.browser = SimpleNamespace(aclose=step('browser'))
    engine.store = SimpleNamespace(close=lambda: sync_step('store'))
    engine._log_stderr = warnings.append
    monkeypatch.setattr('dream.hooks.run_hooks', step('session_end'))
    return engine, calls, warnings


@pytest.mark.parametrize('failed', STEPS)
async def test_each_failed_cleanup_step_keeps_remaining_resources_closing(monkeypatch, failed):
    engine, calls, warnings = fixture_engine(monkeypatch, {failed: RuntimeError('synthetic secret')})
    await engine._cleanup()
    assert calls == list(STEPS)
    assert not engine._started and not engine._backend_available
    assert len(warnings) == 1 and 'RuntimeError' in warnings[0]
    assert 'synthetic secret' not in warnings[0]


@pytest.mark.parametrize('failed', ['session_end', 'backend', 'bridge'])
async def test_cancellation_propagates_after_remaining_cleanup(monkeypatch, failed):
    cancellation = asyncio.CancelledError('original cancellation')
    engine, calls, warnings = fixture_engine(monkeypatch, {failed: cancellation})
    with pytest.raises(asyncio.CancelledError) as observed:
        await engine._cleanup()
    assert observed.value is cancellation
    assert calls == list(STEPS)


async def test_start_failure_survives_broken_end_hook(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch, {'session_end': RecursionError('fixture')})
    failure = ValueError('original start failure')

    async def start():
        raise failure

    engine._start = start
    with pytest.raises(ValueError) as observed:
        await engine.start()
    assert observed.value is failure
    assert calls == list(STEPS)
    assert any('RecursionError' in warning for warning in warnings)


async def test_nonpersistent_start_failure_survives_unexpected_cleanup_failure(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch)
    failure = ValueError('original start failure')

    async def start():
        raise failure

    async def cleanup():
        raise RuntimeError('synthetic cleanup failure')

    engine._start, engine._cleanup = start, cleanup
    with pytest.raises(ValueError) as observed:
        await engine.start()
    assert observed.value is failure
    assert any('RuntimeError' in warning for warning in warnings)
    assert failure.__notes__ == warnings


async def test_consolidation_failure_survives_broken_end_hook(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch, {'session_end': RuntimeError('fixture')})
    failure = ValueError('original consolidation failure')

    async def consolidate():
        raise failure

    engine.consolidate = consolidate
    with pytest.raises(ValueError) as observed:
        await engine.stop()
    assert observed.value is failure
    assert calls == list(STEPS)


async def test_successful_cleanup_remains_quiet_and_ordered(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch)
    await engine._cleanup()
    assert calls == list(STEPS)
    assert warnings == []


@pytest.mark.parametrize('error_type', [RuntimeError, asyncio.CancelledError])
async def test_bridge_close_failure_still_closes_server_task_and_socket(monkeypatch, error_type):
    engine, calls, warnings = fixture_engine(monkeypatch)
    failure = error_type('synthetic bridge failure')
    server = SimpleNamespace(should_exit=False)
    bridge_entered = asyncio.Event()

    async def close():
        bridge_entered.set()
        raise failure

    async def serve():
        await bridge_entered.wait()
        assert server.should_exit

    engine._tool_bridge = SimpleNamespace(close=close)
    engine._bridge_server = server
    task = engine._bridge_task = asyncio.create_task(serve())
    engine._bridge_socket = SimpleNamespace(close=lambda: calls.append('socket'))
    with pytest.raises(error_type) as observed:
        await Engine._stop_tool_bridge(engine)
    assert observed.value is failure
    assert task.done() and task.exception() is None
    assert engine._tool_bridge is engine._bridge_task is engine._bridge_socket is None
    assert calls == ['socket']


async def test_stop_preparation_failure_still_closes_resources(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch)
    failure = ValueError('synthetic side-question stop failure')

    async def cancel_side():
        raise failure

    engine._cancel_side_question = cancel_side
    with pytest.raises(ValueError) as observed:
        await engine.stop()
    assert observed.value is failure
    assert calls == list(STEPS)


async def test_stop_failure_is_not_replaced_by_cleanup_cancellation(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch, {'session_end': asyncio.CancelledError()})
    failure = ValueError('original consolidation failure')

    async def consolidate():
        raise failure

    engine.consolidate = consolidate
    with pytest.raises(ValueError) as observed:
        await engine.stop()
    assert observed.value is failure
    assert calls == list(STEPS)
    assert any('CancelledError' in note for note in failure.__notes__)


async def test_program_stop_failure_still_closes_every_program(monkeypatch):
    engine, calls, warnings = fixture_engine(monkeypatch)
    failure = ValueError('synthetic program stop failure')

    def stop():
        calls.append('first.stop')
        raise failure

    async def close():
        calls.append('first.close')

    async def close_second():
        calls.append('second.close')

    engine._tool_programs = [SimpleNamespace(stop=stop, aclose=close),
                            SimpleNamespace(stop=lambda: calls.append('second.stop'), aclose=close_second)]
    with pytest.raises(ValueError) as observed:
        await Engine._stop_tool_programs(engine)
    assert observed.value is failure
    assert calls == ['first.stop', 'second.stop', 'first.close', 'second.close']


def interrupt_engine(failures):
    engine = Engine.__new__(Engine)
    calls = []
    owner = asyncio.current_task()

    def invoke(name):
        assert asyncio.current_task() is owner or name == 'program.close'
        calls.append(name)
        if name in failures:
            raise failures[name]

    def asynchronous(name):
        async def action():
            invoke(name)
        return action

    engine._tool_programs = [SimpleNamespace(stop=lambda: invoke('program.stop'),
                                            aclose=asynchronous('program.close'))]
    engine._tool_bridge = SimpleNamespace(cancel_pending=asynchronous('bridge'))
    engine.backend = SimpleNamespace(interrupt=asynchronous('backend'))
    return engine, calls


@pytest.mark.parametrize('failed', ['program.stop', 'program.close', 'bridge', 'backend'])
@pytest.mark.parametrize('error_type', [ValueError, asyncio.CancelledError])
async def test_interrupt_attempts_all_phases_before_propagating_failure(failed, error_type):
    failure = error_type('synthetic failure')
    engine, calls = interrupt_engine({failed: failure})
    with pytest.raises(error_type) as observed:
        await engine.interrupt()
    assert observed.value is failure
    assert calls == ['program.stop', 'program.close', 'bridge', 'backend']


async def test_interrupt_preserves_cancellation_when_an_earlier_phase_failed():
    failure = ValueError('private error details')
    cancellation = asyncio.CancelledError('original Stop')
    engine, calls = interrupt_engine({'program.close': failure, 'bridge': cancellation})
    with pytest.raises(asyncio.CancelledError) as observed:
        await engine.interrupt()
    assert observed.value is cancellation
    assert calls == ['program.stop', 'program.close', 'bridge', 'backend']
    assert any('ValueError' in note for note in cancellation.__notes__)
    assert all('private error details' not in note for note in cancellation.__notes__)


async def test_successful_interrupt_attempts_all_phases():
    engine, calls = interrupt_engine({})
    await engine.interrupt()
    assert calls == ['program.stop', 'program.close', 'bridge', 'backend']
    engine._tool_programs = ()
    engine._tool_bridge = engine.backend = None
    await engine.interrupt()


async def test_task_cancellation_during_program_close_still_interrupts_provider():
    entered = asyncio.Event()
    calls = []

    async def run():
        engine, observed = interrupt_engine({})
        calls.append(observed)

        async def closing():
            observed.append('program.close')
            entered.set()
            await asyncio.Event().wait()

        engine._tool_programs[0].aclose = closing
        await engine.interrupt()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel('owner interrupted during cleanup')
        with pytest.raises(asyncio.CancelledError, match='owner interrupted during cleanup'):
            await task
        assert calls == [['program.stop', 'program.close', 'bridge', 'backend']]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
