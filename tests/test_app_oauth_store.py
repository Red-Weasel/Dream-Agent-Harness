"""Grant state races use only private files and an explicitly injected keyring."""
import asyncio
import copy
import fcntl
import json
import os
from pathlib import Path

import pytest

from dream import config
from dream.mcp_client import load_config
from dream.core.app_oauth_discovery import OAuthDescriptor
from dream.core.app_oauth_store import GrantStore, StoreError, StoreUncertain


class MemoryKeyring:
    def __init__(self):
        self.values = {}
        self.writes = 0
        self.deletes = 0

    async def write(self, binding, reference, envelope):
        assert reference not in self.values
        self.writes += 1
        self.values[reference] = copy.deepcopy(envelope)

    async def read(self, binding, reference):
        return copy.deepcopy(self.values.get(reference))

    async def delete(self, binding, reference):
        self.deletes += 1
        self.values.pop(reference, None)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = tmp_path / 'mcp.json'
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', source)
    monkeypatch.setattr(config, 'PLUGINS_DIR', tmp_path / 'plugins')
    row = {'name': 'fixture', 'transport': 'http', 'url': 'https://resource.example/mcp',
           'connection_id': '1' * 32, 'revision': '2' * 32}
    source.write_text(json.dumps({'servers': [row]}))
    bound = load_config(source)[0][0]
    descriptor = OAuthDescriptor(resource=row['url'], issuer='https://issuer.example',
        authorization_endpoint='https://issuer.example/authorize', token_endpoint='https://issuer.example/token',
        registration_endpoint=None, scopes=('read', 'write'), supports_refresh=True,
        resource_metadata_url='https://resource.example/.well-known/oauth-protected-resource/mcp',
        resource_source='path', authorization_metadata_url='https://issuer.example/.well-known/oauth-authorization-server',
        _bound=bound)
    ring = MemoryKeyring()
    store = GrantStore(tmp_path / 'grants.json', keyring=ring)
    return source, bound, descriptor, store, ring


RESPONSE = {'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh',
            'token_type': 'Bearer', 'scope': 'read'}


async def prepared(setup):
    source, bound, descriptor, store, ring = setup
    return await store.prepare(bound, descriptor, 'client', ('read', 'write'))


async def active(setup):
    source, _, _, store, _ = setup
    prep = await prepared(setup)
    await store.stage(prep, RESPONSE)
    source.write_text(json.dumps({'servers': [prep.proposed_entry]}))
    await store.activate(prep, await store.publication_receipt(prep))
    return prep


async def test_raw_optional_defaults_survive_and_proposed_copy_cannot_mutate_proof(setup):
    prep = await prepared(setup)
    assert 'headers' not in prep.proposed_entry
    modified = prep.proposed_entry
    modified['url'] = 'https://changed.example/mcp'
    assert prep.proposed_entry['url'] != modified['url']
    await setup[3].stage(prep, RESPONSE)


async def test_source_changed_before_stage_never_writes_keyring(setup):
    prep = await prepared(setup)
    data = json.loads(setup[0].read_text())
    data['servers'][0]['revision'] = '3' * 32
    setup[0].write_text(json.dumps(data))
    with pytest.raises(StoreError):
        await setup[3].stage(prep, RESPONSE)
    assert setup[4].writes == 0


async def test_fence_during_read_prevents_refresh_exchange(setup):
    prep = await active(setup)
    store, ring = setup[3:]
    entered, release = asyncio.Event(), asyncio.Event()
    original = ring.read
    async def blocked_read(*args):
        entered.set()
        await release.wait()
        return await original(*args)
    ring.read = blocked_read
    calls = []
    async def exchange(_):
        calls.append(True)
        return RESPONSE
    task = asyncio.create_task(store.refresh(prep.oauth_ref, exchange))
    await entered.wait()
    await store.fence(prep.oauth_ref)
    release.set()
    with pytest.raises(StoreError):
        await task
    assert not calls


