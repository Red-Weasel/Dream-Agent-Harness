"""Session monitors wait for work; all provider calls are scripted fixtures."""
import asyncio
import json

import pytest

from dream.core.backends.base import Event
from dream.gui.bench import BenchRuntime, _validate
from dream.gui.bus import EventBus
from test_bench_runtime import payload, settle


def monitor(**changes):
    return {**payload(), 'mode': 'monitor', 'max_checks': None, **changes}


@pytest.mark.asyncio
async def test_until_stopped_waits_idle_and_survives_more_than_five_no_findings():
    bus, now, calls = EventBus(), [0.0], []
    target = {'session_id': 'session-a', 'turn': 0, 'active': False}
    async def invoke(spec, context):
        calls.append(context)
        return {'outcome': 'ok', 'text': json.dumps({'finding': False, 'summary': 'Nothing to review; done.'}),
                'usage': {'prompt_tokens': 8, 'completion_tokens': 2}, 'usage_source': 'provider'}
    runtime = BenchRuntime(bus, target=lambda: dict(target), invoke=invoke, clock=lambda: now[0])
    try:
        request = monitor()
        row = await runtime.control(request)
        await settle(runtime, row['run_id'], ('waiting',))
        assert row['max_checks'] is None and not calls
        assert (await runtime.control(request))['duplicate'] is True
        # An empty turn boundary and user input alone are not completed work.
        bus.publish(Event('turn_end', {}))
        bus.publish(Event('user', 'Work later'))
        await asyncio.sleep(.01)
        assert not calls
        for turn in range(1, 8):
            target.update(turn=turn, active=True)
            bus.publish(Event('turn_start', {}))
            bus.publish(Event('text_delta', f'Visible result {turn}'))
            bus.publish(Event('assistant_done', None))
            await asyncio.sleep(.002)
            assert len(calls) == turn - 1  # assistant_done is not a whole-turn checkpoint
            target['active'] = False
            now[0] += 31
            bus.publish(Event('turn_end', {}))
            for _ in range(100):
                current = runtime.status()['runs'][0]
                if current['checks'] == turn and current['state'] == 'waiting':
                    break
                await asyncio.sleep(.002)
            assert len(calls) == turn and current['state'] == 'waiting'
            # Repeated boundaries and elapsed wall-clock alone must not incur calls.
            bus.publish(Event('turn_end', {}))
            now[0] += 1000
            await asyncio.sleep(.005)
            assert len(calls) == turn
        assert current['usage'] == {'prompt_tokens': 56, 'completion_tokens': 14}
        stopped = await runtime.stop(row['run_id'])
        assert stopped['state'] == 'stopped'
        bus.publish(Event('tool_result', {'id': 'after-stop', 'content': 'new output'}))
        await asyncio.sleep(.005)
        assert len(calls) == 7
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_plain_no_work_response_is_commentary_not_completion_or_interruption():
    bus, actions = EventBus(), []
    bus.publish(Event('assistant_done', 'A completed draft'))
    async def invoke(*_):
        return {'outcome': 'ok', 'text': 'Nothing to review yet. Done.'}
    async def finding(*args):
        actions.append(args)
    runtime = BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1, 'active': True},
                           invoke=invoke, on_finding=finding)
    try:
        row = await runtime.control(monitor(interrupt_on_finding=True))
        current = await settle(runtime, row['run_id'], ('waiting', 'failed'))
        assert current['state'] == 'waiting' and current['finding'] is False
        assert current['result'] == 'Nothing to review yet. Done.'
        assert not actions and current['checks'] == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_idle_monitor_session_change_and_close_do_not_call_provider():
    bus = EventBus()
    target = {'session_id': 'session-a', 'turn': 0, 'active': False}
    async def invoke(*_):
        pytest.fail('idle monitor must not call a provider')
    runtime = BenchRuntime(bus, target=lambda: dict(target), invoke=invoke)
    row = await runtime.control(monitor())
    await settle(runtime, row['run_id'], ('waiting',))
    target['session_id'] = 'session-b'
    bus.publish(Event('user', 'New session'))
    assert (await settle(runtime, row['run_id']))['state'] == 'stopped'
    await runtime.close()
    assert bus.subscriber_count == 0


def test_legacy_defaults_and_explicit_unlimited_normalize_without_guessing_intent():
    assert _validate({**payload(), 'prompt': 'Monitor this forever'})['mode'] == 'ask'
    assert _validate({**payload(), 'mode': 'monitor'})['max_checks'] == 5
    assert _validate(monitor())['max_checks'] is None
    assert _validate(monitor(max_checks=2))['max_checks'] == 2
    for bad in [0, -1, True, 'unlimited']:
        with pytest.raises(ValueError):
            _validate(monitor(max_checks=bad))


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['ask', 'review'])
async def test_one_off_prompt_has_no_injected_adversarial_assignment(monkeypatch, mode):
    from dream.core import bench_calls
    seen = []
    monkeypatch.setattr(bench_calls, '_inside_repository', lambda _: False)
    async def fake(provider, prompt, **kwargs):
        seen.append((prompt, kwargs['system']))
        return 'A short poem'
    monkeypatch.setattr(bench_calls, '_consult_http', fake)
    result = await bench_calls.invoke({'provider': 'openai', 'model': '', 'effort': None,
        'mode': mode, 'prompt': 'Write a short poem', 'timeout_seconds': 3}, 'Quoted context')
    assert result['outcome'] == 'ok'
    assert 'Write a short poem' in seen[0][0]
    assert 'Adversarially review' not in seen[0][1]
    assert 'independent advisor' not in seen[0][1]


