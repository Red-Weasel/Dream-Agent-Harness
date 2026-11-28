"""Private opt-in wire capture: model-free HTTP and filesystem boundaries."""
import asyncio
import json
import os
import stat
from types import SimpleNamespace

import httpx
import pytest

from dream.core import raw_trace
from dream.tools.context import bind_context


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.delenv("DREAM_RAW_TRACE", raising=False)
    private = tmp_path / "app"
    private.mkdir(mode=0o700)
    monkeypatch.setattr(raw_trace.config, "DATA_DIR", private)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return SimpleNamespace(workspace=workspace, session_id="session-one")


def files(context):
    return list((context.workspace / ".dream" / "raw").glob("*/*"))


async def test_default_off_does_not_create_files_or_change_delivery(context):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"answer"))) as client:
        assert raw_trace.install_http_capture(client) is client
        with bind_context(context):
            result = await client.post("https://provider.invalid/v1/responses", json={"model": "test"})
        assert result.content == b"answer"
    raw_trace.append_event(context, "tool", {"all": [1, 2, 3]})
    assert not files(context)


async def test_exact_request_and_response_without_headers_or_query(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    chunks = [b'data: {"thinking":"all ', b'raw"}\n\n', b'data: [DONE]\n\n']
    consumed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in chunks:
                consumed.append(part)
                yield part

    requests = []
    async def handler(request):
        requests.append(request)
        return httpx.Response(200, stream=Stream(), headers={"x-secret": "response-secret"})

    wire = b'{ "model": "test", "messages": [{"content":"full prompt"}] }'
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client, provider="test")
        raw_trace.install_http_capture(client, provider="test")
        with bind_context(context):
            async with client.stream("POST", "https://provider.invalid/v1/responses?key=query-secret",
                content=wire, headers={"content-type": "application/json", "authorization": "Bearer header-secret"}) as response:
                assert consumed == []
                assert b"".join([part async for part in response.aiter_raw()]) == b"".join(chunks)
    paths = files(context)
    assert len(requests) == 1
    assert len(paths) == 3
    assert next(p for p in paths if p.name.endswith(".request.json")).read_bytes() == wire
    assert next(p for p in paths if p.name.endswith(".response.bin")).read_bytes() == b"".join(chunks)
    metadata = json.loads(next(p for p in paths if p.name.endswith(".meta.json")).read_text())
    assert metadata["status"] == "complete"
    for path in paths:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert not any(secret in path.read_bytes() for secret in [b"query-secret", b"header-secret", b"response-secret"])
    assert stat.S_IMODE(paths[0].parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("method,path", [("POST", "/oauth/token"), ("POST", "/token"),
    ("POST", "/oauth/responses"), ("POST", "/auth/messages"), ("GET", "/v1/models"),
    ("GET", "/v1/responses"), ("POST", "/v1/embeddings"), ("POST", "/v1/models")])
async def test_auth_discovery_and_non_generation_are_not_captured(context, monkeypatch, method, path):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"secret": "token"}))) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            await client.request(method, "https://provider.invalid" + path, json={"secret": "token"})
    assert not files(context)


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/backend-api/codex/responses", "/v1/messages",
    "/v1/models/gemini:generateContent", "/v1/models/gemini:streamGenerateContent",
    "/v1internal:streamGenerateContent"])
async def test_inference_routes_are_captured(context, monkeypatch, path):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"raw"))) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            await client.post("https://provider.invalid" + path, json={"request": {"model": "gemini"}})
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["model"] == "gemini"
    assert metadata["session_id"] == context.session_id
    assert metadata["status"] == "complete"


async def test_legacy_global_context_is_never_used(context, monkeypatch):
    from dream.tools import context as contexts
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    monkeypatch.setattr(contexts, "_CTX", context)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"raw"))) as client:
        raw_trace.install_http_capture(client)
        await client.post("https://provider.invalid/responses", json={"model": "test"})
    assert not files(context)


