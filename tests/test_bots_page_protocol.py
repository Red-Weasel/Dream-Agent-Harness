"""Real page actions, persistence and permission boundary against in-process engines."""
import asyncio
import json

import httpx
import pytest

from dream.bots.host import BotHost
from dream.core.backends.base import Event
from test_bots_host import action, cards, eventually, setup  # noqa: F401


async def test_snapshot_and_create_nonce(setup):
    first = await action(setup, None, "create", name="Scout", instructions="hello", engine="claude", nonce="create-001")
    assert await action(setup, None, "create", name="Scout", instructions="hello", engine="claude", nonce="create-001") == first
    snapshot = setup.host.snapshot()
    assert {"ENGINES", "MODELS", "APPS", "LIBRARY", "PERMISSIONS", "bots", "groups", "style", "start"} <= snapshot.keys()
    [row] = snapshot["bots"]
    assert {"saved", "versions", "undo", "instructions", "memory", "files", "skills", "routines", "status", "unread"} <= row.keys()
    assert row["instructions"] == "hello" and row["status"] == "idle"
    json.dumps(snapshot)


async def test_send_idempotence_conflict_and_bad_payloads(setup):
    bot = setup.store.create("Scout", "", "claude")
    first, second = await asyncio.gather(*(action(setup, bot, "send", text="hi", nonce="message-0001") for _ in range(2)))
    assert second == {"id": first["id"], "duplicate": True}
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    assert setup.fleet[0].prompts == ["hi"]
    with pytest.raises(ValueError, match="different text"):
        await action(setup, bot, "send", text="changed", nonce="message-0001")
    for text in (None, "", "/quit", "x" * 100001):
        with pytest.raises(ValueError):
            await action(setup, bot, "send", text=text)
    with pytest.raises(ValueError, match="Bad message"):
        await action(setup, bot, "send", text="x", nonce="bad nonce")
    for request in ([], {}, {"type": "send", "p": []}, {"type": "send", "sel": {"kind": "bot", "id": []}}):
        with pytest.raises(ValueError):
            await setup.host.act(request)


async def test_approval_is_scoped_and_answered_once(setup):
    a, b = [setup.store.create(n, "", "claude") for n in ("Alpha", "Beta")]
    await asyncio.gather(setup.host.ensure_running(a.id), setup.host.ensure_running(b.id))
    first = asyncio.create_task(setup.host.request_permission(a.id, "run_bash", {"command": "echo alpha"}))
    second = asyncio.create_task(setup.host.request_permission(b.id, "run_bash", {"command": "echo beta"}))
    await eventually(lambda: cards(setup, a, "approval") and cards(setup, b, "approval"))
    card = cards(setup, a, "approval")[-1]
    # IDs are per bot; the host accepts only the selected bot's own pending future.
    await action(setup, a, "answer", id=card["id"], action="allow")
    assert await first == "y" and not second.done()
    with pytest.raises(ValueError, match="already"):
        await action(setup, a, "answer", id=card["id"], action="allow")
    await action(setup, b, "stop")
    assert await second == "n"
    assert setup.host.brief()["needs"] == 0


async def test_unattended_approval_expiry_no_always(setup, monkeypatch):
    from dream.bots import host as module
    monkeypatch.setattr(module, "APPROVAL_EXPIRE_S", .03)
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "scheduled", origin="routine")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    future = asyncio.create_task(setup.host.request_permission(bot.id, "run_bash", {"command": "echo x"}))
    await eventually(lambda: cards(setup, bot, "approval"))
    card = cards(setup, bot, "approval")[-1]
    assert card["actions"] == ["allow", "deny"]
    with pytest.raises(ValueError):
        await action(setup, bot, "answer", id=card["id"], action="always")
    assert await future == "n"
    assert cards(setup, bot, "approval")[-1]["state"] == "Expired: denied"


