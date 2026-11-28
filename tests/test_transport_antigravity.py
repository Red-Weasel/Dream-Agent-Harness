"""Direct subscription model fixtures with history replay and concurrency."""
import asyncio
import json

import httpx
import pytest

from dream.core.backends.transports import base
from dream.core.backends.transports.antigravity import AntigravityTransport
from dream.core.signin.store import Credential


class Credentials:
    def __init__(self, project="fixture-project"):
        self.project = project

    async def current(self):
        return Credential("gemini", "fixture-access", "fixture-refresh", 9999999999, project=self.project)


def payload(text="hello"):
    return {"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": text}], "max_tokens": 2048}


def event(parts, finish="STOP"):
    return {"response": {"candidates": [{"content": {"role": "model", "parts": parts},
                        "finishReason": finish}],
             "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 7, "thoughtsTokenCount": 3,
                               "cachedContentTokenCount": 4}}, "traceId": "fixture-trace"}


def sse(*events):
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events)


@pytest.fixture
def setup(monkeypatch):
    calls = []
    state = {"status": 200, "body": sse(event([{"text": "hello"}]))}
    async def send(request):
        calls.append(request)
        return httpx.Response(state["status"], text=state["body"], headers={"content-type": "text/event-stream"})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(send))
    return calls, state


async def test_single_subscription_http_turn_and_usage(setup):
    calls, _ = setup
    transport = AntigravityTransport(credentials=Credentials(), session_id="bot-a")
    try:
        result = (await transport.post(payload())).json()
    finally:
        await transport.aclose()
    assert len(calls) == 1
    req = calls[0]
    assert str(req.url) == "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse"
    assert req.headers["authorization"] == "Bearer fixture-access"
    assert "x-goog-api-key" not in req.headers
    body = json.loads(req.content)
    assert body["project"] == "fixture-project" and body["model"] == "gemini-3.8-flash"
    assert body["request"]["sessionId"] == "bot-a" and body["request"]["contents"][0]["parts"] == [{"text": "hello"}]
    assert result["choices"][0]["message"]["content"] == "hello"
    assert result["usage"] == {"prompt_tokens":12,"completion_tokens":10,"total_tokens":22,
                                "prompt_tokens_details":{"cached_tokens":4}}


async def test_consumer_http_identity_is_accepted_without_changing_body_identity(monkeypatch):
    """Google accepts its consumer product prefix, with Dream's version explicit."""
    from dream import __version__

    calls = []

    def consumer_service(request):
        calls.append(request)
        if not request.headers["user-agent"].startswith("antigravity/"):
            return httpx.Response(403, json={"error": {"message": "Synthetic product identity denial"}})
        return httpx.Response(200, text=sse(event([{"text": "accepted"}])))

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(consumer_service))
    transport = AntigravityTransport(credentials=Credentials(None), session_id="bot-identity")
    try:
        response = await transport.post(payload())
    finally:
        await transport.aclose()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "accepted"
    assert len(calls) == 1
    from dream.core.signin.antigravity import user_agents
    assert calls[0].headers["user-agent"] == user_agents(__version__)[0]     # the installed app's identity (DREAM-502)
    body = json.loads(calls[0].content)
    assert body["userAgent"] == "dream/" + __version__
    assert "project" not in body


