"""Model-facing session agents: exact routing, ownership and discoverability."""
import json
import asyncio
from types import SimpleNamespace

import pytest

from dream.tools.context import ToolContext, bind_context


def result_text(result):
    return result['content'][0]['text']


@pytest.mark.asyncio
async def test_start_requires_explicit_routing_and_preserves_request(tmp_path):
    from dream.tools.agent_tools import agent_start
    received = []

    async def dispatch(payload):
        received.append(payload)
        return {'run_id': payload['run_id'], 'state': 'queued'}

    context = ToolContext(None, None, None, 'owner', workspace=tmp_path,
                          session_agents=dispatch)
    args = {'request_id': '1' * 32, 'provider': 'grok', 'model': 'exact-grok-model',
            'prompt': 'Research the parser and report concrete findings.',
            'template_id': 'researcher'}
    with bind_context(context):
        result = await agent_start.handler(args)
        assert not result.get('is_error'), result
        assert json.loads(result_text(result))['run_id'] == args['request_id']
        assert received[0]['model'] == args['model']
        assert received[0]['session_id'] == 'owner'
        assert len(received[0]['instructions']) > 1000
        for field in ('model', 'provider', 'prompt'):
            invalid = dict(args)
            invalid.pop(field)
            assert (await agent_start.handler(invalid)).get('is_error')
        assert len(received) == 1
        # DREAM-784: the id is the model's own label and optional. Left out, Dream makes one.
        unlabelled = dict(args)
        unlabelled.pop('request_id')
        made = await agent_start.handler(unlabelled)
        assert not made.get('is_error') and len(received) == 2
        assert len(received[1]['run_id']) == 32 and received[1]['run_id'] != args['request_id']
        assert received[1]['model'] == args['model'] and received[1]['prompt'] == args['prompt']


@pytest.mark.asyncio
async def test_no_global_context_or_child_authority(tmp_path):
    from dream.tools.agent_tools import agent_catalog
    assert (await agent_catalog.handler({})).get('is_error')
    context = ToolContext(None, None, None, 'child', workspace=tmp_path,
                          bot=SimpleNamespace(), session_agents=lambda payload: None)
    with bind_context(context):
        assert (await agent_catalog.handler({})).get('is_error')


def test_common_registry_contains_agent_lifecycle():
    from dream.tools.registry import _BASE_TOOLS
    names = {tool.name for tool in _BASE_TOOLS}
    assert {'agent_catalog', 'agent_start', 'agent_status', 'agent_message', 'agent_stop'} <= names


