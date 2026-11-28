"""Managed-session integration contracts using private stores and fake providers."""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.gui.workspace_state import WorkspaceState


@pytest.fixture
def managed(tmp_path):
    workspace = tmp_path / 'project-a'
    workspace.mkdir()
    bus = EventBus()
    store = WorkspaceState(tmp_path / 'private', 'conversation-a', workspace)
    bus.bind_workspace_state(store)
    session = dict(workspace=str(workspace), session_id='backend-a',
                   workspace_session_id='conversation-a')
    prompts = []
    server = StudioServer(bus, session=session, on_prompt=prompts.append)
    yield SimpleNamespace(bus=bus, store=store, server=server, session=session,
                          prompts=prompts, workspace=workspace)
    bus.close_workspace_state()


def client(managed, *, authorized=True):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=managed.server.app),
                            base_url='http://127.0.0.1',
                            headers={'X-Dream-Token': managed.server.token} if authorized else {})


def draft(managed, text='unsent work', revision=0):
    return dict(expected_revision=revision, body={'text': text},
                conversation_id='conversation-a', workspace=str(managed.workspace),
                session_id='backend-a')


def prompt(managed, **changes):
    return dict(prompt='Inspect the fixture project', attachments=[], delivery='queue',
                command_id=uuid4().hex, workspace_session_id='conversation-a',
                session_id='backend-a', workspace=str(managed.workspace), **changes)


@pytest.mark.asyncio
async def test_draft_requires_auth_and_rejects_url_token(managed):
    async with client(managed, authorized=False) as http:
        for method in ('GET', 'PUT'):
            response = await http.request(method, '/api/workspace-draft', json=draft(managed))
            assert response.status_code == 401
        response = await http.put('/api/workspace-draft?token=' + managed.server.token,
                                  json=draft(managed))
        assert response.status_code == 401
    assert managed.store.draft_get()['revision'] == 0


@pytest.mark.asyncio
async def test_draft_revision_conflict_keeps_newer_text_and_no_generation(managed):
    async with client(managed) as http:
        first = await http.put('/api/workspace-draft', json=draft(managed))
        assert first.status_code == 200
        assert first.json()['revision'] == 1
        stale = await http.put('/api/workspace-draft', json=draft(managed, 'stale tab'))
        assert stale.status_code == 409
        current = await http.get('/api/workspace-draft')
        assert current.status_code == 200
        assert current.json()['text'] == 'unsent work'
        assert current.headers['cache-control'] == 'no-store'
    assert managed.prompts == []


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('workspace', '/different-project'),
    ('conversation_id', 'conversation-b'), ('session_id', 'old-backend')])
async def test_draft_cannot_cross_repository_conversation_or_backend(managed, field, value):
    body = draft(managed)
    body[field] = value
    async with client(managed) as http:
        assert (await http.put('/api/workspace-draft', json=body)).status_code == 409
    assert managed.store.draft_get()['revision'] == 0


@pytest.mark.asyncio
async def test_stale_server_binding_refuses_read_and_write(managed):
    managed.session['workspace_session_id'] = 'conversation-b'
    async with client(managed) as http:
        assert (await http.get('/api/workspace-draft')).status_code == 409
        assert (await http.put('/api/workspace-draft', json=draft(managed))).status_code == 409


def _draft_with(managed, record):
    """The body attachments.js `body()` sends: only these six fields of an uploaded file."""
    body = draft(managed, 'see the attached file')
    body['body']['files'] = [{key: record.get(key) for key in
                              ('id', 'name', 'size', 'path', 'workspace', 'session_id')}]
    return body


@pytest.mark.asyncio
async def test_upload_naming_its_conversation_saves_in_the_draft_through_the_real_routes(managed):
    """The owner's report of 2026-11-10 against the real upload route and draft store, not a stand-in:
    a file uploaded the way attachments.js `upload()` does in a saved conversation can be saved."""
    from urllib.parse import quote
    named = {'X-Dream-Workspace': quote(str(managed.workspace.resolve()), safe=''),
             'X-Dream-Session': quote('backend-a', safe='')}
    async with client(managed) as http:
        uploaded = await http.post('/api/upload?name=notes.txt', content=b'note', headers=named)
        assert uploaded.status_code == 200, uploaded.text
        record = uploaded.json()
        assert (record['workspace'], record['session_id']) == (managed.store.workspace, 'backend-a')
        saved = await http.put('/api/workspace-draft', json=_draft_with(managed, record))
        assert saved.status_code == 200, saved.text
        current = (await http.get('/api/workspace-draft')).json()
    assert [(item['id'], item['reattach_required']) for item in current['files']] == [(record['id'], False)]
    assert managed.prompts == []


