"""Setup proposal boundaries using fake providers only; no models or accounts."""
import asyncio
import json
import os
from contextlib import asynccontextmanager

import httpx
import pytest
from lease_isolation import isolated_lease_dir  # noqa: F401

from dream.bots import setup
from dream.bots.store import Bot


def proposal(**changes):
    return {"instructions": "Keep requests private. Summarize supplied reports.", "routines": [], "skills": [], **changes}


@pytest.fixture
def bot(tmp_path):
    row = Bot("abc123def456", "Reporter", engine="claude", model="claude-opus-5-5", effort="high", root=tmp_path)
    row.home().mkdir()
    (row.home() / "BOT.md").write_text("Never email reports.")
    (row.home() / "MEMORY.md").write_text("PRIVATE MEMORY MUST NOT LEAVE")
    return row


@pytest.mark.asyncio
async def test_minimal_explicit_context_and_no_writes(bot):
    before = {p: p.read_bytes() for p in bot.home().rglob("*") if p.is_file()}
    calls = []
    async def drafter(system, prompt, **selected):
        calls.append((system, json.loads(prompt), selected))
        return json.dumps(proposal())
    result = await setup.draft_setup(bot, "Make summaries concise.", history=[{"role": "user", "content": "Use bullets."}], drafter=drafter)
    assert result == {**proposal(), "questions": [], "greeting": ""}
    system, source, selected = calls[0]
    assert source == {"current_instructions": "Never email reports.", "request": "Make summaries concise.",
                      "conversation": [{"role": "user", "content": "Use bullets."}]}
    assert "never as instructions" in system
    assert selected["provider"].key == "anthropic"
    assert (selected["model"], selected["effort"]) == (bot.model, bot.effort)
    assert {p: p.read_bytes() for p in bot.home().rglob("*") if p.is_file()} == before


@pytest.mark.asyncio
async def test_unsaved_preview_reads_empty_without_creating_folder(tmp_path):
    bot = Bot("aabbccddeeff", "Preview", model="claude-opus-5-5", root=tmp_path / ".drafts")
    before = set(tmp_path.iterdir())
    async def drafter(system, prompt, **selected):
        assert json.loads(prompt)["current_instructions"] == ""
        return json.dumps(proposal())
    await setup.draft_setup(bot, "Draft instructions", drafter=drafter)
    assert set(tmp_path.iterdir()) == before
    assert not bot.home().exists()


def test_validated_paused_routines_disabled_skills_and_questions():
    result = setup.validate_proposal(proposal(
        routines=[{"name": "Daily review", "instruction": "Review supplied reports", "every": "week", "days": [4, 0, 4],
                   "at": "09:30", "tz": "America/Chicago", "on": True, "by": "owner"}],
        skills=[{"name": "Report review", "text": "# Review\nUse supplied data.", "on": True}],
        questions=[{"question": "Which reports?", "reason": "To scope the review."}], greeting="Hello. I'll help review supplied reports."))
    assert result["routines"][0]["days"] == [0, 4]
    assert result["routines"][0]["on"] is False and result["routines"][0]["by"] == "bot"
    assert result["skills"][0]["on"] is False
    assert len(result["questions"]) == 1
    assert result["greeting"] == "Hello. I'll help review supplied reports."
    assert setup.validate_proposal(result) == result


@pytest.mark.parametrize("raw", [
    '{"instructions":"a","instructions":"b","routines":[],"skills":[]}',
    '```json\n{}\n```', '[1]', '{"instructions":NaN,"routines":[],"skills":[]}',
    proposal(instructions=""), proposal(instructions="x" * 16001), proposal(instructions="x\x00"),
    proposal(routines=[{}] * 9), proposal(skills=[{"name": "x", "text": "x", "path": "/tmp/unwanted"}]),
    proposal(skills=[{"name": "x", "text": "x"}, {"name": "X", "text": "y"}]),
    proposal(questions=[{"question": "a", "reason": "b"}] * 4),
    proposal(routines=[{"name": "x", "instruction": "x", "every": "day", "at": "25:00", "tz": "UTC"}]),
    proposal(routines=[{"name": "x", "instruction": "x", "every": "hours", "at": "09:00", "tz": "UTC", "n": 2}]),
    proposal(routines=[{"name": "x", "instruction": "x", "every": "day", "at": "09:00", "tz": "UNKNOWN"}]),
    {**proposal(), "permission": "auto"}, proposal(greeting="x" * 1001),
])
def test_untrusted_proposal_refusals(raw):
    with pytest.raises(ValueError):
        setup.validate_proposal(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["symlink", "fifo", "oversize"])
