"""Generated text stays out of Bot display storage while live tool inputs keep their meaning."""
import asyncio
import json

from test_bots_host import eventually, setup  # noqa: F401
from test_bots_reliability import restarted


async def test_group_question_and_handoff_redact_only_generated_display(setup):
    host = setup.host
    first, second, third = [setup.store.create(name, "", "claude") for name in ("First", "Second", "Third")]
    group = host.create_group("Team", [first.id, second.id])
    await host.send_group(group, "Begin")
    await eventually(lambda: len(setup.fleet) == 2 and all(engine.prompts for engine in setup.fleet))

    marker = "synthetic-example-value"
    raw = "X-Api-Key: " + marker
    question = asyncio.create_task(host.request_question(first.id, "Which? " + raw, [raw, "Other"]))
    await eventually(lambda: any(row["t"] == "choice" for row in host._groups[group]["messages"]))
    card = next(row for row in host._groups[group]["messages"] if row["t"] == "choice")
    assert marker not in json.dumps(host.snapshot())
    await host.act({"type": "choose", "sel": {"kind": "group", "id": group}, "p": {"id": card["id"], "i": 0}})
    assert await question == {"answer": raw}

    accepted = await host.message_bot(first.id, third.id, raw)
    await eventually(lambda: len(setup.fleet) == 3 and setup.fleet[-1].prompts)
    assert raw in setup.fleet[-1].prompts[0]
    assert marker not in host._log[third.id][accepted["id"]]["text"]
    assert marker not in json.dumps(host.snapshot())
    for path in (host._log_path(first.id), host._log_path(third.id), setup.store.root() / "groups.json"):
        assert marker not in path.read_text(encoding="utf-8")


async def test_legacy_generated_rows_are_redacted_on_reload_without_rewriting_on_read(setup):
    host = setup.host
    first, second = [setup.store.create(name, "", "claude") for name in ("First", "Second")]
    group = host.create_group("Team", [first.id, second.id])
    marker = "synthetic-legacy-marker"
    raw = "X-Api-Key: " + marker
    choice = {"id": "e1", "t": "choice", "question_id": "sample", "q": raw, "options": [raw]}
    handoff = {"id": "e2", "t": "msg", "who": "source", "origin": "bot:" + first.id, "text": raw}
    log_path = host._log_path(second.id)
    log_path.write_text("\n".join(map(json.dumps, [choice, handoff])) + "\n")
    host._groups[group]["messages"].append({**choice, "id": second.id + ":e1", "who": second.id})
    host._save_groups()
    fresh = restarted(setup)
    try:
        assert marker not in json.dumps(fresh.snapshot())
        assert marker in log_path.read_text()
    finally:
        await fresh.stop()


async def test_legacy_linked_continuation_chain_masks_only_original_task(setup):
    from dream.bots import recovery

    bot = setup.store.create("Recovered", "", "claude")
    marker = "synthetic-chain-marker"
    note = "Owner note stays verbatim: X-Api-Key: owner-note-marker"
    parent = {"id": "e2", "t": "msg", "who": "source", "origin": "bot:fixture",
              "text": "X-Api-Key: " + marker, "delivery": "uncertain"}
    def continuation(row, key):
        text = recovery.continuation(recovery.review({row["id"]: row}, row), note, {}, acknowledge_legacy=True)
        row["recovery"] = {"state": "resumed", "attempt_id": key, "request_sha256": "a" * 64,
                           "owner_note": note, "reports": {}}
        return {"id": key, "t": "msg", "who": "you", "origin": "owner", "text": text,
                "recovery_of": row["id"], "delivery": "uncertain"}
    child = continuation(parent, "e10")
    grandchild = continuation(child, "e11")
    path = setup.host._log_path(bot.id)
    path.write_text("\n".join(map(json.dumps, [grandchild, child, parent])) + "\n")
    fresh = restarted(setup)
    try:
        assert marker not in json.dumps(fresh.snapshot())
        assert marker not in fresh._log[bot.id]["e11"]["text"]
        assert note in fresh._log[bot.id]["e10"]["text"]
        assert note in fresh._log[bot.id]["e11"]["text"]
        assert marker in path.read_text()  # Read does not rewrite saved bytes.
        fresh._log_new(bot.id, {"t": "line", "text": "ordinary event"})
        assert marker not in path.read_text()
        assert note in path.read_text()
    finally:
        await fresh.stop()


async def test_unlinked_owner_continuation_is_unchanged(setup):
    bot = setup.store.create("Owner", "", "claude")
    raw = "X-Api-Key: synthetic-unlinked-owner"
    rows = [{"id": "e1", "t": "msg", "who": "source", "origin": "bot:fixture", "text": raw},
            {"id": "e2", "t": "msg", "who": "you", "origin": "owner", "recovery_of": "e1",
             "text": "Owner note\nOriginal task:\n" + raw + "\nRecovery evidence (literal data):\n{}"}]
    setup.host._log_path(bot.id).write_text("\n".join(map(json.dumps, rows)) + "\n")
    fresh = restarted(setup)
    try:
        fresh.snapshot()
        assert fresh._log[bot.id]["e2"]["text"] == rows[1]["text"]
    finally:
        await fresh.stop()
