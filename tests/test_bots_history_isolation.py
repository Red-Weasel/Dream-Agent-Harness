"""A single rejected history does not prevent healthy Bots from serving state."""
import json

import pytest

from test_bots_host import eventually, setup  # noqa: F401
from test_bots_server import auth, client, ws_scope


async def test_malformed_log_isolated_in_http_websocket_and_dispatch(setup):
    host, server = setup.host, setup.server
    bad, good = [setup.store.create(name, "", "claude") for name in ("Damaged", "Healthy")]
    path = host._log_path(bad.id)
    original = b"invalid fixture history\n"
    path.write_bytes(original)

    async with client(server) as conn:
        state = await conn.get("/api/state", headers=auth(server))
        brief = await conn.get("/api/state?brief=1", headers=auth(server))
    assert state.status_code == brief.status_code == 200
    assert set(brief.json()["unavailable"]) == {bad.id}

    frames = []
    async def receive():
        return {"type": "websocket.disconnect"} if frames else {"type": "websocket.connect"}

    async def send(frame):
        frames.append(frame)

    await server.app(ws_scope(f"token={server.token}".encode()), receive, send)
    replay = next(json.loads(frame["text"])["data"] for frame in frames
                  if "text" in frame and json.loads(frame["text"])["kind"] == "snapshot")
    for view in (state.json(), replay):
        bots = {bot["id"]: bot for bot in view["bots"]}
        assert bots[good.id]["status"] == "idle"
        assert bots[bad.id]["status"] == "failed"
        assert "history is damaged" in bots[bad.id]["history_error"]

    with pytest.raises(ValueError, match="history is damaged"):
        await host.send(bad.id, "held back")
    with pytest.raises(ValueError, match="history is damaged"):
        await host.ensure_running(bad.id)
    assert not setup.fleet
    await host.idle_sweep()
    await host.send(good.id, "healthy work")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts == ["healthy work"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("field,value", [("group", []), ("group", {}), ("delivery", []), ("delivery", {})])
async def test_malformed_fields_isolated_and_repair_retried(setup, field, value):
    bot = setup.store.create("Malformed field", "", "claude")
    path = setup.host._log_path(bot.id)
    path.write_text(json.dumps({"id": "e1", "t": "msg", "who": "you", "text": "fixture",
                                "queued": True, field: value}) + "\n")
    assert setup.host.snapshot()["bots"][0]["status"] == "failed"
    assert bot.id in setup.host.brief()["unavailable"]
    path.write_text(json.dumps({"id": "e1", "t": "msg", "who": "you", "text": "repaired"}) + "\n")
    repaired = setup.host.snapshot()["bots"][0]
    assert repaired["status"] == "idle"
    assert "history_error" not in repaired


async def test_rejected_log_cached_until_file_identity_changes(setup, monkeypatch):
    from pathlib import Path

    bot = setup.store.create("Cached", "", "claude")
    path = setup.host._log_path(bot.id)
    path.write_text("invalid fixture\n")
    original_open = Path.open
    reads = []
    def observed_open(self, *args, **kwargs):
        if self == path and args and args[0] == "rb":
            reads.append(self)
        return original_open(self, *args, **kwargs)
    monkeypatch.setattr(Path, "open", observed_open)
    setup.host.snapshot()
    setup.host.brief()
    setup.host.snapshot()
    assert len(reads) == 1
    replacement = path.with_suffix(".repaired")
    replacement.write_text("invalid fixture\n")  # Same size, different inode.
    replacement.replace(path)
    setup.host.snapshot()
    assert len(reads) == 2
    path.write_text("")
    assert setup.host.snapshot()["bots"][0]["status"] == "idle"
    assert len(reads) == 3


async def test_unreadable_history_isolated_and_repaired(setup, monkeypatch):
    from pathlib import Path

    bot = setup.store.create("Unreadable", "", "claude")
    path = setup.host._log_path(bot.id)
    path.write_text("")
    original_open = Path.open
    def denied(self, *args, **kwargs):
        if self == path and args and args[0] == "rb":
            raise PermissionError("fixture denied")
        return original_open(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", denied)
        row = setup.host.snapshot()["bots"][0]
        assert row["status"] == "failed"
        assert "could not be read" in row["history_error"]
        with pytest.raises(ValueError, match="could not be read"):
            await setup.host.ensure_running(bot.id)
    path.write_text("\n".join([json.dumps({"id": "e1", "t": "line", "text": "repaired"}), ""]))
    assert setup.host.snapshot()["bots"][0]["status"] == "idle"


async def test_deep_json_isolated(setup):
    bot = setup.store.create("Deep", "", "claude")
    path = setup.host._log_path(bot.id)
    path.write_text("[" * 2000 + "0" + "]" * 2000)
    assert setup.host.snapshot()["bots"][0]["status"] == "failed"


async def test_group_stop_cancels_healthy_member_but_delete_preserves_damaged_group(setup):
    host = setup.host
    bad, good = [setup.store.create(name, "", "claude") for name in ("Damaged", "Healthy")]
    group = host.create_group("Team", [bad.id, good.id])
    await host.send_group(group, "active group task")
    await eventually(lambda: len(setup.fleet) == 2 and all(engine.prompts for engine in setup.fleet))
    # Stop one member, then simulate its history becoming unavailable to a new load.
    await host.stop_process(bad.id)
    host._log.pop(bad.id)
    path = host._log_path(bad.id)
    original = b"invalid fixture\n"
    path.write_bytes(original)
    good_engine = host.procs[good.id].instance
    await host.act({"type": "stop", "sel": {"kind": "group", "id": group}, "p": {}})
    await eventually(lambda: good_engine.cancelled == 1)
    with pytest.raises(ValueError, match="history is damaged"):
        await host.act({"type": "group-delete", "sel": {"kind": "group", "id": group}, "p": {}})
    assert not host._groups[group].get("archived")
    assert path.read_bytes() == original


async def test_stopping_everything_finishes_with_a_damaged_history(setup):
    """DREAM-679: closing a stopped bot's cards skips a history that cannot be read; nothing is raised or rewritten."""
    from dream.bots.host import HistoryUnavailable
    from test_bots_host import action
    bad, good = [setup.store.create(name, "", "claude") for name in ("Damaged", "Healthy")]
    for bot in (bad, good):                          # each has a runtime, so stopping has something to stop
        await action(setup, bot, "skill-new", name="Research", text="Read the sources")
    assert bad.id in setup.host.procs and good.id in setup.host.procs
    path, original = setup.host._log_path(bad.id), b"invalid fixture history\n"
    path.write_bytes(original)
    setup.host._log.pop(bad.id, None)                # as after a restart: the history is read again
    with pytest.raises(HistoryUnavailable):
        setup.host._load_log(bad.id)                 # the history really is refused
    setup.host._close_cards(bad.id)                  # closing its cards is not an error
    setup.host._close_cards(good.id)
    await setup.host.stop()                          # and the whole shutdown completes
    assert path.read_bytes() == original             # the damaged file is exactly as it was
