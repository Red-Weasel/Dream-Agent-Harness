"""Bounded program orchestration, without a model or subprocess dependency."""
import asyncio
import json

import pytest

from dream.core.tool_program import ProgramExecutor


def executor(tmp_path, runner, dispatch=None, classify=None):
    async def default_dispatch(name, args):
        return {'content': [{'type': 'text', 'text': 'private child payload'}]}
    return ProgramExecutor(session_id='owner', workspace=tmp_path,
                           dispatch=dispatch or default_dispatch,
                           classify=classify or (lambda name: False),
                           runner=runner, scope={'workspace': tmp_path})


@pytest.mark.asyncio
async def test_exact_results_reach_code_but_receipt_contains_no_arguments_or_results(tmp_path):
    async def runner(code, call, scope):
        result = await call('read_file', {'path': 'private argument'})
        assert result['content'][0]['text'] == 'private child payload'
        return {'status': 'completed', 'output': 'selected answer'}
    service = executor(tmp_path, runner)
    receipt = await service.execute({'code': 'text(...)', 'tools': ['read_file']})
    assert receipt['status'] == 'completed'
    assert receipt['output'] == 'selected answer'
    assert receipt['calls'][0]['status'] == 'succeeded'
    assert receipt['calls'][0]['call_id'].startswith(receipt['program_id'])
    assert 'private' not in json.dumps(receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [
    {'code': ''}, {'tools': []}, {'tools': ['read_file', 'read_file']},
    {'tools': ['*']}, {'tools': ['program_execute']}, {'tools': ['run_script']},
    {'tools': ['mcp__dream__tool_call']}, {'tools': ['agent_start']},
    {'tools': ['cron_create']}, {'tools': ['schedule_wakeup']},
    {'max_calls': True}, {'max_calls': 65}, {'concurrency': 5},
    {'tools': ['read_file'] * 33}, {'session_id': 'other'},
])
async def test_invalid_request_never_starts_runner(tmp_path, change):
    async def runner(*args):
        pytest.fail('invalid request reached runner')
    service = executor(tmp_path, runner)
    with pytest.raises(ValueError):
        await service.execute({'code': 'pass', 'tools': ['read_file'], **change})


@pytest.mark.asyncio
async def test_denied_unlisted_and_malformed_calls_never_dispatch(tmp_path):
    async def runner(code, call, scope):
        assert (await call('write_file', {}))['is_error']
        assert (await call('read_file', []))['is_error']
        return {'status': 'completed', 'output': ''}
    async def dispatch(*args):
        pytest.fail('unauthorized call dispatched')
    receipt = await executor(tmp_path, runner, dispatch).execute(
        {'code': 'pass', 'tools': ['read_file']})
    assert receipt['status'] == 'child_error'
    assert [row['status'] for row in receipt['calls']] == ['denied', 'denied']


@pytest.mark.asyncio
async def test_atomic_call_budget_under_concurrent_requests(tmp_path):
    dispatched = []
    async def dispatch(name, args):
        dispatched.append(name)
        await asyncio.sleep(0)
        return {'content': []}
    async def runner(code, call, scope):
        results = await asyncio.gather(*(call('read_file', {}) for _ in range(12)))
        assert sum(not row.get('is_error', False) for row in results) == 3
        return {'status': 'completed', 'output': ''}
    receipt = await executor(tmp_path, runner, dispatch, lambda name: True).execute(
        {'code': 'pass', 'tools': ['read_file'], 'max_calls': 3, 'concurrency': 4})
    assert len(dispatched) == 3
    assert len(receipt['calls']) == 3
    assert receipt['rejected_calls'] == 9


@pytest.mark.asyncio
async def test_readonly_parallelism_and_exclusive_unknown_write(tmp_path):
    active = []
    peak = 0
    async def dispatch(name, args):
        nonlocal peak
        if name == 'write_file':
            assert active == []
        else:
            assert 'write_file' not in active
        active.append(name)
        peak = max(peak, len(active))
        await asyncio.sleep(.005)
        active.remove(name)
        return {'content': []}
    async def runner(code, call, scope):
        await asyncio.gather(*(call(name, {}) for name in [
            'read_file', 'read_file', 'write_file', 'read_file', 'read_file']))
        return {'status': 'completed', 'output': ''}
    receipt = await executor(tmp_path, runner, dispatch, lambda name: name == 'read_file').execute(
        {'code': 'pass', 'tools': ['read_file', 'write_file'], 'concurrency': 2})
    assert peak == 2
    assert all(row['status'] == 'succeeded' for row in receipt['calls'])


