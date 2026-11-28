"""Program tools use the actual shared dispatcher, not a parallel handler path."""
import json
from types import SimpleNamespace

import pytest
from claude_agent_sdk import SdkMcpTool

from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.engine import Engine
from dream.core.providers import get_provider
from dream.tools.context import ToolContext, bind_context, ok
from dream.tools.program_tools import program_execute


def fixture_engine(tmp_path, monkeypatch):
    value = Engine(provider='machx', model='fixture', workspace=tmp_path,
                   mode_getter=lambda: 'auto')
    value.session_id = 'owned-session'
    value._started = value._backend_available = True
    value._tool_context = ToolContext(None, None, None, value.session_id, workspace=tmp_path)
    value._tool_context.program_executor = value._execute_tool_program
    entered = []

    async def read(args):
        entered.append(args['path'])
        return ok(json.dumps({'value': args['path'], 'large_intermediate': 'private-evidence'}))

    target = SdkMcpTool(name='read_file', description='Synthetic read',
        input_schema={'type': 'object', 'properties': {'path': {'type': 'string'}},
                      'required': ['path'], 'additionalProperties': False}, handler=read)
    tools = [value._wrap_tool(t) for t in (program_execute, target)]
    value._session_tools = {tool.name: tool for tool in tools}
    value.backend = OpenAICompatBackend(provider=get_provider('machx'), model='fixture',
        system_prompt='Fixture', tools=tools, permission_cb=value._authorize_tool)
    monkeypatch.setattr('dream.core.raw_trace.append_event', lambda *args, **kwargs: None)
    return value, entered


async def invoke(value, args, allowed=None):
    with bind_context(value._tool_context):
        return await value.backend._exec_tool('program_execute', args, allowed=allowed)


async def test_registered_program_dispatch_preserves_schema_context_and_reduced_output(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)

    async def runner(code, dispatch, scope):
        child = await dispatch('read_file', {'path': 'one'})
        assert child['content'] and scope is value.execution_scope
        return {'status': 'completed', 'output': ['selected result']}

    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']})
    result = json.loads(text)
    assert not failed and result['status'] == 'completed'
    assert entered == ['one']
    assert 'private-evidence' not in text and result['output'] == ['selected result']
    assert result['calls'][0]['status'] == 'succeeded'


async def test_worker_program_cannot_expand_its_tools(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    ran = []
    async def runner(*args):
        ran.append(True)
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']},
                                allowed={'program_execute'})
    assert failed and ('scope' in text or 'offered' in text)
    assert not entered and not ran


