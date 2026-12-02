"""Offline provider round-trips through the same Dream tool loop. No accounts or sockets."""
import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from dream.core.backends.direct import make_transport
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports import base
from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
from dream.core.backends.transports.gemini import GeminiTransport
from dream.core.backends.transports.responses import OpenAIResponsesTransport
from dream.core.providers import PROVIDERS


def sse(events):
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events)


def anthropic_events(*, tool=False, text="Complete", signature="signed"):
    blocks = ([{"type": "thinking", "thinking": "check", "signature": signature},
               {"type": "tool_use", "id": "tool_1", "name": "read_file", "input": {}}]
              if tool else [{"type": "text", "text": text}])
    events = [{"type": "message_start", "message": {"usage": {"input_tokens": 5}}}]
    for index, block in enumerate(blocks):
        events.append({"type": "content_block_start", "index": index, "content_block": block})
        if block["type"] == "tool_use":
            events.append({"type": "content_block_delta", "index": index,
                           "delta": {"type": "input_json_delta", "partial_json": '{"path":"example"}'}})
        events.append({"type": "content_block_stop", "index": index})
    return [*events, {"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn"},
                     "usage": {"output_tokens": 3}}, {"type": "message_stop"}]


def gemini_events(*, tool=False, text="Complete", signature="signed"):
    parts = ([{"functionCall": {"name": "read_file", "args": {"path": "example"}}, "thoughtSignature": signature}]
             if tool else [{"text": text, "thoughtSignature": signature}])
    return [{"candidates": [{"index": 0, "content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "thoughtsTokenCount": 2}}]


def transport(kind):
    if kind == "anthropic":
        from types import SimpleNamespace
        class Subscription:
            async def current(self):
                return SimpleNamespace(access="test-subscription-token", refresh="test-refresh-token")
        return AnthropicMessagesTransport(credentials=Subscription(), model_card={"thinking": "budget"},
            base_url="https://provider.invalid/v1", timeout=httpx.Timeout(2))
    return GeminiTransport(api_key="test-only", base_url="https://provider.invalid/v1", timeout=httpx.Timeout(2))


def payload(model="test-model"):
    return {"model": model, "messages": [{"role": "system", "content": "Your rules"}, {"role": "user", "content": "read"}],
            "max_tokens": 100, "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read",
              "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}]}


class Tool:
    name, description = "read_file", "Read a test file"
    input_schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

    def __init__(self):
        self.calls = []

    async def handler(self, args):
        self.calls.append(args)
        return {"content": [{"type": "text", "text": "test file content"}]}


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_shared_loop_tool_execution_and_signed_history(kind, monkeypatch):
    events = anthropic_events if kind == "anthropic" else gemini_events
    requests, approvals = [], []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text=sse(events(tool=len(requests) == 1)), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t, tool = transport(kind), Tool()

    async def permit(name, args):
        approvals.append((name, args))
        return True

    backend = OpenAICompatBackend(provider=replace(PROVIDERS[kind], kind="openai"), model="test-model",
        system_prompt="Your rules", tools=[tool], permission_cb=permit, transport=t, ask_tools=frozenset({"read_file"}))
    await backend.connect()
    try:
        events_seen = [event async for event in backend.ask("Read the test file and report.")]
        assert next(event.data for event in reversed(events_seen) if event.kind == "result")["subtype"] == "success"
        assert tool.calls == [{"path": "example"}]
        assert approvals == [("read_file", {"path": "example"})]
        assert len(requests) == 2
        assert backend._client is None
        assistant = next(m for m in backend.messages if m.get("tool_calls"))
        assert assistant["_provider"][t.api]["items"]
        second = json.dumps(requests[1])
        assert "signed" in second and "test file content" in second
        assert "_provider" not in second
        assert (await backend._post_with_retry(payload())).json()["choices"][0]["message"]["content"] == "Complete"
    finally:
        await backend.disconnect()
    assert not t.opened


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_native_post_replay_and_history_edit(kind, monkeypatch):
    events = anthropic_events if kind == "anthropic" else gemini_events
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, text=sse(events(tool=True)))))
    t = transport(kind)
    p = payload("gemini-3.1-pro-preview" if kind == "gemini" else "claude-opus-5-5")
    try:
        result = (await t.post(p)).json()
        reply = result["choices"][0]["message"]
        p["messages"].extend([reply, {"role": "tool", "tool_call_id": reply["tool_calls"][0]["id"], "content": "done"}])
        wire = t.build(p)
        assert "signed" in json.dumps(wire)
        reply["content"] = "edited"
        if kind == "gemini":
            with pytest.raises(ValueError, match="thought signatures"):
                t.build(p)
        else:
            assert "signed" not in json.dumps(t.build(p))
    finally:
        await t.aclose()


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_unterminated_native_response_is_error(kind, monkeypatch):
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, text=sse([{"ping": True}]))))
    t = transport(kind)
    try:
        body = (await t.post(payload())).json()
        assert body["error"]["code"] == "incomplete_stream"
    finally:
        await t.aclose()


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_http_error_and_stream_error_are_not_success(kind, monkeypatch):
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(401, json={"error": {"message": "Denied"}})))
    t = transport(kind)
    try:
        result = await t.post(payload())
        assert result.status_code == 401 and result.json()["error"]["message"] == "Denied"
    finally:
        await t.aclose()


