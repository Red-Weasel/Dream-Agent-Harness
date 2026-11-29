"""OAuth runtime requests use explicit private grants and fixture transports."""
import asyncio
import json
import time

import httpx2 as httpx   # DREAM-791: the MCP library takes httpx2 objects
import pytest

from dream import mcp_client, mcp_limits
from dream.core.app_oauth_runtime import RuntimeOAuth, default_grant_store
from dream.core.app_oauth_http import HTTPResult
from test_app_oauth_store import setup, active, prepared, RESPONSE


async def runtime(setup, http=None):
    prep = await active(setup)
    bound = mcp_client.load_config(setup[0])[0][0]
    return RuntimeOAuth(bound, setup[3], http=http), prep


def client(auth, inner):
    return httpx.AsyncClient(auth=auth, transport=mcp_limits.GuardedTransport(
        auth.endpoint, inner=auth.wrap_transport(inner)), trust_env=False, follow_redirects=False)


async def test_current_and_unknown_expiry_tokens_each_request(setup):
    auth, prep = await runtime(setup)
    seen = []
    async def handler(request):
        seen.append((request.method, request.headers['authorization']))
        return httpx.Response(200, json={})
    async with client(auth, httpx.MockTransport(handler)) as http:
        for method in ('GET', 'POST', 'DELETE'):
            await http.request(method, auth.endpoint)
    assert seen == [(method, 'Bearer synthetic-access') for method in ('GET', 'POST', 'DELETE')]


@pytest.mark.parametrize('status', [401, 403])
async def test_a_refused_version_question_does_not_cost_the_sign_in(setup, status):
    """DREAM-791: the 2026 version question is the first request every server now receives. An older server or
    its gateway may refuse a method it has never heard of with 401 or 403; that is not a refusal of the grant.
    The grant stays, and a refusal of the request that follows is still final."""
    auth, prep = await runtime(setup)
    seen = []
    async def handler(request):
        seen.append(request.headers.get('mcp-method'))
        return httpx.Response(status, text='private-remote-error')
    async with client(auth, httpx.MockTransport(handler)) as http:
        answer = await http.post(auth.endpoint, json={}, headers={
            'MCP-Protocol-Version': '2026-07-28', 'Mcp-Method': 'server/discover'})
        assert answer.status_code == status
        assert (await setup[3].status(prep.oauth_ref))['state'] != 'reauthorize', 'the sign-in is kept'
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.post(auth.endpoint, json={})
    assert seen == ['server/discover', None]
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize', 'the handshake refusal is final'


@pytest.mark.parametrize('status', [401, 403])
async def test_auth_refusal_never_replays_or_allows_background_reconnect(setup, status):
    auth, prep = await runtime(setup)
    seen = []
    async def handler(request):
        seen.append(request.method)
        return httpx.Response(status, text='private-remote-error')
    async with client(auth, httpx.MockTransport(handler)) as http:
        for method in ('POST', 'GET', 'DELETE'):
            with pytest.raises(mcp_limits.ProtocolLimitError) as caught:
                await http.request(method, auth.endpoint)
            assert 'private' not in str(caught.value)
    assert seen == ['POST']
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize'


async def test_source_change_during_body_wait_stops_actual_dispatch(setup):
    auth, _ = await runtime(setup)
    seen = []
    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            setup[0].write_text(setup[0].read_text() + ' ')
            yield b'{}'
    async with client(auth, httpx.MockTransport(handler)) as http:
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.post(auth.endpoint, content=Body())
    assert not seen


@pytest.mark.parametrize('extra', [ {'credential_ref': '3'*32}, {'headers': {'X-Secret': 'x'}}, {'transport': 'stdio', 'command': 'echo'} ])
def test_parser_refuses_oauth_mixed_auth_and_stdio(extra):
    row = {'name': 'fixture', 'url': 'https://resource.example/mcp', 'transport': 'http',
           'connection_id': '1'*32, 'revision': '2'*32, 'oauth_ref': '4'*32} | extra
    if extra.get('transport') == 'stdio':
        row.pop('url')
    rows, warnings = mcp_client.parse_config_document({'servers': [row]})
    assert not rows and warnings


async def activate_at(setup, url, transport='http', *, response=None):
    from dataclasses import replace
    source, _, descriptor, store, _ = setup
    row = json.loads(source.read_text())['servers'][0]
    row.update(url=url, transport=transport)
    source.write_text(json.dumps({'servers': [row]}))
    bound = mcp_client.load_config(source)[0][0]
    descriptor = replace(descriptor, resource=url, _bound=bound)
    prep = await store.prepare(bound, descriptor, 'fixture-client')
    await store.stage(prep, response or RESPONSE)
    source.write_text(json.dumps({'servers': [prep.proposed_entry]}))
    await store.activate(prep, await store.publication_receipt(prep))
    return mcp_client.load_config(source)[0][0], prep


