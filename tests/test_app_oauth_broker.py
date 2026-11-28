"""Owner OAuth broker with real private callback sockets and synthetic grants."""
import asyncio
from dataclasses import replace
import hashlib
import base64
import json
import fcntl
import os
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from dream.core.app_oauth_discovery import DiscoveryResult
from dream.core.app_oauth_http import HTTPResult
from test_app_oauth_store_integration import grant_fixture, FileKeyring


class OAuthHTTP:
    def __init__(self):
        self.calls = []
        self.token_response = {'token_type': 'Bearer', 'access_token': 'broker-fixture-access',
                               'refresh_token': 'broker-fixture-refresh', 'expires_in': 3600}
        self.error = None

    async def post(self, url, *, role, resource_url, authorize, fields=None, json_body=None):
        await authorize()
        self.calls.append((url, role, resource_url, fields, json_body))
        if self.error:
            raise self.error
        if role == 'registration':
            response = {**json_body, 'client_id': 'registered-fixture-client'}
        else:
            response = self.token_response
        return HTTPResult(200, (('content-type', 'application/json'),), json.dumps(response).encode())


@pytest.fixture
def broker_fixture(grant_fixture):
    from dream.core.app_oauth_broker import AppOAuthBroker
    from dream.core.app_oauth_store import GrantStore
    source, bound, descriptor, path, keyring = grant_fixture
    descriptor = replace(descriptor, authorization_response_iss_parameter_supported=True)
    store = GrantStore(path, keyring=FileKeyring(keyring))
    http = OAuthHTTP()
    published = []

    async def discover(identifier, revision, *, issuer_id=None):
        return DiscoveryResult(descriptor, 'resource.example.invalid', descriptor.scopes, ())

    async def publish(preparation, original, current):
        from dream.core.app_oauth_connections import publish_authorization
        assert current() and original is descriptor._bound
        result = await publish_authorization(preparation, original, current, store=store)
        published.append(preparation.oauth_ref)
        return result

    broker = AppOAuthBroker(store, publish, http=http, discover=discover)
    return broker, store, http, descriptor, published, source


async def wait_state(broker, identifier, states):
    async with asyncio.timeout(3):
        while True:
            result = broker.status(identifier)
            if result['state'] in states:
                return result
            await asyncio.sleep(.002)


async def begin(fixture, **kwargs):
    broker, _, _, descriptor, _, _ = fixture
    result = await broker.start('grant-fixture', descriptor._bound['revision'],
                                client_id='fixture-client', **kwargs)
    return await wait_state(broker, result['id'], {'authorizing', 'error'})


async def authorize(status, *, issuer, code='fixture-code'):
    query = parse_qs(urlsplit(status['authorization_url']).query)
    callback = urlsplit(query['redirect_uri'][0])
    reader, writer = await asyncio.open_connection(callback.hostname, callback.port)
    target = callback.path + '?' + urlencode({'state': query['state'][0], 'iss': issuer, 'code': code})
    writer.write(f'GET {target} HTTP/1.1\r\nHost: {callback.netloc}\r\nConnection: close\r\n\r\n'.encode())
    await writer.drain()
    try:
        return await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


async def test_callback_exchange_publishes_before_connected(broker_fixture):
    broker, store, http, descriptor, published, source = broker_fixture
    try:
        status = await begin(broker_fixture)
        assert status['state'] == 'authorizing' and not published
        query = parse_qs(urlsplit(status['authorization_url']).query)
        assert query['resource'] == [descriptor.resource]
        assert query['scope'] == ['read write'] and query['code_challenge_method'] == ['S256']
        assert 'code_verifier' not in query
        assert (await authorize(status, issuer=descriptor.issuer)).startswith(b'HTTP/1.1 200')
        done = await wait_state(broker, status['id'], {'connected', 'error'})
        assert done['state'] == 'connected' and len(published) == 1
        lease = await store.read_tokens(published[0])
        assert lease.access_token == 'broker-fixture-access'
        _, role, resource, fields, _ = http.calls[0]
        assert role == 'token' and resource == descriptor.resource
        assert fields['resource'] == descriptor.resource and fields['code'] == 'fixture-code'
        expected = base64.urlsafe_b64encode(hashlib.sha256(fields['code_verifier'].encode()).digest()).rstrip(b'=').decode()
        assert expected == query['code_challenge'][0]
        assert fields['client_id'] == 'fixture-client' and fields['redirect_uri'] == query['redirect_uri'][0]
        assert 'broker-fixture-access' not in source.read_text() + json.dumps(done) + repr(broker)
        assert 'fixture-code' not in json.dumps(done) + repr(broker)
    finally:
        await broker.close()


