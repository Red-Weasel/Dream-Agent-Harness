"""DREAM-534: a helper's finished result is handed to the conversation that started it, once, without being asked.

Before: the lead learned a helper had finished only by calling agent_status, so it polled (agent_status, sleep,
agent_status ...) or ended its turn and never learned at all.
"""
import pytest

from dream.core.session_agents import SessionAgentHost


def _host(tmp_path, answers):
    """A host whose steer records what the lead was handed and answers from `answers` (the last one repeats)."""
    handed = []

    async def steer(session, name, run_id, text):
        handed.append((session, name, run_id, text))
        return answers[min(len(handed) - 1, len(answers) - 1)]

    host = SessionAgentHost(lambda: None, lambda: "auto", lambda event: None, root=tmp_path, steer=steer)
    host._valid = lambda row: True
    return host, handed


def _row(run="r1", name="researcher"):
    return {"run_id": run, "session_id": "lead-session", "name": name}


def _state(host, row, state, **fields):
    host._note_finished(row, {"state": state, **fields})


async def _tick(host):
    for item in host._finished:
        item["next"] = 0.0                       # the once-a-second pacing is not what these tests are about
    await host._deliver_finished()


async def test_a_helper_seen_to_finish_is_handed_to_the_running_lead_turn(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    row = _row()
    _state(host, row, "running")
    _state(host, row, "completed", result="The config lives in src/settings.py.")
    await _tick(host)
    assert handed == [("lead-session", "researcher", "r1",
                       "I have finished. My result:\nThe config lives in src/settings.py.")]
    assert host._finished == []


async def test_with_no_lead_turn_running_it_waits_for_the_next_one_and_never_starts_one(tmp_path):
    host, handed = _host(tmp_path, [{"status": "not_sent"}, {"status": "not_sent"}, {"status": "pending"}])
    row = _row()
    _state(host, row, "running")
    _state(host, row, "completed", result="Done.")
    await _tick(host)
    await _tick(host)
    assert len(handed) == 2 and len(host._finished) == 1          # offered, refused, still held
    await _tick(host)                                              # the lead's next turn is running now
    assert len(handed) == 3 and host._finished == []
    await _tick(host)
    assert len(handed) == 3                                        # handed over once


async def test_a_failed_helper_says_so(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    row = _row()
    _state(host, row, "running")
    _state(host, row, "failed", error="The provider refused the request.")
    await _tick(host)
    assert handed[0][3].startswith("I failed and stopped: The provider refused the request.")


async def test_a_helper_restored_as_already_finished_is_not_announced(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    _state(host, _row(), "completed", result="An old result from before the restart.")
    await _tick(host)
    assert handed == [] and host._finished == []


async def test_the_same_ending_is_said_once_and_a_new_one_is_said_again(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    row = _row()
    _state(host, row, "running")
    _state(host, row, "completed", result="First answer.")
    _state(host, row, "completed", result="First answer.")        # published again, nothing new
    await _tick(host)
    assert len(handed) == 1
    _state(host, row, "running")                                   # the lead sent it more work
    _state(host, row, "completed", result="Second answer.")
    await _tick(host)
    assert [text for *_, text in handed] == ["I have finished. My result:\nFirst answer.",
                                              "I have finished. My result:\nSecond answer."]


async def test_a_long_result_is_cut_with_the_way_to_read_the_rest(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    row = _row()
    _state(host, row, "running")
    _state(host, row, "completed", result="x" * 9000)
    await _tick(host)
    text = handed[0][3]
    assert len(text) < 4200 and "5,000 more characters. agent_status has the whole result" in text


async def test_a_helper_that_no_longer_belongs_to_the_conversation_is_dropped(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    row = _row()
    _state(host, row, "running")
    _state(host, row, "completed", result="Late.")
    host._valid = lambda row: False                                # the owner moved on to another conversation
    await _tick(host)
    assert handed == [] and host._finished == []


# --- DREAM-553 (second review): an ending that comes before the first published status is still handed over -------

async def test_a_helper_that_fails_before_its_first_status_is_handed_over(tmp_path):
    host, handed = _host(tmp_path, [{"status": "pending"}])
    row = {"run_id": "r9", "session_id": "lead-session", "name": "builder", "_scope": "s", "_bot_id": "b", "state": "queued"}
    host._scopes = {"s": type("Scope", (), {"send": staticmethod(_refuse)})()}
    host._schedule_publish = lambda scope: None
    await host._send(row, "do the work")                    # the send itself fails: the row is failed at once
    assert row["state"] == "failed"
    _state(host, row, "failed", error="The provider refused the request.")     # the FIRST status ever published
    await _tick(host)
    assert len(handed) == 1 and handed[0][3].startswith("I failed and stopped: The provider refused the request.")


async def _refuse(bot_id, text):
    raise RuntimeError("The provider refused the request.")

