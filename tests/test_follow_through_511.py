"""DREAM-511: in the owner's chat a turn that ends early is asked to carry on, a bounded number of times.

The owner's runtime logs: 26% of completed Codex turns used no tool and said under 250 tokens (19% straight after a
turn that did real work), and nothing in the harness noticed -- the turn ended as an ordinary success and the owner
typed "continue" by hand. The logged session 20261118-181245-1712 went from working to prose-only after one failed
tool call and stayed there for a dozen turns.
"""
from __future__ import annotations

import json

import pytest

from dream.core import turn_origin
from dream.core.backends import openai_compat
from test_cache_friendly_head import tool
from test_length_continuation import _chat_backend
from test_schema_deferral import _sse, _text_round, _tool_round

pytestmark = pytest.mark.asyncio


def _chat(tmp_path, rounds, tools=(), **flags):
    rows, receipts = [], []
    backend = _chat_backend(tmp_path, rounds, rows, receipts, tools=tools)
    backend.follow_through = flags.pop("follow_through", True)
    for name, value in flags.items():
        setattr(backend, name, value)
    return backend, rows


def _failing(name):
    async def handler(args):
        return {"content": [{"type": "text", "text": "No such file or directory"}], "is_error": True}
    made = tool(name)
    made.handler = handler
    return made


def _notes(backend):
    """Dream's follow-through notes as the model received them (every note is followed by a request)."""
    return [str(message.get("content")) for message in backend._client.payloads[-1]["messages"]
            if str(message.get("content") or "").startswith("[Dream] Your turn ended")]


def _events(path):
    return [e for e in map(json.loads, path.read_text().splitlines()) if e["event"] == "follow_through"] \
        if path.exists() else []


async def test_an_empty_reply_after_tool_work_is_followed_through(tmp_path):
    backend, rows = _chat(tmp_path, [_tool_round("probe"), _text_round(""), _text_round("Checked: all three pass.")],
                          tools=[tool("probe", "probe ok")])
    events = [ev async for ev in backend.ask("Check the build")]
    assert events[-1].data["subtype"] == "success" and not any(e.kind == "error" for e in events)
    assert len(backend._client.payloads) == 3
    assert _notes(backend) == ["[Dream] Your turn ended without a reply. If the task is finished, say what is done in "
                               "one or two lines and stop. If you are blocked, say exactly what blocks you. Otherwise "
                               "make the next tool call now."]
    assert [e.data for e in events if e.kind == "assistant_done"] == ["Checked: all three pass."]
    # It is Dream's note in the transcript and in the runtime log, never the owner's words.
    assert [row["tool_name"] for row in rows if row["content"].startswith("[Dream] Your turn ended")] == [turn_origin.CONTINUE]
    assert [(e["attempt"], e["reason"]) for e in _events(tmp_path / "runtime.jsonl")] == [(1, "without a reply")]
    assert any(e.kind == "system" and "automatic follow-through 1 of 2" in e.data for e in events)


async def test_words_about_the_next_step_and_then_nothing_are_followed_through(tmp_path):
    backend, _ = _chat(tmp_path, [_text_round("I found the cause. Now I'll update the parser."),
                                  _tool_round("probe"), _text_round("Parser updated and verified.")],
                       tools=[tool("probe", "probe ok")])
    events = [ev async for ev in backend.ask("Fix the parser")]
    assert events[-1].data["subtype"] == "success"
    assert len(_notes(backend)) == 1 and "after saying what you would do next" in _notes(backend)[0]


async def test_a_stop_right_after_a_failed_tool_call_is_followed_through(tmp_path):
    backend, _ = _chat(tmp_path, [_tool_round("read_thing"), _text_round("The file was not there."),
                                  _text_round("It lives under src/; nothing else to do.")],
                       tools=[_failing("read_thing")])
    events = [ev async for ev in backend.ask("Read the config")]
    assert events[-1].data["subtype"] == "success"
    assert len(_notes(backend)) == 1 and "right after a failed tool call" in _notes(backend)[0]


async def test_a_second_follow_through_needs_a_tool_call_since_the_first(tmp_path):
    # Announce, nudge, announce again with no call in between: asking a second time would only repeat it.
    backend, _ = _chat(tmp_path, [_text_round("Now I'll update the parser."), _text_round("Next, I'll update the parser."),
                                  _text_round("unreached")], tools=[tool("probe", "probe ok")])
    events = [ev async for ev in backend.ask("Fix the parser")]
    assert len(backend._client.payloads) == 2 and len(_notes(backend)) == 1
    assert events[-1].data["subtype"] == "success"


async def test_at_most_two_follow_throughs_per_owner_message(tmp_path):
    backend, _ = _chat(tmp_path, [_text_round("Now I'll check the logs."), _tool_round("probe"),
                                  _text_round("Next, I'll check the config."), _tool_round("probe", '{"n": 2}'),
                                  _text_round("Then I'll check the tests."), _text_round("unreached")],
                       tools=[tool("probe", "probe ok")])
    [ev async for ev in backend.ask("Investigate")]
    assert len(_notes(backend)) == 2 and len(backend._client.payloads) == 5


