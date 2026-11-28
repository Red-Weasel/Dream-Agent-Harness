"""Session cards use owned BotHost engines, never text-only advisor completion."""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream.bots.engines import Engines
from dream.core.backends.base import Event
from dream.core.session_agents import SessionAgentHost


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


class EngineFixture:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.session_id = 'agent-session-' + kwargs['bot'].home.name
        self.model = kwargs['model']
        self.prompts = []
        self.outputs = asyncio.Queue()
        self.closed = False
        self.started = False

    async def start(self):
        self.started = True

    async def ask(self, prompt):
        self.prompts.append(prompt)
        while True:
            item = await self.outputs.get()
            if item is None:
                return
            yield item

    async def stop(self, consolidate=False):
        self.closed = True

    def finish(self, text='Finished'):
        self.outputs.put_nowait(Event('assistant_done', text))
        self.outputs.put_nowait(None)


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    async def refresh(self, **kwargs):
        pass
    monkeypatch.setattr(Engines, 'refresh', refresh)
    monkeypatch.setattr(Engines, 'ready', lambda *a: (True, ''))
    monkeypatch.setattr(Engines, 'models', lambda *a: {
        'claude': {'model': 'claude-opus-5-5'}, 'codex': {'model': 'gpt-6.1-sol'},
        'local': {'model': 'local-fixture'}})
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / ".git").mkdir()
    (workspace / 'AGENTS.md').write_text('Keep project instructions intact.')
    parent = SimpleNamespace(session_id='parent-one', workspace=workspace,
        provider=SimpleNamespace(key='machx'), model='local-fixture',
        backend=SimpleNamespace(messages=[{'role': 'system', 'content': 'PRIVATE SYSTEM'},
            {'role': 'user', 'content': 'Build a project'}, {'role': 'assistant', 'content': 'Visible context',
                                                        'reasoning_content': 'HIDDEN REASONING'}]),
        _session_mcp_configs=(), _tool_context=None)
    engines, events = [], []
    def factory(**kwargs):
        engine = EngineFixture(**kwargs)
        engines.append(engine)
        return engine
    state = SimpleNamespace(parent=parent, mode='auto', engines=engines, events=events, workspace=workspace)
    state.host = SessionAgentHost(lambda: state.parent, lambda: state.mode, events.append,
                                 root=tmp_path / 'private-agents', engine_factory=factory)
    yield state
    await asyncio.wait_for(state.host.close(), 3)


def start_payload(run='a' * 32, **overrides):
    return {'action': 'session_agent_start', 'run_id': run, 'session_id': 'parent-one',
            'provider': 'anthropic', 'name': 'Builder', 'instructions': 'Implement and verify the task.',
            'prompt': 'Write a file in the project.', **overrides}


async def test_real_host_owns_engine_workspace_context_and_followup(setup):
    row = await setup.host.control(start_payload())
    assert row['state'] == 'queued' and row['model'] == 'claude-opus-5-5'
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    assert engine.kwargs['workspace'] == setup.workspace
    assert engine.kwargs['bot'].work() == setup.workspace
    assert engine.kwargs['bot'].home != setup.workspace
    assert 'Keep project instructions intact.' in engine.kwargs['bot'].prompt_tier()
    assert 'Build a project' in engine.prompts[0]
    assert 'PRIVATE SYSTEM' not in engine.prompts[0] and 'HIDDEN REASONING' not in engine.prompts[0]
    assert setup.parent.model == 'local-fixture'
    assert engine._bot_limits == {'context_window': None, 'max_output_tokens': None}
    # Exercise the actual host authorization boundary before doing the fixture's write.
    assert await engine.kwargs['can_use_tool']('write_file', {'path': 'result.txt'})
    (engine.kwargs['workspace'] / 'result.txt').write_text('fixture result')
    engine.finish('Verified result.txt')
    await eventually(lambda: any(e.data.get('state') == 'completed' for e in setup.events))
    rows = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs']
    assert rows[0]['result'] == 'Verified result.txt' and rows[0]['agent_session_id'] == engine.session_id
    request = {'action': 'session_agent_message', 'session_id': 'parent-one', 'run_id': row['run_id'],
               'message_id': 'b' * 32, 'prompt': 'Read it back'}
    await setup.host.control(request)
    await eventually(lambda: len(engine.prompts) == 2)
    await setup.host.control(request)
    assert len(engine.prompts) == 2 and len(setup.engines) == 1
    assert not (setup.workspace / 'DREAM.md').exists()  # project capture never bootstraps.
    engine.finish()


