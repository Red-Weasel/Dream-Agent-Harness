"""Provider recovery runs on its owner task, retains identity and never asks a model."""
import asyncio
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.core.engine import Engine
from dream.gui.bus import EventBus
from dream.tui.app import App


class Connection:
    supports_reconnect = True
    connection_state = 'disconnected'
    provider_session_id = 'native-session'

    def __init__(self):
        self.calls = []

    async def reconnect(self, *, allow_fresh=False):
        self.calls.append((allow_fresh, asyncio.current_task()))
        self.connection_state = 'connected'
        return {'resumed': False, 'resume_requested': not allow_fresh,
                'provider_session_id': None if allow_fresh else self.provider_session_id,
                'message': 'Connection restored; no prompts replayed.'}


def engine(tmp_path):
    value = Engine.__new__(Engine)
    value.backend = Connection()
    value.provider = SimpleNamespace(key='anthropic', label='Claude')
    value.workspace, value.session_id, value.model = tmp_path, 'dream-session', 'same-model'
    value._started, value._handoff_unavailable, value._backend_available = True, None, True
    value.store = SimpleNamespace()
    return value


def app_for(value):
    app = App.__new__(App)
    app.engine, app.workspace, app.bus = value, value.workspace, EventBus()
    app._gui_prompts = asyncio.Queue()
    app._deferred_gui_prompt, app._active_loop, app._council_pending = None, None, None
    app._project_turn_generation = 0
    app.renderer = SimpleNamespace(console=Console(file=StringIO()), system=lambda message: None)
    app._studio_session_info = lambda: {'session_id': value.session_id}
    return app


async def test_engine_reconnect_preserves_conversation_repository_and_model(tmp_path):
    value = engine(tmp_path)
    original = value.backend
    result = await value.reconnect()
    assert original.calls == [(False, asyncio.current_task())]
    assert value.backend is original and value.session_id == 'dream-session'
    assert value.workspace == tmp_path and value.model == 'same-model'
    assert result['resume_requested'] and not result['resumed']
    assert result['session_id'] == 'dream-session' and result['prompt_replayed'] is False


@pytest.mark.parametrize('command,fresh', [('/reconnect', False), ('/restart', False), ('/reconnect fresh', True)])
async def test_terminal_commands_repair_without_creating_new_engine(tmp_path, command, fresh):
    value = engine(tmp_path)
    app = app_for(value)
    assert await app._command(command) is False
    assert value.backend.calls == [(fresh, asyncio.current_task())]
    assert app.engine is value


async def test_reconnect_rejects_queued_input_without_redirecting_it(tmp_path):
    value = engine(tmp_path)
    app = app_for(value)
    app._gui_prompts.put_nowait('Keep this pending task')
    with pytest.raises(ValueError, match='queued|finish'):
        await app._reconnect_provider()
    assert value.backend.calls == []
    assert app._gui_prompts.get_nowait() == 'Keep this pending task'


def test_bare_recovery_word_only_becomes_command_when_disconnected(tmp_path):
    value = engine(tmp_path)
    app = app_for(value)
    assert app._terminal_recovery_command('restart') == '/reconnect'
    assert app._terminal_recovery_command('RECONNECT') == '/reconnect'
    assert app._terminal_recovery_command('restart the build') == 'restart the build'
    value.backend.connection_state = 'connected'
    assert app._terminal_recovery_command('restart') == 'restart'


async def test_owner_control_rechecks_engine_before_reconnect(tmp_path):
    value = engine(tmp_path)
    app = app_for(value)
    request = SimpleNamespace(payload={'action': 'connection_reconnect', 'session_id': value.session_id,
        'fresh': False, '_source_engine': value, '_source_generation': 0},
        future=asyncio.get_running_loop().create_future())
    app.engine = engine(tmp_path)
    await app._execute_council_control(request)
    with pytest.raises(ValueError, match='changed|stale'):
        request.future.result()
    assert not value.backend.calls and not app.engine.backend.calls


async def test_http_control_queues_reconnect_onto_lifecycle_owner(tmp_path):
    value = engine(tmp_path)
    app = app_for(value)
    app._accepting_input = True
    caller = asyncio.create_task(app._runtime_control({
        'action': 'connection_reconnect', 'session_id': value.session_id, 'fresh': False}))
    try:
        request = await asyncio.wait_for(app._gui_prompts.get(), 2)
        assert not caller.done() and value.backend.calls == []
        await app._execute_council_control(request)
        report = await caller
        assert report['session_id'] == value.session_id
        assert value.backend.calls == [(False, asyncio.current_task())]
    finally:
        if not caller.done():
            caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)


async def test_engine_refuses_overlapping_reconnects(tmp_path):
    value = engine(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(**kwargs):
        entered.set()
        await release.wait()
        value.backend.connection_state = 'connected'
        return {'message': 'Restored', 'resumed': False}

    value.backend.reconnect = slow
    first = asyncio.create_task(value.reconnect())
    await entered.wait()
    try:
        with pytest.raises(RuntimeError, match='progress|busy|reconnect'):
            await value.reconnect()
    finally:
        release.set()
        await first
