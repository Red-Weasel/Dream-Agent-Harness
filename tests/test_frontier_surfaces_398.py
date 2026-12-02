"""Cross-surface frontier regressions; credentials and vendor replies are synthetic.

Real Engine/backend/transport construction is exercised. No model, network, UI,
computer, shell executor, or ambient MCP process is started.
"""
import asyncio
from dataclasses import asdict
import io
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.bots.engines import Engines
from dream.bots.host import BotHost
from dream.bots.process import BotRuntime
from dream.bots.server import BotsServer
from dream.bots.store import BotStore
from dream.core import profiles, settings, subagents
from dream.core.backends import direct
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports import base
from dream.core.engine import Engine
from dream.core.execution import SandboxCapability
from dream.core.providers import get_provider
from dream.mission_worker import Control, MissionEngine, Protocol
from test_parallel_subagents import _backend_for, _round, _task, _tool_msgs
from test_schema_deferral import _FakeClient, _text_round


FRONTIERS = [
    ("anthropic", "claude-opus-4-8"),
    ("codex", "gpt-6.1-sol"),
    ("grok", "grok-4.7"),
    ("gemini", "gemini-3.1-pro-high"),
]
FIXTURES = Path(__file__).parent / "transport_fixtures"


class Credentials:
    async def current(self):
        return SimpleNamespace(access="fixture-token", refresh=None, account=None, project=None)

    async def bearer(self):
        return "fixture-token"


@pytest.fixture
def isolated_frontiers(monkeypatch):
    for env, _ in profiles.PROFILE_ENVS.values():
        monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("DREAM_LLM_READ_TIMEOUT_S", raising=False)
    monkeypatch.setattr(profiles, "read_settings", lambda: {})
    monkeypatch.setattr(direct, "credentials_for", lambda _: Credentials())
    monkeypatch.setattr(subagents, "local_subagents", lambda: {})
    monkeypatch.setattr(Engine, "_system_prompt", lambda self: "Synthetic surface fixture")


async def _surface_backend(surface, provider, model, tmp_path, monkeypatch):
    if surface == "chat":
        engine = Engine(provider=provider, model=model, shared_signin=True, workspace=tmp_path)
        engine._built_tools = {"tools": []}
        backend = await engine._create_backend()
        await backend.connect()
        return engine, backend

    if surface.startswith("bot-"):
        # Exercise the actual host's per-conversation construction, including
        # group and scheduled entries, without ordinary startup's browser/MCP.
        async def start_without_ambient_services(self):
            self._built_tools = {"tools": []}
            self.backend = await self._create_backend()
            await self.backend.connect()

        monkeypatch.setattr(Engine, "start", start_without_ambient_services)
        store = BotStore(tmp_path / "bots")
        engine_key = "claude" if provider == "anthropic" else provider
        record = store.create("Fixture", "", engine_key)
        defaults = {engine_key: {"model": model}}
        readiness = Engines(sign_in=lambda _: {"signed": True, "account": "fixture", "reason": ""},
                            serving=lambda: False, loaded=lambda: False, served=lambda: None)
        host = BotHost(store, BotsServer(state_provider=lambda: {}), engines=readiness,
                       engine_defaults=lambda: defaults,
                       apps=lambda: {"servers": [], "plugins": [], "skills": 0})
        proc = BotRuntime(record.id, engine_key)
        entry = {"conversation": "dm:" + record.id}
        if surface == "bot-group":
            entry.update(group="fixture-group", conversation="group:fixture-group:" + record.id,
                         group_context={"id": "fixture-group", "instructions": "Shared fixture"})
        elif surface == "bot-routine":
            entry.update(routine="fixture-routine", origin="routine")
        await host._build_engine(proc, entry)
        assert proc.state == "ready"
        if surface == "bot-group":
            assert proc.instance.bot.group_context == entry["group_context"]
        return proc.instance, proc.instance.backend

    profile = profiles.resolve_profile(get_provider(provider), "balanced", model=model)
    manifest = {
        "execution_workspace": str(tmp_path), "state_dir": str(tmp_path / "mission-state"),
        "options": {"provider": provider, "model": model, "profile": "balanced",
                    "runtime_profile": asdict(profile)},
        "plan": {"tasks": [{"allowed_paths": ["output.txt"]}]},
    }

    async def available(scope):
        return SandboxCapability(True, "synthetic; no shell calls permitted", scope, "/usr/bin/bwrap")

    engine = MissionEngine(manifest, Control(Protocol("fixture", io.StringIO())), probe=available)
    await engine.start()
    if surface == "lucid-reviewer":
        backend = engine.reviewer(None, [], "Review fixture", tmp_path)
        await backend.connect()
        return engine, backend
    return engine, engine.backend


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize("provider,model", [frontier for frontier in FRONTIERS if frontier[0] != "gemini"])
@pytest.mark.parametrize("surface", ["chat", "bot-dm", "bot-group", "bot-routine", "lucid-worker", "lucid-reviewer"])
async def test_surface_reaches_subscription_wire_without_generation_cutoff(
    isolated_frontiers, monkeypatch, tmp_path, provider, model, surface,
):
    requests = []

    def receive(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer fixture-token"
        if provider == "gemini":
            return httpx.Response(200, text='data: {"response":{"candidates":[{"content":{"parts":[{"text":"ready"}]},"finishReason":"STOP"}]}}\n\n')
        fixture = {"anthropic": "anthropic_text.sse", "codex": "codex_text.sse",
                   "grok": "responses_text.sse"}[provider]
        return httpx.Response(200, text=(FIXTURES / fixture).read_text())

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(receive))
    engine, backend = await _surface_backend(surface, provider, model, tmp_path, monkeypatch)
    try:
        assert isinstance(backend, OpenAICompatBackend)
        assert engine.provider.kind == "openai"
        assert backend.profile.idle_timeout_s is None
        assert backend.profile.subagent_timeout_s is None
        assert backend.concurrent_tasks()
        response = await backend._transport.post({"model": backend.model,
            "messages": [{"role": "user", "content": "Are you ready?"}], "max_tokens": 32})
        assert response.status_code == 200, response.text
        assert len(requests) == 1
        assert requests[0].extensions["timeout"] == {
            "connect": 15, "pool": 15, "read": None, "write": None,
        }
    finally:
        await backend.disconnect()
        if isinstance(engine, MissionEngine):
            await engine.stop()


