"""Expired ChatGPT bearer recovery with synthetic credentials and intercepted HTTP only."""
import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from dream.core.backends.openai_compat import OpenAICompatBackend, _RequestFailed
from dream.core.backends.transports import base
from dream.core.backends.transports.codex import CodexResponsesTransport
from dream.core.providers import PROVIDERS
from dream.core.signin.credentials import Credentials, SignedOut
from dream.core.signin.oauth import Transient
from dream.core.signin.store import MemoryStore
from signin_fakes import ScriptedFlow, make_credential

PAYLOAD = {'model': 'fixture-model', 'messages': [{'role': 'user', 'content': 'Hello'}]}


def credential_fixture(tmp_path):
    store, flow = MemoryStore(), ScriptedFlow()
    old = make_credential(expires_at=999999, account='fixture-account')
    store.write(old)
    creds = Credentials('codex', store, flow, clock=lambda: 1000, lock_dir=tmp_path / 'locks')
    return creds, store, flow, old


def success():
    events = [
        {'type': 'response.created', 'response': {'id': 'fixture-response'}},
        {'type': 'response.output_item.added', 'output_index': 0, 'item': {'id': 'msg', 'type': 'message'}},
        {'type': 'response.output_text.delta', 'output_index': 0, 'delta': 'Hello'},
        {'type': 'response.completed', 'response': {'id': 'fixture-response', 'status': 'completed', 'output': []}},
    ]
    return httpx.Response(200, text=''.join('data: ' + json.dumps(event) + '\n\n' for event in events))


def expired():
    return httpx.Response(401, json={'error': {'code': 'token_expired', 'message': 'Fixture token expired'}})


def backend_for(creds, monkeypatch, handler, *, limit=8):
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handler))
    transport = CodexResponsesTransport(credentials=creds, session_id='fixture', model_card={'id': 'fixture-model'},
                                        base_url='https://provider.invalid')
    backend = OpenAICompatBackend(provider=replace(PROVIDERS['codex'], kind='openai'), model='fixture-model',
        system_prompt='Fixture', tools=[], permission_cb=None, transport=transport, http_request_limit=limit)
    return backend


async def request(backend, mode):
    if mode == 'post':
        return (await backend._post_retry(dict(PAYLOAD))).json()
    async with backend._stream_uncoordinated(dict(PAYLOAD)) as response:
        return [line async for line in response.aiter_lines()]


async def test_manual_refresh_forces_fresh_token_despite_future_saved_expiry(tmp_path):
    creds, store, flow, old = credential_fixture(tmp_path)
    assert await creds.current() == old
    fresh = await creds.refresh()
    assert fresh.access != old.access
    assert store.read('codex') == fresh
    assert len(flow.refreshed) == 1


@pytest.mark.parametrize('mode', ['stream', 'post'])
async def test_expired_bearer_recovers_once_in_counted_backend_loop(tmp_path, monkeypatch, mode):
    creds, store, flow, old = credential_fixture(tmp_path)
    sent = []
    def handler(req):
        sent.append(req.headers['authorization'])
        return expired() if len(sent) == 1 else success()
    backend = backend_for(creds, monkeypatch, handler)
    try:
        result = await request(backend, mode)
        assert 'Hello' in str(result)
        assert len(sent) == backend._http_requests_started == 2
        assert sent[0] != sent[1]
        assert len(flow.refreshed) == 1
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
@pytest.mark.parametrize('status,code', [(401, 'unauthorized'), (403, 'token_expired'), (401, 'usage_limit_reached')])
async def test_other_refusals_never_refresh(tmp_path, monkeypatch, mode, status, code):
    creds, store, flow, old = credential_fixture(tmp_path)
    backend = backend_for(creds, monkeypatch, lambda req: httpx.Response(status, json={'error': {'code': code}}))
    try:
        with pytest.raises(_RequestFailed):
            await request(backend, mode)
        assert not flow.refreshed
        assert backend._http_requests_started == 1
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
@pytest.mark.parametrize('same_bearer', [False, True])
async def test_persistent_rejection_is_bounded_and_requires_changed_bearer(tmp_path, monkeypatch, mode, same_bearer):
    creds, store, flow, old = credential_fixture(tmp_path)
    if same_bearer:
        flow.refresh_script = replace(old, expires_at=old.expires_at + 3600)
    backend = backend_for(creds, monkeypatch, lambda req: expired())
    try:
        with pytest.raises(_RequestFailed):
            await request(backend, mode)
        assert len(flow.refreshed) == 1
        assert backend._http_requests_started == (1 if same_bearer else 2)
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
async def test_budget_prevents_refresh_and_resend(tmp_path, monkeypatch, mode):
    creds, store, flow, old = credential_fixture(tmp_path)
    backend = backend_for(creds, monkeypatch, lambda req: expired(), limit=1)
    try:
        with pytest.raises(_RequestFailed) as error:
            await request(backend, mode)
        assert error.value.code == 'http_request_limit'
        assert backend._http_requests_started == 1
        assert not flow.refreshed
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
async def test_transient_refresh_failure_preserves_credentials(tmp_path, monkeypatch, mode):
    creds, store, flow, old = credential_fixture(tmp_path)
    flow.refresh_script = Transient('Fixture temporary failure')
    backend = backend_for(creds, monkeypatch, lambda req: expired())
    try:
        with pytest.raises(Transient, match='Fixture temporary'):
            await request(backend, mode)
        assert store.read('codex') == old
        assert backend._http_requests_started == 1
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
@pytest.mark.parametrize('change', ['signout', 'other-account'])
async def test_owner_change_during_refresh_never_replays_old_prompt(tmp_path, monkeypatch, mode, change):
    creds, store, flow, old = credential_fixture(tmp_path)
    newer = make_credential(expires_at=999999, account='different-account')
    def mutate():
        if change == 'signout':
            store.delete('codex')
        else:
            store.write(newer)
    flow.before_refresh = mutate
    backend = backend_for(creds, monkeypatch, lambda req: expired())
    try:
        with pytest.raises(SignedOut):
            await request(backend, mode)
        assert backend._http_requests_started == 1
        assert store.read('codex') == (None if change == 'signout' else newer)
    finally:
        await backend._transport.aclose()