@pytest.mark.asyncio
async def test_partial_receipts_distinguish_child_errors_and_code_errors_without_retry(tmp_path):
    attempts = []
    async def dispatch(name, args):
        attempts.append(name)
        if len(attempts) == 2:
            return {'isError': True, 'content': [{'type': 'text', 'text': 'denied'}]}
        return {'content': []}
    async def runner(code, call, scope):
        await call('write_file', {})
        await call('write_file', {})
        return {'status': 'code_error', 'output': 'partial', 'error': 'syntax failure'}
    receipt = await executor(tmp_path, runner, dispatch).execute(
        {'code': 'pass', 'tools': ['write_file']})
    assert attempts == ['write_file', 'write_file']
    assert receipt['status'] == 'code_error'
    assert [row['status'] for row in receipt['calls']] == ['succeeded', 'tool_error']


@pytest.mark.asyncio
async def test_stop_preserves_interrupted_receipts_and_closes_late_admission(tmp_path):
    entered = asyncio.Event()
    calls = []
    saved = []
    async def dispatch(name, args):
        calls.append(name)
        entered.set()
        await asyncio.Event().wait()
    async def runner(code, call, scope):
        saved.append(call)
        await asyncio.gather(call('write_file', {}), call('write_file', {}))
    service = executor(tmp_path, runner, dispatch)
    task = asyncio.create_task(service.execute({'code': 'pass', 'tools': ['write_file']}))
    await asyncio.wait_for(entered.wait(), 1)
    service.stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.last_receipt['status'] == 'cancelled'
    assert [row['status'] for row in service.last_receipt['calls']] == ['interrupted', 'cancelled']
    assert (await saved[0]('write_file', {}))['is_error']
    assert calls == ['write_file']


@pytest.mark.asyncio
async def test_final_output_is_utf8_bounded(tmp_path):
    async def runner(*args):
        return {'status': 'completed', 'output': '💡' * 65536}
    receipt = await executor(tmp_path, runner).execute({'code': 'pass', 'tools': ['read_file']})
    assert len(receipt['output'].encode()) <= 65536
    assert receipt['output_truncated']


@pytest.mark.asyncio
async def test_tool_refuses_global_fallback_and_uses_exact_bound_callback(tmp_path, monkeypatch):
    from dream.tools import context
    from dream.tools.program_tools import program_execute
    seen = []
    async def callback(args):
        seen.append(args)
        return {'status': 'completed', 'output': 'bound'}
    owner = context.ToolContext(None, None, None, 'owner', workspace=tmp_path)
    owner.program_executor = callback
    monkeypatch.setattr(context, '_CTX', owner)
    args = {'code': 'pass', 'tools': ['read_file']}
    assert (await program_execute.handler(args))['is_error']
    assert not seen
    with context.bind_context(owner):
        result = await program_execute.handler(args)
    assert not result.get('is_error')
    assert seen == [args]


@pytest.mark.asyncio
async def test_unknown_tools_are_serial_even_when_concurrency_is_four(tmp_path):
    active = 0
    async def dispatch(name, args):
        nonlocal active
        active += 1
        assert active == 1
        await asyncio.sleep(0)
        active -= 1
        return {'content': []}
    async def runner(code, call, scope):
        await asyncio.gather(*(call('external_tool', {}) for _ in range(8)))
        return {'status': 'completed', 'output': []}
    receipt = await executor(tmp_path, runner, dispatch).execute(
        {'code': 'pass', 'tools': ['external_tool'], 'concurrency': 4})
    assert receipt['status'] == 'completed'