async def test_duplicate_start_and_wrong_parent_stop_do_not_replay_or_cancel(setup):
    request = start_payload()
    await setup.host.control(request)
    await setup.host.control(request)
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    assert len(setup.engines) == 1 and len(setup.engines[0].prompts) == 1
    with pytest.raises(ValueError, match='another parent'):
        await setup.host.control({'action': 'session_agent_stop', 'session_id': 'wrong', 'run_id': 'a' * 32})
    assert not setup.engines[0].closed
    with pytest.raises(ValueError, match='different request'):
        await setup.host.control(start_payload(prompt='Changed request'))


async def test_permission_answer_is_bound_to_exact_agent_and_stop_closes_its_engine(setup):
    await setup.host.control(start_payload(permission='ask'))
    await setup.host.control(start_payload('b' * 32, name='Other', permission='ask'))
    await eventually(lambda: len(setup.engines) == 2 and all(e.prompts for e in setup.engines))
    engine = setup.engines[0]
    decision = asyncio.create_task(engine.kwargs['can_use_tool']('write_file', {'path': 'approved.txt'}))
    await eventually(lambda: any(e.data.get('state') == 'waiting_for_approval' for e in setup.events))
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    approval = next(frame for frame in row['events'] if frame.get('t') == 'approval')
    with pytest.raises(ValueError, match='no longer pending'):
        await setup.host.control({'action': 'session_agent_answer', 'run_id': 'b' * 32,
            'session_id': 'parent-one', 'event_id': approval['id'], 'value': 'allow'})
    assert not decision.done()
    await setup.host.control({'action': 'session_agent_answer', 'run_id': 'a' * 32,
        'session_id': 'parent-one', 'event_id': approval['id'], 'value': 'allow'})
    assert await decision
    stopped = await setup.host.control({'action': 'session_agent_stop', 'run_id': 'a' * 32, 'session_id': 'parent-one'})
    assert stopped['state'] == 'stopped' and engine.closed
    assert not setup.engines[1].closed


