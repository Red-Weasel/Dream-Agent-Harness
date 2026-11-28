"""Explicit owner refresh uses fake credentials and never starts Bot work."""
import asyncio
import json

import httpx
import pytest

from dream.bots.server import BotsServer
from dream.core.signin.manager import SignIn
from dream.core.signin.oauth import Retired, SignInFailed, Transient
from dream.core.signin.store import MemoryStore
from dream.gui.accounts import StudioAccounts
from signin_fakes import ScriptedFlow, make_credential
from test_studio_accounts import key_store as _key_store

key_store = _key_store


async def test_explicit_refresh_rotates_fresh_saved_tokens_without_login():
    store = MemoryStore()
    old = make_credential('codex', expires_at=9999999999)
    store.write(old)
    flow = ScriptedFlow()
    manager = SignIn(store, {'codex': flow})
    result = await manager.refresh('codex')
    assert flow.refreshed == [old]
    assert store.read('codex').access != old.access
    assert result == {'message': 'ChatGPT sign-in refreshed. Interrupted work remains paused.'}
    assert not flow.waits
    assert all(value not in json.dumps(result) for value in (old.access, old.refresh, old.account))
    await manager.close()


@pytest.mark.parametrize('failure,kept', [(Transient('sensitive details'), True),
                                        (Retired('invalid_grant'), False)])
async def test_refresh_failure_is_safe_and_offers_relogin(failure, kept):
    store = MemoryStore()
    old = make_credential('codex', expires_at=9999999999)
    store.write(old)
    manager = SignIn(store, {'codex': ScriptedFlow(refresh=failure)})
    with pytest.raises(SignInFailed, match='Sign in again') as caught:
        await manager.refresh('codex')
    assert 'sensitive details' not in str(caught.value)
    assert (store.read('codex') is not None) is kept
    await manager.close()


async def test_close_cancels_manual_refresh_before_store_publication():
    store = MemoryStore()
    old = make_credential('codex', expires_at=9999999999)
    store.write(old)
    entered = asyncio.Event()
    class Waiting(ScriptedFlow):
        async def refresh(self, value):
            entered.set()
            await asyncio.Event().wait()
    manager = SignIn(store, {'codex': Waiting()})
    task = asyncio.create_task(manager.refresh('codex'))
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(manager.close(), 1)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.read('codex') == old
    with pytest.raises(SignInFailed):
        await manager.refresh('codex')


async def test_shared_accounts_refresh_calls_same_saved_store(key_store):
    store = MemoryStore()
    old = make_credential('codex', expires_at=9999999999)
    store.write(old)
    flow = ScriptedFlow()
    service = StudioAccounts(store=store, key_store=key_store[0], flows={'codex': flow})
    assert (await service.snapshot())['accounts'][1]['status'] == 'signed_in'
    assert not flow.refreshed
    result = await service.control({'action': 'signin_refresh', 'provider': 'codex'})
    assert flow.refreshed == [old] and store.read('codex') != old
    assert result['message'] == 'ChatGPT sign-in refreshed. Interrupted work remains paused.'
    with pytest.raises(ValueError):
        await service.control({'action': 'signin_refresh', 'provider': 'codex', 'token': 'fixture'})
    assert len(flow.refreshed) == 1
    await service.close()


async def test_bots_refresh_is_owner_only_strict_and_does_not_dispatch():
    actions, refreshed = [], []
    server = BotsServer(state_provider=lambda: {}, on_act=actions.append)
    class Manager:
        async def refresh(self, provider):
            refreshed.append(provider)
            return {'message': 'Refreshed. Interrupted work remains paused.'}
        async def close(self):
            pass
    server.signin = Manager()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                               base_url='http://127.0.0.1:12345') as client:
        body = {'type': 'signin-refresh', 'p': {'engine': 'codex'}}
        headers = {'X-Dream-Token': server.token}
        assert (await client.post('/api/act', json=body)).status_code == 401
        assert (await client.post('/api/act', headers={**headers, 'Origin': 'https://other.invalid'}, json=body)).status_code == 403
        assert not refreshed and not actions
        assert (await client.post('/api/act', headers=headers, json={**body, 'p': {'engine': 'codex', 'token': 'fixture'}})).status_code == 400
        response = await client.post('/api/act', headers=headers, json=body)
        assert response.status_code == 200 and response.json()['ok']
        assert refreshed == ['codex'] and not actions
    await server.stop()


async def test_studio_refresh_failure_has_safe_relogin_route_without_secret_echo():
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    class Accounts:
        calls = 0
        async def control(self, payload):
            self.calls += 1
            raise ValueError('fixture-private-token in untrusted exception')
        async def close(self):
            pass
    service = Accounts()
    server = StudioServer(EventBus())
    server._studio_accounts = service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                               base_url='http://127.0.0.1') as client:
        body = {'action': 'signin_refresh', 'provider': 'codex'}
        headers = {'X-Dream-Token': server.token}
        assert (await client.post('/api/accounts', json=body)).status_code == 401
        assert (await client.post('/api/accounts', headers={**headers, 'Origin': 'https://other.invalid'}, json=body)).status_code == 403
        assert not service.calls
        result = await client.post('/api/accounts', headers=headers, json=body)
        assert result.status_code == 400 and 'Sign in again' in result.json()['error']
        assert 'fixture-private-token' not in result.text and 'untrusted' not in result.text
        assert result.headers['cache-control'] == 'no-store'
    await server.stop()
