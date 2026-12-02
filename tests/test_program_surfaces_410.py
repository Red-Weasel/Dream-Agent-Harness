"""Real startup/dispatch qualification with private state and fake provider I/O.

The matrix exercises shared backend admission, not vendor wire conversion or
live model behavior. The program runner is scripted here; the real contained
worker is covered by test_program_engine_410 and benchmark_tool_program.py.
"""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict
import io
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from dream.bots.engines import Engines
from dream.bots.host import BotHost
from dream.bots.process import BotRuntime
from dream.bots.server import BotsServer
from dream.bots.store import BotStore
from dream.core import profiles
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports.base import Transport
from dream.core.engine import Engine
from dream.core.execution import SandboxCapability
from dream.core.providers import get_provider
from dream.mission_worker import Control, MissionEngine, Protocol
from dream.tools.context import bind_context
from dream.tools.program_tools import program_execute


PROVIDERS = [('anthropic', 'claude-opus-5-5'), ('codex', 'gpt-6.1-sol'),
             ('gemini', 'gemini-3.1-pro-preview'), ('grok', 'grok-4.20-beta'),
             ('machx', 'fixture-local')]
SECRET = 'RAW-INTERMEDIATE-MUST-NOT-REACH-MODEL'
REQUEST = {'code': 'scripted isolated runner', 'tools': ['read_file'], 'max_calls': 1}


class Reply:
    status_code, headers = 200, {}

    def __init__(self, first):
        self.first = first

    async def aiter_lines(self):
        delta = ({'tool_calls': [{'index': 0, 'id': 'program-call', 'type': 'function',
                 'function': {'name': 'program_execute', 'arguments': json.dumps(REQUEST)}}]}
                 if self.first else {'content': 'Selected evidence verified.'})
        yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta}]})
        yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {},
            'finish_reason': 'tool_calls' if self.first else 'stop'}],
            'usage': {'prompt_tokens': 20, 'completion_tokens': 5}})
        yield 'data: [DONE]'

    async def aclose(self):
        pass


class ProgramTransport(Transport):
    api = 'test-program-surface'

    def __init__(self):
        self.requests = []
        self.timeout = httpx.Timeout(30)

    @asynccontextmanager
    async def stream(self, payload):
        self.requests.append(deepcopy(payload))
        assert len(self.requests) <= 2, 'Unexpected retry or extra generation'
        yield Reply(len(self.requests) == 1)


