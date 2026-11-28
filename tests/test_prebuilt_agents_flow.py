"""Authenticated prebuilt cards must reach real Bot Engines and native tools.

Only provider I/O/readiness and the absent parent UI are fixtures. No API keys,
network, inference server, desktop process, or model is used by these checks.
"""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from dream.bots.engines import Engines
from dream.core.agent_templates import get_template
from dream.core.backends.transports.base import Transport
from dream.core.engine import Engine
from dream.core.session_agents import SessionAgentHost
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tui.app import App


class _Reply:
    status_code, headers = 200, {}

    def __init__(self, turn):
        self.turn = turn

    async def aiter_lines(self):
        if self.turn in (1, 2):
            name = 'write_file' if self.turn == 1 else 'read_file'
            arguments = {'path': 'agent-result.txt'}
            if self.turn == 1:
                arguments['content'] = 'Written through the actual native tool.'
            delta = {'tool_calls': [{'index': 0, 'id': f'call-{self.turn}',
                'type': 'function', 'function': {'name': name,
                    'arguments': json.dumps(arguments)}}]}
            finish = 'tool_calls'
        else:
            delta = {'content': 'File verified.' if self.turn == 3 else 'Follow-up complete.'}
            finish = 'stop'
        yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta}]})
        yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {},
            'finish_reason': finish}], 'usage': {'prompt_tokens': 123, 'completion_tokens': 17}})
        yield 'data: [DONE]'

    async def aclose(self):
        pass


class _ScriptedTransport(Transport):
    api = 'test-prebuilt-flow'

    def __init__(self):
        self.requests = []
        self.timeout = httpx.Timeout(30)
        self.followup_entered = asyncio.Event()
        self.followup_release = asyncio.Event()
        self.stop_entered = asyncio.Event()
        self.cancelled = asyncio.Event()

    @asynccontextmanager
    async def stream(self, payload):
        self.requests.append(deepcopy(payload))
        turn = len(self.requests)
        if turn == 4:
            self.followup_entered.set()
            await self.followup_release.wait()
        if turn == 5:
            self.stop_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        yield _Reply(turn)