async def test_parent_change_revokes_tools_and_stops_owned_jobs(setup):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    setup.parent = SimpleNamespace(**{**vars(setup.parent), 'session_id': 'parent-two'})
    assert not await engine.kwargs['can_use_tool']('write_file', {'path': 'after-switch'})
    await eventually(lambda: engine.closed)
    assert (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-two'})) == {'runs': []}


async def test_private_metadata_denied_and_owner_mode_cannot_be_broadened(setup):
    setup.mode = 'plan'
    with pytest.raises(ValueError, match='cannot exceed'):
        await setup.host.control(start_payload(permission='auto'))
    setup.mode = 'auto'
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    assert not await engine.kwargs['can_use_tool']('read_file', {'path': str(engine.kwargs['bot'].home / 'BOT.md')})
    assert not await engine.kwargs['can_use_tool']('write_file', {'path': str(engine.kwargs['bot'].home / 'MEMORY.md')})
    setup.mode = 'plan'
    assert engine.kwargs['mode_getter']() == 'plan'
    assert not await engine.kwargs['can_use_tool']('write_file', {'path': 'later.txt'})


async def test_reopening_restores_records_without_generation(setup):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    await setup.host.close()
    calls = []
    other = SessionAgentHost(lambda: setup.parent, lambda: setup.mode, lambda e: None,
        root=setup.host.root, engine_factory=lambda **kwargs: calls.append(kwargs))
    try:
        rows = (await other.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs']
        assert rows and rows[0]['state'] in {'interrupted', 'stopped'}
        assert not calls
    finally:
        await other.close()


@pytest.mark.parametrize('attack', ['symlink', 'public', 'hardlink-record'])
async def test_unsafe_storage_refused_before_engine_start(setup, tmp_path, attack):
    root = setup.host.root
    if attack == 'symlink':
        root.symlink_to(setup.workspace, target_is_directory=True)
    elif attack == 'public':
        root.mkdir(mode=0o755)
    else:
        await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'})
        scope = next(iter(setup.host._scopes))
        target = root / scope / 'runs.json'
        target.write_text('[]')
        target.chmod(0o600)
        os.link(target, tmp_path / 'extra-link')
    with pytest.raises((ValueError, OSError)):
        await setup.host.control(start_payload())
    assert not setup.engines


async def test_pending_approval_cannot_outlive_owner_permission_downgrade(setup):
    await setup.host.control(start_payload(permission='ask'))
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    decision = asyncio.create_task(setup.engines[0].kwargs['can_use_tool']('write_file', {'path': 'blocked.txt'}))
    await eventually(lambda: any(e.data.get('state') == 'waiting_for_approval' for e in setup.events))
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    approval = next(f for f in row['events'] if f.get('t') == 'approval')
    setup.mode = 'plan'
    await setup.host.control({'action': 'session_agent_answer', 'session_id': 'parent-one',
        'run_id': 'a' * 32, 'event_id': approval['id'], 'value': 'allow'})
    assert await decision is False
    assert not (setup.workspace / 'blocked.txt').exists()


async def test_rejected_followup_is_not_claimed_and_can_be_retried(setup, monkeypatch):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    host = next(iter(setup.host._scopes.values()))
    original = host.send
    calls = []
    async def rejected(*args, **kwargs):
        calls.append(args)
        raise ValueError('Fixture account signed out before admission')
    monkeypatch.setattr(host, 'send', rejected)
    retry = {'action': 'session_agent_message', 'session_id': 'parent-one', 'run_id': 'a' * 32,
             'message_id': 'c' * 32, 'prompt': 'Second task'}
    with pytest.raises(ValueError, match='before admission'):
        await setup.host.control(retry)
    assert 'c' * 32 not in setup.host._rows['a' * 32]['_messages']
    assert len(setup.engines[0].prompts) == 1
    monkeypatch.setattr(host, 'send', original)
    await setup.host.control(retry)
    await setup.host.control(retry)
    setup.engines[0].finish('First done')
    await eventually(lambda: len(setup.engines[0].prompts) == 2)
    assert setup.engines[0].prompts[1:] == ['Second task'] and len(calls) == 1
    setup.engines[0].finish()


async def test_maximum_prompt_is_preserved_without_excerpt_overflow(setup):
    from dream.bots.host import MESSAGE_MAX
    prompt = 'x' * MESSAGE_MAX
    await setup.host.control(start_payload(prompt=prompt))
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    assert setup.engines[0].prompts == [prompt]
    setup.engines[0].finish()


async def test_real_engine_executes_file_tool_and_captures_receipt(setup, monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from dream.core.engine import Engine
    from dream.core.backends.transports.base import Transport

    class Reply:
        status_code, headers = 200, {}
        def __init__(self, turn):
            self.turn = turn
        async def aiter_lines(self):
            if self.turn == 1:
                delta = {'tool_calls': [{'index': 0, 'id': 'write-one', 'type': 'function',
                    'function': {'name': 'write_file', 'arguments': json.dumps({
                        'path': 'actual-tool.txt', 'content': 'Written by the actual Engine tool'})}}]}
                reason = 'tool_calls'
            else:
                delta, reason = {'content': 'Verified actual-tool.txt'}, 'stop'
            yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta}]})
            yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': reason}],
                'usage': {'prompt_tokens': 40, 'completion_tokens': 10}})
            yield 'data: [DONE]'
        async def aclose(self):
            pass
    class Scripted(Transport):
        api = 'test-session-agent'
        def __init__(self):
            import httpx
            self.requests = []
            self.timeout = httpx.Timeout(30)
        @asynccontextmanager
        async def stream(self, payload):
            self.requests.append(json.loads(json.dumps(payload)))
            yield Reply(len(self.requests))
    transport = Scripted()
    real = []
    def factory(**kwargs):
        engine = Engine(**kwargs)
        engine._bot_transport = lambda: transport
        real.append(engine)
        return engine
    setup.host.engine_factory = factory
    await setup.host.control(start_payload(provider='codex', model='gpt-6.1-sol'))
    await eventually(lambda: (setup.workspace / 'actual-tool.txt').exists())
    await eventually(lambda: any(e.data.get('state') == 'completed' for e in setup.events))
    assert (setup.workspace / 'actual-tool.txt').read_text() == 'Written by the actual Engine tool'
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    assert row['tool_count'] == 1 and row['result'] == 'Verified actual-tool.txt'
    assert row['agent_session_id'] == real[0].session_id != setup.parent.session_id
    host = next(iter(setup.host._scopes.values()))
    messages = list(host._log[setup.host._rows['a' * 32]['_bot_id']].values())
    receipts = [receipt for msg in messages for receipt in msg.get('action_receipts', [])]
    assert receipts and receipts[0]['tool'] == 'write_file'
    assert len(transport.requests) == 2
    assert 'tool' in [m['role'] for m in transport.requests[1]['messages']]
    assert Path(real[0].store.db_path).is_relative_to(setup.host.root)
    assert real[0].profile.output_tokens > 4096
    assert real[0].profile.max_run_seconds is None and real[0].profile.idle_timeout_s is None

    assert setup.parent.model == 'local-fixture'


