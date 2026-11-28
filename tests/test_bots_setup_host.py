"""Owner-reviewed setup, without model/network calls or early writes."""
import asyncio

import pytest

from dream.bots.host import BotHost
from dream.bots.routines import Routines
from test_bots_host import action, eventually, setup

PROPOSAL = {"instructions": "Drafted identity", "routines": [
    {"name": "Review", "instruction": "Read reports", "every": "day", "at": "09:00", "tz": "UTC", "on": False, "by": "bot"}],
    "skills": [{"name": "Research", "text": "Read primary sources", "on": False}]}


async def drafted(setup, bot, **payload):
    result = await action(setup, bot, "setup-draft", request="Help me research", **payload)
    await eventually(lambda: setup.host._setup_jobs[result["job_id"]]["status"] != "working")
    return await action(setup, None, "setup-status", job_id=result["job_id"])


@pytest.fixture
def draft_service(setup):
    async def fake(bot, request, **kwargs):
        assert bot.model
        return PROPOSAL
    setup.host._setup_drafter = fake


async def test_setup_draft_has_no_early_writes_and_approved_items_start_paused(setup, draft_service):
    bot = setup.store.create("Scout", "Original", "claude")
    assert (await drafted(setup, bot))["status"] == "done"
    assert setup.store.read(bot, "instructions") == "Original"
    rows = [r for r in setup.host.messages(bot.id) if r["t"] == "setup"]
    assert {r["kind"] for r in rows} == {"instructions", "routine", "skill"}
    for row in rows:
        await action(setup, bot, "answer", id=row["id"], action="apply")
    assert setup.store.read(bot, "instructions") == "Drafted identity"
    assert Routines(bot.home()).list()[0].on is False
    assert setup.host._skills(bot)[0]["on"] is False
    assert not setup.fleet


async def test_setup_instruction_apply_refuses_stale_owner_edit(setup, draft_service):
    bot = setup.store.create("Scout", "Original", "claude")
    await drafted(setup, bot)
    row = next(r for r in setup.host.messages(bot.id) if r["t"] == "setup" and r["kind"] == "instructions")
    setup.store.save(bot, "instructions", "New owner instruction")
    with pytest.raises(ValueError, match="changed"):
        await action(setup, bot, "answer", id=row["id"], action="apply")
    assert setup.store.read(bot, "instructions") == "New owner instruction"


async def test_setup_preview_does_not_create_a_bot(setup, draft_service):
    result = await drafted(setup, None, engine="claude", name="New Scout")
    assert not setup.store.list()
    created = await action(setup, None, "create", engine="claude", name="New Scout", instructions="Owner edited", setup_job=result["job_id"])
    bot = setup.store.get(created["bot_id"])
    assert setup.store.read(bot, "instructions") == "Owner edited"
    assert {r["kind"] for r in setup.host.messages(bot.id) if r["t"] == "setup"} == {"routine", "skill"}
    assert not Routines(bot.home()).list()


