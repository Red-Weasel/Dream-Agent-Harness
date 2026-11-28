"""Explicit host authorization with real callback/config/store and synthetic grants."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dream.bots import apps
from dream.bots.app_oauth import AppAuthorizations
from dream.core.app_oauth_discovery import DiscoveryResult
from dream.core.app_oauth_store import GrantStore
from test_bots_host import setup, action
from test_app_oauth_store_integration import grant_fixture, FileKeyring
from test_app_oauth_broker import OAuthHTTP, authorize


@pytest.fixture
async def oauth(setup, grant_fixture, monkeypatch):
    source, bound, descriptor, path, keyring = grant_fixture
    from dream import extensions
    extensions.set_enabled(extensions.extension_id('mcp', bound['name']), False)
    store = GrantStore(path, keyring=FileKeyring(keyring))
    descriptor = replace(descriptor, authorization_response_iss_parameter_supported=True)
    http = OAuthHTTP()
    async def discover(identifier, revision, *, issuer_id=None):
        assert identifier == bound['name'] and revision == bound['revision']
        return DiscoveryResult(descriptor, 'resource.example.invalid', descriptor.scopes, ())
    controller = AppAuthorizations(changed=setup.host._connections_changed,
                                  grants=store, http=http, discover=discover)
    setup.host.app_authorizations = controller
    monkeypatch.setattr('dream.core.app_oauth_runtime.default_grant_store', lambda: store)
    setup.host._apps = apps.listing
    return setup, source, bound, descriptor, store, http, controller


async def state(host, attempt, desired):
    async with asyncio.timeout(3):
        while True:
            result = await host.act({'type': 'server-oauth-status', 'p': {'attempt_id': attempt}})
            if result['state'] in desired:
                return result
            await asyncio.sleep(.003)


async def begin(oauth):
    host, _, bound, *_ = oauth
    result = await action(host, None, 'server-oauth-start', id=bound['name'],
                          expected_revision=bound['revision'], client_id='fixture-client', registration='preregistered')
    return await state(host.host, result['id'], {'authorizing', 'error'})


async def test_real_host_callback_publish_disconnect_preserves_off_and_bot_grants(oauth):
    host, source, bound, descriptor, store, http, controller = oauth
    bot = host.store.create('Fixture', '', 'claude')
    bot.apps = [bound['name']]
    host.store.save_settings(bot)
    retired = []
    async def stop_servers(names): retired.append(set(names))
    host.host._proc(bot).instance = SimpleNamespace(_mcp=SimpleNamespace(stop_servers=stop_servers))
    status = await begin(oauth)
    assert status['connection_id'] == bound['name'] and status['revision'] == bound['revision']
    assert status['state'] == 'authorizing'
    await authorize(status, issuer=descriptor.issuer)
    done = await state(host.host, status['id'], {'connected', 'error'})
    assert done['state'] == 'connected' and done['revision'] == bound['revision']
    row = apps.listing()['servers'][0]
    assert not row['on'] and retired
    reference = json.loads(source.read_text())['servers'][0]['oauth_ref']
    lease = await store.read_tokens(reference)
    assert await store.lease_current(lease)
    result = await action(host, None, 'server-oauth-disconnect', id=row['id'], expected_revision=row['revision'])
    assert 'oauth_ref' not in json.loads(source.read_text())['servers'][0]
    assert not await store.lease_current(lease)
    assert bot.apps == [bound['name']] and not result['server']['on']
    assert 'broker-fixture' not in str(done) + str(result) + str(host.host.snapshot())


async def test_actions_bypass_chat_lock_current_recovers_and_snapshot_hides_url(oauth):
    host, _, bound, _, _, _, controller = oauth
    async with host.host._action_lock:
        async with asyncio.timeout(2):
            disclosure = await action(host, None, 'server-oauth-discover', id=bound['name'], expected_revision=bound['revision'])
            assert disclosure['authorization_host'] == 'login.example.invalid'
            status = await begin(oauth)
            current = await action(host, None, 'server-oauth-current', id=bound['name'], expected_revision=bound['revision'])
            assert current['id'] == status['id'] and current['authorization_url']
            assert status['authorization_url'] not in str(host.host.snapshot())
            cancelled = await action(host, None, 'server-oauth-cancel', attempt_id=status['id'])
            assert cancelled['state'] == 'cancelled'


@pytest.mark.parametrize('kind,fields', [
    ('server-oauth-start', {'id': 'x', 'expected_revision': 'v', 'client_id': [], 'registration': 'preregistered'}),
    ('server-oauth-discover', {'id': 'x', 'expected_revision': 'v', 'issuer_id': 'bad'}),
    ('server-oauth-discover', {'id': 'x', 'expected_revision': 'v', 'secret': 'private'}),
    ('server-oauth-status', {'attempt_id': []}),
    ('server-oauth-cancel', {'attempt_id': 'not-an-attempt'}),
    ('server-oauth-disconnect', {'id': 'x'}),
])
async def test_strict_fields_never_reach_broker_or_reflect_payload(setup, kind, fields):
    with pytest.raises(ValueError) as caught:
        await setup.host.act({'type': kind, 'p': fields})
    assert 'private' not in str(caught.value)


async def test_owner_edit_cancels_attempt_before_publication(oauth):
    host, source, bound, descriptor, store, http, controller = oauth
    status = await begin(oauth)
    result = await action(host, None, 'server-edit', id=bound['name'], expected_revision=bound['revision'],
                          transport='http', target='https://replacement.example.invalid/mcp')
    assert (await action(host, None, 'server-oauth-status', attempt_id=status['id']))['state'] == 'cancelled'
    assert json.loads(source.read_text())['servers'][0]['url'].startswith('https://replacement.')
    assert not http.calls and result['server']['auth'] == 'none'


async def test_shutdown_closes_active_callback(oauth):
    host, _, _, _, _, _, controller = oauth
    from urllib.parse import parse_qs, urlsplit
    status = await begin(oauth)
    redirect = urlsplit(parse_qs(urlsplit(status['authorization_url']).query)['redirect_uri'][0])
    await host.host.stop()
    with pytest.raises(OSError):
        await asyncio.open_connection('127.0.0.1', redirect.port)
    assert (await controller.status(status['id']))['state'] == 'cancelled'


async def test_failed_cancel_blocks_owner_edit_until_explicit_cleanup_retry(oauth, monkeypatch):
    host, source, bound, _, store, _, controller = oauth
    status = await begin(oauth)
    original = store.fence
    failures = 1
    async def fail_once(reference, **kwargs):
        nonlocal failures
        if failures:
            failures -= 1
            raise ValueError('private-storage-failure')
        return await original(reference, **kwargs)
    monkeypatch.setattr(store, 'fence', fail_once)
    before = source.read_bytes()
    with pytest.raises(ValueError) as caught:
        await action(host, None, 'server-delete', id=bound['name'], expected_revision=bound['revision'])
    assert 'private' not in str(caught.value) and source.read_bytes() == before
    retry = await action(host, None, 'server-oauth-status', attempt_id=status['id'])
    assert retry['state'] == 'cleanup-required' and retry['cleanup_pending']
    await action(host, None, 'server-oauth-cancel', attempt_id=status['id'])
    result = await action(host, None, 'server-delete', id=bound['name'], expected_revision=bound['revision'])
    assert result['removed']


async def test_mutation_serializes_pending_start_and_old_revision_cannot_restart(oauth):
    host, source, bound, _, _, http, controller = oauth
    entered, release = asyncio.Event(), asyncio.Event()
    async def change():
        entered.set()
        await release.wait()
        return await apps.edit_connection(bound['name'], bound['revision'],
            apps.connection_spec(bound['name'], 'http', 'https://replacement.example.invalid/mcp'))
    mutation = asyncio.create_task(controller.mutate(bound['name'], bound['revision'], change))
    await entered.wait()
    start = asyncio.create_task(action(host, None, 'server-oauth-start', id=bound['name'],
        expected_revision=bound['revision'], registration='preregistered', client_id='fixture-client'))
    await asyncio.sleep(.01)
    assert not start.done() and controller._broker is None
    release.set()
    await mutation
    with pytest.raises(ValueError):
        await start
    assert not http.calls and controller._broker is None


async def test_cancelled_owner_mutation_waiting_for_lock_cannot_late_delete(oauth):
    host, source, bound, _, _, _, controller = oauth
    status = await begin(oauth)
    before = source.read_bytes()
    async with controller._lock(bound['name']):
        task = asyncio.create_task(action(host, None, 'server-delete', id=bound['name'], expected_revision=bound['revision']))
        await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(.01)
    assert source.read_bytes() == before
    assert (await controller.status(status['id']))['state'] == 'authorizing'
    await controller.cancel(status['id'])


async def test_stale_edit_does_not_cancel_current_attempt(oauth):
    host, source, bound, _, _, _, controller = oauth
    status = await begin(oauth)
    with pytest.raises(ValueError):
        await action(host, None, 'server-edit', id=bound['name'], expected_revision='stale', clear_credential=True)
    assert (await controller.status(status['id']))['state'] == 'authorizing'
    await controller.cancel(status['id'])


async def test_repeated_request_cancellation_owns_broker_cleanup(oauth, monkeypatch):
    host, _, _, _, store, _, controller = oauth
    status = await begin(oauth)
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.fence
    async def blocked(reference, **kwargs):
        entered.set()
        await release.wait()
        return await original(reference, **kwargs)
    monkeypatch.setattr(store, 'fence', blocked)
    task = asyncio.create_task(action(host, None, 'server-oauth-cancel', attempt_id=status['id']))
    await entered.wait()
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(.005)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await controller.status(status['id']))['state'] == 'cancelled'


async def test_explicit_cleanup_has_truthful_unknown_write_message(oauth, monkeypatch):
    host, _, _, _, store, _, _ = oauth
    calls = []
    async def cleanup():
        calls.append(True)
        return {'retired': 2}
    monkeypatch.setattr(store, 'cleanup', cleanup)
    result = await action(host, None, 'server-oauth-cleanup')
    assert result['retired'] == 2 and 'Unresolved writes' in result['message']
    assert calls == [True]
    async def fail(): raise ValueError('private-keyring-detail')
    monkeypatch.setattr(store, 'cleanup', fail)
    with pytest.raises(ValueError) as caught:
        await action(host, None, 'server-oauth-cleanup')
    assert 'private' not in str(caught.value)


async def test_passive_host_never_constructs_grant_store(setup, monkeypatch):
    def forbidden(): pytest.fail('Passive host touched OAuth credentials')
    monkeypatch.setattr('dream.core.app_oauth_runtime.default_grant_store', forbidden)
    setup.host.snapshot()
    assert setup.host.app_authorizations._broker is None
    await setup.host.stop()


async def test_current_idle_does_not_start_discovery_and_wrong_revision_refuses(oauth):
    host, _, bound, _, _, http, controller = oauth
    result = await action(host, None, 'server-oauth-current', id=bound['name'], expected_revision=bound['revision'])
    assert result == {'state': 'idle', 'authorization_url': None, 'connection_id': bound['name'], 'revision': bound['revision']}
    assert controller._broker is None and not http.calls
    with pytest.raises(ValueError):
        await action(host, None, 'server-oauth-current', id=bound['name'], expected_revision='stale')


async def test_shutdown_cancels_owned_discovery_without_creating_broker(oauth, monkeypatch):
    host, _, bound, _, _, _, controller = oauth
    entered, finished = asyncio.Event(), asyncio.Event()
    async def blocked(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    controller._discover = blocked
    task = asyncio.create_task(action(host, None, 'server-oauth-discover', id=bound['name'], expected_revision=bound['revision']))
    await entered.wait()
    await host.host.stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set() and not controller._work and controller._broker is None


@pytest.mark.parametrize('failure', [False, True])
async def test_connected_reports_old_session_cleanup_without_revoking_new_grant(oauth, failure):
    host, source, bound, descriptor, store, _, _ = oauth
    bot = host.store.create('Fixture', '', 'claude')
    bot.apps = [bound['name']]
    host.store.save_settings(bot)
    async def stop_servers(names):
        if failure:
            raise RuntimeError('private-cleanup-detail')
    client = SimpleNamespace(stop_servers=stop_servers, cleanup_pending=not failure)
    host.host._proc(bot).instance = SimpleNamespace(_mcp=client)
    status = await begin(oauth)
    await authorize(status, issuer=descriptor.issuer)
    done = await state(host.host, status['id'], {'connected', 'error'})
    assert done['state'] == 'connected'
    assert done.get('connection_cleanup_pending') is True
    assert done['cleanup_warning'] == 'Authorization was saved, but some previous app sessions are still closing.'
    assert 'private' not in str(done)
    reference = json.loads(source.read_text())['servers'][0]['oauth_ref']
    assert await store.lease_current(await store.read_tokens(reference))


async def test_bounded_mixed_admission_cancelled_queue_never_executes(oauth, monkeypatch):
    host, _, bound, _, _, _, controller = oauth
    status = await begin(oauth)
    release = asyncio.Event()
    entered = []
    snapshots = []
    async def blocked():
        entered.append(True)
        await release.wait()
    original = controller._snapshot
    async def snapshot(*args):
        snapshots.append(True)
        return await original(*args)
    monkeypatch.setattr(controller, '_snapshot', snapshot)
    tasks = [asyncio.create_task(controller.mutate('blocked-' + str(i), 'revision', blocked)) for i in range(4)]
    async with asyncio.timeout(2):
        while len(entered) != 4:
            await asyncio.sleep(.001)
    for i in range(16):
        if i % 3 == 0:
            call = controller.mutate('queued-' + str(i), 'revision', blocked)
        else:
            kind = 'server-oauth-start' if i % 3 == 1 else 'server-oauth-discover'
            fields = {'id': bound['name'], 'expected_revision': bound['revision']}
            if kind.endswith('start'):
                fields['client_id'] = 'fixture-client'
            call = controller.action(kind, fields)
        tasks.append(asyncio.create_task(call))
    await asyncio.sleep(.02)
    assert len(controller._work) == 20 and not snapshots and len(entered) == 4
    with pytest.raises(ValueError):
        await controller.mutate('excess', 'revision', blocked)
    assert len(controller._work) == 20
    async with asyncio.timeout(2):
        assert (await controller.status(status['id']))['state'] == 'authorizing'
        await controller.cancel(status['id'])
    for task in tasks[4:]:
        task.cancel()
    await asyncio.gather(*tasks[4:], return_exceptions=True)
    assert len(controller._work) == 4
    release.set()
    await asyncio.gather(*tasks[:4])
    assert len(entered) == 4 and not snapshots and not controller._work


async def test_work_deadline_includes_queue_and_retains_cleanup_ownership(oauth, monkeypatch):
    _, _, _, _, _, _, controller = oauth
    monkeypatch.setattr('dream.bots.app_oauth._WORK_TIMEOUT', .04)
    cleanup_started, cleanup_release = asyncio.Event(), asyncio.Event()
    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await cleanup_release.wait()
    task = asyncio.create_task(controller.mutate('deadline', 'revision', work))
    await cleanup_started.wait()
    assert not task.done() and len(controller._work) == 1
    assert controller._slots._value == 3
    cleanup_release.set()
    with pytest.raises(ValueError, match='timed out'):
        await task
    assert not controller._work and controller._slots._value == 4


async def test_queued_work_deadline_never_starts(oauth, monkeypatch):
    _, _, _, _, _, _, controller = oauth
    await controller._slots.acquire()
    await controller._slots.acquire()
    await controller._slots.acquire()
    await controller._slots.acquire()
    monkeypatch.setattr('dream.bots.app_oauth._WORK_TIMEOUT', .02)
    calls = []
    async def work(): calls.append(True)
    with pytest.raises(ValueError, match='timed out'):
        await controller.mutate('queued', 'revision', work)
    assert not calls and not controller._work
    for _ in range(4): controller._slots.release()
