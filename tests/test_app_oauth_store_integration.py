"""OAuth grant authority across actual private config, processes and restarts.

The filesystem keyring is an explicit test dependency. It does not load an OS
keyring backend or access credentials outside the fixture's temporary directory.
"""
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from dream import config
from dream.core.app_oauth_discovery import OAuthDescriptor
from dream.mcp_client import load_config


class FileKeyring:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)

    def filename(self, binding, reference):
        key = json.dumps([binding, reference], sort_keys=True).encode()
        return self.path / hashlib.sha256(key).hexdigest()

    async def write(self, binding, reference, envelope):
        filename = self.filename(binding, reference)
        with os.fdopen(os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
            json.dump(envelope, output)
            output.flush()
            os.fsync(output.fileno())

    async def read(self, binding, reference):
        try:
            return json.loads(self.filename(binding, reference).read_text())
        except FileNotFoundError:
            return None

    async def delete(self, binding, reference):
        self.filename(binding, reference).unlink(missing_ok=True)


@pytest.fixture
def grant_fixture(tmp_path, monkeypatch):
    source = tmp_path / 'mcp.json'
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', source)
    monkeypatch.setattr(config, 'PLUGINS_DIR', tmp_path / 'plugins')
    source.write_text(json.dumps({'servers': [{
        'name': 'grant-fixture', 'transport': 'http',
        'url': 'https://resource.example.invalid/mcp',
        'connection_id': '1' * 32, 'revision': '2' * 32}]}))
    rows, warnings = load_config(source)
    assert not warnings and len(rows) == 1
    descriptor = OAuthDescriptor(
        resource=rows[0]['url'], issuer='https://issuer.example.invalid',
        authorization_endpoint='https://login.example.invalid/authorize',
        token_endpoint='https://token.example.invalid/exchange', registration_endpoint=None,
        scopes=('read', 'write'), supports_refresh=True,
        resource_metadata_url='https://resource.example.invalid/.well-known/oauth-protected-resource/mcp',
        resource_source='path',
        authorization_metadata_url='https://issuer.example.invalid/.well-known/oauth-authorization-server',
        _bound=rows[0])
    return source, rows[0], descriptor, tmp_path / 'grants.json', tmp_path / 'keyring'


def response(*, access='fixture-access', refresh='fixture-refresh', expiry=3600):
    value = {'access_token': access, 'token_type': 'Bearer',
             'refresh_token': refresh, 'scope': 'read write'}
    if expiry is not None:
        value['expires_in'] = expiry
    return value


async def staged(fixture, *, tokens=None):
    from dream.core.app_oauth_store import GrantStore
    source, bound, descriptor, state, keyring = fixture
    store = GrantStore(state, keyring=FileKeyring(keyring))
    preparation = await store.prepare(bound, descriptor, 'fixture-client', ('read', 'write'))
    await store.stage(preparation, tokens or response())
    return store, preparation


async def published(fixture, *, tokens=None):
    store, preparation = await staged(fixture, tokens=tokens)
    fixture[0].write_text(json.dumps({'servers': [preparation.proposed_entry]}))
    receipt = await store.publication_receipt(preparation)
    await store.activate(preparation, receipt)
    return store, preparation, await store.read_tokens(preparation.oauth_ref)


async def test_unpublished_stage_and_forged_receipt_cannot_authorize(grant_fixture):
    store, preparation = await staged(grant_fixture)
    with pytest.raises(ValueError):
        await store.read_tokens(preparation.oauth_ref)
    with pytest.raises(ValueError):
        await store.publication_receipt(preparation)
    with pytest.raises(ValueError):
        await store.activate(preparation, {'published': True, 'oauth_ref': preparation.oauth_ref})
    assert 'fixture-access' not in grant_fixture[0].read_text()
    assert 'fixture-access' not in grant_fixture[3].read_text()


async def test_receipt_requires_exact_actual_proposed_entry(grant_fixture):
    store, preparation = await staged(grant_fixture)
    altered = copy.deepcopy(preparation.proposed_entry)
    altered['url'] = 'https://replacement.example.invalid/mcp'
    grant_fixture[0].write_text(json.dumps({'servers': [altered]}))
    with pytest.raises(ValueError):
        await store.publication_receipt(preparation)
    with pytest.raises(ValueError):
        await store.read_tokens(preparation.oauth_ref)


async def test_restart_reads_only_exact_published_binding_and_fences_old_lease(grant_fixture):
    from dream.core.app_oauth_store import GrantStore
    store, preparation, lease = await published(grant_fixture)
    assert lease.access_token == 'fixture-access'
    assert await store.lease_current(lease)
    restarted = GrantStore(grant_fixture[3], keyring=FileKeyring(grant_fixture[4]))
    assert (await restarted.read_tokens(preparation.oauth_ref)).access_token == 'fixture-access'
    await restarted.fence(preparation.oauth_ref)
    assert not await store.lease_current(lease)
    with pytest.raises(ValueError):
        await store.read_tokens(preparation.oauth_ref)
    assert 'fixture-access' not in repr(lease) + repr(preparation)


async def test_unrelated_config_edit_preserves_grant_but_invalidates_captured_lease(grant_fixture):
    store, preparation, lease = await published(grant_fixture)
    document = json.loads(grant_fixture[0].read_text())
    document['servers'].append({'name': 'unrelated', 'command': 'unused-fixture-command'})
    grant_fixture[0].write_text(json.dumps(document))
    assert not await store.lease_current(lease)
    new_lease = await store.read_tokens(preparation.oauth_ref)
    assert new_lease.access_token == 'fixture-access' and await store.lease_current(new_lease)
    document['servers'][0]['revision'] = '3' * 32
    grant_fixture[0].write_text(json.dumps(document))
    assert not await store.lease_current(new_lease)
    with pytest.raises(ValueError):
        await store.read_tokens(preparation.oauth_ref)


async def test_unknown_expiry_is_explicit_and_not_inherited_on_refresh(grant_fixture):
    store, preparation, lease = await published(grant_fixture)
    assert lease.expires_at is not None and not lease.expiry_unknown
    async def exchange(previous):
        assert previous.refresh_token == 'fixture-refresh'
        return {'access_token': 'replacement-access', 'token_type': 'Bearer', 'scope': 'read'}
    replacement = await store.refresh(preparation.oauth_ref, exchange)
    assert replacement.access_token == 'replacement-access'
    assert replacement.refresh_token == 'fixture-refresh'
    assert replacement.scopes == ('read',)
    assert replacement.expiry_unknown and replacement.expires_at is None
    assert not await store.lease_current(lease)


async def _wait_file(path, timeout=5):
    async with asyncio.timeout(timeout):
        while not path.exists():
            await asyncio.sleep(.01)


_CHILD = r'''
import asyncio, json, os, sys
from pathlib import Path
request = json.load(sys.stdin)
sys.path.insert(0, request['tests'])
from test_app_oauth_store_integration import FileKeyring, response
from dream import config
from dream.core.app_oauth_store import GrantStore
config.MCP_CONFIG_PATH = Path(request['source'])
config.PLUGINS_DIR = Path(request['source']).parent / 'plugins'
async def main():
    store = GrantStore(Path(request['state']), keyring=FileKeyring(request['keyring']))
    async def exchange(previous):
        with open(request['counter'], 'a') as output:
            output.write('exchange\n'); output.flush(); os.fsync(output.fileno())
        Path(request['entered']).touch()
        if request['mode'] == 'crash':
            os._exit(71)
        while not Path(request['release']).exists():
            await asyncio.sleep(.01)
        return response(access='rotated-access', refresh='rotated-refresh')
    Path(request['started']).touch()
    try:
        await store.refresh(request['oauth_ref'], exchange)
    except ValueError:
        return 2
    return 0
sys.exit(asyncio.run(main()))
'''


async def child(fixture, oauth_ref, root, *, label, mode='hold'):
    request = {
        'tests': str(Path(__file__).parent.resolve()), 'source': str(fixture[0]),
        'state': str(fixture[3]), 'keyring': str(fixture[4]), 'oauth_ref': oauth_ref,
        'counter': str(root / 'counter'), 'entered': str(root / (label + '-entered')),
        'started': str(root / (label + '-started')), 'release': str(root / 'release'), 'mode': mode,
    }
    proc = await asyncio.create_subprocess_exec(sys.executable, '-c', _CHILD,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={'LANG': 'C.UTF-8'})
    proc.stdin.write(json.dumps(request).encode())
    await proc.stdin.drain()
    proc.stdin.close()
    return proc


async def finish_process(proc):
    try:
        async with asyncio.timeout(8):
            stdout, stderr = await proc.communicate()
        assert proc.returncode in (0, 2, 71), (stdout, stderr)
        return proc.returncode
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_other_process_refresh_does_not_delay_disconnect(grant_fixture, tmp_path):
    store, preparation, lease = await published(grant_fixture)
    proc = await child(grant_fixture, preparation.oauth_ref, tmp_path, label='refresh')
    try:
        await _wait_file(tmp_path / 'refresh-entered')
        async with asyncio.timeout(1):
            await store.fence(preparation.oauth_ref)
        assert not await store.lease_current(lease)
        (tmp_path / 'release').touch()
        assert await finish_process(proc) == 2
        assert (tmp_path / 'counter').read_text().splitlines() == ['exchange']
        with pytest.raises(ValueError):
            await store.read_tokens(preparation.oauth_ref)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_crashed_exchange_is_not_replayed_by_restarted_store(grant_fixture, tmp_path):
    from dream.core.app_oauth_store import GrantStore
    _, preparation, _ = await published(grant_fixture)
    proc = await child(grant_fixture, preparation.oauth_ref, tmp_path, label='crash', mode='crash')
    assert await finish_process(proc) == 71
    restarted = GrantStore(grant_fixture[3], keyring=FileKeyring(grant_fixture[4]))
    called = False
    async def must_not_replay(previous):
        nonlocal called
        called = True
        return response()
    with pytest.raises(ValueError):
        await restarted.refresh(preparation.oauth_ref, must_not_replay)
    assert not called
    assert (tmp_path / 'counter').read_text().splitlines() == ['exchange']
    with pytest.raises(ValueError):
        await restarted.read_tokens(preparation.oauth_ref)


async def test_competing_processes_exchange_only_once_for_the_same_head(grant_fixture, tmp_path):
    store, preparation, _ = await published(grant_fixture)
    first = await child(grant_fixture, preparation.oauth_ref, tmp_path, label='first')
    second = None
    try:
        await _wait_file(tmp_path / 'first-entered')
        second = await child(grant_fixture, preparation.oauth_ref, tmp_path, label='second')
        await _wait_file(tmp_path / 'second-started')
        # Both children have completed imports and entered their refresh call;
        # the first exchange remains blocked throughout this contention window.
        await asyncio.sleep(.1)
        assert (tmp_path / 'counter').read_text().splitlines() == ['exchange']
        (tmp_path / 'release').touch()
        first_code, second_code = await asyncio.gather(finish_process(first), finish_process(second))
        assert first_code == 0 and second_code in (0, 2)
        assert (tmp_path / 'counter').read_text().splitlines() == ['exchange']
        assert (await store.read_tokens(preparation.oauth_ref)).access_token == 'rotated-access'
    finally:
        for proc in (first, second):
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