async def test_concurrent_responses_metadata_belongs_to_request(monkeypatch):
    fixture = (Path(__file__).parent / "transport_fixtures" / "codex_text.sse").read_text()
    entered, release = asyncio.Event(), asyncio.Event()

    async def handle(request):
        model = json.loads(request.content)["model"]
        if model == "first":
            entered.set()
            await release.wait()
        else:
            release.set()
        return httpx.Response(200, text=fixture.replace("Hello", model))

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = OpenAIResponsesTransport(api_key="test", base_url="https://provider.invalid", session_id="test",
                                model_card={}, timeout=httpx.Timeout(2))
    await t.open()
    try:
        first = asyncio.create_task(t.post(payload("first")))
        await entered.wait()
        second = asyncio.create_task(t.post(payload("second")))
        results = await asyncio.gather(first, second)
        for model, result in zip(("first", "second"), results):
            message = result.json()["choices"][0]["message"]
            assert message["_provider"][t.api]["model"] == model
            assert message["content"].startswith(model)
    finally:
        await t.aclose()


@pytest.mark.parametrize("kind,env", [("openai", "OPENAI_API_KEY"), ("xai", "XAI_API_KEY")])
def test_factory_requires_direct_credentials(kind, env, monkeypatch):
    monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(base.SignedOut, match=env):
        make_transport(PROVIDERS[kind], "test", session_id="test")
    monkeypatch.setenv(env, "test-key")
    assert isinstance(make_transport(PROVIDERS[kind], "test", session_id="test"), base.Transport)