@pytest.fixture
def isolated_startup(monkeypatch, tmp_path):
    from dream import config, hooks, mcp_client, plugins
    from dream.core import engine as engine_module, policy, subagents
    from dream.media import blender_live
    from dream.memory.embeddings import Embedder, Reranker
    from dream.memory.store import MemoryStore
    from dream.memory.tasks import TaskStore
    from dream.memory.working import WorkingMemory
    from dream.tools import context, installed_skill_tools, registry

    def forbidden(*args, **kwargs):
        raise AssertionError('External I/O, plugin import or model load in model-free qualification')

    async def available(scope):
        return SandboxCapability(True, 'Synthetic capability; no shell dispatched', scope, '/usr/bin/bwrap')

    async def empty_async(*args, **kwargs):
        return None

    async def hooks_empty(*args, **kwargs):
        return SimpleNamespace(allowed=True, outcomes=[])

    # Bots conservatively asks for an unclassified wrapper. Supply a synthetic
    # owner's response at the UI seam, retaining the actual authorization path.
    async def owner_approval(self, bot_id, name, args, reason='', choices=None):
        assert name == 'program_execute', (name, reason)
        return 'y'

    def private_memory(engine, *args):
        root = tmp_path / 'chat-state'
        root.mkdir(exist_ok=True)
        engine.store = MemoryStore(root / 'memory.db')
        engine.store.project = engine.project
        engine.store.start_session(engine.session_id)
        engine.tasks = TaskStore(engine.store)
        engine.working = WorkingMemory(engine.store, engine.session_id, log_dir=root / 'sessions')

    for env, _ in profiles.PROFILE_ENVS.values():
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(profiles, 'read_settings', lambda: {})
    monkeypatch.setattr(config, 'SEMANTIC_MEMORY', False)
    monkeypatch.setattr(config, 'ensure_dirs', lambda: None)
    monkeypatch.setattr(config, 'CUSTOM_TOOLS_DIR', tmp_path / 'empty-custom')
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', tmp_path / 'empty-mcp.json')
    monkeypatch.setattr(plugins, 'load', lambda: ([], []))
    monkeypatch.setattr(plugins, 'mcp_servers', lambda: [])
    monkeypatch.setattr(plugins, 'tool_dirs', lambda: [])
    monkeypatch.setattr(plugins, 'loaded', lambda: [])
    monkeypatch.setattr(policy, '_CUSTOM_NAMES', set(policy._CUSTOM_NAMES))
    monkeypatch.setattr(registry, '_SOURCE', dict(registry._SOURCE))
    monkeypatch.setattr(context, '_CTX', None)
    monkeypatch.setattr(registry, '_load_custom_tools', lambda: ([], []))
    monkeypatch.setattr(installed_skill_tools, 'inventory', lambda: [])
    monkeypatch.setattr(subagents, 'local_subagents', lambda: {})
    monkeypatch.setattr(blender_live, 'managed_servers', lambda *_: ([], []))
    monkeypatch.setattr(mcp_client, 'load_config', lambda *_: ([], []))
    monkeypatch.setattr(hooks, 'run_hooks', hooks_empty)
    monkeypatch.setattr(BotHost, 'request_permission', owner_approval)
    monkeypatch.setattr(engine_module, 'get_browser', lambda: None)
    monkeypatch.setattr(Engine, '_open_memory', private_memory)
    monkeypatch.setattr(Engine, '_system_prompt', lambda _: 'Synthetic isolated surface')
    monkeypatch.setattr(Engine, '_local_helper_tool', empty_async)
    monkeypatch.setattr(Engine, '_attach_local_helpers', lambda *_: None)
    monkeypatch.setattr(Engine, '_register_persistent_mcp', empty_async)
    monkeypatch.setattr('dream.core.execution.probe_sandbox', available)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbidden)
    monkeypatch.setattr(Embedder, '_ensure', forbidden)
    monkeypatch.setattr(Reranker, '_ensure', forbidden)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    monkeypatch.setattr('dream.core.backends.direct.credentials_for', forbidden)

    # Only provider I/O is replaced. Keep startup and backend assembly intact.
    monkeypatch.setattr(Engine, '_bot_transport', lambda _: ProgramTransport())
    original_create = Engine._create_backend

    async def create(engine):
        backend = await original_create(engine)
        if isinstance(backend, OpenAICompatBackend) and backend._transport is None:
            backend._transport = ProgramTransport()
        return backend

    async def local_props(_):
        return 32768

    monkeypatch.setattr(Engine, '_create_backend', create)
    monkeypatch.setattr(OpenAICompatBackend, '_probe_n_ctx', local_props)
    return available


