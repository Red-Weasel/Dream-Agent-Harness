"""Sustained in-process operation and durable recovery, with temporary fake bots."""
import asyncio
import fcntl
import json
import os

import pytest

from dream.bots import host as host_module
from dream.bots import store as store_module
from dream.bots.host import BotHost
from dream.bots.server import BotsServer
from dream.core.backends.base import Event
from test_bots_host import FakeEngine, action, eventually, setup  # noqa: F401


def restarted(setup):
    return BotHost(setup.store, BotsServer(state_provider=lambda: {}),
                   engine_factory=setup.host._engine_factory, engines=setup.engines,
                   apps=lambda: {"servers": [], "plugins": [], "skills": 0})


async def test_held_messages_survive_retention_and_restart(setup, monkeypatch):
    monkeypatch.setattr(host_module, "LOG_LINES", 12)
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "active")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    accepted = [await setup.host.send(bot.id, f"waiting {i}") for i in range(3)]
    await setup.host.stop_turn(bot.id)
    for index in range(40):
        setup.host._log_new(bot.id, {"t": "line", "text": f"later activity {index}"})
    await setup.host.stop()
    recovered = restarted(setup)
    try:
        recovered.messages(bot.id)
        assert [r["id"] for r in recovered._held[bot.id]] == accepted
        assert len(recovered._log[bot.id]) <= 12
        assert len((bot.home() / ".state/events.jsonl").read_text().splitlines()) <= 12
        await recovered.act({"type": "queue-send", "p": {}, "sel": {"kind": "bot", "id": bot.id}})
        await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
        for count in range(1, 4):
            await eventually(lambda: len(setup.fleet[1].prompts) == count)
            setup.fleet[1].finish()
        await eventually(lambda: not recovered.procs[bot.id].turn_active)
        assert setup.fleet[1].prompts == [f"waiting {i}" for i in range(3)]
    finally:
        await recovered.stop()


async def test_stopping_does_not_bypass_queue_capacity(setup, monkeypatch):
    monkeypatch.setattr(host_module, "QUEUE_CAP", 3)
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "active")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    for index in range(3):
        await setup.host.send(bot.id, f"waiting {index}")
    await setup.host.stop_turn(bot.id)
    with pytest.raises(ValueError, match="queue is full"):
        await setup.host.send(bot.id, "overflow")
    assert len(setup.host._held[bot.id]) == 3
    assert setup.host.procs[bot.id].queue == []


async def test_failed_send_does_not_reappear_after_later_write(setup, monkeypatch):
    bot = setup.store.create("Scout", "", "claude")
    writer = host_module.atomic_write
    def fail(path, text):
        if path.name == "events.jsonl":
            raise OSError("fixture disk full")
        return writer(path, text)
    with monkeypatch.context() as patch:
        patch.setattr(host_module, "atomic_write", fail)
        with pytest.raises(OSError, match="disk full"):
            await setup.host.send(bot.id, "rejected")
    setup.host._log_new(bot.id, {"t": "line", "text": "storage recovered"})
    recovered = restarted(setup)
    try:
        assert "rejected" not in str(recovered.messages(bot.id))
        assert recovered._held[bot.id] == []
    finally:
        await recovered.stop()


async def test_failed_queue_cancel_preserves_recoverable_work(setup, monkeypatch):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "active")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    accepted = await setup.host.send(bot.id, "keep if cancel fails")
    await setup.host.stop_turn(bot.id)
    def fail(*args, **kwargs):
        raise OSError("fixture disk full")
    with monkeypatch.context() as patch:
        patch.setattr(host_module, "atomic_write", fail)
        with pytest.raises(OSError, match="disk full"):
            await action(setup, bot, "queue-cancel")
    assert [r["id"] for r in setup.host._held[bot.id]] == [accepted]
    setup.host._log_new(bot.id, {"t": "line", "text": "storage recovered"})
    recovered = restarted(setup)
    try:
        recovered.messages(bot.id)
        assert [r["id"] for r in recovered._held[bot.id]] == [accepted]
    finally:
        await recovered.stop()