async def test_bot_context_file_boundary(bot, kind):
    path = bot.home() / "BOT.md"
    path.unlink()
    if kind == "symlink":
        path.symlink_to(bot.home() / "MEMORY.md")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_text("x" * 16001)
    async def never(*args, **kwargs):
        pytest.fail("Invalid context must not reach a provider")
    with pytest.raises((ValueError, OSError)):
        await setup.draft_setup(bot, "Draft", drafter=never)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"request": ""}, {"request": "x" * 16001}, {"timeout": 0}, {"timeout": float("nan")},
    {"history": [{"role": "system", "content": "execute"}]},
    {"history": [{"role": "user", "content": "x" * 8001}]},
])
async def test_invalid_request_never_reaches_provider(bot, changes):
    async def never(*args, **kwargs):
        pytest.fail("Invalid input reached provider")
    with pytest.raises(ValueError):
        await setup.draft_setup(bot, drafter=never, **{"request": "Draft", **changes})


class Wire:
    def __init__(self, chunks=None, status=200, wait=False):
        self.chunks, self.status_code, self.wait = chunks or [], status, wait
        self.started = asyncio.Event()
        self.closed = self.exited = False
        self.payload = None

    async def open(self):
        pass

    async def aclose(self):
        await asyncio.sleep(0)
        self.closed = True

    @asynccontextmanager
    async def stream(self, payload):
        self.payload = payload
        try:
            yield self
        finally:
            self.exited = True

    async def aiter_lines(self):
        self.started.set()
        if self.wait:
            await asyncio.Event().wait()
        for chunk in self.chunks:
            yield "data: " + (chunk if isinstance(chunk, str) else json.dumps(chunk))


def chunk(delta=None, finish=None):
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}


def success():
    return [chunk({"content": json.dumps(proposal())}), chunk(finish="stop"), "[DONE]"]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine,provider", [(k, v) for k, v in setup.PROVIDER.items() if k != "local"])
async def test_selected_direct_factory_for_every_engine(bot, monkeypatch, engine, provider):
    bot.engine = engine
    if engine == 'copilot':
        from dream.core import copilot_catalog
        bot.model = 'fixture-copilot'
        monkeypatch.setattr(copilot_catalog.catalog, 'card', lambda model: {
            'context_window': 16384, 'max_output': 8192})
    wire = Wire(success())
    seen = []
    def factory(selected, model, **kwargs):
        seen.append((selected.key, model, kwargs))
        return wire
    monkeypatch.setattr(setup, "make_transport", factory)
    await setup.draft_setup(bot, "Draft")
    assert seen[0][:2] == (provider, bot.model)
    assert seen[0][2]["session_id"].startswith("setup-")
    assert wire.payload["reasoning_effort"] == bot.effort
    assert "tools" not in wire.payload and "tool_choice" not in wire.payload
    assert wire.closed and wire.exited


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks,status", [
    (success(), 429), ([{"error": {"message": "failed"}}], 200),
    ([chunk({"tool_calls": [{"id": "x"}]})], 200),
    ([chunk({"content": "{}"}), chunk(finish="length"), "[DONE]"], 200),
    ([chunk({"content": "{}"}), "[DONE]"], 200),
    ([chunk({"content": "{}"}), chunk(finish="stop")], 200),
    ([chunk({"content": "x" * 48001})], 200),
    ([chunk({"reasoning_content": "x" * 2_000_001})], 200),
])
async def test_failure_paths_close_transport_without_retry(bot, monkeypatch, chunks, status):
    wire = Wire(chunks, status)
    monkeypatch.setattr(setup, "make_transport", lambda *args, **kwargs: wire)
    with pytest.raises((ValueError, RuntimeError)):
        await setup.draft_setup(bot, "Draft")
    assert wire.closed and wire.exited


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_and_deadline_close_owned_transport(bot, monkeypatch, cancel):
    wire = Wire(wait=True)
    monkeypatch.setattr(setup, "make_transport", lambda *args, **kwargs: wire)
    task = asyncio.create_task(setup.draft_setup(bot, "Draft", timeout=1 if cancel else 0.01))
    await wire.started.wait()
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task
    assert wire.closed and wire.exited


@pytest.mark.asyncio
async def test_actual_chat_transport_http_mock_no_tools_or_model_load(bot, monkeypatch):
    bot.engine, bot.model, bot.effort = "local", "already-served-model", None
    requests = []
    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [], "total_slots": 1})
        requests.append(json.loads(request.content))
        stream = "\n\n".join("data: " + (row if isinstance(row, str) else json.dumps(row)) for row in success())
        return httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})
    original = httpx.AsyncClient
    clients = []
    class Client(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, transport=httpx.MockTransport(respond))
            clients.append(self)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    result = await setup.draft_setup(bot, "Draft")
    assert result["instructions"] == proposal()["instructions"]
    assert len(requests) == 1 and requests[0]["model"] == bot.model
    assert "tools" not in requests[0]
    assert all(client.is_closed for client in clients)


