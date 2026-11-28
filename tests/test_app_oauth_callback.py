"""Strict App OAuth callbacks exercised through owned numeric loopback sockets."""
import asyncio
from urllib.parse import urlencode, urlsplit

import pytest

from dream.core.app_oauth_callback import AppCallback, CallbackError

STATE = 'synthetic-state-' + 'a' * 32
ISSUER = 'https://issuer.example/tenant'


async def exchange(uri, query, *, raw=None, host=None):
    url = urlsplit(uri)
    reader, writer = await asyncio.open_connection('127.0.0.1', url.port)
    request = raw or (f'GET {url.path}?{query} HTTP/1.1\r\nHost: {host or url.netloc}\r\n\r\n').encode()
    try:
        writer.write(request)
        await writer.drain()
        async with asyncio.timeout(2):
            return await reader.read(65536)
    finally:
        writer.close()
        await writer.wait_closed()


def query(**extra):
    return urlencode({'state': STATE, 'code': 'synthetic-code', 'iss': ISSUER} | extra)


async def test_success_is_numeric_private_and_one_shot():
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    assert urlsplit(uri).hostname == '127.0.0.1' and urlsplit(uri).port
    assert 'synthetic' not in repr(callback)
    response = await exchange(uri, query())
    assert response.startswith(b'HTTP/1.1 200') and b'synthetic-code' not in response
    assert await callback.wait(1) == 'synthetic-code'
    with pytest.raises(CallbackError):
        await callback.wait(1)
    with pytest.raises(OSError):
        await asyncio.open_connection('127.0.0.1', urlsplit(uri).port)
    await callback.close()


@pytest.mark.parametrize('bad', [
    'state=wrong&code=x', 'code=x',
    query() + '&state=' + STATE, query() + '&%73tate=' + STATE,
    query() + '&code=again', query() + '&iss=' + ISSUER,
    query() + '&extra=%', query() + '&extra=%GG', query() + '&extra=%ff',
    query() + '&extra=%00', query() + '&extra=x&extra=y',
])
async def test_unrelated_or_malformed_query_does_not_consume_attempt(bad):
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    try:
        assert (await exchange(uri, bad)).startswith(b'HTTP/1.1 400')
        assert (await exchange(uri, query())).startswith(b'HTTP/1.1 200')
        assert await callback.wait(1) == 'synthetic-code'
    finally:
        await callback.close()


@pytest.mark.parametrize('supported,values', [
    (True, {'state': STATE, 'code': 'x'}),
    (True, {'state': STATE, 'code': 'x', 'iss': 'https://wrong.example'}),
    (False, {'state': STATE, 'code': 'x', 'iss': 'https://wrong.example'}),
    (True, {'state': STATE, 'error': 'private-error', 'error_description': 'private-detail'}),
    (False, {'state': STATE, 'error': 'private-error', 'iss': 'https://wrong.example'}),
])
async def test_valid_state_issuer_mismatch_terminates_without_reflection(supported, values):
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=supported)
    uri = await callback.start()
    response = await exchange(uri, urlencode(values))
    assert b'private' not in response and b'wrong.example' not in response
    with pytest.raises(CallbackError) as caught:
        await callback.wait(1)
    assert 'private' not in str(caught.value) and 'wrong.example' not in str(caught.value)


async def test_optional_absent_issuer_and_literal_present_issuer():
    for values in ({'state': STATE, 'code': 'x'}, {'state': STATE, 'code': 'x', 'iss': ISSUER}):
        callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=False)
        uri = await callback.start()
        assert (await exchange(uri, urlencode(values))).startswith(b'HTTP/1.1 200')
        assert await callback.wait(1) == 'x'


@pytest.mark.parametrize('values', [
    {'state': STATE, 'code': 'x', 'error': 'private-error', 'iss': ISSUER},
    {'state': STATE, 'iss': ISSUER},
    {'state': STATE, 'code': '', 'iss': ISSUER},
    {'state': STATE, 'code': 'x' * 8193, 'iss': ISSUER},
    {'state': STATE, 'error': 'private-error', 'error_description': 'private-detail', 'iss': ISSUER},
])
async def test_invalid_authorization_result_has_fixed_terminal_error(values):
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    response = await exchange(uri, urlencode(values))
    assert b'private' not in response
    with pytest.raises(CallbackError) as caught:
        await callback.wait(1)
    assert 'private' not in str(caught.value)