async def test_failed_turn_review_can_dismiss_without_replay_then_accept_followup(setup):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    engine.outputs.put_nowait(Event('error', 'Fixture provider rejected this turn'))
    engine.outputs.put_nowait(None)
    host = next(iter(setup.host._scopes.values()))
    bot_id = setup.host._rows['a' * 32]['_bot_id']
    await eventually(lambda: not host.procs[bot_id].turn_active)
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    recovery = next(frame for frame in row['events'] if frame.get('t') == 'recovery')
    request = {'action': 'session_agent_answer', 'run_id': row['run_id'], 'session_id': 'parent-one',
               'event_id': recovery['id'], 'value': 'review'}
    result = await setup.host.control(request)
    review = result['review']
    with pytest.raises(ValueError):
        await setup.host.control({**request, 'value': 'dismiss', 'review': {
            'expected_revision': review['revision'] - 1, 'owner_note': 'Reviewed.', 'acknowledge_unfinished': True}})
    await setup.host.control({**request, 'value': 'dismiss', 'review': {
        'expected_revision': review['revision'], 'owner_note': 'Reviewed; leave unfinished.',
        'acknowledge_unfinished': True}})
    assert not host._recovery_pending(bot_id)
    assert len(engine.prompts) == 1
    await setup.host.control({'action': 'session_agent_message', 'run_id': row['run_id'],
        'session_id': 'parent-one', 'message_id': 'e' * 32, 'prompt': 'New owner task'})
    await eventually(lambda: len(setup.engines) == 2 and setup.engines[-1].prompts)
    assert engine.closed and len(engine.prompts) == 1
    assert setup.engines[-1].prompts == ['New owner task']
    setup.engines[-1].finish()


