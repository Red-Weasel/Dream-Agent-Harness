"""Persistent SDK recovery without a live provider or replayed prompts."""
import asyncio
from types import SimpleNamespace

import pytest
from claude_agent_sdk import (
    AssistantMessage, CLIConnectionError, ProcessError, ResultMessage, SystemMessage, TextBlock,
)

from dream.core.backends import anthropic


class Client:
    def __init__(self, options):
        self.options = options
        self.prompts = []
        self.messages = []
        self.dead = False
        self.connect_error = None
        self.disconnect_error = None
        self.disconnects = 0

    async def connect(self):
        self.owner = asyncio.current_task()
        if self.connect_error:
            raise self.connect_error

    async def disconnect(self):
        assert asyncio.current_task() is self.owner
        self.disconnects += 1
        if self.disconnect_error:
            raise self.disconnect_error

    async def query(self, prompt):
        self.prompts.append(prompt)
        if self.dead:
            raise CLIConnectionError('Cannot write to terminated process (exit code: 0)')

    async def receive_response(self):
        for message in self.messages:
            if isinstance(message, Exception):
                raise message
            yield message


@pytest.fixture
def rig(monkeypatch):
    clients = []
    def factory(options):
        client = Client(options)
        clients.append(client)
        return client
    monkeypatch.setattr(anthropic, 'ClaudeSDKClient', factory)
    monkeypatch.setattr(anthropic, '_agent_slots', lambda: None)
    backend = anthropic.AnthropicBackend(system_prompt='fixture', mcp_server=None,
        preapproved_tool_ids=[], agents=None, permission_cb=None, model='fixture')
    monkeypatch.setattr(backend, '_build_options', lambda: SimpleNamespace(resume=None))
    return backend, clients


def terminal(session='fixture-session'):
    return ResultMessage(subtype='success', duration_ms=1, duration_api_ms=1,
        is_error=False, num_turns=1, session_id=session)


def test_dead_client_is_not_reused_and_reconnect_never_replays(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        old = clients[-1]
        old.messages = [SystemMessage(subtype='init', data={'session_id': 'fixture-session'}), terminal()]
        assert [event async for event in backend.ask('first')]
        old.dead = True
        with pytest.raises(RuntimeError, match='/reconnect'):
            _ = [event async for event in backend.ask('uncertain')]
        assert backend.connection_state == 'disconnected'
        assert backend.client is None
        with pytest.raises(RuntimeError, match='/reconnect'):
            _ = [event async for event in backend.ask('do not send')]
        assert old.prompts == ['first', 'uncertain']
        report = await backend.reconnect()
        assert old.disconnects == 1
        assert clients[-1].options.resume == 'fixture-session'
        assert report['resume_requested'] is True
        assert report['resumed'] is False  # No provider confirmation merely from connect().
        assert report['provider_session_id'] == 'fixture-session'
        assert clients[-1].prompts == []
        clients[-1].messages = [terminal()]
        assert [event async for event in backend.ask('explicit next prompt')]
        await backend.disconnect()
    asyncio.run(scenario())


def test_failed_connect_does_not_publish_client(rig, monkeypatch):
    backend, clients = rig
    factory = anthropic.ClaudeSDKClient
    def failed(options):
        client = factory(options)
        client.connect_error = CLIConnectionError('fixture startup failed')
        return client
    monkeypatch.setattr(anthropic, 'ClaudeSDKClient', failed)
    async def scenario():
        with pytest.raises(CLIConnectionError):
            await backend.connect()
        assert backend.client is None
        assert backend.connection_state == 'disconnected'
        assert clients[0].disconnects == 1
    asyncio.run(scenario())


def test_no_observed_session_requires_explicit_fresh_choice(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        old = clients[0]
        with pytest.raises(ValueError, match='/reconnect fresh'):
            await backend.reconnect()
        assert clients == [old] and old.disconnects == 0
        report = await backend.reconnect(allow_fresh=True)
        assert report['resumed'] is False and report['resume_requested'] is False
        assert report['provider_session_id'] is None
        assert 'fresh provider context' in report['message']
        assert len(clients) == 2 and old.disconnects == 1
        assert all(not client.prompts for client in clients)
        await backend.disconnect()
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', [CLIConnectionError('fixture read channel ended'),
                                    ProcessError('fixture process died', exit_code=1), None])
def test_stream_disconnect_keeps_partial_output_and_observed_init_id(rig, failure):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        clients[0].messages = [SystemMessage(subtype='init', data={'session_id': 'observed-init'}),
                              AssistantMessage(content=[TextBlock('partial findings')], model='fixture')]
        if failure:
            clients[0].messages.append(failure)
        events = [event async for event in backend.ask('one request')]
        assert events[0].kind == 'assistant_done' and events[0].data == 'partial findings'
        assert events[-1].kind == 'error' and '/reconnect' in events[-1].data
        assert backend.connection_state == 'disconnected'
        assert backend.provider_session_id == 'observed-init'
        await backend.reconnect()
        assert clients[1].options.resume == 'observed-init'
        assert not clients[1].prompts
        await backend.disconnect()
    asyncio.run(scenario())