async def test_choices_and_freeform_answer_same_future(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.ensure_running(bot.id)
    question = asyncio.create_task(setup.host.request_question(bot.id, "Which?", ["A", "B"]))
    await eventually(lambda: cards(setup, bot, "choice"))
    card = cards(setup, bot, "choice")[-1]
    with pytest.raises(ValueError):
        await action(setup, bot, "choose", id=card["id"], i=True)
    await action(setup, bot, "choose", id=card["id"], i=1)
    assert await question == {"answer": "B"}
    question = asyncio.create_task(setup.host.request_question(bot.id, "Details?", []))
    await eventually(lambda: len(cards(setup, bot, "choice")) == 2)
    await action(setup, bot, "send", text="answer from composer")
    assert await question == {"answer": "answer from composer"}
    assert setup.fleet[0].prompts == []


async def test_versions_outside_edits_and_proposals(setup):
    bot = setup.store.create("Scout", "original", "claude")
    await action(setup, bot, "save", file="instructions", text="second")
    version = setup.store.versions(bot, "instructions")[0]
    await action(setup, bot, "restore", file="instructions", v=version["stamp"])
    assert setup.store.read(bot, "instructions") == "original"
    await action(setup, bot, "undo-save", file="instructions")
    assert setup.store.read(bot, "instructions") == "second"
    (bot.home() / "BOT.md").write_text("outside edit")
    setup.host.snapshot()
    with pytest.raises(ValueError, match="Keep or Revert"):
        await action(setup, bot, "send", text="hello")
    card = cards(setup, bot, "changed")[-1]
    await action(setup, bot, "answer", id=card["id"], action="revert")
    assert setup.store.read(bot, "instructions") == "second"
    setup.host.on_event(bot.id, "studio", {"op": "bot_proposal", "heading": "Work", "line": "Keep this."})
    card = cards(setup, bot, "proposal")[-1]
    await action(setup, bot, "answer", id=card["id"], action="apply")
    assert "- Keep this." in setup.store.read(bot, "instructions")
    assert cards(setup, bot, "proposal")[-1]["state"] == "Applied to BOT.md"


async def test_engine_switch_restores_transcript_and_closes_prior_engine(setup):
    bot = setup.store.create("Scout", "original", "claude")
    await action(setup, bot, "send", text="remember this conversation")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0].finish("first answer")
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    await action(setup, bot, "engine", id="codex")
    assert setup.fleet[0].closed
    await action(setup, bot, "send", text="continue")
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
    assert setup.fleet[1].kwargs["provider"] == "codex"
    assert setup.fleet[1].kwargs["bot_history"] == [
        {"role": "user", "content": "remember this conversation"}, {"role": "assistant", "content": "first answer"}]
    assert setup.fleet[1].prompts == ["continue"]


async def test_restart_retains_history_and_closes_unanswerable_cards(setup):
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "one")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0].finish("answer")
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    setup.host._log_new(bot.id, {"t": "approval", "state": "pending", "child_id": "old"})
    await setup.host.stop()
    host = BotHost(setup.store, setup.server, engines=setup.engines, apps=lambda: {})
    assert [r["text"] for r in host.messages(bot.id) if r["t"] == "msg"] == ["one", "answer"]
    assert host.brief()["needs"] == 0
    await host.stop()


async def test_files_skills_routines_and_settings(setup):
    bot = setup.store.create("Scout", "", "claude")
    await action(setup, bot, "file-add", name="note.txt", data="aGVsbG8=")
    assert setup.store.files(bot)[0]["name"] == "note.txt"
    await action(setup, bot, "file-remove", name="note.txt")
    assert setup.store.files(bot) == []
    await action(setup, bot, "file-undo")
    assert setup.store.files(bot)[0]["name"] == "note.txt"
    await action(setup, bot, "skill-new", name="Summarize", text="# Summary\nUse bullets.")
    skill = setup.host.snapshot()["bots"][0]["skills"][0]
    await action(setup, bot, "skill-toggle", id=skill["id"])
    assert setup.host.snapshot()["bots"][0]["skills"][0]["on"] is False
    routine = {"name": "Morning", "instruction": "Check updates", "every": "day", "at": "09:00", "tz": "UTC"}
    result = await action(setup, bot, "routine-new", routine=routine)
    await action(setup, bot, "routine-toggle", id=result["id"])
    assert setup.host.snapshot()["bots"][0]["routines"][0]["on"] is False
    await action(setup, bot, "notify")
    await action(setup, bot, "can-save")
    await action(setup, bot, "picture", value="nova")
    assert setup.store.get(bot.id).notify is False and setup.store.get(bot.id).can_save
    for kind in ("server-toggle", "plugin-toggle"):
        with pytest.raises(ValueError, match="explicit enabled or disabled"):
            await action(setup, bot, kind)
    for kind in ("connect", "add-server-save"):
        with pytest.raises(ValueError, match="Add an MCP server"):
            await action(setup, bot, kind)