@pytest.mark.asyncio
async def test_launch_during_partial_tool_batch_waits_for_final_result():
    bus, calls = EventBus(), []
    bus.publish(Event('tool_use', {'id': 'a', 'name': 'read'}))
    bus.publish(Event('tool_use', {'id': 'b', 'name': 'read'}))
    bus.publish(Event('tool_result', {'id': 'a', 'content': 'First part'}))
    async def invoke(spec, context):
        calls.append(context)
        return {'outcome': 'ok', 'text': '{"finding":false,"summary":"No issue"}'}
    runtime = BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1, 'active': True},
                           invoke=invoke)
    try:
        row = await runtime.control(monitor(max_checks=1))
        await settle(runtime, row['run_id'], ('waiting',))
        assert not calls
        bus.publish(Event('tool_result', {'id': 'b', 'content': 'Last part'}))
        final = await settle(runtime, row['run_id'])
        assert final['state'] == 'exhausted' and final['checks'] == 1
        assert len(calls) == 1 and 'First part' in calls[0] and 'Last part' in calls[0]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_until_stopped_cannot_reuse_request_id_to_change_limit():
    runtime = BenchRuntime(EventBus(), target=lambda: {'session_id': 'session-a', 'turn': 0, 'active': False})
    try:
        request = monitor()
        await runtime.control(request)
        with pytest.raises(ValueError, match='different instructions'):
            await runtime.control({**request, 'max_checks': 5})
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('wait_kind', ['interval', 'semaphore'])
async def test_checkpoint_rechecks_current_batch_after_dispatch_wait(monkeypatch, wait_kind):
    from types import SimpleNamespace
    import dream.gui.bench as bench

    bus, calls, now = EventBus(), [], [0.0]
    bus.publish(Event('assistant_done', 'Initial completed work'))
    sleep_entered, release_sleep = asyncio.Event(), asyncio.Event()
    async def delayed_sleep(delay):
        sleep_entered.set()
        await release_sleep.wait()
    monkeypatch.setattr(bench, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': delayed_sleep}))
    async def invoke(spec, context):
        calls.append(context)
        return {'outcome': 'ok', 'text': '{"finding":false,"summary":"No issue"}'}
    runtime = BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1, 'active': True},
                           invoke=invoke, clock=lambda: now[0])
    held = 0
    try:
        row = await runtime.control(monitor(max_checks=2))
        await settle(runtime, row['run_id'], ('waiting',))
        initial_marker = runtime._runs[row['run_id']]['_last_marker']
        if wait_kind == 'semaphore':
            await runtime._semaphore.acquire()
            await runtime._semaphore.acquire()
            held = 2
            now[0] = 31
        else:
            now[0] = 1
        bus.publish(Event('tool_result', {'id': 'completed', 'content': 'Eligible checkpoint'}))
        if wait_kind == 'interval':
            await asyncio.wait_for(sleep_entered.wait(), 1)
        else:
            await asyncio.sleep(.01)
        assert len(calls) == 1
        # Wake dispatch BEFORE queueing listener callbacks. The fresh snapshot
        # must catch this new partial batch even while listener state is stale.
        now[0] = 31
        if wait_kind == 'interval':
            release_sleep.set()
        else:
            runtime._semaphore.release()
            held -= 1
        bus.publish(Event('tool_use', {'id': 'new-a', 'name': 'read'}))
        bus.publish(Event('tool_use', {'id': 'new-b', 'name': 'read'}))
        bus.publish(Event('tool_result', {'id': 'new-a', 'content': 'Partial new batch'}))
        assert not runtime._pending_tools
        await asyncio.sleep(.02)
        current = runtime.status()['runs'][0]
        assert len(calls) == 1 and current['checks'] == 1 and current['state'] == 'waiting'
        assert runtime._runs[row['run_id']]['_last_marker'] == initial_marker
        bus.publish(Event('tool_result', {'id': 'new-b', 'content': 'Final new batch'}))
        finished = await settle(runtime, row['run_id'])
        assert finished['state'] == 'exhausted' and finished['checks'] == 2
        assert len(calls) == 2 and 'Final new batch' in calls[-1]
    finally:
        release_sleep.set()
        for _ in range(held):
            runtime._semaphore.release()
        await runtime.close()
