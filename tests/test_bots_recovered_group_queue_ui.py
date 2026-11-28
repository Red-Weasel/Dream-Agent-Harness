"""Exercise existing member queue controls on restored group-only deliveries."""
import json

import pytest
from playwright.async_api import expect

from dream.bots import host as host_module
from test_bots_host import eventually, setup  # noqa: F401
from test_bots_live import create, live  # noqa: F401
from test_bots_look import browser  # noqa: F401


async def test_group_queue_restored_at_capacity_is_visible_and_discardable(live, monkeypatch):
    monkeypatch.setattr(host_module, "QUEUE_CAP", 2)
    host, store = live.setup.host, live.setup.store
    first, second = [store.create(name, "", "claude") for name in ("First", "Second")]
    group = host.create_group("Project group", [first.id, second.id])
    for bot in (first, second):
        row = {"id": "e1", "t": "msg", "who": "you", "text": "group-only fixture",
               "queued": True, "delivered": False, "origin": "owner", "group": group,
               "round": "fixture-round", "group_context": {"id": group, "members": [{"id": first.id}, {"id": second.id}]},
               "conversation": f"group:{group}:{bot.id}"}
        host._log_path(bot.id).write_text(json.dumps(row) + "\n" + json.dumps({**row, "id": "e2"}) + "\n")
    live.push()
    with pytest.raises(ValueError, match="queue is full"):
        await host.send(first.id, "another task")
    await live.evaluate("id => DreamBots.act('select', {kind:'bot', id})", first.id)
    waiting = live.locator(".bt-waiting")
    await expect(waiting).to_have_attribute("aria-label", "All 2 queued messages for First, including Project group")
    await expect(waiting).not_to_contain_text("Project group")
    await expect(waiting.get_by_role("button", name="Send now", exact=True)).to_be_visible()
    await expect(waiting.get_by_role("button", name="Edit", exact=True)).to_have_count(0)
    await expect(live.get_by_role("log")).not_to_contain_text("group-only fixture")
    await waiting.get_by_role("button", name="Discard all", exact=True).click()
    await expect(waiting).to_have_count(0)
    assert len(host._held[second.id]) == 2
    assert host._held[first.id] == []
    await host.send(first.id, "another task")
    await eventually(lambda: live.setup.fleet and live.setup.fleet[0].prompts == ["another task"])


async def test_first_bot_creation_without_selected_conversation(live):
    assert live.setup.store.list() == []
    await create(live, "First bot")
    assert [bot.name for bot in live.setup.store.list()] == ["First bot"]
    assert not live.errors


async def test_stale_edit_click_keeps_composer_and_new_group_delivery(live, monkeypatch):
    host = live.setup.host
    bot = live.setup.store.create("Queued", "", "claude")
    host._log_path(bot.id).write_text(json.dumps({"id": "e1", "t": "msg", "who": "you",
        "text": "old DM", "queued": True}) + "\n")
    live.push()
    await live.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    composer = live.locator('[data-key="foot:text"]')
    await composer.fill("unsent owner draft")
    original_act = host._act
    async def changed_queue(kind, payload, selected):
        if kind == "queue-edit":
            row = host._log_new(bot.id, {"t": "msg", "who": "you", "text": "new group task",
                                          "queued": True, "group": "fixture-group"})
            host._held[bot.id].append(host._queued_entry(row))
        return await original_act(kind, payload, selected)
    monkeypatch.setattr(host, "_act", changed_queue)
    await live.locator('[data-key="foot:q-edit"]').click()
    await expect(live.get_by_text("Action failed:", exact=False)).to_contain_text("queue changed")
    assert next(action for action in live.actions if action["type"] == "queue-edit")["p"]["id"] == "e1"
    await expect(composer).to_have_value("unsent owner draft")
    assert [entry["id"] for entry in host._held[bot.id]] == ["e1", "e2"]


@pytest.mark.parametrize("tail_group", [None, "fixture-group"])
async def test_stale_edit_preserves_newer_delivery(setup, tail_group):
    host = setup.host
    bot = setup.store.create("Queued", "", "claude")
    rows = [{"id": "e1", "t": "msg", "who": "you", "text": "old DM", "queued": True},
            {"id": "e2", "t": "msg", "who": "you", "text": "new delivery", "queued": True,
             "group": tail_group}]
    path = host._log_path(bot.id)
    original = "\n".join(map(json.dumps, rows)) + "\n"
    path.write_text(original)
    with pytest.raises(ValueError, match="queue changed"):
        await host.act({"type": "queue-edit", "sel": {"kind": "bot", "id": bot.id}, "p": {"id": "e1"}})
    assert [entry["id"] for entry in host._held[bot.id]] == ["e1", "e2"]
    assert path.read_text() == original
    if tail_group:
        with pytest.raises(ValueError, match="queue changed"):
            await host.act({"type": "queue-edit", "sel": {"kind": "bot", "id": bot.id}, "p": {"id": "e2"}})
    else:
        await host.act({"type": "queue-edit", "sel": {"kind": "bot", "id": bot.id}, "p": {"id": "e2"}})
        assert [entry["id"] for entry in host._held[bot.id]] == ["e1"]