async def test_six_bots_sustained_fifo_bursts_and_clean_shutdown(setup, monkeypatch):
    # A smaller retention window exercises many rollovers during 1,200 real host turns.
    monkeypatch.setattr(host_module, "LOG_LINES", 64)
    fleet = {}
    class Echo(FakeEngine):
        async def ask(self, prompt):
            self.prompts.append(prompt)
            await asyncio.sleep(0)
            yield Event("assistant_done", f"{self.kwargs['bot'].name}: {prompt}")
    def factory(**kwargs):
        engine = Echo(**kwargs)
        fleet[kwargs["bot"].name] = engine
        return engine
    setup.host._engine_factory = factory
    bots = [setup.store.create(f"Worker {i}", "", "claude") for i in range(6)]
    for batch in range(10):
        for bot in bots:
            for offset in range(20):
                await setup.host.send(bot.id, f"job {batch * 20 + offset}")
        async with asyncio.timeout(20):
            while any(p.queue or p.turn_active or p.state == "starting" for p in setup.host.procs.values()):
                await asyncio.sleep(.001)
    assert len(fleet) == 6
    for bot in bots:
        assert fleet[bot.name].prompts == [f"job {i}" for i in range(200)]
        rows = setup.host._log[bot.id]
        assert len(rows) <= 64
        saved = [json.loads(line) for line in (bot.home() / ".state/events.jsonl").read_text().splitlines()]
        assert saved == list(rows.values())
        replies = [row["text"] for row in saved if row.get("who") == "bot"]
        assert replies and all(reply.startswith(bot.name + ":") for reply in replies)
    await setup.host.stop()
    assert all(engine.closed for engine in fleet.values())
    assert all(not proc.alive and proc.turn is None and proc.instance is None for proc in setup.host.procs.values())
    assert setup.host._push_task is None or setup.host._push_task.done()


