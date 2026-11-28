"""The ChatGPT (Codex Responses) transport and the Responses stream it shares (DREAM providers, Q1).

Every stream comes from a loopback http.server playing a hand-written fixture (tests/transport_fixtures, written from
pi-ai 0.87.1's event shapes); the credentials are a stub with a made-up token; the loopback-only guard refuses any
other host before a connection is attempted. No real sign-in, no network, no token."""
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream import __version__
from dream.core.backends.transports import base
from dream.core.backends.transports.base import PROVIDER_KEY, SignedOut
from dream.core.backends.transports.codex import CodexResponsesTransport, codex_url
from dream.core.backends.transports.responses import (OpenAIResponsesTransport, chat_to_responses_input,
                                                        reasoning_param, reply_digest, responses_stream_to_chunks,
                                                        sse_events)

FIXTURES = Path(__file__).parent / "transport_fixtures"
SESSION = "session-" + "x" * 70          # longer than the 64-character prompt cache key
ASTRA = {"id": "gpt-6-astra", "images": True, "thinking_levels": {
    "off": None, "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}}
SOL = {"id": "gpt-6-sol", "images": True, "thinking_levels": {
    "off": "none", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}}
GPT55 = {"id": "gpt-5.5", "images": True, "thinking_levels": {"xhigh": "xhigh", "minimal": "low"}}
TOOLS = [{"type": "function", "function": {"name": "read_file", "description": "Read a file.",
                                            "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                           "required": ["path"]}}},
         {"type": "function", "function": {"name": "task", "description": "Run a worker.",
                                            "parameters": {"type": "object", "properties": {}}}}]


# --- fakes --------------------------------------------------------------------------------------------------------

def _fake_jwt(claims: dict) -> str:
    """A three-part token whose middle part is the given claims; made up here, never a real one."""
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _credentials(*, account="acct_123", residency="eu", token=None, claims=None):
    if token is None:
        auth = {"chatgpt_account_id": "acct_123"}
        if residency is not None:
            auth["chatgpt_compute_residency"] = residency
        token = _fake_jwt({"https://api.openai.com/auth": auth} if claims is None else claims)
    credential = SimpleNamespace(provider="codex", access=token, account=account, project=None)

    class _Cred:
        async def current(self):
            return credential

        async def bearer(self):
            return credential.access

    return _Cred()


class _LoopbackOnly(httpx.AsyncBaseTransport):
    def __init__(self):
        self.inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        if request.url.host not in {"127.0.0.1", "::1", "localhost"}:
            raise RuntimeError(f"tests never reach {request.url.host}")
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


class _Script:
    """What the fixture server answers next: a status, headers, a body, and for the watchdog test a stall after it."""

    def __init__(self, body=b"", *, status=200, headers=None, kind="text/event-stream", stall=0.0, delay=0.0):
        self.body, self.status, self.headers, self.kind, self.stall = body, status, headers or {}, kind, stall
        self.delay = delay                   # seconds before the headers go out


class _FixtureServer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                     "body": json.loads(raw) if raw else None})
        script = self.server.script
        if script.delay:
            time.sleep(script.delay)
        self.send_response(script.status)
        for name, value in script.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", script.kind)
        if script.stall:
            self.end_headers()
            self.wfile.write(script.body)
            self.wfile.flush()
            time.sleep(script.stall)            # the connection stays open and silent
            return
        self.send_header("Content-Length", str(len(script.body)))
        self.end_headers()
        self.wfile.write(script.body)


@pytest.fixture
def server():
    http = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureServer)
    http.requests, http.script = [], _Script()
    threading.Thread(target=http.serve_forever, daemon=True).start()
    try:
        yield http
    finally:
        http.shutdown()
        http.server_close()


@pytest.fixture(autouse=True)
def _loopback_guard(monkeypatch):
    monkeypatch.setattr(base, "TRANSPORT", _LoopbackOnly())


def _transport(server, *, card=ASTRA, credentials=None, session_id=SESSION, **kwargs) -> CodexResponsesTransport:
    return CodexResponsesTransport(credentials=credentials or _credentials(), session_id=session_id, model_card=card,
                                   base_url=f"http://127.0.0.1:{server.server_port}/backend-api", **kwargs)


def _payload(messages=None, **extra):
    return {"model": "gpt-6-astra", "messages": messages or [{"role": "system", "content": "You are Dream."},
                                                             {"role": "user", "content": "hi"}],
            "tools": TOOLS, "tool_choice": "auto", "stream": True, "temperature": 0.2, "max_tokens": 4096,
            "stream_options": {"include_usage": True}, **extra}


async def _chunks(transport, payload):
    """(the parsed chunks, the raw last line) of one streamed reply."""
    async with transport.stream(payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines()]
    chunks = [json.loads(line[5:]) for line in lines if line.startswith("data:") and line[5:].strip() != "[DONE]"]
    return chunks, lines[-1]


def _deltas(chunks):
    return [{k: v for k, v in c["choices"][0]["delta"].items() if k != PROVIDER_KEY}
            for c in chunks if "choices" in c]


def _finishes(chunks):
    return [c["choices"][0]["finish_reason"] for c in chunks if "choices" in c]


# --- the request ---------------------------------------------------------------------------------------------------

def test_build_codex_request(server):
    transport = _transport(server)
    reply_calls = [{"id": "call_1", "type": "function",
                    "function": {"name": "read_file", "arguments": "{\"path\": \"a.txt\"}"}}]
    reasoning_item = {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Look."}],
                      "encrypted_content": "fake-encrypted"}
    stored = {"response_id": "resp_0", "model": "gpt-6-astra", "effort": "high",
              "digest": reply_digest("Reading it.", reply_calls),
              "items": [reasoning_item, {"type": "message", "id": "msg_9"},
                        {"type": "function_call", "id": "fc_9", "call_id": "call_1"}]}
    image = "data:image/png;base64,AAAA"
    messages = [
        {"role": "system", "content": "You are Dream."},
        {"role": "user", "content": "Read a.txt"},
        {"role": "user", "name": "dream_visual_evidence", "content": [
            {"type": "text", "text": "A screenshot."}, {"type": "image_url", "image_url": {"url": image, "detail": "auto"}}]},
        {"role": "assistant", "content": "Reading it.", "tool_calls": reply_calls, "reasoning_content": "Look.",
         PROVIDER_KEY: {"openai-codex-responses": stored}},
        {"role": "assistant", "name": "dream_verifier_report", "content": "Verified."},
        {"role": "tool", "tool_call_id": "call_1", "content": "the file's text"},
        {"role": "user", "content": "thanks"},
    ]
    body = transport.build(_payload(messages, reasoning_effort="high"))

    assert body["model"] == "gpt-6-astra"
    assert body["store"] is False and body["stream"] is True
    assert body["instructions"] == "You are Dream."
    assert body["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "Read a.txt"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "A screenshot."},
                                     {"type": "input_image", "detail": "auto", "image_url": image}]},
        reasoning_item,
        {"type": "message", "role": "assistant", "status": "completed", "id": "msg_9",
         "content": [{"type": "output_text", "text": "Reading it.", "annotations": []}]},
        {"type": "function_call", "call_id": "call_1", "name": "read_file", "arguments": "{\"path\": \"a.txt\"}",
         "id": "fc_9"},
        {"type": "message", "role": "assistant", "status": "completed", "id": "msg_dream_4",
         "content": [{"type": "output_text", "text": "Verified.", "annotations": []}]},
        {"type": "function_call_output", "call_id": "call_1", "output": "the file's text"},
        {"role": "user", "content": [{"type": "input_text", "text": "thanks"}]},
    ]
    assert body["text"] == {"verbosity": "medium"}
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["prompt_cache_key"] == SESSION[:64] and len(body["prompt_cache_key"]) == 64
    assert body["tool_choice"] == "auto" and body["parallel_tool_calls"] is True
    assert body["tools"] == [
        {"type": "function", "name": "read_file", "description": "Read a file.", "strict": False,
         "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
        {"type": "function", "name": "task", "description": "Run a worker.", "strict": False,
         "parameters": {"type": "object", "properties": {}}}]
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    for absent in ("temperature", "max_output_tokens", "max_tokens", "messages", "stream_options"):
        assert absent not in body
    assert "reasoning_content" not in json.dumps(body)

    # The reasoning rule without an effort: the card's "off" value, or no reasoning when "off" is null.
    assert _transport(server, card=SOL).build(_payload())["reasoning"] == {"effort": "none"}
    assert "reasoning" not in _transport(server, card=ASTRA).build(_payload())
    assert _transport(server, card=GPT55).build(_payload())["reasoning"] == {"effort": "none"}
    # A level the card does not map is sent as itself (pi's `?? level`); "none" takes the off value.
    assert _transport(server, card=GPT55).build(_payload(reasoning_effort="high"))["reasoning"] == {
        "effort": "high", "summary": "auto"}
    assert _transport(server, card=SOL).build(_payload(reasoning_effort="none"))["reasoning"] == {
        "effort": "none", "summary": "auto"}
    assert "reasoning" not in _transport(server, card=ASTRA).build(_payload(reasoning_effort="none"))
    # tool_choice passes through; a salvage request without tools sends none.
    salvage = _transport(server).build({**_payload(tool_choice="none"), "tools": []})
    assert salvage["tool_choice"] == "none" and "tools" not in salvage
    # The verbosity is the transport's.
    assert _transport(server, verbosity="low").build(_payload())["text"] == {"verbosity": "low"}
    # An empty session id sends no cache key.
    assert "prompt_cache_key" not in _transport(server, session_id="").build(_payload())


def test_replay_only_when_unchanged():
    messages = lambda reply: [{"role": "system", "content": "S"}, {"role": "user", "content": "u"}, reply]
    stored = {"model": "gpt-6-astra", "digest": reply_digest("Done.", None),
              "items": [{"type": "reasoning", "id": "rs_1", "encrypted_content": "x"}, {"type": "message", "id": "msg_2"}]}
    reply = {"role": "assistant", "content": "Done.", PROVIDER_KEY: {"openai-codex-responses": stored}}
    same = {"api": "openai-codex-responses", "model": "gpt-6-astra"}
    replayed = chat_to_responses_input(messages(reply), provider_items=same)
    assert [item.get("type") for item in replayed[1:]] == ["reasoning", "message"]
    assert replayed[2]["id"] == "msg_2"
    changed = chat_to_responses_input(messages({**reply, "content": "Done. (compacted)"}), provider_items=same)
    assert [item.get("type") for item in changed[1:]] == ["message"] and changed[1]["id"] == "msg_dream_2"
    other_model = chat_to_responses_input(messages(reply), provider_items={**same, "model": "gpt-6-sol"})
    assert [item.get("type") for item in other_model[1:]] == ["message"] and other_model[1]["id"] == "msg_dream_2"
    other_api = chat_to_responses_input(messages(reply), provider_items={**same, "api": "openai-responses"})
    assert [item.get("type") for item in other_api[1:]] == ["message"]
    # Tool calls: the stored function_call id rides along only on the same call; a changed call drops every item.
    calls = [{"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    with_call = {"role": "assistant", "content": None, "tool_calls": calls, PROVIDER_KEY: {"openai-codex-responses": {
        "model": "gpt-6-astra", "digest": reply_digest(None, calls),
        "items": [{"type": "reasoning", "id": "rs_2"}, {"type": "function_call", "id": "fc_2", "call_id": "call_1"}]}}}
    items = chat_to_responses_input(messages(with_call), provider_items=same)[1:]
    assert items == [{"type": "reasoning", "id": "rs_2"},
                     {"type": "function_call", "call_id": "call_1", "name": "f", "arguments": "{}", "id": "fc_2"}]
    edited = {**with_call, "tool_calls": [{**calls[0], "function": {"name": "f", "arguments": "{\"a\": 1}"}}]}
    assert chat_to_responses_input(messages(edited), provider_items=same)[1:] == [
        {"type": "function_call", "call_id": "call_1", "name": "f", "arguments": "{\"a\": 1}"}]