@pytest.mark.parametrize('variant', ['host', 'duplicate-host', 'absolute', 'post', 'version', 'fragment', 'path', 'body', 'transfer', 'fold', 'headers', 'oversize', 'lf'])
async def test_strict_http_framing_cannot_consume_attempt(variant, monkeypatch):
    import dream.core.app_oauth_callback as module
    monkeypatch.setattr(module, 'IO_TIMEOUT', .08)
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    url = urlsplit(uri)
    target = url.path + '?' + query()
    line = f'GET {target} HTTP/1.1'
    headers = [f'Host: {url.netloc}']
    body = ''
    if variant == 'host': headers = [f'Host: localhost:{url.port}']
    elif variant == 'duplicate-host': headers.append(f'hOsT: {url.netloc}')
    elif variant == 'absolute': line = f'GET http://{url.netloc}{target} HTTP/1.1'
    elif variant == 'post': line = f'POST {target} HTTP/1.1'
    elif variant == 'version': line = f'GET {target} HTTP/1.0'
    elif variant == 'fragment': line = f'GET {target}#fragment HTTP/1.1'
    elif variant == 'path': line = f'GET /wrong?{query()} HTTP/1.1'
    elif variant == 'body': headers.append('Content-Length: 1'); body = 'x'
    elif variant == 'transfer': headers.append('Transfer-Encoding: chunked')
    elif variant == 'fold': headers.append(' folded')
    elif variant == 'headers': headers.extend(f'X-{i}: x' for i in range(64))
    elif variant == 'oversize': headers.append('X-Large: ' + 'x' * 16384)
    raw = ('\r\n'.join([line, *headers, '', '']) + body).encode()
    if variant == 'lf': raw = raw.replace(b'\r\n', b'\n')
    try:
        response = await exchange(uri, '', raw=raw)
        assert not response.startswith(b'HTTP/1.1 200')
        assert (await exchange(uri, query())).startswith(b'HTTP/1.1 200')
        assert await callback.wait(1) == 'synthetic-code'
    finally:
        await callback.close()


async def test_cancel_wait_closes_listener_and_partial_peers():
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    url = urlsplit(uri)
    reader, writer = await asyncio.open_connection('127.0.0.1', url.port)
    writer.write(b'GET /partial HTTP/1.1\r\n')
    await writer.drain()
    task = asyncio.create_task(callback.wait(60))
    await asyncio.sleep(.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await reader.read() == b''
    writer.close()
    await writer.wait_closed()
    assert not callback._tasks and not callback._writers
    with pytest.raises(OSError):
        await asyncio.open_connection('127.0.0.1', url.port)


async def test_cancel_start_repeatedly_waits_for_owned_server_teardown(monkeypatch):
    original = asyncio.start_server
    entered, release = asyncio.Event(), asyncio.Event()
    servers = []
    async def delayed(*args, **kwargs):
        server = await original(*args, **kwargs)
        servers.append(server)
        entered.set()
        await release.wait()
        return server
    monkeypatch.setattr(asyncio, 'start_server', delayed)
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    task = asyncio.create_task(callback.start())
    await entered.wait()
    address = servers[0].sockets[0].getsockname()
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not servers[0].is_serving()
    with pytest.raises(OSError):
        await asyncio.open_connection(*address)
    assert not callback._tasks and not callback._writers


async def test_peer_capacity_is_bounded_and_close_drains_all():
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    port = urlsplit(uri).port
    peers = [await asyncio.open_connection('127.0.0.1', port) for _ in range(17)]
    try:
        await asyncio.sleep(.01)
        assert len(callback._tasks) == 16 and len(callback._writers) == 16
        assert await peers[-1][0].read() == b''
        await callback.close()
        assert not callback._tasks and not callback._writers
        assert all(await asyncio.gather(*(r.read() for r, _ in peers))) is False
    finally:
        await callback.close()
        for _, writer in peers:
            writer.close()
            await writer.wait_closed()


async def test_timeout_drains_partial_request_and_listener():
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    reader, writer = await asyncio.open_connection('127.0.0.1', urlsplit(uri).port)
    try:
        with pytest.raises(CallbackError, match='timed out'):
            await callback.wait(.02)
        assert await reader.read() == b''
        assert not callback._tasks and not callback._writers
    finally:
        writer.close()
        await writer.wait_closed()


async def test_concurrent_callbacks_only_one_result():
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    url = urlsplit(uri)
    peers = [await asyncio.open_connection('127.0.0.1', url.port) for _ in range(2)]
    try:
        for index, (_, writer) in enumerate(peers):
            writer.write(f'GET {url.path}?{query(code=str(index))} HTTP/1.1\r\nHost: {url.netloc}\r\n\r\n'.encode())
        responses = await asyncio.gather(*(r.read() for r, _ in peers))
        assert sum(r.startswith(b'HTTP/1.1 200') for r in responses) == 1
        assert await callback.wait(1) in {'0', '1'}
    finally:
        await callback.close()
        for _, writer in peers:
            writer.close()
            await writer.wait_closed()


async def test_close_catches_accepted_task_before_first_execution(monkeypatch):
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    entered = asyncio.Event()
    async def not_yet_started(reader, writer):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(callback, '_handle', not_yet_started)
    uri = await callback.start()
    reader, writer = await asyncio.open_connection('127.0.0.1', urlsplit(uri).port)
    await entered.wait()
    await callback.close()
    assert await reader.read() == b''
    assert not callback._tasks and not callback._writers
    writer.close()
    await writer.wait_closed()


async def test_start_failure_is_fixed_and_owns_no_resources(monkeypatch):
    async def fail(*args, **kwargs):
        raise OSError('private-bound-address')
    monkeypatch.setattr(asyncio, 'start_server', fail)
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=False)
    with pytest.raises(CallbackError, match='could not start') as caught:
        await callback.start()
    assert 'private' not in str(caught.value)
    await callback.close()
    assert not callback._tasks and not callback._writers