@pytest.mark.parametrize('transport', ['http', 'sse'])
async def test_real_mcp_socket_session_reads_current_head_and_stops_after_401(setup, transport, monkeypatch):
    from contextlib import AsyncExitStack
    from mcp.server.mcpserver import MCPServer
    from starlette.responses import Response
    from test_mcp_sse_client import loopback
    from sse_starlette.sse import AppStatus
    # The test runs multiple independent Uvicorn servers in one process.
    # sse-starlette otherwise retains a prior server's shutdown flag globally.
    monkeypatch.setattr(AppStatus, 'should_exit', False)
    server = MCPServer('fixture')
    @server.tool()
    def ping() -> str:
        return 'pong'
    # Handshake era for HTTP: this test pins the session's GET stream beside its POSTs.
    from mcp_eras import handshake_era
    app = (handshake_era(server.streamable_http_app(host='127.0.0.1', json_response=True)) if transport == 'http'
           else server.sse_app(host='127.0.0.1'))
    seen = []
    denied = False
    async def logged(scope, receive, send):
        headers = dict(scope.get('headers', []))
        seen.append((scope['method'], headers.get(b'authorization'), denied))
        if denied:
            return await Response('private-refused', status_code=401)(scope, receive, send)
        await app(scope, receive, send)
    async with AsyncExitStack() as stack:
        if transport == 'http':
            await stack.enter_async_context(server.session_manager.run())
        url = await stack.enter_async_context(loopback(logged))
        bound, prep = await activate_at(setup, url + ('/mcp' if transport == 'http' else '/sse'), transport)
        clients = mcp_client.McpClients(oauth_store=setup[3])
        async with asyncio.timeout(10):
            tools, warnings = await clients.start([bound])
            try:
                assert not warnings and len(tools) == 1
                assert not (await tools[0].handler({}))['is_error']
                async def rotate(_):
                    return dict(RESPONSE, access_token='rotated-access')
                await setup[3].refresh(prep.oauth_ref, rotate)
                assert not (await tools[0].handler({}))['is_error']
                assert seen[-1][1] == b'Bearer rotated-access'
                denied = True
                result = await tools[0].handler({})
                assert result['is_error'] and 'private-refused' not in str(result)
            finally:
                await clients.stop()
        assert sum(is_denied for _, _, is_denied in seen) == 1
        assert all(token in (b'Bearer synthetic-access', b'Bearer rotated-access') for _, token, _ in seen)
        assert {method for method, _, _ in seen} >= {'GET', 'POST'}
        assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize'
        assert not clients.cleanup_pending


async def test_real_http_cleanup_delete_uses_current_token(setup, monkeypatch):
    from sse_starlette.sse import AppStatus
    monkeypatch.setattr(AppStatus, 'should_exit', False)
    from mcp.server.mcpserver import MCPServer
    from test_mcp_sse_client import loopback
    server = MCPServer('fixture')
    @server.tool()
    def ping() -> str: return 'pong'
    from mcp_eras import handshake_era      # the DELETE that ends a session exists only in the handshake era
    app = handshake_era(server.streamable_http_app(host='127.0.0.1', json_response=True))
    seen = []
    async def logged(scope, receive, send):
        seen.append((scope['method'], dict(scope['headers']).get(b'authorization')))
        await app(scope, receive, send)
    async with server.session_manager.run():
        async with loopback(logged) as url:
            bound, prep = await activate_at(setup, url + '/mcp')
            clients = mcp_client.McpClients(oauth_store=setup[3])
            tools, warnings = await clients.start([bound])
            assert tools and not warnings
            async def rotate(_): return dict(RESPONSE, access_token='cleanup-access')
            await setup[3].refresh(prep.oauth_ref, rotate)
            await clients.stop()
    assert ('DELETE', b'Bearer cleanup-access') in seen