def test_reasoning_rule_and_tool_outputs():
    assert reasoning_param(None, "high") is None                      # not a reasoning model
    assert reasoning_param({"off": None, "high": "high"}, None) is None
    assert reasoning_param({"high": "high"}, None) == {"effort": "none"}
    assert reasoning_param({"off": "none"}, None) == {"effort": "none"}
    assert reasoning_param({"off": None}, "none") is None
    assert reasoning_param({"high": "high"}, "none") == {"effort": "none", "summary": "auto"}
    assert reasoning_param({"xhigh": None}, "xhigh") == {"effort": "xhigh", "summary": "auto"}
    # Tool results: text, or parts when the message carries images and the card takes them.
    image = "data:image/png;base64,BBBB"
    tool = {"role": "tool", "tool_call_id": "c", "content": [
        {"type": "text", "text": "shot"}, {"type": "image_url", "image_url": {"url": image}}]}
    taking = chat_to_responses_input([tool], provider_items={"api": "a", "model": "m", "images": True})
    assert taking == [{"type": "function_call_output", "call_id": "c", "output": [
        {"type": "input_text", "text": "shot"}, {"type": "input_image", "detail": "auto", "image_url": image}]}]
    text_only = chat_to_responses_input([tool], provider_items={"api": "a", "model": "m", "images": False})
    assert text_only[0]["output"] == "shot"
    empty = chat_to_responses_input([{"role": "tool", "tool_call_id": "c", "content": ""}],
                                    provider_items={"api": "a", "model": "m"})
    assert empty[0]["output"] == "(no tool output)"
    # A leading system message becomes the instructions item only when a role is asked for; a later one is developer.
    history = [{"role": "system", "content": "S"}, {"role": "user", "content": "u"}, {"role": "system", "content": "later"}]
    assert chat_to_responses_input(history, provider_items={"api": "a", "model": "m"})[0] == {
        "role": "user", "content": [{"type": "input_text", "text": "u"}]}
    with_role = chat_to_responses_input(history, provider_items={"api": "a", "model": "m"}, instructions_role="developer")
    assert with_role[0] == {"role": "developer", "content": "S"} and with_role[-1] == {"role": "developer", "content": "later"}