async def test_overlapping_rejected_callers_share_one_refresh_across_credentials(tmp_path):
    creds, store, flow, old = credential_fixture(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = flow.refresh
    async def gated(credential):
        entered.set()
        await release.wait()
        return await original(credential)
    flow.refresh = gated
    other = Credentials('codex', store, flow, clock=lambda: 1000, lock_dir=tmp_path / 'locks')
    first = asyncio.create_task(creds.refresh_rejected(old.access))
    await entered.wait()
    second = asyncio.create_task(other.refresh_rejected(old.access))
    await asyncio.sleep(0)
    release.set()
    one, two = await asyncio.gather(first, second)
    assert one == two == store.read('codex')
    assert one.access != old.access
    assert len(flow.refreshed) == 1


@pytest.mark.parametrize('operation', ['refresh', 'rejected'])
async def test_pending_owner_intent_fences_refresh_even_before_store_changes(tmp_path, operation):
    from dream.core.signin.credentials import intent_guard, new_claim
    creds, store, flow, old = credential_fixture(tmp_path)
    original = flow.refresh
    async def change_intent(credential):
        async with intent_guard('codex', directory=tmp_path / 'locks') as fd:
            new_claim('codex', fd)
        return await original(credential)
    flow.refresh = change_intent
    with pytest.raises(SignedOut, match='sign-in changed'):
        await (creds.refresh() if operation == 'refresh' else creds.refresh_rejected(old.access))
    assert store.read('codex') == old


@pytest.mark.parametrize('mode', ['stream', 'post'])
async def test_stop_during_refresh_cancels_and_never_resends(tmp_path, monkeypatch, mode):
    creds, store, flow, old = credential_fixture(tmp_path)
    entered, cancelled = asyncio.Event(), asyncio.Event()
    async def waiting(credential):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    flow.refresh = waiting
    backend = backend_for(creds, monkeypatch, lambda req: expired())
    task = asyncio.create_task(request(backend, mode))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await backend.interrupt()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert cancelled.is_set()
        assert store.read('codex') == old
        assert backend._http_requests_started == 1
    finally:
        task.cancel()
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
@pytest.mark.parametrize('partial', [False, True])
async def test_accepted_stream_error_never_refreshes_or_replays(tmp_path, monkeypatch, mode, partial):
    creds, store, flow, old = credential_fixture(tmp_path)
    content = success().text if partial else ''
    if partial:
        content = content[:content.index('data: {"type": "response.completed"')]
    content += 'data: ' + json.dumps({'type': 'error', 'code': 'token_expired', 'message': 'Fixture expiry'}) + '\n\n'
    backend = backend_for(creds, monkeypatch, lambda req: httpx.Response(200, text=content))
    try:
        if mode == 'post':
            with pytest.raises(Exception, match='Fixture expiry'):
                await request(backend, mode)
        else:
            result = await request(backend, mode)
            assert 'token_expired' in str(result)
            assert ('Hello' in str(result)) == partial
        assert backend._http_requests_started == 1
        assert not flow.refreshed
    finally:
        await backend._transport.aclose()


async def test_rejected_error_body_redacts_registered_credentials(tmp_path, monkeypatch):
    creds, store, flow, old = credential_fixture(tmp_path)
    flow.refresh_script = old
    body = {'error': {'code': 'token_expired', 'message': f'Fixture echo {old.access} {old.refresh}'}}
    backend = backend_for(creds, monkeypatch, lambda req: httpx.Response(401, json=body))
    try:
        with pytest.raises(_RequestFailed) as error:
            await request(backend, 'stream')
        assert old.access not in str(error.value)
        assert old.refresh not in str(error.value)
        assert 'token_expired' in str(error.value)
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
async def test_each_attempt_is_inspected_with_actual_http_status(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    from dream.core import context_inspection
    from dream.core.backends import openai_compat
    creds, store, flow, old = credential_fixture(tmp_path)
    journal = context_inspection.Journal()
    monkeypatch.setattr(context_inspection, 'JOURNAL', journal)
    monkeypatch.setattr(openai_compat, '_bound_context', lambda: SimpleNamespace(session_id='fixture-auth'))
    sent = []
    def handler(req):
        sent.append(req)
        return expired() if len(sent) == 1 else success()
    backend = backend_for(creds, monkeypatch, handler)
    try:
        await request(backend, mode)
        records = journal.list('fixture-auth')
        assert [record['http_status'] for record in records] == [200, 401]
        assert len({record['request_id'] for record in records}) == 2
        assert records[1]['status'] == 'refused'
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('mode', ['stream', 'post'])
async def test_account_change_after_refresh_before_resend_is_fenced(tmp_path, monkeypatch, mode):
    creds, store, flow, old = credential_fixture(tmp_path)
    newer = make_credential(expires_at=999999, account='different-account')
    backend = backend_for(creds, monkeypatch, lambda req: expired())
    original = backend._recover_request_auth
    async def switch_after(*args, **kwargs):
        retry = await original(*args, **kwargs)
        store.write(newer)
        return retry
    monkeypatch.setattr(backend, '_recover_request_auth', switch_after)
    sent = []
    def handler(req):
        sent.append(req)
        return expired()
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handler))
    try:
        with pytest.raises(SignedOut, match='account changed'):
            await request(backend, mode)
        assert len(sent) == 1
        assert store.read('codex') == newer
    finally:
        await backend._transport.aclose()