@pytest.mark.parametrize("reply", [
    "Which of the two parsers do you mean?",                       # it asked the owner
    "Done: the parser is fixed and the tests pass.",               # it finished
    "Fixed. Want me to add tests as well?",                        # an offer is the owner's to accept
    "Fixed. If you'd like, I'll add tests next.",
    "All set. Let me know if anything else is needed.",
])
async def test_a_turn_that_finished_or_asked_is_left_alone(tmp_path, reply):
    backend, _ = _chat(tmp_path, [_tool_round("probe"), _text_round(reply), _text_round("unreached")],
                       tools=[tool("probe", "probe ok")])
    events = [ev async for ev in backend.ask("Fix the parser")]
    assert len(backend._client.payloads) == 2 and not _notes(backend)
    assert events[-1].data["subtype"] == "success"


@pytest.mark.parametrize("flags", [{"follow_through": False}, {"tool_scope": frozenset({"probe"})}])
async def test_not_outside_the_owners_ordinary_chat(tmp_path, flags):
    backend, _ = _chat(tmp_path, [_text_round("Now I'll update the parser."), _text_round("unreached")],
                       tools=[tool("probe", "probe ok")], **flags)
    [ev async for ev in backend.ask("Fix the parser")]
    assert len(backend._client.payloads) == 1


async def test_the_switch_turns_it_off(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_FOLLOW_THROUGH", "0")
    backend, _ = _chat(tmp_path, [_text_round("Now I'll update the parser."), _text_round("unreached")])
    [ev async for ev in backend.ask("Fix the parser")]
    assert len(backend._client.payloads) == 1


async def test_a_refused_permission_is_never_pushed_past(tmp_path):
    backend, _ = _chat(tmp_path, [_tool_round("probe"), _text_round("Now I'll try another way."), _text_round("unreached")],
                       tools=[tool("probe", "probe ok")])
    async def refuse(name, args):
        return False
    backend.permission_cb = refuse
    backend.ask_tools = {"probe"}
    [ev async for ev in backend.ask("Do it")]
    assert len(backend._client.payloads) == 2 and not _notes(backend)


async def test_an_empty_reply_with_nothing_done_is_not_reported_as_success(tmp_path):
    backend, _ = _chat(tmp_path, [_text_round(""), _text_round(""), _text_round("unreached")])
    events = [ev async for ev in backend.ask("Hello?")]
    # One follow-through (a second needs a tool call since the first), then the truth: nothing was said or done.
    assert len(backend._client.payloads) == 2
    assert events[-1].data["subtype"] == "empty_reply" and events[-1].data["is_error"]
    assert any(e.kind == "error" and "empty reply" in e.data for e in events)


async def test_the_closing_words_rule():
    announced = openai_compat._announced_next_step
    assert announced("I found it. Now I'll update the parser.")
    assert announced("Let me check the HTML controls before editing.")
    assert announced("The plan:\n1. read\n2. patch\nStarting with the reader:")
    assert announced("I’m going to rerun the failing test")
    assert not announced("Let me know if you want anything else.")
    assert not announced("I updated the parser and the tests pass.")
    assert not announced("Should I also update the docs?")
    assert not announced("Done. If you want, I'll add tests.")
    assert not announced("")


# --- DREAM-531 (independent review): what the turn called is known without reading it back from the history ---

async def test_a_question_put_to_the_owner_is_seen_even_when_the_history_slice_misses_it(tmp_path):
    backend, _ = _chat(tmp_path, [_text_round("unreached")])
    # After a compaction removed earlier messages, the saved index points past this turn's tool round:
    backend.messages += [{"role": "user", "content": "Do it"},
                         {"role": "assistant", "content": None, "tool_calls": [
                             {"id": "c1", "type": "function", "function": {"name": "questions_v2", "arguments": "{}"}}]},
                         {"role": "tool", "tool_call_id": "c1", "content": "asked"}]
    backend._turn_start = len(backend.messages)             # the slice now holds nothing of the turn
    backend._turn_called = []
    assert backend._follow_through_reason("", "success", None, False, 0, 0) == "without a reply"   # the old blind spot
    backend._turn_called = ["questions_v2"]                 # ... which the dispatch record closes
    assert backend._follow_through_reason("", "success", None, False, 0, 0) is None


async def test_every_call_the_lead_dispatches_is_recorded_for_the_turn(tmp_path):
    backend, _ = _chat(tmp_path, [_tool_round("probe"), _tool_round("probe", '{"n": 2}'), _text_round("Both checked.")],
                       tools=[tool("probe", "probe ok")])
    [ev async for ev in backend.ask("Check twice")]
    assert backend._turn_called == ["probe", "probe"]
    [ev async for ev in backend.ask("And again?")] if False else None


# --- DREAM-552 (second review): progress since a follow-through is the dispatch count, not a merged name list ----

async def test_an_aliased_call_is_one_call_so_an_empty_reply_after_the_notice_is_not_asked_again(tmp_path):
    from test_schema_deferral import _tool_round
    backend, _ = _chat(tmp_path, [_tool_round("bash", '{"command": "true"}'),      # `bash` is an alias of run_bash
                                  _text_round(""), _text_round(""), _text_round("unreached")],
                       tools=[tool("run_bash", "ok")])
    events = [ev async for ev in backend.ask("Run it")]
    assert backend._turn_called == ["run_bash"]
    assert len(_notes(backend)) == 1                         # one follow-through; nothing was called after it
    assert len(backend._client.payloads) == 3