async def test_tool_call_signature_and_result_survive_second_turn(setup):
    calls, state = setup
    tool = {"functionCall": {"name": "read_file", "args": {"path": "notes.txt"}, "id": "fixture-call"},
            "thoughtSignature": "fixture-signature"}
    state["body"] = sse(event([{"text": "thinking", "thought": True}, tool]))
    transport = AntigravityTransport(credentials=Credentials(), session_id="bot-a")
    try:
        first = (await transport.post(payload())).json()["choices"][0]
        assert first["finish_reason"] == "tool_calls"
        message = first["message"]
        assert message["tool_calls"][0]["id"] == "fixture-call"
        follow = payload()
        follow["messages"] += [message, {"role":"tool", "tool_call_id":"fixture-call", "content":"file contents"}]
        follow["tools"] = [{"type":"function","function":{"name":"read_file","parameters":{"type":"object"}}}]
        follow["tool_choice"] = "none"
        state["body"] = sse(event([{"text":"done"}]))
        await transport.post(follow)
    finally:
        await transport.aclose()
    body = json.loads(calls[1].content)["request"]
    assert body["contents"][1]["parts"][1] == tool
    assert body["contents"][2]["parts"][0]["functionResponse"]["name"] == "read_file"
    assert body["contents"][2]["parts"][0]["functionResponse"]["id"] == "fixture-call"
    assert body["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"
    assert body["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == {"type":"object"}


@pytest.mark.parametrize("body,code", [(sse({"error":{"code":429,"message":"quota"}}),"429"),
    (sse({"unexpected":True}),"invalid_response"),
    (sse({"response":{"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}}),"incomplete_stream")])
async def test_provider_errors_malformed_wrapper_and_truncation_fail(setup, body, code):
    _, state = setup
    state["body"] = body
    transport = AntigravityTransport(credentials=Credentials(), session_id="bot-a")
    try:
        result = (await transport.post(payload())).json()
        assert result["error"]["code"] == code
    finally:
        await transport.aclose()


@pytest.mark.parametrize("status, attempts", [(403, 2), (429, 1), (500, 1)])
async def test_http_error_preserves_status_and_does_not_retry(setup, status, attempts):
    # A refusal is reported as it came and is never retried -- except that a 403 is asked once more under Dream's
    # own identity (DREAM-502), because a 403 can be about WHO is asking. One attempt per identity, no more.
    calls, state = setup
    state.update(status=status, body=json.dumps({"error":{"status":"PERMISSION_DENIED","message":"not eligible"}}))
    transport = AntigravityTransport(credentials=Credentials(), session_id="bot-a")
    try:
        result = await transport.post(payload())
        assert result.status_code == status and result.json()["error"]
        assert len(calls) == attempts
        assert len({call.headers["user-agent"] for call in calls}) == attempts
    finally:
        await transport.aclose()


async def test_verified_consumer_without_project_omits_project_on_wire(setup):
    calls, _ = setup
    transport = AntigravityTransport(credentials=Credentials(None), session_id="bot-a")
    try:
        result = await transport.post(payload())
    finally:
        await transport.aclose()
    assert result.json()["choices"][0]["message"]["content"] == "hello"
    assert len(calls) == 1 and "project" not in json.loads(calls[0].content)


async def test_two_bots_keep_request_project_session_and_history_isolated(setup):
    calls, _ = setup
    one = AntigravityTransport(credentials=Credentials("project-a"), session_id="bot-a")
    two = AntigravityTransport(credentials=Credentials("project-b"), session_id="bot-b")
    try:
        await asyncio.gather(one.post(payload("one")), two.post(payload("two")))
    finally:
        await asyncio.gather(one.aclose(), two.aclose())
    bodies = [json.loads(c.content) for c in calls]
    assert {(b["project"],b["request"]["sessionId"],b["request"]["contents"][0]["parts"][0]["text"])
             for b in bodies} == {("project-a","bot-a","one"),("project-b","bot-b","two")}
    assert bodies[0]["requestId"] != bodies[1]["requestId"]


async def test_cancellation_closes_stream_without_retry(monkeypatch):
    entered = asyncio.Event()
    closed = asyncio.Event()
    class BlockingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""
        async def aclose(self):
            closed.set()
    requests = []
    async def send(request):
        requests.append(request)
        return httpx.Response(200, stream=BlockingBody())
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(send))
    transport = AntigravityTransport(credentials=Credentials(), session_id="bot-a")
    try:
        task = asyncio.create_task(transport.post(payload()))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set() and len(requests) == 1
    finally:
        await transport.aclose()


async def test_generation_falls_back_to_dreams_identity_when_the_apps_is_refused(monkeypatch):
    """DREAM-502: if the service refuses the installed app's identity, Dream's own is tried once -- never worse than before."""
    from dream import __version__
    from dream.core.signin.antigravity import user_agents
    app_identity, own_identity = user_agents(__version__)
    seen = []

    def service(request):
        seen.append(request.headers["user-agent"])
        if request.headers["user-agent"] == app_identity:
            return httpx.Response(403, json={"error": {"message": "Synthetic identity refusal"}})
        return httpx.Response(200, text=sse(event([{"text": "accepted"}])))

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(service))
    transport = AntigravityTransport(credentials=Credentials(None), session_id="bot-fallback")
    try:
        response = await transport.post(payload())
    finally:
        await transport.aclose()
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "accepted"
    assert seen == [app_identity, own_identity]


def test_the_presented_release_comes_from_the_installed_app(tmp_path, monkeypatch):
    import json as _json
    import struct
    from dream.core.signin import antigravity
    package = _json.dumps({"name": "antigravity", "version": "9.4.2"}).encode()
    header = _json.dumps({"files": {"package.json": {"size": len(package), "offset": "0"}}}).encode()
    padded = header + b"\0" * (-len(header) % 4)
    archive = tmp_path / "Antigravity-x64" / "resources" / "app.asar"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(struct.pack("<4I", 4, len(padded) + 8, len(padded) + 4, len(header)) + padded + package)
    assert antigravity._archive_release(archive) == "9.4.2"
    assert antigravity._archive_release(tmp_path / "missing.asar") is None
    (tmp_path / "junk.asar").write_bytes(b"not an archive at all")
    assert antigravity._archive_release(tmp_path / "junk.asar") is None
    monkeypatch.setattr(antigravity, "_APP_ARCHIVES", (str(tmp_path / "Antigravity*" / "resources" / "app.asar"),))
    monkeypatch.setattr(antigravity, "_client_version", None)
    monkeypatch.delenv("DREAM_ANTIGRAVITY_VERSION", raising=False)
    assert antigravity.client_version() == "9.4.2"
    # DREAM-639: the current client's form ("hub"); under the old form the service lists no Gemini 4 models
    assert antigravity.user_agents("0.0.1")[0].startswith("antigravity/hub/9.4.2 (aidev_client; os_type=linux; arch=")
    monkeypatch.setattr(antigravity, "_client_version", None)
    monkeypatch.setattr(antigravity, "_APP_ARCHIVES", ())
    assert antigravity.client_version() == antigravity.ANTIGRAVITY_CLIENT_VERSION     # no app found: the floor

