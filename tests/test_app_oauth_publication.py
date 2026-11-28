"""Actual registry publication for staged host-owned OAuth preparations."""
import json
import os

import pytest

from dream.mcp_client import load_config
from test_app_oauth_store_integration import grant_fixture, staged


async def test_registry_publication_then_receipt_activates_exact_grant(grant_fixture):
    from dream.core.app_oauth_connections import publish_authorization
    store, preparation = await staged(grant_fixture)
    result = await publish_authorization(preparation, grant_fixture[1], lambda: True, store=store)
    assert result['affected'] == ['grant-fixture']
    rows, warnings = load_config(grant_fixture[0])
    assert not warnings and rows[0]['oauth_ref'] == preparation.oauth_ref
    receipt = await store.publication_receipt(preparation)
    lease = await store.activate(preparation, receipt)
    assert lease.access_token == 'fixture-access'
    assert 'fixture-access' not in grant_fixture[0].read_text()


async def test_publisher_cannot_activate_or_publish_before_staging(grant_fixture):
    from dream.core.app_oauth_connections import publish_authorization
    from dream.core.app_oauth_store import GrantStore
    source, bound, descriptor, path, _ = grant_fixture
    store = GrantStore(path)
    preparation = await store.prepare(bound, descriptor, 'fixture-client')
    original = source.read_bytes()
    with pytest.raises(ValueError):
        await publish_authorization(preparation, bound, lambda: True, store=store)
    assert source.read_bytes() == original


async def test_changed_source_or_cancelled_attempt_preserves_configuration(grant_fixture):
    from dream.core.app_oauth_connections import publish_authorization
    store, preparation = await staged(grant_fixture)
    source, bound = grant_fixture[:2]
    original = source.read_bytes()
    with pytest.raises(ValueError):
        await publish_authorization(preparation, bound, lambda: False, store=store)
    assert source.read_bytes() == original
    data = json.loads(original)
    data['owner_field'] = 'preserve'
    source.write_text(json.dumps(data))
    changed = source.read_bytes()
    with pytest.raises(ValueError):
        await publish_authorization(preparation, bound, lambda: True, store=store)
    assert source.read_bytes() == changed


@pytest.mark.parametrize('failure', ['cancel', 'source'])
async def test_guard_rechecked_after_payload_fsync_before_rename(grant_fixture, monkeypatch, failure):
    from dream.core.app_oauth_connections import publish_authorization
    store, preparation = await staged(grant_fixture)
    source, bound = grant_fixture[:2]
    original = source.read_bytes()
    fsync = os.fsync
    current = [True]
    injected = []

    def race(fd):
        fsync(fd)
        target = os.readlink('/proc/self/fd/' + str(fd))
        if '/.bots-mcp-' in target and not target.endswith('.lock') and not injected:
            injected.append(True)
            if failure == 'cancel':
                current[0] = False
            else:
                data = json.loads(original)
                data['owner_field'] = 'concurrent update'
                source.write_text(json.dumps(data))

    monkeypatch.setattr(os, 'fsync', race)
    with pytest.raises(ValueError):
        await publish_authorization(preparation, bound, lambda: current[0], store=store)
    assert injected
    data = json.loads(source.read_text())
    assert 'oauth_ref' not in data['servers'][0]
    assert data.get('owner_field') == ('concurrent update' if failure == 'source' else None)


async def test_publication_durability_warning_does_not_authorize(grant_fixture, monkeypatch):
    from dream.core.app_oauth_connections import publish_authorization
    from dream import mcp_registry
    store, preparation = await staged(grant_fixture)
    original = mcp_registry.publish_async

    async def uncertain(*args, **kwargs):
        result, cancelled = await original(*args, **kwargs)
        result['cleanup_warning'] = 'fixture durability uncertainty'
        return result, cancelled

    monkeypatch.setattr(mcp_registry, 'publish_async', uncertain)
    with pytest.raises(ValueError):
        await publish_authorization(preparation, grant_fixture[1], lambda: True, store=store)
    with pytest.raises(ValueError):
        await store.read_tokens(preparation.oauth_ref)


async def test_publication_origin_matches_receipt_without_public_source_details(grant_fixture):
    from dream.core.app_oauth_connections import publish_authorization
    from dream import mcp_registry
    store, preparation = await staged(grant_fixture)
    result = await publish_authorization(preparation, grant_fixture[1], lambda: True, store=store)
    origin = mcp_registry.published_origin(result)
    receipt = await store.publication_receipt(preparation)
    assert receipt._source == (origin.canonical, origin.generation, origin.content)
    public = json.dumps(result)
    assert origin.canonical not in public and 'generation' not in public
    with pytest.raises(ValueError):
        mcp_registry.published_origin(dict(result, _origin=origin))


async def test_equal_bytes_replacement_during_commit_cannot_supply_own_origin(grant_fixture, monkeypatch):
    from dream.core.app_oauth_connections import publish_authorization
    from dream import mcp_registry
    store, preparation = await staged(grant_fixture)
    source, bound = grant_fixture[:2]
    replace = os.replace
    replaced = []
    def race(src, dst, *args, **kwargs):
        result = replace(src, dst, *args, **kwargs)
        if not replaced:
            replaced.append(True)
            other = source.with_suffix('.replacement')
            other.write_bytes(source.read_bytes())
            replace(other, source)
        return result
    monkeypatch.setattr(os, 'replace', race)
    with pytest.raises(mcp_registry.PublicationUncertain):
        await publish_authorization(preparation, bound, lambda: True, store=store)
    assert replaced
    with pytest.raises(ValueError):
        await store.read_tokens(preparation.oauth_ref)