async def test_issuer_mismatch_never_exchanges_or_publishes(broker_fixture):
    broker, _, http, _, published, _ = broker_fixture
    try:
        status = await begin(broker_fixture)
        assert (await authorize(status, issuer='https://wrong.example.invalid')).startswith(b'HTTP/1.1 400')
        assert (await wait_state(broker, status['id'], {'error'}))['state'] == 'error'
        assert not http.calls and not published
    finally:
        await broker.close()


async def test_cancel_closes_listener_and_never_exchanges(broker_fixture):
    broker, _, http, _, published, _ = broker_fixture
    try:
        status = await begin(broker_fixture)
        query = parse_qs(urlsplit(status['authorization_url']).query)
        callback = urlsplit(query['redirect_uri'][0])
        await broker.cancel(status['id'])
        assert broker.status(status['id'])['state'] == 'cancelled'
        with pytest.raises(OSError):
            await asyncio.open_connection(callback.hostname, callback.port)
        assert not http.calls and not published
    finally:
        await broker.close()


async def test_source_change_prevents_code_exchange(broker_fixture):
    broker, _, http, descriptor, published, source = broker_fixture
    try:
        status = await begin(broker_fixture)
        data = json.loads(source.read_text())
        data['servers'][0]['revision'] = 'a' * 32
        source.write_text(json.dumps(data))
        await authorize(status, issuer=descriptor.issuer)
        done = await wait_state(broker, status['id'], {'error'})
        assert not http.calls and not published and done['authorization_url'] is None
    finally:
        await broker.close()


async def test_duplicate_connection_start_is_refused_without_replacing(broker_fixture):
    broker, _, _, descriptor, _, _ = broker_fixture
    try:
        first = await begin(broker_fixture)
        with pytest.raises(ValueError):
            await broker.start('grant-fixture', descriptor._bound['revision'], client_id='fixture-client')
        assert broker.status(first['id'])['state'] == 'authorizing'
    finally:
        await broker.close()


async def test_code_exchange_error_does_not_publish_or_leak_body(broker_fixture):
    broker, _, http, descriptor, published, _ = broker_fixture
    http.error = RuntimeError('private-token-response-fixture')
    try:
        status = await begin(broker_fixture)
        await authorize(status, issuer=descriptor.issuer)
        done = await wait_state(broker, status['id'], {'error'})
        assert len(http.calls) == 1 and not published
        assert 'private-token-response-fixture' not in json.dumps(done)
    finally:
        await broker.close()