async def test_late_unknown_write_survives_fence_cleanup_and_restart(setup):
    prep = await prepared(setup)
    store, ring = setup[3:]
    entered, release = asyncio.Event(), asyncio.Event()
    late = None
    original = ring.write
    async def daemon_write(*args):
        nonlocal late
        async def daemon():
            await release.wait()
            await original(*args)
        late = asyncio.create_task(daemon())
        entered.set()
        await asyncio.Event().wait()
    ring.write = daemon_write
    task = asyncio.create_task(store.stage(prep, RESPONSE))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await store.fence(prep.oauth_ref)
    assert (await store.status(prep.oauth_ref))['cleanup_unknown'] == 1
    assert await store.cleanup() == {'retired': 0}
    release.set()
    await late
    restarted = GrantStore(store.path, keyring=ring)
    assert (await restarted.status(prep.oauth_ref))['cleanup_unknown'] == 1
    assert await restarted.cleanup() == {'retired': 0}
    assert ring.deletes == 0 and len(ring.values) == 1
    with pytest.raises(StoreError):
        await restarted.read_tokens(prep.oauth_ref)


async def test_acknowledged_late_write_can_retire_but_never_activate(setup):
    prep = await prepared(setup)
    store, ring = setup[3:]
    entered, release = asyncio.Event(), asyncio.Event()
    original = ring.write
    async def delayed(*args):
        entered.set()
        await release.wait()
        await original(*args)
    ring.write = delayed
    task = asyncio.create_task(store.stage(prep, RESPONSE))
    await entered.wait()
    await store.fence(prep.oauth_ref)
    release.set()
    with pytest.raises(StoreError):
        await task
    assert (await store.status(prep.oauth_ref))['cleanup_unknown'] == 0
    assert (await store.cleanup())['retired'] == 1
    assert not ring.values


async def test_saturated_token_capacity_does_not_block_fence(setup):
    from dream.core.app_oauth_tokens import operation
    prep = await active(setup)
    entered = 0
    release = asyncio.Event()
    async def busy():
        nonlocal entered
        async with operation():
            entered += 1
            await release.wait()
    tasks = [asyncio.create_task(busy()) for _ in range(20)]
    try:
        while entered < 4:
            await asyncio.sleep(.001)
        async with asyncio.timeout(1):
            await setup[3].fence(prep.oauth_ref)
        with pytest.raises(ValueError):
            await setup[3].read_tokens(prep.oauth_ref)
    finally:
        release.set()
        await asyncio.gather(*tasks)


