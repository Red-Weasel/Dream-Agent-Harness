"""Generation timeout parity without credentials, provider requests or inference."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends import direct
from dream.core.backends.transports import base
from dream.core.backends.transports.codex import CodexResponsesTransport
from dream.core.providers import PROVIDERS


class Credentials:
    async def current(self):
        return SimpleNamespace(access="fake", refresh=None, account=None, project=None)

    async def bearer(self):
        return "fake"


@pytest.fixture
def factory(monkeypatch):
    monkeypatch.delenv("DREAM_LLM_READ_TIMEOUT_S", raising=False)
    monkeypatch.setattr(direct, "credentials_for", lambda _: Credentials())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda _: httpx.Response(200)))

    def make(provider):
        model = "claude-opus-4-8" if provider == "anthropic" else "test-model"
        selected = PROVIDERS[provider]
        if provider in {"openai", "xai"}:
            selected = replace(selected, default_api_key="fixture-api-key")
        return direct.make_transport(selected, model, session_id="test")
    return make


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok", "copilot", "openai", "xai"])
async def test_factory_clients_have_no_generation_deadline(factory, provider):
    transport = factory(provider)
    await transport.open()
    try:
        assert transport.timeout.as_dict() == {"connect": 15, "pool": 15, "read": None, "write": None}
        assert transport._client.timeout == transport.timeout
        if provider == "codex":
            assert transport.idle_timeout is None
            assert transport.header_timeout is None
    finally:
        await transport.aclose()


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok", "copilot", "openai", "xai"])
async def test_explicit_read_override_reaches_factory_client(factory, monkeypatch, provider):
    monkeypatch.setenv("DREAM_LLM_READ_TIMEOUT_S", "42")
    transport = factory(provider)
    await transport.open()
    try:
        assert transport._client.timeout.read == 42
        assert transport._client.timeout.connect == 15
    finally:
        await transport.aclose()


class HangingStream(httpx.AsyncByteStream):
    def __init__(self):
        self.entered = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        self.entered.set()
        await asyncio.Event().wait()
        yield b"unreachable"

    async def aclose(self):
        self.closed = True


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok"])
async def test_stop_cancels_unlimited_generation_and_closes_body(factory, monkeypatch, provider):
    stream = HangingStream()
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, stream=stream)
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handler))
    transport = factory(provider)

    async def consume():
        async with transport.stream({"model": transport.model_card["id"] if hasattr(transport, "model_card")
                                     else "test-model", "messages": [{"role": "user", "content": "test"}],
                                     "max_tokens": 32}) as response:
            async for _ in response.aiter_lines():
                pass
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(stream.entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert stream.closed
        assert len(calls) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await transport.aclose()


async def test_explicit_codex_watchdog_still_cuts_silence(monkeypatch):
    stream = HangingStream()
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda _: httpx.Response(200, stream=stream)))
    transport = CodexResponsesTransport(credentials=Credentials(), session_id="test", model_card={"id": "m"},
                                        idle_timeout=0.01)
    try:
        async with transport.stream({"model": "m", "messages": []}) as response:
            lines = [line async for line in response.aiter_lines()]
        assert any('"code": "idle_timeout"' in line for line in lines)
        assert stream.closed
    finally:
        await transport.aclose()


def test_routed_claude_uses_its_own_thinking_and_output_card(factory):
    transport = factory("anthropic")
    managed = transport.build({"model": "claude-opus-5-5", "messages": [], "max_tokens": 250000})
    assert managed["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert managed["max_tokens"] == 128000
    budget = transport.build({"model": "claude-haiku-4-5", "messages": [], "max_tokens": 250000})
    assert "thinking" not in budget
    assert budget["max_tokens"] == 64000
    unknown = transport.build({"model": "claude-future-unknown", "messages": [], "max_tokens": 33})
    assert "thinking" not in unknown
    assert unknown["max_tokens"] == 33


def test_routed_codex_uses_selected_effort_mapping(factory):
    transport = factory("codex")
    body = transport.build({"model": "gpt-6-sol", "messages": [], "reasoning_effort": "high"})
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}


@pytest.mark.parametrize("raw,expected", [("0", None), ("none", None), ("", None), ("2.5", 2.5)])
def test_generation_setting_uses_canonical_aliases(monkeypatch, raw, expected):
    from dream.core.frontier_runtime import generation_timeout
    monkeypatch.setenv("DREAM_LLM_READ_TIMEOUT_S", raw)
    assert generation_timeout().read == expected


@pytest.mark.parametrize("raw", ["nan", "inf", "-1", "secret-not-a-timeout"])
def test_invalid_timeout_is_rejected_without_echoing_input(monkeypatch, raw):
    from dream.core.frontier_runtime import generation_timeout
    from dream.environment import NumericEnvironmentError
    monkeypatch.setenv("DREAM_LLM_READ_TIMEOUT_S", raw)
    with pytest.raises(NumericEnvironmentError) as error:
        generation_timeout()
    assert raw not in str(error.value)


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok"])
async def test_non_success_body_stays_bounded(factory, monkeypatch, provider):
    from dream.core import frontier_runtime
    monkeypatch.setattr(frontier_runtime, "ERROR_BODY_TIMEOUT_S", 0.01)
    stream = HangingStream()
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(401, stream=stream)
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handler))
    transport = factory(provider)
    try:
        result = await asyncio.wait_for(transport.post({"model": "claude-opus-4-8" if provider == "anthropic"
            else "test-model", "messages": [], "max_tokens": 32}), 2)
        assert result.status_code == 401
        assert result.json()["error"]["code"] == "idle_timeout"
        assert stream.closed
        assert len(calls) == 1  # Diagnostics timeout never retries or refreshes credentials.
    finally:
        await transport.aclose()


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok"])
async def test_stop_cancels_pending_headers(factory, monkeypatch, provider):
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handler))
    transport = factory(provider)
    task = asyncio.create_task(transport.post({"model": "claude-opus-4-8" if provider == "anthropic"
        else "test-model", "messages": [], "max_tokens": 32}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert cancelled.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await transport.aclose()


def test_explicit_constructor_timeout_is_preserved(monkeypatch):
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    from dream.core.backends.transports.antigravity_cli import AntigravityCliTransport
    monkeypatch.setenv("DREAM_LLM_READ_TIMEOUT_S", "42")
    deadline = httpx.Timeout(3)
    assert AntigravityCliTransport(model="fixture", timeout=deadline).timeout == deadline
    transport = CodexResponsesTransport(credentials=Credentials(), session_id="s", model_card={},
                                        timeout=deadline, idle_timeout=4, header_timeout=5)
    assert transport.timeout == deadline
    assert transport.idle_timeout == 4 and transport.header_timeout == 5


async def test_explicit_header_watchdog_still_fires(monkeypatch):
    async def handler(request):
        await asyncio.Event().wait()
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handler))
    transport = CodexResponsesTransport(credentials=Credentials(), session_id="s", model_card={}, header_timeout=.01)
    try:
        with pytest.raises(httpx.ReadTimeout, match="headers"):
            await asyncio.wait_for(transport.post({"model": "test", "messages": []}), 2)
    finally:
        await transport.aclose()


@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok"])
async def test_concurrent_routed_responses_keep_replay_metadata_isolated(factory, monkeypatch, provider):
    import json
    from pathlib import Path
    ready = asyncio.Event()
    waiting = 0
    models = (["claude-opus-5-5", "claude-haiku-4-5"] if provider == "anthropic"
              else ["gpt-6-sol", "gpt-6-astra"])
    fixture = "anthropic_text.sse" if provider == "anthropic" else "codex_text.sse"
    wire = (Path(__file__).parent / "transport_fixtures" / fixture).read_text()
    calls = []

    class InterleavedStream(httpx.AsyncByteStream):
        def __init__(self, index):
            self.index = index

        async def __aiter__(self):
            nonlocal waiting
            waiting += 1
            if waiting == 2:
                ready.set()
            await ready.wait()
            data = wire.replace("resp_1", f"resp_{self.index}").replace("msg_1", f"msg_{self.index}")
            data = data.replace("Hello", f"Worker{self.index}").replace("Fixture text.", f"Worker{self.index}")
            for event in data.split("\n\n"):
                await asyncio.sleep(0)
                yield (event + "\n\n").encode()

    async def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, stream=InterleavedStream(models.index(calls[-1]["model"])))
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handler))
    transport = factory(provider)
    try:
        results = await asyncio.wait_for(asyncio.gather(*(transport.post({"model": model, "messages": [],
            "max_tokens": 32}) for model in models)), 2)
        for index, response in enumerate(results):
            message = response.json()["choices"][0]["message"]
            assert f"Worker{index}" in message["content"]
            assert f"Worker{1 - index}" not in message["content"]
            saved = message["_provider"][transport.api]
            assert saved["model"] == models[index]
            if provider != "anthropic":
                assert saved["response_id"] == f"resp_{index}"
        assert len(calls) == 2
    finally:
        await transport.aclose()


@pytest.mark.parametrize("explicit_read", [False, True])
async def test_copilot_generation_uses_real_loopback_http_timeout(monkeypatch, explicit_read):
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from dream.core.backends.transports.copilot import CopilotTransport
    from dream.core.frontier_runtime import generation_timeout

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.08)
            body = ('data: ' + json.dumps({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
                    + '\n\ndata: [DONE]\n\n').encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Expected when the explicit deadline closes its request.

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class LoopbackOnly(httpx.AsyncBaseTransport):
        def __init__(self):
            self.inner = httpx.AsyncHTTPTransport()

        async def handle_async_request(self, request):
            assert request.url.host == "api.individual.githubcopilot.com"
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=server.server_port)
            return await self.inner.handle_async_request(request)

        async def aclose(self):
            await self.inner.aclose()

    class Catalog:
        async def refresh(self, credentials):
            pass

        def card(self, model, credentials):
            return {"endpoint": "/chat/completions", "max_output": 4096, "context_window": 32768,
                    "images": False, "efforts": [], "temperature": False}

    class CopilotCredentials(Credentials):
        async def current(self):
            return SimpleNamespace(access="fake", refresh=None, api_base="https://api.individual.githubcopilot.com")

    monkeypatch.setattr(base, "TRANSPORT", LoopbackOnly())
    monkeypatch.setenv("DREAM_LLM_READ_TIMEOUT_S", ".01" if explicit_read else "none")
    transport = CopilotTransport(credentials=CopilotCredentials(), catalog=Catalog(), timeout=generation_timeout())
    try:
        assert transport.total_timeout is None and transport.idle_timeout is None
        call = transport.post({"model": "fixture", "messages": [{"role": "user", "content": "test"}],
                               "max_tokens": 32})
        if explicit_read:
            with pytest.raises(httpx.ReadTimeout):
                await call
        else:
            assert (await call).json()["choices"][0]["message"]["content"] == "ok"
    finally:
        await transport.aclose()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_local_factory_policy_is_unchanged(factory):
    assert factory("machx").timeout == httpx.Timeout(180, connect=15)


def test_direct_subscription_constructors_share_generation_policy(monkeypatch):
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    from dream.core.backends.transports.antigravity_cli import AntigravityCliTransport
    monkeypatch.delenv("DREAM_LLM_READ_TIMEOUT_S", raising=False)
    transports = [AntigravityCliTransport(model="fixture"),
                  CodexResponsesTransport(credentials=Credentials(), session_id="s", model_card={})]
    for transport in transports:
        assert transport.timeout.as_dict() == {"connect": 15, "pool": 15, "read": None, "write": None}
