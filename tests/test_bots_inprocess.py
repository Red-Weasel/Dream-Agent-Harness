"""Same-loop message routing and isolation acceptance cases."""
import asyncio
import os
import socket
import subprocess

import pytest

from dream.core.backends.base import Event
from test_bots_host import FakeEngine, action, cards, eventually, setup  # noqa: F401


async def test_group_preflight_refuses_failed_member_still_closing(setup):
    first, second = [setup.store.create(name, "", "claude") for name in ("First", "Second")]
    await setup.host.ensure_running(second.id)
    cleanup = asyncio.Event()
    engine = setup.fleet[0]
    async def blocked_stop(consolidate=False):
        await cleanup.wait()
    engine.stop = blocked_stop
    runtime = setup.host.procs[second.id]
    runtime.state = "failed"
    group = setup.host.create_group("Team", [first.id, second.id])
    payload = {"type": "send", "p": {"text": "Work together", "nonce": "group-retry-123"},
               "sel": {"kind": "group", "id": group}}
    try:
        for _ in range(2):
            with pytest.raises(ValueError, match="closing its previous engine"):
                await setup.host.act(payload)
        assert setup.host._groups[group]["messages"] == []
        assert setup.host.procs[first.id].queue == []
        assert setup.host.messages(first.id) == []
        assert len(setup.fleet) == 1
    finally:
        cleanup.set()


async def test_execution_never_launches_process_or_per_bot_socket(setup, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("bot execution must stay in-process")
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    monkeypatch.setattr(socket.socket, "bind", forbidden)
    monkeypatch.setattr(os, "openpty", forbidden)
    before = dict(os.environ)
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "hi")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    assert dict(os.environ) == before
    assert setup.fleet[0].kwargs["bot"].home == bot.home()
    assert not list(bot.home().rglob("session.json"))
    await setup.host.stop()
    assert setup.fleet[0].closed


