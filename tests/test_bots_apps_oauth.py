"""Owner connection mutations retire actual private OAuth grant authority."""
import asyncio
import json
import os

import pytest

from dream.bots import apps
from test_app_oauth_store_integration import grant_fixture, published
from test_app_oauth_broker import broker_fixture, begin, authorize, wait_state


@pytest.fixture
async def authorized(grant_fixture, monkeypatch):
    from dream.core import app_oauth_runtime
    store, preparation, lease = await published(grant_fixture)
    monkeypatch.setattr(app_oauth_runtime, 'default_grant_store', lambda: store)
    row = apps.listing()['servers'][0]
    return grant_fixture[0], store, preparation, lease, row


async def test_listing_names_saved_oauth_without_reading_keyring(authorized, monkeypatch):
    source, store, preparation, lease, row = authorized
    async def forbidden(*args, **kwargs):
        pytest.fail('Passive metadata must not read credentials')
    monkeypatch.setattr(store, 'read_tokens', forbidden)
    listing = apps.listing()['servers'][0]
    assert listing['auth'] == 'oauth' and listing['credential_configured']
    assert listing['connection'] == 'not-tested'
    assert 'fixture-access' not in json.dumps(listing)


@pytest.mark.parametrize('operation', ['edit', 'clear', 'delete'])
async def test_mutation_fences_before_publication_and_never_restores_grant(authorized, monkeypatch, operation):
    from dream import mcp_registry
    source, store, preparation, lease, row = authorized
    publish = mcp_registry.publish_async
    observed = []
    async def checked(*args, **kwargs):
        assert not await store.lease_current(lease)
        observed.append(True)
        return await publish(*args, **kwargs)
    monkeypatch.setattr(mcp_registry, 'publish_async', checked)
    if operation == 'delete':
        await apps.delete_connection(row['id'], row['revision'])
        assert not json.loads(source.read_text())['servers']
    else:
        patch = {} if operation == 'clear' else apps.connection_spec(row['id'], 'sse', 'https://other.example.invalid/mcp')
        result = await apps.edit_connection(row['id'], row['revision'], patch, clear_credential=operation == 'clear')
        assert result['server']['auth'] == 'none' and not result['server']['credential_configured']
        assert 'oauth_ref' not in json.loads(source.read_text())['servers'][0]
    assert observed == [True]
    assert not await store.lease_current(lease)


async def test_failed_fence_keeps_configuration_and_refuses_acknowledgement(authorized, monkeypatch):
    source, store, preparation, lease, row = authorized
    original = source.read_bytes()
    async def fail(*args, **kwargs):
        raise OSError('sensitive storage path')
    monkeypatch.setattr(store, 'fence', fail)
    with pytest.raises(ValueError) as error:
        await apps.delete_connection(row['id'], row['revision'])
    assert 'sensitive' not in str(error.value) and 'revok' in str(error.value).lower()
    assert source.read_bytes() == original
    assert await store.lease_current(lease)


async def test_cancel_waits_for_owned_fence_without_publishing(authorized, monkeypatch):
    source, store, preparation, lease, row = authorized
    original = source.read_bytes()
    entered, release = asyncio.Event(), asyncio.Event()
    fence = store.fence
    async def slow(reference, **kwargs):
        entered.set()
        await release.wait()
        return await fence(reference, **kwargs)
    monkeypatch.setattr(store, 'fence', slow)
    task = asyncio.create_task(apps.delete_connection(row['id'], row['revision']))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    await asyncio.sleep(.01)
    task.cancel()
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert source.read_bytes() == original and not await store.lease_current(lease)


async def test_failed_secret_cleanup_is_visible_after_successful_revocation(authorized, monkeypatch):
    source, store, preparation, lease, row = authorized
    async def fail():
        raise OSError('private keyring service detail')
    monkeypatch.setattr(store, 'cleanup', fail)
    result = await apps.edit_connection(row['id'], row['revision'], {}, clear_credential=True)
    assert result.get('cleanup_warning') and 'private keyring' not in result['cleanup_warning']
    assert not await store.lease_current(lease)
    assert 'oauth_ref' not in source.read_text()


