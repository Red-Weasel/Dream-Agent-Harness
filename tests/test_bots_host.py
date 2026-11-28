"""Host lifecycle and concurrent turns, without a bot process or network transport."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.bots.engines import Engines
from dream.bots.host import BotHost
from dream.bots.server import BotsServer
from dream.bots.store import BotStore
from dream.core.backends.base import Event


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


class FakeEngine:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.prompts = []
        self.outputs = asyncio.Queue()
        self.started = False
        self.closed = False
        self.cancelled = 0

    async def start(self):
        self.started = True

    async def ask(self, prompt):
        self.prompts.append(prompt)
        try:
            while True:
                item = await self.outputs.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        except asyncio.CancelledError:
            self.cancelled += 1
            raise

    async def stop(self, consolidate=False):
        assert consolidate is False
        self.closed = True

    def finish(self, text="Done"):
        self.outputs.put_nowait(Event("assistant_done", text))
        self.outputs.put_nowait(None)


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_BOTS_ROOT", str(tmp_path / "bots"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    store = BotStore(tmp_path / "bots")
    engines = Engines(sign_in=lambda key: {"signed": True, "account": "Test"},
                      serving=lambda: True, loaded=lambda: True, served=lambda: "fixture")
    await engines.refresh()
    fleet = []
    def factory(**kwargs):
        engine = FakeEngine(**kwargs)
        fleet.append(engine)
        return engine
    server = BotsServer(state_provider=lambda: {})
    host = BotHost(store, server, engine_factory=factory, engines=engines,
                   apps=lambda: {"servers": [], "plugins": [], "skills": 0})
    server.on_act, server.state_provider, server.brief_provider = host.act, host.snapshot, host.brief
    result = SimpleNamespace(store=store, host=host, engines=engines, fleet=fleet, server=server)
    try:
        yield result
    finally:
        await host.stop()


async def action(setup, bot, kind, **payload):
    return await setup.host.act({"type": kind, "p": payload,
                                 "sel": {"kind": "bot", "id": bot.id} if bot else None})


async def test_editing_dormant_bot_does_not_leave_it_stopping(setup):
    first, second = [setup.store.create(name, "", "claude") for name in ("Scout", "Writer")]
    await action(setup, first, "skill-new", name="Research", text="Read the sources")
    assert setup.host.procs[first.id].state == "stopped"
    group = setup.host.create_group("Team", [first.id, second.id])
    result = await setup.host.send_group(group, "Discuss this")
    assert len(result["messages"]) == 2
    await eventually(lambda: len(setup.fleet) == 2 and all(engine.prompts for engine in setup.fleet))


def cards(setup, bot, kind):
    return [r for r in setup.host.messages(bot.id) if r["t"] == kind]


async def test_fifo_waits_for_actual_turn_end(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "first")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    engine = setup.fleet[0]
    await setup.host.send(bot.id, "second")
    assert engine.prompts == ["first"]
    assert cards(setup, bot, "msg")[-1]["queued"]
    engine.finish("answer one")
    await eventually(lambda: engine.prompts == ["first", "second"])
    engine.finish("answer two")
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert [r["text"] for r in cards(setup, bot, "msg")] == ["first", "second", "answer one", "answer two"]
    brief = setup.host.brief()
    assert {k: brief[k] for k in ("needs", "bots", "running")} == {"needs": 0, "bots": 1, "running": 1}
    assert len(brief["notifications"]) == 2
    assert all(n["kind"] == "finished" for n in brief["notifications"])


async def test_two_bots_run_concurrently_without_shared_events(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    await asyncio.gather(setup.host.send(a.id, "one"), setup.host.send(b.id, "two"))
    await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
    engines = {e.kwargs["bot"].name: e for e in setup.fleet}
    engines["Alpha"].finish("answer alpha")
    engines["Beta"].finish("answer beta")
    await eventually(lambda: all(not p.turn_active for p in setup.host.procs.values()))
    assert "answer beta" not in str(setup.host.messages(a.id))
    assert "answer alpha" not in str(setup.host.messages(b.id))
    assert engines["Alpha"].kwargs["workspace"] != engines["Beta"].kwargs["workspace"]
    await setup.host.stop()
    assert all(e.closed for e in setup.fleet)


async def test_notifications_respect_toggle_without_replaying_muted_activity(setup):
    bot = setup.store.create("Scout", "", "claude")
    setup.host._log_new(bot.id, {"t": "choice", "q": "Which source?", "options": [], "picked": None})
    assert [n["kind"] for n in setup.host.brief()["notifications"]] == ["needs"]
    await action(setup, bot, "notify")
    assert setup.host.brief()["notifications"] == []
    setup.host.on_event(bot.id, "error", "fixture failure")
    await action(setup, bot, "notify")
    assert setup.host.brief()["notifications"] == []
    setup.host.on_event(bot.id, "error", "new fixture failure")
    notices = setup.host.brief()["notifications"]
    assert len(notices) == 1 and notices[0]["kind"] == "needs"
    assert "fixture failure" not in str(notices)


async def test_stop_cancels_turn_and_holds_queue_until_owner_sends(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "one")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    await setup.host.send(bot.id, "two")
    await action(setup, bot, "stop")
    assert setup.fleet[0].cancelled == 1
    assert setup.host.procs[bot.id].queue == []
    assert setup.fleet[0].prompts == ["one"]
    await action(setup, bot, "queue-send")
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts == ["two"])
    assert setup.fleet[0].closed and setup.fleet[0].prompts == ["one"]
    assert setup.fleet[1].kwargs['bot_history'] == []  # Cancelled partial context is not inherited.


async def test_cancel_queue_and_edit_last(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "active")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    await setup.host.send(bot.id, "later")
    await setup.host.send(bot.id, "typo")
    await action(setup, bot, "queue-edit")
    assert [r["text"] for r in cards(setup, bot, "msg")] == ["active", "later"]
    await action(setup, bot, "queue-cancel")
    assert [r["text"] for r in cards(setup, bot, "msg")] == ["active"]


async def test_failed_start_closes_engine_and_can_retry(setup):
    bot = setup.store.create("Scout", "", "claude")
    class Fails(FakeEngine):
        async def start(self):
            raise ValueError("fixture startup failed")
    bad = Fails()
    setup.host._engine_factory = lambda **kwargs: bad
    await setup.host.send(bot.id, "first")
    await eventually(lambda: bad.closed)
    assert setup.host.procs[bot.id].state == "failed"
    setup.host._engine_factory = lambda **kwargs: FakeEngine(**kwargs)
    await setup.host.send(bot.id, "retry")
    await eventually(lambda: setup.host.procs[bot.id].instance and setup.host.procs[bot.id].instance.prompts)
    assert setup.host.procs[bot.id].instance.prompts == ["retry"]
    assert cards(setup, bot, "failed")


async def test_stop_during_start_cleans_up(setup):
    bot = setup.store.create("Scout", "", "claude")
    entered = asyncio.Event()
    class Slow(FakeEngine):
        async def start(self):
            entered.set()
            await asyncio.Event().wait()
    engine = Slow()
    setup.host._engine_factory = lambda **kwargs: engine
    await setup.host.send(bot.id, "start")
    await entered.wait()
    await setup.host.stop_process(bot.id)
    assert engine.closed and not setup.host.procs[bot.id].alive
    assert setup.host.procs[bot.id].state == "stopped"


async def test_idle_shutdown_and_running_cap(setup, monkeypatch):
    from dream.bots import host as module
    monkeypatch.setattr(module, "RUNNING_CAP", 2)
    bots = [setup.store.create(n, "", "local") for n in ("One", "Two", "Three")]
    await setup.host.ensure_running(bots[0].id)
    await setup.host.ensure_running(bots[1].id)
    with pytest.raises(ValueError, match="already running"):
        await setup.host.ensure_running(bots[2].id)
    monkeypatch.setattr(module, "IDLE_STOP_S", -1)
    await setup.host.idle_sweep()
    assert all(not p.alive for p in setup.host.procs.values())
    assert all(e.closed for e in setup.fleet)


async def test_send_after_shutdown_refused(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.stop()
    with pytest.raises(ValueError, match="shutting down"):
        await setup.host.send(bot.id, "late")


@pytest.mark.parametrize('engine', ['claude', 'codex', 'gemini', 'grok'])
async def test_cloud_bots_do_not_consume_local_engine_capacity(setup, monkeypatch, engine):
    from dream.bots import host as module
    monkeypatch.setattr(module, 'RUNNING_CAP', 2)
    bots = [setup.store.create(f'Cloud {i}', '', engine) for i in range(3)]
    for bot in bots:
        await setup.host.ensure_running(bot.id)
    assert all(setup.host.procs[bot.id].alive for bot in bots)
    local = setup.store.create('Local', '', 'local')
    await setup.host.ensure_running(local.id)
    assert setup.host.procs[local.id].alive


async def test_cloud_group_ignores_local_capacity_but_mixed_group_preserves_it(setup, monkeypatch):
    from dream.bots import host as module
    monkeypatch.setattr(module, 'RUNNING_CAP', 2)
    local = [setup.store.create(f'Local {i}', '', 'local') for i in range(3)]
    for bot in local[:2]:
        await setup.host.ensure_running(bot.id)
    cloud = [setup.store.create(f'Cloud {i}', '', 'claude') for i in range(3)]
    await setup.host.ensure_running(cloud[0].id)
    group = setup.host.create_group('Cloud team', [bot.id for bot in cloud])
    result = await setup.host.send_group(group, 'Research independently')
    assert len(result['messages']) == 3
    mixed = setup.host.create_group('Mixed team', [cloud[0].id, local[2].id])
    with pytest.raises(ValueError, match='capacity'):
        await setup.host.send_group(mixed, 'Needs an unavailable local slot')
