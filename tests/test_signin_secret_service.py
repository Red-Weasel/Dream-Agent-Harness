"""Provider keyring access through real SecretStorage objects and a synthetic bus.

No call reaches the desktop session bus, stored credentials or a native prompt.
"""
import asyncio
import sys
import threading
from types import SimpleNamespace

import pytest

from dream.core.signin import store

ENTRY = store.Credential('gemini', 'fixture-access', 'fixture-refresh', 123)


@pytest.fixture
def vault(monkeypatch):
    import secretstorage
    from secretstorage import collection, item, util
    from secretstorage.exceptions import ItemNotFoundException, LockedException

    state = SimpleNamespace(locked=False, item_locked=False, missing=False,
                            items={}, calls=[], forbidden=[], connections=[],
                            prompt=False, relock=None, dismiss=False,
                            unlock_entered=threading.Event(), unlock_release=threading.Event())
    state.unlock_release.set()

    class Bus:
        closed = False
        def close(self):
            self.closed = True

    def connect():
        bus = Bus()
        state.connections.append(bus)
        return bus

    class Address:
        def __init__(self, path, interface, connection):
            self.path = path
        def get_property(self, name):
            state.calls.append((self.path, name))
            if state.missing:
                raise ItemNotFoundException('fixture missing')
            if name == 'Label':
                return 'fixture'
            if name == 'Locked':
                return state.locked or (self.path == '/item' and state.item_locked)
            raise AssertionError(name)
        def call(self, method, signature, *args):
            state.calls.append((self.path, method, args))
            if state.relock == method:
                state.locked = True
                raise LockedException('fixture relock')
            if method == 'SearchItems':
                return (['/item'] if tuple(sorted(args[0].items())) in state.items else [],)
            if method == 'GetSecret':
                return (('/session', b'', next(iter(state.items.values())).encode(), 'text/plain'),)
            if method == 'CreateItem':
                if state.prompt:
                    return '/', '/prompt'
                attrs = args[0]['org.freedesktop.Secret.Item.Attributes'][1]
                attrs = {k: v for k, v in attrs.items() if k != 'application'}
                state.items[tuple(sorted(attrs.items()))] = args[1][2].decode()
                return '/item', '/'
            if method == 'Delete':
                if state.prompt:
                    return ('/prompt',)
                state.items.clear()
                return ('/',)
            if method == 'Unlock':
                state.unlock_entered.set()
                assert state.unlock_release.wait(3)
                if not state.dismiss:
                    state.locked = False
                return ([], '/prompt') if state.dismiss else ([args[0][0]], '/')
            if method == 'Dismiss':
                return ()
            raise AssertionError(method)

    class Backend:
        __module__ = 'keyring.backends.SecretService'
        preferred_collection = '/configured/vault'
        appid = 'fixture-app'
        def _query(self, service, username, **extra):
            return dict(service=service, username=username, **extra)

    def forbidden(*args, **kwargs):
        state.forbidden.append('prompting convenience API')
        raise AssertionError('Passive access attempted prompting API')

    backend = Backend()
    ring = SimpleNamespace(get_keyring=lambda: backend, get_password=forbidden,
                           set_password=forbidden, delete_password=forbidden)
    monkeypatch.setitem(sys.modules, 'keyring', ring)
    monkeypatch.setattr(secretstorage, 'dbus_init', connect)
    monkeypatch.setattr(secretstorage, 'get_default_collection', forbidden)
    monkeypatch.setattr(collection, 'DBusAddressWrapper', Address)
    monkeypatch.setattr(item, 'DBusAddressWrapper', Address)
    monkeypatch.setattr(util, 'DBusAddressWrapper', Address)
    monkeypatch.setattr(collection, 'exec_prompt', forbidden)
    monkeypatch.setattr(item, 'exec_prompt', forbidden)
    monkeypatch.setattr(util, 'exec_prompt', lambda *a, **k: (True, ('ao', [])))
    session = SimpleNamespace(object_path='/session', encrypted=False)
    monkeypatch.setattr(item, 'open_session', lambda bus: session)
    monkeypatch.setattr(util, 'open_session', lambda bus: session)
    state.backend = backend
    state.ring = ring
    yield state
    assert not state.forbidden
    assert all(bus.closed for bus in state.connections)


def test_locked_startup_and_repeated_sweeps_never_prompt(vault):
    vault.locked = True
    for _ in range(3):
        for provider in ('anthropic', 'codex', 'grok', 'gemini', 'copilot'):
            with pytest.raises(store.StoreUnavailable):
                store.KeyringStore().read(provider)
    assert not vault.forbidden
    assert all(call[1] != 'Unlock' for call in vault.calls)


def test_passive_roundtrip_preserves_exact_namespace_and_collection(vault):
    keyring = store.KeyringStore()
    assert keyring.read('gemini') is None
    keyring.write(ENTRY)
    assert keyring.read('gemini') == ENTRY
    assert keyring.read('codex') is None
    keyring.delete('gemini')
    keyring.delete('gemini')
    assert keyring.read('gemini') is None
    assert all(path in ('/configured/vault', '/item') for path, *_ in vault.calls)
    assert not vault.items