async def test_cancel_preserves_original_cancellation_and_partial_bytes(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    entered = asyncio.Event()
    closed = []
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            entered.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.append(True)

    calls = []
    async def handler(request):
        calls.append(request)
        return httpx.Response(200, stream=Stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            task = asyncio.create_task(client.post("https://provider.invalid/responses", json={"model": "test"}))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert len(calls) == 1
    assert closed == [True]
    assert next(p for p in files(context) if p.name.endswith(".response.bin")).read_bytes() == b"partial"
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["status"] == "interrupted"
    assert metadata["capture_complete"] is False


async def test_stream_error_is_not_replaced_or_replayed(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    failure = RuntimeError("private-error-value")
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            raise failure
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, stream=Stream())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context), pytest.raises(RuntimeError) as raised:
            await client.post("https://provider.invalid/responses", json={"model": "test"})
    assert raised.value is failure
    assert len(calls) == 1
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["status"] == "error" and metadata["error_type"] == "RuntimeError"
    assert "private-error-value" not in json.dumps(metadata)


async def test_pending_headers_are_not_claimed_complete(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("header timeout")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context), pytest.raises(httpx.ReadTimeout):
            await client.post("https://provider.invalid/responses", json={"model": "test"})
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["status"] == "pending_response" and metadata["capture_complete"] is False
    assert len(calls) == 1


async def test_storage_failure_warns_without_changing_model_output(context, monkeypatch, caplog):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    original = raw_trace._Capture._write
    def failing(self, suffix, content, **kwargs):
        if suffix == "response.bin":
            raise OSError("secret-local-path")
        return original(self, suffix, content, **kwargs)
    monkeypatch.setattr(raw_trace._Capture, "_write", failing)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"unmodified"))) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            response = await client.post("https://provider.invalid/responses", json={"model": "test"})
    assert response.content == b"unmodified"
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["capture_complete"] is False and metadata["capture_error"] == "OSError"
    assert "capture failed" in caplog.text and "secret-local-path" not in caplog.text