async def test_overlapping_requests_keep_rejected_account_request_local(tmp_path, monkeypatch):
    creds, store, flow, old = credential_fixture(tmp_path)
    first_sent, second_sent = asyncio.Event(), asyncio.Event()
    newer = make_credential(expires_at=999999, account='other-account')
    sent_accounts = []
    async def handler(req):
        sent_accounts.append(req.headers['chatgpt-account-id'])
        if len(sent_accounts) == 1:
            first_sent.set()
            await second_sent.wait()
            return expired()
        if len(sent_accounts) == 2:
            second_sent.set()
            return expired()
        return success()
    backend = backend_for(creds, monkeypatch, handler)
    first = asyncio.create_task(request(backend, 'post'))
    try:
        await asyncio.wait_for(first_sent.wait(), 2)
        store.write(newer)
        second = asyncio.create_task(request(backend, 'post'))
        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 3)
        assert isinstance(results[0], SignedOut)
        assert isinstance(results[1], dict)
        assert sent_accounts == ['fixture-account', 'other-account', 'other-account']
        assert len(flow.refreshed) == 1
    finally:
        first.cancel()
        await backend._transport.aclose()


@pytest.mark.parametrize('bad', ['', None, 5])
async def test_malformed_rejected_identity_is_rejected_without_refresh(tmp_path, bad):
    creds, store, flow, old = credential_fixture(tmp_path)
    with pytest.raises(ValueError):
        await creds.refresh_rejected(bad)
    assert store.read('codex') == old
    assert not flow.refreshed


async def test_signed_out_manual_refresh_stays_signed_out(tmp_path):
    creds, store, flow, old = credential_fixture(tmp_path)
    store.delete('codex')
    with pytest.raises(SignedOut):
        await creds.refresh()
    assert not flow.refreshed
    assert store.read('codex') is None


@pytest.mark.parametrize('mode', ['stream', 'post'])
@pytest.mark.parametrize('phase', ['before-refresh', 'after-refresh'])
async def test_owner_intent_fences_request_before_store_changes(tmp_path, monkeypatch, mode, phase):
    from dream.core.signin.credentials import intent_guard, new_claim
    creds, store, flow, old = credential_fixture(tmp_path)
    sent = []
    async def claim():
        async with intent_guard('codex', directory=tmp_path / 'locks') as fd:
            new_claim('codex', fd)
    async def handler(req):
        sent.append(req)
        if phase == 'before-refresh':
            await claim()
        return expired()
    backend = backend_for(creds, monkeypatch, handler)
    if phase == 'after-refresh':
        original = backend._recover_request_auth
        async def claim_after(*args, **kwargs):
            retry = await original(*args, **kwargs)
            await claim()  # pending signout or same-account login, still the same stored account
            return retry
        monkeypatch.setattr(backend, '_recover_request_auth', claim_after)
    try:
        with pytest.raises(SignedOut, match='sign-in changed'):
            await request(backend, mode)
        assert len(sent) == 1
        assert len(flow.refreshed) == (0 if phase == 'before-refresh' else 1)
        assert store.read('codex').account == old.account
    finally:
        await backend._transport.aclose()