@pytest.mark.asyncio
async def test_upload_that_named_no_conversation_cannot_be_saved_in_a_draft(managed):
    """The server rule the client depends on: an upload without both identity headers carries no
    conversation, and draft storage refuses it. A client that drops the headers fails here."""
    async with client(managed) as http:
        uploaded = await http.post('/api/upload?name=notes.txt', content=b'note')
        assert uploaded.status_code == 200, uploaded.text
        record = uploaded.json()
        assert 'workspace' not in record and 'session_id' not in record
        refused = await http.put('/api/workspace-draft', json=_draft_with(managed, record))
        assert refused.status_code == 409
    assert managed.store.draft_get()['revision'] == 0


@pytest.mark.asyncio
async def test_prompt_retry_returns_receipt_without_duplicating_work(managed):
    body = prompt(managed)
    async with client(managed) as http:
        first = await http.post('/api/prompt', json=body)
        retry = await http.post('/api/prompt', json=body)
        assert first.status_code == retry.status_code == 200
        assert retry.json().get('duplicate') is True
        assert len(managed.prompts) == 1
        changed = await http.post('/api/prompt', json={**body, 'prompt': 'Different action'})
        assert changed.status_code == 409
        assert len(managed.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('workspace', '/other-project'),
    ('workspace_session_id', 'conversation-b'), ('session_id', 'old-backend')])
async def test_prompt_rejects_stale_scope_before_queueing(managed, field, value):
    body = prompt(managed)
    body[field] = value
    async with client(managed) as http:
        assert (await http.post('/api/prompt', json=body)).status_code == 409
    assert managed.prompts == []


@pytest.mark.asyncio
async def test_prompt_refuses_when_server_repository_binding_changed(managed, tmp_path):
    body = prompt(managed)
    other = tmp_path / 'project-b'
    other.mkdir()
    managed.session['workspace'] = str(other)
    async with client(managed) as http:
        assert (await http.post('/api/prompt', json=body)).status_code == 409
    assert managed.prompts == []


@pytest.mark.asyncio
async def test_prompt_rechecks_backend_identity_after_receipt_write(managed, monkeypatch):
    body = prompt(managed)
    begin = managed.store.command_begin
    def switch_during_write(*args):
        receipt = begin(*args)
        managed.session['session_id'] = 'replacement-backend'
        return receipt
    monkeypatch.setattr(managed.store, 'command_begin', switch_during_write)
    async with client(managed) as http:
        assert (await http.post('/api/prompt', json=body)).status_code == 409
    assert managed.prompts == []


@pytest.mark.asyncio
async def test_pending_command_survives_store_reopen_without_replay(managed):
    body = prompt(managed)
    managed.store.command_begin(body['command_id'], body)
    root = managed.store.path.parent
    managed.bus.close_workspace_state()
    managed.store = WorkspaceState(root, 'conversation-a', managed.workspace)
    managed.bus.bind_workspace_state(managed.store)
    async with client(managed) as http:
        assert (await http.post('/api/prompt', json=body)).status_code == 409
    assert managed.prompts == []


@pytest.mark.asyncio
async def test_concurrent_same_command_has_only_one_acceptance(managed):
    body = prompt(managed)
    entered, release = asyncio.Event(), asyncio.Event()
    async def slow_accept(text):
        managed.prompts.append(text)
        entered.set()
        await release.wait()
    managed.server._on_prompt = slow_accept
    async with client(managed) as http:
        first = asyncio.create_task(http.post('/api/prompt', json=body))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            duplicate = await http.post('/api/prompt', json=body)
            assert duplicate.status_code == 409
            assert len(managed.prompts) == 1
        finally:
            release.set()
            response = await asyncio.wait_for(first, 2)
        assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['/resume', '/sessions', '/compact'])
async def test_managed_resume_command_works_with_composer_identity_envelope(managed, command):
    managed.server._on_control = Mock(return_value={'notices': ['Saved conversations']})
    body = prompt(managed)
    body['prompt'] = command
    async with client(managed) as http:
        response = await http.post('/api/prompt', json=body)
        assert response.status_code == 200, response.text
    assert managed.prompts == []
    managed.server._on_control.assert_called_once()


