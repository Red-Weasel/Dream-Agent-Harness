"""CLM launch choices stay per conversation and never enable local bots.

All providers, network transport and settings are fixtures; no model is loaded.
"""
from types import SimpleNamespace
import copy

import pytest

from dream.core import settings, subagents
from dream.core.engine import Engine
from dream.tools.context import ToolContext, bind_context
from test_cache_friendly_head import FakeEngine, Meter, backend as make_backend, tool, turn


@pytest.fixture(autouse=True)
def isolated_local_settings(monkeypatch):
    from dream.local import settings as local_settings
    monkeypatch.setattr(local_settings, 'read_session_options', lambda _: {})
    monkeypatch.setattr(local_settings, 'read_session_capabilities', lambda _: {})
    monkeypatch.setattr(subagents, 'local_subagents', lambda: {})


async def built(tmp_path, monkeypatch, *, bot=False, override=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    mode = SimpleNamespace(home=tmp_path, asked_readers=lambda: frozenset()) if bot else None
    engine = Engine(provider='machx', model='fixture', workspace=tmp_path, bot=mode)
    engine.context_self_edit_override = override
    engine._built_tools = {'tools': []}
    monkeypatch.setattr(engine, '_system_prompt', lambda: 'Bot rules' if bot else 'Chat rules')
    monkeypatch.setattr(engine, '_bot_transport', lambda: None)
    return engine, await engine._create_backend()


@pytest.mark.asyncio
async def test_bot_with_saved_clm_on_never_creates_context_file(tmp_path, monkeypatch):
    engine, backend = await built(tmp_path, monkeypatch, bot=True)
    backend.apply_context_policy({'context_self_edit': True})
    context = ToolContext(None, None, None, engine.session_id, workspace=tmp_path, bot=engine.bot)
    with bind_context(context):
        assert backend._context_file_sync() == []
        backend._context_file_publish()
    assert not (tmp_path / '.dream' / 'context').exists()
    assert getattr(backend, 'context_file_owner', None) is None
    status = backend.context_file_status(engine.session_id)
    assert status['enabled'] is False and status['available'] is False
    assert status['source'] == 'bot_policy' and 'bot' in status['reason'].lower()
    assert status['supported'] is True
    assert 'path' not in status


@pytest.mark.asyncio
@pytest.mark.parametrize('chat_on', [False, True])
@pytest.mark.parametrize('bots_on', [False, True])
async def test_chat_and_bot_clm_choices_are_independent(tmp_path, monkeypatch, chat_on, bots_on):
    chat, chat_backend = await built(tmp_path / 'chat', monkeypatch, override=chat_on)
    bot, bot_backend = await built(tmp_path / 'bot', monkeypatch, bot=True, override=bots_on)
    for engine, backend in ((chat, chat_backend), (bot, bot_backend)):
        backend.apply_context_policy({'context_self_edit': not chat_on})
        with bind_context(ToolContext(None, None, None, engine.session_id,
                                      workspace=engine.workspace, bot=engine.bot)):
            backend._context_file_sync()
    assert chat_backend.context_file_status(chat.session_id)['enabled'] is chat_on
    status = bot_backend.context_file_status(bot.session_id)
    assert status['enabled'] is bots_on and status['source'] == 'bot_policy'
    assert status['available'] is bots_on
    assert (bot.workspace / '.dream' / 'context').exists() is bots_on
    assert (chat.workspace / '.dream' / 'context').exists() is chat_on
    assert getattr(bot_backend, 'context_file_owner', None) == (bot.session_id if bots_on else None)


@pytest.mark.asyncio
@pytest.mark.parametrize('bots_on', [False, True])
async def test_bot_connect_and_later_policy_refresh_preserve_guard_and_overflow(tmp_path, monkeypatch, bots_on):
    _, backend = await built(tmp_path, monkeypatch, bot=True, override=bots_on)
    saved = {'context_self_edit': True, 'context_overflow': 'handoff', 'context_trigger': 72,
             'context_warning': 4, 'subagent_overflow': 'compact'}
    monkeypatch.setattr(settings, 'context_policy', lambda: dict(saved))

    async def opened():
        pass

    async def probe():
        return 32768

    backend._transport = SimpleNamespace(open=opened,
        timeout=SimpleNamespace(connect=5.0, pool=5.0, write=120.0, read=None))
    monkeypatch.setattr(backend, '_probe_n_ctx', probe)
    monkeypatch.setattr(backend, '_lanes_notes', lambda: [])
    await backend.connect()
    for _ in range(2):
        backend.apply_context_policy()
        assert backend._context_policy == {**settings.CONTEXT_DEFAULTS, **saved, 'context_self_edit': bots_on}
        assert backend._context_overflow == 'handoff'
        assert backend._trigger_at(32768) == .72


@pytest.mark.asyncio
@pytest.mark.parametrize('saved,override,expected,source', [
    (True, False, False, 'session'), (False, True, True, 'session'),
    (False, None, False, 'settings'), (True, None, True, 'settings'),
])
async def test_local_launch_override_survives_settings_refresh(tmp_path, monkeypatch, saved, override, expected, source):
    engine, backend = await built(tmp_path, monkeypatch, override=override)
    monkeypatch.setattr(settings, 'context_policy', lambda: {'context_self_edit': saved})
    for _ in range(2):
        backend.apply_context_policy()
        assert backend._context_policy['context_self_edit'] is expected
        status = backend.context_file_status(engine.session_id)
        assert status['supported'] is True and status['enabled'] is expected
        assert status['source'] == source
    assert backend.context_file_owner == engine.session_id


@pytest.mark.asyncio
async def test_two_engine_launches_do_not_leak_clm_choice(tmp_path, monkeypatch):
    one, first = await built(tmp_path / 'one', monkeypatch, override=False)
    two, second = await built(tmp_path / 'two', monkeypatch, override=True)
    for backend in (first, second):
        backend.apply_context_policy({'context_self_edit': True})
    assert first.context_file_status(one.session_id)['enabled'] is False
    assert second.context_file_status(two.session_id)['enabled'] is True
    assert first.context_file_owner != second.context_file_owner


@pytest.mark.parametrize('value', [0, 1, 'on', 'false', {}, []])
def test_backend_override_rejects_non_booleans(value):
    backend = make_backend(FakeEngine())
    with pytest.raises(ValueError, match='context_self_edit_override'):
        backend.context_self_edit_override = value


@pytest.mark.asyncio
async def test_engine_override_rejects_non_boolean_before_build(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match='context_self_edit_override'):
        await built(tmp_path, monkeypatch, override='false')


def test_cloud_override_enables_dream_owned_context_without_creating_unbound_file():
    backend = make_backend(FakeEngine(), key='openai')
    backend.context_self_edit_override = True
    backend.apply_context_policy({'context_self_edit': True})
    status = backend.context_file_status('cloud-fixture')
    assert status['supported'] is True and status['enabled'] is True
    assert status['available'] is False and status['source'] == 'session'
    assert 'path' not in status


@pytest.mark.asyncio
async def test_disabled_bot_requests_match_clm_off_baseline(tmp_path):
    requests = []
    for saved in (False, True):
        engine = FakeEngine(lead=[{'text': 'Task complete'}])
        backend = make_backend(engine)
        backend.context_self_edit_allowed = False
        backend.context_self_edit_override = False
        backend.apply_context_policy({'context_self_edit': saved})
        context = ToolContext(None, None, None, 'bot-fixture', workspace=tmp_path, bot=True)
        with bind_context(context):
            await turn(backend)
        requests.append(engine.requests)
    assert requests[0] == requests[1]
    assert not (tmp_path / '.dream' / 'context').exists()


@pytest.mark.asyncio
async def test_bot_clm_guard_preserves_actual_long_turn_compaction(tmp_path, monkeypatch):
    from dream.core.backends import openai_compat
    monkeypatch.setattr(openai_compat, '_MAX_TOOL_ROUNDS', 1000)
    monkeypatch.setattr(openai_compat, '_COMPACT_AT', None)
    results = []
    for saved in (False, True):
        replies = [{'calls': [('read_file', {'path': f'f{i}.txt'})]} for i in range(40)]
        engine = FakeEngine(lead=[*replies, {'text': 'Task complete'}])
        backend = make_backend(engine, n_ctx=20000,
                               tools=[tool('read_file', lambda args: args['path'] + ' ' + 'y' * 2000)])
        backend.runtime_meter = Meter()
        backend.context_self_edit_allowed = False
        backend.context_self_edit_override = False
        backend.apply_context_policy({'context_self_edit': saved, 'context_overflow': 'compact'})
        with bind_context(ToolContext(None, None, None, 'bot-fixture', workspace=tmp_path, bot=True)):
            await turn(backend, 'Read all files')
        compactions = [data for kind, data in backend.runtime_meter.records if kind == 'compaction']
        assert compactions
        results.append((engine.requests, compactions))
    assert results[0] == results[1]
    assert not (tmp_path / '.dream' / 'context').exists()


def test_borrowed_bot_context_cannot_use_main_engine_owner_binding(tmp_path):
    backend = make_backend(FakeEngine())
    backend.context_file_owner = 'shared-fixture'
    backend.apply_context_policy({'context_self_edit': True})
    with bind_context(ToolContext(None, None, None, 'shared-fixture', workspace=tmp_path, bot=True)):
        assert backend._context_file_sync() == []
    assert not (tmp_path / '.dream' / 'context').exists()


def test_borrowed_bot_context_cannot_publish_existing_main_chat_mirror(tmp_path):
    backend = make_backend(FakeEngine())
    backend.context_file_owner = 'shared-fixture'
    backend.apply_context_policy({'context_self_edit': True})
    with bind_context(ToolContext(None, None, None, 'shared-fixture', workspace=tmp_path)):
        backend._context_file_sync()
    mirror = backend._context_file
    before = mirror.path.read_bytes()
    backend.messages.append({'role': 'assistant', 'content': 'Borrowed context must not reach main Chat file.'})
    with bind_context(ToolContext(None, None, None, 'shared-fixture', workspace=tmp_path, bot=True)):
        backend._context_file_publish()
    assert mirror.path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize('role,session,bot_marker', [
    (('advisor', 'bench'), 'own', True), (('worker', 'fixture'), 'own', True),
    (None, 'other-session', True), (None, 'own', None),
])
async def test_opted_in_bot_still_requires_own_session_and_lead_role(tmp_path, monkeypatch, role, session, bot_marker):
    engine, backend = await built(tmp_path, monkeypatch, bot=True, override=True)
    backend.inspect_role = role
    backend.apply_context_policy({'context_self_edit': True})
    sid = engine.session_id if session == 'own' else session
    with bind_context(ToolContext(None, None, None, sid, workspace=tmp_path, bot=bot_marker)):
        assert backend._context_file_sync() == []
        backend._context_file_publish()
    assert not (tmp_path / '.dream' / 'context').exists()


@pytest.mark.asyncio
async def test_bot_opt_in_does_not_depend_on_readable_chat_settings(tmp_path, monkeypatch):
    _, backend = await built(tmp_path, monkeypatch, bot=True, override=True)
    backend.apply_context_policy({'context_overflow': 'handoff', 'context_trigger': 65})

    def unreadable():
        raise ValueError('fixture damaged Chat settings')

    monkeypatch.setattr(settings, 'context_policy', unreadable)
    backend.apply_context_policy()
    assert backend._context_policy['context_self_edit'] is True
    assert backend._context_overflow == 'handoff' and backend._context_policy['context_trigger'] == 65


@pytest.mark.asyncio
async def test_reenabling_bot_clm_rebases_after_off_period_edits_and_compaction(tmp_path, monkeypatch):
    from test_context_file import conversation, replace_block
    engine, backend = await built(tmp_path, monkeypatch, bot=True, override=True)
    backend.messages = conversation()
    backend.messages[2]['content'] *= 10000
    backend.messages[4]['content'] *= 1000
    backend.messages[5].pop('name', None)  # Ordinary fixture text, not council JSON.
    backend.n_ctx = 1000
    backend.apply_context_policy({'context_self_edit': True})
    context = ToolContext(None, None, None, engine.session_id, workspace=tmp_path, bot=engine.bot)
    with bind_context(context):
        backend._context_file_sync()
        mirror = backend._context_file
        canonical = mirror.path.read_bytes()
        backend.context_self_edit_override = False
        backend.context_self_edit_allowed = False
        backend.apply_context_policy()
        backend._context_file_sync()
        replace_block(mirror, 'm000003', 'STALE OFF-PERIOD ASSISTANT')
        replace_block(mirror, 'm000005', 'STALE OFF-PERIOD TOOL')
        pending = mirror.path.read_bytes()
        assert backend._maybe_compact()
        current = copy.deepcopy(backend.messages[1:])
        backend.context_self_edit_override = True
        backend.context_self_edit_allowed = True
        backend.apply_context_policy()
        backend._context_file_sync()
    assert backend.messages[1:] == current
    assert 'STALE OFF-PERIOD' not in str(backend.messages)
    backups = [p.read_bytes() for p in mirror.versions_path.glob('resume-*.md')]
    assert canonical in backups and pending in backups
    assert mirror.path.read_bytes() not in (canonical, pending)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['publish', 'archive'])
