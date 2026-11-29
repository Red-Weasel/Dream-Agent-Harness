"""Official MCP client/server HTTP round-trips entirely inside ASGI; no sockets."""
import asyncio
import json

import httpx2 as httpx   # DREAM-791: the MCP library takes httpx2 objects
import pytest
from mcp.server.mcpserver import MCPServer
from starlette.responses import Response

from mcp_eras import handshake_era

from dream import mcp_client


def config(**changes):
    return {"name": "remote", "transport": "http", "url": "https://mcp.invalid/mcp?private=fixture",
            "headers": {"Authorization": "Bearer fixture-only"}, **changes}


def load(tmp_path, row):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"servers": [row]}))
    return mcp_client.load_config(path)


@pytest.mark.parametrize("url", ["https://mcp.invalid/mcp", "http://localhost:8000/mcp",
                                  "http://127.0.0.1:8000/mcp", "http://[::1]:8000/mcp"])
def test_supported_urls_and_explicit_headers_load(tmp_path, url):
    rows, warnings = load(tmp_path, config(url=url))
    assert warnings == [] and rows == [config(url=url)]


def test_url_only_infers_http_and_keeps_config_namespaced(tmp_path):
    row = config()
    del row["transport"]
    assert load(tmp_path, row) == ([config()], [])


@pytest.mark.parametrize("changes", [
    {"url": "http://remote.invalid/mcp"}, {"url": "http://localhost.remote.invalid/mcp"},
    {"url": "file:///tmp/mcp"}, {"url": "https://user:private-secret@mcp.invalid/mcp"},
    {"url": "https://mcp.invalid/mcp#private-secret"}, {"url": "https://mcp.invalid/mcp#"},
    {"url": "https://mcp.invalid/\rprivate-secret"}, {"url": "https://mcp.invalid/%0aprivate-secret"},
    {"url": "https://mcp.invalid:99999/mcp"}, {"url": "https:///mcp"}, {"url": []},
    {"command": "unused"}, {"transport": "stdio"}, {"args": []}, {"env": {}},
    {"headers": {"Authorization": "private-secret\r\nInjected: yes"}},
    {"headers": {"Bad Header": "private-secret"}}, {"headers": {"Authorization": 3}},
    {"headers": []}, {"headers": {"Authorization": "x" * 8193}},
])
def test_malformed_http_config_refused_without_echoing_sensitive_fields(tmp_path, changes):
    rows, warnings = load(tmp_path, config(**changes))
    assert rows == [] and len(warnings) == 1
    assert "private-secret" not in warnings[0] and "mcp.invalid" not in warnings[0]
    assert "fixture-only" not in warnings[0]


class TrackedASGI(httpx.ASGITransport):
    closed = False
    async def aclose(self):
        self.closed = True
        await super().aclose()


