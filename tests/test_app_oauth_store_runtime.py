"""Runtime-only grant authority uses private fixtures and synthetic tokens."""
from dataclasses import replace
import json
import time

import pytest

from dream.core.app_oauth_store import GrantStore, StoreError
from test_app_oauth_store import setup, active, prepared, RESPONSE


async def test_expired_renewal_is_sealed_but_never_dispatch_authority(setup, monkeypatch):
    source, _, _, store, ring = setup
    prep = await prepared(setup)
    await store.stage(prep, dict(RESPONSE, expires_in=60))
    source.write_text(json.dumps({'servers': [prep.proposed_entry]}))
    old = await store.activate(prep, await store.publication_receipt(prep))
    later = time.time() + 120
    monkeypatch.setattr('dream.core.app_oauth_store.time.time', lambda: later)
    with pytest.raises(StoreError):
        await store.read_tokens(prep.oauth_ref)
    lease = await store.read_tokens(prep.oauth_ref, for_renewal=True)
    assert lease.binding.token_endpoint == 'https://issuer.example/token'
    assert not await store.lease_current(lease)
    assert not await store.exchange_current(old)
    async def exchange(current):
        assert await store.exchange_current(current)
        assert not await store.lease_current(current)
        altered = replace(current, binding=replace(current.binding, token_endpoint='https://wrong.example'))
        assert not await store.exchange_current(altered)
        return dict(RESPONSE, access_token='rotated', expires_in=60)
    renewed = await store.refresh(prep.oauth_ref, exchange)
    assert renewed.access_token == 'rotated' and await store.lease_current(renewed)
    restarted = GrantStore(store.path, keyring=ring)
    assert (await restarted.read_tokens(prep.oauth_ref)).binding == renewed.binding
    assert 'issuer.example' not in repr(renewed.binding)


async def test_binding_replacement_never_authorizes_and_stale_rejection_keeps_new_head(setup):
    prep = await active(setup)
    store = setup[3]
    old = await store.read_tokens(prep.oauth_ref)
    assert old.expiry_unknown
    altered = replace(old, binding=replace(old.binding, resource='https://wrong.example'))
    assert not await store.lease_current(altered)
    assert not await store.reject_lease(altered)
    async def exchange(lease):
        assert await store.exchange_current(lease)
        return dict(RESPONSE, access_token='rotated')
    new = await store.refresh(prep.oauth_ref, exchange)
    assert not await store.reject_lease(old)
    assert await store.lease_current(new)
    assert await store.reject_lease(new)
    assert (await store.status(prep.oauth_ref))['state'] == 'reauthorize'
    with pytest.raises(StoreError):
        await store.read_tokens(prep.oauth_ref, for_renewal=True)


async def test_rejection_fences_exact_inflight_refresh(setup):
    prep = await active(setup)
    store = setup[3]
    old = await store.read_tokens(prep.oauth_ref)
    async def exchange(lease):
        assert await store.exchange_current(lease)
        assert await store.reject_lease(old)
        assert not await store.exchange_current(lease)
        return dict(RESPONSE, access_token='never-active')
    with pytest.raises(StoreError):
        await store.refresh(prep.oauth_ref, exchange)
    with pytest.raises(StoreError):
        await store.read_tokens(prep.oauth_ref)


async def test_publication_candidate_requires_staged_current_unexpired_proof(setup, monkeypatch):
    source, _, _, store, ring = setup
    prep = await prepared(setup)
    with pytest.raises(StoreError):
        await store.publication_candidate(prep)
    await store.stage(prep, dict(RESPONSE, expires_in=60))
    before_reads = dict(ring.values)
    candidate = await store.publication_candidate(prep)
    candidate['url'] = 'https://wrong.example'
    assert (await store.publication_candidate(prep))['url'] != candidate['url']
    assert ring.values == before_reads
    with pytest.raises(StoreError):
        await store.publication_candidate(replace(prep, _seal=object()))
    later = time.time() + 120
    monkeypatch.setattr('dream.core.app_oauth_store.time.time', lambda: later)
    with pytest.raises(StoreError):
        await store.publication_candidate(prep)


async def test_exchange_source_and_attempt_changes_refuse_before_exchange_bytes(setup):
    prep = await active(setup)
    store = setup[3]
    async def exchange(lease):
        assert not await store.exchange_current(replace(lease, _attempt='0'*32))
        setup[0].write_text(setup[0].read_text() + ' ')
        assert not await store.exchange_current(lease)
        return RESPONSE
    with pytest.raises(StoreError):
        await store.refresh(prep.oauth_ref, exchange)
