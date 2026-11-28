"""Explicit session bench: scripted calls only, never owner's accounts or models."""
import asyncio
import importlib
import json
from uuid import uuid4

import pytest

from dream.core.backends.base import Event
from dream.gui.bus import EventBus


def _completed_bus(**kwargs):
    bus = EventBus(**kwargs)
    bus.publish(Event('assistant_done', 'Completed work ready for review'))
    return bus


def bench_module():
    return importlib.import_module('dream.gui.bench')


def payload(**changes):
    return dict(action='bench_start', request_id=uuid4().hex, session_id='session-a',
                provider='anthropic', model='claude-opus-5-5', effort='high',
                prompt='Review the work', mode='ask', **changes)


async def settle(runtime, identifier, states=('completed', 'failed', 'stopped', 'exhausted')):
    for _ in range(100):
        row = next(r for r in runtime.status()['runs'] if r['run_id'] == identifier)
        if row['state'] in states:
            return row
        await asyncio.sleep(.002)
    raise AssertionError(runtime.status())


@pytest.mark.asyncio
async def test_one_off_is_idempotent_attributed_and_never_changes_main():
    calls = []
    async def invoke(spec, context):
        calls.append((spec, context))
        return {'text': 'Review complete', 'usage': {'prompt_tokens': 10, 'completion_tokens': 3},
                'usage_source': 'provider', 'outcome': 'ok'}
    bus = EventBus()
    bus.publish(Event('user', 'Build a clock'))
    target = {'session_id': 'session-a', 'turn': 3, 'active': True}
    runtime = bench_module().BenchRuntime(bus, target=lambda: dict(target), invoke=invoke)
    try:
        request = payload()
        first = await runtime.control(request)
        second = await runtime.control(request)
        assert first['run_id'] == second['run_id']
        row = await settle(runtime, first['run_id'])
        assert row['result'] == 'Review complete' and row['usage']['prompt_tokens'] == 10
        assert len(calls) == 1 and calls[0][0]['effort'] == 'high'
        assert 'Build a clock' in calls[0][1]
        assert target == {'session_id': 'session-a', 'turn': 3, 'active': True}
        with pytest.raises(ValueError, match='different'):
            await runtime.control({**request, 'prompt': 'Different'})
    finally:
        await runtime.close()


@pytest.mark.parametrize('change', [
    {'provider': 'unknown'}, {'effort': 'impossible'}, {'model': 'bad\nmodel'},
    {'mode': 'edit'}, {'prompt': ''}, {'max_checks': True}, {'max_checks': 21},
    {'interval_seconds': 0}, {'interrupt_on_finding': 'yes'}, {'surprise': 1},
    {'session_id': 'wrong'}, {'request_id': 'not-an-id'},
])
@pytest.mark.asyncio
async def test_invalid_admission_makes_no_call(change):
    async def invoke(*args):
        pytest.fail('invalid request dispatched')
    runtime = bench_module().BenchRuntime(EventBus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
                                                                    'active': True}, invoke=invoke)
    try:
        with pytest.raises(ValueError):
            await runtime.control({**payload(), **change})
        assert runtime.status()['runs'] == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_monitor_waits_for_completed_batch_coalesces_and_stops_at_limit():
    calls = []
    now = [0.0]
    async def invoke(spec, context):
        calls.append(context)
        return {'text': '{"finding":false,"summary":"No issue found in this excerpt"}', 'outcome': 'ok'}
    bus = _completed_bus()
    runtime = bench_module().BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke, clock=lambda: now[0])
    try:
        row = await runtime.control({**payload(), 'mode': 'monitor', 'max_checks': 2, 'interval_seconds': 15})
        await settle(runtime, row['run_id'], ('waiting',))
        assert len(calls) == 1
        bus.publish(Event('tool_use', {'id': 'a', 'name': 'read'}))
        bus.publish(Event('tool_use', {'id': 'b', 'name': 'read'}))
        bus.publish(Event('tool_result', {'id': 'a', 'name': 'read', 'content': 'one'}))
        now[0] = 16
        await asyncio.sleep(.01)
        assert len(calls) == 1
        bus.publish(Event('tool_result', {'id': 'b', 'name': 'read', 'content': 'two'}))
        result = await settle(runtime, row['run_id'])
        assert result['state'] == 'exhausted' and result['checks'] == 2 and len(calls) == 2
        assert 'two' in calls[-1]
        bus.publish(Event('turn_end', {}))
        await asyncio.sleep(.01)
        assert len(calls) == 2
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_stop_owns_cancellation_and_never_dispatches_pending_check():
    entered, exited = asyncio.Event(), asyncio.Event()
    async def invoke(*args):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            exited.set()
    runtime = bench_module().BenchRuntime(_completed_bus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke)
    row = await runtime.control({**payload(), 'mode': 'monitor'})
    await entered.wait()
    stopped = await runtime.control({'action': 'bench_stop', 'run_id': row['run_id']})
    assert stopped['state'] == 'stopped' and exited.is_set()
    assert (await runtime.control({'action': 'bench_stop', 'run_id': row['run_id']}))['state'] == 'stopped'
    await runtime.close()


