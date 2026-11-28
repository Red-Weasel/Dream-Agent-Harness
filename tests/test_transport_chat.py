"""The chat-completions passthrough (DREAM providers, Q1): the client the backend builds today, behind the transport
seam. Every request goes to a loopback http.server playing a hand-written chat-completions SSE fixture; nothing else
is reached (the loopback-only guard stands in for P1's conftest guard until it lands)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from dream.core.backends.transports import base
from dream.core.backends.transports.chat import ChatCompletionsTransport

FIXTURES = Path(__file__).parent / "transport_fixtures"
TIMEOUT = httpx.Timeout(30.0, read=60.0, connect=15.0)


class _LoopbackOnly(httpx.AsyncBaseTransport):
    """Only 127.0.0.1, ::1 and localhost are reached; anything else is refused before a connection is attempted."""

    def __init__(self):
        self.inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        if request.url.host not in {"127.0.0.1", "::1", "localhost"}:
            raise RuntimeError(f"tests never reach {request.url.host}")
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


class _ChatServer(BaseHTTPRequestHandler):
    """POST /v1/chat/completions: the SSE fixture for a streamed request, a JSON body otherwise."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = json.loads(raw) if raw else None
        self.server.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                     "body": payload})
        if payload and payload.get("stream"):
            body, kind = (FIXTURES / "chat_text.sse").read_bytes(), "text/event-stream"
        else:
            body, kind = json.dumps({
                "id": "chatcmpl-2", "object": "chat.completion", "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "Posted."}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}}).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server():
    http = ThreadingHTTPServer(("127.0.0.1", 0), _ChatServer)
    http.requests = []
    threading.Thread(target=http.serve_forever, daemon=True).start()
    try:
        yield http
    finally:
        http.shutdown()
        http.server_close()


@pytest.fixture(autouse=True)
def _loopback_guard(monkeypatch):
    monkeypatch.setattr(base, "TRANSPORT", _LoopbackOnly())


def _payload():
    return {"model": "m", "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
            "tools": [], "tool_choice": "auto", "stream": True, "temperature": 0.2, "max_tokens": 64,
            "stream_options": {"include_usage": True}}


def test_client_is_the_backend_client_of_today():
    transport = ChatCompletionsTransport(base_url="http://127.0.0.1:9/v1", api_key="k-fake", timeout=TIMEOUT)
    client = transport.client
    assert isinstance(client, httpx.AsyncClient)
    assert str(client.base_url) == "http://127.0.0.1:9/v1/"
    assert client.headers["authorization"] == "Bearer k-fake"
    assert client.timeout == TIMEOUT
    assert transport.timeout == TIMEOUT
    assert transport.api == "chat-completions" and transport.cache_sensitive is False


async def test_stream_yields_the_fixture_lines_and_post_returns_the_body(server):
    transport = ChatCompletionsTransport(base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key="k-fake",
                                         timeout=TIMEOUT)
    await transport.open()
    try:
        async with transport.stream(_payload()) as resp:
            assert resp.status_code == 200
            lines = [line async for line in resp.aiter_lines() if line]
        expected = [line for line in (FIXTURES / "chat_text.sse").read_text().splitlines() if line]
        assert lines == expected
        assert server.requests[-1]["path"] == "/v1/chat/completions"
        assert server.requests[-1]["headers"]["authorization"] == "Bearer k-fake"
        assert server.requests[-1]["body"] == _payload()

        posted = await transport.post({**_payload(), "stream": False})
        assert posted.status_code == 200
        assert posted.json()["choices"][0]["message"]["content"] == "Posted."
        assert "Posted." in posted.text
    finally:
        await transport.aclose()


async def test_oauth_credentials_win_over_the_api_key_and_are_read_per_request(server):
    class _Cred:
        token = "tok-fake-1"

        async def bearer(self):
            return self.token

    cred = _Cred()
    transport = ChatCompletionsTransport(base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key="k-unused",
                                         credentials=cred, timeout=TIMEOUT)
    await transport.open()
    try:
        async with transport.stream(_payload()) as resp:
            async for _ in resp.aiter_lines():
                pass
        assert server.requests[-1]["headers"]["authorization"] == "Bearer tok-fake-1"
        cred.token = "tok-fake-2"
        await transport.post({**_payload(), "stream": False})
        assert server.requests[-1]["headers"]["authorization"] == "Bearer tok-fake-2"
    finally:
        await transport.aclose()


async def test_opened_flips_with_open_and_aclose():
    transport = ChatCompletionsTransport(base_url="http://127.0.0.1:9/v1", api_key="", timeout=TIMEOUT)
    assert transport.opened is False
    await transport.open()
    assert transport.opened is True
    await transport.aclose()
    assert transport.opened is False
    assert transport.client.is_closed
    await transport.open()                       # a reopen after a disconnect gets a usable client again
    assert transport.opened is True and not transport.client.is_closed
    await transport.aclose()


async def test_loopback_guard_blocks_any_other_host():
    transport = ChatCompletionsTransport(base_url="https://example.invalid/v1", api_key="k-fake", timeout=TIMEOUT)
    await transport.open()
    try:
        with pytest.raises(RuntimeError, match="tests never reach example.invalid"):
            async with transport.stream(_payload()):
                pass
    finally:
        await transport.aclose()