async def test_resume_projection_failure_retains_live_context_and_pending_bytes(tmp_path, monkeypatch, failure):
    from test_context_file import conversation, replace_block
    engine, backend = await built(tmp_path, monkeypatch, bot=True, override=True)
    backend.messages = conversation()
    backend.apply_context_policy({'context_self_edit': True})
    context = ToolContext(None, None, None, engine.session_id, workspace=tmp_path, bot=engine.bot)
    with bind_context(context):
        backend._context_file_sync()
        mirror = backend._context_file
        backend.context_self_edit_override = False
        backend.apply_context_policy()
        backend._context_file_sync()
        replace_block(mirror, 'm000003', 'PENDING OFF-PERIOD EDIT')
        pending = mirror.path.read_bytes()
        current = copy.deepcopy(backend.messages)
        write = mirror._write

        def cannot_publish(fd, name, data, **kwargs):
            if (failure == 'publish' and name == mirror.path.name) or (failure == 'archive' and name.startswith('resume-')):
                raise OSError('fixture write unavailable')
            return write(fd, name, data, **kwargs)

        monkeypatch.setattr(mirror, '_write', cannot_publish)
        backend.context_self_edit_override = True
        backend.apply_context_policy()
        events = backend._context_file_sync()
        assert events and 'retained' in str(events[0].data)
        assert backend.messages == current and mirror.path.read_bytes() == pending
        assert backend._context_file_needs_rebase is True
        backend._context_file_publish()
        assert mirror.path.read_bytes() == pending
        monkeypatch.setattr(mirror, '_write', write)
        backend._context_file_sync()
    assert backend.messages[1:] == current[1:]
    assert backend._context_file_needs_rebase is False
    assert pending in [p.read_bytes() for p in mirror.versions_path.glob('resume-*.md')]


