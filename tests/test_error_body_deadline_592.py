"""DREAM-592: a refused Chat Completions request cannot hold the turn on its error body.

A hosted provider's client has no read timeout by default (generation may take as long as it takes). A server
that answered 503 or 429 and then left the body open was read under that same unlimited timeout, so the turn
waited for ever and the retry rule was never reached. The body of a refusal is now read under its own short
deadline; the status and Retry-After are the response's own either way. No network: every response is made in
process.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from dream.core import frontier_runtime
from dream.core.backends import openai_compat
from test_backend_resilience import _backend, _Ctx, _Resp, _text_round

_REPLY = "".join(line + "\n\n" for line in _text_round("recovered"))
_PAYLOAD = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(frontier_runtime, "ERROR_BODY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(openai_compat, "_RETRY_BACKOFF_S", (0.0, 0.0, 0.0))


class _OpenBody(httpx.AsyncByteStream):
    """An error body the server starts and never finishes."""

    def __init__(self, first: bytes = b""):
        self.first, self.closed = first, False

    async def __aiter__(self):
        if self.first:
            yield self.first
        await asyncio.Event().wait()
        yield b""       # never reached

    async def aclose(self):
        self.closed = True


def _wire(backend, *answers):
    """A real httpx client with no read timeout, as a hosted provider's is; the last answer repeats."""
    calls = []

    def handler(request):
        calls.append(request)
        return answers[min(len(calls), len(answers)) - 1]()

    backend._client = httpx.AsyncClient(base_url="http://x/v1", transport=httpx.MockTransport(handler),
                                        timeout=httpx.Timeout(None, connect=15.0))
    return calls


async def _refused(backend):
    """Open the stream for a request every answer refuses; the failure it ends with."""
    with pytest.raises(openai_compat._RequestFailed) as failure:
        async with backend._stream_uncoordinated(dict(_PAYLOAD)):
            pytest.fail("a refused request has no stream to read")
    return failure.value


async def test_a_refusal_that_leaves_its_body_open_is_retried_and_the_turn_survives():
    b = _backend()
    body = _OpenBody()
    calls = _wire(b, lambda: httpx.Response(503, stream=body), lambda: httpx.Response(200, text=_REPLY))
    try:
        async def turn():
            return [event async for event in b.ask("hi")]
        events = await asyncio.wait_for(turn(), 3)
    finally:
        await b._client.aclose()
    assert not [e for e in events if e.kind == "error"]
    assert next(e.data for e in events if e.kind == "assistant_done") == "recovered"
    assert len(calls) == 2 and body.closed


async def test_a_stalled_refusal_keeps_its_status_and_retry_after(monkeypatch):
    waits = []
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: waits.append(wait) or 0.0)
    b = _backend()
    calls = _wire(b, lambda: httpx.Response(429, headers={"retry-after": "7"}, stream=_OpenBody(b'{"error":')))
    try:
        failure = await asyncio.wait_for(_refused(b), 3)
    finally:
        await b._client.aclose()
    assert failure.status == 429 and failure.code == "idle_timeout"
    assert "429" in str(failure) and "stalled" in str(failure)
    assert len(calls) == openai_compat._RETRY_ATTEMPTS
    assert waits == [7.0] * (openai_compat._RETRY_ATTEMPTS - 1)       # the header's own wait, before each retry


async def test_a_stalled_refusal_that_is_not_retryable_is_reported_once():
    b = _backend()
    calls = _wire(b, lambda: httpx.Response(400, stream=_OpenBody()))
    try:
        failure = await asyncio.wait_for(_refused(b), 3)
    finally:
        await b._client.aclose()
    assert failure.status == 400 and len(calls) == 1


async def test_a_refusal_whose_body_arrives_is_read_as_before():
    b = _backend()
    calls = _wire(b, lambda: httpx.Response(503, json={"error": {"code": "overloaded", "message": "busy now"}}))
    try:
        failure = await asyncio.wait_for(_refused(b), 3)
    finally:
        await b._client.aclose()
    assert (failure.status, failure.code, failure.message) == (503, "overloaded", "busy now")
    assert len(calls) == openai_compat._RETRY_ATTEMPTS


async def test_a_client_without_httpx_streams_is_bounded_too():
    class Stalled(_Resp):
        async def aread(self):
            await asyncio.Event().wait()

    class Client:
        attempts = 0

        def stream(self, method, url, json=None):
            self.attempts += 1
            return _Ctx(resp=Stalled([], status=503) if self.attempts == 1 else _Resp(_text_round("recovered")))

    b = _backend()
    b._client = Client()

    async def turn():
        return [event async for event in b.ask("hi")]
    events = await asyncio.wait_for(turn(), 3)
    assert not [e for e in events if e.kind == "error"]
    assert b._client.attempts == 2