async def test_captured_apps_and_skills_keep_scope_and_honor_revocation(setup, monkeypatch, tmp_path):
    from dream import extensions
    from dream.skills import loader
    from dream.tools.context import ToolContext, bind_context
    from dream.tools.installed_skill_tools import installed
    from dream.bots.engine import bot_skills, selected_mcp_configs, mcp_tool_allowed
    skill_root = tmp_path / 'skill'
    skill_root.mkdir()
    (skill_root / 'SKILL.md').write_text('---\nname: project-guide\ndescription: Project workflow\n---\nUseful guidance')
    skills, _ = loader.discover([skill_root])
    assert skills
    context = ToolContext(None, None, None, setup.parent.session_id, workspace=setup.workspace)
    context.skill_selection = SimpleNamespace(eligible=lambda inventory: skills)
    setup.parent._tool_context = context
    setup.parent._session_mcp_configs = ({'name': 'rea', 'command': 'fixture-rea', 'args': ['mcp']},)
    monkeypatch.setattr('dream.tools.installed_skill_tools.inventory', lambda refresh=False: skills)
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    mode = setup.engines[0].kwargs['bot']
    host = next(iter(setup.host._scopes.values()))
    record = host._bot(mode.home.name)
    assert selected_mcp_configs(record, mode)[0] == list(setup.parent._session_mcp_configs)
    assert mcp_tool_allowed(mode, 'rea__inspect')
    assert not mcp_tool_allowed(mode, 'unselected__inspect')
    captured, _ = bot_skills(mode)
    active = ToolContext(None, None, None, 'agent-session', workspace=setup.workspace, bot=mode, bot_skills=captured)
    with bind_context(active):
        assert [skill.name for skill in installed()] == ['project-guide']
        monkeypatch.setattr(loader, 'enabled', lambda skill: False)
        assert installed() == []
    extensions.set_enabled('mcp:rea', False)
    assert not mcp_tool_allowed(mode, 'rea__inspect')
    assert mode.captured_mcp_configs[0]['command'] == 'fixture-rea'
    setup.engines[0].finish()


async def test_recovery_resume_is_explicit_and_preserves_new_owner_instructions(setup):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    engine.outputs.put_nowait(Event('error', 'Fixture stopped before any tool'))
    engine.outputs.put_nowait(None)
    host = next(iter(setup.host._scopes.values()))
    bot_id = setup.host._rows['a' * 32]['_bot_id']
    await eventually(lambda: not host.procs[bot_id].turn_active)
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    recovery = next(frame for frame in row['events'] if frame.get('t') == 'recovery')
    request = {'action': 'session_agent_answer', 'run_id': row['run_id'], 'session_id': 'parent-one',
               'event_id': recovery['id'], 'value': 'review'}
    review = (await setup.host.control(request))['review']
    assert len(engine.prompts) == 1
    await setup.host.control({**request, 'value': 'resume', 'review': {
        'expected_revision': review['revision'], 'owner_note': 'Continue by verifying files first.',
        'reconciled_actions': {}, 'acknowledge_legacy': False}})
    await eventually(lambda: len(setup.engines) == 2 and setup.engines[-1].prompts)
    assert 'Continue by verifying files first.' in setup.engines[-1].prompts[0]
    assert engine.closed and len(engine.prompts) == 1
    assert setup.engines[-1].kwargs['bot'].home == engine.kwargs['bot'].home
    setup.engines[-1].finish()


async def test_failed_claim_does_not_start_or_consume_retry_identifier(setup, monkeypatch):
    original = setup.host._save
    def fail(scope):
        raise OSError('fixture disk unavailable')
    monkeypatch.setattr(setup.host, '_save', fail)
    with pytest.raises(OSError, match='disk unavailable'):
        await setup.host.control(start_payload())
    assert setup.host._rows == {} and setup.host._bindings == {} and not setup.engines
    monkeypatch.setattr(setup.host, '_save', original)
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    request = {'action': 'session_agent_message', 'session_id': 'parent-one', 'run_id': 'a' * 32,
               'message_id': 'f' * 32, 'prompt': 'Retry after storage recovers'}
    monkeypatch.setattr(setup.host, '_save', fail)
    with pytest.raises(OSError, match='disk unavailable'):
        await setup.host.control(request)
    assert 'f' * 32 not in setup.host._rows['a' * 32]['_messages']
    monkeypatch.setattr(setup.host, '_save', original)
    await setup.host.control(request)
    setup.engines[0].finish()
    await eventually(lambda: len(setup.engines[0].prompts) == 2)
    assert setup.engines[0].prompts[-1] == request['prompt']
    setup.engines[0].finish()