async def test_shutdown_during_discovery_retains_start_ownership(broker_fixture):
    broker, _, http, _, published, _ = broker_fixture
    started, ended = asyncio.Event(), asyncio.Event()

    async def discovery(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    broker._discover = discovery
    status = await broker.start('grant-fixture', 'fixture-revision', client_id='fixture-client')
    await started.wait()
    await broker.close()
    assert ended.is_set() and broker.status(status['id'])['state'] == 'cancelled'
    assert not http.calls and not published
    with pytest.raises(ValueError):
        await broker.start('grant-fixture', 'fixture-revision', client_id='fixture-client')


async def test_prepublication_failure_fences_staged_grant(broker_fixture):
    broker, store, _, descriptor, published, _ = broker_fixture
    preparations = []

    async def refuse(preparation, bound, current):
        preparations.append(preparation)
        raise OSError('private-filesystem-detail')

    broker._publish = refuse
    try:
        status = await begin(broker_fixture)
        await authorize(status, issuer=descriptor.issuer)
        done = await wait_state(broker, status['id'], {'error'})
        assert len(preparations) == 1 and not published
        with pytest.raises(ValueError):
            await store.read_tokens(preparations[0].oauth_ref)
        assert 'private-filesystem-detail' not in json.dumps(done)
    finally:
        await broker.close()


async def test_publisher_current_guard_runs_inside_storage_thread(broker_fixture):
    broker, store, _, descriptor, published, source = broker_fixture

    async def publish(preparation, bound, current):
        from dream.core.app_oauth_connections import publish_authorization
        def transaction():
            assert current()
        await asyncio.to_thread(transaction)
        result = await publish_authorization(preparation, bound, current, store=store)
        published.append(preparation.oauth_ref)
        return result

    broker._publish = publish
    try:
        status = await begin(broker_fixture)
        await authorize(status, issuer=descriptor.issuer)
        done = await wait_state(broker, status['id'], {'connected', 'error'})
        assert done['state'] == 'connected' and len(published) == 1
    finally:
        await broker.close()


async def test_dynamic_registration_requires_explicit_advertisement(broker_fixture):
    broker, _, http, descriptor, _, _ = broker_fixture
    try:
        status = await broker.start('grant-fixture', descriptor._bound['revision'], registration='dynamic')
        done = await wait_state(broker, status['id'], {'error'})
        assert 'registered client ID' in done['message'] and not http.calls
    finally:
        await broker.close()


async def test_explicit_dynamic_registration_uses_exact_redirect_and_one_exchange(broker_fixture):
    broker, store, http, descriptor, published, _ = broker_fixture
    descriptor = replace(descriptor, registration_endpoint='https://registration.example.invalid/register')

    async def discover(*args, **kwargs):
        return DiscoveryResult(descriptor, 'resource.example.invalid', descriptor.scopes, ())

    broker._discover = discover
    try:
        starting = await broker.start('grant-fixture', descriptor._bound['revision'], registration='dynamic')
        status = await wait_state(broker, starting['id'], {'authorizing', 'error'})
        assert status['state'] == 'authorizing' and len(http.calls) == 1
        query = parse_qs(urlsplit(status['authorization_url']).query)
        assert query['client_id'] == ['registered-fixture-client']
        registration = http.calls[0][4]
        assert registration['redirect_uris'] == query['redirect_uri']
        assert registration['token_endpoint_auth_method'] == 'none'
        assert 'client_secret' not in registration
        await authorize(status, issuer=descriptor.issuer)
        assert (await wait_state(broker, status['id'], {'connected', 'error'}))['state'] == 'connected'
        assert [row[1] for row in http.calls] == ['registration', 'token']
        assert (await store.read_tokens(published[0])).access_token == 'broker-fixture-access'
    finally:
        await broker.close()


async def test_cancel_during_preparation_captures_then_fences_late_result(broker_fixture):
    broker, store, http, _, published, _ = broker_fixture
    prepared, release = asyncio.Event(), asyncio.Event()
    preparations = []
    original = store.prepare

    async def delayed(*args):
        value = await original(*args)
        preparations.append(value)
        prepared.set()
        await release.wait()
        return value

    store.prepare = delayed
    status = await broker.start('grant-fixture', broker_fixture[3]._bound['revision'], client_id='fixture-client')
    await prepared.wait()
    cancellation = asyncio.create_task(broker.cancel(status['id']))
    try:
        await asyncio.sleep(.01)
        assert not cancellation.done()
        cancellation.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await cancellation
        assert broker.status(status['id'])['state'] == 'cancelled'
        assert (await store.status(preparations[0].oauth_ref))['state'] == 'revoked'
        assert not http.calls and not published
    finally:
        release.set()
        await asyncio.gather(cancellation, return_exceptions=True)
        await broker.close()


async def test_cancel_after_config_publication_fences_before_acknowledgement(broker_fixture):
    broker, store, _, descriptor, _, source = broker_fixture
    committed, release = asyncio.Event(), asyncio.Event()
    preparations = []

    async def publish(preparation, bound, current):
        assert current()
        source.write_text(json.dumps({'servers': [preparation.proposed_entry]}))
        preparations.append(preparation)
        committed.set()
        await release.wait()

    broker._publish = publish
    status = await begin(broker_fixture)
    await authorize(status, issuer=descriptor.issuer)
    await committed.wait()
    cancellation = asyncio.create_task(broker.cancel(status['id']))
    try:
        async with asyncio.timeout(1):
            while (await store.status(preparations[0].oauth_ref))['state'] != 'revoked':
                await asyncio.sleep(.002)
        assert not cancellation.done()
        release.set()
        await cancellation
        with pytest.raises(ValueError):
            await store.read_tokens(preparations[0].oauth_ref)
        assert broker.status(status['id'])['state'] == 'cancelled'
    finally:
        release.set()
        await asyncio.gather(cancellation, return_exceptions=True)
        await broker.close()


async def test_active_attempt_admission_and_shutdown_are_bounded(broker_fixture):
    broker, _, http, _, published, _ = broker_fixture

    async def discover(*args, **kwargs):
        await asyncio.Event().wait()

    broker._discover = discover
    pending = [await broker.start('fixture-' + str(i), 'revision', client_id='client') for i in range(4)]
    with pytest.raises(ValueError, match='capacity'):
        await broker.start('fixture-extra', 'revision', client_id='client')
    await broker.close()
    assert all(broker.status(row['id'])['state'] == 'cancelled' for row in pending)
    assert not http.calls and not published


async def test_changed_configured_root_prevents_token_post(broker_fixture, tmp_path, monkeypatch):
    from dream import config
    broker, _, http, descriptor, published, _ = broker_fixture
    try:
        status = await begin(broker_fixture)
        other = tmp_path / 'replacement-root.json'
        other.write_text('{"servers": []}')
        monkeypatch.setattr(config, 'MCP_CONFIG_PATH', other)
        await authorize(status, issuer=descriptor.issuer)
        assert (await wait_state(broker, status['id'], {'error'}))['state'] == 'error'
        assert not http.calls and not published
    finally:
        await broker.close()


async def test_cancel_lock_failure_keeps_unresolved_slot_until_retry(broker_fixture, monkeypatch):
    import dream.core.app_oauth_store as store_module
    from dream.core.app_oauth_callback import AppCallback
    broker, store, _, descriptor, published, _ = broker_fixture
    closing, release = asyncio.Event(), asyncio.Event()

    class DeferredRetire:
        def __init__(self, **kwargs):
            self.inner = AppCallback(**kwargs)
        async def start(self):
            return await self.inner.start()
        async def wait(self, timeout):
            return await self.inner.wait(timeout)
        async def close(self):
            closing.set()
            await release.wait()
            await self.inner.close()

    broker._listener_factory = DeferredRetire
    monkeypatch.setattr(store_module, 'LOCK_TIMEOUT', .05)
    status = await begin(broker_fixture)
    await authorize(status, issuer=descriptor.issuer)
    await closing.wait()
    fd = os.open(str(store.path) + '.lock', os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cancellation = asyncio.create_task(broker.cancel(status['id']))
    try:
        await asyncio.sleep(.15)
        release.set()
        with pytest.raises(ValueError, match='cleanup'):
            await cancellation
        assert broker.status(status['id'])['state'] == 'cleanup-required'
        assert 'grant-fixture' in broker._connections
        assert json.loads(store.path.read_text())['records'][published[0]]['state'] == 'active'
        fcntl.flock(fd, fcntl.LOCK_UN)
        await broker.cancel(status['id'])
        assert broker.status(status['id'])['state'] == 'cancelled'
        assert 'grant-fixture' not in broker._connections
        with pytest.raises(ValueError):
            await store.read_tokens(published[0])
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        release.set()
        await asyncio.gather(cancellation, return_exceptions=True)
        await broker.close()


async def test_completed_cleanup_cannot_acknowledge_new_cancel_fence(broker_fixture):
    broker, store, _, descriptor, published, _ = broker_fixture
    original_cleanup, original_fence = broker._cleanup, store.fence
    fencing, release = asyncio.Event(), asyncio.Event()
    cancellations = []
    installed = False

    async def delayed_fence(reference, **kwargs):
        fencing.set()
        await release.wait()
        return await original_fence(reference, **kwargs)

    def cancel_after_done(attempt, **kwargs):
        nonlocal installed
        task = original_cleanup(attempt, **kwargs)
        if not installed:
            installed = True
            task.add_done_callback(lambda _: cancellations.append(asyncio.create_task(broker.cancel(attempt.id))))
        return task

    broker._cleanup, store.fence = cancel_after_done, delayed_fence
    try:
        status = await begin(broker_fixture)
        await authorize(status, issuer=descriptor.issuer)
        await fencing.wait()
        await asyncio.sleep(.01)
        assert (await store.read_tokens(published[0])).access_token == 'broker-fixture-access'
        assert not cancellations[0].done()
        assert broker.status(status['id'])['state'] == 'stopping'
        assert 'grant-fixture' in broker._connections
        release.set()
        await cancellations[0]
        assert broker.status(status['id'])['state'] == 'cancelled'
        with pytest.raises(ValueError):
            await store.read_tokens(published[0])
    finally:
        release.set()
        await asyncio.gather(*cancellations, return_exceptions=True)
        await broker.close()
