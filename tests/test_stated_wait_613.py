"""DREAM-613: follow-ups to "a provider that says try again later is waited for" (DREAM-600, DREAM-604).

1. A refusal that states a wait longer than the attempts inside one request ever wait is not asked again inside
   that request. It was, twice, about 30 seconds apart, before the turn saw the stated wait; and when one of those
   early attempts dropped its connection instead, the stated wait was forgotten.
2. A ChatGPT usage limit reported INSIDE the stream (after HTTP 200) is waited for like a refused request's.
3. The wait is measured on a clock of time that passed (suspended time included), not on the wall clock, which a
   time sync can step.
4. The `retry-after-ms` header is read.
5. A non-streamed request whose refusal leaves its body open no longer holds its caller for ever.

No network and no real waiting: the clocks and the wait's sleep are replaced, every answer is made in process.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import anyio
import httpx
import pytest

from dream.core import frontier_runtime
from dream.core.backends import openai_compat
from dream.core.backends.transports import base, codex
from dream.core.backends.transports.chat import ChatCompletionsTransport
from dream.telemetry.runtime import RunMeter
from test_backend_resilience import (_backend, _hosted, _PostClient, _PostResp, _researcher, _ScriptedClient, _sse,
                                     _sub_final, _text_round, _tool)
from test_error_body_deadline_592 import _OpenBody
from test_usage_limit_wait_604 import REPLY, _codex, _turn

_START = datetime(2026, 11, 19, 5, 15, tzinfo=timezone.utc).timestamp()      # 07:15 local in the `clocks` fixture
_BOOT = 5000.0                                                               # what the time-passed clock reads then
_HOUR = (429, {"retry-after": "3600"})
_ASKED = "Codex asked Dream to wait until %s. Dream will try again then; press Stop to cancel."
_LIMIT = ("Codex says this account's usage limit is reached and resets at %s. Dream will carry on then; "
          "press Stop to cancel.")
_PAYLOAD = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False}


class _Clocks:
    """The wall clock (what a notice prints) and the clock of time that passed (what a wait is measured on), kept
    apart. The wait's own sleep moves both, as passing time does; a test moves one alone to step the wall clock
    or to suspend the machine."""

    def __init__(self):
        self.wall, self.passed, self.slept = _START, _BOOT, []

    def time(self) -> float:
        return self.wall

    def elapsed(self) -> float:
        return self.passed

    @property
    def waited(self) -> float:
        return self.passed - _BOOT

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.wall += seconds
        self.passed += seconds
        await asyncio.sleep(0)


@pytest.fixture
def clocks(monkeypatch):
    """07:15 on 19 November 2026, two hours ahead of UTC. The attempts inside a request do not sleep here; what each
    would have waited is kept in `inner`."""
    monkeypatch.setenv("TZ", "XYZ-2")
    time.tzset()
    clocks = _Clocks()
    clocks.inner = []
    monkeypatch.setattr(openai_compat, "_retry_wall_clock", clocks.time)
    monkeypatch.setattr(openai_compat, "_retry_elapsed", clocks.elapsed, raising=False)
    monkeypatch.setattr(openai_compat, "_retry_sleep", clocks.sleep)
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: clocks.inner.append(wait) or 0.0)
    monkeypatch.setattr(codex, "time", SimpleNamespace(time=clocks.time))
    yield clocks
    monkeypatch.undo()
    time.tzset()


class _Timed(_ScriptedClient):
    """The scripted client, noting how much time had passed when each request went out."""

    def __init__(self, script, clocks):
        super().__init__(script)
        self.clocks, self.at = clocks, []

    def stream(self, method, url, json=None):
        self.at.append(self.clocks.waited)
        return super().stream(method, url, json=json)


async def _ask(backend, client):
    backend._client = client
    return [event async for event in backend.ask("hi")]


def _said(events, words: str) -> list[str]:
    return [e.data for e in events if e.kind == "system" and words in e.data]


def _errors(events) -> list[str]:
    return [e.data for e in events if e.kind == "error"]


# --- 1. a stated wait longer than the inner attempts wait is not asked again inside the request ----------------

async def test_a_refusal_that_says_an_hour_is_not_asked_again_before_the_hour(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    client = _Timed([_HOUR, _text_round("back")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and not _errors(events)
    assert client.at == [0.0, 3600.0]                            # it was 0, ~30 s, ~60 s, and only then the wait
    assert _said(events, "asked Dream to wait") == [_ASKED % "08:15 (about 1 hour)"]
    assert clocks.inner == [] and not _said(events, "trying again")


async def test_the_stated_wait_is_not_lost_to_a_connection_that_drops_next(clocks, monkeypatch):
    """What went wrong: the second attempt, 30 seconds on, failed to connect; that attempt stated no wait, so the
    hour was forgotten and the short retries carried on."""
    b = _hosted(monkeypatch)
    client = _Timed([_HOUR, httpx.ConnectError("connection refused"), _text_round("back")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success"
    assert client.at == [0.0, 3600.0, 3600.0]                    # nothing was sent before the hour was over
    assert len(_said(events, "asked Dream to wait")) == 1 and clocks.waited == 3600.0


@pytest.mark.parametrize("header,attempts,inner", [
    (None, 3, [None, None]),                 # no stated wait: the table's two retries
    ("0", 3, [0.0, 0.0]), ("7", 3, [7.0, 7.0]), ("30", 3, [30.0, 30.0]),     # within the clamp: asked again after it
    ("nan", 3, None),                        # not a wait at all
    ("30.5", 1, []), ("3600", 1, []), ("90000", 1, []), ("inf", 1, []),     # longer: handed to the caller at once
], ids=["none", "zero", "seven", "the_clamp_itself", "nan", "just_over", "an_hour", "25_hours", "inf"])
async def test_only_a_wait_longer_than_the_clamp_ends_the_turns_attempts(clocks, monkeypatch, header, attempts, inner):
    b = _hosted(monkeypatch)
    b._client = _ScriptedClient([(429, {"retry-after": header} if header else {})])
    payload = dict(_PAYLOAD, stream=True)
    b._inspect_lead(payload, "lead_turn")                        # the conversation's own turn's request, as it notes it
    with pytest.raises(openai_compat._RequestFailed) as failure:
        async with b._stream_uncoordinated(payload):
            pytest.fail("a refused request has no stream to read")
    assert b._client.attempts == attempts and failure.value.status == 429
    assert clocks.slept == []                                    # the turn waits, never the request inside it
    if inner is not None:
        assert clocks.inner == inner and failure.value.retry_after == (float(header) if header else None)


def test_which_stated_waits_are_beyond_the_attempts_of_one_request():
    beyond = openai_compat._wait_beyond_these_attempts
    assert openai_compat._RETRY_MAX_WAIT_S == 30.0
    assert [beyond(wait) for wait in (None, -5.0, 0.0, 7.0, 30.0, float("nan"))] == [False] * 6
    assert [beyond(wait) for wait in (30.01, 3600.0, 90000.0, float("inf"))] == [True] * 4


class _RefusedPosts:
    """A helper's plain request, refused with `headers` until `answer` (a reply's body) is due, if ever. `at` is
    how much time had passed when each request went out."""

    def __init__(self, headers, clocks=None, answer=None, refusals=None):
        self.headers, self.clocks, self.answer, self.refusals = headers, clocks, answer, refusals
        self.attempts, self.at = 0, []

    async def post(self, url, json=None):
        self.attempts += 1
        if self.clocks is not None:
            self.at.append(self.clocks.waited)
        if self.refusals is not None and self.attempts > self.refusals:
            return _PostResp(self.answer)
        return _PostResp({"error": {"code": "rate_limit_exceeded", "message": "slow down"}}, status=429,
                         headers=self.headers)


# The rule for a request whose caller has no turn to wait in (a sub-agent's, an advisor's, a scoped ask's, a
# helper's): a stated wait beyond the clamp is waited out in full inside the request when it is no longer than five
# minutes, and reported after one request when it is longer.
@pytest.mark.parametrize("header,at,inner", [
    (None, [0.0, 0.0, 0.0], [None, None]),                       # no stated wait: the table's two retries
    ("7", [0.0, 0.0, 0.0], [7.0, 7.0]), ("30", [0.0, 0.0, 0.0], [30.0, 30.0]),     # within the clamp, as before
    ("31", [0.0, 31.0, 62.0], []), ("45", [0.0, 45.0, 90.0], []), ("300", [0.0, 300.0, 600.0], []),     # sat out
    ("300.5", [0.0], []), ("600", [0.0], []), ("3600", [0.0], []), ("inf", [0.0], []),     # too long: reported
], ids=["none", "seven", "the_clamp_itself", "just_over", "45_seconds", "five_minutes", "just_over_five",
        "ten_minutes", "an_hour", "inf"])
@pytest.mark.parametrize("streamed", [False, True], ids=["plain", "streamed"])
async def test_a_request_with_no_turn_to_wait_in_sits_out_a_short_stated_wait(clocks, monkeypatch, header, at, inner,
                                                                              streamed):
    b = _hosted(monkeypatch)
    headers = {"retry-after": header} if header else {}
    with pytest.raises(openai_compat._RequestFailed) as failure:
        if streamed:
            b._client = _Timed([(429, headers)], clocks)
            async with b._stream_uncoordinated(dict(_PAYLOAD, stream=True)):      # nobody noted it as the turn's
                pytest.fail("a refused request has no stream to read")
        else:
            b._client = _RefusedPosts(headers, clocks)
            await b._post_retry(dict(_PAYLOAD))
    assert b._client.at == at and clocks.inner == inner          # the same attempts as ever, none before its time
    assert clocks.waited == at[-1] and max(clocks.slept, default=0) <= openai_compat._RETRY_AFTER_SLICE_S
    assert failure.value.status == 429 and failure.value.retry_after == (float(header) if header else None)


def test_five_minutes_is_the_longest_wait_a_request_sits_out():
    assert openai_compat._REQUEST_WAIT_MAX_S == 300.0


def _researching(clocks, headers, answer="found it", refusals=1, emitted=None):
    """A hosted session's researcher sub-agent whose plain request is refused `refusals` times, then answered."""
    async def handler(args):
        return {"content": [{"type": "text", "text": "x"}]}

    b = _backend([_tool("web_search", handler), _tool("recall", handler)], _researcher())
    b.provider.key, b.provider.label = "codex", "Codex"
    b._client = _RefusedPosts(headers, clocks, _sub_final(answer), refusals)
    if emitted is not None:
        b._background_emit = emitted.append
    return b