def test_antigravity_does_not_read_cli_credentials(monkeypatch):
    # DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program, which holds its own
    # sign-in. Dream reads no sign-in for it at all, neither the saved Google one nor any CLI's.
    from dream.core.backends import direct
    from dream.core.backends.transports.antigravity_cli import AntigravityCliTransport
    monkeypatch.setattr(direct, "credentials_for", lambda name: pytest.fail(f"a sign-in was read for {name}"))
    transport = make_transport(PROVIDERS["antigravity"], "test", session_id="test")
    assert isinstance(transport, AntigravityCliTransport) and transport.model == "test"
    assert not hasattr(transport, "credentials")


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_stop_closes_native_stream_before_returning(kind, monkeypatch):
    reading, closed = asyncio.Event(), asyncio.Event()

    class WaitingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            closed.set()

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(
        lambda request: httpx.Response(200, stream=WaitingStream())))
    t = transport(kind)
    backend = OpenAICompatBackend(provider=replace(PROVIDERS[kind], kind="openai"), model="test-model",
                                 system_prompt="Your rules", tools=[], permission_cb=None, transport=t)
    await backend.connect()

    async def run():
        return [event async for event in backend.ask("Wait for an answer.")]

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(reading.wait(), 2)
        await backend.interrupt()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert closed.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await backend.disconnect()


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_worker_stream_keeps_its_replay_metadata(kind, monkeypatch):
    fixture = anthropic_events(tool=True) if kind == "anthropic" else gemini_events(tool=True)
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, text=sse(fixture))))
    t = transport(kind)
    backend = OpenAICompatBackend(provider=replace(PROVIDERS[kind], kind="openai"), model="test-model",
                                 system_prompt="Your rules", tools=[], permission_cb=None, transport=t)
    await backend.connect()
    try:
        body, streamed = await backend._subagent_stream(payload(), 1)
        assert streamed
        reply = body["choices"][0]["message"]
        assert reply["_provider"][t.api]["model"] == "test-model"
        assert reply["tool_calls"][0]["function"]["name"] == "read_file"
    finally:
        await backend.disconnect()


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_permission_denial_is_returned_without_executing_tool(kind, monkeypatch):
    events = anthropic_events if kind == "anthropic" else gemini_events
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, text=sse(events(tool=len(requests) == 1)))

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))

    async def deny(*args):
        return False

    t, tool = transport(kind), Tool()
    backend = OpenAICompatBackend(provider=replace(PROVIDERS[kind], kind="openai"), model="test-model",
        system_prompt="Your rules", tools=[tool], permission_cb=deny, transport=t, ask_tools=frozenset({"read_file"}))
    await backend.connect()
    try:
        [event async for event in backend.ask("Read the test file.")]
        assert not tool.calls
        assert "Declined" in json.dumps(requests[1])
    finally:
        await backend.disconnect()


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
async def test_provider_stream_error_is_reported(kind, monkeypatch):
    fixture = {"type": "error", "error": {"type": "overloaded_error", "message": "Try later"}}
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, text=sse([fixture]))))
    t = transport(kind)
    try:
        result = await t.post(payload())
        assert result.json()["error"]["message"] == "Try later"
        assert "choices" not in result.json()
    finally:
        await t.aclose()


def test_bot_wake_marker_cannot_load_global_context(monkeypatch):
    from types import SimpleNamespace
    from dream.core import system_prompt
    from dream.core.backends import openai_compat

    context = SimpleNamespace(bot=object())
    monkeypatch.setattr(openai_compat, "_bound_context", lambda: context)

    def forbidden(*args, **kwargs):
        pytest.fail("Bot tried to read global wake or live state")

    monkeypatch.setattr(system_prompt, "refresh_wake", forbidden)
    monkeypatch.setattr(system_prompt, "live_state", forbidden)
    backend = OpenAICompatBackend(provider=PROVIDERS["machx"], model="test", system_prompt=system_prompt.WAKE_HEADER,
                                 tools=[], permission_cb=None)
    monkeypatch.setattr(backend, "_wake_inputs", forbidden)
    assert backend._refresh_head() is False
    assert backend._live_state_sync() == []


def test_direct_gemini_catalog_matches_validated_wire_levels():
    from dream.core.backends.direct import direct_model_choices
    t = transport("gemini")
    choices = direct_model_choices("gemini")
    assert choices
    for choice in choices:
        assert choice["efforts"] and "off" not in choice["efforts"]
        for effort in choice["efforts"]:
            p = {**payload(choice["id"]), "reasoning_effort": effort}
            assert t.build(p)["generationConfig"]["thinkingConfig"] == {"thinkingLevel": effort}
    with pytest.raises(ValueError, match="unsupported"):
        t.build({**payload("gemini-3.8-flash"), "reasoning_effort": "minimal"})


