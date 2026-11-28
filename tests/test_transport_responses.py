"""Grok subscription pins from pi-ai 0.87.1 openai-responses.js:174-272.
Existing Responses fixtures are handwritten Q1 protocol examples, never live.
"""
import json
from pathlib import Path

import httpx
import pytest

from dream.core.backends.transports import base
from dream.core.backends.transports.responses import OpenAIResponsesTransport

FIXTURES = Path(__file__).parent / "transport_fixtures"


class Credentials:
    calls = 0
    async def bearer(self):
        self.calls += 1
        return f"fixture-grok-token-{self.calls}"


def transport(*, off=None):
    return OpenAIResponsesTransport(credentials=Credentials(), base_url="https://api.x.ai/v1", session_id="session",
        provider_key="xai", extra_headers={"referrer": "dream"}, timeout=httpx.Timeout(2),
        model_card={"id": "grok-4.7", "images": True, "thinking_levels": {"off": off, "high": "high"}})


def payload(**kwargs):
    return {"model": "grok-4.7", "messages": [{"role": "system", "content": "Dream rules"},
        {"role": "user", "content": "hello"}], "max_tokens": 8, "tool_choice": "auto",
        "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {"type": "object"}}}], **kwargs}


def test_xai_request_options():
    t = transport()
    for effort in (None, "high"):
        body = t.build(payload(**({"reasoning_effort": effort} if effort else {})))
        assert body["store"] is False and body["stream"] is True
        assert body["max_output_tokens"] == 16
        assert body["include"] == ["reasoning.encrypted_content"]
        assert "prompt_cache_retention" not in body
        assert body["input"][0] == {"role": "developer", "content": "Dream rules"}
        assert body["tools"][0]["strict"] is False
        if effort:
            assert body["reasoning"] == {"effort": "high", "summary": "auto"}
        else:
            assert "reasoning" not in body
    assert transport(off="none").build(payload(model="grok-4.3"))["reasoning"] == {"effort": "none"}


@pytest.mark.parametrize("fixture,finish", [("responses_text.sse", "stop"), ("responses_tool.sse", "tool_calls")])
async def test_grok_oauth_headers_and_stream(fixture, finish, monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, text=(FIXTURES / fixture).read_text())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = transport()
    try:
        result = await t.post(payload(reasoning_effort="high"))
        assert result.json()["choices"][0]["finish_reason"] == finish
        assert result.json()["choices"][0]["message"]["_provider"][t.api]["model"] == "grok-4.7"
        request = requests[-1]
        assert str(request.url) == "https://api.x.ai/v1/responses"
        assert request.headers["authorization"] == "Bearer fixture-grok-token-1"
        assert request.headers["referrer"] == "dream"
        assert request.headers["session_id"] == request.headers["x-client-request-id"] == "session"
        await t.post(payload())
        assert requests[-1].headers["authorization"] == "Bearer fixture-grok-token-2"
    finally:
        await t.aclose()


async def test_grok_rate_limit_retains_retry_after_and_scrubs_token(monkeypatch):
    def handle(request):
        return httpx.Response(429, headers={"retry-after": "7"}, json={"error": {
            "code": "rate_limit_exceeded", "message": request.headers["authorization"]}})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = transport()
    try:
        result = await t.post(payload())
        assert result.status_code == 429 and result.headers["retry-after"] == "7"
        assert result.json()["error"]["code"] == "rate_limit_exceeded"
        assert "fixture-grok-token" not in result.text
    finally:
        await t.aclose()


async def test_grok_stream_error_scrubs_token(monkeypatch):
    def handle(request):
        event = {"type": "error", "message": request.headers["authorization"]}
        return httpx.Response(200, text="data: " + json.dumps(event) + "\n\n")
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = transport()
    try:
        result = await t.post(payload())
        assert "error" in result.json()
        assert "fixture-grok-token" not in result.text
    finally:
        await t.aclose()