@pytest.mark.asyncio
async def test_dispatch_exception_and_invalid_json_preserve_receipts_without_leaking_error(tmp_path):
    attempts = 0
    async def dispatch(name, args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError('private argument and credentials in backend exception')
        return {'content': {object()}}
    async def runner(code, call, scope):
        assert (await call('external_tool', {}))['is_error']
        assert (await call('external_tool', {}))['is_error']
        return {'status': 'completed', 'output': []}
    receipt = await executor(tmp_path, runner, dispatch).execute(
        {'code': 'pass', 'tools': ['external_tool']})
    assert receipt['status'] == 'child_error'
    assert attempts == 2
    assert 'private' not in json.dumps(receipt)
    assert [row['error_type'] for row in receipt['calls']] == ['PermissionError', 'TypeError']


@pytest.mark.asyncio
async def test_finished_executor_cannot_replay_or_admit_stale_callback(tmp_path):
    callbacks = []
    async def runner(code, call, scope):
        callbacks.append(call)
        return {'status': 'completed', 'output': [{'selected': 3}]}
    service = executor(tmp_path, runner)
    args = {'code': 'pass', 'tools': ['read_file']}
    receipt = await service.execute(args)
    assert receipt['output'] == [{'selected': 3}]
    assert (await callbacks[0]('read_file', {}))['is_error']
    with pytest.raises(ValueError, match='replayed'):
        await service.execute(args)
    assert len(callbacks) == 1


@pytest.mark.asyncio
async def test_runner_cannot_turn_stop_into_success(tmp_path):
    started = asyncio.Event()
    async def runner(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {'status': 'completed', 'output': ''}
    service = executor(tmp_path, runner)
    task = asyncio.create_task(service.execute({'code': 'pass', 'tools': ['read_file']}))
    await started.wait()
    service.stop()
    assert (await task)['status'] == 'cancelled'


@pytest.mark.asyncio
async def test_aclose_waits_for_child_cleanup_and_is_idempotent(tmp_path):
    started, cleaned = asyncio.Event(), asyncio.Event()
    async def dispatch(name, args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(.01)
            cleaned.set()
    async def runner(code, call, scope):
        await call('write_file', {})
    service = executor(tmp_path, runner, dispatch)
    task = asyncio.create_task(service.execute({'code': 'pass', 'tools': ['write_file']}))
    await started.wait()
    service.stop()
    await service.aclose()
    assert cleaned.is_set()
    assert not service._children
    with pytest.raises(asyncio.CancelledError):
        await task
    await service.aclose()
    assert service.last_receipt['calls'][0]['status'] == 'interrupted'
    assert service.last_receipt['status'] == 'cancelled'


@pytest.mark.asyncio
async def test_oversized_child_results_are_unavailable_not_success(tmp_path):
    attempts = 0
    async def dispatch(name, args):
        nonlocal attempts
        attempts += 1
        return {'structuredContent': {'large': '💡' * (1024 * 1024)}}
    async def runner(code, call, scope):
        result = await call('read_file', {})
        assert result['is_error']
        assert '4 MiB' in result['content'][0]['text']
        assert len(json.dumps(result)) < 1024
        return {'status': 'completed', 'output': ''}
    receipt = await executor(tmp_path, runner, dispatch).execute(
        {'code': 'pass', 'tools': ['read_file']})
    assert attempts == 1
    assert receipt['status'] == 'child_error'
    assert receipt['calls'][0]['status'] == 'result_unavailable'
    assert 'large' not in json.dumps(receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', ['é' * 800000, 'x' * (4 * 1024 * 1024 - 100)],
                         ids=['unicode-escape-expansion', 'envelope-headroom'])
async def test_wire_expansion_or_envelope_limit_stays_child_error_when_program_handles_it(tmp_path, payload):
    from dream.core.tool_program_runner import ProgramLimits, ProgramProtocolError, _encode
    attempts = 0
    bridge_errors = []
    async def dispatch(name, args):
        nonlocal attempts
        attempts += 1
        return {'structuredContent': {'value': payload}}
    async def runner(code, call, scope):
        result = await call('read_file', {})
        # Model a program catching a bridge rejection and completing normally,
        # using the production encoder and its full response-frame boundary.
        try:
            frame = {'kind': 'result', 'id': 'c' * 256, 'result': result}
            if len(_encode(frame)) > ProgramLimits().frame_bytes:
                raise ProgramProtocolError('RPC response exceeds frame limit')
            if result.get('is_error'):
                raise ProgramProtocolError('Child result unavailable')
        except ProgramProtocolError as exc:
            bridge_errors.append(str(exc))
        return {'status': 'completed', 'output': ['handled child error']}
    receipt = await executor(tmp_path, runner, dispatch).execute(
        {'code': 'try { await tools.call("read_file", {}); } catch (e) { text("handled"); }',
         'tools': ['read_file']})
    assert attempts == 1
    assert bridge_errors == ['Child result unavailable']
    assert receipt['status'] == 'child_error'
    assert receipt['calls'][0]['status'] == 'result_unavailable'