def test_direct_default_effort_is_provider_default_and_replays_reasoning(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    t = make_transport(PROVIDERS["openai"], "gpt-6-astra", session_id="test")
    body = t.build(payload("gpt-6-astra"))
    assert "reasoning" not in body
    assert body["include"] == ["reasoning.encrypted_content"]


def test_native_effort_does_not_translate_claude_max_to_openai_xhigh():
    backend = OpenAICompatBackend(provider=replace(PROVIDERS["anthropic"], kind="openai"), model="claude-opus-5-5",
        system_prompt="Rules", tools=[], permission_cb=None, transport=transport("anthropic"))
    assert backend._native_effort("max") == "max"


def test_direct_claude_catalog_does_not_claim_unsupported_efforts():
    from dream.core.backends.direct import direct_model_choices
    choices = {choice["id"]: choice["efforts"] for choice in direct_model_choices("anthropic")}
    assert "xhigh" in choices["claude-haiku-4-5-20251001"]  # budget thinking, not output_config effort
    assert "xhigh" not in choices["claude-opus-4-6"]
    assert "xhigh" not in choices["claude-sonnet-4-6"]
    assert "max" in choices["claude-opus-5-5"]


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("kind,model", [("anthropic", "claude-opus-5-5"), ("grok", "grok-4.7"), ("codex", "gpt-6-astra")])
def test_subscription_factory_never_substitutes_api_keys(kind, model, monkeypatch):
    from dream.core.backends import direct
    credential = object()
    requested = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-used")
    monkeypatch.setenv("XAI_API_KEY", "not-used")
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    monkeypatch.setattr(direct, "credentials_for", lambda name: requested.append(name) or credential)
    t = direct.make_transport(PROVIDERS[kind], model, session_id="test")
    assert requested == [kind] and t.credentials is credential
    assert not t.api_key


def test_gemini_subscription_does_not_fall_back_to_api_key(monkeypatch):
    # DREAM-833: Gemini runs through Google's own program. An API key in the environment is still not picked up,
    # and no saved sign-in is read either: the transport holds neither.
    from dream.core.backends import direct
    from dream.core.backends.transports.antigravity_cli import AntigravityCliTransport
    monkeypatch.setenv("GEMINI_API_KEY", "not-used")
    monkeypatch.setenv("GOOGLE_API_KEY", "not-used")
    monkeypatch.setattr(direct, "credentials_for", lambda name: pytest.fail(f"a sign-in was read for {name}"))
    transport = make_transport(PROVIDERS["gemini"], "gemini-3.8-flash", session_id="test")
    assert isinstance(transport, AntigravityCliTransport) and transport.model == "gemini-3.8-flash"
    assert not hasattr(transport, "api_key") and not hasattr(transport, "credentials")
    assert "not-used" not in repr(vars(transport))



def test_gemini_function_results_preserve_native_ids_and_signatures():
    from dream.core.backends.transports.native import replay
    t = transport("gemini")
    calls = [{"id": ident, "type": "function", "function": {"name": name, "arguments": "{}"}}
             for ident, name in (("native_a", "read_file"), ("native_b", "read_file"))]
    parts = [{"functionCall": {"name": "read_file", "args": {}, "id": "native_a"}, "thoughtSignature": "signed_a"},
             {"functionCall": {"name": "read_file", "args": {}, "id": "native_b"}, "thoughtSignature": "signed_b"}]
    assistant = {"role": "assistant", "content": "", "tool_calls": calls,
                 **replay(t.api, "gemini-3.8-flash", "", calls, parts)}
    p = payload("gemini-3.8-flash")
    p["messages"].extend([assistant, {"role": "tool", "tool_call_id": "native_b", "content": "list"},
                           {"role": "tool", "tool_call_id": "native_a", "content": "read"}])
    body = t.build(p)
    assert body["contents"][1]["parts"] == parts
    results = body["contents"][2]["parts"]
    assert results[0]["functionResponse"]["id"] == "native_b"
    assert results[1]["functionResponse"]["id"] == "native_a"


def test_direct_catalog_only_advertises_known_claude_capabilities():
    from dream.core.backends.direct import direct_model_choices, anthropic_model_card
    for choice in direct_model_choices("anthropic"):
        if choice.get("capability_status") == "unknown":
            assert choice["efforts"] == []
            with pytest.raises(ValueError):
                anthropic_model_card(choice["id"])
        else:
            assert anthropic_model_card(choice["id"])["id"] == choice["id"]
