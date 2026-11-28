"""Token validation and distinct keyring operations, with synthetic secrets only."""
import math
import pytest

from dream.core.app_oauth_tokens import TokenError, validate_tokens, TokenData, SERVICE


def test_unknown_expiry_and_scope_narrowing_are_explicit():
    token = validate_tokens({'access_token': 'access', 'token_type': 'Bearer', 'scope': 'read'}, ('read', 'write'), now=100)
    assert token.expires_at is None and token.expiry_unknown
    assert token.scopes == ('read',) and token.refresh_token is None
    assert 'access' not in repr(token)
    assert SERVICE == 'dream-app-oauth'


@pytest.mark.parametrize('expiry', [True, False, 0, -1, '3600', math.inf, math.nan, 1e309])
def test_invalid_expiry_fails(expiry):
    with pytest.raises(TokenError):
        validate_tokens({'access_token': 'access', 'token_type': 'Bearer', 'expires_in': expiry}, (), now=100)


@pytest.mark.parametrize('change', [
    {'access_token': ''}, {'access_token': 'x' * 8186}, {'access_token': 'bad\nvalue'},
    {'refresh_token': 'x' * 8193}, {'refresh_token': 'non-ascii-é'},
    {'scope': 'admin'}, {'scope': ['read']}, {'token_type': 'DPoP'},
])
def test_malformed_tokens_and_scope_expansion_fail_without_secret_errors(change):
    response = {'access_token': 'private-access', 'token_type': 'Bearer'} | change
    with pytest.raises(TokenError) as error:
        validate_tokens(response, ('read',), now=100)
    assert 'private-access' not in str(error.value)


def test_refresh_inheritance_only_after_validation_and_never_expiry():
    previous = TokenData('old-access', 'old-refresh', ('read',), 150)
    new = validate_tokens({'access_token': 'new-access', 'token_type': 'Bearer'}, ('read',), previous=previous, now=100)
    assert new.refresh_token == 'old-refresh' and new.scopes == ('read',)
    assert new.expires_at is None
    with pytest.raises(TokenError):
        validate_tokens({'access_token': 'new-access', 'token_type': 'Bearer', 'scope': 'write'},
                        ('read',), previous=previous, now=100)
    expiring = validate_tokens({'access_token': 'access', 'token_type': 'bearer', 'expires_in': 1.5}, (), now=100)
    assert expiring.expires_at == 101.5


def test_refresh_cannot_reexpand_a_previously_narrowed_grant():
    previous = TokenData('old-access', 'old-refresh', ('read',), None)
    response = {'access_token': 'new-access', 'token_type': 'Bearer'}
    assert validate_tokens(response, ('read', 'write'), previous=previous).scopes == ('read',)
    with pytest.raises(TokenError):
        validate_tokens(response | {'scope': 'write'}, ('read', 'write'), previous=previous)


def test_unrepresentable_expiry_has_fixed_validation_error():
    with pytest.raises(TokenError):
        validate_tokens({'access_token': 'x', 'token_type': 'Bearer', 'expires_in': 10 ** 1000}, ())


async def test_child_tasks_do_not_inherit_an_operation_capacity_bypass():
    import asyncio
    from dream.core.app_oauth_tokens import operation
    entered = 0
    release = asyncio.Event()
    async def child():
        nonlocal entered
        async with operation():
            entered += 1
            await release.wait()
    async with operation():
        tasks = [asyncio.create_task(child()) for _ in range(5)]
        try:
            await asyncio.sleep(.03)
            assert entered == 3
        finally:
            release.set()
            await asyncio.gather(*tasks)


async def test_capacity_refusal_is_bounded_and_cancellation_releases_waiters():
    import asyncio
    from dream.core.app_oauth_tokens import operation
    release = asyncio.Event()
    entered = 0
    async def hold():
        nonlocal entered
        async with operation():
            entered += 1
            await release.wait()
    tasks = [asyncio.create_task(hold()) for _ in range(20)]
    try:
        await asyncio.sleep(.03)
        assert entered == 4
        with pytest.raises(TokenError):
            async with operation():
                pytest.fail('capacity was bypassed')
        tasks[-1].cancel()
        await asyncio.gather(tasks[-1], return_exceptions=True)
        replacement = asyncio.create_task(hold())
        tasks.append(replacement)
        await asyncio.sleep(.01)
        assert not replacement.done()
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    async with operation():
        pass