@pytest.mark.parametrize('operation', ['read', 'write', 'delete'])
def test_locked_operations_distinguish_locked_from_absent(vault, operation):
    vault.locked = True
    with pytest.raises(store.StoreLocked):
        getattr(store.KeyringStore(), operation)(ENTRY if operation == 'write' else 'gemini')


@pytest.mark.parametrize('method,operation', [('SearchItems', 'read'), ('GetSecret', 'read'),
                                           ('CreateItem', 'write'), ('Delete', 'delete')])
def test_relock_race_refuses_without_unlock(vault, method, operation):
    store.KeyringStore().write(ENTRY)
    vault.relock = method
    with pytest.raises(store.StoreLocked):
        getattr(store.KeyringStore(), operation)(ENTRY if operation == 'write' else 'gemini')
    assert all(call[1] != 'Unlock' for call in vault.calls)


@pytest.mark.parametrize('operation', ['write', 'delete'])
def test_returned_mutation_prompt_is_never_executed(vault, operation):
    store.KeyringStore().write(ENTRY)
    vault.prompt = True
    with pytest.raises(store.StoreLocked):
        getattr(store.KeyringStore(), operation)(ENTRY if operation == 'write' else 'gemini')
    assert vault.items  # No successful mutation or automatic replay.


def test_item_lock_and_missing_collection_never_prompt_or_create(vault):
    store.KeyringStore().write(ENTRY)
    vault.item_locked = True
    with pytest.raises(store.StoreLocked):
        store.KeyringStore().read('gemini')
    vault.missing = True
    with pytest.raises(store.StoreUnavailable):
        store.KeyringStore().write(ENTRY)


async def test_explicit_unlock_shared_across_stores_and_waiter_cancellation(vault):
    vault.locked = True
    vault.unlock_release.clear()
    first = asyncio.create_task(store.KeyringStore().unlock())
    assert await asyncio.to_thread(vault.unlock_entered.wait, 2)
    second = asyncio.create_task(store.KeyringStore().unlock())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    third = asyncio.create_task(store.KeyringStore().unlock())
    await asyncio.sleep(0)
    assert sum(call[1] == 'Unlock' for call in vault.calls) == 1
    vault.unlock_release.set()
    await asyncio.gather(second, third)
    assert not vault.locked
    assert sum(call[1] == 'Unlock' for call in vault.calls) == 1


async def test_cancelled_unlock_and_later_passive_sweeps_do_not_prompt(vault):
    vault.locked = True
    vault.dismiss = True
    with pytest.raises(store.StoreLocked):
        await store.KeyringStore().unlock()
    for _ in range(3):
        with pytest.raises(store.StoreLocked):
            store.KeyringStore().read('gemini')
    assert sum(call[1] == 'Unlock' for call in vault.calls) == 1
    vault.locked = False  # The user unlocked the vault in another application.
    assert store.KeyringStore().read('gemini') is None


async def test_explicit_unlock_missing_collection_does_not_create(vault):
    vault.missing = True
    with pytest.raises(store.StoreUnavailable):
        await store.KeyringStore().unlock()
    assert all(call[1] != 'Unlock' for call in vault.calls)


async def test_explicit_prompt_timeout_requests_dismissal(vault, monkeypatch):
    from secretstorage import util
    vault.locked = True
    vault.dismiss = True

    def expired(*args, **kwargs):
        assert kwargs['timeout'] == 120
        raise TimeoutError('fixture timeout')

    monkeypatch.setattr(util, 'exec_prompt', expired)
    with pytest.raises(store.StoreUnavailable):
        await store.KeyringStore().unlock()
    assert sum(call[1] == 'Dismiss' for call in vault.calls) == 1
    assert vault.locked


def test_default_alias_and_backend_query_scheme_are_preserved(vault):
    from secretstorage.collection import DEFAULT_COLLECTION
    del type(vault.backend).preferred_collection
    vault.backend._query = lambda service, username, **extra: dict(
        service_name=service, account_name=username, **extra)
    keyring = store.KeyringStore()
    keyring.write(ENTRY)
    assert keyring.read('gemini') == ENTRY
    assert (('account_name', 'signin:gemini'), ('service_name', 'dream')) in vault.items
    assert all(path in (DEFAULT_COLLECTION, '/item') for path, *_ in vault.calls)


async def test_memory_unlock_is_noop():
    memory = store.MemoryStore()
    memory.write(ENTRY)
    await memory.unlock()
    assert memory.read('gemini') == ENTRY


async def test_failed_unlock_worker_start_does_not_leave_attempt_pending(vault, monkeypatch):
    original_start = threading.Thread.start

    def refused_start(self):
        raise RuntimeError('fixture thread limit')

    monkeypatch.setattr(threading.Thread, 'start', refused_start)
    with pytest.raises(store.StoreUnavailable):
        await store.KeyringStore().unlock()
    monkeypatch.setattr(threading.Thread, 'start', original_start)
    await store.KeyringStore().unlock()
    assert not vault.locked