def test_failed_cleanup_retains_resource_but_blocks_prompts_and_replacement(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        old = clients[0]
        old.disconnect_error = RuntimeError('fixture cleanup failed')
        with pytest.raises(RuntimeError, match='fixture cleanup failed'):
            await backend.reconnect(allow_fresh=True)
        assert backend.client is None and backend.connection_state == 'disconnected'
        assert len(clients) == 1
        with pytest.raises(RuntimeError, match='/reconnect'):
            _ = [event async for event in backend.ask('must not send')]
        old.disconnect_error = None
        await backend.reconnect(allow_fresh=True)
        assert old.disconnects == 2 and len(clients) == 2
        assert not any(client.prompts for client in clients)
        await backend.disconnect()
    asyncio.run(scenario())


def test_reconnect_refuses_wrong_task_without_cleanup_or_replacement(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        with pytest.raises(RuntimeError, match='task that opened'):
            await asyncio.create_task(backend.reconnect(allow_fresh=True))
        assert len(clients) == 1 and clients[0].disconnects == 0
        await backend.disconnect()
    asyncio.run(scenario())


def test_reconnect_and_parallel_prompt_refuse_live_turn(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        clients[0].messages = [terminal()]
        stream = backend.ask('owned turn')
        await anext(stream)
        with pytest.raises(RuntimeError, match='still processing'):
            await backend.reconnect(allow_fresh=True)
        with pytest.raises(RuntimeError, match='already processing'):
            _ = [event async for event in backend.ask('racing prompt')]
        assert len(clients) == 1 and clients[0].prompts == ['owned turn']
        await stream.aclose()
        assert not backend._turn_active
        await backend.disconnect()
    asyncio.run(scenario())


@pytest.mark.parametrize('value', [None, 123, '', ' padded ', 'control\nchar', 'x' * 257])
def test_malformed_session_id_cannot_enable_implicit_resume(rig, value):
    backend, _ = rig
    backend._remember_session(value)
    assert backend.provider_session_id is None


def test_non_connection_provider_error_does_not_trigger_reconnect(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        clients[0].messages = [ValueError('fixture malformed response')]
        events = [event async for event in backend.ask('one request')]
        assert events[-1].kind == 'error'
        assert '/reconnect' not in events[-1].data
        assert backend.connection_state == 'connected'
        assert backend.client is clients[0]
        await backend.disconnect()
    asyncio.run(scenario())


def test_connect_in_progress_blocks_replacement_and_prompt(rig, monkeypatch):
    backend, clients = rig
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        original = Client.connect
        async def held(client):
            await original(client)
            entered.set()
            await release.wait()
        monkeypatch.setattr(Client, 'connect', held)
        async def owner():
            await backend.connect()
            await backend.disconnect()
        task = asyncio.create_task(owner())
        await entered.wait()
        try:
            assert backend.connection_state == 'connecting'
            with pytest.raises(RuntimeError, match='still processing'):
                await backend.reconnect(allow_fresh=True)
            with pytest.raises(RuntimeError, match='already processing'):
                _ = [event async for event in backend.ask('racing prompt')]
            assert len(clients) == 1 and not clients[0].prompts
        finally:
            release.set()
            await task
    asyncio.run(scenario())


def test_explicit_fresh_ignores_known_session_and_clears_it_after_success(rig):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        backend._remember_session('old-observed-session')
        report = await backend.reconnect(allow_fresh=True)
        assert clients[1].options.resume is None
        assert backend.provider_session_id is None
        assert report['resume_requested'] is False and report['provider_session_id'] is None
        assert not clients[1].prompts
        await backend.disconnect()
    asyncio.run(scenario())


def test_failed_explicit_fresh_preserves_old_resume_id_for_later_retry(rig, monkeypatch):
    backend, clients = rig
    async def scenario():
        await backend.connect()
        backend._remember_session('old-observed-session')
        factory = anthropic.ClaudeSDKClient
        def failing(options):
            client = factory(options)
            client.connect_error = CLIConnectionError('fixture fresh startup failed')
            return client
        monkeypatch.setattr(anthropic, 'ClaudeSDKClient', failing)
        with pytest.raises(CLIConnectionError, match='fixture fresh startup failed'):
            await backend.reconnect(allow_fresh=True)
        assert backend.provider_session_id == 'old-observed-session'
        assert backend.client is None
        monkeypatch.setattr(anthropic, 'ClaudeSDKClient', factory)
        report = await backend.reconnect()
        assert report['resume_requested'] is True
        assert clients[-1].options.resume == 'old-observed-session'
        assert not any(client.prompts for client in clients)
        await backend.disconnect()
    asyncio.run(scenario())
