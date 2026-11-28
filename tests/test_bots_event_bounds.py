"""Bounded page event state under long output and incomplete provider event streams."""
from __future__ import annotations

import pytest

from dream.bots.events import Mapper


TEXT_LIMIT = 1024 * 1024
PENDING_LIMIT = 128


def mapper():
    return Mapper("Fixture", lambda: False)


def visible_failure(rows):
    return any(row.get("t") == "failed" and row.get("text", "").strip() for row in rows)


def permission(identifier):
    return {"id": identifier, "tool": "run_bash", "input": {"command": "echo fixture"},
            "choices": {"y": "Allow", "n": "Deny"}}


def ask(identifier):
    return {"op": "ask", "form": {"title": f"Question {identifier}", "questions": [
        {"id": "q", "title": "Continue?", "options": ["Yes", "No"]}]}}


@pytest.mark.parametrize("event", ["text_delta", "assistant_done"])
def test_oversized_reply_has_bounded_storage_and_visible_truncation(event):
    subject = mapper()
    subject.feed("turn_start", {})
    # Spaces keep the ordinary prose from looking like a long credential blob.
    chunk = "ordinary reply " * 10_000
    if event == "text_delta":
        for _ in range(12):
            rows = subject.feed(event, chunk)
    else:
        rows = subject.feed(event, chunk * 12)
    assert rows and rows[-1]["t"] == "msg"
    row = rows[-1]
    assert len(subject._text) <= TEXT_LIMIT
    assert len(row["text"]) <= TEXT_LIMIT
    assert "cut" in row["text"][-100:].lower() or "truncat" in row["text"][-100:].lower()
    row["id"] = "fixture-message"
    subject.feed("text_delta", " another fragment")
    assert subject._msg is row and row["id"] == "fixture-message"
    assert len(row["text"]) <= TEXT_LIMIT
    assert "cut" in row["text"][-100:].lower() or "truncat" in row["text"][-100:].lower()
    subject.feed("turn_end", {})
    subject.feed("turn_start", {})
    next_rows = subject.feed("assistant_done", "Normal next reply.")
    assert next_rows[0]["text"] == "Normal next reply."


def test_new_turn_discards_unmatched_tool_correlations_without_losing_pending_owner_cards():
    subject = mapper()
    subject.feed("turn_start", {})
    approval = subject.feed("permission", permission("pending"))[0]
    choice = subject.feed("studio", ask("pending"))[0]
    old_tool = subject.feed("tool_use", {"id": "orphan", "name": "read_file", "input": {"path": "fixture"}})[0]
    # A provider interruption can omit turn_end before the host starts another.
    for turn in range(200):
        subject.feed("turn_start", {})
        subject.feed("tool_use", {"id": f"call-{turn}", "name": "read_file", "input": {}})
        assert len(subject._tools) <= 1
    assert subject.feed("tool_result", {"id": "orphan", "content": "late result"}) == []
    assert "result" not in old_tool
    assert subject.approvals["pending"] is approval and approval["state"] == "pending"
    assert subject.answer(choice, "Yes") == {"title": "Question pending", "answers": {"q": "Yes"}}
    assert subject.feed("permission_done", {"id": "pending"}) == [approval]


def test_pending_tool_results_are_bounded_even_without_turn_end():
    subject = mapper()
    subject.feed("turn_start", {})
    notices = []
    for index in range(160):
        notices.extend(subject.feed("tool_use", {"id": f"call-{index}", "name": "read_file", "input": {}}))
    assert len(subject._tools) <= PENDING_LIMIT
    assert visible_failure(notices), "discarded or rejected tool correlation needs a visible explanation"
    subject.feed("turn_end", {})
    assert not subject._tools and subject._last_tool is None


@pytest.mark.parametrize("kind", ["permission", "form"])
def test_pending_owner_requests_remain_answerable_when_capacity_is_reached(kind):
    subject = mapper()
    subject.feed("turn_start", {})
    first = None
    notices = []
    for index in range(160):
        rows = subject.feed("permission", permission(str(index))) if kind == "permission" else subject.feed("studio", ask(index))
        if first is None:
            first = rows[0]
        notices.extend(rows)
    retained = subject.approvals if kind == "permission" else subject.forms
    assert len(retained) <= PENDING_LIMIT
    assert visible_failure(notices), "overflow must not silently lose an unanswered owner request"
    if kind == "permission":
        assert subject.approvals["0"] is first and first["state"] == "pending"
        assert subject.feed("permission_done", {"id": "0"}) == [first]
        assert first["state"] == "Closed"
    else:
        assert subject.answer(first, "Yes") == {"title": "Question 0", "answers": {"q": "Yes"}}


@pytest.mark.parametrize("oversized", ["questions", "options", "text"])
def test_oversized_form_is_refused_before_any_partial_pending_state_is_created(oversized):
    subject = mapper()
    pending = subject.feed("studio", ask("existing"))[0]
    original_keys = set(subject.forms)
    question = {"id": "q", "title": "Continue?", "options": ["Yes", "No"]}
    questions = [question]
    if oversized == "questions":
        questions = [dict(question, id=f"q{index}") for index in range(300)]
    elif oversized == "options":
        question["options"] = [f"Option {index}" for index in range(300)]
    else:
        question["title"] = "ordinary question " * 100_000
    rows = subject.feed("studio", {"op": "ask", "form": {"title": "Oversized", "questions": questions}})
    assert visible_failure(rows)
    assert set(subject.forms) == original_keys
    assert not any(row.get("t") == "choice" for row in rows)
    assert subject.answer(pending, "No") == {"title": "Question existing", "answers": {"q": "No"}}
