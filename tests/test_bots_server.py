"""The Bots runner's server (DREAM-300, B1): the page, the token, the boundary, the static mounts and the live socket.

Routes run through httpx's ASGI transport (no port); the websocket runs on a real loopback port with the
`websockets` client. No model, no bot process, nothing outside this process."""
import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
import websockets

import dream
from dream.bots import server as bots_server
from dream.bots.server import ASSETS, LIVE, MARKER, STATIC, BotsServer
from dream.core import sandbox_net

STATE = {"bots": [], "groups": [], "style": "clouds"}


def make(**kwargs) -> BotsServer:
    return BotsServer(state_provider=lambda: dict(STATE), **kwargs)


def client(server: BotsServer) -> httpx.AsyncClient:
    server.port = 8123
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1:8123")


def auth(server: BotsServer) -> dict:
    return {"X-Dream-Token": server.token}


def ws_scope(query: bytes, extra: list = ()) -> dict:
    """A websocket scope for driving the ASGI app directly (no port)."""
    return {"type": "websocket", "asgi": {"version": "3.0"}, "scheme": "ws", "path": "/ws", "raw_path": b"/ws",
            "root_path": "", "query_string": query, "server": ("127.0.0.1", 8123), "client": ("127.0.0.1", 5),
            "subprotocols": [], "headers": [(b"host", b"127.0.0.1:8123"), *extra]}


def connect_then_wait():
    """An ASGI receive(): the handshake's connect, then a page that never says anything."""
    calls = []

    async def receive():
        calls.append(1)
        if len(calls) == 1:
            return {"type": "websocket.connect"}
        await asyncio.Event().wait()

    return receive


async def test_index_swaps_the_sample_script_for_the_live_one(monkeypatch, tmp_path):
    template = (STATIC / "bots.html").read_text(encoding="utf-8")
    assert template.count(MARKER) == 1
    async with client(make()) as c:
        r = await c.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "bots-live.js" in r.text and "bots-sample.js" not in r.text
    assert r.text == template.replace(MARKER, LIVE)

    changed = tmp_path / "static"
    changed.mkdir()
    (changed / "bots.html").write_text("<html><body><script src=\"other.js\"></script></body></html>", encoding="utf-8")
    monkeypatch.setattr(bots_server, "STATIC", changed)
    async with client(make()) as c:
        r = await c.get("/")
    assert r.status_code == 500
    assert r.json() == {"error": "page template changed; the Bots page needs bots-sample.js and bots.js in bots.html"}


async def test_state_and_act_need_the_token():
    server = make()
    calls = []

    async def on_act(body):
        calls.append(body)
        if body.get("type") == "bad":
            raise ValueError("No such bot. Pick one from the list.")
        return {"id": "e1"}

    async with client(server) as c:
        assert (await c.get("/api/state")).status_code == 401
        assert (await c.get("/api/state", headers={"X-Dream-Token": "wrong"})).status_code == 401
        # a read never takes the token from the URL either
        assert (await c.get(f"/api/state?token={server.token}")).status_code == 401
        r = await c.get("/api/state", headers=auth(server))
        assert r.status_code == 200 and r.json() == STATE
        assert r.headers["cache-control"] == "no-store"
        r = await c.get("/api/state?brief=1", headers=auth(server))
        assert r.status_code == 200 and r.json() == {"needs": 0, "bots": 0, "running": 0}
        server.brief_provider = lambda: {"needs": 2, "bots": 3, "running": 1}
        r = await c.get("/api/state?brief=1", headers=auth(server))
        assert r.json() == {"needs": 2, "bots": 3, "running": 1}

        assert (await c.post("/api/act", json={"type": "send"})).status_code == 401
        r = await c.post("/api/act", headers=auth(server), json={"type": "send"})
        assert r.status_code == 503 and "Bots is still starting" in r.json()["error"]
        assert calls == []

        server.on_act = on_act
        r = await c.post("/api/act", headers=auth(server), json={"type": "bad", "p": {}})
        assert r.status_code == 400 and r.json() == {"error": "No such bot. Pick one from the list."}
        r = await c.post("/api/act", headers=auth(server), json={"type": "send", "p": {"text": "hi"}, "sel": None})
        assert r.status_code == 200 and r.json() == {"ok": True, "id": "e1"}
        assert calls[-1] == {"type": "send", "p": {"text": "hi"}, "sel": None}
        # the body must be a JSON object of at most 100 KiB
        r = await c.post("/api/act", headers=auth(server), content=b"[1, 2]")
        assert r.status_code == 400 and "object" in r.json()["error"]
        r = await c.post("/api/act", headers=auth(server), content=b'{"text": "' + b"x" * 100_001 + b'"}')
        assert r.status_code == 400 and "100 KiB" in r.json()["error"]
        r = await c.post("/api/act", headers=auth(server), content=b"{not json")
        assert r.status_code == 400
        # a plain (non-async) handler works too
        server.on_act = lambda body: {"echo": body["type"]}
        r = await c.post("/api/act", headers=auth(server), json={"type": "ping"})
        assert r.status_code == 200 and r.json() == {"ok": True, "echo": "ping"}


