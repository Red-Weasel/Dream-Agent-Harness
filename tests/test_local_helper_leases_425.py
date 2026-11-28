"""Direct local helpers share engine lifecycle leases; no real engine/model calls."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.core.local_helpers import LocalHelpers
from dream.desktop.session_resources import engine_operation, engine_users_active


class FakeHelper:
    def __init__(self):
        self.entered = asyncio.Event()
        self.finish = asyncio.Event()
        self.disconnect_fails = False
        self.connect_fails = False
        self.connect_cancelled = False
        self.closed = 0
        self.tasks = 0

    async def connect(self):
        assert engine_users_active()
        if self.connect_fails:
            raise RuntimeError('connect failed')
        if self.connect_cancelled:
            raise asyncio.CancelledError()

    async def disconnect(self):
        assert engine_users_active()
        if self.disconnect_fails:
            raise RuntimeError('cleanup uncertain')
        self.closed += 1

    def _begin_peer_turn(self): return 'fixture'
    def _end_peer_turn(self, scope): pass
    def _task_lanes(self): return 1

    async def _bounded_task(self, args, context, scope):
        self.tasks += 1
        self.entered.set()
        await self.finish.wait()
        return ('finished', False)


@pytest.fixture
def helper(tmp_path, monkeypatch):
    from dream import config
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    owner = LocalHelpers(tools=[], permission_cb=None, emit=None,
                         provider=SimpleNamespace(key='machx', base_url='fixture://local'))
    backend = FakeHelper()
    async def models(): return [{'id': 'fixture-model'}]
    monkeypatch.setattr(owner, '_served_models', models)
    monkeypatch.setattr(owner, '_helper', lambda model: backend)
    yield owner, backend
    # A retained uncertain lease is deliberately held to process exit in production.
    # Fixture cleanup owns these exact private leases and never an engine process.
    for _, lease in owner._owned_helpers.values():
        if lease is not None: lease.close()


async def test_helper_blocks_unload_until_confirmed_disconnect(helper):
    owner, backend = helper
    run = asyncio.create_task(owner.delegate([{'subagent_type': 'worker', 'prompt': 'fixture'}]))
    await asyncio.wait_for(backend.entered.wait(), 3)
    with pytest.raises(ValueError, match='open conversation'):
        with engine_operation(): pass
    backend.finish.set()
    result, failed = await run
    assert not failed and 'finished' in result
    assert backend.closed == 1 and not engine_users_active()
    assert owner._owned_helpers == {}


async def test_uncertain_disconnect_retains_lease_until_owner_close(helper):
    owner, backend = helper
    backend.finish.set()
    backend.disconnect_fails = True
    with pytest.raises(RuntimeError, match='uncertain'):
        await owner.delegate([{'subagent_type': 'worker', 'prompt': 'fixture'}])
    assert engine_users_active() and len(owner._owned_helpers) == 1
    backend.disconnect_fails = False
    await owner.close()
    assert backend.closed == 1 and backend.tasks == 1
    assert not engine_users_active()


@pytest.mark.parametrize('cancelled', [False, True])
async def test_failed_or_cancelled_connect_attempts_cleanup(helper, cancelled):
    owner, backend = helper
    backend.connect_fails = not cancelled
    backend.connect_cancelled = cancelled
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await owner.delegate([{'subagent_type': 'worker', 'prompt': 'fixture'}])
    else:
        _, failed = await owner.delegate([{'subagent_type': 'worker', 'prompt': 'fixture'}])
        assert failed
    assert backend.closed == 1 and backend.tasks == 0
    assert not engine_users_active()


async def test_malformed_task_never_acquires_lease(helper):
    owner, backend = helper
    _, failed = await owner.delegate([])
    assert failed and not engine_users_active()
    assert backend.tasks == 0 and backend.closed == 0
