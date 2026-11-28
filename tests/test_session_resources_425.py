"""Kernel leases and Engine transitions; fake providers only."""
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dream.desktop.session_resources import acquire_engine_user, engine_operation, engine_users_active


def test_shared_users_block_operations_until_last_release(tmp_path):
    root = tmp_path / 'leases'
    first = acquire_engine_user(root)
    second = acquire_engine_user(root)
    try:
        assert engine_users_active(root)
        with pytest.raises(ValueError, match='open conversation'):
            with engine_operation(root):
                pass
        first.close()
        assert engine_users_active(root)
        second.close()
        assert not engine_users_active(root)
        with engine_operation(root):
            with pytest.raises(ValueError, match='being changed'):
                acquire_engine_user(root)
    finally:
        first.close(); second.close()
    assert root.stat().st_mode & 0o077 == 0
    assert (root / 'engine.lock').stat().st_mode & 0o077 == 0


def test_the_owners_own_unload_goes_ahead_with_conversations_open(tmp_path):
    """DREAM-700: the sidebar's Unload model and Load model are the owner's own, confirmed actions. An open
    conversation does not refuse them; everything else is still refused, and two changes never run at once."""
    root = tmp_path / 'leases'
    conversation = acquire_engine_user(root)
    try:
        with pytest.raises(ValueError, match='open conversation'):
            with engine_operation(root):                       # a conversation ending, a load of its own: refused
                pass
        with engine_operation(root, by_owner=True):            # his Unload model: goes ahead
            assert engine_users_active(root)
            with pytest.raises(ValueError, match='being changed'):
                with engine_operation(root, by_owner=True):    # a second change at the same time: never
                    pass
            with pytest.raises(ValueError, match='being changed'):
                with engine_operation(root):
                    pass
        assert engine_users_active(root)                       # the conversation was not stopped
    finally:
        conversation.close()
    assert not engine_users_active(root)
    with engine_operation(root, by_owner=True):                # with none open it holds the engine as any change does
        with pytest.raises(ValueError, match='being changed'):
            acquire_engine_user(root)
    assert (root / 'engine-change.lock').stat().st_mode & 0o077 == 0


def test_unload_and_load_are_the_owners_actions(monkeypatch, tmp_path):
    """The sidebar's two commands run as the owner's; a conversation open on the model does not refuse the unload."""
    from dream import config
    from dream.desktop import startup
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    conversation = acquire_engine_user()
    try:
        monkeypatch.setattr(startup, '_unload_unleased', lambda: dict(stopped=True, model='fixture', message='Unloaded fixture.'))
        assert startup.unload() == dict(stopped=True, model='fixture', message='Unloaded fixture.')
        assert engine_users_active()                           # and the conversation is still open
    finally:
        conversation.close()


def test_process_death_releases_lease(tmp_path):
    root = tmp_path / 'leases'
    code = 'from dream.desktop.session_resources import acquire_engine_user; import sys; lease=acquire_engine_user(sys.argv[1]); print("ready",flush=True); sys.stdin.read()'
    proc = subprocess.Popen([sys.executable, '-c', code, str(root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline() == b'ready\n'
        assert engine_users_active(root)
        proc.kill(); proc.wait(timeout=3)
        assert not engine_users_active(root)
    finally:
        if proc.poll() is None:
            proc.kill(); proc.wait(timeout=3)
        proc.stdin.close(); proc.stdout.close()


@pytest.mark.parametrize('unsafe', ['symlink', 'hardlink', 'permissions', 'fifo'])
def test_unsafe_lease_files_refused(tmp_path, unsafe):
    root = tmp_path / 'leases'
    root.mkdir(mode=0o700)
    path = root / 'engine.lock'
    other = tmp_path / 'target'
    other.write_text('original'); other.chmod(0o600)
    if unsafe == 'symlink': path.symlink_to(other)
    elif unsafe == 'hardlink': os.link(other, path)
    elif unsafe == 'permissions': path.write_text(''); path.chmod(0o644)
    else: os.mkfifo(path, 0o600)
    with pytest.raises((OSError, ValueError)):
        acquire_engine_user(root)
    assert other.read_text() == 'original'


@pytest.fixture
def engine(tmp_path, monkeypatch):
    from dream.core import engine as mod
    monkeypatch.setattr(mod.config, 'DATA_DIR', tmp_path / 'data')
    e = mod.Engine(provider='machx', model='fixture-model', workspace=tmp_path)
    e._built_tools = {'tools': []}
    monkeypatch.setattr(e, '_system_prompt', lambda: 'fixture')
    monkeypatch.setattr('dream.core.subagents.local_subagents', lambda: {})
    yield e
    e._release_local_engine_lease()


async def test_engine_factory_acquires_before_backend_and_reuses_lease(engine, monkeypatch):
    from dream.core import engine as mod
    class Fake:
        def __init__(self, **kwargs):
            assert engine_users_active()
    monkeypatch.setattr(mod, 'OpenAICompatBackend', Fake)
    await engine._create_backend()
    lease = engine._local_engine_lease
    await engine._create_backend()
    assert engine._local_engine_lease is lease
    engine._release_local_engine_lease()
    assert not engine_users_active()


@pytest.mark.parametrize('fails', [False, True])
async def test_cleanup_releases_only_after_successful_disconnect(engine, monkeypatch, fails):
    from dream.core import engine as mod
    async def noop(*args, **kwargs): return []
    async def disconnect():
        assert engine_users_active()
        if fails: raise RuntimeError('fixture disconnect failure')
    engine._local_engine_lease = acquire_engine_user()
    engine.backend = SimpleNamespace(disconnect=disconnect)
    engine.store = None
    engine.bot = object()
    for name in ('_stop_tool_programs', '_deregister_persistent_mcp', '_stop_tool_bridge'):
        monkeypatch.setattr(engine, name, noop)
    monkeypatch.setattr(engine, '_log_stderr', lambda *_: None)
    await engine._cleanup()
    assert engine_users_active() is fails


@pytest.mark.parametrize('fails', [False, True])
async def test_handoff_retains_lease_on_rollback_releases_after_cloud_success(engine, monkeypatch, tmp_path, fails):
    from dream.core import engine as mod
    from dream.core.moe import MoeConfig
    from dream.memory.store import MemoryStore
    from dream.memory.working import WorkingMemory
    from dream.tools.context import ToolContext
    engine.store = MemoryStore(tmp_path / 'fixture.db')
    engine.store.start_session(engine.session_id)
    engine.working = WorkingMemory(engine.store, engine.session_id)
    engine.browser = object()
    engine._tool_context = ToolContext(engine.store, engine.working, engine.browser, engine.session_id, workspace=tmp_path)
    engine._started = True
    engine._assembled_system_prompt = 'fixture'
    engine._local_engine_lease = acquire_engine_user()
    async def disconnect(): assert engine_users_active()
    async def connect(): pass
    engine.backend = SimpleNamespace(disconnect=disconnect, connect=connect)
    async def replacement_connect():
        assert engine_users_active()
        if fails: raise RuntimeError('fixture connection failed')
    async def create():
        return SimpleNamespace(connect=replacement_connect, disconnect=disconnect)
    monkeypatch.setattr(engine, '_create_backend', create)
    try:
        if fails:
            with pytest.raises(RuntimeError, match='fixture connection failed'):
                await engine.configure_council(MoeConfig('openai', []), model='fixture-cloud')
            assert engine.provider.key == 'machx' and engine_users_active()
        else:
            await engine.configure_council(MoeConfig('openai', []), model='fixture-cloud')
            assert engine.provider.key == 'openai' and not engine_users_active()
    finally:
        engine.store.close()