# --- headers, url, errors ------------------------------------------------------------------------------------------

async def test_headers_and_url(server):
    server.script = _Script((FIXTURES / "codex_text.sse").read_bytes())
    transport = _transport(server, session_id="session-abc")
    await transport.open()
    try:
        await _chunks(transport, _payload())
    finally:
        await transport.aclose()
    request = server.requests[-1]
    assert request["path"] == "/backend-api/codex/responses"
    headers = request["headers"]
    assert headers["authorization"] == "Bearer " + (await _credentials().bearer())
    assert headers["chatgpt-account-id"] == "acct_123"
    assert headers["originator"] == "dream"
    assert headers["user-agent"] == f"dream/{__version__}"
    assert headers["openai-beta"] == "responses=experimental"
    assert headers["accept"] == "text/event-stream"
    assert headers["content-type"] == "application/json"
    assert headers["session-id"] == "session-abc" and headers["x-client-request-id"] == "session-abc"
    assert headers["x-openai-internal-codex-residency"] == "eu"
    assert request["body"]["prompt_cache_key"] == "session-abc"

    # The residency header only when the token carries the claim; "no_constraint" counts as absent.
    for credentials in (_credentials(residency=None), _credentials(residency="no_constraint"),
                        _credentials(token="not-a-jwt")):
        transport = _transport(server, credentials=credentials)
        await transport.open()
        try:
            await _chunks(transport, _payload())
        finally:
            await transport.aclose()
        assert "x-openai-internal-codex-residency" not in server.requests[-1]["headers"]
    # The account id falls back to the token's claim when the credential has none.
    transport = _transport(server, credentials=_credentials(account=None))
    await transport.open()
    try:
        await _chunks(transport, _payload())
    finally:
        await transport.aclose()
    assert server.requests[-1]["headers"]["chatgpt-account-id"] == "acct_123"

    assert codex_url("https://chatgpt.com/backend-api") == "https://chatgpt.com/backend-api/codex/responses"
    assert codex_url("https://chatgpt.com/backend-api/codex/") == "https://chatgpt.com/backend-api/codex/responses"
    assert codex_url("http://127.0.0.1:1/backend-api/codex/responses") == "http://127.0.0.1:1/backend-api/codex/responses"


