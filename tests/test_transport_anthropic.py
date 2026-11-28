"""Subscription wire fixtures authored from pi-ai 0.87.1 anthropic-messages.js
41-76, 401-600, 714-730, 771-925, 1030-1180. Synthetic text/signatures only.
"""
import asyncio
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends.transports import base
from dream.core.backends.transports.anthropic import (
    AnthropicMessagesTransport, CLIENT_VERSION, SYSTEM_PREFIX, OAUTH_BETAS, MANAGED_BETAS)
from dream.core.backends.transports.responses import reply_digest

FIXTURES = Path(__file__).parent / "transport_fixtures"


class Credentials:
    def __init__(self):
        self.count = 0

    async def current(self):
        self.count += 1
        return SimpleNamespace(access=f"fixture-oauth-token-{self.count}", refresh="fixture-refresh-token")


def transport(kind="adaptive", **kwargs):
    return AnthropicMessagesTransport(credentials=kwargs.pop("credentials", Credentials()),
        model_card={"id": "model", "thinking": kind, "temperature": True, "max_output": 64000},
        session_id="session", timeout=httpx.Timeout(2), **kwargs)


def payload(**kwargs):
    return {"model": "model", "messages": [{"role": "system", "content": "Dream instructions"},
              {"role": "user", "content": "hello"}], "max_tokens": 256, "temperature": .7,
            "tools": [{"type": "function", "function": {"name": "task", "description": "Do work",
                      "parameters": {"type": "object", "properties": {"task": {"type": "string"}}}}},
                     {"type": "function", "function": {"name": "skill", "parameters": {"type": "object"}}}],
            "tool_choice": "auto", **kwargs}


def signed_message(effort="high"):
    return {"role": "assistant", "content": "answer", "_provider": {"anthropic-messages": {
        "model": "model", "effort": effort, "digest": reply_digest("answer", None), "items": [
            {"type": "thinking", "thinking": "thought", "signature": "signed"}, {"type": "text", "text": "answer"}]}}}


def test_build_merges_messages_tools_and_cache_breakpoints():
    p = payload(reasoning_effort="xhigh")
    p["messages"].extend([{"role": "user", "name": "dream_note", "content": "note"},
        {"role": "assistant", "content": "answer"},
        {"role": "assistant", "name": "dream_verifier_report", "content": "report"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "one", "function": {"name": "task", "arguments": '{}'}},
            {"id": "two", "function": {"name": "read_file", "arguments": '{}'}}]},
        *[{"role": "tool", "tool_call_id": str(i), "content": "result"} for i in range(3)],
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
        {"role": "user", "content": "last"}])
    before = deepcopy(p)
    body = transport().build(p)
    assert p == before
    assert body["system"] == [{"type": "text", "text": SYSTEM_PREFIX, "cache_control": {"type": "ephemeral"}},
                              {"type": "text", "text": "Dream instructions", "cache_control": {"type": "ephemeral"}}]
    assert body["betas"] == list(OAUTH_BETAS)
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert [b.get("name") for b in body["messages"][1]["content"] if b["type"] == "tool_use"] == ["Task", "read_file"]
    assert len([b for b in body["messages"][2]["content"] if b["type"] == "tool_result"]) == 3
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert [t["name"] for t in body["tools"]] == ["Task", "Skill"]
    assert all(t["eager_input_streaming"] for t in body["tools"])
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["output_config"] == {"effort": "xhigh"}
    assert "temperature" not in body
    assert transport().build(payload(tool_choice="none"))["tool_choice"] == {"type": "none"}