async def test_query_field_cap_and_exact_code_byte_boundary():
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=False)
    uri = await callback.start()
    try:
        oversized = query() + ''.join(f'&extra{i}=x' for i in range(30))
        assert (await exchange(uri, oversized)).startswith(b'HTTP/1.1 400')
        assert (await exchange(uri, query(code='x' * 8192))).startswith(b'HTTP/1.1 200')
        assert len(await callback.wait(1)) == 8192
    finally:
        await callback.close()


@pytest.mark.parametrize('kwargs', [
    {'state': ''}, {'state': 'x\x00'}, {'issuer': ''}, {'issuer': 'x\n'},
    {'iss_supported': 1}, {'state': '\ud800'},
])
def test_invalid_constructor_has_private_error(kwargs):
    with pytest.raises(CallbackError):
        AppCallback(**({'state': STATE, 'issuer': ISSUER, 'iss_supported': True} | kwargs))


async def test_repeated_cancel_close_retains_accepted_cleanup(monkeypatch):
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    reader, writer = await asyncio.open_connection('127.0.0.1', urlsplit(uri).port)
    await asyncio.sleep(.01)
    accepted = next(iter(callback._writers))
    original = accepted.wait_closed
    entered, release = asyncio.Event(), asyncio.Event()
    async def slow_close():
        entered.set()
        await release.wait()
        await original()
    monkeypatch.setattr(accepted, 'wait_closed', slow_close)
    closing = asyncio.create_task(callback.close())
    await entered.wait()
    for _ in range(3):
        closing.cancel()
        await asyncio.sleep(.01)
    assert not closing.done()
    assert await reader.read() == b''
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert not callback._tasks and not callback._writers
    await callback.close()
    writer.close()
    await writer.wait_closed()


async def test_partial_peer_io_timeout_does_not_consume_callback(monkeypatch):
    import dream.core.app_oauth_callback as module
    monkeypatch.setattr(module, 'IO_TIMEOUT', .025)
    callback = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    uri = await callback.start()
    reader, writer = await asyncio.open_connection('127.0.0.1', urlsplit(uri).port)
    writer.write(b'GET /')
    await writer.drain()
    assert await reader.read() == b''
    writer.close()
    await writer.wait_closed()
    assert (await exchange(uri, query())).startswith(b'HTTP/1.1 200')
    assert await callback.wait(1) == 'synthetic-code'


async def test_per_attempt_paths_are_unique_and_start_is_single_use():
    first = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    second = AppCallback(state=STATE, issuer=ISSUER, iss_supported=True)
    try:
        first_uri, second_uri = await asyncio.gather(first.start(), second.start())
        assert urlsplit(first_uri).path != urlsplit(second_uri).path
        with pytest.raises(CallbackError):
            await first.start()
        await first.close()
        with pytest.raises(CallbackError):
            await first.start()
    finally:
        await asyncio.gather(first.close(), second.close())