async def test_authenticated_http_action_boundary(setup):
    bot = setup.store.create("Scout", "", "claude")
    server = setup.server
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1:8123") as client:
        payload = {"type": "picture", "p": {"value": "nova"}, "sel": {"kind": "bot", "id": bot.id}}
        assert (await client.post("/api/act", json=payload)).status_code == 401
        headers = {"X-Dream-Token": server.token}
        assert (await client.post("/api/act", headers=headers, json=payload)).json() == {"ok": True}
        assert setup.store.get(bot.id).picture == "nova"
        payload["p"]["value"] = "bad"
        assert (await client.post("/api/act", headers=headers, json=payload)).status_code == 400
        state = await client.get("/api/state", headers=headers)
        assert state.json()["bots"][0]["picture"] == "nova"


async def test_create_without_auth_and_model_uses_displayed_default(setup):
    setup.engines._cloud["claude"]["signed"] = False
    created = await action(setup, None, "create", name="Offline", instructions="Setup first", engine="claude")
    assert created == {"bot_id": "offline"}
    bot = setup.store.get("offline")
    setup.engines._cloud["claude"]["signed"] = True
    displayed = setup.host.snapshot()["MODELS"]["claude"]["model"]
    assert displayed
    await setup.host.ensure_running(bot.id)
    assert setup.fleet[0].kwargs["model"] == displayed


async def test_skill_is_real_file_and_enabled_metadata_persists(setup):
    bot = setup.store.create("Scout", "", "claude")
    await action(setup, bot, "skill-new", name="Summarize", text="# Summary\nUse bullets.")
    skill = setup.host.snapshot()["bots"][0]["skills"][0]
    file = bot.home() / "skills" / skill["id"] / "SKILL.md"
    assert file.read_text() == skill["text"]
    await action(setup, bot, "save", file="skill:" + skill["id"], text="Revised")
    assert file.read_text() == "Revised"
    await action(setup, bot, "skill-toggle", id=skill["id"])
    metadata = json.loads((bot.home() / ".state" / "skills.json").read_text())
    assert metadata[0]["on"] is False and "text" not in metadata[0]


async def test_queue_and_nonce_memory_are_bounded(setup, monkeypatch):
    from dream.bots import host as module
    monkeypatch.setattr(module, "QUEUE_CAP", 1)
    monkeypatch.setattr(module, "NONCE_CAP", 3)
    bot = setup.store.create("Scout", "", "claude")
    await setup.host.send(bot.id, "active")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    await action(setup, bot, "send", text="queued", nonce="nonce-001")
    with pytest.raises(ValueError, match="queue is full"):
        await action(setup, bot, "send", text="overfull", nonce="nonce-002")
    assert [r["text"] for r in cards(setup, bot, "msg")] == ["active", "queued"]
    for n in range(5):
        await action(setup, None, "create", name=f"Other {n}", engine="claude", nonce=f"create-{n:04}")
    assert len(setup.host._nonces) <= 3


async def test_routine_completion_records_success_and_stop(setup):
    bot = setup.store.create("Scout", "", "claude")
    routine = {"name": "Check", "instruction": "Check updates", "every": "day", "at": "09:00", "tz": "UTC"}
    result = await action(setup, bot, "routine-new", routine=routine)
    await action(setup, bot, "test-run", id=result["id"])
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0].finish("Checked")
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    rows = setup.host.snapshot()["bots"][0]["routines"][0]["runs"]
    assert len(rows) == 1 and rows[0]["ok"] is True
    await action(setup, bot, "test-run", id=result["id"])
    await eventually(lambda: len(setup.fleet[0].prompts) == 2)
    await action(setup, bot, "stop")
    rows = setup.host.snapshot()["bots"][0]["routines"][0]["runs"]
    assert len(rows) == 2 and rows[0]["ok"] is False and rows[0]["note"] == "Stopped"


async def test_new_routine_honors_explicit_paused_state(setup):
    bot = setup.store.create("Scout", "", "claude")
    routine = {"name": "Draft", "instruction": "Check updates", "every": "day", "at": "09:00", "tz": "UTC", "on": False}
    result = await action(setup, bot, "routine-new", routine=routine)
    [saved] = setup.host.snapshot()["bots"][0]["routines"]
    assert saved["id"] == result["id"] and saved["on"] is False
    with pytest.raises(ValueError):
        await action(setup, bot, "routine-new", routine={**routine, "on": "false"})


@pytest.mark.parametrize("kind,payload", [("answer", {"id": []}), ("default-model", {"engine": []}),
    ("save", {"file": {}}), ("engine", {"id": {}}), ("send", {"text": []})])
async def test_wrong_typed_action_fields_are_rejected_without_mutation(setup, kind, payload):
    bot = setup.store.create("Scout", "", "claude")
    with pytest.raises(ValueError, match="must be text"):
        await action(setup, bot, kind, **payload)
    assert setup.fleet == [] and setup.host.messages(bot.id) == []
