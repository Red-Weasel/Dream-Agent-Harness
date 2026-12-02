"""Explicit account actions unlock before committing; background state never does."""
import asyncio

import pytest

from dream.core.signin.manager import SignIn
from dream.core.signin.store import MemoryStore, StoreUnavailable
from signin_fakes import ScriptedFlow, make_credential


def test_locked_status_is_distinct_from_signed_out(monkeypatch):
    from dream.bots.engines import sign_in_state
    from dream.core.signin import store as signin_store

    class Locked:
        def read(self, provider):
            raise signin_store.StoreLocked()

    monkeypatch.setattr(signin_store, 'default_store', Locked)
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    # The locked keyring is read for Grok here (it was Gemini); Gemini's state never reads the keyring at all.
    status = sign_in_state('grok')
    assert status['signed'] is False
    assert status['account'] == 'Keyring locked'
    assert 'saved sign-in' in status['reason']
    gemini = sign_in_state('gemini')
    assert gemini['signed'] is False and gemini['account'] == 'Not signed in'
    assert gemini['reason'] == "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."


class LockedStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.locked = True
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def unlock(self):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        self.locked = False

    def write(self, credential):
        if self.locked:
            raise StoreUnavailable('Keyring locked')
        super().write(credential)

    def delete(self, provider):
        if self.locked:
            raise StoreUnavailable('Keyring locked')
        super().delete(provider)


async def test_completed_login_unlocks_before_persisting_without_a_message():
    store, flow = LockedStore(), ScriptedFlow()
    manager = SignIn(store, {'codex': flow})
    try:
        login = await manager.start('codex')
        assert store.calls == 0
        flow.finish(login['login_id'], make_credential(expires_at=3600))
        await asyncio.wait_for(manager._logins[login['login_id']].task, 1)
        assert manager.status(login['login_id'])['state'] == 'connected'
        assert store.calls == 1 and store.read('codex') is not None
    finally:
        await manager.close()


async def test_explicit_signout_unlocks_before_delete():
    store = LockedStore()
    credential = make_credential(expires_at=3600)
    MemoryStore.write(store, credential)
    manager = SignIn(store, {})
    await manager.sign_out('codex')
    assert store.calls == 1 and store.read('codex') is None


@pytest.mark.parametrize('interruption', ['cancel', 'close', 'signout'])
async def test_unlock_wait_cannot_commit_a_cancelled_login(interruption):
    store, flow = LockedStore(), ScriptedFlow()
    store.release.clear()
    manager = SignIn(store, {'codex': flow})
    login = await manager.start('codex')
    flow.finish(login['login_id'], make_credential(expires_at=3600))
    try:
        await asyncio.wait_for(store.entered.wait(), 1)
        if interruption == 'cancel':
            await manager.cancel(login['login_id'])
        elif interruption == 'close':
            await manager.close()
        else:
            # The new explicit action may unlock; the old login must not save.
            change = asyncio.create_task(manager.sign_out('codex'))
            await asyncio.sleep(0)
            store.release.set()
            await asyncio.wait_for(change, 1)
        store.release.set()
        await asyncio.gather(manager._logins[login['login_id']].task, return_exceptions=True)
        assert store.read('codex') is None
        assert manager.status(login['login_id'])['state'] == 'error'
    finally:
        store.release.set()
        await manager.close()


async def test_dismissed_unlock_keeps_old_credentials_and_stops_login():
    class Dismissed(LockedStore):
        async def unlock(self):
            self.calls += 1
            raise StoreUnavailable('Keyring unlock cancelled')

    store, flow = Dismissed(), ScriptedFlow()
    old = make_credential(expires_at=1)
    MemoryStore.write(store, old)
    manager = SignIn(store, {'codex': flow})
    try:
        login = await manager.start('codex')
        flow.finish(login['login_id'], make_credential(expires_at=2))
        await asyncio.wait_for(manager._logins[login['login_id']].task, 1)
        assert store.calls == 1
        assert manager.status(login['login_id'])['state'] == 'error'
        assert store.read('codex') == old
    finally:
        await manager.close()
