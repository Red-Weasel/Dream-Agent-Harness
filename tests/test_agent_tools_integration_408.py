"""Registered tools → owner App → SessionAgentHost → real child Engine, fake I/O."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from dream.bots.engines import Engines
from dream.core.engine import Engine
from dream.core.session_agents import SessionAgentHost
from dream.gui.bus import EventBus
from dream.tools.context import ToolContext, bind_context
from dream.tui.app import App
from test_prebuilt_agents_flow import _ScriptedTransport


@pytest.mark.parametrize('provider,model', [
    ('grok', 'grok-4.20-beta'), ('anthropic', 'claude-opus-5-5'),
    ('gemini', 'gemini-3.1-pro-preview')])
@pytest.mark.asyncio
async def test_codex_lead_uses_registered_cross_provider_agent(tmp_path, monkeypatch, provider, model):
    from dream.core import bench_calls, session_agents
    from dream.core.execution import SandboxCapability
    from dream.memory.embeddings import Embedder, Reranker
    from dream.tools.agent_tools import AGENT_TOOL_NAMES
    from dream.tools.registry import _BASE_TOOLS

    def forbidden(*args, **kwargs):
        raise AssertionError('Unexpected provider I/O, GPU load, subprocess or advisor fallback')

    async def refresh(self, **kwargs):
        pass

    async def no_probe(scope):
        return SandboxCapability(False, 'No shell in fixture', scope)

    monkeypatch.setattr(Engines, 'refresh', refresh)
    monkeypatch.setattr(Engines, 'ready', lambda *args: (True, ''))
    monkeypatch.setattr(Engines, 'models', lambda *args: {
        'claude': {'model': 'claude-opus-5-5'}, 'codex': {'model': 'gpt-6.1-sol'},
        'gemini': {'model': 'gemini-3.1-pro-preview'}, 'grok': {'model': 'grok-4.20-beta'}})
    monkeypatch.setattr('dream.core.execution.probe_sandbox', no_probe)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbidden)
    monkeypatch.setattr(Embedder, '_ensure', forbidden)
    monkeypatch.setattr(Reranker, '_ensure', forbidden)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    monkeypatch.setattr(bench_calls, 'invoke', forbidden)
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / '.git').mkdir()
    (workspace / 'AGENTS.md').write_text('PROJECT RULE: verify the artifact.')
    parent = Engine(provider='codex', model='gpt-6.1-sol', shared_signin=True,
                    workspace=workspace, mode_getter=lambda: 'auto')
    parent.session_id = 'codex-parent'
    parent.backend = SimpleNamespace(messages=[{'role': 'user', 'content': 'Create and verify the assigned artifact.'}])
    parent._session_mcp_configs = ()
    parent._tool_context = ToolContext(None, None, None, parent.session_id, workspace=workspace)
    original_messages = deepcopy(parent.backend.messages)
    instances, transports = [], []

    def engine_factory(**kwargs):
        engine = Engine(**kwargs)
        transport = _ScriptedTransport()
        engine._bot_transport = lambda: transport
        instances.append(engine)
        transports.append(transport)
        return engine

    monkeypatch.setattr(session_agents, 'SessionAgentHost',
                        lambda **kwargs: SessionAgentHost(**kwargs, root=tmp_path / 'private-agents', engine_factory=engine_factory))
    app = App.__new__(App)
    app.engine, app.mode, app.bus = parent, 'auto', EventBus()
    app._bind_session_agents()
    tools = {tool.name: parent._wrap_tool(tool) for tool in _BASE_TOOLS if tool.name in AGENT_TOOL_NAMES}

    async def call(name, payload):
        result = await tools[name].handler(payload)
        assert not result.get('is_error'), result
        return json.loads(result['content'][0]['text'])

    run_id = uuid4().hex
    args = {'request_id': run_id, 'provider': provider, 'model': model,
            'template_id': 'software-engineer',
            'prompt': 'Create agent-result.txt and read it back to verify its exact content.'}

    async def wait_state(state):
        async with asyncio.timeout(15):
            while True:
                row = (await call('agent_status', {'run_id': run_id}))['status']
                if row['state'] == state:
                    return row
                assert row['state'] not in {'failed', 'interrupted'}, row
                await asyncio.sleep(.01)

    try:
        catalog = await call('agent_catalog', {})
        assert catalog['model_controls_available']
        assert any(choice['key'] == provider for choice in catalog['choices'])
        await call('agent_start', args)
        row = await wait_state('completed')
        assert row['provider'] == provider and row['model'] == model
        assert row['tool_count'] == 2 and row['result'] == 'File verified.'
        assert (workspace / 'agent-result.txt').read_text() == 'Written through the actual native tool.'
        assert len(instances) == 1 and len(transports[0].requests) == 3
        assert all(request['model'] == model for request in transports[0].requests)
        assert not (AGENT_TOOL_NAMES & set(instances[0].tool_names))
        assert instances[0]._tool_context.session_agents is None
        await call('agent_start', args)
        assert len(instances) == 1
        conflict = await tools['agent_start'].handler({**args, 'model': 'other-model'})
        assert conflict.get('is_error')

        message = {'run_id': run_id, 'message_id': uuid4().hex, 'prompt': 'Summarize the artifact.'}
        await call('agent_message', message)
        await asyncio.wait_for(transports[0].followup_entered.wait(), 10)
        transports[0].followup_release.set()
        await wait_state('completed')
        await call('agent_message', message)
        assert len(transports[0].requests) == 4
        await call('agent_message', {**message, 'message_id': uuid4().hex, 'prompt': 'Wait for cancellation.'})
        await asyncio.wait_for(transports[0].stop_entered.wait(), 10)
        await call('agent_stop', {'run_id': run_id})
        await asyncio.wait_for(transports[0].cancelled.wait(), 5)
        assert (await call('agent_status', {'run_id': run_id}))['status']['state'] == 'stopped'
        assert parent.model == 'gpt-6.1-sol' and parent.backend.messages == original_messages
        app.engine = SimpleNamespace(session_id=parent.session_id, workspace=workspace)
        assert (await tools['agent_start'].handler({**args, 'request_id': uuid4().hex})).get('is_error')
        with bind_context(ToolContext(None, None, None, 'other', workspace=workspace)):
            assert (await tools['agent_status'].handler({})).get('is_error')
    finally:
        app.engine = parent
        if getattr(app, '_session_agents', None):
            await asyncio.wait_for(app._session_agents.close(), 10)