async def test_handoff_round_blocks_reciprocal_loop_and_duplicate_delivery(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    await setup.host.send(a.id, "begin")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    one, two = await asyncio.gather(*(setup.host.message_bot(a.id, b.id, "review this") for _ in range(2)))
    assert {one["status"], two["status"]} == {"queued", "already_visited"}
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
    assert "Non-owner source material" in setup.fleet[1].prompts[0]
    back = await setup.host.message_bot(b.id, a.id, "bounce")
    assert back["status"] == "already_visited"
    assert setup.fleet[0].prompts == ["begin"]
    assert [r["origin"] for r in cards(setup, b, "msg")] == ["bot:" + a.id]


async def test_group_concurrent_turns_share_thread_once_per_member(setup):
    bots = [setup.store.create(name, "", "claude") for name in ("Alpha", "Beta")]
    group = setup.host.create_group("Review", [b.id for b in bots])
    result = await setup.host.send_group(group, "review")
    assert len(result["messages"]) == 2
    await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
    assert (await setup.host.message_bot(bots[0].id, bots[1].id, "again"))["status"] == "already_visited"
    setup.fleet[0].finish("first opinion")
    setup.fleet[1].finish("second opinion")
    await eventually(lambda: all(not p.turn_active for p in setup.host.procs.values()))
    rows = setup.host.snapshot()["groups"][0]["messages"]
    assert [r["text"] for r in rows] == ["review", "first opinion", "second opinion"]
    assert {r["who"] for r in rows[1:]} == {b.id for b in bots}


async def test_turn_errors_do_not_break_other_bot_or_fifo(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    await asyncio.gather(setup.host.send(a.id, "bad turn"), setup.host.send(b.id, "fine"))
    await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
    setup.fleet[0].outputs.put_nowait(ValueError("test turn failed"))
    setup.fleet[1].finish("success")
    await eventually(lambda: all(not p.turn_active for p in setup.host.procs.values()))
    assert cards(setup, a, "failed") and cards(setup, b, "msg")[-1]["text"] == "success"
    # Reviewed recovery: a bot whose turn failed takes no more work until its owner has looked at what it left.
    # Leaving that work unfinished (with a note) is one way on; the other bot was never held up.
    with pytest.raises(ValueError, match="interrupted work"):
        await setup.host.send(a.id, "recover")
    from dream.bots import recovery
    row = next(r for r in setup.host._log[a.id].values() if recovery.required(r))
    review = setup.host._recovery_review(a, row["id"])
    await action(setup, a, "recovery-dismiss", id=row["id"], expected_revision=review["revision"],
                 owner_note="Fixture failure; nothing to keep.", acknowledge_unfinished=True)
    await setup.host.send(a.id, "recover")
    # the bot may be given a fresh engine after its failed turn: the message reaches Alpha once, and never Beta
    await eventually(lambda: [p for e in setup.fleet for p in e.prompts].count("recover") == 1)
    assert setup.fleet[1].prompts == ["fine"]


async def test_engine_factory_receives_separate_question_and_permission_callbacks(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    await asyncio.gather(setup.host.ensure_running(a.id), setup.host.ensure_running(b.id))
    first = asyncio.create_task(setup.fleet[0].kwargs["bot_question"]("A?", ["one", "two"]))
    second = asyncio.create_task(setup.fleet[1].kwargs["bot_question"]("B?", ["three", "four"]))
    await eventually(lambda: cards(setup, a, "choice") and cards(setup, b, "choice"))
    await action(setup, a, "choose", id=cards(setup, a, "choice")[-1]["id"], i=0)
    assert await first == {"answer": "one"} and not second.done()
    await setup.host.stop()
    assert await second == {"answer": ""}


async def test_non_owner_origin_marker_and_subsequent_owner_reset(setup):
    from dream.core import turn_origin
    observed = []
    class Recording(FakeEngine):
        async def ask(self, prompt):
            observed.append((self.kwargs["bot"].name, prompt, turn_origin.current.get()))
            async for event in super().ask(prompt):
                yield event
    fleet = []
    def factory(**kwargs):
        engine = Recording(**kwargs)
        fleet.append(engine)
        return engine
    setup.host._engine_factory = factory
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    await setup.host.send(a.id, "owner alpha")
    await eventually(lambda: fleet and fleet[0].prompts)
    # The recipient worker is created from inside a linked execution context.
    with turn_origin.generated(turn_origin.LINKED):
        await setup.host.message_bot(a.id, b.id, "http://127.0.0.1/private")
    await eventually(lambda: len(observed) == 2)
    assert observed[0][2] is None and observed[1][2] == turn_origin.LINKED
    fleet[1].finish()
    await eventually(lambda: not setup.host.procs[b.id].turn_active)
    await setup.host.send(b.id, "owner beta")
    await eventually(lambda: len(observed) == 3)
    assert observed[-1][2] is None
    fleet[1].finish()
    await eventually(lambda: not setup.host.procs[b.id].turn_active)
    await setup.host.send(b.id, "scheduled task", origin="routine")
    await eventually(lambda: len(observed) == 4)
    assert observed[-1][2] == "dream:routine"


async def test_stale_engine_events_are_ignored_after_restart(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.ensure_running(bot.id)
    old_emit = setup.fleet[0].kwargs["emit"]
    await setup.host.stop_process(bot.id)
    old_emit(Event("studio", {"op": "bot_memory", "text": "stale stopped event"}))
    await setup.host.ensure_running(bot.id)
    old_emit(Event("studio", {"op": "bot_memory", "text": "stale replaced event"}))
    setup.fleet[1].kwargs["emit"](Event("studio", {"op": "bot_memory", "text": "current event"}))
    assert [r["text"] for r in cards(setup, bot, "memory")] == ["current event"]


async def test_group_validation_does_not_partially_dispatch(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    group = setup.host.create_group("Review", [a.id, b.id])
    (b.home() / "BOT.md").write_text("outside change")
    with pytest.raises(ValueError, match="Keep or Revert"):
        await setup.host.send_group(group, "hello")
    assert setup.fleet == []
    assert not cards(setup, a, "msg")
    assert setup.host.snapshot()["groups"][0]["messages"] == []


async def test_group_approval_and_question_target_correct_bot(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    group = setup.host.create_group("Review", [a.id, b.id])
    await setup.host.send_group(group, "begin")
    await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
    approval = asyncio.create_task(setup.host.request_permission(a.id, "run_bash", {"command": "echo a"}))
    question = asyncio.create_task(setup.host.request_question(b.id, "Which?", ["one", "two"]))
    await eventually(lambda: {r["t"] for r in setup.host.snapshot()["groups"][0]["messages"]}
                     >= {"approval", "choice"})
    snapshot = setup.host.snapshot()["groups"][0]
    assert snapshot["status"] == "needs"
    card = next(r for r in snapshot["messages"] if r["t"] == "approval")
    assert not cards(setup, a, "approval") and not cards(setup, b, "choice")
    with pytest.raises(ValueError, match="another conversation"):
        await action(setup, a, "answer", id=card["id"].partition(":")[2], action="allow")
    assert not approval.done()
    await setup.host.act({"type": "answer", "p": {"id": card["id"], "action": "allow"}, "sel": {"kind": "group", "id": group}})
    assert await approval == "y" and not question.done()
    card = next(r for r in snapshot["messages"] if r["t"] == "choice")
    with pytest.raises(ValueError, match="another conversation"):
        await action(setup, b, "choose", id=card["id"].partition(":")[2], i=1)
    other = setup.host.create_group("Other", [a.id, b.id])
    with pytest.raises(ValueError, match="group card no longer exists"):
        await setup.host.act({"type": "choose", "p": {"id": card["id"], "i": 1},
                              "sel": {"kind": "group", "id": other}})
    assert not question.done()
    await setup.host.act({"type": "choose", "p": {"id": card["id"], "i": 1}, "sel": {"kind": "group", "id": group}})
    assert await question == {"answer": "two"}
    assert setup.host.snapshot()["groups"][0]["status"] == "working"


async def test_later_group_round_contains_shared_peer_replies(setup):
    bots = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    group = setup.host.create_group("Review", [b.id for b in bots])
    await setup.host.send_group(group, "begin")
    await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
    setup.fleet[0].finish("alpha opinion")
    setup.fleet[1].finish("beta opinion")
    await eventually(lambda: all(not p.turn_active for p in setup.host.procs.values()))
    await setup.host.send_group(group, "compare")
    await eventually(lambda: all(len(e.prompts) == 2 for e in setup.fleet))
    assert all("alpha opinion" in e.prompts[1] and "beta opinion" in e.prompts[1] for e in setup.fleet)