async def test_boundary_refuses_foreign_host_and_cross_site():
    server = make()
    async with client(server) as c:
        r = await c.get("/api/state", headers={**auth(server), "Host": "evil.test"})
        assert r.status_code == 403
        r = await c.post("/api/act", headers={**auth(server), "Origin": "http://other"}, json={"type": "send"})
        assert r.status_code == 403
        # the page's own origin passes the boundary (and meets the 503 of a server without a host)
        r = await c.post("/api/act", headers={**auth(server), "Origin": "http://127.0.0.1:8123"}, json={"type": "send"})
        assert r.status_code == 503


async def test_static_mounts():
    async with client(make()) as c:
        r = await c.get("/bots.css")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")
        assert r.content == (STATIC / "bots.css").read_bytes()
        r = await c.get("/clouds/spark.png")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        r = await c.get("/assets/provider-logos/claude.svg")
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
        assert r.content == (ASSETS / "provider-logos" / "claude.svg").read_bytes()
        assert (await c.get("/nope.js")).status_code == 404
        assert (await c.get("/clouds/")).status_code == 404
        r = await c.get("/../x")
        assert r.status_code == 404
        r = await c.get("/..%2F..%2Fpyproject.toml")
        assert r.status_code == 404
        assert b"[project]" not in r.content


async def test_html_headers():
    async with client(make()) as c:
        r = await c.get("/")
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["content-security-policy"] == "frame-ancestors 'none'"
        r = await c.get("/bots.css")
        assert "content-security-policy" not in r.headers


async def test_websocket_hello_snapshot_and_push(monkeypatch):
    monkeypatch.setattr(bots_server, "PING_SECONDS", 0.05)
    state = {"bots": [], "groups": [], "style": "clouds"}
    server = BotsServer(state_provider=lambda: state)
    url = await server.start()
    try:
        assert url == f"http://127.0.0.1:{server.port}/#token={server.token}"
        assert sandbox_net.OWN_SERVICES[server.port] == "Bots"
        base = f"ws://127.0.0.1:{server.port}"
        async with websockets.connect(f"{base}/ws?token={server.token}", proxy=None) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 2))
            assert hello == {"kind": "hello", "data": {"runner": {"pid": os.getpid(), "version": dream.__version__}}}
            assert json.loads(await asyncio.wait_for(ws.recv(), 2)) == {"kind": "snapshot", "data": state}
            assert server.client_count == 1
            assert json.loads(await asyncio.wait_for(ws.recv(), 2)) == {"kind": "ping"}
            server.push({"bots": [{"id": "scout"}]})
            while (message := json.loads(await asyncio.wait_for(ws.recv(), 2)))["kind"] == "ping":
                pass
            assert message == {"kind": "snapshot", "data": {"bots": [{"id": "scout"}]}}
            # a snapshot json cannot encode fails where push() is called; the socket is untouched
            with pytest.raises(TypeError):
                server.push({"when": Path("/tmp")})
            server.push({"bots": [{"id": "scout"}, {"id": "ivy"}]})
            while (message := json.loads(await asyncio.wait_for(ws.recv(), 2)))["kind"] == "ping":
                pass
            assert message == {"kind": "snapshot", "data": {"bots": [{"id": "scout"}, {"id": "ivy"}]}}
            assert server.client_count == 1
        async with asyncio.timeout(2):
            while server.client_count:
                await asyncio.sleep(0.01)
        # a wrong token is refused before the handshake completes
        with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
            async with websockets.connect(f"{base}/ws?token=wrong", proxy=None):
                pass
        assert refused.value.response.status_code == 403
        assert server.client_count == 0
    finally:
        await server.stop()
    assert server.port not in sandbox_net.OWN_SERVICES