@pytest.mark.parametrize("provider,model", FRONTIERS)
async def test_stop_joins_five_frontier_workers_and_never_runs_next_tool(monkeypatch, provider, model):
    backend = _backend_for(provider)
    entered, release = asyncio.Event(), asyncio.Event()
    started, finished, late_tools = [], [], []

    async def worker(_sub, prompt):
        started.append(prompt)
        if len(started) == 5:
            entered.set()
        try:
            await release.wait()
            late_tools.append("worker-effect")
            return "unexpected", False
        finally:
            finished.append(prompt)

    original_exec = backend._exec_tool

    async def forbidden_tool(name, args, *rest, **kwargs):
        if name == "task":
            return await original_exec(name, args, *rest, **kwargs)
        late_tools.append("following-tool")
        return "unexpected", False

    monkeypatch.setattr(backend, "_run_subagent", worker)
    monkeypatch.setattr(backend, "_exec_tool", forbidden_tool)
    backend._client = _FakeClient([_round([
        *[_task(f"worker-{i}", str(i)) for i in range(5)],
        ("after-workers", "read_file", {"path": "must-not-run"}),
    ]), _text_round("unexpected")])

    async def consume():
        return [event async for event in backend.ask("Launch five researchers")]

    turn = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await backend.interrupt()
        # Chat/Bots own and cancel their consuming turn as well as interrupting
        # the transport; a synthetic worker has no provider stream to cancel.
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 3)
        release.set()
        await asyncio.sleep(0)
        assert sorted(finished) == sorted(started) and len(finished) == 5
        assert late_tools == []
        assert {m["tool_call_id"] for m in _tool_msgs(backend)} == {
            *[f"worker-{i}" for i in range(5)], "after-workers",
        }
    finally:
        await backend.interrupt()
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)


@pytest.mark.parametrize("provider", ["anthropic", "codex", "grok", "gemini", "machx"])
@pytest.mark.parametrize("limit", [1, 2])
async def test_five_requested_workers_obey_owner_cap_and_release_all_lanes(monkeypatch, provider, limit):
    backend = _backend_for(provider)
    monkeypatch.setattr(settings, "max_agents", lambda: limit)
    backend.apply_worker_cap()
    # A local fixture advertises four engine slots. Owner caps still win; a
    # local single-slot preservation case is covered in frontier_execution_398.
    if provider == "machx":
        backend._server_props = {"total_slots": 4}
        backend._server_props_model = backend.model
    release, filled = asyncio.Event(), asyncio.Event()
    active, peak = 0, 0
    completed = []

    async def worker(_sub, prompt):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == limit:
            filled.set()
        try:
            await release.wait()
            completed.append(prompt)
            return prompt, False
        finally:
            active -= 1

    monkeypatch.setattr(backend, "_run_subagent", worker)
    backend._client = _FakeClient([_round([_task(str(i), str(i)) for i in range(5)]), _text_round("done")])

    async def consume():
        return [event async for event in backend.ask("Launch five researchers")]

    turn = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(filled.wait(), 3)
        assert active == limit
        assert completed == []
        release.set()
        await asyncio.wait_for(turn, 3)
        assert peak == limit
        assert sorted(completed) == [str(i) for i in range(5)]
        assert [row["tool_call_id"] for row in _tool_msgs(backend)] == [str(i) for i in range(5)]
        assert backend.lanes_status()["busy"] == backend.lanes_status()["queued"] == 0
    finally:
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
