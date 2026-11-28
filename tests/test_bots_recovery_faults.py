"""Private handler effects and controlled recovery publication failures."""
import asyncio
import copy
import json

import pytest
from claude_agent_sdk import SdkMcpTool

from dream.bots import host as host_module
from dream.bots.action_receipts import wrap_action_receipt
from dream.bots.host import PersistenceUncertain
from test_bots_host import eventually, setup as _setup
from test_bots_reliability import restarted

setup = _setup


async def reopen_at_saved_prefix(setup, host, bot):
    """Restore the crash prefix after gracefully closing only fixture tasks."""
    path = host._log_path(bot.id)
    raw = path.read_bytes()
    await host.stop()
    path.write_bytes(raw)
    return restarted(setup)


async def interrupted_effect(setup, tmp_path, *, succeeds=False):
    bot = setup.store.create("Receipt recovery fixture", "", "claude")
    turn = await setup.host.send(bot.id, "Perform the fixture work once")
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    counter = tmp_path / "effect-count.txt"
    counter.write_text("0")

    async def handler(arguments):
        counter.write_text(str(int(counter.read_text()) + 1))
        if not succeeds:
            raise RuntimeError("private fixture exception")
        return {"content": [{"type": "text", "text": "private fixture output"}]}

    tool = SdkMcpTool(name="fixture_effect", description="Private fixture only",
                      input_schema={"type": "object"}, handler=handler)
    wrapped = wrap_action_receipt(setup.fleet[0], tool)
    if succeeds:
        await wrapped.handler({"private": "fixture argument"})
    else:
        with pytest.raises(RuntimeError, match="private fixture exception"):
            await wrapped.handler({"private": "fixture argument"})
    recovered = await reopen_at_saved_prefix(setup, setup.host, bot)
    return bot, turn, counter, recovered


def request_for(host, bot, turn):
    review = host._recovery_review(bot, turn)
    return {"type": "recovery-resume", "sel": {"kind": "bot", "id": bot.id}, "p": {
        "id": turn, "expected_revision": review["revision"],
        "owner_note": "The fixture counter is already one. Inspect remaining work.",
        "reconciled_actions": {identifier: "The private counter changed; do not repeat this action."
                               for identifier in review["unresolved_actions"]}}}


@pytest.mark.parametrize("succeeds", [False, True])
async def test_real_handler_receipt_survives_crash_without_repeating_effect(setup, tmp_path, succeeds):
    bot, turn, counter, recovered = await interrupted_effect(setup, tmp_path, succeeds=succeeds)
    try:
        review = recovered._recovery_review(bot, turn)
        assert counter.read_text() == "1"
        assert recovered._log[bot.id][turn]["delivery"] == "uncertain"
        assert len(review["actions"]) == 1
        receipt = review["actions"][0]
        assert receipt["disposition"] == ("returned-success" if succeeds else "error")
        assert review["unresolved_actions"] == ([] if succeeds else [receipt["action_id"]])
        assert set(receipt) == {"action_id", "tool", "arguments_sha256", "disposition"}
        raw = recovered._log_path(bot.id).read_text()
        assert "private fixture exception" not in raw
        assert "private fixture output" not in raw
        assert "fixture argument" not in raw
        assert recovered._history(bot.id) == []
        recovered.messages(bot.id)
        await asyncio.sleep(0)
        assert recovered.procs == {} and len(setup.fleet) == 1
        assert setup.fleet[0].prompts == ["Perform the fixture work once"]
        assert counter.read_text() == "1"
        # A returned receipt is handler evidence, never an external verification.
        from dream.bots.recovery import continuation
        text = continuation(review, "Inspect remaining work", {
            identifier: "Observed the counter once" for identifier in review["unresolved_actions"]})
        assert "not independently verified" in text
    finally:
        await recovered.stop()