async def test_recovery_review_does_not_truncate_reconciliation_identifiers(setup):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    host = next(iter(setup.host._scopes.values()))
    bot_id = setup.host._rows['a' * 32]['_bot_id']
    setup.engines[0].finish()
    await eventually(lambda: not host.procs[bot_id].turn_active)
    receipts = [{'action_id': f'{index:032x}', 'tool': 'write_file', 'arguments_sha256': 'a' * 64,
                 'disposition': 'interrupted'} for index in range(151)]
    failed = host._log_new(bot_id, {'t': 'msg', 'who': 'you', 'text': 'Interrupted fixture',
        'delivery': 'failed', 'conversation': 'dm:' + bot_id, 'receipt_version': 1,
        'action_receipts': receipts})
    review = (await setup.host.control({'action': 'session_agent_answer', 'session_id': 'parent-one',
        'run_id': 'a' * 32, 'event_id': 'review:' + failed['id'], 'value': 'review'}))['review']
    assert len(review['actions']) == 151
    assert review['unresolved_actions'] == [item['action_id'] for item in receipts]


@pytest.mark.parametrize('overrides', [ {'permission': []}, {'run_id': '../escape'},
    {'instructions': None}, {'provider': ['anthropic']}, {'effort': ['high']},
    {'unknown': 'field'} ])
async def test_malformed_launch_never_creates_an_engine(setup, overrides):
    with pytest.raises(ValueError):
        await setup.host.control(start_payload(**overrides))
    assert setup.host._rows == {} and setup.engines == []


async def test_followup_readiness_failure_is_not_relabelled_completed(setup, monkeypatch):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    setup.engines[0].finish()
    await eventually(lambda: any(e.data.get('state') == 'completed' for e in setup.events))
    monkeypatch.setattr(Engines, 'ready', lambda *a: (False, 'Fixture sign-in expired'))
    with pytest.raises(ValueError, match='sign-in expired'):
        await setup.host.control({'action': 'session_agent_message', 'session_id': 'parent-one',
            'run_id': 'a' * 32, 'message_id': 'd' * 32, 'prompt': 'Continue task'})
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    assert row['state'] == 'failed' and 'sign-in expired' in row['error']
    assert len(setup.engines[0].prompts) == 1


async def test_harness_workspace_keeps_global_private_state_out_of_agent_tools(setup, monkeypatch):
    from dream import config
    from dream.bots import paths
    roots = {'MEMORY_DIR': 'memory', 'DATA_DIR': 'data', 'LOG_DIR': 'var/logs'}
    private = []
    for attr, relative in roots.items():
        folder = setup.workspace / relative
        folder.mkdir(parents=True)
        (folder / 'private.txt').write_text('PRIVATE FIXTURE')
        monkeypatch.setattr(config, attr, folder)
        private.append(folder / 'private.txt')
    permanent = setup.workspace / 'permanent-bots'
    permanent.mkdir()
    (permanent / 'private.txt').write_text('PRIVATE BOT FIXTURE')
    monkeypatch.setattr(paths, 'root', lambda: permanent)
    private.append(permanent / 'private.txt')
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    authorize = setup.engines[0].kwargs['can_use_tool']
    for path in private:
        assert not await authorize('read_file', {'path': str(path)})
        assert not await authorize('write_file', {'path': str(path), 'content': 'bad'})
    assert await authorize('write_file', {'path': 'dream/memory/module.py', 'content': 'source'})
    setup.engines[0].finish()


async def test_host_created_agent_memory_boundary_keeps_scoped_access(setup):
    from dream import config
    from dream.bots.store import BotStore
    from dream.core.engine import Engine
    from dream.tools.bot_tools import bot_memory_save
    from dream.tools.context import ToolContext
    from dream.tools.native import read_file

    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    created = setup.engines[0]
    mode = created.kwargs['bot']  # Produced by SessionAgentHost._bot_mode.
    authorize = created.kwargs['can_use_tool']
    assert mode.workspace_override == setup.workspace and mode.session_valid()
    assert {'memory_list', 'memory_read'} <= mode.excluded_tools()
    for name, args in (('memory_list', {'all_projects': True}),
                       ('memory_read', {'name': 'fixture', 'all_projects': True})):
        for spelling in (name, config.tool_id(name)):
            assert not await authorize(spelling, args)
    assert not await authorize('read_file', {'path': str(config.MEMORY_DIR / 'fixture.md')})

    # Exercise actual handlers using the host-created identity, without starting
    # an Engine backend, provider, computer or model.
    engine = Engine(provider='codex', model='fixture', workspace=mode.work(), bot=mode,
                    mode_getter=created.kwargs['mode_getter'])
    engine._tool_context = ToolContext(None, None, None, 'fixture', workspace=mode.work(), bot=mode)
    evidence = setup.workspace / 'reference.md'
    evidence.write_text('Owner-supplied project reference')
    assert await authorize('read_file', {'path': str(evidence)})
    result = await engine._wrap_tool(read_file).handler({'path': str(evidence)})
    assert not result.get('is_error')
    assert 'Owner-supplied project reference' in str(result)

    assert await authorize('bot_memory_save', {'text': 'Private project-agent note'})
    result = await engine._wrap_tool(bot_memory_save).handler({'text': 'Private project-agent note'})
    assert not result.get('is_error')
    store = BotStore(mode.root)
    assert store.read(store.get(mode.home.name), 'memory') == '- Private project-agent note\n'
    assert 'Private project-agent note' in mode.prompt_tier()
    # The private tree stays inaccessible to generic readers; the scoped memory
    # tool and prompt above are the intended access path for these agents.
    assert not await authorize('read_file', {'path': str(mode.home / 'MEMORY.md')})
    created.finish()


