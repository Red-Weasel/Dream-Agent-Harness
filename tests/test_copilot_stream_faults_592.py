"""DREAM-592: a Copilot connection that fails after HTTP 200 is a transport fault, not bad content.

The transport used to report a reset or a stall as `protocol_error`, which the backend's rule for asking again
(a passing failure before any output) does not accept, so a moment's network fault ended the turn. A refusal
whose error body stalled left as a bare TimeoutError, without its status or Retry-After. No account, no socket:
every response comes from an in-process httpx transport.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest

from dream.core import copilot_catalog as catalogs
from dream.core import frontier_runtime
from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports import base, copilot
from dream.core.backends.transports.copilot import CopilotTransport
from dream.core.providers import PROVIDERS
from test_copilot_catalog import Credentials, model
from test_transport_copilot import chat_events, payload


class _Faulty(httpx.AsyncByteStream):
    """A response body that delivers `chunks` and then fails as a real connection does."""

    def __init__(self, chunks=(), fault=None, hang=False):
        self.chunks, self.fault, self.hang, self.closed = chunks, fault, hang, False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.hang:
            await asyncio.Event().wait()
        if self.fault is not None:
            raise self.fault

    async def aclose(self):
        self.closed = True


def _serve(monkeypatch, bodies, endpoint="/chat/completions"):
    """Answer /models with one model and each inference request with the next of `bodies`; returns the requests."""
    requests, pending = [], list(bodies)

    def answer(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [model(endpoints=[endpoint])]})
        requests.append(request)
        body = pending.pop(0) if len(pending) > 1 else pending[0]
        return httpx.Response(200, stream=body) if isinstance(body, httpx.AsyncByteStream) else httpx.Response(200, text=body)

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    return requests


def _transport():
    return CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))


@pytest.mark.parametrize("endpoint", ["/responses", "/v1/messages", "/chat/completions"])
@pytest.mark.parametrize("fault,code", [
    (httpx.ReadError("connection reset by peer"), "transport_error"),
    (httpx.RemoteProtocolError("peer closed connection without sending complete message body"), "transport_error"),
    (httpx.ReadTimeout("no bytes"), "timeout"),
])
async def test_a_connection_fault_after_200_is_named_as_one(monkeypatch, endpoint, fault, code):
    stream = _Faulty(fault=fault)
    _serve(monkeypatch, [stream], endpoint)
    t = _transport()
    try:
        error = (await t.post(payload())).json()["error"]
        assert error["code"] == code
        assert code in openai_compat._PASSING_CODES       # the name the backend's retry rule knows
        assert stream.closed
    finally:
        await t.aclose()


async def test_a_stalled_stream_is_a_timeout(monkeypatch):
    monkeypatch.setattr(copilot, "IDLE_TIMEOUT", 0.03)
    stream = _Faulty(hang=True)
    _serve(monkeypatch, [stream])
    t = _transport()
    try:
        assert (await asyncio.wait_for(t.post(payload()), 2)).json()["error"]["code"] == "timeout"
        assert stream.closed
    finally:
        await t.aclose()


@pytest.mark.parametrize("wire", [b"data: {broken}\n\n", b"data: []\n\n",
                                  b'data: {"choices":[{"delta":5}]}\n\n', b"data: " + b"x" * (1024 * 1024 + 1)])
async def test_invalid_content_is_still_a_protocol_error(monkeypatch, wire):
    _serve(monkeypatch, [_Faulty(chunks=[wire])])
    t = _transport()
    try:
        assert (await t.post(payload())).json()["error"]["code"] == "protocol_error"
    finally:
        await t.aclose()


async def _backend():
    backend = OpenAICompatBackend(provider=replace(PROVIDERS["grok"], kind="openai"), model="fixture",
                                  system_prompt="Fixture", tools=[], permission_cb=None, transport=_transport())
    backend.set_request_limits(context_window=32768, max_output_tokens=256)
    await backend.connect()
    return backend


async def test_a_reset_before_the_first_token_is_asked_again(monkeypatch):
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.0, 0.0))
    requests = _serve(monkeypatch, [_Faulty(fault=httpx.ReadError("connection reset by peer")), chat_events()])
    backend = await _backend()
    try:
        events = [event async for event in backend.ask("Say hello")]
        assert not [e for e in events if e.kind == "error"]
        assert events[-1].kind == "result" and events[-1].data["subtype"] == "success"
        assert len(requests) == 2
        assert sum(e.kind == "system" and "trying again" in e.data for e in events) == 1
        assert [m["role"] for m in backend.messages] == ["system", "user", "assistant"]
    finally:
        await backend.disconnect()


async def test_a_reset_after_text_was_shown_is_not_asked_again(monkeypatch):
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.0, 0.0))
    partial = b'data: {"choices":[{"index":0,"delta":{"content":"half an ans"}}]}\n\n'
    requests = _serve(monkeypatch, [_Faulty(chunks=[partial], fault=httpx.ReadError("connection reset by peer")),
                                    chat_events()])
    backend = await _backend()
    try:
        events = [event async for event in backend.ask("Say hello")]
        assert [e.data for e in events if e.kind == "text_delta"] == ["half an ans"]
        assert events[-1].data["is_error"] and len(requests) == 1
    finally:
        await backend.disconnect()


def _serve_refusals(monkeypatch, *answers):
    """Answer /models with one model and each inference request with the next answer (the last repeats)."""
    requests = []

    def answer(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [model()]})
        requests.append(request)
        return answers[min(len(requests), len(answers)) - 1]()

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    return requests


async def test_a_refusal_whose_body_stalls_keeps_its_status_and_retry_after(monkeypatch):
    monkeypatch.setattr(frontier_runtime, "ERROR_BODY_TIMEOUT_S", 0.03)
    stream = _Faulty(chunks=[b'{"error":'], hang=True)
    _serve_refusals(monkeypatch, lambda: httpx.Response(429, headers={"retry-after": "7"}, stream=stream))
    t = _transport()
    try:
        response = await asyncio.wait_for(t.post(payload()), 2)
        assert response.status_code == 429 and response.headers["retry-after"] == "7"
        assert response.json()["error"]["code"] == "idle_timeout"
        assert stream.closed
    finally:
        await t.aclose()


async def test_a_stalled_refusal_is_retried_like_any_other(monkeypatch):
    monkeypatch.setattr(frontier_runtime, "ERROR_BODY_TIMEOUT_S", 0.03)
    monkeypatch.setattr(openai_compat, "_RETRY_BACKOFF_S", (0.0, 0.0, 0.0))
    requests = _serve_refusals(monkeypatch, lambda: httpx.Response(503, stream=_Faulty(hang=True)),
                               lambda: httpx.Response(200, text=chat_events()))
    backend = await _backend()
    try:
        async def turn():
            return [event async for event in backend.ask("Say hello")]
        events = await asyncio.wait_for(turn(), 3)
        assert not [e for e in events if e.kind == "error"]
        assert events[-1].data["subtype"] == "success" and len(requests) == 2
    finally:
        await backend.disconnect()


async def test_invalid_content_before_any_output_is_not_asked_again(monkeypatch):
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.0, 0.0))
    requests = _serve(monkeypatch, [_Faulty(chunks=[b"data: {broken}\n\n"]), chat_events()])
    backend = await _backend()
    try:
        events = [event async for event in backend.ask("Say hello")]
        assert events[-1].data["is_error"] and len(requests) == 1
    finally:
        await backend.disconnect()