async def test_retry_after_failed_publication_and_completed_token_cleanup(authorized, monkeypatch):
    from dream import mcp_registry
    source, store, preparation, lease, row = authorized
    original = source.read_bytes()
    publish = mcp_registry.publish_async
    async def fail(*args, **kwargs):
        raise ValueError('fixture publication refused')
    monkeypatch.setattr(mcp_registry, 'publish_async', fail)
    with pytest.raises(ValueError):
        await apps.delete_connection(row['id'], row['revision'])
    assert source.read_bytes() == original and not await store.lease_current(lease)
    await store.cleanup()
    monkeypatch.setattr(mcp_registry, 'publish_async', publish)
    await apps.delete_connection(row['id'], row['revision'])
    assert not json.loads(source.read_text())['servers']


async def test_idempotent_missing_fence_still_validates_reference_and_storage(authorized):
    source, store, preparation, lease, row = authorized
    with pytest.raises(ValueError):
        await store.fence('invalid', missing_ok=True)
    assert await store.lease_current(lease)
    store.path.write_text('{broken metadata')
    with pytest.raises(ValueError):
        await store.fence('f' * 32, missing_ok=True)


async def test_cancel_recovers_after_cleanup_removed_already_revoked_grant(broker_fixture, monkeypatch):
    broker, store = broker_fixture[:2]
    original = store.fence
    async def uncertain(reference, **kwargs):
        await original(reference, **kwargs)
        raise OSError('fixture response lost after revocation')
    try:
        attempt = await begin(broker_fixture)
        assert attempt['state'] == 'authorizing'
        monkeypatch.setattr(store, 'fence', uncertain)
        with pytest.raises(ValueError):
            await broker.cancel(attempt['id'])
        assert broker.status(attempt['id'])['state'] == 'cleanup-required'
        await store.cleanup()
        monkeypatch.setattr(store, 'fence', original)
        await broker.cancel(attempt['id'])
        assert broker.status(attempt['id'])['state'] == 'cancelled'
    finally:
        monkeypatch.setattr(store, 'fence', original)
        try:
            await broker.close()
        except ValueError:
            pass  # The RED case retains its expected unresolved state.


async def test_connected_status_retains_fixed_connection_cleanup_warning(broker_fixture):
    broker, store, _, descriptor, _, source = broker_fixture
    publish = broker._publish
    async def pending(*args):
        result = await publish(*args)
        result['cleanup_warning'] = 'private shutdown failure detail'
        return result
    broker._publish = pending
    try:
        attempt = await begin(broker_fixture)
        await authorize(attempt, issuer=descriptor.issuer)
        result = await wait_state(broker, attempt['id'], {'connected', 'error'})
        assert result['state'] == 'connected'
        assert result.get('connection_cleanup_pending') is True
        assert result.get('cleanup_warning') and 'private' not in result['cleanup_warning']
        reference = json.loads(source.read_text())['servers'][0]['oauth_ref']
        assert await store.lease_current(await store.read_tokens(reference))
    finally:
        await broker.close()


async def test_identical_source_replacement_after_commit_refuses_activation(broker_fixture):
    broker, store, _, descriptor, _, source = broker_fixture
    publish = broker._publish
    async def replaced(*args):
        result = await publish(*args)
        other = source.with_suffix('.replacement')
        other.write_bytes(source.read_bytes())
        os.replace(other, source)
        return result
    broker._publish = replaced
    try:
        attempt = await begin(broker_fixture)
        await authorize(attempt, issuer=descriptor.issuer)
        result = await wait_state(broker, attempt['id'], {'connected', 'error'})
        assert result['state'] == 'error'
        reference = json.loads(source.read_text())['servers'][0]['oauth_ref']
        with pytest.raises(ValueError):
            await store.read_tokens(reference)
    finally:
        await broker.close()