async def start_surface(surface, provider, model, tmp_path, available):
    if surface == 'chat':
        engine = Engine(provider=provider, model=model, shared_signin=True,
                        workspace=tmp_path, mode_getter=lambda: 'auto')
        await engine.start()
        return engine
    if surface.startswith('bot-'):
        key = {'anthropic': 'claude', 'machx': 'local'}.get(provider, provider)
        store = BotStore(tmp_path / 'bots')
        record = store.create('Fixture', '', key)
        record.permission = 'auto'
        store.save_settings(record)
        readiness = Engines(sign_in=lambda _: {'signed': True, 'account': 'fixture', 'reason': ''},
            serving=lambda: True, loaded=lambda: True, served=lambda: model)
        host = BotHost(store, BotsServer(state_provider=lambda: {}), engines=readiness,
            engine_defaults=lambda: {key: {'model': model}},
            apps=lambda: {'servers': [], 'plugins': [], 'skills': 0})
        proc = BotRuntime(record.id, key)
        host.procs[record.id] = proc
        entry = {'conversation': 'dm:' + record.id}
        if surface == 'bot-group':
            entry.update(group='fixture-group', conversation='group:fixture-group:' + record.id,
                         group_context={'id': 'fixture-group', 'instructions': 'Shared fixture'})
        elif surface == 'bot-routine':
            entry.update(routine='fixture-routine', origin='routine')
        await host._build_engine(proc, entry)
        assert proc.state == 'ready'
        # The matrix drives the provider loop directly after real startup. Give
        # its host the same active-turn receipt envelope used by _turn, so
        # concrete child handlers still persist their real action receipts.
        row = host._log_new(record.id, {**entry, 'who': 'you', 'text': 'Summarize the fixture',
            'origin': entry.get('origin', 'owner'), 'delivery': 'started',
            'receipt_version': 1, 'action_receipts': []})
        proc.current = host._queued_entry(row)
        proc.turn_active = True
        if surface == 'bot-group':
            assert proc.instance.bot.group_context == entry['group_context']
        return proc.instance
    profile = profiles.resolve_profile(get_provider(provider), 'balanced', model=model)
    manifest = {'execution_workspace': str(tmp_path), 'state_dir': str(tmp_path / 'mission-state'),
        'options': {'provider': provider, 'model': model, 'profile': 'balanced',
                    'runtime_profile': asdict(profile)},
        'plan': {'tasks': [{'allowed_paths': ['fixture.txt']}]}}
    control = Control(Protocol('fixture', io.StringIO()))
    control.mode = 'auto'
    engine = MissionEngine(manifest, control, probe=available)
    await engine.start()
    return engine


def script_runner(monkeypatch, calls, *, child_path='fixture.txt'):
    async def runner(code, dispatch, scope):
        calls.append(scope)
        child = await dispatch('read_file', {'path': child_path})
        if child.get('is_error') or child.get('isError'):
            return {'status': 'completed', 'output': ['child refused']}
        assert SECRET in json.dumps(child), child
        return {'status': 'completed', 'output': ['selected evidence']}
    monkeypatch.setattr('dream.core.tool_program_runner.run_program', runner)


def assert_reduced_result(engine):
    transport = engine.backend._transport
    assert len(transport.requests) == 2
    messages = transport.requests[-1]['messages']
    result = next(row for row in messages if row.get('tool_call_id') == 'program-call')
    receipt = json.loads(result['content'])
    assert receipt['status'] == 'completed', receipt
    assert receipt['output'] == ['selected evidence']
    assert len(receipt['calls']) == 1 and receipt['calls'][0]['status'] == 'succeeded'
    assert SECRET not in json.dumps(messages)
    ledger = Path(receipt['receipt']['path']) / 'ledger.jsonl'
    rows = [json.loads(row) for row in ledger.read_text().splitlines()]
    assert rows[-1]['event'] == 'program_ended'
    assert rows[-1]['state']['outcome'] == 'completed'
    assert SECRET not in ledger.read_text()


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
# Only the chat surface with Gemini is left out (that conversation is now the program's own turn); every other case and id is as before.
@pytest.mark.parametrize('surface,provider,model', [
    (surface, provider, model) for provider, model in PROVIDERS
    for surface in ['chat', 'bot-dm', 'bot-group', 'bot-routine', 'lucid-worker']
    if (surface, provider) != ('chat', 'gemini')])
async def test_real_startup_program_admission_and_child_dispatch(
        isolated_startup, monkeypatch, tmp_path, provider, model, surface):
    calls = []
    script_runner(monkeypatch, calls)
    engine = await start_surface(surface, provider, model, tmp_path, isolated_startup)
    try:
        (engine.workspace / 'fixture.txt').write_text(SECRET)
        assert 'program_execute' in engine._session_tools
        assert engine._tool_context.program_executor.__self__ is engine
        with bind_context(engine._tool_context):
            async with asyncio.timeout(10):
                events = [event async for event in engine.backend.ask('Summarize the fixture')]
        assert events and calls == [engine.execution_scope], engine.backend._transport.requests[-1]['messages']
        assert_reduced_result(engine)
    finally:
        await engine.stop(consolidate=False)


# DREAM-743: a test here started a bot in the browser-only "protected" computer mode and showed it could not enter a
# program. The owner removed that mode (DREAM-731); that no bot can be put in it is held by
# tests/test_bots_one_computer_731.py.