@pytest.mark.parametrize('mode', ['hang', 'flood', 'malformed', 'duplicates', 'deep'])
async def test_owned_keyring_helper_failures_are_bounded_reaped_and_secret_free(monkeypatch, mode):
    import asyncio
    import os
    import sys
    from dream.core import app_oauth_tokens as module
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec
    owned = []
    scripts = {
        'hang': 'import time; time.sleep(60)',
        'flood': 'import os\nwhile True: os.write(1,b"x"*65536)',
        'malformed': 'print("secret-invalid-json")',
        'duplicates': 'print(\'{"ok":false,"ok":true,"value":"secret-value"}\')',
        'deep': 'print(\'{"ok":true,"value":\'+"["*40+"0"+"]"*40+"}")',
    }
    async def spawn(factory, *args, **kwargs):
        assert args[1] == '-I'
        assert 'PYTHONPATH' not in kwargs['env']
        assert kwargs['start_new_session']
        proc, protocol = await original(factory, sys.executable, '-c', scripts[mode], **kwargs)
        owned.append(proc)
        return proc, protocol
    monkeypatch.setattr(loop, 'subprocess_exec', spawn)
    monkeypatch.setattr(module, 'KEYRING_TIMEOUT', .15)
    binding = {'namespace': 'a' * 64, 'oauth_ref': 'b' * 32}
    with pytest.raises(TokenError) as error:
        await module.KeyringTokens().read(binding, 'c' * 32)
    assert 'secret' not in str(error.value)
    assert owned and owned[0].get_returncode() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(owned[0].get_pid(), 0)


async def test_cancelling_owned_helper_keeps_capacity_until_reaped(monkeypatch):
    import asyncio
    import os
    import sys
    from dream.core import app_oauth_tokens as module
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec
    ready = asyncio.Event()
    owned = []
    async def spawn(factory, *args, **kwargs):
        proc, protocol = await original(factory, sys.executable, '-c', 'import time; time.sleep(60)', **kwargs)
        owned.append(proc)
        ready.set()
        return proc, protocol
    monkeypatch.setattr(loop, 'subprocess_exec', spawn)
    task = asyncio.create_task(module.KeyringTokens().read({'namespace': 'a'*64, 'oauth_ref': 'b'*32}, 'c'*32))
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert owned[0].get_returncode() is not None
    assert asyncio.get_running_loop()._dream_oauth_token_gate.pending == 0
    with pytest.raises(ProcessLookupError):
        os.kill(owned[0].get_pid(), 0)


@pytest.mark.parametrize('scope', ['x' * 257, ' '.join(str(i) for i in range(129)), 'read\\write', 'read"write', 'read\twrite'])
def test_scope_bounds_are_applied_before_inheritance(scope):
    with pytest.raises(TokenError):
        validate_tokens({'access_token': 'x', 'token_type': 'Bearer', 'scope': scope}, ('read',))


def test_absolute_expiry_overflow_is_fixed_but_large_finite_expiry_remains_valid():
    response = {'access_token': 'x', 'token_type': 'Bearer', 'expires_in': 1e308}
    assert validate_tokens(response, (), now=100).expires_at == 1e308
    with pytest.raises(TokenError):
        validate_tokens(response, (), now=1e308)
    with pytest.raises(TokenError):
        validate_tokens(response, (), now=10 ** 1000)


def test_envelope_rejects_wrong_reference_and_binding():
    from dream.core.app_oauth_tokens import envelope, unpack
    binding = {'approved_scopes': ['read'], 'issuer': 'https://issuer.example'}
    token = TokenData('private-access', 'private-refresh', ('read',), None)
    document = envelope(binding, 'reference', token)
    assert unpack(document, binding, 'reference') == token
    for alternate, reference in ((binding | {'issuer': 'https://other.example'}, 'reference'), (binding, 'different')):
        with pytest.raises(TokenError) as error:
            unpack(document, alternate, reference)
        assert 'private' not in str(error.value)


async def test_detached_service_pipe_does_not_delay_owned_helper_cleanup(monkeypatch):
    import asyncio
    import sys
    import time
    from dream.core import app_oauth_tokens as module
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec
    owned = []
    # The synthetic external service lives for at most one second. It inherits
    # stdout intentionally; closing our transport must not wait for its EOF.
    script = ('import subprocess,sys; '
              'subprocess.Popen([sys.executable,"-c","import time; time.sleep(1)"],start_new_session=True); '
              'print(\'{"ok":true,"value":null}\',flush=True)')
    async def spawn(factory, *args, **kwargs):
        transport, protocol = await original(factory, sys.executable, '-c', script, **kwargs)
        owned.append(transport)
        return transport, protocol
    monkeypatch.setattr(loop, 'subprocess_exec', spawn)
    monkeypatch.setattr(module, 'KEYRING_TIMEOUT', .1)
    started = time.monotonic()
    try:
        with pytest.raises(TokenError):
            await module.KeyringTokens().read({'namespace': 'a'*64, 'oauth_ref': 'b'*32}, 'c'*32)
        assert time.monotonic() - started < .6
        assert owned[0].get_returncode() is not None
        assert asyncio.get_running_loop()._dream_oauth_token_gate.pending == 0
    finally:
        # Wait for the intentionally separate, bounded fake service to finish.
        await asyncio.sleep(1.1)