@pytest.mark.asyncio
async def test_stale_monitor_answer_cannot_interrupt_new_turn():
    started, finish = asyncio.Event(), asyncio.Event()
    target = {'session_id': 'session-a', 'turn': 1, 'active': True}
    actions = []
    async def invoke(*args):
        started.set()
        await finish.wait()
        return {'text': '{"finding":true,"summary":"Stop: regression"}', 'outcome': 'ok'}
    async def finding(*args):
        actions.append(args)
    runtime = bench_module().BenchRuntime(_completed_bus(), target=lambda: dict(target), invoke=invoke,
                                         on_finding=finding)
    try:
        row = await runtime.control({**payload(), 'mode': 'monitor', 'max_checks': 1,
                                     'interrupt_on_finding': True})
        await started.wait()
        target['turn'] = 2
        finish.set()
        result = await settle(runtime, row['run_id'])
        assert not actions and result['delivery'] == 'stale'
    finally:
        await runtime.close()


def test_context_excludes_reasoning_and_unknown_events_and_has_real_character_bound():
    events = [dict(kind='thinking_delta', data='SECRET REASONING'),
              dict(kind='user', data='owner task'),
              dict(kind='tool_result', data={'name': 'read_file', 'content': 'x' * 100000}),
              dict(kind='bench_activity', data='do not recursively review'),
              dict(kind='assistant_done', data='Answer')]
    text = bench_module().visible_context({'events': events})
    assert len(text) <= 12000 and 'owner task' in text and 'Answer' in text
    assert 'SECRET' not in text and 'recursively' not in text


