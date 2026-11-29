"""Real legacy SSE transport fixtures; all sockets are loopback-only and temporary."""
import asyncio
from contextlib import asynccontextmanager
import socket

import httpx2 as httpx   # DREAM-791: the MCP library takes httpx2 objects
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from dream import mcp_client


@asynccontextmanager
async def loopback(app):
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='critical', lifespan='off', timeout_graceful_shutdown=1))
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(3):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(.01)
        yield f'http://127.0.0.1:{port}'
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 3)
        finally:
            sock.close()


@pytest.mark.asyncio
async def test_real_fastmcp_sse_roundtrip_and_owned_client_cleanup(monkeypatch):
    errors = []
    original_failure = mcp_client._failure
    def failure(exc, **kwargs):
        errors.append(repr(exc))
        return original_failure(exc, **kwargs)
    monkeypatch.setattr(mcp_client, "_failure", failure)
    server = MCPServer('fixture')
    @server.tool()
    def add(a: int, b: int) -> str:
        return str(a + b)
    original = httpx.AsyncClient
    clients_seen = []
    class Client(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            clients_seen.append(self)
            assert not self.follow_redirects and not self._trust_env
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    seen = []
    app = server.sse_app(host='127.0.0.1')
    async def logged(scope, receive, send):
        seen.append((scope['method'], dict(scope['headers'])))
        await app(scope, receive, send)
    async with loopback(logged) as url:
        owned = mcp_client.McpClients()
        async with asyncio.timeout(8):
            tools, warnings = await owned.start([{'name': 'events', 'transport': 'sse',
                                                 'url': url + '/sse', 'headers': {'Authorization': 'Bearer fixture'}}])
            try:
                assert not warnings, errors
                assert [t.name for t in tools] == ['events__add']
                assert (await tools[0].handler({'a': 2, 'b': 5}))['content'][0]['text'] == '7'
            finally:
                await owned.stop()
        assert owned._workers == {} and owned.servers == {}
    assert clients_seen and all(client.is_closed for client in clients_seen)
    assert {method for method, _ in seen} == {'GET', 'POST'}
    assert all(headers[b'accept-encoding'] == b'identity' for _, headers in seen)
    assert all(headers[b'authorization'] == b'Bearer fixture' for _, headers in seen)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, wait=False):
        self.chunks, self.wait, self.closed = chunks, wait, False
    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.wait:
            await asyncio.Event().wait()
    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['https://foreign.invalid/messages', '//foreign.invalid/messages',
                                  'http://user:secret@127.0.0.1/messages'])
async def test_sse_foreign_endpoint_refused_before_post(target, monkeypatch, caplog):
    seen = []
    stream = Chunks([f'event: endpoint\ndata: {target}\n\n'.encode()], wait=True)
    async def transport(request):
        seen.append(str(request.url))
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=stream)
    monkeypatch.setattr(mcp_client, 'START_TIMEOUT_S', .5)
    clients = mcp_client.McpClients(http_transport=httpx.MockTransport(transport))
    tools, warnings = await clients.start([{'name': 'events', 'transport': 'sse',
                                           'url': 'http://127.0.0.1/sse?private=secret'}])
    await clients.stop()
    assert not tools and warnings and len(seen) == 1 and stream.closed
    assert 'secret' not in str(warnings) + caplog.text
    assert target not in caplog.text


@pytest.mark.asyncio
async def test_sse_cancel_owns_stream_and_does_not_replay(monkeypatch):
    stream = Chunks([b': heartbeat\n\n'], wait=True)
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=stream)
    clients = mcp_client.McpClients(http_transport=httpx.MockTransport(handler))
    task = asyncio.create_task(clients.start([{'name': 'events', 'transport': 'sse', 'url': 'http://127.0.0.1/sse'}]))
    async with asyncio.timeout(2):
        while not requests:
            await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await clients.stop()
    assert len(requests) == 1 and stream.closed and not clients._workers


@pytest.mark.asyncio
@pytest.mark.parametrize('json_response', [False, True])
async def test_real_streamable_http_still_works(json_response):
    server = MCPServer('fixture')
    @server.tool()
    def echo(value: str) -> str:
        return value
    app = server.streamable_http_app(host='127.0.0.1', json_response=json_response)
    async with server.session_manager.run():
        async with loopback(app) as url:
            clients = mcp_client.McpClients()
            async with asyncio.timeout(8):
                tools, warnings = await clients.start([{'name': 'httpfixture', 'transport': 'http', 'url': url + '/mcp'}])
                try:
                    assert not warnings
                    assert (await tools[0].handler({'value': 'round-trip'}))['content'][0]['text'] == 'round-trip'
                finally:
                    await clients.stop()
            assert not clients.servers and not clients._workers


@pytest.mark.asyncio
async def test_sse_revoked_authorization_closes_without_replay(caplog):
    from starlette.responses import Response
    server = MCPServer('fixture')
    @server.tool()
    def ping() -> str:
        return 'pong'
    app = server.sse_app(host='127.0.0.1')
    denied = False
    refused = []
    async def authenticated(scope, receive, send):
        if denied and scope['method'] == 'POST':
            refused.append(scope['method'])
            return await Response('private-marker', status_code=401)(scope, receive, send)
        await app(scope, receive, send)
    async with loopback(authenticated) as url:
        clients = mcp_client.McpClients()
        tools, warnings = await clients.start([{'name': 'events', 'transport': 'sse', 'url': url + '/sse'}])
        try:
            assert not warnings and tools
            denied = True
            async with asyncio.timeout(2):
                result = await tools[0].handler({})
            assert result['is_error'] and '401' in str(result)
            assert 'private-marker' not in str(result) + caplog.text
            assert refused == ['POST'] and not clients.servers
        finally:
            await clients.stop()