async def test_cancel_held_metadata_lock_has_no_late_publication(setup):
    prep = await prepared(setup)
    store = setup[3]
    before = store.path.read_bytes()
    with open(str(store.path) + '.lock', 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        task = asyncio.create_task(store.fence(prep.oauth_ref))
        await asyncio.sleep(.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(.03)
    assert store.path.read_bytes() == before


async def test_replaced_then_fsync_uncertainty_keeps_record_and_fails_closed(setup, monkeypatch):
    prep = await prepared(setup)
    store = setup[3]
    original = os.replace
    def uncertain(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('synthetic filesystem failure')
    monkeypatch.setattr(os, 'replace', uncertain)
    with pytest.raises(StoreUncertain):
        await store.fence(prep.oauth_ref)
    assert store.path.with_name(store.path.name + '.pending').exists()
    assert json.loads(store.path.read_text())['records'][prep.oauth_ref]['state'] == 'revoked'
    with pytest.raises(StoreUncertain):
        await GrantStore(store.path, keyring=setup[4]).status(prep.oauth_ref)


@pytest.mark.parametrize('kind', ['symlink', 'fifo', 'oversize', 'duplicates', 'unknown-state'])
async def test_malformed_state_is_refused_without_keyring_access(setup, kind, tmp_path):
    prep = await prepared(setup)
    store, ring = setup[3:]
    original = store.path.read_bytes()
    store.path.unlink()
    if kind == 'symlink':
        target = tmp_path / 'foreign'
        target.write_bytes(original)
        store.path.symlink_to(target)
    elif kind == 'fifo':
        os.mkfifo(store.path, 0o600)
    elif kind == 'oversize':
        store.path.write_bytes(b' ' * (4 * 1024 * 1024 + 1))
    elif kind == 'duplicates':
        store.path.write_text('{"version":1,"version":1}')
    else:
        data = json.loads(original)
        data['records'][prep.oauth_ref]['state'] = 'unexpected'
        store.path.write_text(json.dumps(data))
    if kind not in ('symlink', 'fifo'):
        store.path.chmod(0o600)
    with pytest.raises(ValueError):
        await store.read_tokens(prep.oauth_ref)
    assert ring.writes == 0


async def test_copying_store_to_another_path_cannot_authorize(setup, tmp_path):
    prep = await active(setup)
    copied = tmp_path / 'copied.json'
    copied.write_bytes(setup[3].path.read_bytes())
    copied.chmod(0o600)
    with pytest.raises(StoreError):
        await GrantStore(copied, keyring=setup[4]).read_tokens(prep.oauth_ref)


async def test_backend_and_exchange_failures_never_reflect_secrets(setup):
    prep = await active(setup)
    async def fail(_):
        raise RuntimeError('synthetic-private-token')
    with pytest.raises(StoreError) as error:
        await setup[3].refresh(prep.oauth_ref, fail)
    assert 'synthetic-private-token' not in str(error.value)
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize'


async def test_manual_and_existing_oauth_authentication_refused(setup):
    source, _, descriptor, store, ring = setup
    for extra in ({'headers': {'Authorization': 'Bearer synthetic'}}, {'oauth_ref': 'a' * 32}):
        row = json.loads(source.read_text())['servers'][0]
        row.pop('headers', None)
        row.update(extra)
        source.write_text(json.dumps({'servers': [row]}))
        bound = load_config(source)[0][0]
        from dataclasses import replace
        current = replace(descriptor, _bound=bound)
        with pytest.raises(StoreError):
            await store.prepare(bound, current, 'client')
    assert ring.writes == 0


async def test_token_envelope_cannot_disagree_with_durable_head_metadata(setup):
    prep = await active(setup)
    lease = await setup[3].read_tokens(prep.oauth_ref)
    setup[4].values[lease.token_ref]['tokens']['scopes'] = ['write']
    with pytest.raises(ValueError):
        await setup[3].read_tokens(prep.oauth_ref)


async def test_keyring_read_and_cleanup_errors_are_fixed(setup):
    prep = await active(setup)
    async def error(*_):
        raise RuntimeError('private-backend-detail')
    setup[4].read = error
    with pytest.raises(ValueError) as caught:
        await setup[3].read_tokens(prep.oauth_ref)
    assert 'private-backend-detail' not in str(caught.value)
    await setup[3].fence(prep.oauth_ref)
    setup[4].delete = error
    with pytest.raises(ValueError) as caught:
        await setup[3].cleanup()
    assert 'private-backend-detail' not in str(caught.value)
    assert (await setup[3].status(prep.oauth_ref))['cleanup_pending'] == 1


async def test_confirmed_terminal_cleanup_reclaims_preparation_capacity(setup, monkeypatch):
    import dream.core.app_oauth_store as module
    monkeypatch.setattr(module, 'MAX_RECORDS', 2)
    prep = await prepared(setup)
    await setup[3].stage(prep, RESPONSE)
    with pytest.raises(ValueError):
        await prepared(setup)
    await setup[3].fence(prep.oauth_ref)
    await setup[3].cleanup()
    another = await prepared(setup)
    await setup[3].stage(another, RESPONSE)
    assert another.oauth_ref != prep.oauth_ref


async def test_stage_and_refresh_do_not_write_when_cleanup_capacity_is_full(setup, monkeypatch):
    import dream.core.app_oauth_store as module
    prep = await active(setup)
    monkeypatch.setattr(module, 'MAX_RECORDS', 2)
    calls = []
    async def exchange(_):
        calls.append(True)
        return RESPONSE
    with pytest.raises(ValueError):
        await setup[3].refresh(prep.oauth_ref, exchange)
    assert not calls and setup[4].writes == 1
    assert (await setup[3].read_tokens(prep.oauth_ref)).access_token == 'synthetic-access'
    await setup[3].fence(prep.oauth_ref)


async def test_implicit_http_transport_keeps_exact_raw_proposal(setup):
    from dataclasses import replace
    source, _, descriptor, store, _ = setup
    row = json.loads(source.read_text())['servers'][0]
    del row['transport']
    source.write_text(json.dumps({'servers': [row]}))
    bound = load_config(source)[0][0]
    prep = await store.prepare(bound, replace(descriptor, _bound=bound), 'client')
    assert 'transport' not in prep.proposed_entry
    await store.stage(prep, RESPONSE)
    source.write_text(json.dumps({'servers': [prep.proposed_entry]}))
    assert (await store.activate(prep, await store.publication_receipt(prep))).scopes == ('read',)


async def test_refresh_work_timeout_fences_and_never_replays(setup, monkeypatch):
    from dream.core import app_oauth_tokens as tokens
    prep = await active(setup)
    calls = []
    async def blocked(_):
        calls.append(True)
        await asyncio.Event().wait()
    monkeypatch.setattr(tokens, 'WORK_TIMEOUT', .1)
    with pytest.raises(ValueError):
        await setup[3].refresh(prep.oauth_ref, blocked)
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize'
    with pytest.raises(ValueError):
        await setup[3].refresh(prep.oauth_ref, blocked)
    assert len(calls) == 1


async def test_keyring_write_timeout_keeps_unknown_cleanup(setup, monkeypatch):
    import dream.core.app_oauth_store as module
    prep = await prepared(setup)
    async def stalled(*_):
        await asyncio.Event().wait()
    setup[4].write = stalled
    monkeypatch.setattr(module, 'KEYRING_TIMEOUT', .05)
    with pytest.raises(StoreError):
        await setup[3].stage(prep, RESPONSE)
    assert (await setup[3].status(prep.oauth_ref))['cleanup_unknown'] == 1


async def test_source_changes_during_exchange_refuse_candidate_write(setup):
    prep = await active(setup)
    writes = setup[4].writes
    async def changed(_):
        data = json.loads(setup[0].read_text())
        data['servers'].append({'name': 'unrelated', 'command': 'unused'})
        setup[0].write_text(json.dumps(data))
        return RESPONSE
    with pytest.raises(StoreError):
        await setup[3].refresh(prep.oauth_ref, changed)
    assert setup[4].writes == writes
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize'


async def test_active_capacity_refuses_activation_without_changing_existing_head(setup, monkeypatch):
    from dataclasses import replace
    import dream.core.app_oauth_store as module
    monkeypatch.setattr(module, 'MAX_ACTIVE', 1)
    first = await active(setup)
    source, _, descriptor, store, _ = setup
    data = json.loads(source.read_text())
    second = {'name': 'second', 'transport': 'http', 'url': 'https://resource.example/mcp',
              'connection_id': '3'*32, 'revision': '4'*32}
    data['servers'].append(second)
    source.write_text(json.dumps(data))
    bound = load_config(source)[0][1]
    prep = await store.prepare(bound, replace(descriptor, _bound=bound), 'client')
    await store.stage(prep, RESPONSE)
    data['servers'][1] = prep.proposed_entry
    source.write_text(json.dumps(data))
    with pytest.raises(StoreError):
        await store.activate(prep, await store.publication_receipt(prep))
    assert (await store.read_tokens(first.oauth_ref)).access_token == 'synthetic-access'
    assert (await store.status(prep.oauth_ref))['state'] == 'staged'


@pytest.mark.parametrize('field,value', [('issuer', None), ('transport', 'stdio'), ('refresh_supported', 'yes'),
                                      ('connection_id', 'bad'), ('owner', True)])
async def test_malformed_durable_binding_cannot_reach_keyring(setup, field, value):
    prep = await active(setup)
    store = setup[3]
    data = json.loads(store.path.read_text())
    data['records'][prep.oauth_ref]['binding'][field] = value
    store.path.write_text(json.dumps(data))
    calls = []
    async def fail(*_):
        calls.append(True)
        raise AssertionError('keyring must not be consulted')
    setup[4].read = fail
    with pytest.raises(StoreError):
        await store.read_tokens(prep.oauth_ref)
    assert not calls


async def test_held_short_lock_times_out_without_blocking_event_loop(setup, monkeypatch):
    import dream.core.app_oauth_store as module
    prep = await prepared(setup)
    monkeypatch.setattr(module, 'LOCK_TIMEOUT', .08)
    ticks = 0
    async def ticker():
        nonlocal ticks
        for _ in range(8):
            await asyncio.sleep(.01)
            ticks += 1
    with open(str(setup[3].path) + '.lock', 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        clock = asyncio.create_task(ticker())
        with pytest.raises(StoreError):
            await setup[3].fence(prep.oauth_ref)
        await clock
    assert ticks == 8
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'preparing'


async def test_expired_head_is_not_usable_and_refresh_remains_possible(setup):
    prep = await prepared(setup)
    await setup[3].stage(prep, RESPONSE | {'expires_in': 100})
    setup[0].write_text(json.dumps({'servers': [prep.proposed_entry]}))
    await setup[3].activate(prep, await setup[3].publication_receipt(prep))
    data = json.loads(setup[3].path.read_text())
    reference = data['records'][prep.oauth_ref]['head']
    data['records'][reference]['expires_at'] = 1
    setup[3].path.write_text(json.dumps(data))
    setup[4].values[reference]['tokens']['expires_at'] = 1
    with pytest.raises(StoreError):
        await setup[3].read_tokens(prep.oauth_ref)
    async def exchange(old):
        assert old.expires_at == 1
        return RESPONSE
    assert (await setup[3].refresh(prep.oauth_ref, exchange)).expiry_unknown


async def test_activation_receipt_is_invalid_after_source_replacement(setup):
    prep = await prepared(setup)
    await setup[3].stage(prep, RESPONSE)
    setup[0].write_text(json.dumps({'servers': [prep.proposed_entry]}))
    receipt = await setup[3].publication_receipt(prep)
    replacement = setup[0].with_suffix('.replacement')
    replacement.write_bytes(setup[0].read_bytes())
    os.replace(replacement, setup[0])
    with pytest.raises(StoreError):
        await setup[3].activate(prep, receipt)
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'staged'


async def test_exact_refresh_shards_bound_lock_file_growth(setup):
    store = setup[3]
    await prepared(setup)
    for value in range(40):
        reference = f'{value:08x}' + '0' * 24
        async with store._refresh_lock(reference):
            pass
    assert len(list(store.path.parent.glob(store.path.name + '.refresh-*.lock'))) == 32


async def test_concurrent_stage_reserves_one_write_and_does_not_fence_winner(setup):
    prep = await prepared(setup)
    store, ring = setup[3:]
    entered, release = asyncio.Event(), asyncio.Event()
    original = ring.write
    calls = 0
    async def blocked(*args):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        await original(*args)
    ring.write = blocked
    first = asyncio.create_task(store.stage(prep, RESPONSE))
    await entered.wait()
    second = asyncio.create_task(store.stage(prep, RESPONSE))
    await asyncio.sleep(.03)
    release.set()
    await first
    with pytest.raises(StoreError):
        await second
    assert calls == 1
    assert (await store.status(prep.oauth_ref))['state'] == 'staged'