async def test_lucid_child_cannot_read_outside_workspace(isolated_startup, monkeypatch, tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    outside = tmp_path / 'private.txt'
    outside.write_text(SECRET)
    calls = []
    script_runner(monkeypatch, calls, child_path=str(outside))
    engine = await start_surface('lucid-worker', 'codex', 'gpt-6.1-sol', workspace, isolated_startup)
    try:
        with bind_context(engine._tool_context):
            text, failed = await engine.backend._exec_tool('program_execute', REQUEST)
        receipt = json.loads(text)
        assert failed and receipt['status'] == 'child_error'
        assert receipt['calls'][0]['status'] == 'tool_error'
        assert SECRET not in text and outside.read_text() == SECRET
    finally:
        await engine.stop(consolidate=False)


async def test_bot_owner_denial_never_enters_program(isolated_startup, monkeypatch, tmp_path):
    calls, approvals = [], []
    script_runner(monkeypatch, calls)

    async def refuse(self, bot_id, name, args, reason='', choices=None):
        approvals.append(name)
        return 'n'

    monkeypatch.setattr(BotHost, 'request_permission', refuse)
    engine = await start_surface('bot-dm', 'codex', 'gpt-6.1-sol', tmp_path, isolated_startup)
    try:
        with bind_context(engine._tool_context):
            text, failed = await engine.backend._exec_tool('program_execute', REQUEST)
        assert failed and text and approvals == ['program_execute']
        assert not calls
        assert not list(engine.working.log_path.parent.rglob('ledger.jsonl'))
    finally:
        await engine.stop(consolidate=False)


@pytest.mark.parametrize('provider,model', PROVIDERS)
async def test_prebuilt_agent_host_program_roundtrip(isolated_startup, monkeypatch, tmp_path, provider, model):
    """Template instructions enter the real session-agent/BotHost/Engine flow.

    HTTP route authentication and card rendering remain covered by the existing
    prebuilt-agent suite; this check starts at its session-agent control contract.
    """
    from dream.core.agent_templates import get_template
    from dream.core.session_agents import SessionAgentHost

    async def refresh(self, **kwargs):
        pass

    monkeypatch.setattr(Engines, 'refresh', refresh)
    monkeypatch.setattr(Engines, 'ready', lambda *args: (True, ''))
    monkeypatch.setattr(Engines, 'models', lambda *args: {
        {'anthropic': 'claude', 'machx': 'local'}.get(key, key): {'model': value}
        for key, value in PROVIDERS})
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / 'fixture.txt').write_text(SECRET)
    parent = SimpleNamespace(session_id='fixture-parent', workspace=workspace,
        provider=SimpleNamespace(key='machx'), model='fixture-local',
        backend=SimpleNamespace(messages=[]), _session_mcp_configs=(), _tool_context=None)
    engines, calls = [], []
    script_runner(monkeypatch, calls)

    def factory(**kwargs):
        engine = Engine(**kwargs)
        engines.append(engine)
        return engine

    host = SessionAgentHost(lambda: parent, lambda: 'auto', lambda event: None,
                            root=tmp_path / 'private-agents', engine_factory=factory)
    template = get_template('software-engineer')
    payload = {'action': 'session_agent_start', 'session_id': parent.session_id,
        'run_id': uuid4().hex, 'provider': provider, 'model': model, 'name': template['name'],
        'instructions': template['instructions'], 'prompt': 'Summarize the fixture'}
    try:
        await host.control(payload)
        async with asyncio.timeout(10):
            while True:
                rows = (await host.control({'action': 'session_agent_status',
                                           'session_id': parent.session_id}))['runs']
                row = rows[0]
                assert row['state'] not in {'failed', 'unknown', 'interrupted'}, row
                if row['state'] == 'completed':
                    break
                await asyncio.sleep(.01)
        assert len(engines) == 1 and calls == [engines[0].execution_scope]
        assert row['agent_session_id'] == engines[0].session_id != parent.session_id
        assert row['result'] == 'Selected evidence verified.'
        assert_reduced_result(engines[0])
        # Repeated start is an idempotent status read, never another program.
        await host.control(payload)
        assert len(engines) == len(calls) == 1
    finally:
        await host.close()