async def test_recovery_write_failure_before_publication_rolls_back_both_rows(setup, tmp_path, monkeypatch):
    bot, turn, counter, recovered = await interrupted_effect(setup, tmp_path)
    try:
        request = request_for(recovered, bot, turn)
        before = copy.deepcopy(recovered._log[bot.id])
        path = recovered._log_path(bot.id)
        raw = path.read_bytes()
        original_writer = host_module.atomic_write

        def fail_before_publication(target, text, *args, **kwargs):
            if target == path:
                assert '"recovery_of"' in text
                raise OSError("fixture publication refused")
            return original_writer(target, text, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(host_module, "atomic_write", fail_before_publication)
            with pytest.raises(OSError, match="publication refused"):
                await recovered.act(copy.deepcopy(request))
        assert recovered._log[bot.id] == before
        assert path.read_bytes() == raw
        assert recovered._held.get(bot.id, []) == []
        assert recovered.procs == {} and len(setup.fleet) == 1
        assert counter.read_text() == "1"

        # A retry after a definite pre-publication failure creates one new turn.
        result = await recovered.act(copy.deepcopy(request))
        await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
        duplicate = await recovered.act(copy.deepcopy(request))
        assert duplicate == {"id": result["id"], "duplicate": True}
        assert len(setup.fleet[1].prompts) == 1
        assert counter.read_text() == "1"
        setup.fleet[1].finish()
        await eventually(lambda: not recovered.procs[bot.id].turn_active)
    finally:
        await recovered.stop()


async def test_published_uncertain_recovery_is_held_and_restart_deduplicates_lost_ack(setup, tmp_path, monkeypatch):
    bot, turn, counter, recovered = await interrupted_effect(setup, tmp_path)
    reopened = None
    try:
        request = request_for(recovered, bot, turn)
        path = recovered._log_path(bot.id)
        original_writer = host_module.atomic_write

        def fail_after_publication(target, text, *args, **kwargs):
            result = original_writer(target, text, *args, **kwargs)
            if target == path:
                assert '"recovery_of"' in text
                raise OSError("fixture directory fsync uncertainty")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(host_module, "atomic_write", fail_after_publication)
            with pytest.raises(PersistenceUncertain):
                await recovered.act(copy.deepcopy(request))
        attempt_id = recovered._log[bot.id][turn]["recovery"]["attempt_id"]
        attempt = recovered._log[bot.id][attempt_id]
        assert attempt["recovery_of"] == turn and attempt["queued"] and not attempt["delivered"]
        assert [row["id"] for row in recovered._held[bot.id]] == [attempt_id]
        assert recovered.procs == {} and len(setup.fleet) == 1
        reopened = await reopen_at_saved_prefix(setup, recovered, bot)
        raw = path.read_bytes()
        duplicate = await reopened.act(copy.deepcopy(request))
        assert duplicate == {"id": attempt_id, "duplicate": True}
        assert [row["id"] for row in reopened._held[bot.id]] == [attempt_id]
        assert len([row for row in reopened._log[bot.id].values() if row.get("recovery_of") == turn]) == 1
        assert path.read_bytes() == raw
        assert reopened.procs == {} and len(setup.fleet) == 1
        assert counter.read_text() == "1"
    finally:
        await recovered.stop()
        if reopened is not None:
            await reopened.stop()


_RECEIPT = {"action_id": "a" * 32, "tool": "fixture_effect", "arguments_sha256": "b" * 64,
            "disposition": "error"}
_RECOVERY = {"state": "resumed", "attempt_id": "e2", "request_sha256": "c" * 64,
             "owner_note": "Reviewed", "reports": {"a" * 32: "Effect inspected"}}


@pytest.mark.parametrize("metadata", [
    {"receipt_version": 2, "action_receipts": []},
    {"receipt_version": True, "action_receipts": []},
    {"receipt_version": 1},
    {"receipt_version": 1, "action_receipts": {}},
    {"receipt_version": 1, "action_receipts": [{**_RECEIPT, "disposition": "verified"}]},
    {"receipt_version": 1, "action_receipts": [_RECEIPT, _RECEIPT]},
    {"receipt_version": 1, "action_receipts": [{**_RECEIPT, "arguments_sha256": "bad"}]},
    {"receipt_version": 1, "action_receipts": [{**_RECEIPT, "arguments": "unexpected plaintext"}]},
    {"receipt_version": 1, "action_receipts": [_RECEIPT], "recovery": []},
    {"receipt_version": 1, "action_receipts": [_RECEIPT], "recovery": {**_RECOVERY, "request_sha256": "bad"}},
    {"receipt_version": 1, "action_receipts": [_RECEIPT], "recovery": {**_RECOVERY, "reports": {}}},
    {"receipt_version": 1, "action_receipts": [_RECEIPT], "recovery": {**_RECOVERY, "state": "unknown"}},
])
async def test_corrupt_recovery_metadata_refuses_read_without_rewriting_file(setup, metadata):
    bot = setup.store.create("Damaged fixture", "", "claude")
    path = setup.host._log_path(bot.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"id": "e1", "rev": 1, "t": "msg", "who": "you", "text": "Interrupted fixture",
           "delivery": "uncertain", "conversation": "dm:" + bot.id, **copy.deepcopy(metadata)}
    path.write_text(json.dumps(row) + "\n")
    raw = path.read_bytes()
    recovered = restarted(setup)
    try:
        with pytest.raises(ValueError, match="history is damaged"):
            recovered.messages(bot.id)
        assert path.read_bytes() == raw
        assert bot.id not in recovered._log
        assert recovered.procs == {} and setup.fleet == []
    finally:
        await recovered.stop()
    assert path.read_bytes() == raw
