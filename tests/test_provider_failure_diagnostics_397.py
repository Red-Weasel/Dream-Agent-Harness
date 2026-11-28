"""DREAM-397: model-free native wire limits and provider refusal boundaries."""
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from dream import config
from dream.core.backends.direct import anthropic_model_card
from dream.core.backends.openai_compat import _provider_filter_detail, _provider_filter_reason
from dream.core.backends.transports import base
from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
from dream.core.profiles import PROFILES
from dream.core.subagents import LocalSubagentSpec
from test_cache_friendly_head import FakeEngine, backend, tool, turn


MODEL = "claude-opus-5-5"


class Credentials:
    async def current(self):
        return SimpleNamespace(access="synthetic-397-token", refresh=None)


def wire(card=None):
    return AnthropicMessagesTransport(
        credentials=Credentials(), timeout=httpx.Timeout(2),
        model_card=anthropic_model_card(MODEL) if card is None else card)


def response(reason, *, call=False):
    events = [
        {"type": "message_start", "message": {"id": "fixture-397", "usage": {"input_tokens": 20}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "Partial answer."}},
        {"type": "content_block_stop", "index": 0},
    ]
    if call:
        events.extend([
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "id": "call-397", "name": "probe", "input": {}}},
            {"type": "content_block_stop", "index": 1},
        ])
    events.extend([
        {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ])
    return "".join("data: " + json.dumps(event) + "\n\n" for event in events)


@pytest.mark.parametrize("requested,expected", [(1_000_000, 128_000), (250_000, 128_000), (4096, 4096)])
async def test_anthropic_actual_wire_respects_verified_output_cap(monkeypatch, requested, expected):
    sent = []
    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=response("end_turn"))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    transport = wire()
    try:
        await transport.post({"model": MODEL, "messages": [{"role": "user", "content": "hello"}],
                              "max_tokens": requested})
    finally:
        await transport.aclose()
    assert sent[0]["max_tokens"] == expected


def test_backend_cap_admission_and_status_use_output_card_not_context(monkeypatch):
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 1_000_000)
    b = backend(FakeEngine(), key="anthropic", model=MODEL, n_ctx=1_000_000)
    b._transport = wire()
    assert b._max_tokens(1000) == 128_000
    assert b._admission_limits(b.messages) == (1_000_000, 128_000)
    status = b.generation_settings_status()
    rows = {row["name"]: row for row in status["summary"]}
    assert rows["output_ceiling"]["value"] == 128_000
    assert "model card" in rows["output_ceiling"]["source"]
    assert rows["context_window"]["value"] == 1_000_000


async def test_foreground_million_token_selection_reaches_wire_as_verified_ceiling(monkeypatch):
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 1_000_000)
    sent = []
    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=response("end_turn"))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    transport = wire()
    profile = replace(PROFILES["balanced"], output_tokens=1_000_000, context_limit=1_000_000)
    b = backend(FakeEngine(), key="anthropic", model=MODEL, n_ctx=1_000_000, profile=profile)
    b._transport = transport
    await transport.open()
    try:
        events = await turn(b)
    finally:
        await transport.aclose()
    assert len(sent) == 1 and sent[0]["max_tokens"] == 128_000
    assert b.context_report["output"] == 128_000
    assert next(event.data for event in events if event.kind == "result")["is_error"] is False


@pytest.mark.parametrize("card", [{}, {"id": "another", "max_output": 128000},
                                  {"id": MODEL, "max_output": True}, {"id": MODEL, "max_output": -1},
                                  {"id": MODEL, "max_output": "128000"}])
def test_missing_malformed_or_other_model_card_never_claims_verified_cap(card):
    transport = wire(card)
    assert transport.output_token_limit(MODEL) is None
    assert transport.build({"model": MODEL, "messages": [], "max_tokens": 250000})["max_tokens"] == 250000


def test_thinking_cannot_expand_past_card_or_explicit_request_ceiling():
    transport = wire({"id": MODEL, "thinking": "budget", "max_output": 2048})
    request = {"model": MODEL, "messages": [], "max_tokens": 1000000, "reasoning_effort": "xhigh"}
    with pytest.raises(ValueError, match="model card output limit"):
        transport.build(request)
    transport = wire({"id": MODEL, "thinking": "budget", "max_output": 64000})
    transport.enforce_output_limit = True
    with pytest.raises(ValueError, match="admitted output limit"):
        transport.build({**request, "max_tokens": 4096})
    body = transport.build({**request, "max_tokens": 1000000})
    assert body["max_tokens"] == 64000
    assert body["thinking"]["budget_tokens"] + 1024 <= body["max_tokens"]


@pytest.mark.parametrize("reason", ["refusal", "sensitive"])
async def test_native_refusal_reason_survives_post_assembly(monkeypatch, reason):
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(
        lambda request: httpx.Response(200, text=response(reason))))
    transport = wire()
    try:
        result = (await transport.post({"model": MODEL, "messages": [], "max_tokens": 4096})).json()
    finally:
        await transport.aclose()
    choice = result["choices"][0]
    assert choice["finish_reason"] == "content_filter"
    assert choice["message"]["content"] == "Partial answer."
    assert choice["message"]["_provider"][transport.api]["stop_reason"] == reason


@pytest.mark.parametrize("reason", ["refusal", "sensitive"])
async def test_foreground_refusal_preserves_text_without_retry_or_tools(monkeypatch, reason):
    sent, ran = [], []
    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=response(reason, call=True))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    transport = wire()
    b = backend(FakeEngine(), key="anthropic", model=MODEL, n_ctx=1_000_000,
                tools=[tool("probe", calls=ran)])
    b._transport = transport
    await transport.open()
    try:
        events = await turn(b)
    finally:
        await transport.aclose()
    assert len(sent) == 1 and ran == []
    assert [event.data for event in events if event.kind == "assistant_done"] == ["Partial answer."]
    errors = [event.data for event in events if event.kind == "error"]
    assert len(errors) == 1 and "provider" in errors[0].lower()
    assert reason in errors[0] and "trigger" in errors[0]
    result = next(event.data for event in events if event.kind == "result")
    assert result["is_error"] and result["subtype"] == "content_filter"
    assert result["provider_stop_reason"] == reason
    assert b.messages[-1]["content"] == "Partial answer."
    assert "tool_calls" not in b.messages[-1]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("reason", ["refusal", "sensitive"])
async def test_worker_refusal_preserves_native_reason_without_retry_or_tools(monkeypatch, streaming, reason):
    sent, ran = [], []
    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=response(reason, call=True))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    transport = wire()
    spec = LocalSubagentSpec("worker", "Fixture worker", "Follow fixture", ("probe",))
    b = backend(FakeEngine(), key="anthropic", model=MODEL, n_ctx=1_000_000,
                tools=[tool("probe", calls=ran)], subagents={"worker": spec})
    b._transport, b.worker_streaming = transport, streaming
    await transport.open()
    try:
        text, failed = await b._run_subagent("worker", "Do the fixture")
    finally:
        await transport.aclose()
    assert failed and len(sent) == 1 and ran == []
    assert reason in text and "Partial answer." in text and "trigger" in text


@pytest.mark.parametrize("value", [None, [], "secret", {"anthropic-messages": "secret"},
                                  {"anthropic-messages": {"stop_reason": "secret"}},
                                  {"anthropic-messages": {"stop_reason": {"secret": True}}}])
def test_filter_diagnostics_never_echo_arbitrary_metadata(value):
    assert _provider_filter_reason(value) is None
    assert "secret" not in _provider_filter_detail(value)
    assert "content_filter" in _provider_filter_detail(value)
