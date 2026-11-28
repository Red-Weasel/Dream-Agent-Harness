"""DREAM-474: a CLI-agent (Codex) answer (assistant_done) counts as activity + first answer, so successful Codex
turns no longer report 'first answer not observed' in the timing panel."""
from dream.telemetry.turn import TurnTiming


def _t(start=1000.0):
    now = [start]
    return TurnTiming(clock=lambda: now[0]), now


def test_assistant_done_counts_as_first_answer_and_activity():
    t, now = _t()
    now[0] += 2.5
    t.observe("assistant_done", meaningful=True)
    s = t.summary()
    assert s["first_activity_s"] == 2.5 and s["first_text_s"] == 2.5


def test_empty_assistant_done_is_not_counted():
    t, now = _t()
    now[0] += 1.0
    t.observe("assistant_done", meaningful=False)   # empty answer text -> not an answer
    s = t.summary()
    assert s["first_activity_s"] is None and s["first_text_s"] is None


def test_streaming_text_delta_still_the_answer():
    t, now = _t()
    now[0] += 0.5
    t.observe("text_delta", meaningful=True)
    assert t.summary()["first_text_s"] == 0.5


def test_tool_use_is_activity_but_not_the_answer():
    t, now = _t()
    now[0] += 9.0
    t.observe("tool_use", meaningful=True)
    s = t.summary()
    assert s["first_activity_s"] == 9.0 and s["first_text_s"] is None