async def test_usage_limit_is_not_retryable(server):
    limit = json.loads((FIXTURES / "codex_usage_limit.json").read_text())
    limit["error"]["resets_at"] = int(time.time()) + 600
    server.script = _Script(json.dumps(limit).encode(), status=429, headers={"retry-after": "30"}, kind="application/json")
    transport = _transport(server)
    await transport.open()
    try:
        async with transport.stream(_payload()) as resp:
            assert resp.status_code == 400
            assert resp.headers["retry-after"] == "30"
            body = json.loads(await resp.aread())
        assert body["error"]["code"] == "usage_limit_reached"
        assert body["error"]["message"] == "You have hit your ChatGPT usage limit (plus plan). Try again in ~10 min."
        assert body["status"] == 429

        server.script = _Script(json.dumps({"error": {"code": "rate_limit_exceeded", "message": "Slow down."}}).encode(),
                                status=429, headers={"retry-after": "7"}, kind="application/json")
        async with transport.stream(_payload()) as resp:
            assert resp.status_code == 429
            assert resp.headers["retry-after"] == "7"
            body = json.loads(await resp.aread())
        assert body == {"error": {"code": "rate_limit_exceeded", "message": "Slow down."}, "status": 429}

        server.script = _Script(b"<html>bad gateway</html>", status=502, kind="text/html")
        async with transport.stream(_payload()) as resp:
            assert resp.status_code == 502
            body = json.loads(await resp.aread())
        assert body == {"error": {"code": "http_502", "message": "<html>bad gateway</html>"}, "status": 502}
    finally:
        await transport.aclose()


