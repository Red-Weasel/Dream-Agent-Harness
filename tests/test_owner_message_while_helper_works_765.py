"""DREAM-765 (the owner, 2026-11-25: a Codex conversation sat for hours behind a helper whose reply never came; [feedback]). While a message of the
owner's waits, the lead stops waiting for a helper: the helper keeps working, the lead answers him, and the helper's
report joins the conversation when it finishes; the turn ends only after that. A Stop stops a helper left working.
Without a message, the lead waits for its helper as before. Model-free: a scripted lead and scripted helpers."""
import asyncio

import pytest

from dream.core.backends import openai_compat
from dream.core.steering import SteeringInbox
from test_nested_worker_control import _Engine, _lane_backend, _until
from test_local_subagents import _sub_final
from test_parallel_subagents import _round, _task
from test_schema_deferral import _text_round


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(openai_compat, "_STEER_POLL_S", 0.05)


def inbox(tmp_path):
    return SteeringInbox(tmp_path / "receipts.json", "session", 1, lambda role, text, on_commit, **kw: on_commit(3))


def users(payload):
    return [m["content"] for m in payload["messages"] if m["role"] == "user"]


def tools(payload):
    return [m["content"] for m in payload["messages"] if m["role"] == "tool"]


async def run(b, events):
    async for event in b.ask("map the rest"):
        events.append(event)


@pytest.mark.asyncio
async def test_his_message_reaches_the_lead_while_its_helper_works_and_the_report_follows(tmp_path):
    client = _Engine([_round([_task("c1", "dig")]), _text_round("The helper is still reading; I will report when it is back."),
                      _text_round("Done: the helper found the route.")],
                     {"dig": [_sub_final("the route is in worker.js")]})
    gate = client.gates[("dig", 0)] = asyncio.Event()           # the helper's reply does not come until released
    events = []
    b = _lane_backend(2, events, client)
    b.steering_inbox = inbox(tmp_path)
    turn = asyncio.create_task(run(b, events))
    await _until(lambda: client.sent("dig") == 1)
    await asyncio.sleep(0.4)
    assert len(client.lead.payloads) == 1 and not turn.done()     # without a message: the lead waits for its helper
    await b.steering_inbox.submit("what are you doing?", "a" * 32)
    await _until(lambda: len(client.lead.payloads) == 2)
    second = client.lead.payloads[1]
    assert "still working and was not stopped" in tools(second)[-1]
    assert any(text.startswith("what are you doing?") for text in users(second))           # his message, now
    assert not gate.is_set() and not turn.done()                  # the helper still works; the turn waits for it
    said = lambda: [e.data for e in events if e.kind == "system"]
    await _until(lambda: any("1 helper still working in the background" in text for text in said()))
    assert any("Your message goes to MachX now" in text for text in said())
    await asyncio.sleep(0.3)
    assert len(client.lead.payloads) == 2 and not turn.done()
    gate.set()                                                    # the helper's reply comes
    await asyncio.wait_for(turn, 8)
    third = client.lead.payloads[2]
    report = [text for text in users(third) if "has finished" in text]
    assert len(report) == 1 and "the route is in worker.js" in report[0]
    assert [e.data for e in events if e.kind == "assistant_done"][-1] == "Done: the helper found the route."
    assert sum(e.kind == "result" for e in events) == 1 and b._left_running == []
    assert b.steering_inbox.receipts["a" * 32]["status"] == "submitted"


@pytest.mark.asyncio
async def test_two_helpers_at_once_both_keep_working_and_both_reports_come(tmp_path):
    client = _Engine([_round([_task("c1", "one"), _task("c2", "two")]), _text_round("Both are still working."),
                      _text_round("All in.")],
                     {"one": [_sub_final("report one")], "two": [_sub_final("report two")]})
    gates = [client.gates.setdefault((name, 0), asyncio.Event()) for name in ("one", "two")]
    events = []
    b = _lane_backend(2, events, client)
    b.steering_inbox = inbox(tmp_path)
    turn = asyncio.create_task(run(b, events))
    await _until(lambda: client.sent("one") == 1 and client.sent("two") == 1)
    await b.steering_inbox.submit("how is it going?", "b" * 32)
    await _until(lambda: len(client.lead.payloads) == 2)
    assert sum("still working and was not stopped" in text for text in tools(client.lead.payloads[1])) == 2
    for gate in gates:
        gate.set()
    await asyncio.wait_for(turn, 8)
    reports = " ".join(text for payload in client.lead.payloads[2:] for text in users(payload) if "has finished" in text)
    assert "report one" in reports and "report two" in reports
    assert sum(e.kind == "result" for e in events) == 1 and b._left_running == []


@pytest.mark.asyncio
async def test_stop_stops_a_helper_left_working(tmp_path):
    stopped = []

    class Engine(_Engine):
        async def post(self, url, json=None):
            try:
                return await super().post(url, json=json)
            except asyncio.CancelledError:
                stopped.append(json["messages"][1]["content"])
                raise

    client = Engine([_round([_task("c1", "dig")]), _text_round("Still waiting on the helper.")],
                    {"dig": [_sub_final("never sent")]})
    client.gates[("dig", 0)] = asyncio.Event()                   # never released
    events = []
    b = _lane_backend(2, events, client)
    b.steering_inbox = inbox(tmp_path)
    turn = asyncio.create_task(run(b, events))
    await _until(lambda: client.sent("dig") == 1)
    await b.steering_inbox.submit("status?", "c" * 32)
    await _until(lambda: len(client.lead.payloads) == 2)
    await _until(lambda: any("still working in the background" in str(e.data) for e in events if e.kind == "system"))
    turn.cancel()                                                 # the owner's Stop
    with pytest.raises(asyncio.CancelledError):
        await turn
    await _until(lambda: stopped == ["dig"])                      # the helper was stopped with the turn
    assert b._left_running == []


@pytest.mark.asyncio
async def test_without_his_message_the_helper_is_waited_for_and_nothing_is_said(tmp_path):
    client = _Engine([_round([_task("c1", "dig")]), _text_round("Found it.")], {"dig": [_sub_final("the answer")]})
    gate = client.gates[("dig", 0)] = asyncio.Event()
    events = []
    b = _lane_backend(2, events, client)
    b.steering_inbox = inbox(tmp_path)
    turn = asyncio.create_task(run(b, events))
    await _until(lambda: client.sent("dig") == 1)
    await asyncio.sleep(0.5)
    assert len(client.lead.payloads) == 1 and not turn.done()
    gate.set()
    await asyncio.wait_for(turn, 8)
    assert "the answer" in tools(client.lead.payloads[1])[-1]
    assert not any("background" in str(e.data) for e in events if e.kind == "system")
