"""Bots (DREAM-300, B4): the pure half of the page protocol, child events to the page's messages (the shapes
dream/bots/static/bots.js reads), the display strings, the status rule, the narration rule, redaction and the two
page-parity helpers. No I/O, no host, no process, no model."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from dream.bots.events import (RESULT_CAP, Mapper, day_label, display_time, fit_level, redact, status_after,
                               with_line)
from dream.core.worker_evidence import REDACTED


class Host:
    """What the host does with feed(): a new row (no id) gets e<n> on that very dict; rows come back in order."""

    def __init__(self, unattended=False):
        self.unattended = unattended
        self.mapper = Mapper("Scout", lambda: self.unattended)
        self.rows: list[dict] = []
        self.n = 0

    def feed(self, kind, data=None) -> list[dict]:
        out = self.mapper.feed(kind, data)
        for row in out:
            if "id" not in row:
                self.n += 1
                row["id"] = f"e{self.n}"
                self.rows.append(row)
        return out


def permission(identifier="p1", **extra):
    return {"id": identifier, "tool": "run_bash", "input": {"command": "ls work/"}, "reason": "Run a command",
            "choices": {"y": "Run once", "n": "Deny", "a": "Always allow this command (session)"}, **extra}


@pytest.fixture
def chicago(monkeypatch):
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    yield
    monkeypatch.delenv("TZ", raising=False)
    time.tzset()


def test_text_streams_into_one_bubble_and_the_done_text_wins():
    h = Host()
    first = h.feed("turn_start", {})
    assert first == []
    rows = h.feed("text_delta", "Hel")
    assert len(rows) == 1 and rows[0]["t"] == "msg" and rows[0]["who"] == "bot" and rows[0]["text"] == "Hel"
    bubble = rows[0]
    assert h.feed("text_delta", "lo") == [bubble] and bubble["text"] == "Hello" and bubble["id"] == "e1"
    assert h.feed("assistant_done", "Hello, there.") == [bubble] and bubble["text"] == "Hello, there."
    assert h.feed("result", {"is_error": False}) == []
    assert h.feed("turn_end", {}) == []
    assert h.rows == [bubble]
    # whitespace-only deltas make no bubble; a blank done text posts nothing
    assert h.feed("turn_start", {}) == [] and h.feed("text_delta", "\n ") == [] and h.feed("assistant_done", "  ") == []
    assert h.feed("turn_end", {}) == [] and len(h.rows) == 1
    # the owner's own words and thinking never come from here
    assert h.feed("user", "hi") == [] and h.feed("thinking_delta", "hmm") == [] and h.feed("system", "note") == []


def test_tool_rows_fill_their_result_under_the_cap():
    h = Host()
    h.feed("turn_start", {})
    rows = h.feed("tool_use", {"id": "t1", "name": "read_file", "input": {"path": "files/Ideal Client.md"}})
    assert len(rows) == 1
    tool = rows[0]
    assert tool["t"] == "tool" and tool["text"] == "Read" and tool["arg"] == "files/Ideal Client.md"
    assert json.loads(tool["input"]) == {"path": "files/Ideal Client.md"} and "result" not in tool
    big = "row " * (RESULT_CAP // 4 + 2_000)      # spaced: a long unbroken run would be redacted as a key blob
    assert h.feed("tool_result", {"id": "t1", "content": big, "is_error": False}) == [tool]
    assert len(tool["result"]) <= RESULT_CAP and tool["result"].startswith("row row ") and tool["result"].endswith("(cut)")
    # a result for a call this turn never saw changes nothing; content blocks flatten to their text
    assert h.feed("tool_result", {"id": "nope", "content": "x"}) == []
    rows = h.feed("tool_use", {"id": "t2", "name": "mcp__github__list_issues", "input": {"repo": "a/b"}})
    assert rows[0]["text"] == "Used list issues" and rows[0]["arg"] == "a/b"
    h.feed("tool_result", {"id": "t2", "content": [{"type": "text", "text": "3 open"}]})
    assert rows[0]["result"] == "3 open"
    rows = h.feed("tool_use", {"id": "t3", "name": "run_bash", "input": {"command": "ls\n-la"}})
    assert rows[0]["text"] == "Ran a command" and rows[0]["arg"] == "ls"   # the first line only


def test_tool_activity_requires_a_matching_receipt_and_keeps_canonical_name():
    h = Host()
    h.feed("turn_start", {})
    read = h.feed("tool_use", {"id": "a", "name": "mcp__repo__read_file", "input": {}})[0]
    write = h.feed("tool_use", {"id": "b", "name": "write_file", "input": {}})[0]
    assert read["tool_name"] == "mcp__repo__read_file"
    assert read["status"] == write["status"] == "running"
    assert h.feed("tool_result", {"id": "missing", "content": "done"}) == []
    assert read["status"] == write["status"] == "running"
    assert h.feed("tool_result", {"id": "b", "content": "", "isError": True}) == [write]
    assert write["status"] == "failed" and write["failed"] is True
    assert h.feed("tool_result", {"id": "a", "content": ""}) == [read]
    assert read["status"] == "completed" and read["result"] == ""
    h.feed("turn_end", {})
    assert read["status"] == "completed" and write["status"] == "failed"


@pytest.mark.parametrize("ending,expected", [
    ("normal", "unknown"), ("error", "unknown"), ("result_error", "unknown"),
    ("stop", "interrupted"), ("interrupted", "interrupted"), ("new_turn", "unknown"),
])
def test_unresolved_tool_activity_is_settled_without_inventing_results(ending, expected):
    h = Host()
    h.feed("turn_start", {})
    pending = [h.feed("tool_use", {"id": str(i), "name": "run_bash", "input": {}})[0] for i in range(2)]
    if ending == "stop":
        h.mapper.stopped()
    kind, data = {
        "normal": ("turn_end", {}), "stop": ("turn_end", {}),
        "interrupted": ("turn_end", {"interrupted": True}),
        "error": ("error", "Connection lost"), "result_error": ("result", {"is_error": True}),
        "new_turn": ("turn_start", {}),
    }[ending]
    changed = h.feed(kind, data)
    assert all(any(row is tool for row in changed) for tool in pending)
    assert all(tool["status"] == expected and "result" not in tool for tool in pending)
    assert h.feed("tool_result", {"id": "0", "content": "late"}) == []
    assert not any(row["t"] == "tool" for row in h.feed("turn_end", {}))


def test_anonymous_and_duplicate_tool_ids_do_not_leave_running_history():
    h = Host()
    h.feed("turn_start", {})
    anonymous = h.feed("tool_use", {"name": "read_file", "input": {}})[0]
    first = h.feed("tool_use", {"id": "same", "name": "read_file", "input": {}})[-1]
    changes = h.feed("tool_use", {"id": "same", "name": "write_file", "input": {}})
    second = changes[-1]
    assert first in changes and first["status"] == "unknown"
    assert h.feed("tool_result", {"id": "same", "content": "ok"}) == [second]
    assert second["status"] == "completed"
    changed = h.feed("turn_end", {})
    assert anonymous in changed and anonymous["status"] == "unknown"


def test_tool_name_metadata_remains_optional_bounded_and_redacted():
    h = Host()
    h.feed("turn_start", {})
    for name in (None, {}, ""):
        row = h.feed("tool_use", {"name": name})[-1]
        assert "tool_name" not in row and row["status"] == "running"
    row = h.feed("tool_use", {"name": "token=secret123 read_file"})[-1]
    assert "secret123" not in row["tool_name"] and REDACTED in row["tool_name"]
    row = h.feed("tool_use", {"name": "ordinary tool " * 100})[-1]
    assert len(row["tool_name"]) <= 256


def test_idless_result_retires_correlation_without_changing_completed_history():
    h = Host()
    h.feed("turn_start", {})
    first = h.feed("tool_use", {"id": "same", "name": "read_file"})[0]
    assert h.feed("tool_result", {"content": "ok"}) == [first]
    assert h.feed("tool_result", {"id": "same", "content": "late", "is_error": True}) == []
    second = h.feed("tool_use", {"id": "same", "name": "read_file"})[0]
    assert second is not first and first["status"] == "completed"


def test_approval_cards_attended_and_unattended():
    h = Host()
    rows = h.feed("permission", permission())
    assert len(rows) == 1
    card = rows[0]
    assert card["t"] == "approval" and card["state"] == "pending" and card["child_id"] == "p1"
    assert card["actions"] == ["allow", "always", "deny"] and "from" not in card
    assert card["tool"] == "Run a command" and card["command"] == "ls work/" and card["detail"] == "Run a command"
    # the keys the child offers decide the buttons: no 'a' means no Always allow
    only = h.feed("permission", permission("p2", choices={"y": "Allow once", "n": "Deny"}))[0]
    assert only["actions"] == ["allow", "deny"] and "from" not in only
    # a routine's turn: Always allow is never offered, whatever the child offers
    h.unattended = True
    routine = h.feed("permission", permission("p3"))[0]
    assert routine["actions"] == ["allow", "deny"] and routine["from"] == "routine"
    # a tool without a command shows its path
    h.unattended = False
    edit = h.feed("permission", permission("p4", tool="write_file", input={"path": "work/a.txt", "content": "x"},
                                           reason="Allow file edit"))[0]
    assert edit["tool"] == "Write a file" and edit["command"] == "work/a.txt" and edit["detail"] == "Allow file edit"


def test_a_replayed_permission_frame_updates_the_card_never_a_second_one():
    h = Host()
    card = h.feed("permission", permission())[0]
    assert h.feed("permission", permission()) == []          # the replay on reconnect (M2): nothing changed
    changed = h.feed("permission", permission(reason="Run a command in work/"))
    assert changed == [card] and card["detail"] == "Run a command in work/" and len(h.rows) == 1
    assert h.feed("permission_done", {"id": "p1"}) == [card] and card["state"] == "Closed"
    assert h.feed("permission_done", {"id": "p1"}) == []     # no longer pending: nothing to close
    # a card the host answered keeps the host's state when the child reports it done
    other = h.feed("permission", permission("p2"))[0]
    other["state"] = "Allowed once"
    h.mapper.close_approval("p2")
    assert h.feed("permission_done", {"id": "p2"}) == [] and other["state"] == "Allowed once"
    # after the done, the same id again is a fresh request (a new card)
    again = h.feed("permission", permission("p2"))
    assert len(again) == 1 and again[0] is not other and again[0]["state"] == "pending"


def test_a_form_makes_one_choice_per_question_and_a_freeform_question_a_line():
    h = Host()
    form = {"title": "Quick questions", "questions": [
        {"id": "q1", "kind": "text-options", "title": "Which list?", "options": ["Main", "New"], "multi": False},
        {"id": "q2", "kind": "text-options", "title": "Tone?", "options": ["Plain", "Warm"], "multi": True}]}
    rows = h.feed("studio", {"op": "ask", "form": form})
    assert [r["t"] for r in rows] == ["choice", "choice"]
    one, two = rows
    assert one["q"] == "Which list?" and one["options"] == ["Main", "New"] and one["picked"] is None
    assert one["child_form"]["title"] == "Quick questions" and one["child_form"]["id"] == "q1"
    assert two["child_form"]["id"] == "q2" and one["child_form"]["form"] == two["child_form"]["form"]
    # a form of two questions is answered when both are picked, else held
    assert h.mapper.answer(one, "Main") is None
    assert h.mapper.answer(two, "Warm") == {"title": "Quick questions", "answers": {"q1": "Main", "q2": "Warm"}}
    assert h.mapper.answer(two, "Plain") is None             # a form already answered takes nothing more
    # a question without options: a line, and the owner's next message answers it (M3)
    assert h.mapper.pending_freeform is None
    rows = h.feed("studio", {"op": "ask", "form": {"title": "Ranking", "questions": [
        {"id": "q1", "kind": "freeform", "title": "Rank the leads", "subtitle": "Rank in order, most important first: A · B"}]}})
    assert len(rows) == 1 and rows[0]["t"] == "line"
    assert rows[0]["text"] == "Rank the leads: answer in the message box (Rank in order, most important first: A · B)"
    assert h.mapper.pending_freeform is not None
    assert h.mapper.answer_text("B then A") == {"title": "Ranking", "answers": {"q1": "B then A"}}
    assert h.mapper.pending_freeform is None and h.mapper.answer_text("more") is None
    # a form the page cannot show (no questions) makes nothing; the other studio ops are the page's own
    assert h.feed("studio", {"op": "ask", "form": {"title": "x", "questions": []}}) == []
    assert h.feed("studio", {"op": "show", "html": "<b>"}) == []


def test_memory_proposal_error_and_result_cards():
    h = Host()
    h.feed("turn_start", {})
    memory = h.feed("studio", {"op": "bot_memory", "text": "Lists use the template."})
    assert memory == [{"t": "memory", "text": "Lists use the template.", "id": "e1"}]
    proposal = h.feed("studio", {"op": "bot_proposal", "heading": "How you work", "line": "Skip chains."})
    assert proposal == [{"t": "proposal", "heading": "How you work", "line": "Skip chains.", "state": "pending", "id": "e2"}]
    failed = h.feed("error", "The model refused the request")
    assert failed == [{"t": "failed", "text": "Stopped: The model refused the request", "id": "e3"}]
    # the result that follows an error is the same failure: one card, not two
    assert h.feed("result", {"is_error": True, "subtype": "request_failed"}) == []
    assert h.feed("turn_end", {}) == []
    # a failed result on its own makes the card, from its failure text
    h.feed("turn_start", {})
    alone = h.feed("result", {"is_error": True, "subtype": "context_overflow",
                              "failure": {"message": "The conversation is too long"}})
    assert alone == [{"t": "failed", "text": "Stopped: The conversation is too long", "id": "e4"}]
    h.feed("turn_start", {})
    assert h.feed("result", {"is_error": True, "subtype": "run_budget"})[0]["text"] == "Stopped: run budget"
    h.feed("turn_start", {})
    assert h.feed("error", {"message": "boom"})[0]["text"] == "Stopped: boom"


def test_status_after():
    assert status_after("turn_start", False) == "working"
    assert status_after("turn_end", False) == "idle" and status_after("turn_end", True) == "needs"
    assert status_after("result", False) == "idle" and status_after("result", True) == "needs"
    assert status_after("error", False) == "failed" and status_after("error", True) == "failed"
    assert status_after("text_delta", False) is None and status_after("hello", True) is None


def test_display_time_and_day_label_across_midnight(chicago):
    now = datetime(2026, 10, 16, 0, 10, tzinfo=timezone.utc).astimezone()        # 15 Oct, 7:10 PM in Chicago
    assert display_time(datetime(2026, 10, 15, 14, 2, tzinfo=timezone.utc)) == "9:02 AM"
    assert display_time(datetime(2026, 10, 15, 0, 5, tzinfo=timezone.utc)) == "7:05 PM"   # the evening before, locally
    assert display_time(datetime(2026, 10, 16, 5, 0, tzinfo=timezone.utc)) == "12:00 AM"
    assert day_label(datetime(2026, 10, 16, 0, 5, tzinfo=timezone.utc), now) == "Today"     # 7:05 PM local, same day
    assert day_label(datetime(2026, 10, 15, 4, 59, tzinfo=timezone.utc), now) == "Yesterday"  # 11:59 PM local on the 14th
    assert day_label(datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc), now) == "Tuesday"
    assert day_label(datetime(2026, 10, 6, 15, 0, tzinfo=timezone.utc), now) == "Oct 6"
    assert day_label(datetime(2025, 12, 31, 15, 0, tzinfo=timezone.utc), now) == "Dec 31, 2025"
    # just after local midnight the same moment is Yesterday
    later = datetime(2026, 10, 16, 5, 1, tzinfo=timezone.utc).astimezone()                  # 16 Oct, 12:01 AM in Chicago
    assert day_label(datetime(2026, 10, 16, 4, 59, tzinfo=timezone.utc), later) == "Yesterday"
    assert day_label(datetime(2026, 10, 16, 5, 0, tzinfo=timezone.utc), later) == "Today"


def test_mapper_redacts_secrets_and_urls():
    h = Host()
    h.feed("turn_start", {})
    command = "curl -H 'Authorization: token abc123def456' https://u:p@x.test/a?k=v"
    tool = h.feed("tool_use", {"id": "t1", "name": "run_bash", "input": {"command": command}})[0]
    assert REDACTED in tool["arg"] and "https://x.test/a" in tool["arg"]
    assert "abc123def456" not in tool["arg"] and "u:p@" not in tool["arg"] and "k=v" not in tool["arg"]
    assert REDACTED in tool["input"] and "abc123def456" not in tool["input"] and "https://x.test/a" in tool["input"]
    h.feed("tool_result", {"id": "t1", "content": "export API_KEY=sk-live-0123456789abcdef and password=hunter22"})
    assert "sk-live-0123456789abcdef" not in tool["result"] and "hunter22" not in tool["result"] and REDACTED in tool["result"]
    card = h.feed("permission", permission(input={"command": command}))[0]
    assert REDACTED in card["command"] and "abc123def456" not in card["command"] and "https://x.test/a" in card["command"]
    assert card["command"].startswith("curl -H 'Authorization: token ")   # the shape stays: the owner sees what runs
    failed = h.feed("error", "401 from https://u:p@x.test/a?k=v with token=abcd1234")[0]
    assert failed["text"] == f"Stopped: 401 from https://x.test/a with token={REDACTED}"
    bubble = h.feed("assistant_done", "Use password: hunter22 at https://a:b@h.test/p?q=1#f")[0]
    assert bubble["text"] == f"Use password: {REDACTED} at https://h.test/p"
    # the function itself, and what it leaves alone
    assert redact("plain words and https://x.test/path") == "plain words and https://x.test/path"
    assert redact("https://u:p@x.test/a?k=v") == "https://x.test/a"
    assert redact("") == ""


def test_narration_becomes_a_line_and_no_empty_bubble():
    h = Host()
    h.feed("turn_start", {})
    narration = h.feed("text_delta", "Let me look")[0]
    rows = h.feed("tool_use", {"id": "t1", "name": "web_search", "input": {"query": "cafés Springfield"}})
    assert [r["t"] for r in rows] == ["line", "tool"] and rows[0] is narration
    assert narration == {"t": "line", "text": "Let me look", "id": "e1"} and narration["id"] == "e1"
    h.feed("tool_result", {"id": "t1", "content": "12 results"})
    reply = h.feed("assistant_done", "Done: 3 leads")[0]
    assert reply["t"] == "msg" and reply["text"] == "Done: 3 leads" and reply["id"] != narration["id"]
    assert h.feed("result", {}) == [] and h.feed("turn_end", {}) == []
    assert [(r["t"], r.get("text")) for r in h.rows] == [("line", "Let me look"), ("tool", "Searched the web"), ("msg", "Done: 3 leads")]
    # a done narration (text, then tools) is a line too, trimmed to 300 characters
    h.feed("turn_start", {})
    long = h.feed("assistant_done", "word " * 100)[0]
    h.feed("tool_use", {"id": "t2", "name": "read_file", "input": {"path": "a"}})
    assert long["t"] == "line" and len(long["text"]) == 300 and long["text"].startswith("word word")
    h.feed("tool_result", {"id": "t2", "content": "a"})
    # tools and no text: the turn is shown as finished without a reply, not as nothing
    assert h.feed("turn_end", {}) == [{"t": "line", "text": "Finished without a reply.", "id": h.rows[-1]["id"]}]
    # an interrupted turn does not say so, nor does a failed one, nor one that had no tools
    h.feed("turn_start", {})
    stopped = h.feed("tool_use", {"id": "t3", "name": "run_bash", "input": {"command": "sleep 9"}})[0]
    h.mapper.stopped()
    assert h.feed("turn_end", {}) == [stopped] and stopped["status"] == "interrupted"
    h.feed("turn_start", {})
    h.feed("tool_use", {"id": "t4", "name": "run_bash", "input": {"command": "false"}})
    h.feed("error", "exit 1")
    assert h.feed("result", {"is_error": True}) == [] and h.feed("turn_end", {}) == []
    h.feed("turn_start", {})
    assert h.feed("turn_end", {}) == []
    # a bubble interrupted mid-stream is kept as it is, and emitted once more so the host can keep it
    h.feed("turn_start", {})
    partial = h.feed("text_delta", "Half a")[0]
    h.mapper.stopped()
    assert h.feed("turn_end", {}) == [partial] and partial["t"] == "msg" and partial["text"] == "Half a"


def test_fit_level_and_with_line_match_the_page():
    five = ["low", "medium", "high", "xhigh", "max"]
    assert fit_level("high", five) == "high"
    assert fit_level("max", five[:4]) == "xhigh"            # the nearest level below
    assert fit_level("low", ["medium", "high"]) == "medium"   # nothing below: the first the model takes
    assert fit_level("high", []) is None and fit_level(None, five) is None
    text = "# Scout\n\n## How you work\n- Use the template.\n\n## Never\n- Never contact anyone.\n"
    assert with_line(text, "How you work", "Skip chains.") == (
        "# Scout\n\n## How you work\n- Use the template.\n- Skip chains.\n\n## Never\n- Never contact anyone.\n")
    assert with_line(text, "Missing", "A line.") == text + "- A line.\n"
    assert with_line("# Scout", "Missing", "A line.") == "# Scout\n- A line.\n"
    assert with_line("", "Missing", "A line.") == "\n- A line.\n"


def test_cancelled_result_receipt_remains_interrupted_not_failed():
    h = Host()
    h.feed('turn_start', {})
    row = h.feed('tool_use', {'id': 'cancel', 'name': 'run_bash', 'input': {}})[0]
    h.feed('tool_result', {'id': 'cancel', 'status': 'interrupted', 'is_error': True,
                         'content': 'Tool interrupted; outcome may be unknown.'})
    assert row['status'] == 'interrupted'
    assert row['failed'] is True  # Legacy visibility treats interrupted results as needing review.
    assert row not in h.mapper._pending_tools.values()


def test_fit_level_preserves_explicit_ultra_and_refits_only_when_unsupported():
    assert fit_level('ultra', ['high', 'ultra']) == 'ultra'
    assert fit_level('ultra', ['low', 'high']) == 'high'
    assert fit_level('ultra', []) is None