async def test_a_sub_agent_told_45_seconds_asks_again_45_seconds_later_and_gets_through(clocks):
    emitted = []
    b = _researching(clocks, {"retry-after": "45"}, emitted=emitted)
    out, failed = await b._run_subagent("researcher", "t")
    assert not failed and out == "found it"
    assert b._client.at == [0.0, 45.0]                           # no request in between (there was one at 30 s)
    said = [e.data["text"] for e in emitted if e.kind == "agent_activity" and "asked Dream to wait" in str(e.data)]
    assert said == [_ASKED % "07:15 (about 45 seconds)"]         # on the sub-agent's own card


async def test_a_sub_agent_told_ten_minutes_reports_after_one_request(clocks):
    b = _researching(clocks, {"retry-after": "600"})
    out, failed = await b._run_subagent("researcher", "t")
    assert failed and "researcher" in out and "429" in out
    assert b._client.at == [0.0] and clocks.slept == []


async def test_a_sub_agent_refused_every_time_asks_no_more_often_than_before(clocks):
    b = _researching(clocks, {"retry-after": "45"}, refusals=99)
    out, failed = await b._run_subagent("researcher", "t")
    assert failed and "429" in out
    assert b._client.at == [0.0, 45.0, 90.0]                     # three requests, as ever; each after its stated wait