@pytest.mark.asyncio
async def test_uncertain_prompt_is_not_replayed_after_acceptance_exception(managed):
    body = prompt(managed)
    def uncertain(text):
        managed.prompts.append(text)
        raise RuntimeError('fixture: acknowledgment lost after enqueue')
    managed.server._on_prompt = uncertain
    async with client(managed) as http:
        first = await http.post('/api/prompt', json=body)
        assert first.status_code >= 400
        retry = await http.post('/api/prompt', json=body)
        assert retry.status_code == 409
    assert len(managed.prompts) == 1


def test_reopened_bus_recovers_display_without_reasoning_or_tool_bodies(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    root = tmp_path / 'private'
    bus = EventBus()
    bus.bind_workspace_state(WorkspaceState(root, 'conversation-a', project))
    for event in [Event('user', 'saved request'), Event('text_delta', 'saved answer'),
                  Event('thinking_delta', 'PRIVATE REASONING'),
                  Event('tool_use', {'id': 't', 'name': 'run_bash', 'input': {'command': 'PRIVATE ARGUMENT'}}),
                  Event('tool_result', {'id': 't', 'content': 'PRIVATE RESULT'}),
                  Event('permission', {'id': 'must-not-replay'})]:
        bus.publish(event)
    assert bus.workspace_journal.flush()
    bus.close_workspace_state()
    recovered = EventBus()
    try:
        recovered.bind_workspace_state(WorkspaceState(root, 'conversation-a', project))
        history, _ = recovered.snapshot_boundary()
        serialized = json.dumps(history)
        assert 'saved request' in serialized and 'saved answer' in serialized
        assert all(value not in serialized for value in (
            'PRIVATE REASONING', 'PRIVATE ARGUMENT', 'PRIVATE RESULT', 'must-not-replay'))
        assert 'run_bash' in serialized
    finally:
        recovered.close_workspace_state()


def test_concurrent_publications_keep_durable_order_identical_to_live(managed, monkeypatch):
    first_queued, release_first, second_reached_boundary = (
        threading.Event(), threading.Event(), threading.Event())
    original_append = managed.bus.workspace_journal.append
    original_lock = managed.bus._publish_lock
    failures = []

    class SchedulingLock:
        # If B cannot acquire the publication lock, release A so B can proceed.
        # If B can acquire it, wait until B has published before releasing A.
        # This drives both implementations without sleeps or timing assertions.
        def __enter__(self):
            if original_lock.acquire(blocking=False):
                return self
            if threading.current_thread().name == 'fixture-publisher-b':
                second_reached_boundary.set()
            original_lock.acquire()
            return self

        def __exit__(self, *_):
            original_lock.release()
            if threading.current_thread().name == 'fixture-publisher-b':
                second_reached_boundary.set()

    def pause_first(event):
        original_append(event)
        if event.kind == 'user' and event.data == 'first':
            first_queued.set()
            if not release_first.wait(5):
                failures.append('fixture failed to release first publisher')

    monkeypatch.setattr(managed.bus, '_publish_lock', SchedulingLock())
    monkeypatch.setattr(managed.bus.workspace_journal, 'append', pause_first)
    first = threading.Thread(target=managed.bus.publish, args=(Event('user', 'first'),))
    second = threading.Thread(target=managed.bus.publish, args=(Event('user', 'second'),),
                              name='fixture-publisher-b')
    first.start()
    try:
        assert first_queued.wait(2)
        second.start()
        assert second_reached_boundary.wait(2)
    finally:
        release_first.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
    assert not first.is_alive() and not second.is_alive()
    assert not failures
    assert managed.bus.workspace_journal.flush()
    saved = [row['data'] for row in managed.store.snapshot()['events'] if row['kind'] == 'user']
    live = [row['data'] for row in managed.bus.snapshot_boundary()[0]['events'] if row['kind'] == 'user']
    assert saved == live == ['first', 'second']


class Socket:
    """ASGI WebSocket peer without host sockets, browser, or network access."""
    def __init__(self, token, hook=None):
        self.query_params = {'token': token, 'history': '1'}
        self.messages = asyncio.Queue()
        self.incoming = asyncio.Queue()
        self.hook = hook

    async def accept(self):
        pass

    async def send_text(self, text):
        item = json.loads(text)
        if self.hook:
            self.hook(item)
        await self.messages.put(item)

    async def receive(self):
        return await self.incoming.get()

    async def next(self):
        return await asyncio.wait_for(self.messages.get(), 2)


@pytest.mark.asyncio
async def test_managed_websocket_announces_saved_history_and_matching_identity(managed):
    managed.bus.publish(Event('user', 'saved request'))
    managed.bus.publish(Event('text_delta', 'saved response'))
    socket = Socket(managed.server.token)
    task = asyncio.create_task(managed.server._websocket(socket))
    try:
        hello = await socket.next()
        assert hello['data']['workspace_session_id'] == 'conversation-a'
        history = await socket.next()
        assert history['kind'] == 'history'
        assert history['data']['durable'] is True
        assert [row['data'] for row in history['data']['events']] == ['saved request', 'saved response']
        synced = await socket.next()
        assert synced['kind'] == 'workspace_synchronized'
        assert synced['data']['durable'] is True
        assert synced['data']['sequence'] == history['data']['sequence']
        assert synced['data']['session_id'] == 'backend-a'
        assert synced['data']['conversation_id'] == 'conversation-a'
        assert managed.prompts == []
    finally:
        await socket.incoming.put({'type': 'websocket.disconnect'})
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_reconnect_does_not_call_new_unsaved_events_durable_after_earlier_flush(managed, monkeypatch):
    journal = managed.bus.workspace_journal
    original_flush, original_append = journal.flush, managed.store.append
    writer_blocked, release_writer = threading.Event(), threading.Event()
    managed.bus.publish(Event('user', 'already saved'))
    assert original_flush()

    def hold_new_write(event):
        if event.kind == 'user' and event.data == 'not saved yet':
            writer_blocked.set()
            if not release_writer.wait(5):
                raise RuntimeError('fixture failed to release checkpoint writer')
        return original_append(event)

    def flush_then_new_event():
        assert original_flush()
        managed.bus.publish(Event('user', 'not saved yet'))
        assert writer_blocked.wait(2)
        return True

    monkeypatch.setattr(managed.store, 'append', hold_new_write)
    monkeypatch.setattr(journal, 'flush', flush_then_new_event)
    socket = Socket(managed.server.token)
    task = asyncio.create_task(managed.server._websocket(socket))
    try:
        assert (await socket.next())['kind'] == 'hello'
        history = await socket.next()
        synchronized = await socket.next()
        assert history['kind'] == 'history'
        assert [row['data'] for row in history['data']['events']] == ['already saved', 'not saved yet']
        assert synchronized['kind'] == 'workspace_synchronized'
        for message in (history, synchronized):
            assert message['data']['durable'] is False
            assert message['data']['sequence'] is None
        assert [row['data'] for row in managed.store.snapshot()['events']] == ['already saved']
        assert managed.prompts == []
    finally:
        monkeypatch.setattr(journal, 'flush', original_flush)
        release_writer.set()
        await socket.incoming.put({'type': 'websocket.disconnect'})
        await asyncio.wait_for(task, 2)
    assert original_flush()
    assert [row['data'] for row in managed.store.snapshot()['events']] == ['already saved', 'not saved yet']


@pytest.mark.asyncio
async def test_websocket_snapshot_boundary_does_not_duplicate_queued_prefix(monkeypatch):
    bus = EventBus()
    server = StudioServer(bus)
    original = bus.snapshot_boundary
    def publish_before_snapshot():
        bus.publish(Event('text_delta', 'before boundary'))
        return original()
    monkeypatch.setattr(bus, 'snapshot_boundary', publish_before_snapshot)
    socket = Socket(server.token)
    task = asyncio.create_task(server._websocket(socket))
    try:
        assert (await socket.next())['kind'] == 'hello'
        history = await socket.next()
        assert history['data']['events'][0]['data'] == 'before boundary'
        bus.publish(Event('user', 'after boundary'))
        live = await socket.next()
        assert live['kind'] == 'user' and live['data'] == 'after boundary'
        assert live['event_sequence'] > history['data']['event_sequence']
    finally:
        await socket.incoming.put({'type': 'websocket.disconnect'})
        await asyncio.wait_for(task, 2)
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_websocket_overflow_replaces_history_then_skips_covered_deltas():
    bus = EventBus(maxsize=2)
    server = StudioServer(bus)
    def on_send(message):
        if message['kind'] == 'hello':
            for i in range(8):
                bus.publish(Event('text_delta', str(i)))
    socket = Socket(server.token, on_send)
    task = asyncio.create_task(server._websocket(socket))
    try:
        assert (await socket.next())['kind'] == 'hello'
        assert (await socket.next())['kind'] == 'history'
        replacement = await socket.next()
        assert replacement['kind'] == 'history'
        assert replacement['data']['events'][0]['data'] == '01234567'
        bus.publish(Event('user', 'post-overflow'))
        live = await socket.next()
        assert live['kind'] == 'user' and live['data'] == 'post-overflow'
        assert live['event_sequence'] > replacement['data']['event_sequence']
    finally:
        await socket.incoming.put({'type': 'websocket.disconnect'})
        await asyncio.wait_for(task, 2)
    assert bus.subscriber_count == 0


@pytest.mark.parametrize('recovery_error', [False, True])
def test_app_recovery_binds_private_identity_without_generating(monkeypatch, tmp_path, recovery_error):
    from dream.tui.app import App
    from dream.core import session_recovery
    app = object.__new__(App)
    app.workspace = tmp_path / 'project'
    app.workspace.mkdir()
    app.bus = EventBus()
    app.engine = SimpleNamespace(turn=Mock(side_effect=AssertionError('must not generate')))
    monkeypatch.setenv('DREAM_WORKSPACE_SESSION_ID', 'conversation-a')
    monkeypatch.setenv('DREAM_WORKSPACE_STATE_ROOT', str(tmp_path / 'private'))
    monkeypatch.setenv('DREAM_WORKSPACE_RECOVER_SESSION', 'saved-backend')
    resume = Mock(return_value={'history': {'events': [{'kind': 'user', 'data': 'restored request'}],
                                           'trimmed': False}, 'notices': ['Restored without replay.']})
    if recovery_error:
        resume.side_effect = ValueError('fixture missing session')
    monkeypatch.setattr(session_recovery, 'resume', resume)
    try:
        app._bind_workspace_state()
        resume.assert_called_once_with(app.engine, 'saved-backend')
        assert app._workspace_session_id == 'conversation-a'
        assert app.bus.workspace_state.workspace == str(app.workspace)
        snapshot = json.dumps(app.bus.conversation.snapshot())
        assert ('No work was replayed' if recovery_error else 'restored request') in snapshot
        app.engine.turn.assert_not_called()
    finally:
        app.bus.close_workspace_state()


@pytest.mark.asyncio
@pytest.mark.parametrize('shared', [False, True])
async def test_managed_startup_preserves_transport_and_does_not_cleanup_shared_engine(monkeypatch, tmp_path, shared):
    from dream.desktop import startup
    from dream.tui import app
    from dream.core import project_bootstrap
    fake = SimpleNamespace(run=AsyncMock())
    constructor = Mock(return_value=fake)
    cleanup = Mock(side_effect=AssertionError('managed session must not stop shared engine'))
    monkeypatch.setattr(app, 'App', constructor)
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, '_stop_loaded', cleanup)
    monkeypatch.setenv('DREAM_WORKSPACE_HOST', '1')
    await startup.run({'workspace': str(tmp_path), 'choice': {
        'kind': 'provider', 'provider': 'anthropic', 'shared_signin': shared}}, tmp_path / 'status.json')
    assert constructor.call_args.kwargs['shared_signin'] is shared
    fake.run.assert_awaited_once()
    cleanup.assert_not_called()