def test_resumed_projection_cannot_undo_across_compaction(tmp_path):
    from dream.core.context_file import ContextFile, ContextFileError
    from test_context_file import conversation, replace_block
    mirror = ContextFile(tmp_path, 'resume-fixture')
    messages = conversation()
    mirror.publish(messages)
    old = mirror.path.read_bytes()
    replace_block(mirror, 'm000003', 'Accepted earlier edit')
    messages = mirror.reconcile(messages).messages
    assert mirror._history
    current = [messages[0], messages[1], messages[-1]]
    mirror.rebase(current)
    assert not mirror._history
    mirror.path.write_bytes(old)
    with pytest.raises(ContextFileError, match='Unknown'):
        mirror.reconcile(current)
    assert mirror.path.read_bytes() == old
    assert [m['role'] for m in current] == ['system', 'user', 'user']


def test_resume_refuses_linked_recovery_directory_without_losing_pending_bytes(tmp_path):
    from dream.core.context_file import ContextFile
    from test_context_file import conversation
    mirror = ContextFile(tmp_path, 'resume-fixture')
    messages = conversation()
    mirror.publish(messages)
    accepted = mirror._canonical
    pending = b'off-period unfinished edit, even invalid UTF-8: \xff'
    mirror.path.write_bytes(pending)
    mirror.versions_path.rename(mirror.versions_path.with_suffix('.saved'))
    outside = tmp_path / 'outside'
    outside.mkdir()
    mirror.versions_path.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        mirror.rebase(messages)
    assert mirror.path.read_bytes() == pending
    assert mirror._canonical == accepted and list(outside.iterdir()) == []