async def test_expiry_refresh_uses_real_token_http_before_any_resource_request(setup, monkeypatch):
    from dream.core.app_oauth_http import DiscoveryHTTP
    requests, tasks = [], set()
    async def serve(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            header = await reader.readuntil(b'\r\n\r\n')
            length = int(next(line.split(b':', 1)[1] for line in header.split(b'\r\n') if line.lower().startswith(b'content-length:')))
            requests.append((header, await reader.readexactly(length)))
            body = json.dumps(dict(RESPONSE, access_token='http-refreshed', expires_in=3600)).encode()
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)
    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    async def dns(host, selected_port):
        assert host == 'issuer.example'
        return ['8.8.8.8']
    async def fixture_connect(ip, selected_port, hostname, tls):
        assert (ip, hostname, tls) == ('8.8.8.8', 'issuer.example', True)
        return await asyncio.open_connection('127.0.0.1', port)
    try:
        bound, prep = await activate_at(setup, 'https://resource.example/mcp', response=dict(RESPONSE, expires_in=60))
        later = time.time() + 120
        monkeypatch.setattr('dream.core.app_oauth_runtime.time.time', lambda: later)
        auth = RuntimeOAuth(bound, setup[3], http=DiscoveryHTTP(resolver=dns, connector=fixture_connect))
        seen = []
        async def handle(request):
            assert len(requests) == 1
            seen.append(request.headers['authorization'])
            return httpx.Response(200, json={})
        async with client(auth, httpx.MockTransport(handle)) as http:
            await asyncio.gather(*(http.get(auth.endpoint) for _ in range(4)))
        assert seen == ['Bearer http-refreshed'] * 4
        assert len(requests) == 1
        header, body = requests[0]
        assert b'POST /token HTTP/1.1' in header and b'authorization:' not in header.lower()
        assert b'grant_type=refresh_token' in body and b'resource=https%3A%2F%2Fresource.example%2Fmcp' in body
        assert b'refresh_token=synthetic-refresh' in body
    finally:
        server.close()
        await server.wait_closed()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_refresh_source_changed_during_dns_never_connects(setup, monkeypatch):
    from dream.core.app_oauth_http import DiscoveryHTTP
    bound, _ = await activate_at(setup, 'https://resource.example/mcp', response=dict(RESPONSE, expires_in=60))
    later = time.time() + 120
    monkeypatch.setattr('dream.core.app_oauth_runtime.time.time', lambda: later)
    connections, requests = [], []
    async def dns(host, port):
        setup[0].write_text(setup[0].read_text() + ' ')
        return ['8.8.8.8']
    async def connect(*args):
        connections.append(args)
        pytest.fail('Stale refresh reached a connector')
    auth = RuntimeOAuth(bound, setup[3], http=DiscoveryHTTP(resolver=dns, connector=connect))
    async def handle(request):
        requests.append(request)
        return httpx.Response(200, json={})
    async with client(auth, httpx.MockTransport(handle)) as http:
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.get(auth.endpoint)
    assert not connections and not requests


async def test_late_401_does_not_fence_new_head(setup):
    auth, prep = await runtime(setup)
    async def handle(request):
        async def rotate(_): return dict(RESPONSE, access_token='newer-token')
        await setup[3].refresh(prep.oauth_ref, rotate)
        return httpx.Response(401)
    async with client(auth, httpx.MockTransport(handle)) as http:
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.get(auth.endpoint)
    new = await setup[3].read_tokens(prep.oauth_ref)
    assert new.access_token == 'newer-token' and await setup[3].lease_current(new)


async def test_unbound_oauth_never_reads_keyring_or_dispatches(setup):
    auth, _ = await runtime(setup)
    async def forbidden(*args, **kwargs): pytest.fail('Untrusted config reached credentials')
    setup[3].read_tokens = forbidden
    invalid = RuntimeOAuth(dict(auth._bound), setup[3])
    async with client(invalid, httpx.MockTransport(forbidden)) as http:
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.get(invalid.endpoint)


async def test_cancelled_refresh_never_dispatches_and_requires_new_authorization(setup, monkeypatch):
    bound, prep = await activate_at(setup, 'https://resource.example/mcp', response=dict(RESPONSE, expires_in=60))
    later = time.time() + 120
    monkeypatch.setattr('dream.core.app_oauth_runtime.time.time', lambda: later)
    entered = asyncio.Event()
    class Blocked:
        calls = 0
        async def post(self, *args, **kwargs):
            await kwargs['authorize']()
            self.calls += 1
            entered.set()
            await asyncio.Event().wait()
    token_http = Blocked()
    auth = RuntimeOAuth(bound, setup[3], http=token_http)
    seen = []
    async def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})
    async with client(auth, httpx.MockTransport(handle)) as http:
        task = asyncio.create_task(http.get(auth.endpoint))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.get(auth.endpoint)
    assert not seen and token_http.calls == 1
    assert (await setup[3].status(prep.oauth_ref))['state'] == 'reauthorize'