@pytest.mark.parametrize('provider,model', [
    ('anthropic', 'claude-opus-5-5'),
    ('codex', 'gpt-6.1-sol'),
    ('gemini', 'gemini-3.1-pro-preview'),
    ('grok', 'grok-4.20-beta'),
])
@pytest.mark.asyncio
async def test_authenticated_template_native_tools_followup_and_scoped_stop(
        tmp_path, monkeypatch, provider, model):
    """The card's actual HTTP routes, App dispatch, and Engine form one flow."""
    from dream.core import bench_calls, session_agents
    from dream.core.execution import SandboxCapability
    from dream.memory.embeddings import Embedder, Reranker

    def forbidden(*args, **kwargs):
        raise AssertionError('Unexpected external I/O, model load, advisor, or parent mutation')

    async def no_probe(scope):
        return SandboxCapability(False, 'Fixture does not execute shell commands', scope)

    async def refresh(self, **kwargs):
        pass

    monkeypatch.setattr(Engines, 'refresh', refresh)
    monkeypatch.setattr(Engines, 'ready', lambda *args: (True, ''))
    monkeypatch.setattr(Engines, 'models', lambda *args: {
        'claude': {'model': 'claude-opus-5-5'},
        'codex': {'model': 'gpt-6.1-sol'},
        'gemini': {'model': 'gemini-3.1-pro-preview'},
        'grok': {'model': 'grok-4.20-beta'},
    })
    monkeypatch.setattr('dream.core.execution.probe_sandbox', no_probe)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbidden)
    monkeypatch.setattr(Embedder, '_ensure', forbidden)
    monkeypatch.setattr(Reranker, '_ensure', forbidden)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    monkeypatch.setattr(bench_calls, 'invoke', forbidden)
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'roles.json'))

    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / '.git').mkdir()
    (workspace / 'AGENTS.md').write_text('PROJECT RULE: verify every created file.')
    parent = SimpleNamespace(session_id='local-parent', workspace=workspace,
        provider=SimpleNamespace(key='machx'), model='unchanged-local-model',
        backend=SimpleNamespace(messages=[
            {'role': 'system', 'content': 'PRIVATE PARENT SYSTEM'},
            {'role': 'user', 'content': 'Work in the project.'},
            {'role': 'assistant', 'content': 'Visible parent context',
                'reasoning_content': 'PRIVATE PARENT REASONING'}]),
        _session_mcp_configs=(), _tool_context=None, stop=forbidden)
    original_history = deepcopy(parent.backend.messages)
    original_backend = parent.backend
    bus, instances, transports, controls = EventBus(), [], [], []

    def engine_factory(**kwargs):
        engine = Engine(**kwargs)
        transport = _ScriptedTransport()
        engine._bot_transport = lambda: transport
        instances.append(engine)
        transports.append(transport)
        return engine

    # Exercise App's actual lazy getter; replace only its external storage/I/O
    # construction parameters, never the controller or Engine implementation.
    def host_factory(**kwargs):
        return SessionAgentHost(**kwargs, root=tmp_path / 'private-agents',
                                engine_factory=engine_factory)

    monkeypatch.setattr(session_agents, 'SessionAgentHost', host_factory)
    app = App.__new__(App)
    app.engine, app.mode, app.bus = parent, 'auto', bus
    app._council_status = lambda: {'main_available': True, 'busy': True}
    app._get_bench = forbidden
    app._execute_council_control = forbidden

    async def dispatch(payload):
        controls.append(deepcopy(payload))
        return await app._runtime_control(payload)

    server = StudioServer(bus, session={'session_id': parent.session_id}, on_control=dispatch)
    headers = {'x-dream-token': server.token}
    run_id = uuid4().hex
    launch = {'action': 'launch_template', 'template_id': 'software-engineer',
        'session_id': parent.session_id, 'request_id': run_id, 'provider': provider,
        'model': model, 'effort': None,
        'prompt': 'Create agent-result.txt and read it back to verify its content.'}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                base_url='http://127.0.0.1') as client:
        async def post(path, payload):
            response = await client.post(path, headers=headers, json=payload)
            assert response.status_code == 200, response.text
            return response.json()['result']

        async def wait_card(state):
            async with asyncio.timeout(15):
                while True:
                    response = await client.get('/api/dream-agents', headers=headers)
                    assert response.status_code == 200, response.text
                    row = next((r for r in response.json()['runs'] if r['run_id'] == run_id), None)
                    if row and row['state'] == state:
                        return row
                    assert not row or row['state'] not in {'failed', 'unknown', 'interrupted'}, row
                    await asyncio.sleep(.01)

        try:
            assert (await client.post('/api/dream-agents', json=launch)).status_code == 401
            assert not instances and not controls
            await post('/api/dream-agents', launch)
            card = await wait_card('completed')
            assert len(instances) == 1
            engine, transport = instances[0], transports[0]
            assert engine.model == model and engine.provider.key == provider
            assert card['agent_session_id'] == engine.session_id != parent.session_id
            assert card['tool_count'] == 2 and card['result'] == 'File verified.'
            assert card['usage']['prompt_tokens'] == 123 and card['usage']['gen_n'] == 17
            assert card['usage']['window'] > 0
            assert (workspace / 'agent-result.txt').read_text() == 'Written through the actual native tool.'
            assert Path(engine.store.db_path).is_relative_to(tmp_path / 'private-agents')
            assert len(transport.requests) == 3
            assert all(request['model'] == model for request in transport.requests)
            sent = '\n'.join(str(m.get('content', '')) for m in transport.requests[0]['messages'])
            assert get_template('software-engineer')['instructions'] in sent
            assert 'PROJECT RULE' in sent
            assert 'PRIVATE PARENT SYSTEM' not in sent and 'PRIVATE PARENT REASONING' not in sent
            read_results = [m for m in transport.requests[2]['messages']
                            if m.get('role') == 'tool' and m.get('tool_call_id') == 'call-2']
            assert read_results and 'Written through the actual native tool.' in str(read_results)
            # Repeating the same launch is a read of the existing run, not replay.
            await post('/api/dream-agents', launch)
            assert len(instances) == 1 and len(transport.requests) == 3

            message = {'action': 'session_agent_message', 'session_id': parent.session_id,
                'run_id': run_id, 'message_id': uuid4().hex, 'prompt': 'Summarize the verified file.'}
            await post('/api/control', message)
            await asyncio.wait_for(transport.followup_entered.wait(), 10)
            running = await wait_card('running')
            assert running['revision'] > card['revision']
            transport.followup_release.set()
            followup = await wait_card('completed')
            assert followup['result'] == 'Follow-up complete.'
            assert len(instances) == 1 and len(transport.requests) == 4

            await post('/api/control', {**message, 'message_id': uuid4().hex,
                                       'prompt': 'Wait until I stop this agent.'})
            await asyncio.wait_for(transport.stop_entered.wait(), 10)
            wrong = await client.post('/api/dream-agents', headers=headers, json={
                'action': 'stop', 'session_id': 'another-session', 'run_id': run_id})
            assert wrong.status_code == 400 and not transport.cancelled.is_set()
            await post('/api/dream-agents', {'action': 'stop',
                'session_id': parent.session_id, 'run_id': run_id})
            await asyncio.wait_for(transport.cancelled.wait(), 5)
            await wait_card('stopped')
            assert app.engine is parent and parent.backend is original_backend
            assert parent.model == 'unchanged-local-model' and parent.backend.messages == original_history
            status_calls = [c for c in controls if c['action'] == 'session_agent_status']
            assert status_calls and all(c['session_id'] == parent.session_id for c in status_calls)
            assert not any(c['action'] in {'agent_review', 'agent_work', 'bench_start'} for c in controls)
        finally:
            if server._dream_agents is not None:
                await server._dream_agents.close()
            if getattr(app, '_session_agents', None) is not None:
                await asyncio.wait_for(app._session_agents.close(), 10)