async def test_a_streamed_sub_agent_sits_out_the_wait_too(clocks):
    b = _researching(clocks, {})
    b.worker_streaming = True                                    # the worker's requests go through the stream
    b._client = _Timed([(429, {"retry-after": "45"}), _text_round("found it")], clocks)
    out, failed = await b._run_subagent("researcher", "t")
    assert not failed and out == "found it" and b._client.at == [0.0, 45.0]


@pytest.mark.parametrize("helper", ["advisor", "scoped_ask"])
async def test_an_advisors_or_scoped_asks_turn_sits_out_45_seconds_inside_its_request(clocks, monkeypatch, helper):
    b = _hosted(monkeypatch)
    if helper == "advisor":
        b.inspect_role = ("advisor", "council_http_consultation")
    else:
        b.tool_scope = frozenset({"remember"})
    client = _Timed([(429, {"retry-after": "45"}), _text_round("advice")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and client.at == [0.0, 45.0]
    assert not _said(events, "asked Dream to wait") and not _said(events, "trying again")      # its events show no one


async def test_the_leads_own_turn_still_shows_the_same_wait_to_the_owner(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    client = _Timed([(429, {"retry-after": "45"}), _text_round("back")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and client.at == [0.0, 45.0]
    assert _said(events, "asked Dream to wait") == [_ASKED % "07:15 (about 45 seconds)"]


async def test_the_leads_turn_is_known_even_when_its_request_is_sent_as_a_copy(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    b._request_output_limit = 4096                               # a session with its own limits: the payload is copied
    client = _Timed([(429, {"retry-after": "45"}), _text_round("back")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and client.at == [0.0, 45.0]
    assert _said(events, "asked Dream to wait") == [_ASKED % "07:15 (about 45 seconds)"]


async def test_a_wait_inside_a_request_is_one_row_in_the_runtime_log(clocks, monkeypatch, tmp_path):
    b = _hosted(monkeypatch)
    b.runtime_meter = _meter(tmp_path)
    b._client = _RefusedPosts({"retry-after": "45"}, clocks, _sub_final("ok"), refusals=1)
    await b._post_retry(dict(_PAYLOAD))
    [row] = _rows(b.runtime_meter, "retry_after_wait")
    assert (row["seconds"], row["status"], row["within_request"]) == (45.0, 429, True)


async def test_no_wait_inside_a_request_when_no_request_is_left_to_send(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    b._http_request_limit, b._http_requests_started = 1, 0
    b._client = _RefusedPosts({"retry-after": "45"}, clocks)
    with pytest.raises(openai_compat._RequestFailed) as failure:
        await b._post_retry(dict(_PAYLOAD))
    assert failure.value.code == "http_request_limit" and b._client.at == [0.0] and clocks.slept == []


async def _stopped_while_waiting(b, work, monkeypatch):
    """Start `work` (a helper whose first request is refused with a 45-second wait, on the real clocks), press
    Stop once it is waiting, and return how its task ended."""
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)
    task = asyncio.ensure_future(work())
    try:
        for _ in range(200):
            if b._client.attempts:
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)                                # the wait itself has begun
        assert b._client.attempts == 1 and not task.done()
        pressed = time.monotonic()
        await b.interrupt()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert done and time.monotonic() - pressed < 0.5
        assert b._client.attempts == 1                           # nothing more was sent
        return task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_stop_during_a_helpers_wait_ends_it_at_once(monkeypatch):
    b = _hosted(monkeypatch)
    b._client = _RefusedPosts({"retry-after": "45"})
    task = await _stopped_while_waiting(b, lambda: b._post_retry(dict(_PAYLOAD)), monkeypatch)
    assert task.cancelled() or isinstance(task.exception(), asyncio.CancelledError)


async def test_stop_during_an_advisors_wait_ends_its_turn_at_once(monkeypatch):
    b = _hosted(monkeypatch)
    b.inspect_role = ("advisor", "council_http_consultation")
    b._client = _ScriptedClient([(429, {"retry-after": "45"}), _text_round("never")])
    events = []

    async def turn():
        async for event in b.ask("hi"):
            events.append(event)

    task = await _stopped_while_waiting(b, turn, monkeypatch)
    assert task.cancelled() or isinstance(task.exception(), asyncio.CancelledError)
    assert not [e for e in events if e.kind in ("error", "result")]


async def test_a_helpers_own_time_limit_still_ends_it_during_the_wait(monkeypatch):
    """The wait extends no limit: a caller that runs under 0.1 s ends at 0.1 s, as it would have in the old delay."""
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)
    b = _hosted(monkeypatch)
    b._client = _RefusedPosts({"retry-after": "45"})
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.1):
            await b._post_retry(dict(_PAYLOAD))
    assert time.monotonic() - started < 0.6 and b._client.attempts == 1


async def test_a_sub_agent_reports_such_a_refusal_after_one_request(clocks, monkeypatch):
    async def handler(args):
        return {"content": [{"type": "text", "text": "x"}]}

    b = _backend([_tool("web_search", handler), _tool("recall", handler)], _researcher())
    b.provider.key, b.provider.label = "codex", "Codex"
    b._client = _RefusedPosts({"retry-after": "3600"})
    out, failed = await b._run_subagent("researcher", "t")
    assert failed and "researcher" in out and "429" in out
    assert b._client.attempts == 1 and clocks.slept == []


async def test_a_local_engines_attempts_are_as_they_were(clocks):
    b = _backend()                                               # MachX: its turn never waits, its retries stay
    b._client = _ScriptedClient([_HOUR])
    with pytest.raises(openai_compat._RequestFailed):
        async with b._stream_uncoordinated(dict(_PAYLOAD, stream=True)):
            pytest.fail("a refused request has no stream to read")
    assert b._client.attempts == openai_compat._RETRY_ATTEMPTS and clocks.inner == [3600.0, 3600.0]
    b._client = _RefusedPosts({"retry-after": "3600"})
    with pytest.raises(openai_compat._RequestFailed):
        await b._post_retry(dict(_PAYLOAD))
    assert b._client.attempts == openai_compat._RETRY_ATTEMPTS


# --- 2. a ChatGPT usage limit reported inside the stream --------------------------------------------------------

def _error_event(**reset) -> bytes:
    """HTTP 200, then an SSE `error` event: the usage limit, with the plan and the reset in its `error` object."""
    event = {"type": "error", "code": "usage_limit_reached", "message": "limit", "error": {"plan_type": "pro", **reset}}
    return ("data: " + json.dumps(event) + "\n\n").encode()


def _failed_response(**reset) -> bytes:
    """HTTP 200, then a response that fails with the usage limit."""
    events = [{"type": "response.created", "response": {"id": "resp_f"}},
              {"type": "response.failed", "response": {"id": "resp_f", "status": "failed", "error": {
                  "code": "usage_limit_reached", "message": "The usage limit has been reached", "plan_type": "pro",
                  **reset}}}]
    return "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()


class _Stream:
    """The ChatGPT endpoint answering HTTP 200 every time: each step is a function of the wall clock's time giving
    the SSE body, or "ok" for the streamed reply. The last step repeats."""

    def __init__(self, steps, clocks=None, on_request=None):
        self.steps, self.clocks, self.on_request = list(steps), clocks, on_request
        self.requests, self.at = [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        step = self.steps[min(len(self.requests), len(self.steps) - 1)]
        self.requests.append(request)
        if self.clocks is not None:
            self.at.append(self.clocks.waited)
        if self.on_request is not None:
            self.on_request()
        body = REPLY if step == "ok" else step(self.clocks.wall if self.clocks is not None else time.time())
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def _in_an_hour(form):
    return lambda now: form(resets_at=int(now) + 3600)


_TODAY_IN_STREAM = "Codex usage_limit_reached: You have hit your ChatGPT usage limit (pro plan).%s"


@pytest.mark.parametrize("form", [_error_event, _failed_response], ids=["an_error_event", "a_failed_response"])
async def test_a_usage_limit_inside_the_stream_is_waited_for_and_the_turn_carries_on(clocks, monkeypatch, form):
    wire = _Stream([_in_an_hour(form), "ok"], clocks)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    assert not _errors(events) and events[-1].data["subtype"] == "success"
    assert [e.data for e in events if e.kind == "assistant_done"] == ["Hello, world."]
    assert _said(events, "usage limit is reached") == [_LIMIT % "08:15 (about 1 hour)"]
    assert wire.at == [0.0, 3600.0 + openai_compat._LIMIT_RESET_MARGIN_S]        # never at once; after the reset
    assert json.loads(wire.requests[1].content)["input"] == json.loads(wire.requests[0].content)["input"]
    assert [m["role"] for m in b.messages] == ["system", "user", "assistant"]
    assert not _said(events, "trying again")


async def test_the_same_limit_inside_the_stream_twice_is_waited_for_twice(clocks, monkeypatch):
    wire = _Stream([_in_an_hour(_error_event), _in_an_hour(_failed_response), "ok"], clocks)
    events = await _turn(_codex(monkeypatch, wire))
    assert events[-1].data["subtype"] == "success"
    assert _said(events, "usage limit is reached") == [_LIMIT % "08:15 (about 1 hour)", _LIMIT % "09:15 (about 1 hour)"]
    assert wire.at == [0.0, 3605.0, 7210.0]


@pytest.mark.parametrize("form", [_error_event, _failed_response], ids=["an_error_event", "a_failed_response"])
async def test_a_limit_inside_the_stream_that_states_no_reset_ends_exactly_as_before(clocks, monkeypatch, form):
    wire = _Stream([lambda now: form(), "ok"], clocks)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    assert len(wire.requests) == 1 and _errors(events) == [_TODAY_IN_STREAM % ""]
    assert events[-1].data["subtype"] == "server_error" and events[-1].data["failure"]["code"] == "usage_limit_reached"
    assert clocks.slept == [] and not _said(events, "usage limit is reached") and not _said(events, "trying again")
    assert [m["role"] for m in b.messages] == ["system", "user"]


async def test_a_reset_three_days_away_inside_the_stream_is_reported_and_names_the_time(clocks, monkeypatch):
    wire = _Stream([lambda now: _error_event(resets_at=int(now) + 3 * 86400), "ok"], clocks)
    events = await _turn(_codex(monkeypatch, wire))
    assert len(wire.requests) == 1 and clocks.slept == []
    assert _errors(events) == [_TODAY_IN_STREAM % " Try again in ~4320 min." + (
        " (The limit resets at 07:15 on 22 November. Dream waits by itself only for a reset within 24 hours, so it "
        "did not wait for this one.)")]


@pytest.mark.parametrize("helper", ["advisor", "scoped_ask"])
async def test_a_helpers_own_turn_reports_the_limit_inside_the_stream_as_before(clocks, monkeypatch, helper):
    wire = _Stream([_in_an_hour(_error_event), "ok"], clocks)
    b = _codex(monkeypatch, wire)
    if helper == "advisor":
        b.inspect_role = ("advisor", "council_http_consultation")
    else:
        b.tool_scope = frozenset({"remember"})
    events = await _turn(b)
    assert len(wire.requests) == 1 and clocks.slept == []
    assert _errors(events) == [_TODAY_IN_STREAM % " Try again in ~60 min."]


async def test_a_sub_agents_request_meets_the_limit_inside_the_stream_as_before(clocks, monkeypatch):
    async def handler(args):
        return {"content": [{"type": "text", "text": "x"}]}

    wire = _Stream([_in_an_hour(_error_event)], clocks)
    b = _codex(monkeypatch, wire, _backend([_tool("web_search", handler), _tool("recall", handler)], _researcher()))
    b.provider.key, b.provider.label = "codex", "Codex"
    await b._transport.open()
    try:
        out, failed = await b._run_subagent("researcher", "t")
    finally:
        await b._transport.aclose()
    assert failed and "usage limit" in out and len(wire.requests) == 1 and clocks.slept == []


async def test_stop_during_the_wait_for_a_limit_inside_the_stream_ends_the_turn_at_once(monkeypatch):
    wire = _Stream([lambda now: _error_event(resets_in_seconds=3600), "ok"])     # the real sleep: nobody waits it out
    b = _codex(monkeypatch, wire)
    events, waiting = [], asyncio.Event()

    async def turn():
        async for event in b.ask("hi"):
            events.append(event)
            if event.kind == "system" and "usage limit is reached" in event.data:
                waiting.set()

    await b._transport.open()
    task = asyncio.create_task(turn())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.sleep(0.05)
        assert not task.done()
        pressed = time.monotonic()
        await b.interrupt()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert time.monotonic() - pressed < 0.5 and len(wire.requests) == 1
        assert not [e for e in events if e.kind in ("error", "result")]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await b._transport.aclose()


def _limit_chunk(wait=3600.0) -> str:
    """The chunk a transport makes of a usage limit inside the stream that says when it resets."""
    return _sse({"error": {"code": "usage_limit_reached", "message": "limit reached", base.LIMIT_WAIT_KEY: wait}})


async def test_a_limit_inside_the_stream_after_part_of_a_reply_is_not_waited_for(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    client = _Timed([[_sse({"choices": [{"delta": {"content": "half an ans"}}]}), _limit_chunk()],
                     _text_round("would duplicate")], clocks)
    events = await _ask(b, client)
    assert [e.data for e in events if e.kind == "text_delta"] == ["half an ans"]
    assert client.attempts == 1 and events[-1].data["is_error"] and clocks.slept == []


async def test_a_local_engine_never_waits_for_a_limit_inside_the_stream(clocks):
    b = _backend()
    events = await _ask(b, _Timed([[_limit_chunk()], _text_round("never")], clocks))
    assert b._client.attempts == 1 and len(_errors(events)) == 1 and clocks.slept == []


def _meter(tmp_path, **limits) -> RunMeter:
    profile = SimpleNamespace(**{"max_run_tools": 10 ** 6, "max_run_tokens": None, "max_run_seconds": None,
                                 "max_wall_seconds": None, **limits})
    return RunMeter("s", 1, profile, tmp_path / "runtime.jsonl")


def _rows(meter: RunMeter, kind: str) -> list[dict]:
    lines = meter.path.read_text().splitlines() if meter.path.exists() else []
    return [row for row in map(json.loads, lines) if row["event"] == kind]


_SPENT = _sse({"usage": {"prompt_tokens": 90, "completion_tokens": 20}, "choices": []})


async def test_what_the_failed_response_reported_is_counted_before_the_budget_is_asked(clocks, monkeypatch, tmp_path):
    """The response reported 110 tokens and then the limit. A budget of 100 is spent by that: no wait."""
    b = _hosted(monkeypatch)
    b.runtime_meter = _meter(tmp_path, max_run_tokens=100)
    client = _Timed([[_SPENT, _limit_chunk()], _text_round("never")], clocks)
    events = await _ask(b, client)
    assert client.attempts == 1 and clocks.slept == [] and not _rows(b.runtime_meter, "retry_after_wait")
    assert _errors(events) == ["Codex usage_limit_reached: limit reached"]
    assert (b.runtime_meter.prompt_tokens, b.runtime_meter.output_tokens) == (90, 20)      # counted, and once


async def test_with_budget_left_that_response_is_waited_for_and_its_usage_counted_once(clocks, monkeypatch, tmp_path):
    b = _hosted(monkeypatch)
    b.runtime_meter = _meter(tmp_path, max_run_tokens=10_000)
    client = _Timed([[_SPENT, _limit_chunk()], _text_round("back")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and client.at == [0.0, 3605.0]
    assert (b.runtime_meter.prompt_tokens, b.runtime_meter.output_tokens) == (90, 20)
    assert events[-1].data["stats"]["prompt_tokens"] == 90 and events[-1].data["stats"]["completion_tokens"] == 20
    [row] = _rows(b.runtime_meter, "retry_after_wait")
    assert (row["seconds"], row["status"], row["usage_limit"]) == (3600.0, None, True)


async def test_no_wait_for_a_limit_inside_the_stream_when_no_request_is_left(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    b._http_request_limit, b._http_requests_started = 1, 0
    events = await _ask(b, _Timed([[_limit_chunk()], _text_round("never")], clocks))
    assert b._client.attempts == 1 and clocks.slept == []
    assert _errors(events) == ["Codex usage_limit_reached: limit reached"]


def test_an_error_inside_the_stream_carries_the_reset_its_transport_read():
    failed = openai_compat._ServerGenerationError({"code": "usage_limit_reached", "message": "limit",
                                                   base.LIMIT_WAIT_KEY: 1800})
    assert (failed.retry_after, failed.limit, failed.status) == (1800.0, True, None)
    assert str(failed) == "usage_limit_reached: limit" and not openai_compat._passing_failure(failed)
    for nothing in ({"code": "usage_limit_reached", "message": "limit"},
                    {"code": "usage_limit_reached", base.LIMIT_WAIT_KEY: True},
                    {"code": "usage_limit_reached", base.LIMIT_WAIT_KEY: "1800"},
                    {"code": "usage_limit_reached", "limit_wait": 1800, "retry_after": 1800, "resets_at": 1},
                    "limit"):
        plain = openai_compat._ServerGenerationError(nothing)
        assert (plain.retry_after, plain.limit) == (None, False)


async def _chunks_of(body: bytes) -> list[dict]:
    """The chunks the Codex transport makes of one streamed answer."""
    transport = codex.CodexResponsesTransport(credentials=None, session_id="s", model_card={"id": "m"},
                                              base_url="http://127.0.0.1:9/backend-api")

    async def lines():
        for line in body.decode().split("\n"):
            yield line

    made = [line async for line in transport._chunks(SimpleNamespace(aiter_lines=lines), model="m", items={},
                                                     effort=None)]
    return [json.loads(line[5:]) for line in made if line.startswith("data:") and line[5:].strip() != "[DONE]"]


async def test_the_transport_carries_the_reset_of_a_limit_inside_the_stream(clocks):
    [chunk] = await _chunks_of(_error_event(resets_at=int(clocks.wall) + 1800))
    assert chunk["error"] == {"plan_type": "pro", "resets_at": int(clocks.wall) + 1800, base.LIMIT_WAIT_KEY: 1800.0,
                              "code": "usage_limit_reached",
                              "message": "You have hit your ChatGPT usage limit (pro plan). Try again in ~30 min."}
    [chunk] = await _chunks_of(_failed_response(resets_in_seconds=600))
    assert chunk["error"][base.LIMIT_WAIT_KEY] == 600.0 and chunk["error"]["code"] == "usage_limit_reached"
    assert chunk["error"]["message"] == "You have hit your ChatGPT usage limit (pro plan). Try again in ~10 min."
    # No reset stated: nothing is added. Another error is passed on exactly as it came, whatever it carries.
    for form in (_error_event, _failed_response):
        [chunk] = await _chunks_of(form())
        assert base.LIMIT_WAIT_KEY not in chunk["error"]
        assert chunk["error"]["message"] == "You have hit your ChatGPT usage limit (pro plan)."
    other = ('data: {"type":"response.failed","response":{"id":"resp_f","status":"failed",'
             '"error":{"code":"server_error","message":"The model is unavailable.","resets_in_seconds":60}}}\n\n')
    [chunk] = await _chunks_of(other.encode())
    assert chunk["error"] == {"resets_in_seconds": 60, "code": "server_error", "message": "The model is unavailable."}


# --- 3. the wait is measured on time that passed; the wall clock only prints -----------------------------------

async def test_a_suspended_machine_asks_when_the_stated_time_is_over(clocks):
    paused = []

    async def pause(seconds):
        paused.append(seconds)
        clocks.passed += 2000 if len(paused) == 1 else seconds   # suspended during the first slice: time went by
        clocks.wall += seconds                                   # ... while this test's wall clock says nothing of it

    await openai_compat._wait_stated(3600.0, pause)
    assert clocks.waited == 3600.0                               # not 2000 seconds later
    assert len(paused) < 3600 / openai_compat._RETRY_AFTER_SLICE_S


@pytest.mark.parametrize("step", [3600.0, 86400.0, -7200.0], ids=["an_hour_on", "a_day_on", "two_hours_back"])
async def test_a_stepped_wall_clock_neither_cuts_the_wait_short_nor_stretches_it(clocks, step):
    paused = []

    async def pause(seconds):
        paused.append(seconds)
        if len(paused) == 1:
            clocks.wall += step                                  # a time sync, during the first slice
        await clocks.sleep(seconds)

    await openai_compat._wait_stated(300.0, pause)
    assert clocks.waited == 300.0 and sum(paused) == 300.0       # it ended after 30 s when the clock went an hour on
    assert max(paused) <= openai_compat._RETRY_AFTER_SLICE_S


async def test_a_wall_clock_stepped_during_the_turns_wait_does_not_send_the_request_early(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    client = _Timed([(429, {"retry-after": "300"}), _text_round("back")], clocks)

    async def sleep(seconds):
        if not clocks.slept:
            clocks.wall += 3600.0                                # the time sync
        await clocks.sleep(seconds)

    monkeypatch.setattr(openai_compat, "_retry_sleep", sleep)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and client.at == [0.0, 300.0]
    assert _said(events, "asked Dream to wait") == [_ASKED % "07:20 (about 5 minutes)"]     # the wall clock's time


async def test_a_limits_margin_survives_a_stepped_wall_clock_too(clocks, monkeypatch):
    wire = _Stream([lambda now: _error_event(resets_in_seconds=300), "ok"], clocks)
    b = _codex(monkeypatch, wire)

    async def sleep(seconds):
        if not clocks.slept:
            clocks.wall += 3600.0
        await clocks.sleep(seconds)

    monkeypatch.setattr(openai_compat, "_retry_sleep", sleep)
    events = await _turn(b)
    assert events[-1].data["subtype"] == "success" and wire.at == [0.0, 300.0 + openai_compat._LIMIT_RESET_MARGIN_S]


@pytest.mark.skipif(not hasattr(time, "CLOCK_BOOTTIME"), reason="this system has no boot-time clock")
def test_on_linux_the_wait_is_measured_on_the_boot_time_clock():
    before = time.clock_gettime(time.CLOCK_BOOTTIME)
    read = openai_compat._retry_elapsed()
    assert before <= read <= time.clock_gettime(time.CLOCK_BOOTTIME)


async def test_the_real_clocks_wait_the_stated_time():
    started = time.monotonic()
    await openai_compat._wait_stated(0.05, asyncio.sleep)
    assert 0.05 <= time.monotonic() - started < 0.5


# --- 4. retry-after-ms ------------------------------------------------------------------------------------------

def test_retry_after_ms_is_read_first_and_in_milliseconds():
    def read(**headers):
        return openai_compat._retry_after(SimpleNamespace(headers={k.replace("_", "-"): v for k, v in headers.items()}))

    assert read(retry_after_ms="1500") == 1.5 and read(retry_after_ms="45000") == 45.0
    assert read(retry_after_ms="1500", retry_after="60") == 1.5          # the finer header wins, as in the reference
    assert read(retry_after_ms="0", retry_after="60") == 0.0
    assert read(retry_after_ms="soon", retry_after="60") == 60.0          # not a number: Retry-After decides
    assert read(retry_after_ms="", retry_after="60") == 60.0 and read(retry_after_ms="soon") is None
    assert read(retry_after="2") == 2.0 and read() is None               # as before
    # A real response's headers are found whatever their case.
    real = httpx.Response(429, headers={"Retry-After-Ms": "2500", "Retry-After": "3"})
    assert openai_compat._retry_after(real) == 2.5
    # A figure that cannot be believed is passed on as read, and named by the turn like Retry-After's.
    late = SimpleNamespace(retry_after=openai_compat._retry_after(SimpleNamespace(headers={"retry-after-ms": "9e10"})))
    assert openai_compat._stated_wait(late)[0] is None and "90,000,000 seconds" in openai_compat._stated_wait(late)[1]


async def test_a_wait_stated_in_milliseconds_is_waited_for(clocks, monkeypatch):
    b = _hosted(monkeypatch)
    client = _Timed([(429, {"retry-after-ms": "45000"}), _text_round("back")], clocks)
    events = await _ask(b, client)
    assert events[-1].data["subtype"] == "success" and client.at == [0.0, 45.0]
    assert _said(events, "asked Dream to wait") == [_ASKED % "07:15 (about 45 seconds)"]


# --- 5. a non-streamed request whose refusal leaves its body open -----------------------------------------------

@pytest.fixture
def short_deadline(monkeypatch):
    """A refusal's body is given 0.05 s (15 s in use), and the attempts inside a request do not sleep."""
    monkeypatch.setattr(frontier_runtime, "ERROR_BODY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)


def _wired(backend, *answers):
    """A real httpx client with no read timeout, as a hosted provider's is; the last answer repeats."""
    calls = []

    def handler(request):
        calls.append(request)
        return answers[min(len(calls), len(answers)) - 1]()

    backend._client = httpx.AsyncClient(base_url="http://x/v1", transport=httpx.MockTransport(handler),
                                        timeout=httpx.Timeout(None, connect=15.0))
    return calls


async def test_a_plain_request_refused_with_its_body_left_open_is_not_held_for_ever(short_deadline, monkeypatch):
    b = _hosted(monkeypatch)
    bodies = []

    def refused():
        bodies.append(_OpenBody(b'{"error":'))
        return httpx.Response(503, headers={"retry-after": "7"}, stream=bodies[-1])

    calls = _wired(b, refused)
    try:
        with pytest.raises(openai_compat._RequestFailed) as failure:
            await asyncio.wait_for(b._post_retry(dict(_PAYLOAD)), 3)         # it never returned
    finally:
        await b._client.aclose()
    failed = failure.value
    assert (failed.status, failed.code, failed.retry_after) == (503, "idle_timeout", 7.0)
    assert "503" in str(failed) and "stalled" in str(failed)
    assert len(calls) == openai_compat._RETRY_ATTEMPTS and all(body.closed for body in bodies)


async def test_a_stalled_refusal_that_states_an_hour_is_reported_after_one_request(short_deadline, monkeypatch):
    b = _hosted(monkeypatch)
    calls = _wired(b, lambda: httpx.Response(429, headers={"retry-after": "3600"}, stream=_OpenBody()))
    try:
        with pytest.raises(openai_compat._RequestFailed) as failure:
            await asyncio.wait_for(b._post_retry(dict(_PAYLOAD)), 3)
    finally:
        await b._client.aclose()
    assert (failure.value.status, failure.value.retry_after, len(calls)) == (429, 3600.0, 1)


async def test_a_plain_requests_answers_are_read_as_before(short_deadline, monkeypatch):
    b = _hosted(monkeypatch)
    answer = {"choices": [{"message": {"content": "done", "tool_calls": []}}], "usage": {"prompt_tokens": 3}}
    calls = _wired(b, lambda: httpx.Response(200, json=answer))
    try:
        response = await asyncio.wait_for(b._post_retry(dict(_PAYLOAD)), 3)
        assert response.status_code == 200 and response.json() == answer and len(calls) == 1
        assert json.loads(calls[0].content)["messages"] == _PAYLOAD["messages"]
        assert calls[0].url.path == "/v1/chat/completions"
    finally:
        await b._client.aclose()

    calls = _wired(b, lambda: httpx.Response(503, json={"error": {"code": "overloaded", "message": "busy now"}}))
    try:
        with pytest.raises(openai_compat._RequestFailed) as failure:
            await asyncio.wait_for(b._post_retry(dict(_PAYLOAD)), 3)
    finally:
        await b._client.aclose()
    assert (failure.value.status, failure.value.code, failure.value.message) == (503, "overloaded", "busy now")
    assert len(calls) == openai_compat._RETRY_ATTEMPTS and '"busy now"' in str(failure.value)


async def test_an_answer_that_is_not_a_refusal_keeps_the_generation_timeout(short_deadline, monkeypatch):
    """A 200 is the reply itself: its body may take as long as it takes, and is not cut by the refusal's deadline."""
    b = _hosted(monkeypatch)
    body = _OpenBody(b'{"choices": [')
    _wired(b, lambda: httpx.Response(200, stream=body))
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(b._post_retry(dict(_PAYLOAD)), 0.3)       # six deadlines long, and still reading
    finally:
        await b._client.aclose()


async def test_a_client_that_only_has_post_is_called_as_before(monkeypatch):
    b = _hosted(monkeypatch)
    answer = {"choices": [{"message": {"content": "done", "tool_calls": []}}]}
    b._client = _PostClient([answer])
    response = await b._post_retry(dict(_PAYLOAD))
    assert response.json() == answer and b._client.attempts == 1
    assert b._client.posted[0]["messages"] == _PAYLOAD["messages"]


async def test_a_post_that_was_replaced_on_a_real_client_is_the_one_called(monkeypatch):
    b = _hosted(monkeypatch)
    sent = _wired(b, lambda: httpx.Response(500, text="the wire must not be reached"))
    posted = []

    async def post(url, json=None):
        posted.append((url, json))
        return _PostResp({"choices": [{"message": {"content": "patched", "tool_calls": []}}]})

    monkeypatch.setattr(b._client, "post", post, raising=False)
    try:
        response = await b._post_retry(dict(_PAYLOAD))
    finally:
        await b._client.aclose()
    assert response.json()["choices"][0]["message"]["content"] == "patched"
    assert [url for url, _ in posted] == ["/chat/completions"] and sent == []


async def test_the_chat_transports_plain_request_is_bounded_too(short_deadline, monkeypatch):
    answers = [lambda: httpx.Response(503, headers={"retry-after": "7"}, stream=_OpenBody(b"<html>")),
               lambda: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})]
    calls = []

    def handler(request):
        calls.append(request)
        return answers[min(len(calls), len(answers)) - 1]()

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(handler))
    transport = ChatCompletionsTransport(base_url="http://x/v1", api_key="made-up",
                                         timeout=httpx.Timeout(None, connect=15.0))
    try:
        refused = await asyncio.wait_for(transport.post(dict(_PAYLOAD)), 3)
        assert refused.status_code == 503 and refused.headers["retry-after"] == "7"
        assert refused.json()["error"]["code"] == "idle_timeout" and "stalled" in refused.text
        answered = await asyncio.wait_for(transport.post(dict(_PAYLOAD)), 3)
        assert answered.status_code == 200 and answered.json()["choices"][0]["message"]["content"] == "ok"
        assert calls[0].headers["authorization"] == "Bearer made-up" and calls[0].url.path == "/v1/chat/completions"
    finally:
        await transport.aclose()
