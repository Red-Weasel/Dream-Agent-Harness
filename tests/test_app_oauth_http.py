"""Owned OAuth discovery network boundary; no external network or credentials."""
import asyncio
import pytest

from dream.core.app_oauth_http import (
    DiscoveryHTTP, HTTPResult, OAuthDiscoveryError, validate_url, validate_addresses,
)


@pytest.mark.parametrize('url', ['http://public.example/a', 'https://a.example/x#secret',
    'https://user:secret@a.example/x', 'https://a.example/%2fprivate',
    'https://a.example/%252fprivate', 'https://a.example/../x',
    'https://a.example/%C0%AF', 'https://a.example/%FF', 'https://a.example:/x',
    'https://a.example/\\x', 'https://a.example/?secret=1'])
def test_url_refuses_unsafe_or_unsupported_identity(url):
    with pytest.raises(OAuthDiscoveryError):
        validate_url(url, role='authorization_metadata', resource_url='https://resource.example/mcp')


@pytest.mark.parametrize('ips', [['8.8.8.8', '127.0.0.1'], ['224.0.0.1'],
    ['::ffff:8.8.8.8'], ['64:ff9b::808:808'], ['2002:0808:0808::1'],
    ['2001::1'], ['192.0.0.9'], ['10.0.0.1'], ['fe80::1']])
def test_dns_rejects_entire_mixed_or_special_answer_set(ips):
    with pytest.raises(OAuthDiscoveryError):
        validate_addresses(ips, loopback=False)


class Writer:
    def __init__(self):
        self.data = b''
        self.closed = False
        self.transport = self
    def write(self, data): self.data += data
    async def drain(self): pass
    def close(self): self.closed = True
    async def wait_closed(self): pass
    def abort(self): self.closed = True


def fixture_client(response, *, resolver=None, authorize=None):
    seen = []
    writer = Writer()
    async def dns(host, port): return ['8.8.8.8']
    async def connect(ip, port, hostname, tls):
        seen.append((ip, port, hostname, tls))
        reader = asyncio.StreamReader()
        reader.feed_data(response)
        reader.feed_eof()
        return reader, writer
    return DiscoveryHTTP(resolver=resolver or dns, connector=connect), seen, writer


async def allowed(): return True


