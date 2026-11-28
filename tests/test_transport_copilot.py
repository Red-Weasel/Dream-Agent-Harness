"""Copilot wire protocol, trust boundary, cancellation and shared tool-loop tests."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from dream.core import copilot_catalog as catalogs
from dream.core.backends.transports import base
from dream.core.backends.transports.copilot import CopilotTransport
from dream.core.signin.credentials import SignedOut
from test_copilot_catalog import Credentials, model

FIXTURES = Path(__file__).parent / "transport_fixtures"


def payload(**extra):
    return {"model": "fixture", "max_tokens": 256,
            "messages": [{"role": "system", "content": "Dream rules"}, {"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "task", "parameters": {"type": "object"}}}],
            "tool_choice": "auto", **extra}


def chat_events(tool=False):
    delta = {"tool_calls": [{"index": 0, "id": "fixture-call", "type": "function",
        "function": {"name": "echo", "arguments": '{"message":"hello"}'}}]} if tool else {"content": "hello"}
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if tool else "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 2}}) + "\n\ndata: [DONE]\n\n"


@pytest.mark.parametrize("endpoint,fixture", [("/responses", "responses_text.sse"),
    ("/v1/messages", "anthropic_text.sse"), ("/chat/completions", None)])
async def test_routes_by_metadata_and_preserves_generic_body(monkeypatch, endpoint, fixture):
    requests = []
    def handle(request):
        requests.append(request)
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [model(endpoints=[endpoint])]})
        return httpx.Response(200, text=(FIXTURES / fixture).read_text() if fixture else chat_events())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    original = payload()
    try:
        body = (await t.post(original)).json()
        assert "error" not in body and body["choices"][0]["finish_reason"] == "stop"
        assert original == payload()
        request = requests[-1]
        assert request.url.path == endpoint
        assert request.headers["authorization"] == "Bearer fixture-service-token"
        assert request.headers["x-initiator"] == "user"
        assert request.headers["openai-intent"] == "conversation-edits"
        assert request.headers["user-agent"] == "GitHubCopilotChat/0.35.0"
        assert "anthropic-beta" not in request.headers and "x-api-key" not in request.headers
        data = json.loads(request.content)
        assert "Claude Code" not in request.content.decode() and "instructions" not in data
        if endpoint == "/responses":
            assert data["max_output_tokens"] == 256 and data["store"] is False
            assert "reasoning" not in data and "include" not in data
            assert data["tools"][0]["name"] == "task"
        elif endpoint == "/v1/messages":
            assert data["tools"][0]["name"] == "task"
            assert "betas" not in data and "thinking" not in data
        else:
            assert data["max_completion_tokens"] == 256 and "max_tokens" not in data
    finally:
        await t.aclose()


async def test_dynamic_initiator_vision_and_service_rotation(monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [model()]}) if request.url.path == "/models" else httpx.Response(200, text=chat_events())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    credentials = Credentials()
    t = CopilotTransport(credentials=credentials, catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        await t.post(payload())
        credentials.value.access = "new-fixture-token"
        messages = payload()["messages"] + [{"role": "tool", "tool_call_id": "one", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]
        await t.post(payload(messages=messages))
        assert requests[-1].headers["x-initiator"] == "agent"
        assert requests[-1].headers["copilot-vision-request"] == "true"
        assert requests[-1].headers["authorization"] == "Bearer new-fixture-token"
        assert len([r for r in requests if r.url.path == "/models"]) == 1
    finally:
        await t.aclose()


@pytest.mark.parametrize("extra", [{"max_tokens": 4097}, {"max_tokens": True}, {"max_tokens": 0},
                                  {"reasoning_effort": "high"}, {"model": "other"}])
async def test_invalid_selection_or_limits_never_sends_inference(monkeypatch, extra):
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [model()]})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    with pytest.raises(ValueError):
        await t.post(payload(**extra))
    assert [r.url.path for r in requests] == ["/models"]
    await t.aclose()


@pytest.mark.parametrize("endpoint", ["/responses", "/v1/messages", "/chat/completions"])
async def test_truncated_stream_is_error_not_success(monkeypatch, endpoint):
    def handle(request):
        return (httpx.Response(200, json={"data": [model(endpoints=[endpoint])]}) if request.url.path == "/models"
                else httpx.Response(200, text="data: {}\n\n"))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        assert "error" in (await t.post(payload())).json()
    finally:
        await t.aclose()


async def test_error_bodies_scrub_credentials_and_preserve_retry_header(monkeypatch):
    def handle(request):
        return (httpx.Response(200, json={"data": [model()]}) if request.url.path == "/models" else
                httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"message": "fixture-service-token", "code": "rate_limit"}}))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handle))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        response = await t.post(payload())
        assert response.status_code == 429 and response.headers["retry-after"] == "7"
        assert "fixture-service-token" not in response.text
    finally:
        await t.aclose()


async def test_signed_out_and_wrong_host_do_not_send(monkeypatch):
    requests = []
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda r: requests.append(r)))
    credentials = Credentials(origin="https://foreign.example")
    t = CopilotTransport(credentials=credentials, catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    with pytest.raises((ValueError, RuntimeError)):
        await t.post(payload())
    credentials.value = None
    with pytest.raises(SignedOut):
        await t.post(payload())
    assert not requests
    await t.aclose()


async def test_revoked_model_is_not_substituted_or_retried(monkeypatch):
    calls, enabled = [], [True]
    def answer(request):
        calls.append(request)
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [model()] if enabled[0] else []})
        enabled[0] = False
        return httpx.Response(403, json={"error": {"message": "model disabled"}})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog = catalogs.Catalog()
    t = CopilotTransport(credentials=Credentials(), catalog=catalog, timeout=httpx.Timeout(2))
    try:
        assert (await t.post(payload())).status_code == 403
        assert not catalog.choices()
        with pytest.raises(catalogs.CatalogUnavailable):
            await t.post(payload())
        assert [r.url.path for r in calls] == ["/models", "/chat/completions", "/models"]
    finally:
        await t.aclose()


class Stream(httpx.AsyncByteStream):
    def __init__(self, entered=None, chunks=()):
        self.entered, self.chunks, self.closed = entered, chunks, False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.entered:
            self.entered.set()
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("cancel", [False, True])
async def test_stall_and_cancellation_close_owned_stream(monkeypatch, cancel):
    from dream.core.backends.transports import copilot
    entered = asyncio.Event()
    stream = Stream(entered)
    requests = []
    def answer(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [model()]}) if request.url.path == "/models" else httpx.Response(200, stream=stream)
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    monkeypatch.setattr(copilot, "IDLE_TIMEOUT", 0.03)
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        task = asyncio.create_task(t.post(payload()))
        await entered.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert "error" in (await task).json()
        assert stream.closed and len(requests) == 2
    finally:
        await t.aclose()


@pytest.mark.parametrize("wire", [b"data: {broken}\n\n", b"data: []\n\n", b"data: [DONE]\n\n",
    b'data: {"choices":[{"finish_reason":"unknown"}]}\n\n', b"data: " + b"x" * (1024 * 1024 + 1),
    b'data: {"choices":[{"delta":5}]}\n\n', b'data: {"choices":[{"delta":{"tool_calls":["wrong"]}}]}\n\n',
    b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"arguments":4}}]}}]}\n\n'])
async def test_malformed_or_oversized_chat_stream_is_visible_error(monkeypatch, wire):
    stream = Stream(chunks=[wire])
    def answer(request):
        return httpx.Response(200, json={"data": [model()]}) if request.url.path == "/models" else httpx.Response(200, stream=stream)
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        assert "error" in (await t.post(payload())).json()
        assert stream.closed
    finally:
        await t.aclose()


@pytest.mark.parametrize("endpoint", ["/responses", "/v1/messages", "/chat/completions"])
async def test_shared_backend_tool_round_uses_copilot_protocol(monkeypatch, endpoint):
    from dataclasses import replace
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from dream.core.providers import PROVIDERS
    from test_direct_backends import Tool, anthropic_events, sse
    requests = []
    def answer(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [model(endpoints=[endpoint])]})
        requests.append(request)
        first = len(requests) == 1
        if endpoint == "/v1/messages":
            events = sse(anthropic_events(tool=first))
        elif endpoint == "/responses":
            events = (FIXTURES / ("responses_tool.sse" if first else "responses_text.sse")).read_text().replace('list_dir', 'read_file')
        else:
            events = chat_events(tool=first).replace('"echo"', '"read_file"').replace('message\\":\\"hello', 'path\\":\\"example')
        return httpx.Response(200, text=events)
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    adapter = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    tool = Tool()
    backend = OpenAICompatBackend(provider=replace(PROVIDERS["grok"], kind="openai"), model="fixture",
        system_prompt="Fixture rules", tools=[tool], permission_cb=None, transport=adapter)
    backend.set_request_limits(context_window=32768, max_output_tokens=256)
    try:
        await backend.connect()
        result = [event async for event in backend.ask("Read a fixture")]
        assert result[-1].kind == "result"
        assert len(requests) == 2 and len(tool.calls) == 1
        assert requests[0].headers["x-initiator"] == "user"
        assert requests[1].headers["x-initiator"] == "agent"
        followup = json.loads(requests[1].content)
        assert "test file content" in json.dumps(followup)
    finally:
        await backend.disconnect()


@pytest.mark.parametrize("endpoint", ["/responses", "/v1/messages", "/chat/completions"])
async def test_explicit_reasoning_capability_controls_wire(monkeypatch, endpoint):
    entry, requests = model(endpoints=[endpoint]), []
    entry["capabilities"]["supports"].update(thinking=True, adaptive_thinking=True, reasoning_effort=["low", "high"])
    def answer(request):
        requests.append(request)
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [entry]})
        fixture = "responses_text.sse" if endpoint == "/responses" else "anthropic_text.sse"
        return httpx.Response(200, text=chat_events() if endpoint == "/chat/completions" else (FIXTURES / fixture).read_text())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        await t.post(payload(reasoning_effort="high", temperature=0.8))
        sent = json.loads(requests[-1].content)
        assert "temperature" not in sent
        if endpoint == "/v1/messages":
            assert sent["thinking"] == {"type": "adaptive"} and sent["output_config"] == {"effort": "high"}
        elif endpoint == "/responses":
            assert sent["reasoning"] == {"effort": "high", "summary": "auto"}
        else:
            assert sent["reasoning_effort"] == "high"
    finally:
        await t.aclose()


async def test_latest_context_and_vision_capabilities_fail_before_post(monkeypatch):
    entry, requests = model(), []
    entry["capabilities"]["supports"]["vision"] = False
    def answer(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [entry]})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        with pytest.raises(ValueError, match="images"):
            await t.post(payload(messages=[{"role": "user", "content": [{"type": "image_url", "image_url": "data:image/png;base64,AAAA"}]}]))
        with pytest.raises(ValueError, match="Context needs"):
            await t.post(payload(messages=[{"role": "user", "content": "x" * 150000}]))
        assert len(requests) == 1
    finally:
        await t.aclose()


async def test_concurrent_requests_keep_model_route_and_replay_state_separate(monkeypatch):
    entries = [model("a", ["/responses"]), model("b", ["/v1/messages"])]
    requests = []
    async def answer(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": entries})
        requests.append(request)
        await asyncio.sleep(0)
        fixture = "responses_text.sse" if request.url.path == "/responses" else "anthropic_text.sse"
        return httpx.Response(200, text=(FIXTURES / fixture).read_text())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    t = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    try:
        a, b = await asyncio.gather(t.post(payload(model="a")), t.post(payload(model="b")))
        ma = a.json()["choices"][0]["message"]["_provider"]
        mb = b.json()["choices"][0]["message"]["_provider"]
        assert list(ma) == ["copilot-responses"] and ma["copilot-responses"]["model"] == "a"
        assert list(mb) == ["copilot-messages"] and mb["copilot-messages"]["model"] == "b"
        assert {json.loads(r.content)["model"]: r.url.path for r in requests} == {"a": "/responses", "b": "/v1/messages"}
    finally:
        await t.aclose()


async def test_incomplete_tool_stream_never_executes_a_tool(monkeypatch):
    from dataclasses import replace
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from dream.core.providers import PROVIDERS
    from test_direct_backends import Tool
    def answer(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"data": [model()]})
        wire = chat_events(tool=True).replace('"echo"', '"read_file"').replace('message\\":\\"hello', 'path\\":\\"example')
        return httpx.Response(200, text=wire.replace("data: [DONE]\n\n", ""))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    tool = Tool()
    adapter = CopilotTransport(credentials=Credentials(), catalog=catalogs.Catalog(), timeout=httpx.Timeout(2))
    backend = OpenAICompatBackend(provider=replace(PROVIDERS["grok"], kind="openai"), model="fixture",
        system_prompt="Fixture", tools=[tool], permission_cb=None, transport=adapter)
    backend.set_request_limits(context_window=32768, max_output_tokens=256)
    try:
        await backend.connect()
        events = [e async for e in backend.ask("Read the fixture")]
        assert any(e.kind == "error" for e in events)
        assert not tool.calls
    finally:
        await backend.disconnect()


async def test_account_changes_during_model_response_do_not_publish(monkeypatch):
    credentials = Credentials()
    def answer(request):
        credentials.value.refresh = "different-account"
        return httpx.Response(200, json={"data": [model()]})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog = catalogs.Catalog()
    t = CopilotTransport(credentials=credentials, catalog=catalog, timeout=httpx.Timeout(2))
    with pytest.raises(catalogs.CatalogUnavailable):
        await t.post(payload())
    assert not catalog.choices()
    await t.aclose()
