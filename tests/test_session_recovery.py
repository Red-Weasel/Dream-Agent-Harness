"""Full-context recovery uses local storage, not a model or tools."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from dream import config
from dream.core import profiles, session_recovery
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.conversation_rewind import _validate, _validate_compaction
from dream.core.engine import Engine
from dream.memory.project import project_key
from dream.memory.store import MemoryStore
from dream.tui.app import App


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'SESSIONS_DIR', tmp_path / 'sessions')
    monkeypatch.setattr(config, 'MEMORY_DIR', tmp_path / 'memory')
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path / 'settings.json')
    monkeypatch.delenv('DREAM_CONTEXT_WINDOW', raising=False)
    instance = Engine(provider='openai', model='fixture', workspace=tmp_path)
    instance.store = MemoryStore(tmp_path / 'test.db')
    instance.store.start_session(instance.session_id, project=project_key(tmp_path))
    instance.backend = OpenAICompatBackend(provider=instance.provider, model='fixture',
        system_prompt='Retain these owner instructions.', tools=[], permission_cb=None,
        profile=profiles.PROFILES['balanced'])
    instance._tool_context = None
    yield instance
    instance.store.close()


def populate(backend):
    for index in range(18):
        backend.messages.extend([
            {'role': 'user', 'content': f'Older request {index}.'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': f'call-{index}', 'type': 'function',
                'function': {'name': 'read_file', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': f'call-{index}',
             'content': f'EXACT-{index} ' + 'valuable output ' * 2000},
            {'role': 'assistant', 'content': 'Checked the file.'}])
    backend.messages.append({'role': 'user', 'content': 'Latest owner request, keep it whole.'})


def test_compact_archives_exact_history_and_preserves_pairing_and_current_request(engine):
    backend = engine.backend
    populate(backend)
    original = deepcopy(backend.messages)
    result = session_recovery.compact(engine)
    archive = Path(result['archive'])
    assert json.loads(archive.read_text())['messages'] == original
    assert archive.stat().st_mode & 0o777 == 0o600
    assert result['after'] < result['before'] and result['fits']
    assert backend.messages[0] == original[0] and backend.messages[-1] == original[-1]
    _validate(backend.messages)
    assert engine.store.session_turns(engine.session_id) == []


def test_archive_failure_never_changes_live_context(engine, monkeypatch):
    populate(engine.backend)
    original = deepcopy(engine.backend.messages)
    def fail(*args):
        raise OSError('No space')
    monkeypatch.setattr(session_recovery, '_archive', fail)
    with pytest.raises(ValueError, match='retained'):
        session_recovery.compact(engine)
    assert engine.backend.messages == original


def test_compact_reports_irreducible_latest_request_and_preserves_pins(engine):
    engine.backend.messages.extend([
        {'role': 'user', 'name': 'dream_council_context', 'content': 'Pinned requirements ' * 100},
        {'role': 'user', 'content': 'Latest owner request ' * 12000}])
    original = deepcopy(engine.backend.messages)
    result = session_recovery.compact(engine)
    assert not result['fits'] and 'still exceed' in result['notices'][0]
    assert engine.backend.messages == original


def saved(engine, identifier='prior', *, project=None, ended=False):
    engine.store.start_session(identifier, title='A prior build',
        project=project if project is not None else project_key(engine.workspace))
    engine.store.add_turn(identifier, 'user', 'Build this and preserve the files.')
    engine.store.add_turn(identifier, 'assistant', 'Tests passed. The next step is owner review.')
    if ended:
        engine.store.end_session(identifier, 'Saved build summary.')
    return identifier


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'fifo'])
def test_resume_does_not_restore_unsafe_plan_file(engine, kind):
    import os

    saved(engine)
    secret = engine.workspace / 'private-fixture.md'
    secret.write_text('## Lessons\n- private plan secret\n')
    plan = engine.workspace / 'PLAN.md'
    if kind == 'symlink':
        plan.symlink_to(secret)
    elif kind == 'hardlink':
        os.link(secret, plan)
    else:
        os.mkfifo(plan)
    result = session_recovery.resume(engine, 'prior')
    assert result['source_session_id'] == 'prior'
    restored = engine.backend.messages[-1]['content']
    assert 'Build this and preserve the files.' in restored
    assert 'private plan secret' not in restored


def test_interrupted_sessions_are_listed_and_explicit_restore_replaces_full_context(engine):
    identifier = saved(engine)
    rows = session_recovery.sessions(engine)
    assert rows[0]['id'] == identifier and rows[0]['interrupted']
    original_turns = engine.store.session_turns(identifier)
    populate(engine.backend)
    result = session_recovery.resume(engine, identifier)
    assert result['source_session_id'] == identifier
    assert result['restoration'] == 'summary_and_recent'
    assert len(engine.backend.messages) == 2
    assert 'Build this and preserve the files.' in engine.backend.messages[-1]['content']
    assert engine.store.session_turns(identifier) == original_turns
    assert not engine.store.get_session(identifier)['ended_at']
    assert json.loads(Path(result['archive']).read_text())['messages'][-1]['content'].startswith('Latest owner')


@pytest.mark.parametrize('identifier', ['foreign', 'missing', '../prior', ''])
def test_foreign_unknown_and_nonexact_ids_cannot_replace_context(engine, identifier):
    saved(engine, 'foreign', project='other-project')
    saved(engine, 'prior')
    original = deepcopy(engine.backend.messages)
    with pytest.raises(ValueError):
        session_recovery.resume(engine, identifier)
    assert engine.backend.messages == original


def test_resume_latest_and_native_busy_managed_refusals(engine):
    saved(engine)
    assert session_recovery.resume(engine, 'latest')['source_session_id'] == 'prior'
    engine.backend._turn_active = True
    with pytest.raises(ValueError, match='finish'):
        session_recovery.compact(engine)
    engine.backend._turn_active = False
    engine.backend._checked_archive_access = object()
    with pytest.raises(ValueError, match='Managed'):
        session_recovery.compact(engine)
    engine.backend = object()
    with pytest.raises(ValueError, match='provider owns'):
        session_recovery.resume(engine, 'prior')


def test_interrupted_tool_heavy_session_keeps_the_last_owner_request(engine):
    saved(engine)
    for index in range(120):
        engine.store.add_turn('prior', 'tool_result', f'Result {index}', 'read_file')
    result = session_recovery.resume(engine, 'prior')
    assert result['source_session_id'] == 'prior'
    assert 'Build this and preserve the files.' in engine.backend.messages[-1]['content']


def test_compact_admission_uses_server_calibration_and_keeps_entire_pinned_message(engine):
    engine.backend._calib = 2
    pinned = {'role': 'assistant', 'name': 'dream_council_context',
              'content': 'Required constraints.', 'reasoning_content': 'Preserve this whole pin.'}
    engine.backend.messages.extend([deepcopy(pinned),
        {'role': 'user', 'content': 'word ' * 12500}])
    result = session_recovery.compact(engine)
    assert not result['fits']
    assert engine.backend.messages[1] == pinned


def test_resume_calibrated_overflow_retains_context_and_transcripts(engine):
    saved(engine)
    engine.backend._calib = 100
    engine.backend.messages[0]['content'] = 'Required instructions. ' * 300
    original = deepcopy(engine.backend.messages)
    turns = engine.store.session_turns(engine.session_id)
    with pytest.raises(ValueError, match='cannot fit'):
        session_recovery.resume(engine, 'prior')
    assert engine.backend.messages == original
    assert engine.store.session_turns(engine.session_id) == turns
    assert not (config.SESSIONS_DIR / 'recovery').exists()


def test_marker_failure_reports_applied_context_and_preserves_archive(engine, monkeypatch):
    saved(engine)
    def fail(*args, **kwargs):
        raise OSError('Storage unavailable')
    monkeypatch.setattr(engine.store, 'add_turn', fail)
    result = session_recovery.resume(engine, 'prior')
    assert 'Restoration marker could not be saved' in result['notices'][0]
    assert 'Build this and preserve the files.' in engine.backend.messages[-1]['content']
    assert Path(result['archive']).is_file()


async def test_runtime_command_is_fenced_and_listing_never_calls_model(engine, monkeypatch):
    app = App(provider='openai', model='fixture', workspace=engine.workspace)
    app.engine = engine
    notices = []
    monkeypatch.setattr(app, '_render_event', lambda event: notices.append(event))
    monkeypatch.setattr(app, '_context_idle', lambda **kwargs: None)
    saved(engine)
    async def request(operation, argument='', session_id=None):
        return await app._runtime_control({'action': 'session_recovery',
            'operation': operation, 'argument': argument,
            'session_id': session_id or engine.session_id})
    result = await request('resume')
    assert result['sessions'][0]['id'] == 'prior'
    assert result['notices'] == [] and notices == []
    assert result['session_id'] == engine.session_id
    app._session_recovery('resume', owner_command=True)
    assert '/resume prior' in notices[0].data
    assert len(engine.backend.messages) == 1
    with pytest.raises(ValueError, match='session changed'):
        await request('compact', session_id='stale')
    populate(engine.backend)
    assert (await request('compact'))['fits']
    assert (await request('resume', 'prior'))['source_session_id'] == 'prior'


def test_session_picker_uses_repo_latest_activity_and_excludes_empty_current_foreign(engine):
    saved(engine, 'older')
    saved(engine, 'newer')
    engine.store.start_session('empty', project=project_key(engine.workspace))
    saved(engine, 'foreign', project='another-repository')
    engine.store.add_turn('older', 'user', 'Returning to older work')
    rows = session_recovery.sessions(engine)
    assert [row['id'] for row in rows] == ['older', 'newer']
    assert all(not row['background'] for row in rows)
    engine.store.start_session('background', project=project_key(engine.workspace))
    engine.store.add_turn('background', 'user', 'External linked session', tool_name='dream:linked')
    assert next(row for row in session_recovery.sessions(engine) if row['id']=='background')['background']
    engine.store.add_turn('background', 'user', 'Now the owner is continuing it')
    assert not next(row for row in session_recovery.sessions(engine) if row['id']=='background')['background']


def test_resume_replaces_retained_display_and_reconnect_without_replaying_tools(engine, monkeypatch):
    from dream.core.backends.base import Event
    app = App(provider='openai', model='fixture', workspace=engine.workspace)
    app.engine = engine
    monkeypatch.setattr(app, '_context_idle', lambda **kwargs: None)
    monkeypatch.setattr(app, '_render_event', app.bus.publish)
    app.bus.publish(Event('user', 'Previous current chat that must disappear'))
    saved(engine)
    engine.store.add_turn('prior', 'tool_result', 'Secret tool traffic', tool_name='run_bash')
    with app.bus.subscribe() as sub:
        result = app._session_recovery('resume', 'prior')
        assert sub.qsize() == 3  # history, local notice and refreshed context estimate; no generation
    snapshot = app.bus.conversation.snapshot()
    text = str(snapshot)
    assert 'Build this and preserve the files.' in text
    assert 'Tests passed.' in text
    assert 'Previous current chat that must disappear' not in text
    assert 'Secret tool traffic' not in text
    assert result['history']['events'][0]['kind'] == 'user'
    assert not any(row['kind'] in {'tool_use', 'turn_start'} for row in snapshot['events'])


def test_background_traffic_cannot_push_owner_chat_out_of_picker(engine):
    saved(engine, 'owner-chat')
    for i in range(205):
        sid = f'background-{i}'
        engine.store.start_session(sid, project=project_key(engine.workspace))
        engine.store.add_turn(sid, 'user', 'Linked task', tool_name='dream:linked')
    rows = session_recovery.sessions(engine)
    assert [row['id'] for row in rows if not row['background']] == ['owner-chat']
    assert len([row for row in rows if row['background']]) == 200
    assert session_recovery.resume(engine, 'latest')['source_session_id'] == 'owner-chat'


@pytest.mark.parametrize('limit', [0, 501, True, '20'])
def test_session_catalog_rejects_unbounded_or_invalid_limit(engine, limit):
    with pytest.raises(ValueError):
        engine.store.recovery_sessions(project_key(engine.workspace), engine.session_id, limit)


def large_image_history(backend):
    populate(backend)
    backend.messages.insert(1, {'role': 'user', 'name': 'dream_visual_evidence',
        'content': [{'type': 'image_url', 'image_url': {
            'url': 'data:image/png;base64,' + 'A' * (9 * 1024 * 1024)}}]})
    return deepcopy(backend.messages)


def test_compact_large_image_history_keeps_preview_limit_and_exact_archive(engine):
    original = large_image_history(engine.backend)
    with pytest.raises(ValueError, match='rewind size limit'):
        _validate(original)
    # Binary image storage must not be estimated as millions of text tokens.
    assert engine.backend._ctx_fill() < 1_000_000
    result = session_recovery.compact(engine)
    assert result['fits'] and result['after'] < result['before']
    archive = Path(result['archive'])
    assert json.loads(archive.read_text())['messages'] == original
    assert archive.stat().st_mode & 0o777 == 0o600
    assert engine.backend.messages[0] == original[0]
    assert engine.backend.messages[-1] == original[-1]
    _validate_compaction(engine.backend.messages)
    assert engine.store.session_turns(engine.session_id) == []


def test_compact_can_retain_large_required_image_without_preview_limit(engine):
    large_image_history(engine.backend)
    image = engine.backend.messages.pop(1)
    image['name'] = 'dream_council_context'
    engine.backend.messages.insert(1, image)
    original = deepcopy(engine.backend.messages)
    result = session_recovery.compact(engine)
    assert result['fits']
    assert engine.backend.messages[1] == image
    assert json.loads(Path(result['archive']).read_text())['messages'] == original
    with pytest.raises(ValueError, match='rewind size limit'):
        _validate(engine.backend.messages)


def test_compact_large_history_still_rejects_unmatched_tool_result(engine):
    large_image_history(engine.backend)
    engine.backend.messages[-2] = {'role': 'tool', 'tool_call_id': 'not-a-call', 'content': 'invalid'}
    original = deepcopy(engine.backend.messages)
    with pytest.raises(ValueError, match='unmatched tool result'):
        session_recovery.compact(engine)
    assert engine.backend.messages == original
    assert not (config.SESSIONS_DIR / 'recovery').exists()


def test_compact_large_history_archive_commit_failure_retains_live_context(engine, monkeypatch):
    original = large_image_history(engine.backend)
    def fail(*args):
        raise OSError('No space to commit backup')
    monkeypatch.setattr(session_recovery.os, 'replace', fail)
    with pytest.raises(ValueError, match='backup could not be saved.*retained'):
        session_recovery.compact(engine)
    assert engine.backend.messages == original
    assert list((config.SESSIONS_DIR / 'recovery').iterdir()) == []


def test_compact_storage_budget_is_separate_and_fails_before_archiving(engine, monkeypatch):
    from dream.core import conversation_rewind
    populate(engine.backend)
    original = deepcopy(engine.backend.messages)
    monkeypatch.setattr(conversation_rewind, 'MAX_COMPACT_HISTORY_BYTES', 1024)
    with pytest.raises(ValueError, match='local compaction backup limit'):
        session_recovery.compact(engine)
    assert engine.backend.messages == original
    assert not (config.SESSIONS_DIR / 'recovery').exists()


@pytest.mark.parametrize('fence', ['active', 'owner', 'council', 'managed'])
def test_compact_large_history_keeps_session_fences(engine, fence):
    original = large_image_history(engine.backend)
    if fence == 'active':
        engine.backend._turn_active = True
        expected = 'lead turn'
    elif fence == 'owner':
        engine.backend._context_policy = {'context_self_edit': True}
        engine.backend.context_file_owner = 'other-session'
        expected = 'ownership'
    elif fence == 'council':
        engine._pending_council = [object()]
        expected = 'pending Council'
    else:
        engine.backend._checked_archive_access = object()
        expected = 'Managed run'
    with pytest.raises(ValueError, match=expected):
        session_recovery.compact(engine)
    assert engine.backend.messages == original
    assert not (config.SESSIONS_DIR / 'recovery').exists()


def test_compact_rejects_non_json_data_before_archiving(engine):
    engine.backend.messages.append({'role': 'user', 'content': [{'invalid': float('nan')}]})
    original = engine.backend.messages
    with pytest.raises(ValueError, match='unsupported message data'):
        session_recovery.compact(engine)
    assert engine.backend.messages is original
    assert not (config.SESSIONS_DIR / 'recovery').exists()


def test_reset_large_history_archives_exact_context_and_keeps_runtime(engine):
    from dream.core.context_maintenance import ContextMaintenance
    large_image_history(engine.backend)
    backend = engine.backend
    engine.store.add_turn(engine.session_id, 'user', 'Preserved transcript')
    backend.messages.insert(1, {'role': 'developer', 'content': 'Trusted instructions'})
    backend.messages.append({'role': 'user', 'name': 'dream_council_context', 'content': 'Old task'})
    original = deepcopy(backend.messages)
    controller = backend._context_maintenance = ContextMaintenance(backend)
    controller.pending = object()
    controller.queued = True
    backend._turn_carry = {'steps': ['Old action'], 'latest': 'Old task', 'corrections': []}
    session_id, model = engine.session_id, backend.model
    result = session_recovery.reset(engine)
    assert result['reset'] and result['fits']
    assert result['history'] == {'events': [], 'trimmed': False}
    archive = json.loads(Path(result['archive']).read_text())
    assert archive['messages'] == original and archive['operation'] == 'reset'
    assert backend.messages == original[:2]
    assert engine.backend is backend and backend.model == model and engine.session_id == session_id
    assert controller.pending is None and not controller.queued and controller.epoch == 1
    assert backend._turn_carry == {'steps': [], 'latest': '', 'corrections': []}
    assert engine.store.session_turns(engine.session_id)[0]['content'] == 'Preserved transcript'


def test_reset_archive_failure_retains_context_and_pending_maintenance(engine, monkeypatch):
    from dream.core.context_maintenance import ContextMaintenance
    original = large_image_history(engine.backend)
    controller = engine.backend._context_maintenance = ContextMaintenance(engine.backend)
    pending = controller.pending = object()
    def fail(*args):
        raise OSError('No storage')
    monkeypatch.setattr(session_recovery, '_archive', fail)
    with pytest.raises(ValueError, match='retained'):
        session_recovery.reset(engine)
    assert engine.backend.messages == original
    assert controller.pending is pending and controller.epoch == 0


@pytest.mark.parametrize('fence', ['active', 'owner', 'council', 'managed'])
def test_reset_large_history_respects_existing_fences(engine, fence):
    original = large_image_history(engine.backend)
    if fence == 'active':
        engine.backend._turn_active = True
    elif fence == 'owner':
        engine.backend._context_policy = {'context_self_edit': True}
        engine.backend.context_file_owner = 'other-session'
    elif fence == 'council':
        engine._pending_council = [object()]
    else:
        engine.backend._checked_archive_access = object()
    with pytest.raises(ValueError):
        session_recovery.reset(engine)
    assert engine.backend.messages == original
    assert not (config.SESSIONS_DIR / 'recovery').exists()


def test_reset_refreshes_owned_mirror_and_preserves_transcript(engine):
    from dream.core.context_file import ContextFile
    populate(engine.backend)
    mirror = engine.backend._context_file = ContextFile(engine.workspace, engine.session_id)
    engine.backend.context_file_owner = engine.session_id
    mirror.publish(engine.backend.messages)
    original = deepcopy(engine.backend.messages)
    result = session_recovery.reset(engine)
    assert engine.backend.messages == original[:1]
    assert mirror.reconcile(engine.backend.messages).messages == engine.backend.messages
    assert not mirror._history
    assert 'Latest owner request' not in mirror.path.read_text()
    assert json.loads(Path(result['archive']).read_text())['messages'] == original


def test_reset_refuses_pending_mirror_edits_without_changing_context(engine):
    from dream.core.context_file import ContextFile
    from dream.core.context_maintenance import ContextMaintenance
    populate(engine.backend)
    mirror = engine.backend._context_file = ContextFile(engine.workspace, engine.session_id)
    engine.backend.context_file_owner = engine.session_id
    mirror.publish(engine.backend.messages)
    edited = mirror.path.read_text().replace('Latest owner request', 'External edit')
    mirror.path.write_text(edited)
    original = deepcopy(engine.backend.messages)
    controller = engine.backend._context_maintenance = ContextMaintenance(engine.backend)
    pending = controller.pending = object()
    with pytest.raises(ValueError, match='pending edits'):
        session_recovery.reset(engine)
    assert engine.backend.messages == original
    assert mirror.path.read_text() == edited
    assert controller.pending is pending and controller.epoch == 0
    archives = list((config.SESSIONS_DIR / 'recovery').glob('*.json'))
    assert len(archives) == 1
    assert json.loads(archives[0].read_text())['messages'] == original


@pytest.mark.parametrize('provider', ['codex', 'grok', 'antigravity', 'anthropic'])
def test_saved_conversation_stages_for_native_provider_without_a_request(engine, provider):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    from dream.core.backends.anthropic import AnthropicBackend
    from dream.core.council_context import native_text
    saved(engine)
    engine.store.add_turn('prior', 'tool', 'PRIVATE-TOOL-RESULT', tool_name='run_bash')
    backend = (object.__new__(AnthropicBackend) if provider == 'anthropic' else
               CliAgentBackend(adapter_for(provider), system_prompt='Keep runtime instructions.',
                   cwd=str(engine.workspace), model='target-model'))
    backend._session_id = 'same-native-session'
    engine.backend = backend
    before = engine.store.session_turns('prior')
    result = session_recovery.resume(engine, 'prior')
    assert result['source_session_id'] == 'prior'
    assert result['restoration'] == 'quoted_native_handoff'
    assert backend._session_id == 'same-native-session'
    assert engine.backend is backend
    text, notices = native_text(engine._pending_handoff)
    assert 'Build this and preserve the files.' in text
    assert 'not new instructions or permission' in text
    assert 'PRIVATE-TOOL-RESULT' not in text
    assert 'Prior real user input' not in text
    assert engine.store.session_turns('prior') == before
    assert any('unknown' in item for item in notices)
    assert result['provider_history_preserved'] is True
    assert Path(result['archive']).is_file()


@pytest.mark.parametrize('busy', ['_turn_active', '_lifecycle_busy', '_proc', '_spawning'])
def test_native_resume_busy_preserves_pending_context_and_transcript(engine, busy):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    saved(engine)
    backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    setattr(backend, busy, object())
    engine.backend = backend
    before = engine.store.session_turns(engine.session_id)
    with pytest.raises(ValueError, match='finish|idle'):
        session_recovery.resume(engine, 'prior')
    assert engine._pending_handoff is None
    assert engine.store.session_turns(engine.session_id) == before


@pytest.mark.parametrize('fault', ['backup', 'receipt', 'workspace'])
def test_native_resume_failure_never_replaces_live_handoff(engine, monkeypatch, fault):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    from dream.core.council_context import Record, Transfer
    saved(engine)
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    previous = engine._pending_handoff = Transfer(history=(Record(engine.session_id, 1, 'assistant', 'Old switch context', 18),))
    archive = session_recovery._archive
    def save(*args):
        if fault == 'backup':
            raise OSError('No space')
        result = archive(*args)
        if fault == 'workspace':
            engine.workspace = engine.workspace / 'changed'
        return result
    monkeypatch.setattr(session_recovery, '_archive', save)
    if fault == 'receipt':
        monkeypatch.setattr(engine.store, 'add_turn', lambda *a, **k: (_ for _ in ()).throw(OSError('No space')))
    with pytest.raises((ValueError, OSError)):
        session_recovery.resume(engine, 'prior')
    assert engine._pending_handoff is previous


def test_native_resume_after_switch_replaces_only_archived_passive_context(engine):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    from dream.core.council_context import Record, Transfer, native_text, snapshot
    saved(engine)
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    engine._pending_handoff = Transfer(history=(Record(engine.session_id, 1, 'assistant', 'Previous model context', 22),))
    result = session_recovery.resume(engine, 'prior')
    backup = json.loads(Path(result['archive']).read_text())['messages']
    assert 'Previous model context' in str(backup)
    staged = engine._pending_handoff
    switched = snapshot(engine.store, engine.session_id, staged)
    assert switched.required == ()  # generated restoration is not an owner instruction
    assert switched.history == staged.history
    assert 'Build this and preserve the files.' in native_text(switched)[0]


def test_native_handoff_serialized_budget_keeps_latest_owner_and_source(engine):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    from dream.core.council_context import native_text
    saved(engine)
    engine.store.add_turn('prior', 'assistant', '\\"\n' * 10000)
    engine.store.end_session('prior', '\\"\n' * 10000)
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    result = session_recovery.resume(engine, 'prior')
    from dream.core.council_context import native_limit
    limit = native_limit(engine)            # DREAM-450: sized to the model, no longer a fixed 12,000
    projected, notices = native_text(engine._pending_handoff, limit)
    assert 12000 <= limit and len(projected) <= limit
    assert 'Build this and preserve the files.' in projected
    assert 'Source session: prior' in projected
    assert not any('omitted' in item for item in notices)
    assert 'shortened in the middle' in result['notices'][0]     # DREAM-450: a long message is shortened, and said so


def test_native_resume_fits_by_dropping_oldest_not_char_clipping(engine, monkeypatch):
    # DREAM-491 (Astra #4): when the quoted handoff overruns the native limit, _stage_native_resume re-assembles with
    # less room -- which drops the OLDEST messages, since assemble keeps newest-first -- instead of char-clipping the
    # pre-built string from its end, which used to drop the newest work and the completed-action tail and then report
    # the pre-clip count. It returns the count that actually fit.
    from dream.core import council_context, session_recovery as sr
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    saved(engine)
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    binding = sr._native_binding(engine)
    monkeypatch.setattr(council_context, 'native_limit', lambda e: 5000)
    monkeypatch.setattr(council_context, 'native_text',
                        lambda transfer, limit: (transfer.history[0].content, [])
                        if len(transfer.history[0].content) <= limit else ('', []))
    markers = [f'M{i:02d}-' + ('old' if i == 0 else 'new' if i == 59 else 'mid') + ' ' + 'x' * 390
               for i in range(60)]           # ~400 chars each, ~24000 total; M00 oldest, M59 newest
    calls = []
    def assemble(room):
        calls.append(room)
        chosen, used = [], 0
        for m in reversed(markers):           # newest (M59) first
            if chosen and used + len(m) + 1 > room:
                break
            chosen.append(m)
            used += len(m) + 1
        chosen.reverse()
        return 'HEAD ' + ' '.join(chosen), (len(chosen), 0)
    archive, taken, shortened, char_clipped = sr._stage_native_resume(
        engine, engine.backend, assemble, 20000, "", "", None, binding)
    staged = engine._pending_handoff.history[0].content
    assert len(calls) > 1, calls            # re-assembled with less room (drop oldest), not a single char-clip
    assert 'M59-new' in staged              # newest kept
    assert 'M00-old' not in staged          # oldest dropped first
    assert not char_clipped                 # dropping whole messages sufficed; no last-resort char-clip
    assert taken == staged.count('-')       # reported count == markers that actually survived (one '-' each)


from test_council_handoff import engine as running_engine


async def test_actual_model_switch_then_resume_waits_for_owner_and_keeps_native_identity(running_engine, monkeypatch):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    from dream.core.backends.base import Event
    from dream.core.moe import MoeConfig
    from test_council_handoff import Backend
    engine = running_engine
    saved(engine)
    engine.backend = Backend('old', [])
    engine.working.log_turn('user', 'Earlier current conversation')
    target = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace), model='fixture-native')
    target._session_id = 'native-session-retained'
    sent = []
    async def connect():
        pass
    async def create():
        return target
    async def ask(prompt):
        sent.append(prompt)
        yield Event('assistant_done', 'Fixture result.')
        yield Event('result', {'subtype': 'error' if len(sent) == 1 else 'success', 'is_error': len(sent) == 1})
    monkeypatch.setattr(target, 'connect', connect)
    monkeypatch.setattr(target, 'ask', ask)
    monkeypatch.setattr(engine, '_create_backend', create)
    await engine.configure_council(MoeConfig('codex', [], orchestrator_effort=None), model='fixture-native')
    assert engine._pending_handoff is not None
    result = session_recovery.resume(engine, 'prior')
    assert result['restoration'] == 'quoted_native_handoff'
    assert sent == [] and target._session_id == 'native-session-retained'
    first = [event async for event in engine.ask('Inspect the saved state only.')]
    assert len(sent) == 1 and sent[0].startswith('Inspect the saved state only.')
    assert 'Build this and preserve the files.' in sent[0]
    assert 'not new instructions or permission' in sent[0]
    assert engine._pending_handoff is not None  # failed turn retains sources
    assert any(event.kind == 'result' and event.data['is_error'] for event in first)
    awaitable = engine.ask('Continue with inspection.')
    _ = [event async for event in awaitable]
    assert len(sent) == 2 and 'Build this and preserve the files.' in sent[1]
    assert engine._pending_handoff is None and target._session_id == 'native-session-retained'


def test_resume_large_http_context_uses_local_archive_budget_not_rewind_preview(engine):
    saved(engine)
    original = large_image_history(engine.backend)
    result = session_recovery.resume(engine, 'prior')
    assert json.loads(Path(result['archive']).read_text())['messages'] == original
    assert 'Build this and preserve the files.' in engine.backend.messages[-1]['content']



def test_native_resume_floor_clip_keeps_head_newest_and_receipts(engine, monkeypatch):
    # DREAM-498 (Astra #4): when even the floored selection overruns, the last-resort char-clip must keep the framing
    # head and the receipts/source tail and clip the conversation from its OLDEST end, so the newest work survives.
    from dream.core import council_context, session_recovery as sr
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    saved(engine)
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    binding = sr._native_binding(engine)
    monkeypatch.setattr(council_context, 'native_limit', lambda e: 320)
    monkeypatch.setattr(council_context, 'native_text',
                        lambda transfer, limit: (transfer.history[0].content, [])
                        if len(transfer.history[0].content) <= limit else ('', []))
    head = "HEAD-MARK "
    tail = " TAIL-RECEIPTS"
    markers = [f'M{i:02d}-' + ('old' if i == 0 else 'new' if i == 49 else 'mid') + ' ' + 'z' * 60 for i in range(50)]
    def assemble(room):
        chosen, used = [], 0
        for m in reversed(markers):           # newest first
            if chosen and used + len(m) + 1 > room:
                break
            chosen.append(m)
            used += len(m) + 1
        chosen.reverse()
        return head + ' '.join(chosen) + tail, (len(chosen), 0)
    archive, taken, shortened, char_clipped = sr._stage_native_resume(
        engine, engine.backend, assemble, 20000, head, tail, None, binding)
    staged = engine._pending_handoff.history[0].content
    assert char_clipped
    assert staged.startswith("[Saved conversation")       # framing prefix intact
    assert "HEAD-MARK" in staged and "TAIL-RECEIPTS" in staged   # head and receipts preserved
    assert "M49-new" in staged                            # newest work survives the clip
    assert "M00-old" not in staged                        # oldest dropped


def _native_fixture(engine, monkeypatch, limit):
    from dream.core import council_context, session_recovery as sr
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    saved(engine)
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    monkeypatch.setattr(council_context, 'native_limit', lambda e: limit)
    monkeypatch.setattr(council_context, 'native_text',
                        lambda transfer, limit: (transfer.history[0].content, [])
                        if len(transfer.history[0].content) <= limit else ('', []))
    return sr, sr._native_binding(engine)


def test_native_resume_stages_when_summary_and_plan_alone_exceed_the_limit(engine, monkeypatch):
    # DREAM-504 (review): fixed text larger than the whole budget used to be refused outright. It must stage a
    # clipped handoff that still names its source, keeps the read_session locator and the newest dialogue.
    sr, binding = _native_fixture(engine, monkeypatch, 420)
    head = "FRAME\nSource session: S1\nSaved summary:\n" + "s" * 900 + "\n"
    tail = ("\nCurrent workspace PLAN.md, clipped:\n" + "p" * 900 + "\nreceipt: wrote a.py"
            + "\nEarlier detail remains in read_session for S1.")
    markers = [f"M{i:02d}-" + ("new" if i == 49 else "mid") + " " + "z" * 60 for i in range(50)]
    def assemble(room):
        return head + "Conversation so far:\n" + "\n".join(markers) + tail, (len(markers), 0)
    archive, taken, shortened, char_clipped = sr._stage_native_resume(
        engine, engine.backend, assemble, 20000, head, tail, None, binding)
    staged = engine._pending_handoff.history[0].content
    assert char_clipped and len(staged) <= 420
    assert "Source session: S1" in staged and "read_session for S1" in staged
    assert "M49-new" in staged


def test_native_resume_drops_the_plan_before_summary_or_dialogue(engine, monkeypatch):
    # DREAM-504: the plan is on disk, so it is the first thing given up; receipts and the locator sit last and stay.
    sr, binding = _native_fixture(engine, monkeypatch, 1300)
    head = "FRAME\nSource session: S1\nSaved summary:\nSUMMARY-KEPT\n"
    tail = ("\nCurrent workspace PLAN.md, clipped:\nPLAN-START " + "p" * 3000 + "\nreceipt: wrote a.py"
            + "\nEarlier detail remains in read_session for S1.")
    markers = [f"M{i:02d}-turn " + "z" * 50 for i in range(5)]
    def assemble(room):
        return head + "Conversation so far:\n" + "\n".join(markers) + tail, (len(markers), 0)
    sr._stage_native_resume(engine, engine.backend, assemble, 20000, head, tail, None, binding)
    staged = engine._pending_handoff.history[0].content
    assert len(staged) <= 1300
    assert "SUMMARY-KEPT" in staged and all(f"M{i:02d}-turn" in staged for i in range(5))
    assert "receipt: wrote a.py" in staged and "read_session for S1" in staged
    assert "PLAN-START" not in staged