async def test_signed_out_propagates_before_any_request(server):
    class _Out:
        async def current(self):
            raise SignedOut("Sign in to ChatGPT first (Settings > Models).")

        async def bearer(self):
            raise SignedOut("Sign in to ChatGPT first (Settings > Models).")

    transport = _transport(server, credentials=_Out())
    await transport.open()
    try:
        with pytest.raises(SignedOut):
            async with transport.stream(_payload()):
                pass
    finally:
        await transport.aclose()
    assert server.requests == []


async def test_loopback_guard(server):
    transport = CodexResponsesTransport(credentials=_credentials(), session_id="s", model_card=ASTRA,
                                        base_url="https://example.invalid")
    await transport.open()
    try:
        with pytest.raises(RuntimeError, match="tests never reach example.invalid"):
            async with transport.stream(_payload()):
                pass
    finally:
        await transport.aclose()
    assert transport.opened is False and transport.timeout == httpx.Timeout(None, connect=15.0, pool=15.0)
    assert transport.api == "openai-codex-responses" and transport.cache_sensitive is True


# --- the stream ----------------------------------------------------------------------------------------------------

async def test_stream_fixtures(server):
    transport = _transport(server)
    await transport.open()
    try:
        server.script = _Script((FIXTURES / "codex_text.sse").read_bytes())
        chunks, last = await _chunks(transport, _payload(reasoning_effort="high"))
        assert _deltas(chunks) == [{"content": "Hello"}, {"content": ", world."}, {}]
        assert _finishes(chunks) == [None, None, "stop"]
        assert {c["id"] for c in chunks} == {"resp_1"} and {c["model"] for c in chunks} == {"gpt-6-astra"}
        assert chunks[-1]["usage"] == {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
                                       "prompt_tokens_details": {"cached_tokens": 4},
                                       "completion_tokens_details": {"reasoning_tokens": 0}}
        assert last == "data: [DONE]"
        assert transport.last_items() == {"response_id": "resp_1", "model": "gpt-6-astra", "effort": "high",
                                          "digest": reply_digest("Hello, world.", None),
                                          "items": [{"type": "message", "id": "msg_1"}]}

        server.script = _Script((FIXTURES / "codex_tool.sse").read_bytes())
        chunks, last = await _chunks(transport, _payload())
        assert _deltas(chunks) == [
            {"tool_calls": [{"index": 0, "id": "call_abc", "type": "function",
                             "function": {"name": "read_file", "arguments": ""}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": "{\"path\":"}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": " \"a.txt\"}"}}]},
            {}]
        assert _finishes(chunks) == [None, None, None, "tool_calls"]
        assert last == "data: [DONE]"
        calls = [{"id": "call_abc", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\": \"a.txt\"}"}}]
        assert transport.last_items() == {"response_id": "resp_2", "model": "gpt-6-astra", "effort": None,
                                          "digest": reply_digest(None, calls),
                                          "items": [{"type": "function_call", "id": "fc_123", "call_id": "call_abc"}]}

        server.script = _Script((FIXTURES / "codex_reasoning.sse").read_bytes())
        chunks, last = await _chunks(transport, _payload())
        assert _deltas(chunks) == [{"reasoning_content": "Thinking about"}, {"reasoning_content": " the file."},
                                   {"reasoning_content": "\n\n"}, {"content": "Done."}, {}]
        assert _finishes(chunks)[-1] == "stop" and last == "data: [DONE]"
        assert chunks[-1]["usage"]["prompt_tokens_details"] == {"cached_tokens": 16}
        assert chunks[-1]["usage"]["completion_tokens_details"] == {"reasoning_tokens": 18}
        items = transport.last_items()
        assert items["items"] == [
            {"id": "rs_1", "type": "reasoning", "summary": [{"type": "summary_text", "text": "Thinking about the file."}],
             "encrypted_content": "gAAAAA-fake-encrypted-reasoning-fixture"},
            {"type": "message", "id": "msg_2"}]
        # The round trip: the reply the backend appends carries the items and replays them while unchanged.
        reply = {"role": "assistant", "content": "Done.", "reasoning_content": "Thinking about the file.\n\n",
                 PROVIDER_KEY: {transport.api: items}}
        history = [{"role": "system", "content": "S"}, {"role": "user", "content": "u"}, reply,
                   {"role": "user", "content": "next"}]
        replayed = transport.build(_payload(history))["input"]
        assert replayed[1] == items["items"][0]
        assert replayed[2]["id"] == "msg_2" and replayed[2]["content"][0]["text"] == "Done."
        compacted = transport.build(_payload([*history[:2], {**reply, "content": "Done (summary)."}, history[3]]))["input"]
        assert [item.get("type") for item in compacted] == [None, "message", None]

        server.script = _Script((FIXTURES / "codex_incomplete.sse").read_bytes())
        chunks, last = await _chunks(transport, _payload())
        assert _deltas(chunks) == [{"content": "Partial"}, {}] and _finishes(chunks) == [None, "length"]
        assert last == "data: [DONE]"
    finally:
        await transport.aclose()