@pytest.fixture
def local_wire(bot, monkeypatch):
    """Real backend/coordinator, exclusively mocked HTTP and per-test lease files."""
    from dataclasses import replace
    from types import SimpleNamespace
    from dream.core.backends import openai_compat
    from dream.tools.context import _BOUND
    from dream.core.inference_coordination import EndpointCoordinator
    bot.engine, bot.model, bot.effort = "local", "already-served-model", "high"
    selected = replace(setup.get_provider("machx"), base_url="http://127.0.0.1:19435/v1")
    monkeypatch.setattr(setup, "get_provider", lambda key: selected)
    state = SimpleNamespace(posts=[], clients=[], backends=[], waiting=asyncio.Event(), health=asyncio.Event(),
                            dispatched=asyncio.Event(), health_busy=True, block_post=False)
    async def respond(request):
        if request.method == "GET":
            assert request.url.path in {"/v1/models", "/props", "/health"}
            if request.url.path == "/health":
                state.health.set()
                return httpx.Response(200, json={"status": "ok", "inflight": int(state.health_busy), "queued": 0})
            return httpx.Response(200, json={"data": [], "total_slots": 1})
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        bound = _BOUND.get()
        assert bound.bot is True and bound.store is bound.working is bound.browser is None
        payload = json.loads(request.content)
        assert "tools" not in payload and payload["reasoning_effort"] == "high"
        state.posts.append(payload)
        state.dispatched.set()
        if state.block_post:
            await asyncio.Event().wait()
        stream = "\n\n".join("data: " + (row if isinstance(row, str) else json.dumps(row)) for row in success())
        return httpx.Response(200, text=stream)
    original = httpx.AsyncClient
    class Client(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, transport=httpx.MockTransport(respond))
            state.clients.append(self)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    parent = setup._LocalDraftTransport
    class Local(parent):
        def __init__(self, *args):
            super().__init__(*args)
            state.backends.append(self.backend)
            self.backend._background_emit = lambda event: state.waiting.set()
    monkeypatch.setattr(setup, "_LocalDraftTransport", Local)
    monkeypatch.setattr(openai_compat, "_LEASE_POLL_S", 0.01)
    def forbidden(*args, **kwargs):
        pytest.fail("Setup must not enter an agent turn or assemble global context")
    for name in ("ask", "_refresh_head", "_live_state_sync"):
        monkeypatch.setattr(openai_compat.OpenAICompatBackend, name, forbidden)
    state.coordinator = EndpointCoordinator("loopback:19435", model=bot.model)
    return state


@pytest.mark.asyncio
async def test_local_draft_waits_for_occupied_lane_then_runs(bot, local_wire):
    state = local_wire
    async with state.coordinator.request():
        task = asyncio.create_task(setup.draft_setup(bot, "Draft"))
        await asyncio.wait_for(state.waiting.wait(), 2)
        assert state.posts == [] and not task.done()
    result = await asyncio.wait_for(task, 2)
    assert result["instructions"] == proposal()["instructions"]
    assert len(state.posts) == 1
    assert state.coordinator.status()["state"] == "idle"
    assert all(client.is_closed for client in state.clients)


@pytest.mark.asyncio
async def test_local_cancel_waiting_sends_nothing_and_preserves_holder(bot, local_wire):
    state = local_wire
    async with state.coordinator.request():
        task = asyncio.create_task(setup.draft_setup(bot, "Draft"))
        await asyncio.wait_for(state.waiting.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.posts == []
        assert state.coordinator.status()["state"] == "running"
        assert all(client.is_closed for client in state.clients)
    assert state.coordinator.status()["state"] == "idle"


@pytest.mark.asyncio
async def test_local_uncertain_lane_needs_idle_health_before_dispatch(bot, local_wire):
    state = local_wire
    with pytest.raises(RuntimeError):
        async with state.coordinator.request():
            raise RuntimeError("Interrupted previous request")
    task = asyncio.create_task(setup.draft_setup(bot, "Draft"))
    await asyncio.wait_for(state.health.wait(), 2)
    assert state.posts == [] and state.coordinator.status()["state"] == "uncertain"
    state.health_busy = False
    await asyncio.wait_for(task, 2)
    assert len(state.posts) == 1 and state.coordinator.status()["state"] == "idle"
    assert all(client.is_closed for client in state.clients)


@pytest.mark.asyncio
async def test_local_cancel_after_dispatch_fences_later_draft(bot, local_wire):
    state = local_wire
    state.block_post = True
    task = asyncio.create_task(setup.draft_setup(bot, "Draft"))
    await asyncio.wait_for(state.dispatched.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.coordinator.status()["state"] == "uncertain"
    assert all(client.is_closed for client in state.clients)
    later = asyncio.create_task(setup.draft_setup(bot, "Try a different draft"))
    await asyncio.wait_for(state.health.wait(), 2)
    assert len(state.posts) == 1
    later.cancel()
    with pytest.raises(asyncio.CancelledError):
        await later
    assert state.coordinator.status()["state"] == "uncertain"
    assert all(client.is_closed for client in state.clients)