async def test_uncertain_followup_admission_never_replays_same_identifier(setup, monkeypatch):
    from dream.bots.host import PersistenceUncertain
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    host = next(iter(setup.host._scopes.values()))
    calls = []
    original_send, original_write = host.send, host._write_log
    def uncertain_write(bot_id, row, **kwargs):
        original_write(bot_id, row, **kwargs)
        if row.get('who') == 'you' and row.get('text') == 'Possibly admitted task':
            raise PersistenceUncertain('Fixture commit outcome uncertain')
    async def uncertain(*args, **kwargs):
        calls.append(args)
        return await original_send(*args, **kwargs)
    monkeypatch.setattr(host, '_write_log', uncertain_write)
    monkeypatch.setattr(host, 'send', uncertain)
    request = {'action': 'session_agent_message', 'session_id': 'parent-one',
        'run_id': 'a' * 32, 'message_id': 'e' * 32, 'prompt': 'Possibly admitted task'}
    with pytest.raises(PersistenceUncertain):
        await setup.host.control(request)
    assert setup.host._rows['a' * 32]['_messages']['e' * 32]
    row = await setup.host.control(request)
    assert row['state'] == 'interrupted'
    assert len(calls) == 1 and len(setup.engines[0].prompts) == 1
    bot_id = setup.host._rows['a' * 32]['_bot_id']
    assert len(host._held[bot_id]) == 1 and host.procs[bot_id].queue == []
    def failed_cancellation(bot_id, frame, **kwargs):
        if not frame:
            raise OSError('Fixture cancellation storage unavailable')
        return original_write(bot_id, frame, **kwargs)
    monkeypatch.setattr(host, '_write_log', failed_cancellation)
    stop = {'action': 'session_agent_stop', 'session_id': 'parent-one', 'run_id': 'a' * 32}
    with pytest.raises(OSError, match='cancellation storage unavailable'):
        await setup.host.control(stop)
    assert setup.host._rows['a' * 32]['state'] == 'interrupted'
    assert len(host._held[bot_id]) == 1 and len(setup.engines[0].prompts) == 1
    monkeypatch.setattr(host, '_write_log', original_write)
    stopped = await setup.host.control(stop)
    assert stopped['state'] == 'stopped' and host._held[bot_id] == []
    assert not any(frame.get('queued') for frame in host._log[bot_id].values())
    assert any(frame.get('text') == request['prompt'] and frame.get('delivery') == 'cancelled'
               for frame in host.messages(bot_id))
    assert len(setup.engines[0].prompts) == 1
    assert (await setup.host.control(request))['state'] == 'stopped'
    assert len(calls) == 1
    monkeypatch.setattr(host, 'send', original_send)
    await setup.host.control({**request, 'message_id': 'f' * 32, 'prompt': 'New task after explicit Stop'})
    await eventually(lambda: len(setup.engines) == 2 and setup.engines[-1].prompts)
    assert setup.engines[-1].prompts == ['New task after explicit Stop']
    setup.engines[-1].finish()