async def test_error_events_and_an_unterminated_stream(server):
    transport = _transport(server)
    await transport.open()
    try:
        failed = ('data: {"type":"response.created","response":{"id":"resp_f"}}\n\n'
                  'data: {"type":"response.failed","response":{"id":"resp_f","status":"failed",'
                  '"error":{"code":"server_error","message":"The model is unavailable."}}}\n\n')
        server.script = _Script(failed.encode())
        chunks, last = await _chunks(transport, _payload())
        assert chunks == [{"id": "resp_f", "model": "gpt-6-astra",
                           "error": {"code": "server_error", "message": "The model is unavailable."}}]
        assert last != "data: [DONE]"
        assert transport.last_items() is None

        limit = ('data: {"type":"error","code":"usage_limit_reached","message":"limit",'
                 '"error":{"plan_type":"pro","resets_at":%d}}\n\n' % (int(time.time()) + 1800))
        server.script = _Script(limit.encode())
        chunks, _ = await _chunks(transport, _payload())
        assert chunks[0]["error"]["code"] == "usage_limit_reached"
        assert chunks[0]["error"]["message"] == "You have hit your ChatGPT usage limit (pro plan). Try again in ~30 min."

        server.script = _Script(b'data: {"type":"response.created","response":{"id":"resp_u"}}\n\n'
                                b'data: {"type":"response.output_text.delta","output_index":0,"delta":"lost"}\n\n')
        chunks, _ = await _chunks(transport, _payload())
        assert chunks == [{"id": "resp_u", "model": "gpt-6-astra", "error": {
            "code": "incomplete_stream", "message": "The stream ended before a terminal response event."}}]

        server.script = _Script(b'data: {"type":"response.created","response":{"id":"resp_j"}}\n\ndata: {not json\n\n')
        chunks, _ = await _chunks(transport, _payload())
        assert chunks[0]["error"]["code"] == "protocol_error"
    finally:
        await transport.aclose()


async def test_sse_events_join_data_lines_and_skip_the_rest():
    async def lines():
        for line in [": comment", "event: response.created", "data: {\"type\": \"a\",", "data: \"n\": 1}", "",
                     "data: [DONE]", "", "data: {\"type\": \"b\"}"]:
            yield line
    assert [event async for event in sse_events(lines())] == [{"type": "a", "n": 1}, {"type": "b"}]