async def test_unfinished_helper_cleanup_retains_operation_capacity(monkeypatch):
    import asyncio
    import sys
    from dream.core import app_oauth_tokens as module
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec
    real_reap = module._reap
    release = asyncio.Event()
    async def spawn(factory, *args, **kwargs):
        return await original(factory, sys.executable, '-c', 'print(\'{"ok":true,"value":null}\')', **kwargs)
    async def delayed_reap(spawn, protocol):
        await real_reap(spawn, protocol)
        await release.wait()
    monkeypatch.setattr(loop, 'subprocess_exec', spawn)
    monkeypatch.setattr(module, '_reap', delayed_reap)
    monkeypatch.setattr(module, 'CLEANUP_TIMEOUT', .03)
    try:
        with pytest.raises(TokenError):
            await module.KeyringTokens().read({'namespace': 'a'*64, 'oauth_ref': 'b'*32}, 'c'*32)
        gate = loop._dream_oauth_token_gate
        assert gate.pending == 1 and len(gate.retiring) == 1
        assert gate.slots._value == 3
    finally:
        release.set()
        await asyncio.gather(*loop._dream_oauth_token_gate.retiring)
    assert gate.pending == 0 and gate.slots._value == 4


async def test_helper_closing_stdout_before_hanging_still_gets_reaped(monkeypatch):
    import asyncio
    import sys
    from dream.core import app_oauth_tokens as module
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec
    owned = []
    async def spawn(factory, *args, **kwargs):
        transport, protocol = await original(factory, sys.executable, '-c', 'import os,time; os.close(1); time.sleep(60)', **kwargs)
        owned.append(transport)
        return transport, protocol
    monkeypatch.setattr(loop, 'subprocess_exec', spawn)
    monkeypatch.setattr(module, 'KEYRING_TIMEOUT', .1)
    with pytest.raises(TokenError):
        await module.KeyringTokens().read({'namespace': 'a'*64, 'oauth_ref': 'b'*32}, 'c'*32)
    assert owned[0].get_returncode() is not None
    assert loop._dream_oauth_token_gate.pending == 0


async def test_actual_helper_protocol_uses_distinct_service_and_immutable_refs(tmp_path, monkeypatch):
    import asyncio
    import json
    import sys
    from dream.core import app_oauth_tokens as module
    database = tmp_path / 'synthetic-keyring.json'
    # Exercise the real helper entry point with a child-local fake OS backend.
    # No imported keyring package or owner service is reachable in this process.
    script = f'''
import json, os, pathlib, runpy, sys, types
path = pathlib.Path({str(database)!r})
class Backend: pass
Backend.__module__ = 'keyring.backends.SecretService'
class PasswordDeleteError(Exception): pass
fake = types.ModuleType('keyring')
fake.get_keyring = lambda: Backend()
fake.errors = types.SimpleNamespace(PasswordDeleteError=PasswordDeleteError)
def read():
    return json.loads(path.read_text()) if path.exists() else {{}}
def write(data):
    with os.fdopen(os.open(path, os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600),'w') as output:
        json.dump(data,output)
def get(service,key): return read().get(service,{{}}).get(key)
def put(service,key,value):
    data=read(); data.setdefault(service,{{}})[key]=value; write(data)
def delete(service,key):
    data=read()
    if key not in data.get(service,{{}}): raise PasswordDeleteError()
    del data[service][key]; write(data)
fake.get_password=get; fake.set_password=put; fake.delete_password=delete
sys.modules['keyring']=fake
runpy.run_path({module.__file__!r}, run_name='__main__')
'''
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec
    async def spawn(factory, *args, **kwargs):
        return await original(factory, sys.executable, '-I', '-c', script, **kwargs)
    monkeypatch.setattr(loop, 'subprocess_exec', spawn)
    ring = module.KeyringTokens()
    binding = {'namespace': 'a'*64, 'oauth_ref': 'b'*32, 'approved_scopes': ['read']}
    token = module.TokenData('synthetic-access', 'synthetic-refresh', ('read',), None)
    value = module.envelope(binding, 'c'*32, token)
    await ring.write(binding, 'c'*32, value)
    assert await ring.read(binding, 'c'*32) == value
    contents = json.loads(database.read_text())
    assert set(contents) == {'dream-app-oauth'}
    assert list(contents['dream-app-oauth']) == ['v1:' + 'a'*64 + ':' + 'b'*32 + ':' + 'c'*32]
    with pytest.raises(TokenError):
        await ring.write(binding, 'c'*32, value)
    await ring.delete(binding, 'c'*32)
    assert await ring.read(binding, 'c'*32) is None
