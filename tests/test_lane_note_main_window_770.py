"""DREAM-770 (the owner, 2026-11-26: [feedback]). An engine that makes every
lane the same size, this conversation's too, is named as such: the note no longer reads as if the main conversation had
more than a lane. Model-free."""
from test_worker_lane_context import SLOT_CTX, _lanes_session


def test_a_conversation_no_larger_than_a_lane_is_told_its_own_window_and_how_to_get_more():
    b = _lanes_session()
    b.n_ctx = SLOT_CTX                                       # Inkling 2 Mini at parallel 6: every lane 32,768
    note, = b._lanes_notes()
    assert "after the first" not in note
    assert note.endswith("Every lane holds 32,768 tokens (the engine's /props), this conversation's too: its context "
                         "window is 32,768, whatever the load screen asked for. Load it with parallel 1 on the load "
                         "screen for one conversation with the model's full context.")


def test_a_larger_conversation_keeps_the_note_about_the_other_lanes():
    note, = _lanes_session()._lanes_notes()
    assert "Each lane after the first holds 32,768 tokens" in note and "this conversation's too" not in note