async def test_websocket_wrong_token_closes_4401_and_cross_site_4403():
    """The close codes as the ASGI app sends them (a real client sees them as a refused handshake)."""
    server = make()

    async def handshake(query: bytes, extra: list) -> list:
        sent = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            sent.append(message)

        await server.app(ws_scope(query, extra), receive, send)
        return sent

    assert await handshake(b"token=wrong", []) == [{"type": "websocket.close", "code": 4401, "reason": ""}]
    assert await handshake(b"", []) == [{"type": "websocket.close", "code": 4401, "reason": ""}]
    sent = await handshake(f"token={server.token}".encode(), [(b"origin", b"http://other")])
    assert sent == [{"type": "websocket.close", "code": 4403}]
    assert server.client_count == 0


async def test_websocket_raises_a_worker_failure_and_forgets_the_client(monkeypatch):
    """A failure while sending (anything but the page closing) is raised out of the handler, so the server logs it
    instead of dropping the socket silently; the client is forgotten either way."""
    monkeypatch.setattr(bots_server, "PING_SECONDS", 0.01)
    server = make()
    sent = []

    async def send(message):
        sent.append(message)
        if message["type"] == "websocket.send" and len(sent) > 3:
            # The ping after hello and snapshot. Not an OSError: Starlette turns that into WebSocketDisconnect, the
            # page closing, which is no failure.
            raise ValueError("the sender broke")

    with pytest.raises(ValueError, match="the sender broke"):
        await server.app(ws_scope(f"token={server.token}".encode()), connect_then_wait(), send)
    assert [m["type"] for m in sent] == ["websocket.accept", "websocket.send", "websocket.send", "websocket.send"]
    assert server.client_count == 0


async def test_websocket_forgets_the_client_when_cancelled_twice(monkeypatch):
    """A direct Task.cancel() while the handler is already joining its workers (a second cancel) still unregisters
    the client, so a dead socket never stays in the push list."""
    monkeypatch.setattr(bots_server, "PING_SECONDS", 0.01)
    server = make()
    sent = []

    async def send(message):
        sent.append(message)
        if len(sent) > 3:
            try:
                await asyncio.Event().wait()  # the ping never completes...
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # ...and the sender is slow to let go
                raise

    handler = asyncio.create_task(server.app(ws_scope(f"token={server.token}".encode()), connect_then_wait(), send))
    async with asyncio.timeout(2):
        while len(sent) < 4:
            await asyncio.sleep(0.005)
    assert server.client_count == 1
    handler.cancel()
    await asyncio.sleep(0.01)  # the handler is now joining its workers under its shield
    handler.cancel()
    await asyncio.wait([handler], timeout=2)
    assert handler.cancelled()
    assert server.client_count == 0


def test_push_drops_the_oldest_when_a_client_is_slow(monkeypatch):
    monkeypatch.setattr(bots_server, "QUEUE_SIZE", 2)
    server = make()
    queue = bots_server.client_queue()
    server._clients[object()] = queue
    for n in range(3):
        server.push({"n": n})
    # serialized once, in push(): every socket's sender gets the same text
    assert [json.loads(queue.get_nowait())["data"] for _ in range(2)] == [{"n": 1}, {"n": 2}]
    assert queue.empty()