@pytest.mark.parametrize('provider', ['grok', 'antigravity'])
@pytest.mark.asyncio
async def test_native_cli_monitor_is_refused_but_one_off_disclosed(provider):
    async def invoke(*args):
        return {'text': 'Advice', 'outcome': 'ok'}
    runtime = bench_module().BenchRuntime(EventBus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': False}, invoke=invoke)
    try:
        request = {**payload(), 'provider': provider, 'model': '', 'effort': None}
        with pytest.raises(ValueError, match='monitor'):
            await runtime.control({**request, 'mode': 'monitor'})
        row = await runtime.control(request)
        assert 'native' in row['posture'].lower()
        assert (await settle(runtime, row['run_id']))['state'] == 'completed'
    finally:
        await runtime.close()


@pytest.mark.parametrize('reply', [
    {'text': '', 'outcome': 'ok'}, {'text': '{invalid JSON', 'outcome': 'ok'},
    {'text': '[unavailable — no auth]', 'outcome': 'unavailable'},
])
@pytest.mark.asyncio
async def test_monitor_failures_are_visible_and_not_retried(reply):
    calls = []
    async def invoke(*args):
        calls.append(1)
        return reply
    runtime = bench_module().BenchRuntime(_completed_bus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke)
    try:
        row = await runtime.control({**payload(), 'mode': 'monitor'})
        result = await settle(runtime, row['run_id'])
        assert result['state'] == 'failed' and result['error'] and len(calls) == 1
    finally:
        await runtime.close()


def test_real_bus_streamed_and_full_answers_preserve_owner_text_without_duplicates():
    bus = EventBus()
    bus.publish(Event('user', {'text': 'Owner goal', 'origin': 'dream:guided', 'note': 'not evidence'}))
    bus.publish(Event('text_delta', 'An answer'))
    bus.publish(Event('thinking_delta', 'private thought'))
    bus.publish(Event('assistant_done', 'An answer'))
    bus.publish(Event('tool_result', {'id': 'read1', 'name': 'read_file', 'content': 'Evidence'}))
    bus.publish(Event('text_delta', 'Another'))
    bus.publish(Event('text_delta', ' answer'))
    bus.publish(Event('assistant_done', None))
    bus.publish(Event('bench_activity', {'result': 'Own finding'}))
    text = bench_module().visible_context(bus.conversation.snapshot())
    assert text.count('An answer') == 1 and text.count('Another answer') == 1
    assert 'Owner goal' in text and 'dream:guided' in text and 'Evidence' in text
    assert 'private thought' not in text and 'Own finding' not in text and 'not evidence' not in text


@pytest.mark.asyncio
async def test_concurrency_limit_and_queued_stop():
    calls, gates = [], []
    async def invoke(spec, context):
        calls.append(spec['request_id'])
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()
        return {'text': 'Done', 'outcome': 'ok'}
    runtime = bench_module().BenchRuntime(EventBus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke)
    try:
        rows = [await runtime.control(payload()) for _ in range(3)]
        for _ in range(20):
            if len(calls) == 2:
                break
            await asyncio.sleep(.002)
        assert len(calls) == 2
        await runtime.stop(rows[2]['run_id'])
        for gate in gates:
            gate.set()
        await settle(runtime, rows[0]['run_id'])
        await settle(runtime, rows[1]['run_id'])
        assert len(calls) == 2
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_monitor_findings_use_distinct_receipts_and_do_not_trigger_themselves():
    now, calls, receipts = [0.0], [], []
    bus = _completed_bus()
    async def invoke(*args):
        calls.append(1)
        return {'text': '{"finding":true,"summary":"Issue"}', 'outcome': 'ok'}
    async def finding(target, text, identifier, interrupt):
        assert interrupt is True and target['turn'] == 1
        assert 'not an owner instruction' in text
        receipts.append(identifier)
        bus.publish(Event('tool_result', {'id': 'bench-' + identifier, 'content': text}))
        return {'status': 'included'}
    runtime = bench_module().BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke, on_finding=finding, clock=lambda: now[0])
    try:
        row = await runtime.control({**payload(), 'mode': 'monitor', 'max_checks': 2,
                                     'interrupt_on_finding': True, 'interval_seconds': 15})
        await settle(runtime, row['run_id'], ('waiting',))
        now[0] = 16
        await asyncio.sleep(.01)
        assert len(calls) == 1
        bus.publish(Event('assistant_done', 'New completed work'))
        bus.publish(Event('turn_end', {}))
        await settle(runtime, row['run_id'])
        assert len(receipts) == 2 and receipts[0] != receipts[1]
        assert all(len(receipt) == 32 for receipt in receipts)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_new_session_does_not_receive_old_result_or_start_queued_call():
    target = {'session_id': 'session-a', 'turn': 1, 'active': True}
    started, finish = asyncio.Event(), asyncio.Event()
    persisted = []
    async def invoke(*args):
        started.set()
        await finish.wait()
        return {'text': 'Old answer', 'outcome': 'ok'}
    async def result(row):
        persisted.append(row)
    runtime = bench_module().BenchRuntime(EventBus(), target=lambda: dict(target), invoke=invoke, on_result=result)
    try:
        row = await runtime.control(payload())
        await started.wait()
        target['session_id'] = 'session-b'
        finish.set()
        assert (await settle(runtime, row['run_id']))['state'] == 'stopped'
        assert not persisted
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_checkpoint_gap_visible_and_waits_for_known_boundary():
    bus, now, calls = _completed_bus(maxsize=2), [0.0], []
    async def invoke(*args):
        calls.append(1)
        return {'text': '{"finding":false,"summary":"No issue"}', 'outcome': 'ok'}
    runtime = bench_module().BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke, clock=lambda: now[0])
    try:
        row = await runtime.control({**payload(), 'mode': 'monitor', 'max_checks': 2, 'interval_seconds': 15})
        await settle(runtime, row['run_id'], ('waiting',))
        now[0] = 16
        for _ in range(5):
            bus.publish(Event('thinking_delta', 'not sent'))
        bus.publish(Event('tool_result', {'id': 'a', 'content': 'possibly incomplete batch'}))
        await asyncio.sleep(.01)
        assert len(calls) == 1
        observed = runtime.status()['runs'][0]
        assert observed['missed_events'] > 0
        bus.publish(Event('turn_end', {}))
        assert (await settle(runtime, row['run_id']))['state'] == 'exhausted'
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_timeout_is_visible():
    async def invoke(*args):
        raise TimeoutError()
    runtime = bench_module().BenchRuntime(EventBus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke)
    try:
        row = await runtime.control(payload())
        assert 'timed out' in (await settle(runtime, row['run_id']))['error']
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_result_persistence_failure_blocks_finding_delivery_and_is_visible():
    findings = []
    async def invoke(*args):
        return {'text': '{"finding":true,"summary":"Issue"}', 'outcome': 'ok'}
    async def result(row):
        raise OSError('fixture write failure')
    async def finding(*args):
        findings.append(args)
    runtime = bench_module().BenchRuntime(_completed_bus(), target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke, on_result=result, on_finding=finding)
    try:
        row = await runtime.control({**payload(), 'mode': 'monitor'})
        result_row = await settle(runtime, row['run_id'])
        assert result_row['state'] == 'failed' and 'OSError' in result_row['error']
        assert result_row['result'] == 'Issue' and not findings
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_duplicate_monitor_refused_and_close_removes_subscription():
    async def invoke(*args):
        return {'text': '{"finding":false,"summary":"No issue"}', 'outcome': 'ok'}
    bus = _completed_bus()
    runtime = bench_module().BenchRuntime(bus, target=lambda: {'session_id': 'session-a', 'turn': 1,
        'active': True}, invoke=invoke)
    row = await runtime.control({**payload(), 'mode': 'monitor'})
    await settle(runtime, row['run_id'], ('waiting',))
    with pytest.raises(ValueError, match='existing monitor'):
        await runtime.control({**payload(), 'mode': 'monitor'})
    assert bus.subscriber_count == 1
    await runtime.close()
    assert bus.subscriber_count == 0
    assert runtime.status()['runs'][0]['state'] == 'stopped'
    with pytest.raises(ValueError, match='closed'):
        await runtime.control(payload())