async def test_child_schema_failure_never_enters_handler(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    async def runner(code, dispatch, scope):
        result = await dispatch('read_file', {'wrong': True})
        assert result['is_error']
        return {'status': 'completed', 'output': []}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']})
    assert failed and json.loads(text)['status'] == 'child_error' and not entered


async def test_no_native_or_global_caller_authority(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    with bind_context(value._tool_context):
        result = await program_execute.handler({'code': 'fixture', 'tools': ['read_file']})
    assert result['is_error'] and 'caller' in result['content'][0]['text'].lower()
    assert not entered


async def test_stale_backend_after_queue_refuses_child(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    original = value.backend
    async def runner(code, dispatch, scope):
        value.backend = SimpleNamespace()
        result = await dispatch('read_file', {'path': 'never'})
        return {'status': 'completed', 'output': [result['is_error']]}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']})
    assert failed and not entered
    value.backend = original


async def test_real_program_composes_results_through_shared_dispatch(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    text, failed = await invoke(value, {'code': '''
const results = await Promise.all(['one','two'].map(path => tools.call('read_file', {path})));
text(results.map(r => JSON.parse(r.content[0].text).value).join(','));
''', 'tools': ['read_file'], 'concurrency': 2})
    result = json.loads(text)
    if result['status'] == 'unavailable':
        pytest.skip(result['error'])
    assert not failed, text
    assert result['output'] == ['one,two'] and entered == ['one','two']
    assert 'private-evidence' not in text and len(result['calls']) == 2


async def test_session_replacement_while_child_waits_for_approval_never_dispatches(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    original = value.backend
    original.ask_tools = frozenset({'read_file'})
    async def permission(name, arguments):
        if name == 'read_file':
            value.backend = SimpleNamespace()
        return True
    original.permission_cb = permission
    async def runner(code, dispatch, scope):
        result = await dispatch('read_file', {'path': 'never'})
        return {'status': 'completed', 'output': [result['is_error']]}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']})
    assert failed and not entered
    value.backend = original


async def test_durable_program_receipt_survives_code_failure(tmp_path, monkeypatch):
    value, entered = fixture_engine(tmp_path, monkeypatch)
    async def runner(code, dispatch, scope):
        await dispatch('read_file', {'path': 'completed'})
        return {'status': 'failed', 'output': [], 'error': 'fixture code failure'}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']})
    result = json.loads(text)
    from pathlib import Path
    records = [json.loads(line) for line in (Path(result['receipt']['path']) / 'ledger.jsonl').read_text().splitlines()]
    assert failed and entered == ['completed']
    assert [record['event'] for record in records] == [
        'program_admitted', 'program_call_admitted', 'program_call_returned', 'program_ended']
    assert records[-1]['state']['outcome'] == 'code_error'
    assert 'private-evidence' not in (Path(result['receipt']['path']) / 'ledger.jsonl').read_text()


async def test_stop_fences_approval_that_swallows_cancellation(tmp_path, monkeypatch):
    import asyncio
    value, entered = fixture_engine(tmp_path, monkeypatch)
    waiting = asyncio.Event()
    value.backend.ask_tools = frozenset({'read_file'})
    async def permission(name, arguments):
        if name == 'read_file':
            waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return True
        return True
    value.backend.permission_cb = permission
    async def runner(code, dispatch, scope):
        await dispatch('read_file', {'path': 'never'})
        return {'status': 'completed', 'output': []}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    task = asyncio.create_task(invoke(value, {'code': 'fixture', 'tools': ['read_file']}))
    await asyncio.wait_for(waiting.wait(), 2)
    await value._stop_tool_programs()
    result = await asyncio.gather(task, return_exceptions=True)
    assert not entered
    assert isinstance(result[0], asyncio.CancelledError) or result[0][1] is True


@pytest.mark.parametrize('change', ['plan', 'scope', 'disabled', 'time', 'tokens'])
async def test_nested_write_rechecks_live_admission_after_hook(tmp_path, monkeypatch, change):
    from dataclasses import replace
    from dream.telemetry.runtime import RunMeter
    import time
    value, entered = fixture_engine(tmp_path, monkeypatch)
    mode = ['auto']
    value._mode_getter = lambda: mode[0]
    async def write(arguments):
        entered.append('WRITE')
        return ok('returned')
    target = SdkMcpTool(name='write_file', description='Synthetic write',
        input_schema={'type': 'object', 'properties': {'path': {'type': 'string'}},
                      'required': ['path']}, handler=write)
    target = value._wrap_tool(target)
    value._session_tools['write_file'] = target
    value.backend.tools_by_name['write_file'] = target
    async def permission(*args):
        return True
    value.backend.permission_cb = permission
    profile = SimpleNamespace(max_run_tools=128, max_run_tokens=10, max_run_seconds=30, max_wall_seconds=None)
    meter = RunMeter(value.session_id, 1, profile)
    value.runtime_meter = value.backend.runtime_meter = meter
    changed = []
    async def hook(kind, payload):
        if kind == 'before_tool' and payload['tool'] == 'write_file':
            changed.append(True)
            if change == 'plan':
                mode[0] = 'plan'
            elif change == 'scope':
                value.execution_scope = replace(value.execution_scope, expires_at=time.monotonic() + 100)
            elif change == 'disabled':
                monkeypatch.setattr('dream.extensions.tool_enabled', lambda tool: tool.name != 'write_file')
            elif change == 'time':
                meter.started -= 60
            else:
                meter.prompt_tokens = 10
        return SimpleNamespace(allowed=True, outcomes=[])
    monkeypatch.setattr('dream.hooks.run_hooks', hook)
    async def runner(code, dispatch, scope):
        await dispatch('write_file', {'path': 'fixture.txt'})
        return {'status': 'completed', 'output': []}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['write_file']})
    assert changed, text
    assert not entered, 'Write crossed the changed admission boundary'
    assert failed and json.loads(text)['status'] == 'child_error'


@pytest.mark.parametrize('limit,success', [(1, False), (2, True)])
async def test_reserved_tool_budget_is_not_double_charged(tmp_path, monkeypatch, limit, success):
    from dream.telemetry.runtime import RunMeter
    value, entered = fixture_engine(tmp_path, monkeypatch)
    meter = RunMeter(value.session_id, 1, SimpleNamespace(
        max_run_tools=limit, max_run_tokens=0, max_run_seconds=None, max_wall_seconds=None))
    value.runtime_meter = value.backend.runtime_meter = meter
    async def runner(code, dispatch, scope):
        await dispatch('read_file', {'path': 'one'})
        return {'status': 'completed', 'output': []}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)
    text, failed = await invoke(value, {'code': 'fixture', 'tools': ['read_file']})
    assert failed is not success
    assert entered == (['one'] if success else [])
    assert meter.tools == limit