@pytest.mark.asyncio
async def test_app_binding_rejects_workspace_session_worker_and_unsupported_bridge(tmp_path, monkeypatch):
    from dream.tui.app import App
    from dream.tools.agent_tools import agent_start, agent_status
    from dream.core.backends import openai_compat
    context = ToolContext(None, None, None, 'owner', workspace=tmp_path)
    engine = SimpleNamespace(session_id='owner', workspace=tmp_path, _tool_context=context,
                             provider=SimpleNamespace(kind='openai'))
    app = App.__new__(App)
    app.engine = engine
    app.mode = 'auto'
    calls = []

    async def control(payload, *, admission_guard=None):
        if admission_guard:
            admission_guard()
        calls.append(payload)
        return {'runs': []}

    app._get_session_agents = lambda: SimpleNamespace(control=control)
    app._bind_session_agents()
    with bind_context(context):
        assert not (await agent_status.handler({})).get('is_error')
        engine.workspace = tmp_path / 'other'
        assert (await agent_status.handler({})).get('is_error')
        engine.workspace = tmp_path
        engine.session_id = 'different'
        assert (await agent_status.handler({})).get('is_error')
        engine.session_id = 'owner'
        engine._tool_context = ToolContext(None, None, None, 'owner', workspace=tmp_path)
        assert (await agent_status.handler({})).get('is_error')
        engine._tool_context = context
        monkeypatch.setattr(openai_compat, 'active_worker', lambda: {'run_id': 'worker'})
        assert (await agent_status.handler({})).get('is_error')
        monkeypatch.setattr(openai_compat, 'active_worker', lambda: None)
        engine.provider.kind = 'cli'
        assert 'delegated-caller identity' in result_text(await agent_status.handler({}))
        engine.provider.kind = 'openai'
        app.mode = 'red_team'
        rejected = await agent_start.handler({'request_id': 'a' * 32, 'provider': 'grok',
            'model': 'exact', 'prompt': 'Research syntax.', 'instructions': 'Research only.'})
        assert 'red_team' in result_text(rejected)
        app.mode = 'auto'
        forged = {'request_id': 'a' * 32, 'provider': 'grok', 'model': 'exact',
                  'prompt': 'Research syntax.', 'instructions': 'Research only.', 'session_id': 'another'}
        assert (await agent_start.handler(forged)).get('is_error')
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_native_mcp_and_description_catalog_share_the_registered_tools(monkeypatch):
    from dream.tools import registry
    from dream.core import discovery
    from dream.tools.agent_tools import AGENT_TOOL_NAMES
    monkeypatch.setattr(registry, '_load_custom_tools', lambda: ([], []))
    built = registry.build()
    server = built['server']['instance']
    # MCP SDK 2 (DREAM-791): the server's registered tools/list handler returns the listing itself.
    entry = server.get_request_handler('tools/list')
    listed = await entry.handler(None, entry.params_type())
    names = {tool.name for tool in listed.tools}
    assert AGENT_TOOL_NAMES <= names
    for tool in built['tools']:
        if tool.name in AGENT_TOOL_NAMES:
            line = discovery.catalog_line({'function': {'name': tool.name, 'description': tool.description}})
            assert line.startswith(tool.name + ' — ') and '\n' not in line
            assert tool.input_schema['additionalProperties'] is False


@pytest.mark.asyncio
async def test_status_surfaces_pending_decisions_without_answering_them(tmp_path):
    from dream.tools.agent_tools import agent_message, agent_status
    calls = []

    async def control(payload):
        calls.append(payload)
        if payload['action'] == 'session_agent_message':
            raise ValueError('Review interrupted work before sending another task.')
        return {'runs': [{'run_id': 'a' * 32, 'state': 'waiting_for_approval',
                          'events': [{'t': 'approval', 'state': 'pending', 'text': 'Write requested artifact?'}]}]}

    context = ToolContext(None, None, None, 'owner', workspace=tmp_path, session_agents=control)
    with bind_context(context):
        result = json.loads(result_text(await agent_status.handler({'run_id': 'a' * 32})))
        assert result['status']['state'] == 'waiting_for_approval'
        assert result['status']['pending'][0]['text'] == 'Write requested artifact?'
        assert 'events' not in result['status']
        assert 'owner' in result['owner_action_guidance']
        assert (await agent_message.handler({'run_id': 'a' * 32, 'message_id': 'b' * 32,
                                             'prompt': 'Continue.'})).get('is_error')
    assert [call['action'] for call in calls] == ['session_agent_status', 'session_agent_message']


@pytest.mark.asyncio
async def test_catalog_compact_defaults_and_explicit_template(tmp_path, monkeypatch):
    from dream.tui.app import App
    from dream.tools.agent_tools import agent_catalog
    from dream.core import bench_calls
    monkeypatch.setattr(bench_calls, 'agent_choices', lambda **kwargs: [
        {'key': 'antigravity', 'available': True, 'readiness': 'unchecked',
         'models': [{'id': 'exact-gemini-model', 'source': 'bundled'}]}])
    context = ToolContext(None, None, None, 'owner', workspace=tmp_path)
    app = App.__new__(App)
    app.mode = 'auto'
    app.engine = SimpleNamespace(session_id='owner', workspace=tmp_path, _tool_context=context,
                                 provider=SimpleNamespace(kind='openai'))
    app._bind_session_agents()
    with bind_context(context):
        catalog = json.loads(result_text(await agent_catalog.handler({})))
        assert all('instructions' not in row for row in catalog['templates'])
        assert all(row['readiness'] == 'unchecked' for row in catalog['choices'])
        selected = json.loads(result_text(await agent_catalog.handler({'template_id': 'researcher'})))
        assert len(selected['templates']) == 1 and len(selected['templates'][0]['instructions']) > 1000