@pytest.mark.asyncio
async def test_adapter_cancellation_propagates_and_private_folder_is_cleaned(monkeypatch):
    from dream.core import bench_calls
    from pathlib import Path
    folders = []
    entered = asyncio.Event()
    monkeypatch.setattr(bench_calls, '_inside_repository', lambda _: False)
    async def fake(*args, **kwargs):
        folders.append(Path(kwargs['cwd']))
        entered.set()
        await asyncio.Future()
    monkeypatch.setattr(bench_calls, '_consult_http', fake)
    task = asyncio.create_task(bench_calls.invoke({'provider': 'openai', 'model': '', 'effort': None,
        'mode': 'ask', 'prompt': 'Task', 'timeout_seconds': 5}, 'Evidence'))
    await entered.wait()
    assert folders[0].exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not folders[0].exists()


@pytest.mark.parametrize('provider', ['anthropic', 'codex', 'openai', 'grok', 'antigravity'])
@pytest.mark.asyncio
async def test_real_adapter_boundary_preserves_effort_and_posture(monkeypatch, provider):
    from dream.core import bench_calls
    seen = []
    monkeypatch.setattr(bench_calls, '_inside_repository', lambda _: False)
    async def fake(selected, prompt, **kwargs):
        seen.append((selected, prompt, kwargs))
        kwargs['meter'].usage({'prompt_tokens': 7, 'completion_tokens': 2})
        if provider == 'anthropic':
            options = kwargs['options']
            assert options.tools == [] and options.setting_sources == []
            assert options.strict_mcp_config and options.mcp_servers == {}
            assert json.loads(options.settings) == {'disableAllHooks': True}
            assert options.max_turns == 1 and options.effort == 'high'
            assert type(await options.can_use_tool('Bash', {}, None)).__name__ == 'PermissionResultDeny'
        if provider in {'codex', 'grok', 'antigravity'}:
            assert kwargs['mode'] == 'ask'
            assert kwargs['isolate'] is (provider == 'codex')
        assert kwargs['effort'] == 'high' and kwargs['model'] == 'fixture-model'
        return 'Advice'
    name = '_consult_anthropic' if provider == 'anthropic' else '_consult_http' if provider == 'openai' else '_consult_cli'
    monkeypatch.setattr(bench_calls if provider == 'openai' else bench_calls.moe, name, fake)
    result = await bench_calls.invoke({'provider': provider, 'model': 'fixture-model', 'effort': 'high',
        'mode': 'ask', 'prompt': 'Owner task', 'timeout_seconds': 5}, 'Bounded evidence')
    assert result['outcome'] == 'ok' and len(seen) == 1
    assert result['usage_source'] == 'provider' and result['usage']['prompt_tokens'] == 7
    assert 'Bounded evidence' in seen[0][1] and 'Owner task' in seen[0][1]
    from pathlib import Path
    assert not Path(seen[0][2]['cwd']).exists()