@pytest.mark.asyncio
async def test_managed_startup_rejects_loading_before_any_engine_action(monkeypatch, tmp_path):
    from dream.desktop import startup
    load = AsyncMock(side_effect=AssertionError('must not load'))
    monkeypatch.setattr(startup, '_load_local', load)
    monkeypatch.setenv('DREAM_WORKSPACE_HOST', '1')
    with pytest.raises(ValueError, match='attach'):
        await startup.run({'workspace': str(tmp_path), 'choice': {
            'kind': 'local', 'provider': 'machx'}}, tmp_path / 'status.json')
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_managed_local_attach_never_loads_or_stops_engine(monkeypatch, tmp_path):
    from dream.desktop import startup
    from dream.tui import app
    from dream.local import machx
    from dream.core import project_bootstrap
    fake = SimpleNamespace(run=AsyncMock())
    constructor = Mock(return_value=fake)
    load, cleanup = AsyncMock(), Mock()
    monkeypatch.setattr(app, 'App', constructor)
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(machx, 'served_model_id', lambda: 'fixture-running-model')
    monkeypatch.setattr(machx, 'served_model_path', lambda: None)
    monkeypatch.setattr(startup, '_load_local', load)
    monkeypatch.setattr(startup, '_stop_loaded', cleanup)
    monkeypatch.setenv('DREAM_WORKSPACE_HOST', '1')
    await startup.run({'workspace': str(tmp_path), 'choice': {
        'kind': 'attach', 'provider': 'machx', 'model': 'fixture-running-model'}}, tmp_path / 'status.json')
    assert constructor.call_args.kwargs['model'] == 'fixture-running-model'
    assert constructor.call_args.kwargs['shared_signin'] is False
    fake.run.assert_awaited_once()
    load.assert_not_awaited()
    cleanup.assert_not_called()