@pytest.mark.asyncio
async def test_status_wait_expiry_keeps_running_and_bounds_events(tmp_path):
    from dream.tools.agent_tools import agent_status
    calls = []

    async def control(payload):
        calls.append(payload)
        return {'runs': [{'run_id': 'a' * 32, 'state': 'running', 'prompt': 'NEVER REPEAT THIS PROMPT',
                          'result': 'x' * 5000, 'events': [{'t': 'text', 'text': str(i)} for i in range(30)]}]}

    context = ToolContext(None, None, None, 'owner', workspace=tmp_path, session_agents=control)
    with bind_context(context):
        output = await agent_status.handler({'run_id': 'a' * 32, 'wait_seconds': .01,
                                              'include_events': True, 'event_limit': 2})
        assert not output.get('is_error')
        result = json.loads(result_text(output))['status']
        assert result['state'] == 'running' and result['result_truncated']
        assert len(result['events']) == 2 and result['events'][-1]['text'] == '29'
        assert 'prompt' not in result
        assert len(calls) >= 2 and all(call['action'] == 'session_agent_status' for call in calls)
        assert (await agent_status.handler({'wait_seconds': 31})).get('is_error')


@pytest.mark.asyncio
async def test_status_keeps_real_freetext_question_shape(tmp_path):
    from dream.tools.agent_tools import agent_status

    async def control(payload):
        return {'runs': [{'run_id': 'a' * 32, 'state': 'waiting_for_input', 'events': [
            {'t': 'choice', 'q': 'Which artifact should I inspect?', 'options': [],
             'picked': None, 'question_id': 'question-123', 'id': 'event-123'}]}]}

    context = ToolContext(None, None, None, 'owner', workspace=tmp_path, session_agents=control)
    with bind_context(context):
        result = json.loads(result_text(await agent_status.handler({'run_id': 'a' * 32})))
    question = result['status']['pending'][0]
    assert question['q'] == 'Which artifact should I inspect?'
    assert question['question_id'] == 'question-123' and question['options'] == []


@pytest.mark.asyncio
async def test_app_revalidates_exact_engine_after_waiting_for_host_lock(tmp_path, monkeypatch):
    from dream.tui.app import App
    from dream.core.session_agents import SessionAgentHost
    from dream.tools.agent_tools import agent_start

    context = ToolContext(None, None, None, 'owner', workspace=tmp_path)
    engine = SimpleNamespace(session_id='owner', workspace=tmp_path, _tool_context=context,
                             provider=SimpleNamespace(kind='openai'))
    app = App.__new__(App)
    app.engine, app.mode = engine, 'auto'
    host = SessionAgentHost(parent=lambda: app.engine, mode=lambda: app.mode,
                            emit=lambda event: None, root=tmp_path / 'private-agents')
    admissions = []

    def forbidden_scope(parent):
        admissions.append(parent)
        raise AssertionError('Stale callback reached host scope admission')

    monkeypatch.setattr(host, '_scope', forbidden_scope)
    app._get_session_agents = lambda: host
    app._bind_session_agents()
    await host._lock.acquire()
    try:
        with bind_context(context):
            task = asyncio.create_task(agent_start.handler({'request_id': 'a' * 32,
                'provider': 'grok', 'model': 'exact-model', 'template_id': 'researcher',
                'prompt': 'Inspect the assigned artifact.'}))
        await asyncio.sleep(0)
        assert not task.done()
        # Same IDs/paths must not disguise replacement of the owner Engine.
        app.engine = SimpleNamespace(session_id=engine.session_id, workspace=engine.workspace,
                                      _tool_context=context, provider=engine.provider)
    finally:
        host._lock.release()
    result = await task
    assert result.get('is_error') and 'stale' in result_text(result)
    assert not admissions and not host._rows and not host._scopes