@pytest.mark.asyncio
async def test_adapter_refuses_repository_folder_before_call(monkeypatch):
    from dream.core import bench_calls
    monkeypatch.setattr(bench_calls, '_inside_repository', lambda _: True)
    async def no_call(*args, **kwargs):
        pytest.fail('must refuse unsafe work folder')
    monkeypatch.setattr(bench_calls.moe, '_consult_anthropic', no_call)
    result = await bench_calls.invoke({'provider': 'anthropic', 'model': '', 'effort': None,
        'mode': 'ask', 'prompt': 'Task', 'timeout_seconds': 5}, 'Evidence')
    assert result['outcome'] == 'unavailable' and result['usage_source'] == 'unknown'


@pytest.fixture
def bench_http(monkeypatch):
    """Real adapter/backend/HTTPX request path; transport never reaches a socket."""
    import httpx
    from dream.core import bench_calls
    from dream.core.providers import Provider
    clients, requests = [], []
    handler = [None]
    original = httpx.AsyncClient

    async def dispatch(request):
        requests.append(request)
        assert request.method == 'POST' and request.url.path == '/v1/chat/completions'
        return await handler[0](request)

    class Client(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, transport=httpx.MockTransport(dispatch))
            clients.append(self)

    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    monkeypatch.setattr(bench_calls, '_inside_repository', lambda _: False)
    monkeypatch.setattr(bench_calls, 'get_provider', lambda _: Provider(
        key='openai', label='Fixture', kind='openai', base_url='https://bench.invalid/v1',
        default_api_key='fixture', default_model='fixture-model'))

    async def invoke():
        return await bench_calls.invoke({'provider': 'openai', 'model': 'fixture-model', 'effort': None,
            'mode': 'ask', 'prompt': 'Review this', 'timeout_seconds': 5}, 'Quoted evidence')
    return handler, requests, clients, invoke


@pytest.mark.parametrize('failure', ['ReadTimeout', 'ReadError', '500', '503', '429'])
@pytest.mark.asyncio
async def test_bench_real_http_never_replays_ambiguous_or_rejected_post(bench_http, failure):
    import httpx
    handler, requests, clients, invoke = bench_http
    async def fail(request):
        if failure.startswith('Read'):
            raise getattr(httpx, failure)('accepted request, then lost headers', request=request)
        return httpx.Response(int(failure), json={'error': {'message': 'fixture refusal'}})
    handler[0] = fail
    result = await invoke()
    assert len(requests) == 1
    assert result['outcome'] == 'unavailable'
    assert 'no automatic replay' in result['text']
    assert len(clients) == 1 and clients[0].is_closed


@pytest.mark.asyncio
async def test_bench_real_http_cancellation_closes_stream_and_client(bench_http):
    import httpx
    handler, requests, clients, invoke = bench_http
    entered, closed = asyncio.Event(), asyncio.Event()
    class HangingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Future()
            yield b''
        async def aclose(self):
            closed.set()
    async def respond(request):
        return httpx.Response(200, stream=HangingBody())
    handler[0] = respond
    task = asyncio.create_task(invoke())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(requests) == 1 and closed.is_set()
        assert len(clients) == 1 and clients[0].is_closed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('finish', ['stop', 'length'])
@pytest.mark.asyncio
async def test_bench_real_http_success_or_cut_reply_never_starts_second_post(bench_http, finish):
    import httpx
    handler, requests, clients, invoke = bench_http
    async def respond(request):
        payload = json.loads(request.content)
        assert not payload.get('tools')
        frames = [{'choices': [{'delta': {'content': 'Advice'}, 'finish_reason': None}]},
                  {'choices': [{'delta': {}, 'finish_reason': finish}],
                   'usage': {'prompt_tokens': 7, 'completion_tokens': 2}}]
        return httpx.Response(200, content=''.join('data: ' + json.dumps(f) + '\n\n' for f in frames)
                              + 'data: [DONE]\n\n')
    handler[0] = respond
    result = await invoke()
    assert len(requests) == 1 and clients[0].is_closed
    assert 'Advice' in result['text']
    assert result['outcome'] == ('ok' if finish == 'stop' else 'unavailable')
