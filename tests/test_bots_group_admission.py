"""All group members share one admission decision, including after a crash."""
import pytest

from dream.bots import host as module
from test_bots_host import eventually, setup  # noqa: F401
from test_bots_reliability import restarted


def pair(setup):
    first = setup.store.create("First", "", "claude")
    last = setup.store.create("Last", "", "codex")
    group = setup.host.create_group("Team", [first.id, last.id])
    return first, last, group


def send_request(group):
    return {"type": "send", "sel": {"kind": "group", "id": group},
            "p": {"text": "Review this", "nonce": "group-retry-001"}}


@pytest.mark.parametrize(("gate", "reason"), [
    ("engine", "engine unavailable"), ("control", "Release control"),
    ("review", "interrupted work"), ("queue", "queue is full"), ("bytes", "pending messages"),
])
async def test_second_member_refuses_without_publishing_or_starting(setup, monkeypatch, gate, reason):
    first, last, group = pair(setup)
    host = setup.host
    if gate == "engine":
        monkeypatch.setattr(host.engines, "ready", lambda engine: (engine != last.engine, "engine unavailable"))
    elif gate == "control":
        monkeypatch.setattr(host.computers, "controlled", lambda ident: ident == last.id)
    elif gate == "review":
        host._log_new(last.id, {"t": "msg", "who": "you", "text": "interrupted", "delivery": "uncertain"})
    elif gate in ("queue", "bytes"):
        # A member has durable, protected work before a fresh host is opened.
        host._log_new(last.id, {"t": "msg", "who": "you", "text": "🦋" * 600, "queued": True})
        if gate == "queue":
            monkeypatch.setattr(module, "QUEUE_CAP", 1)
        else:
            monkeypatch.setattr(module, "LOG_BYTES", host._log_path(last.id).stat().st_size + 128)
        await host.stop()
        host = restarted(setup)
    try:
        before = (setup.store.root() / "groups.json").read_bytes()
        with pytest.raises(ValueError, match="Last: .*" + reason):
            await host.act(send_request(group))
        assert (setup.store.root() / "groups.json").read_bytes() == before
        assert not host._groups[group]["messages"] and not host._rounds
        assert not setup.fleet and not any(proc.alive or proc.queue for proc in host.procs.values())
        for bot in (first, last):
            assert all(not row.get("group") for row in host._log.get(bot.id, {}).values())
            assert not list((bot.home() / ".state").glob("events.group-*.jsonl"))
    finally:
        if host is not setup.host:
            await host.stop()


@pytest.mark.parametrize("written", [False, True])
async def test_failed_second_prepare_survives_restart_and_retry_once(setup, monkeypatch, written):
    first, last, group = pair(setup)
    request = send_request(group)
    writer = module.atomic_write

    def fail_second(path, text):
        if path.parent == last.home() / ".state" and path.name.startswith("events.group-"):
            if written:
                writer(path, text)
            raise OSError("fixture storage fault")
        return writer(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(module, "atomic_write", fail_second)
        with pytest.raises(ValueError, match="Last: .*could not be saved"):
            await setup.host.act(request)
    assert not setup.fleet and not any(proc.alive for proc in setup.host.procs.values())
    await setup.host.stop()
    recovered = restarted(setup)
    try:
        assert not recovered._groups[group]["messages"]
        for bot in (first, last):
            recovered.messages(bot.id)
            assert not recovered._held[bot.id]
        accepted = await recovered.act(request)
        assert await recovered.act(request) == {**accepted, "duplicate": True}
        await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
        assert [e.prompts for e in setup.fleet] == [["Review this"], ["Review this"]]
        assert [r["text"] for r in recovered._groups[group]["messages"] if r.get("who") == "you"] == ["Review this"]
    finally:
        await recovered.stop()


async def test_uncertain_group_commit_holds_all_members_and_deduplicates_on_restart(setup, monkeypatch):
    first, last, group = pair(setup)
    request = send_request(group)

    def uncertain():
        raise OSError("fixture directory fsync failure")

    with monkeypatch.context() as patch:
        patch.setattr(setup.host, "_sync_group_directory", uncertain)
        with pytest.raises(ValueError, match="could not confirm"):
            await setup.host.act(request)
    assert not setup.fleet and not any(proc.alive for proc in setup.host.procs.values())
    await setup.host.stop()
    recovered = restarted(setup)
    try:
        assert len(recovered._groups[group]["messages"]) == 1
        receipt = await recovered.act(request)
        assert receipt["duplicate"] is True
        assert receipt["id"] == recovered._groups[group]["messages"][0]["id"]
        for bot, delivery in zip((first, last), receipt["messages"]):
            recovered.messages(bot.id)
            assert [row["id"] for row in recovered._held[bot.id]] == [delivery]
        assert not setup.fleet
    finally:
        await recovered.stop()