@pytest.mark.asyncio
async def test_real_mcp_initialize_list_call_auth_and_session_cleanup(monkeypatch):
    server = MCPServer("fixture")
    @server.tool()
    def add(a: int, b: int) -> str:
        """Add two fixture integers."""
        return str(a + b)
    # A server of the handshake era: this test pins the session it opens and the DELETE that ends it.
    app = handshake_era(server.streamable_http_app(host="mcp.invalid", json_response=True))
    seen, http_clients = [], []
    original = httpx.AsyncClient
    class Client(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            http_clients.append(self)
            assert self.follow_redirects is False and self._trust_env is False
            assert self.timeout.connect == 10 and self.timeout.read == mcp_client.CALL_TIMEOUT_S
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    async def authenticated(scope, receive, send):
        headers = dict(scope["headers"])
        seen.append((scope["method"], headers.get(b"authorization"), headers.get(b"mcp-session-id")))
        if headers.get(b"authorization") != b"Bearer fixture-only":
            return await Response(status_code=401)(scope, receive, send)
        await app(scope, receive, send)
    transport = TrackedASGI(app=authenticated)
    clients = mcp_client.McpClients(http_transport=transport)
    async with server.session_manager.run():
        async with asyncio.timeout(5):
            tools, warnings = await clients.start([config()])
            try:
                assert warnings == []
                assert [tool.name for tool in tools] == ["remote__add"]
                assert clients.servers == {"remote": ["add"]}
                assert "mcp.invalid" not in json.dumps(clients.servers)
                result = await tools[0].handler({"a": 3, "b": 4})
                assert result == {"content": [{"type": "text", "text": "7"}], "is_error": False}
            finally:
                await clients.stop()
    assert transport.closed and clients.servers == {} and clients._workers == {}
    assert http_clients and all(client.is_closed for client in http_clients)
    assert any(method == "DELETE" and sid for method, _, sid in seen)
    assert all(auth == b"Bearer fixture-only" for _, auth, _ in seen)


@pytest.mark.asyncio
async def test_authorization_loss_during_tool_call_is_a_safe_error():
    server = MCPServer("fixture")
    @server.tool()
    def ping() -> str:
        return "pong"
    app = server.streamable_http_app(host="mcp.invalid", json_response=True, stateless_http=True)
    denied = False
    async def authenticated(scope, receive, send):
        if denied:
            return await Response(status_code=401)(scope, receive, send)
        await app(scope, receive, send)
    transport = TrackedASGI(app=authenticated)
    clients = mcp_client.McpClients(http_transport=transport)
    async with server.session_manager.run():
        async with asyncio.timeout(5):
            tools, warnings = await clients.start([config()])
            assert not warnings and tools
            denied = True
            try:
                result = await tools[0].handler({})
                assert result["is_error"] is True
                text = result["content"][0]["text"]
                assert "401" in text and "authorization" in text
                assert "mcp.invalid" not in text and "fixture-only" not in text
                assert clients.servers == {}
            finally:
                await clients.stop()
    assert transport.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_http_failures_never_claim_ready_or_expose_url_headers(status):
    async def refuse(scope, receive, send):
        await Response("private-secret", status_code=status)(scope, receive, send)
    transport = TrackedASGI(app=refuse)
    clients = mcp_client.McpClients(http_transport=transport)
    async with asyncio.timeout(5):
        tools, warnings = await clients.start([config()])
        await clients.stop()
    assert tools == [] and clients.servers == {} and clients._workers == {}
    assert len(warnings) == 1 and str(status) in warnings[0]
    if status in (401, 403):
        assert "authorization" in warnings[0] and "connection is unavailable" in warnings[0]
    assert all(secret not in warnings[0] for secret in ("private-secret", "mcp.invalid", "fixture-only", "private=fixture"))
    assert transport.closed


@pytest.mark.asyncio
async def test_redirect_never_forwards_authorization(monkeypatch):
    requests = []
    async def redirect(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://other.invalid/steal"})
    clients = mcp_client.McpClients(http_transport=httpx.MockTransport(redirect))
    async with asyncio.timeout(5):
        tools, warnings = await clients.start([config()])
        await clients.stop()
    assert len(requests) == 1 and requests[0].url.host == "mcp.invalid"
    assert tools == [] and warnings and "307" in warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_http_start_timeout_cancel_close_owned_client(monkeypatch, cancel):
    started = asyncio.Event()
    async def hang(scope, receive, send):
        started.set()
        await asyncio.Event().wait()
    transport = TrackedASGI(app=hang)
    clients = mcp_client.McpClients(http_transport=transport)
    monkeypatch.setattr(mcp_client, "START_TIMEOUT_S", 2 if cancel else .03)
    task = asyncio.create_task(clients.start([config()]))
    await started.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        tools, warnings = await task
        assert not tools and "did not answer" in warnings[0]
    assert transport.closed and clients._workers == {} and clients.servers == {}
    await clients.stop()


@pytest.mark.asyncio
async def test_invalid_direct_config_never_opens_http():
    def never(request):
        pytest.fail("Invalid URL reached the network seam")
    clients = mcp_client.McpClients(http_transport=httpx.MockTransport(never))
    tools, warnings = await clients.start([config(url="http://remote.invalid/mcp")])
    await clients.stop()
    assert tools == [] and warnings
    assert "remote.invalid" not in warnings[0]