async def test_stop_cancels_drafting_without_resurrecting_files(setup):
    bot = setup.store.create("Scout", "Original", "claude")
    entered, closed = asyncio.Event(), asyncio.Event()
    async def fake(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    setup.host._setup_drafter = fake
    result = await action(setup, bot, "setup-draft", request="Draft")
    await entered.wait()
    await action(setup, bot, "stop")
    assert closed.is_set()
    assert (await action(setup, None, "setup-status", job_id=result["job_id"]))["status"] == "failed"
    assert not any(r["t"] == "setup" for r in setup.host.messages(bot.id))


async def test_setup_review_survives_host_restart(setup, draft_service):
    bot = setup.store.create("Scout", "Original", "claude")
    await drafted(setup, bot)
    await setup.host.stop()
    other = BotHost(setup.store, setup.server, engines=setup.engines, apps=lambda: {})
    try:
        rows = [r for r in other.messages(bot.id) if r["t"] == "setup"]
        assert len(rows) == 3 and all(r["state"] == "pending" for r in rows)
        row = next(r for r in rows if r["kind"] == "instructions")
        await other.act({"type": "answer", "p": {"id": row["id"], "action": "apply"}, "sel": {"kind": "bot", "id": bot.id}})
        assert setup.store.read(bot, "instructions") == "Drafted identity"
    finally:
        await other.stop()


async def test_group_edit_validates_before_replacing_members(setup):
    bots = [setup.store.create(name, "", "claude") for name in ("Scout", "Writer", "Critic")]
    key = setup.host.create_group("Team", [b.id for b in bots[:2]])
    select = {"kind": "group", "id": key}
    with pytest.raises(ValueError):
        await setup.host.act({"type": "group-save", "sel": select, "p": {"name": "Bad", "members": [bots[0].id, "gone"]}})
    assert setup.host._groups[key]["name"] == "Team"
    await setup.host.act({"type": "group-save", "sel": select, "p": {"name": "Research", "members": [bots[0].id, bots[2].id]}})
    assert setup.host._groups[key]["members"] == [bots[0].id, bots[2].id]


@pytest.mark.parametrize("kind", ["routine", "skill"])
async def test_recovered_apply_does_not_duplicate_generated_item(setup, draft_service, kind):
    bot = setup.store.create("Scout", "Original", "claude")
    await drafted(setup, bot)
    row = next(r for r in setup.host.messages(bot.id) if r["t"] == "setup" and r["kind"] == kind)
    await action(setup, bot, "answer", id=row["id"], action="apply")
    # Model a crash after creation, before the proposal receipt reached durable storage.
    persisted = setup.host._log[bot.id][row["id"]]
    persisted["state"] = "pending"
    setup.host._log_update(bot.id, persisted)
    setup.host._log.pop(bot.id)
    await action(setup, bot, "answer", id=row["id"], action="apply")
    items = Routines(bot.home()).list() if kind == "routine" else setup.host._skills(bot)
    assert len(items) == 1


async def test_apply_receipt_is_persisted_before_cancellable_cleanup(setup, draft_service, monkeypatch):
    bot = setup.store.create("Scout", "Original", "claude")
    await drafted(setup, bot)
    row = next(r for r in setup.host.messages(bot.id) if r["t"] == "setup" and r["kind"] == "routine")
    entered = asyncio.Event()
    async def cleanup(*args):
        entered.set()
        await asyncio.Event().wait()
    original = setup.host.stop_process
    monkeypatch.setattr(setup.host, "stop_process", cleanup)
    task = asyncio.create_task(action(setup, bot, "answer", id=row["id"], action="apply"))
    await entered.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    monkeypatch.setattr(setup.host, "stop_process", original)
    setup.host._log.pop(bot.id)
    assert next(r for r in setup.host.messages(bot.id) if r["id"] == row["id"])["state"] == "Applied (paused)"
    with pytest.raises(ValueError, match="already"):
        await action(setup, bot, "answer", id=row["id"], action="apply")
    assert len(Routines(bot.home()).list()) == 1


async def test_instruction_optimizer_uses_unsaved_text_without_cards_or_saved_changes(setup):
    bot = setup.store.create('Scout', 'Saved original', 'claude')
    seen = []
    async def fake(selected, request, **kwargs):
        seen.append((selected, request, kwargs))
        return {'instructions':'Improved visible draft','skills':[],'routines':[]}
    setup.host._setup_drafter = fake
    result = await drafted(setup, bot, current_instructions='Unsaved owner draft', instructions_only=True)
    assert result['status'] == 'done'
    assert seen[0][2] == {'current_instructions':'Unsaved owner draft','instructions_only':True}
    assert result['draft']['instructions'] == 'Improved visible draft'
    assert result['drafting_model']['model'] == seen[0][0].model
    assert setup.store.read(bot, 'instructions') == 'Saved original'
    assert not any(r['t'] in {'setup','msg'} for r in setup.host.messages(bot.id))


@pytest.mark.parametrize('payload', [
    {'instructions_only':'yes'}, {'instructions_only':True,'current_instructions':None},
    {'instructions_only':True,'current_instructions':'x' * 16001},
])
async def test_instruction_optimizer_rejects_invalid_editor_contract(setup, payload):
    bot = setup.store.create('Scout', 'Saved original', 'claude')
    with pytest.raises(ValueError):
        await action(setup, bot, 'setup-draft', request='Improve this', **payload)
    assert not setup.host._setup_jobs