def test_managed_thinking_retains_past_effort_and_active_boundary():
    p = payload(reasoning_effort="max")
    p["messages"] += [signed_message(), {"role": "user", "content": "next"}]
    body = transport("managed").build(p)
    assert body["betas"] == [*OAUTH_BETAS, *MANAGED_BETAS]
    assert body["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert body["output_config"] == {"effort": "high"}  # pi :879; active effort is the final message
    assert body["messages"][1] == {"role": "system", "content": [], "output_config": {"effort": "high"}}
    assert body["messages"][-1] == {"role": "system", "content": [], "output_config": {"effort": "max"}}


def test_budget_thinking_has_room_and_interleaved_beta():
    body = transport("budget").build(payload(reasoning_effort="xhigh"))
    assert body["thinking"]["budget_tokens"] == 16384
    assert body["max_tokens"] >= 17408
    assert "interleaved-thinking-2025-05-14" in body["betas"]
    assert "temperature" not in body
    assert transport("budget").build(payload())["temperature"] == .7


@pytest.mark.parametrize("fixture,content", [("anthropic_text.sse", "Fixture text."),
                                             ("anthropic_tool.sse", None), ("anthropic_thinking.sse", "Done.")])
async def test_stream_fixtures_and_oauth_headers(fixture, content, monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, text=(FIXTURES / fixture).read_text())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = transport("managed")
    try:
        p = payload(reasoning_effort="max")
        result = (await t.post(p)).json()
        message = result["choices"][0]["message"]
        assert message["content"] == content
        assert message["_provider"][t.api] == t.last_items()
        assert t.last_items()["effort"] == "max"
        if "tool" in fixture:
            assert message["tool_calls"][0]["function"] == {"name": "task", "arguments": '{"task":"fixture"}'}
            assert result["choices"][0]["finish_reason"] == "tool_calls"
        if "thinking" in fixture:
            assert message["reasoning_content"] == "Fixture reasoning."
            assert t.last_items()["items"][0]["signature"] == "fixture-signature"
        assert result["usage"]["prompt_tokens"] == 15
        assert result["usage"]["prompt_tokens_details"]["cached_tokens"] == 7
        request = requests[0]
        assert str(request.url) == "https://api.anthropic.com/v1/messages?beta=true"
        assert request.headers["authorization"] == "Bearer fixture-oauth-token-1"
        assert request.headers["user-agent"] == f"claude-cli/{CLIENT_VERSION}"
        assert request.headers["x-app"] == "cli"
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert request.headers["anthropic-dangerous-direct-browser-access"] == "true"
        assert set(request.headers["anthropic-beta"].split(",")) == {*OAUTH_BETAS, *MANAGED_BETAS}
        assert "betas" not in json.loads(request.content)  # SDK argument becomes a header on raw HTTP
        await t.post(p)
        assert requests[-1].headers["authorization"] == "Bearer fixture-oauth-token-2"
    finally:
        await t.aclose()


def test_signature_replay_requires_matching_message_and_model():
    t = transport("managed")
    p = payload(messages=[signed_message(), {"role": "user", "content": "next"}])
    assert "signed" in json.dumps(t.build(p))
    p["model"] = "another"
    assert "signed" not in json.dumps(t.build(p))
    p["model"] = "model"
    p["messages"][0]["content"] = "edited"
    assert "signed" not in json.dumps(t.build(p))


@pytest.mark.parametrize("status,raw", [(429, '{"error":{"type":"rate_limit_error","message":"slow"}}'),
    (200, 'data: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'),
    (200, 'data: {"type":"ping"}\n\n')])
async def test_errors(status, raw, monkeypatch):
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(status, text=raw, headers={"retry-after": "9"})))
    t = transport()
    try:
        result = await t.post(payload())
        assert result.status_code == status
        assert result.headers["retry-after"] == "9"
        assert "error" in result.json() and "choices" not in result.json()
    finally:
        await t.aclose()


async def test_signed_out_fails_before_http(monkeypatch):
    class Missing:
        async def current(self):
            raise base.SignedOut("Sign in to Claude first")
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda r: pytest.fail("HTTP reached")))
    with pytest.raises(base.SignedOut, match="Claude"):
        await transport(credentials=Missing()).post(payload())


async def test_error_echo_does_not_expose_token(monkeypatch):
    def handle(request):
        token = request.headers["authorization"].removeprefix("Bearer ")
        return httpx.Response(401, json={"error": {"message": token}})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = transport()
    try:
        result = await t.post(payload())
        assert "fixture-oauth-token" not in result.text
        assert "sign-in token removed" in result.text
    finally:
        await t.aclose()


async def test_concurrent_claude_replies_keep_their_own_effort_and_signatures(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    fixture = (FIXTURES / "anthropic_thinking.sse").read_text()
    async def handle(request):
        body = json.loads(request.content)
        effort = body["messages"][-1]["output_config"]["effort"]
        if effort == "low":
            entered.set()
            await release.wait()
        else:
            release.set()
        return httpx.Response(200, text=fixture.replace("fixture-signature", effort + "-signature"))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = transport("managed")
    await t.open()
    try:
        first = asyncio.create_task(t.post(payload(reasoning_effort="low")))
        await entered.wait()
        second = asyncio.create_task(t.post(payload(reasoning_effort="max")))
        for level, result in zip(("low", "max"), await asyncio.gather(first, second)):
            saved = result.json()["choices"][0]["message"]["_provider"][t.api]
            assert saved["effort"] == level
            assert saved["items"][0]["signature"] == level + "-signature"
    finally:
        await t.aclose()


def test_unsigned_thinking_is_text_and_redacted_thinking_stays_opaque():
    message = signed_message()
    message["_provider"]["anthropic-messages"]["items"] = [
        {"type": "thinking", "thinking": "unsigned", "signature": ""},
        {"type": "redacted_thinking", "data": "opaque-redacted"}, {"type": "text", "text": "answer"}]
    body = transport().build(payload(messages=[message]))
    blocks = body["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "unsigned"}
    assert blocks[1] == {"type": "redacted_thinking", "data": "opaque-redacted"}
