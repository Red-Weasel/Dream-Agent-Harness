"""DREAM-832: a turn whose end-of-turn check raised points is a finished turn, not a failed one.

The owner, 2026-12-02: [feedback]. The provider had answered normally all
day. Four turns ended with the page check's points (`verification_findings`); each was recorded as "error", so the
next turn opened with "The prior chat turn ended as error. Inspect existing effects" and the model reported a
timeout that never happened. The result event itself still says is_error: a loop or a helper must not accept unmet checks
(tests/test_delivery_review_result.py). What changes is the turn's own record and its outcome label."""
import json

import pytest

from dream.core.backends.base import Event
from dream.core.chat_recovery import parse_last_ordinary_chat_status
from test_chat_recovery import EventBackend, chat_engine
from test_engine_profile_task import task_engine  # noqa: F401 -- the fixture


def statuses(store, session="chat"):
    return [json.loads(turn["content"]) for turn in store.session_turns(session) if turn["role"] == "turn_status"]


@pytest.mark.parametrize("subtype", ["verification_findings", "verification_unverified"])
async def test_a_checked_turn_with_points_is_recorded_as_finished(tmp_path, subtype):
    review = {"status": "needs_attention", "path": "page.html", "summary": "A label contradicts the table."}
    engine, store = chat_engine(tmp_path, [
        Event("assistant_done", "The page is built."),
        Event("system", "verifier: findings on page.html — review did not pass; they open your next turn."),
        Event("result", {"is_error": True, "subtype": subtype, "delivery_review": review})])
    events = [event async for event in engine.ask_chat("Build the page.")]
    assert events[-1].data["is_error"] is True and events[-1].data["subtype"] == subtype      # the result is as it was
    rows = statuses(store)
    assert [row["state"] for row in rows] == ["started", "success"] and rows[-1]["needs_inspection"] is False
    assert "ended as error" not in rows[-1]["explanation"]
    numbered = [{**turn, "id": n} for n, turn in enumerate(store.session_turns("chat"), 1)]
    recovery = parse_last_ordinary_chat_status(list(reversed(numbered)))      # newest first, as the reader is given them
    assert recovery.state == "success" and recovery.needs_inspection is False
    store.close()


@pytest.mark.parametrize(("events", "state"), [
    ([Event("result", {"is_error": True, "subtype": "error"})], "error"),
    ([Event("result", {"is_error": True, "subtype": "tool_round_limit"})], "error"),
    ([Event("result", {"is_error": True, "subtype": "length"})], "incomplete"),
    # something did fail in the turn, and the check also raised points: still a failed turn
    ([Event("error", "provider refused"), Event("result", {"is_error": True, "subtype": "verification_findings"})], "error"),
])
async def test_a_turn_that_really_failed_is_still_recorded_as_failed(tmp_path, events, state):
    engine, store = chat_engine(tmp_path, events)
    [event async for event in engine.ask_chat("request")]
    rows = statuses(store)
    assert rows[-1]["state"] == state and rows[-1]["needs_inspection"] is True
    store.close()


async def test_the_real_engine_labels_the_turn_completed_and_keeps_the_points(task_engine):  # noqa: F811
    engine, _, _ = await task_engine(control="false_done", history=False)
    points = "verifier: findings on page.html — review did not pass; they open your next turn."
    engine.backend = EventBackend([
        Event("assistant_done", "Built."), Event("system", points),
        Event("result", {"is_error": True, "subtype": "verification_findings",
                         "delivery_review": {"status": "needs_attention", "path": "page.html", "summary": "x"}})])
    events = [event async for event in engine.ask_chat("Build the page.")]
    result = next(e for e in events if e.kind == "result")
    assert result.data["stats"]["timing"]["outcome"] == "completed"
    assert any(e.kind == "system" and e.data == points for e in events)
    assert not any(e.kind == "system" and "Turn incomplete" in str(e.data) for e in events)
    rows = statuses(engine.store, engine.session_id)
    assert [row["state"] for row in rows] == ["started", "success"]


async def test_the_real_engine_still_labels_a_failed_turn_an_error(task_engine):  # noqa: F811
    engine, _, _ = await task_engine(control="false_done", history=False)
    engine.backend = EventBackend([Event("result", {"is_error": True, "subtype": "error"})])
    events = [event async for event in engine.ask_chat("request")]
    assert next(e for e in events if e.kind == "result").data["stats"]["timing"]["outcome"] == "error"
    assert statuses(engine.store, engine.session_id)[-1]["state"] == "error"