@pytest.mark.parametrize('change', ['fence', 'header', 'root', 'entry'])
async def test_last_dispatch_guard_refuses_changed_authority_after_auth(setup, monkeypatch, tmp_path, change):
    from dream import config
    auth, prep = await runtime(setup)
    seen = []
    async def hook(request):
        if change == 'fence':
            await setup[3].fence(prep.oauth_ref)
        elif change == 'header':
            request.headers['authorization'] = 'Bearer substituted-token'
        elif change == 'root':
            monkeypatch.setattr(config, 'MCP_CONFIG_PATH', tmp_path / 'other.json')
        else:
            data = json.loads(setup[0].read_text())
            data['servers'][0]['revision'] = '6'*32
            setup[0].write_text(json.dumps(data))
    async def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})
    async with client(auth, httpx.MockTransport(handle)) as http:
        http.event_hooks['request'] = [hook]
        with pytest.raises(mcp_limits.ProtocolLimitError):
            await http.get(auth.endpoint)
    assert not seen


async def test_refusal_closes_response_and_keeps_errors_and_logs_private(setup, caplog):
    import logging
    auth, prep = await runtime(setup)
    class Body(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            yield b'private-response-body'
        async def aclose(self): self.closed = True
    body = Body()
    async def handle(request):
        logging.getLogger('httpcore.http11').debug('synthetic-access private-response-body')
        return httpx.Response(403, stream=body)
    with caplog.at_level(logging.DEBUG):
        async with client(auth, httpx.MockTransport(handle)) as http:
            with pytest.raises(mcp_limits.ProtocolLimitError) as caught:
                await http.get(auth.endpoint)
    assert body.closed and not auth._leases
    assert 'synthetic-access' not in caplog.text + str(caught.value)
    assert 'private-response-body' not in caplog.text + str(caught.value)


async def test_default_store_constructor_does_not_create_state(tmp_path, monkeypatch):
    from dream import config
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    store = default_grant_store()
    assert store.path == config.DATA_DIR / 'apps-oauth' / 'grants.json'
    assert not config.DATA_DIR.exists()


async def test_auth_admission_wait_is_bounded_without_token_or_network_work(setup, monkeypatch):
    from dream.core import app_oauth_tokens
    auth, _ = await runtime(setup)
    monkeypatch.setattr(app_oauth_tokens, 'WORK_TIMEOUT', .04)
    calls = []
    async def forbidden(*args, **kwargs):
        calls.append(True)
        pytest.fail('Waiting auth reached token/network work')
    setup[3].read_tokens = forbidden
    await auth._admission.acquire()
    try:
        async with client(auth, httpx.MockTransport(forbidden)) as http:
            with pytest.raises(mcp_limits.ProtocolLimitError):
                await http.get(auth.endpoint)
    finally:
        auth._admission.release()
    assert not calls


@pytest.mark.parametrize('status', [401, 403])
async def test_concurrent_final_validation_cannot_dispatch_after_rejection_latch(setup, status):
    auth, prep = await runtime(setup)
    validating, release_validation, closing, release_close = [asyncio.Event() for _ in range(4)]
    original = setup[3].lease_current
    calls = {}
    async def delayed(lease):
        task = asyncio.current_task()
        calls[task] = calls.get(task, 0) + 1
        result = await original(lease)
        if task.get_name() == 'waiting-resource' and calls[task] == 2:
            validating.set()
            await release_validation.wait()
        return result
    setup[3].lease_current = delayed
    seen = []
    class Closing(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b''
        async def aclose(self):
            closing.set()
            await release_close.wait()
    async def handle(request):
        seen.append(request.url.params.get('case'))
        if request.url.params.get('case') == 'reject':
            return httpx.Response(status, stream=Closing())
        return httpx.Response(200)
    async with client(auth, httpx.MockTransport(handle)) as http:
        waiting = asyncio.create_task(http.get(auth.endpoint + '?case=waiting'), name='waiting-resource')
        await asyncio.wait_for(validating.wait(), 2)
        rejected = asyncio.create_task(http.get(auth.endpoint + '?case=reject'))
        await asyncio.wait_for(closing.wait(), 2)
        assert auth._failed
        release_validation.set()
        try:
            outcomes = await asyncio.gather(waiting, return_exceptions=True)
        finally:
            release_close.set()
            await asyncio.gather(rejected, return_exceptions=True)
    assert seen == ['reject'], f'Dispatched after rejection latch: {seen}'
    assert isinstance(outcomes[0], mcp_limits.ProtocolLimitError)