async def test_responses_stream_to_chunks_is_pure():
    async def events():
        yield {"type": "response.created", "response": {"id": "r"}}
        yield {"type": "response.output_item.added", "output_index": 0,
               "item": {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "f", "arguments": ""}}
        yield {"type": "response.output_item.done", "output_index": 0,
               "item": {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "f", "arguments": "{\"k\": 1}"}}
        yield {"type": "response.completed", "response": {"id": "r", "status": "completed"}}
    items = {}
    lines = [line async for line in responses_stream_to_chunks(events(), model="m", items=items)]
    chunks = [json.loads(line[5:]) for line in lines[:-1]]
    assert _deltas(chunks) == [{"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "f", "arguments": ""}}]},
                               {"tool_calls": [{"index": 0, "function": {"arguments": "{\"k\": 1}"}}]}, {}]
    assert _finishes(chunks) == [None, None, "tool_calls"] and "usage" not in chunks[-1]
    assert lines[-1] == "data: [DONE]"
    assert items["items"] == [{"type": "function_call", "id": "fc_1", "call_id": "c1"}]


async def test_idle_watchdog(server):
    first = b'data: {"type":"response.created","response":{"id":"resp_w"}}\n\n' \
            b'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"msg_w","type":"message"}}\n\n' \
            b'data: {"type":"response.output_text.delta","output_index":0,"delta":"one"}\n\n'
    server.script = _Script(first, stall=2.0)
    transport = _transport(server, idle_timeout=0.2)
    await transport.open()
    try:
        started = time.monotonic()
        async with transport.stream(_payload()) as resp:
            lines = [line async for line in resp.aiter_lines()]
            elapsed = time.monotonic() - started
            assert resp.is_closed
        chunks = [json.loads(line[5:]) for line in lines if line.startswith("data:")]
        assert _deltas(chunks) == [{"content": "one"}]
        assert chunks[-1]["error"] == {"code": "idle_timeout", "message": "ChatGPT stream idle for 0.2 s"}
        assert elapsed < 1.0
    finally:
        await transport.aclose()


async def test_header_timeout_is_an_httpx_timeout(server):
    """Headers that do not arrive in time fail as an httpx timeout, which the backend's opening retry already handles."""
    server.script = _Script((FIXTURES / "codex_text.sse").read_bytes(), delay=1.0)
    transport = _transport(server, header_timeout=0.2)
    await transport.open()
    try:
        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout, match="ChatGPT sent no response headers within 0.2 s"):
            async with transport.stream(_payload()):
                pass
        assert time.monotonic() - started < 1.0
    finally:
        await transport.aclose()


async def test_a_stalled_error_body_is_cut(server):
    """A 5xx whose body stops after the headers is bounded too: the Codex client bounds no reads itself, so the
    error-body read runs under the idle timeout (the header timeout when there is none) and a cut body closes the
    response and reports an idle_timeout error with the wire status, which the backend retries as any 5xx."""
    server.script = _Script(b'{"error": {', status=502, kind="application/json", stall=2.0)
    transport = _transport(server, idle_timeout=0.3)
    await transport.open()
    try:
        started = time.monotonic()
        async with transport.stream(_payload()) as resp:
            assert resp.status_code == 502
            body = json.loads(await resp.aread())
            assert resp.is_closed
        elapsed = time.monotonic() - started
        assert body == {"error": {"code": "idle_timeout",
                                  "message": "ChatGPT answered HTTP 502 but its body stalled for 0.3 s"}, "status": 502}
        assert elapsed < 1.0
    finally:
        await transport.aclose()

    # Without an idle timeout the header timeout is the limit.
    server.script = _Script(b'{"error": {', status=503, kind="application/json", stall=2.0)
    transport = _transport(server, idle_timeout=None, header_timeout=0.3)
    await transport.open()
    try:
        started = time.monotonic()
        async with transport.stream(_payload()) as resp:
            assert resp.status_code == 503
            body = json.loads(await resp.aread())
        assert body["error"]["code"] == "idle_timeout" and body["status"] == 503
        assert time.monotonic() - started < 1.0
    finally:
        await transport.aclose()