async def test_dispatch_write_failure_holds_accepted_work_and_closes_engine(setup, monkeypatch):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.ensure_running(bot.id)
    receipt = await setup.host.send(bot.id, "accepted before disk failure")
    def fail(*args, **kwargs):
        raise OSError("fixture disk unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(host_module, "atomic_write", fail)
        await eventually(lambda: not setup.host.procs[bot.id].alive)
    assert setup.fleet[0].closed and setup.fleet[0].prompts == []
    assert [r["id"] for r in setup.host._held[bot.id]] == [receipt]
    assert setup.host._log[bot.id][receipt]["queued"]
    assert setup.host.procs[bot.id].task.exception() is None


async def test_shutdown_cleans_tasks_even_when_pending_card_cannot_be_saved(setup, monkeypatch):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "active")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    question = asyncio.create_task(setup.host.request_question(bot.id, "Which?", ["one"]))
    await eventually(lambda: setup.host.procs[bot.id].questions)
    def fail(*args, **kwargs):
        raise OSError("fixture disk unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(host_module, "atomic_write", fail)
        try:
            await setup.host.stop()
        except OSError:
            pass  # Reporting storage failure is expected; leaving work alive is not.
    assert setup.fleet[0].closed
    assert not setup.host.procs[bot.id].alive
    assert question.done()
    assert await question == {"answer": ""}


async def test_damaged_transcript_refuses_overwrite_with_clear_error(setup):
    bot = setup.store.create("Scout", "", "claude")
    path = bot.home() / ".state/events.jsonl"
    damaged = '{"id":"e1","queued":true,"text":"unfinished'
    path.write_text(damaged)
    with pytest.raises(ValueError, match="history.*damaged"):
        await setup.host.send(bot.id, "new work")
    assert path.read_text() == damaged
    assert setup.fleet == []


async def test_retention_bounds_utf8_bytes_and_preserves_pending_decisions(setup, monkeypatch):
    monkeypatch.setattr(host_module, "LOG_BYTES", 4096)
    bot = setup.store.create("Scout", "", "claude")
    decision = setup.host._log_new(bot.id, {"t": "setup", "state": "pending", "title": "Review instructions"})
    for index in range(30):
        setup.host._log_new(bot.id, {"t": "line", "text": f"{index}:" + "文" * 300})
    path = bot.home() / ".state/events.jsonl"
    assert path.stat().st_size <= 4096
    assert decision["id"] in setup.host._log[bot.id]
    await setup.host.stop()
    recovered = restarted(setup)
    try:
        assert any(r.get("id") == decision["id"] and r.get("state") == "pending"
                   for r in recovered.messages(bot.id))
    finally:
        await recovered.stop()


async def test_storage_capacity_refusal_does_not_evict_pending_work(setup, monkeypatch):
    monkeypatch.setattr(host_module, "LOG_LINES", 2)
    bot = setup.store.create("Scout", "", "claude")
    decisions = [setup.host._log_new(bot.id, {"t": "setup", "state": "pending", "title": f"Review {i}"})
                 for i in range(2)]
    path = bot.home() / ".state/events.jsonl"
    before = path.read_bytes()
    with pytest.raises(ValueError, match="too many pending"):
        setup.host._log_new(bot.id, {"t": "line", "text": "cannot fit"})
    assert path.read_bytes() == before
    assert list(setup.host._log[bot.id]) == [r["id"] for r in decisions]


async def test_bot_file_lock_contention_times_out_without_writes(setup, monkeypatch):
    bot = setup.store.create("Scout", "initial", "claude")
    descriptor = os.open(bot.home() / ".state/lock", os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setattr(store_module, "LOCK_WAIT_S", 0)
    try:
        with pytest.raises(TimeoutError, match="locked"):
            setup.store.save(bot, "instructions", "new")
    finally:
        os.close(descriptor)
    assert (bot.home() / "BOT.md").read_text() == "initial"
    setup.store.save(bot, "instructions", "after release")
    assert setup.store.read(bot, "instructions") == "after release"


async def test_damaged_save_record_does_not_silently_disable_outside_change_guard(setup):
    bot = setup.store.create("Scout", "initial", "claude")
    record = bot.home() / ".state/saved.json"
    record.write_text("{broken")
    (bot.home() / "BOT.md").write_text("external instructions")
    with pytest.raises(ValueError, match="saved.json"):
        setup.store.save(bot, "instructions", "replacement")
    assert (bot.home() / "BOT.md").read_text() == "external instructions"
    assert record.read_text() == "{broken"


@pytest.mark.parametrize("inflight", [False, True])
async def test_restart_reports_unfinished_dispatch_without_replaying(setup, inflight):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.ensure_running(bot.id)
    receipt = await setup.host.send(bot.id, "might have external effects")
    if inflight:
        await eventually(lambda: setup.fleet[0].prompts)
        setup.host.on_event(bot.id, "text_delta", "partial reply")
    else:
        # Crash boundary: the durable dispatch record exists before ask can run.
        row = setup.host._log[bot.id][receipt]
        row.update(queued=False, delivered=True, delivery="started")
        setup.host._log_update(bot.id, row)
    recovered = restarted(setup)
    try:
        messages = recovered.messages(bot.id)
        notices = [r for r in messages if r.get("t") == "line" and "interrupted" in r.get("text", "").lower()]
        assert len(notices) == 1
        assert "may have" in notices[0]["text"] and "not replayed" in notices[0]["text"]
        assert recovered._held[bot.id] == []
        assert recovered.procs == {}
        assert len(recovered.messages(bot.id)) == len(messages)
    finally:
        await recovered.stop()


async def test_completed_turn_does_not_report_uncertain_recovery(setup):
    bot = setup.store.create("Scout", "", "claude")
    receipt = await setup.host.send(bot.id, "complete normally")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0].finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert setup.host._log[bot.id][receipt].get("delivery") == "completed"
    recovered = restarted(setup)
    try:
        assert not any("interrupted" in r.get("text", "").lower() for r in recovered.messages(bot.id))
    finally:
        await recovered.stop()


async def test_post_rename_error_reports_uncertainty_and_preserves_recovery(setup, monkeypatch):
    bot = setup.store.create("Scout", "", "claude")
    real = host_module.atomic_write
    def saved_then_failed(path, text):
        real(path, text)
        raise OSError("fixture directory sync failed after rename")
    with monkeypatch.context() as patch:
        patch.setattr(host_module, "atomic_write", saved_then_failed)
        with pytest.raises(OSError, match="uncertain"):
            await setup.host.send(bot.id, "uncertain save")
    assert not setup.host.procs[bot.id].queue
    assert [r["text"] for r in setup.host._held[bot.id]] == ["uncertain save"]
    recovered = restarted(setup)
    try:
        recovered.messages(bot.id)
        assert [r["text"] for r in recovered._held[bot.id]] == ["uncertain save"]
    finally:
        await recovered.stop()


@pytest.mark.parametrize('timestamp', [None, 'malformed'])
async def test_uncertain_recovery_with_missing_or_invalid_timestamp_stays_visible(setup, timestamp):
    bot = setup.store.create('Recovery fixture', '', 'claude')
    setup.host._load_log(bot.id)
    row = setup.host._log_new(bot.id, {'t': 'msg', 'text': 'Review this attempt', 'delivery': 'uncertain'})
    if timestamp is None:
        row.pop('ts', None)
    else:
        row['ts'] = timestamp
    setup.host._write_log(bot.id, row)
    recovered = restarted(setup)
    try:
        messages = recovered.messages(bot.id)
        notice = next(item for item in messages if item.get('id') == 'recovery:' + row['id'])
        assert notice['at'] == '' and 'not replayed' in notice['text']
        assert recovered._held[bot.id] == []
    finally:
        await recovered.stop()


@pytest.mark.parametrize('request_kind', ['question', 'permission'])
async def test_initial_request_save_failure_releases_future_and_mapper_state(setup, monkeypatch, request_kind):
    bot = setup.store.create('Request fixture', '', 'claude')
    await setup.host.ensure_running(bot.id)
    def fail_write(*args, **kwargs):
        raise OSError('fixture disk full')
    monkeypatch.setattr(host_module, 'atomic_write', fail_write)
    for _ in range(200):
        with pytest.raises(OSError):
            if request_kind == 'question':
                await setup.host.request_question(bot.id, 'Continue?', ['Yes', 'No'])
            else:
                await setup.host.request_permission(bot.id, 'computer_action', {'actions': []})
    proc = setup.host.procs[bot.id]
    assert not proc.questions and not proc.approvals
    assert not setup.host._mapper(bot.id).approvals
    await setup.host.stop()
    assert not proc.questions and not proc.approvals and proc.instance is None