@pytest.mark.parametrize('role,fields,json_body,content_type,expected', [
    ('token', {'grant_type': 'authorization_code', 'code': 'private fixture'}, None,
     b'application/x-www-form-urlencoded', b'code=private+fixture'),
    ('registration', None, {'client_name': 'Dream', 'token_endpoint_auth_method': 'none'},
     b'application/json', b'"token_endpoint_auth_method":"none"'),
])
async def test_post_uses_same_numeric_policy_without_ambient_credentials(role, fields, json_body, content_type, expected, monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    client, seen, writer = fixture_client(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
    reply = await client.post('https://auth.example/exchange', role=role,
        resource_url='https://resource.example/mcp', authorize=allowed, fields=fields, json_body=json_body)
    assert reply.body == b'{}' and seen == [('8.8.8.8', 443, 'auth.example', True)]
    assert writer.data.startswith(b'POST /exchange HTTP/1.1\r\n')
    assert content_type in writer.data and expected in writer.data
    assert b'Authorization:' not in writer.data and b'Cookie:' not in writer.data and writer.closed


async def test_post_revoked_source_sends_no_bytes():
    client, seen, writer = fixture_client(b'')
    async def denied(): return False
    with pytest.raises(OAuthDiscoveryError):
        await client.post('https://auth.example/exchange', role='token',
            resource_url='https://resource.example/mcp', authorize=denied, fields={'code': 'private'})
    assert not seen and not writer.data


@pytest.mark.asyncio
async def test_numeric_connect_preserves_origin_and_never_forwards_credentials(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1/secret')
    client, seen, writer = fixture_client(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
    reply = await client.get('https://auth.example/tenant', role='authorization_metadata',
                             resource_url='https://resource.example/mcp', authorize=allowed)
    assert reply == HTTPResult(200, (('content-length', '2'),), b'{}')
    assert seen == [('8.8.8.8', 443, 'auth.example', True)]
    assert b'Host: auth.example\r\n' in writer.data
    assert b'Accept-Encoding: identity' in writer.data
    assert b'Authorization' not in writer.data and b'Cookie' not in writer.data
    assert writer.closed


@pytest.mark.asyncio
async def test_source_revoked_during_dns_has_zero_connects():
    current = True
    async def dns(host, port):
        nonlocal current
        current = False
        return ['8.8.8.8']
    async def authorize(): return current
    client, seen, writer = fixture_client(b'', resolver=dns)
    with pytest.raises(OAuthDiscoveryError, match='changed'):
        await client.get('https://auth.example', role='authorization_metadata',
                         resource_url='https://resource.example/mcp', authorize=authorize)
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [
    b'HTTP/1.1 302 Found\r\nLocation: https://secret.example/\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 999999\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nX-Secret: ' + b'x' * 17000,
    b'HTTP/1.1 200 OK\r\n' + b'X: a\r\n' * 65 + b'\r\n',
    b'HTTP/1.1 200 OK\r\nContent-Length: 65537\r\n\r\n',
])
async def test_framing_policy_fails_closed_and_closes(response):
    client, _, writer = fixture_client(response)
    with pytest.raises(OAuthDiscoveryError) as error:
        await client.get('https://auth.example', role='authorization_metadata',
                         resource_url='https://resource.example/mcp', authorize=allowed)
    assert 'secret' not in str(error.value) and writer.closed


@pytest.mark.asyncio
async def test_resource_headers_only_does_not_await_endless_sse():
    writer = Writer()
    async def connect(*args):
        reader = asyncio.StreamReader()
        reader.feed_data(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n')
        return reader, writer
    client = DiscoveryHTTP(connector=connect)
    reply = await asyncio.wait_for(client.get('http://127.0.0.1:1234/sse', role='resource',
        resource_url='http://127.0.0.1:1234/sse', authorize=allowed, headers_only=True), .5)
    assert reply.status == 200 and reply.body == b'' and writer.closed


@pytest.mark.parametrize('role', ['resource', 'resource_metadata', 'authorization_metadata'])
def test_loopback_exception_is_exact_resource_origin_only(role):
    resource = 'http://127.0.0.1:1234/sse'
    assert validate_url('http://127.0.0.1:1234/.well-known/oauth-protected-resource',
                        role=role, resource_url=resource)
    for url in ('http://127.0.0.1:1235/meta', 'http://127.0.0.2:1234/meta',
                'http://localhost:1234/meta', 'https://127.0.0.1:1234/meta'):
        with pytest.raises(OAuthDiscoveryError):
            validate_url(url, role=role, resource_url=resource)


async def oauth_request(client, url, operation, resource, authorize=allowed):
    if operation == 'metadata':
        return await client.get(url, role='authorization_metadata',
                                resource_url=resource, authorize=authorize)
    payload = ({'fields': {'grant_type': 'authorization_code', 'code': 'fixture'}}
               if operation == 'token' else {'json_body': {'client_name': 'Dream'}})
    return await client.post(url, role=operation, resource_url=resource,
                             authorize=authorize, **payload)


@pytest.mark.parametrize('operation', ['metadata', 'token', 'registration'])
@pytest.mark.parametrize('scheme,host,ip', [
    ('http', '127.0.0.1', '127.0.0.1'), ('https', '127.0.0.1', '127.0.0.1'),
    ('http', 'localhost', '::1'), ('http', '[::1]', '::1'),
])
async def test_local_oauth_uses_exact_configured_origin(operation, scheme, host, ip):
    async def dns(*args): return [ip]
    client, seen, writer = fixture_client(
        b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}', resolver=dns)
    origin = f'{scheme}://{host}:1234'
    reply = await oauth_request(client, origin + '/' + operation, operation, origin + '/mcp')
    assert reply.body == b'{}'
    assert seen == [(ip, 1234, host.strip('[]'), scheme == 'https')]
    method = 'GET' if operation == 'metadata' else 'POST'
    assert writer.data.startswith(f'{method} /{operation} HTTP/1.1\r\n'.encode())
    assert f'Host: {host}:1234\r\n'.encode() in writer.data
    assert b'Authorization:' not in writer.data and b'Cookie:' not in writer.data
    assert writer.closed


@pytest.mark.parametrize('operation', ['metadata', 'token', 'registration'])
@pytest.mark.parametrize('resource,url', [
    ('https://resource.example/mcp', 'http://127.0.0.1:1234/oauth'),
    ('https://resource.example/mcp', 'https://127.0.0.1:1234/oauth'),
    ('http://127.0.0.1:1234/mcp', 'http://127.0.0.1:1235/oauth'),
    ('http://127.0.0.1:1234/mcp', 'http://127.0.0.2:1234/oauth'),
    ('http://127.0.0.1:1234/mcp', 'http://localhost:1234/oauth'),
    ('http://127.0.0.1:1234/mcp', 'https://127.0.0.1:1234/oauth'),
    ('https://127.0.0.1:1234/mcp', 'http://127.0.0.1:1234/oauth'),
    ('https://10.0.0.1:1234/mcp', 'https://10.0.0.1:1234/oauth'),
])
async def test_local_oauth_exception_cannot_cross_resource_authority(operation, resource, url):
    client, seen, writer = fixture_client(b'')
    with pytest.raises(OAuthDiscoveryError):
        await oauth_request(client, url, operation, resource)
    assert not seen and not writer.data


@pytest.mark.parametrize('operation', ['metadata', 'token', 'registration'])
@pytest.mark.parametrize('host,answers', [
    ('localhost', ['127.0.0.1', '8.8.8.8']),
    ('localhost', ['::1', '10.0.0.1']),
    ('auth.example', ['8.8.8.8', '127.0.0.1']),
])
async def test_oauth_mixed_dns_answers_never_connect(operation, host, answers):
    async def dns(*args): return answers
    client, seen, writer = fixture_client(b'', resolver=dns)
    origin = f'https://{host}:1234'
    with pytest.raises(OAuthDiscoveryError):
        await oauth_request(client, origin + '/oauth', operation, origin + '/mcp')
    assert not seen and not writer.data


@pytest.mark.parametrize('operation', ['metadata', 'token', 'registration'])
async def test_local_oauth_revoked_source_sends_no_bytes(operation):
    client, seen, writer = fixture_client(b'')
    async def denied(): return False
    with pytest.raises(OAuthDiscoveryError, match='changed'):
        await oauth_request(client, 'http://127.0.0.1:1234/oauth', operation,
                            'http://127.0.0.1:1234/mcp', denied)
    assert not seen and not writer.data


@pytest.mark.parametrize('operation', ['metadata', 'token', 'registration'])
async def test_local_oauth_revoked_during_dns_sends_no_bytes(operation):
    current = True
    async def dns(*args):
        nonlocal current
        current = False
        return ['127.0.0.1']
    async def authorize(): return current
    client, seen, writer = fixture_client(b'', resolver=dns)
    with pytest.raises(OAuthDiscoveryError, match='changed'):
        await oauth_request(client, 'http://localhost:1234/oauth', operation,
                            'http://localhost:1234/mcp', authorize)
    assert not seen and not writer.data


@pytest.mark.parametrize('operation', ['token', 'registration'])
async def test_local_oauth_does_not_retry_post_after_incomplete_response(operation):
    client, seen, writer = fixture_client(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{')
    with pytest.raises(OAuthDiscoveryError):
        await oauth_request(client, 'http://127.0.0.1:1234/oauth', operation,
                            'http://127.0.0.1:1234/mcp')
    assert len(seen) == 1 and writer.data.count(b'POST /oauth ') == 1 and writer.closed


@pytest.mark.parametrize('operation', ['metadata', 'token', 'registration'])
async def test_local_oauth_real_http_transport(operation):
    requests = []
    done = asyncio.Event()
    async def serve(reader, writer):
        try:
            headers = await reader.readuntil(b'\r\n\r\n')
            length = next((int(line.split(b':', 1)[1]) for line in headers.split(b'\r\n')
                           if line.lower().startswith(b'content-length:')), 0)
            requests.append((headers, await reader.readexactly(length)))
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            done.set()
    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    try:
        reply = await oauth_request(DiscoveryHTTP(), origin + '/' + operation,
                                    operation, origin + '/mcp')
        await asyncio.wait_for(done.wait(), 1)
        assert reply.body == b'{}' and len(requests) == 1
        headers, body = requests[0]
        method = 'GET' if operation == 'metadata' else 'POST'
        assert headers.startswith(f'{method} /{operation} HTTP/1.1\r\n'.encode())
        assert f'Host: 127.0.0.1:{port}\r\n'.encode() in headers
        expected = {'metadata': b'', 'token': b'grant_type=authorization_code&code=fixture',
                    'registration': b'{"client_name":"Dream"}'}
        assert body == expected[operation]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('response,body', [
    (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n', b'{}'),
    (b'HTTP/1.1 200 OK\r\n\r\n{}', b'{}'),
    (b'HTTP/1.1 100 Continue\r\nX: y\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}', b'{}'),
])
async def test_maintained_parser_handles_chunked_eof_and_interim_headers(response, body):
    client, _, writer = fixture_client(response)
    result = await client.get('https://auth.example', role='authorization_metadata',
                             resource_url='https://resource.example', authorize=allowed)
    assert result.body == body and writer.closed


@pytest.mark.asyncio
async def test_interim_headers_share_one_budget():
    client, _, writer = fixture_client(b'HTTP/1.1 100\r\n' + b'X: y\r\n' * 64 +
        b'\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
    with pytest.raises(OAuthDiscoveryError):
        await client.get('https://auth.example', role='authorization_metadata',
                         resource_url='https://resource.example', authorize=allowed)
    assert writer.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [
    b'HTTP/1.2 103 Early Hints\r\n\r\n' + b'HTTP/1.1 103 Early Hints\r\nX: y\r\n\r\n' * 65 + b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\nX-Private-Trailer: secret\r\n\r\n',
])
async def test_unsupported_http_version_and_nonempty_trailers_are_refused(response):
    client, _, writer = fixture_client(response)
    with pytest.raises(OAuthDiscoveryError):
        await client.get('https://auth.example', role='authorization_metadata',
                         resource_url='https://resource.example', authorize=allowed)
    assert writer.closed


@pytest.mark.asyncio
async def test_connect_only_candidate_fallback_never_replays_http():
    writer = Writer()
    calls = []
    async def dns(host, port): return ['2001:4860:4860::8888', '8.8.8.8']
    async def connect(ip, port, host, tls):
        calls.append(ip)
        if len(calls) == 1:
            raise OSError('unreachable family')
        reader = asyncio.StreamReader()
        reader.feed_data(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
        reader.feed_eof()
        return reader, writer
    response = await DiscoveryHTTP(resolver=dns, connector=connect).get('https://auth.example',
        role='authorization_metadata', resource_url='https://resource.example', authorize=allowed)
    assert response.body == b'{}' and len(calls) == 2
    assert writer.data.count(b'GET ') == 1


@pytest.mark.asyncio
async def test_owned_transport_logs_do_not_include_response_headers_or_urls(caplog):
    import logging
    caplog.set_level(logging.DEBUG, logger='httpcore')
    client, _, _ = fixture_client(b'HTTP/1.1 401 Unauthorized\r\nX-Private: private-response\r\nContent-Length: 0\r\n\r\n')
    await client.get('https://auth.example/private-url', role='authorization_metadata',
                     resource_url='https://resource.example', authorize=allowed)
    assert 'private-response' not in caplog.text and 'private-url' not in caplog.text
    logging.getLogger('httpcore.connection').debug('unrelated logging remains visible')
    assert 'unrelated logging remains visible' in caplog.text


@pytest.mark.asyncio
async def test_queue_is_bounded_and_cancelled_waiters_release_capacity(monkeypatch):
    from dream.core import app_oauth_http as transport
    blocked = asyncio.Event()
    calls = 0
    async def dns(host, port):
        nonlocal calls
        calls += 1
        await blocked.wait()
        return ['8.8.8.8']
    client, _, _ = fixture_client(b'', resolver=dns)
    async def request():
        return await client.get('https://auth.example', role='authorization_metadata',
                                resource_url='https://resource.example', authorize=allowed)
    tasks = [asyncio.create_task(request()) for _ in range(20)]
    for _ in range(100):
        await asyncio.sleep(.001)
        if calls == 4:
            break
    assert calls == 4
    with pytest.raises(OAuthDiscoveryError, match='busy'):
        await request()
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(value, asyncio.CancelledError) for value in results)
    assert asyncio.get_running_loop()._dream_app_oauth_http_gate.pending == 0


@pytest.mark.asyncio
async def test_request_and_dns_deadlines_cover_resolver(monkeypatch):
    from dream.core import app_oauth_http as transport
    monkeypatch.setattr(transport, 'DNS_TIMEOUT', .03)
    async def dns(*args): await asyncio.Event().wait()
    client, seen, _ = fixture_client(b'', resolver=dns)
    with pytest.raises(OAuthDiscoveryError, match='timed out'):
        await asyncio.wait_for(client.get('https://auth.example', role='authorization_metadata',
            resource_url='https://resource.example', authorize=allowed), .5)
    assert seen == [] and asyncio.get_running_loop()._dream_app_oauth_http_gate.pending == 0


@pytest.mark.asyncio
async def test_real_numeric_socket_has_no_second_dns_lookup(monkeypatch):
    from dream.core import app_oauth_http as transport
    requests = []
    done = asyncio.Event()
    async def serve(reader, writer):
        try:
            requests.append(await reader.readuntil(b'\r\n\r\n'))
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            done.set()
    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    dns_calls = []
    async def dns(host, port):
        dns_calls.append(host)
        return ['127.0.0.1'] if len(dns_calls) == 1 else ['10.0.0.1']
    async def forbidden(*args, **kwargs): raise AssertionError('second DNS lookup')
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', forbidden)
    try:
        url = f'http://localhost:{port}/mcp'
        result = await DiscoveryHTTP(resolver=dns).get(url, role='resource', resource_url=url, authorize=allowed)
        assert result.body == b'{}' and dns_calls == ['localhost']
        assert f'Host: localhost:{port}'.encode() in requests[0]
        await asyncio.wait_for(done.wait(), 1)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_real_dns_helper_environment_and_bounded_response(monkeypatch):
    from dream.core import app_oauth_http as transport
    original = asyncio.create_subprocess_exec
    calls = []
    async def capture(*args, **kwargs):
        calls.append((args, kwargs))
        return await original(*args, **kwargs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', capture)
    result = await transport._resolve('127.0.0.1', 443)
    assert result == ['127.0.0.1']
    args, kwargs = calls[0]
    assert args[1] == '-I' and '127.0.0.1' not in args and kwargs['env'] == {}
    assert kwargs['start_new_session']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['cancel', 'timeout', 'flood'])
async def test_dns_process_group_reaped_on_cancel_timeout_and_flood(tmp_path, monkeypatch, mode):
    import os
    from dream.core import app_oauth_http as transport
    original = asyncio.create_subprocess_exec
    processes = []
    started = asyncio.Event()
    helper = tmp_path / 'resolver.py'
    helper.write_text("import sys,time\nsys.stdin.buffer.read()\n" +
                      ("sys.stdout.buffer.write(b'x'*1000000);sys.stdout.flush()\n" if mode == 'flood' else '') +
                      'time.sleep(60)\n')
    async def launch(*args, **kwargs):
        proc = await original(args[0], '-I', str(helper), **kwargs)
        processes.append(proc)
        started.set()
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(transport, 'DNS_TIMEOUT', .1 if mode == 'timeout' else 2)
    task = asyncio.create_task(transport._resolve('auth.example', 443))
    await started.wait()
    if mode == 'cancel':
        task.cancel()
    with pytest.raises((asyncio.CancelledError, OAuthDiscoveryError)):
        await asyncio.wait_for(task, 3)
    assert processes[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(processes[0].pid, 0)


@pytest.mark.asyncio
async def test_cancelled_request_retains_slot_until_owned_close_finishes(monkeypatch):
    from dream.core import app_oauth_http as transport
    connected, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writer = Writer()
    async def connect(*args):
        connected.set()
        return asyncio.StreamReader(), writer
    original = transport._close
    async def close(owned):
        closing.set()
        await release.wait()
        await original(owned)
    monkeypatch.setattr(transport, '_close', close)
    client = DiscoveryHTTP(connector=connect)
    task = asyncio.create_task(client.get('http://127.0.0.1:1234/mcp', role='resource',
        resource_url='http://127.0.0.1:1234/mcp', authorize=allowed))
    await connected.wait()
    task.cancel()
    await closing.wait()
    assert not task.done() and asyncio.get_running_loop()._dream_app_oauth_http_gate.pending == 1
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert writer.closed and asyncio.get_running_loop()._dream_app_oauth_http_gate.pending == 0


@pytest.mark.asyncio
async def test_hung_socket_shutdown_aborts_within_owned_deadline():
    class HungWriter(Writer):
        aborted = False
        async def wait_closed(self): await asyncio.Event().wait()
        def abort(self): self.aborted = True
    writer = HungWriter()
    async def connect(*args):
        reader = asyncio.StreamReader()
        reader.feed_data(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
        reader.feed_eof()
        return reader, writer
    result = await asyncio.wait_for(DiscoveryHTTP(connector=connect).get('http://127.0.0.1:1234/mcp',
        role='resource', resource_url='http://127.0.0.1:1234/mcp', authorize=allowed), 1)
    assert result.body == b'{}' and writer.aborted


@pytest.mark.asyncio
async def test_source_change_between_address_candidates_refuses_second_connect():
    current = True
    calls = []
    async def dns(*args): return ['8.8.8.8', '1.1.1.1']
    async def connect(ip, *args):
        nonlocal current
        calls.append(ip)
        current = False
        raise OSError('unreachable')
    async def authorize(): return current
    with pytest.raises(OAuthDiscoveryError, match='changed'):
        await DiscoveryHTTP(resolver=dns, connector=connect).get('https://auth.example',
            role='authorization_metadata', resource_url='https://resource.example', authorize=authorize)
    assert calls == ['8.8.8.8']


@pytest.mark.asyncio
async def test_bare_lf_headers_cannot_bypass_aggregate_field_budget():
    client, _, writer = fixture_client(b'HTTP/1.1 103 Early Hints\nX: y\n\n' * 65 +
                                      b'HTTP/1.1 200 OK\nContent-Length: 2\n\n{}')
    with pytest.raises(OAuthDiscoveryError):
        await client.get('https://auth.example', role='authorization_metadata',
                         resource_url='https://resource.example', authorize=allowed)
    assert writer.closed


@pytest.mark.asyncio
async def test_lf_in_body_remains_valid():
    client, _, _ = fixture_client(b'HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n{\n}\n')
    result = await client.get('https://auth.example', role='authorization_metadata',
                             resource_url='https://resource.example', authorize=allowed)
    assert result.body == b'{\n}\n'