async def test_post_assembles_a_body(server):
    transport = _transport(server)
    await transport.open()
    try:
        server.script = _Script((FIXTURES / "codex_text.sse").read_bytes())
        posted = await transport.post(_payload())
        assert posted.status_code == 200
        body = posted.json()
        assert body["choices"][0]["message"].pop("_provider")[transport.api] == transport.last_items()
        assert body == {
            "id": "resp_1", "model": "gpt-6-astra",
            "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
                      "prompt_tokens_details": {"cached_tokens": 4}, "completion_tokens_details": {"reasoning_tokens": 0}},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Hello, world."}}]}
        assert server.requests[-1]["body"]["stream"] is True          # the Codex endpoint only streams

        server.script = _Script((FIXTURES / "codex_reasoning.sse").read_bytes())
        message = (await transport.post(_payload())).json()["choices"][0]["message"]
        assert message.pop(PROVIDER_KEY)[transport.api] == transport.last_items()
        assert message == {"role": "assistant", "content": "Done.", "reasoning_content": "Thinking about the file.\n\n"}

        server.script = _Script((FIXTURES / "codex_tool.sse").read_bytes())
        body = (await transport.post(_payload())).json()
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        assert body["choices"][0]["message"].pop(PROVIDER_KEY)[transport.api] == transport.last_items()
        assert body["choices"][0]["message"] == {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_abc", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\": \"a.txt\"}"}}]}

        server.script = _Script(json.dumps({"error": {"code": "rate_limit_exceeded", "message": "Slow down."}}).encode(),
                                status=429, headers={"retry-after": "7"}, kind="application/json")
        posted = await transport.post(_payload())
        assert posted.status_code == 429 and posted.headers["retry-after"] == "7"
        assert posted.json() == {"error": {"code": "rate_limit_exceeded", "message": "Slow down."}, "status": 429}

        server.script = _Script(b'data: {"type":"error","code":"server_error","message":"Broken."}\n\n')
        posted = await transport.post(_payload())
        assert posted.status_code == 200 and posted.json() == {"error": {"code": "server_error", "message": "Broken."}}
    finally:
        await transport.aclose()


# --- the plain Responses transport (xAI / an API key; Q3 pins the xAI options) --------------------------------------

async def test_openai_responses_transport_builds_and_streams(server):
    card = {"id": "grok-4.7", "images": True, "thinking_levels": {"low": "low", "medium": "medium", "high": "high"}}
    transport = OpenAIResponsesTransport(api_key="k-fake", base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                         session_id="sess-1", model_card=card, provider_key="xai",
                                         extra_headers={"referrer": "dream"}, timeout=httpx.Timeout(30.0))
    payload = {**_payload(reasoning_effort="high"), "model": "grok-4.7", "max_tokens": 8}
    body = transport.build(payload)
    assert body["input"][0] == {"role": "developer", "content": "You are Dream."}
    assert body["max_output_tokens"] == 16 and body["temperature"] == 0.2
    assert body["prompt_cache_key"] == "sess-1" and body["store"] is False and body["stream"] is True
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["tool_choice"] == "auto" and body["tools"][0]["strict"] is False
    assert "instructions" not in body and "text" not in body
    plain = OpenAIResponsesTransport(api_key="k", base_url="http://127.0.0.1:1/v1", session_id="s",
                                     model_card={"id": "gpt-5.2", "thinking_levels": {"off": "none", "high": "high"}},
                                     timeout=httpx.Timeout(30.0)).build({**_payload(), "model": "gpt-5.2"})
    assert plain["reasoning"] == {"effort": "none"} and plain["include"] == ["reasoning.encrypted_content"]
    no_temp = OpenAIResponsesTransport(api_key="k", base_url="http://127.0.0.1:1/v1", session_id="s",
                                       model_card={"id": "x", "temperature": False}, timeout=httpx.Timeout(30.0))
    assert "temperature" not in no_temp.build(_payload()) and "reasoning" not in no_temp.build(_payload())

    await transport.open()
    try:
        server.script = _Script((FIXTURES / "responses_text.sse").read_bytes())
        chunks, last = await _chunks(transport, payload)
        assert _deltas(chunks) == [{"content": "Plain "}, {"content": "Responses."}, {}]
        assert last == "data: [DONE]" and transport.last_items()["response_id"] == "resp_r1"
        request = server.requests[-1]
        assert request["path"] == "/v1/responses"
        assert request["headers"]["authorization"] == "Bearer k-fake"
        assert request["headers"]["x-client-request-id"] == "sess-1"
        assert request["headers"]["referrer"] == "dream"
        server.script = _Script((FIXTURES / "responses_tool.sse").read_bytes())
        chunks, _ = await _chunks(transport, payload)
        assert _finishes(chunks)[-1] == "tool_calls"
        assert transport.last_items()["items"] == [{"type": "function_call", "id": "fc_r2", "call_id": "call_r2"}]
    finally:
        await transport.aclose()
    assert transport.api == "openai-responses" and transport.cache_sensitive is True