def test_full_events_and_file_preference(context):
    preference = raw_trace.config.DATA_DIR / "raw-trace.json"
    preference.write_text('{"enabled":true}')
    preference.chmod(0o600)
    data = {"nested": {"raw": "x" * 1_000_000}, "other": [1, False, None], "unicode": "α"}
    raw_trace.append_event(context, "tool_result", data)
    event_file = next(p for p in files(context) if p.name == "events.jsonl")
    assert json.loads(event_file.read_text())["data"] == data
    assert stat.S_IMODE(event_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("target,attack", [(".dream", "symlink"), ("raw", "symlink"),
    ("session", "symlink"), ("events", "symlink"), ("events", "hardlink"),
    ("events", "fifo"), ("raw", "public"), ("session", "public"), ("events", "public")])
def test_storage_attacks_fail_closed(context, monkeypatch, caplog, tmp_path, target, attack):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    victim = outside / "victim"
    victim.write_bytes(b"untouched")
    victim.chmod(0o600)
    parents = [context.workspace / ".dream", context.workspace / ".dream/raw",
               context.workspace / ".dream/raw/session-one"]
    index = {".dream": 0, "raw": 1, "session": 2, "events": 3}[target]
    for parent in parents[:index]:
        parent.mkdir(mode=0o700)
    target_path = parents[index] if index < 3 else parents[2] / "events.jsonl"
    if attack == "symlink":
        target_path.symlink_to(victim if index == 3 else outside)
    elif attack == "hardlink":
        os.link(victim, target_path)
    elif attack == "fifo":
        os.mkfifo(target_path, 0o600)
    elif index < 3:
        target_path.mkdir(mode=0o755)
    else:
        target_path.write_bytes(b"public")
        target_path.chmod(0o644)
    raw_trace.append_event(context, "event", {"secret": "do-not-write"})
    assert victim.read_bytes() == b"untouched"
    assert list(outside.iterdir()) == [victim]
    assert "capture failed" in caplog.text


def test_existing_owner_controlled_dream_parent_can_be_public(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    parent = context.workspace / ".dream"
    parent.mkdir(mode=0o755)
    raw_trace.append_event(context, "event", {"full": True})
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert len(files(context)) == 1
    assert stat.S_IMODE((parent / "raw").stat().st_mode) == 0o700


async def test_concurrent_sessions_on_shared_client_stay_isolated(context, monkeypatch, tmp_path):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    second = SimpleNamespace(workspace=tmp_path / "other", session_id="../../untrusted-session")
    second.workspace.mkdir()
    ready = asyncio.Event()
    calls = []
    async def handler(request):
        calls.append(request)
        if len(calls) == 2:
            ready.set()
        await ready.wait()
        return httpx.Response(200, content=request.content)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        async def send(ctx, identity):
            with bind_context(ctx):
                return await client.post("https://provider.invalid/responses", json={"model": identity})
        await asyncio.wait_for(asyncio.gather(send(context, "first"), send(second, "second")), 2)
    for ctx, identity in [(context, "first"), (second, "second")]:
        paths = files(ctx)
        assert len(paths) == 3
        assert json.loads(next(p for p in paths if p.name.endswith(".request.json")).read_text()) == {"model": identity}
        assert json.loads(next(p for p in paths if p.name.endswith(".response.bin")).read_text()) == {"model": identity}
        assert ctx.workspace in paths[0].parents


async def test_redirect_cannot_carry_capture_into_auth_exchange(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    def handler(request):
        if request.url.path == "/responses":
            return httpx.Response(307, headers={"location": "/oauth/token"}, content=b"redirect")
        return httpx.Response(200, json={"access_token": "never-capture-auth-secret"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            response = await client.post("https://provider.invalid/responses", json={"model": "test"})
    assert response.json()["access_token"] == "never-capture-auth-secret"
    assert all(b"never-capture-auth-secret" not in path.read_bytes() for path in files(context))


def test_traces_in_any_git_workspace_are_ignored(context, monkeypatch):
    import subprocess
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    subprocess.run(["git", "init", "-q", str(context.workspace)], check=True, capture_output=True)
    raw_trace.append_event(context, "event", {"private": "conversation"})
    trace = context.workspace / ".dream/raw/session-one/events.jsonl"
    result = subprocess.run(["git", "check-ignore", "-q", str(trace)], cwd=context.workspace)
    assert result.returncode == 0
    ignore = context.workspace / ".dream/raw/.gitignore"
    assert ignore.read_bytes() == b"*\n"
    assert stat.S_IMODE(ignore.stat().st_mode) == 0o600


@pytest.mark.parametrize("attack", ["symlink", "hardlink", "public", "wrong"])
def test_unsafe_existing_ignore_is_not_replaced(context, monkeypatch, tmp_path, caplog, attack):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    raw = context.workspace / ".dream/raw"
    raw.mkdir(parents=True, mode=0o700)
    target = raw / ".gitignore"
    victim = tmp_path / "ignore-victim"
    victim.write_bytes(b"*\n")
    victim.chmod(0o600)
    if attack == "symlink":
        target.symlink_to(victim)
    elif attack == "hardlink":
        os.link(victim, target)
    else:
        target.write_bytes(b"*\n" if attack == "public" else b"user-authored-rule\n")
        target.chmod(0o644 if attack == "public" else 0o600)
    before = target.read_bytes()
    raw_trace.append_event(context, "event", {"private": "no-write"})
    assert target.read_bytes() == before
    assert victim.read_bytes() == b"*\n"
    assert not (raw / "session-one").exists()
    assert "capture failed" in caplog.text


async def test_broken_warning_sink_cannot_break_http_or_event_delivery(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    def fail(*args, **kwargs):
        raise OSError("failing disk and log sink")
    monkeypatch.setattr(raw_trace, "_write_all", fail)
    monkeypatch.setattr(raw_trace._LOG, "warning", fail)
    raw_trace.append_event(context, "event", {"all": "data"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"success"))) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            response = await client.post("https://provider.invalid/responses", json={"model": "test"})
    assert response.content == b"success"


@pytest.mark.parametrize("attack", ["symlink", "hardlink", "replace"])
async def test_changed_response_file_is_rejected_without_altering_http(context, monkeypatch, tmp_path, caplog, attack):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    victim = tmp_path / "response-victim"
    victim.write_bytes(b"untouched")
    victim.chmod(0o600)
    def handler(request):
        target = next(p for p in files(context) if p.name.endswith(".response.bin"))
        target.unlink()
        if attack == "symlink":
            target.symlink_to(victim)
        elif attack == "hardlink":
            os.link(victim, target)
        else:
            target.write_bytes(b"replacement")
            target.chmod(0o600)
        return httpx.Response(200, content=b"success")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            response = await client.post("https://provider.invalid/responses", json={"model": "test"})
    assert response.content == b"success"
    assert victim.read_bytes() == b"untouched"
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["capture_complete"] is False
    assert "capture failed" in caplog.text


async def test_reused_request_cannot_capture_after_disabled(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=b"first" if len(calls) == 1 else b"disabled-response")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        request = client.build_request("POST", "https://provider.invalid/responses", json={"model": "test"})
        with bind_context(context):
            await client.send(request)
            monkeypatch.delenv("DREAM_RAW_TRACE")
            await client.send(request)
    assert len(calls) == 2 and len(files(context)) == 3
    assert all(b"disabled-response" not in path.read_bytes() for path in files(context))


def test_context_and_preference_must_be_explicit_and_private(context, monkeypatch, caplog):
    preference = raw_trace.config.DATA_DIR / "raw-trace.json"
    preference.write_text('{"enabled":true}')
    preference.chmod(0o644)
    raw_trace.append_event(context, "event", {})
    assert not files(context)
    assert "capture failed" in caplog.text
    preference.chmod(0o600)
    raw_trace.append_event(SimpleNamespace(workspace=context.workspace, session_id=""), "event", {})
    assert not files(context)
    raw_trace.append_event(None, "event", {})
    assert not files(context)


async def test_capture_has_no_request_or_response_size_truncation(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    request_body = json.dumps({"model": "test", "content": "full" * 300000}).encode()
    response_body = b"response" * 180000
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=response_body))) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            response = await client.post("https://provider.invalid/responses", content=request_body)
    assert response.content == response_body
    assert next(p for p in files(context) if p.name.endswith(".request.json")).read_bytes() == request_body
    assert next(p for p in files(context) if p.name.endswith(".response.bin")).read_bytes() == response_body


async def test_worker_attribution_is_frozen_per_request(context, monkeypatch):
    from dream.core.backends.openai_compat import _AGENT_ACTIVITY
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    ready = asyncio.Event()
    calls = []
    async def handler(request):
        calls.append(request)
        if len(calls) == 2:
            ready.set()
        await ready.wait()
        return httpx.Response(200, content=request.content)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        async def send(identity):
            token = _AGENT_ACTIVITY.set({"run_id": identity, "agent": identity * 200, "model": identity})
            try:
                with bind_context(context):
                    await client.post("https://provider.invalid/responses", json={"model": identity})
                    raw_trace.append_event(context, "worker", {"identity": identity})
            finally:
                _AGENT_ACTIVITY.reset(token)
        await asyncio.wait_for(asyncio.gather(send("a"), send("b")), 2)
    metadata = [json.loads(p.read_text()) for p in files(context) if p.name.endswith(".meta.json")]
    assert len(metadata) == 2
    for record in metadata:
        assert record["worker"] == {"run_id": record["model"], "agent": record["model"] * 200, "model": record["model"]}
    events = [json.loads(line) for line in next(p for p in files(context) if p.name == "events.jsonl").read_text().splitlines()]
    assert {event["data"]["identity"] for event in events} == {"a", "b"}
    assert all(event["worker"]["run_id"] == event["data"]["identity"] for event in events)


async def test_repeated_empty_response_replacement_never_reuses_old_identity(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    def handler(request):
        capture = request.extensions[raw_trace._EXTENSION]
        target = context.workspace / ".dream/raw/session-one" / (capture.identity + ".response.bin")
        target.unlink()
        target.write_bytes(b"")  # Same length as the original: inode/size alone are insufficient.
        target.chmod(0o600)
        return httpx.Response(200, content=b"still-delivered")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            for _ in range(50):
                response = await client.post("https://provider.invalid/responses", json={"model": "test"})
                assert response.content == b"still-delivered"
    metadata = [json.loads(p.read_text()) for p in files(context) if p.name.endswith(".meta.json")]
    assert len(metadata) == 50
    assert all(item["capture_complete"] is False for item in metadata)
    assert all(item["saved_response_bytes"] == 0 for item in metadata)


async def test_native_gemini_model_comes_only_from_path_segment(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"ok"))) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            await client.post("https://provider.invalid/v1/models/gemini-test:streamGenerateContent?key=never-store-query",
                              json={"contents": []})
    metadata = json.loads(next(p for p in files(context) if p.name.endswith(".meta.json")).read_text())
    assert metadata["model"] == "gemini-test"
    assert "never-store-query" not in json.dumps(metadata)


def test_response_inode_stays_pinned_even_without_timestamp_identity(context, monkeypatch):
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    monkeypatch.setattr(raw_trace, "_file_identity", lambda info: None)  # Simulate unusable generation timestamps.
    capture = raw_trace._Capture(context, b"{}", "test", "responses")
    target = context.workspace / ".dream/raw/session-one" / (capture.identity + ".response.bin")
    target.unlink()
    target.write_bytes(b"")
    target.chmod(0o600)
    capture.chunk(b"must-not-append")
    capture.finish("complete")
    assert target.read_bytes() == b""
    assert capture.failed is True and capture.meta["capture_complete"] is False
    assert capture._pins == {}


def test_pins_close_on_finish_constructor_failure_and_pending_gc(context, monkeypatch):
    import gc
    import weakref
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    capture = raw_trace._Capture(context, b"{}", "test", "responses")
    pins = list(capture._pins.values())
    assert len(pins) == 4
    capture.finish("interrupted")
    capture.finish("interrupted")
    for fd in pins:
        with pytest.raises(OSError):
            os.fstat(fd)
    pending = raw_trace._Capture(context, b"{}", "test", "responses")
    pins = list(pending._pins.values())
    reference = weakref.ref(pending)
    del pending
    gc.collect()
    assert reference() is None
    for fd in pins:
        with pytest.raises(OSError):
            os.fstat(fd)
    before = len(os.listdir("/proc/self/fd"))
    def fail(*args):
        raise OSError("storage failure")
    monkeypatch.setattr(raw_trace, "_write_all", fail)
    with pytest.raises(OSError):
        raw_trace._Capture(context, b"{}", "test", "responses")
    assert len(os.listdir("/proc/self/fd")) == before


async def test_preheader_failures_release_pins_after_request_gc(context, monkeypatch):
    import gc
    import weakref
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    captures, descriptors = [], []
    def handler(request):
        capture = request.extensions[raw_trace._EXTENSION]
        captures.append(weakref.ref(capture))
        descriptors.extend(capture._pins.values())
        raise httpx.ReadTimeout("unaccepted request")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        raw_trace.install_http_capture(client)
        with bind_context(context):
            for _ in range(20):
                try:
                    await client.post("https://provider.invalid/responses", json={"model": "test"})
                except httpx.ReadTimeout:
                    pass
    gc.collect()
    assert all(reference() is None for reference in captures)
    for fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(fd)
