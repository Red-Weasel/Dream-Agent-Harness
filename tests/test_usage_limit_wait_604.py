"""DREAM-604: a ChatGPT usage limit that says when it resets is waited for, and the turn carries on by itself.

DREAM-600 waits for a refusal that is passing (408/425/429/5xx) and carried a Retry-After header. The ChatGPT
sign-in's spent usage window is neither: the Codex transport turns it into an HTTP 400 on purpose, so it is never
asked again at once, and "usage limit reached, try again in about an hour" ended the turn. The answer itself says
when the limit resets (resets_at, resets_in_seconds). The owner decided Dream waits until then, says when it will
carry on, and stops at once on Stop. A usage limit that states no reset is reported exactly as before.

The ChatGPT endpoint is played in-process (httpx.MockTransport behind the real Codex transport); the wait's clock
and sleep are replaced, so nothing here reaches the network or really waits.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends import openai_compat
from dream.core.backends.transports import base, codex
from dream.core.backends.transports.codex import CodexResponsesTransport, usage_limit_text
from dream.telemetry.runtime import RunMeter
from test_backend_resilience import (_backend, _Ctx, _hosted, _researcher, _Resp, _ScriptedClient, _sse, _text_round,
                                     _tool)

FIXTURES = Path(__file__).parent / "transport_fixtures"
REPLY = (FIXTURES / "codex_text.sse").read_bytes()               # a streamed reply: "Hello, world."
HOUR = 3600.0
_START = datetime(2026, 11, 19, 5, 15, tzinfo=timezone.utc).timestamp()      # 07:15 local in the `clock` fixture
# What a usage limit has always ended the turn with: the transport's 400 and its friendly text.
_BODY = ('{"error": {"code": "usage_limit_reached", "message": '
         '"You have hit your ChatGPT usage limit (plus plan).%s"}, "status": 429}')
_TODAY = "Codex HTTP 400: " + _BODY
_NOTICE = ("Codex says this account's usage limit is reached and resets at %s. Dream will carry on then; "
           "press Stop to cancel.")


class _Clock:
    """A wall clock that moves only when the wait's own sleep is awaited."""

    def __init__(self, start: float):
        self.start = self.now = start
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture
def clock(monkeypatch):
    """07:15 on 19 November 2026 in a local time two hours ahead of UTC, for Dream and for the transport alike."""
    monkeypatch.setenv("TZ", "XYZ-2")
    time.tzset()
    clock = _Clock(_START)
    monkeypatch.setattr(openai_compat, "_retry_wall_clock", clock.time)
    monkeypatch.setattr(openai_compat, "_retry_sleep", clock.sleep)
    # DREAM-613: the wait is measured on a clock of its own, no longer on the wall clock; here one clock plays both.
    monkeypatch.setattr(openai_compat, "_retry_elapsed", clock.time)
    monkeypatch.setattr(codex, "time", SimpleNamespace(time=clock.time))     # resets_at is read against this clock
    yield clock
    monkeypatch.undo()
    time.tzset()


class _Signed:
    """A made-up sign-in: no real token, and no network behind it."""

    async def current(self):
        return SimpleNamespace(provider="codex", access="made-up-token", account="acct_604", project=None)

    async def bearer(self):
        return "made-up-token"


def _limit(**reset) -> dict:
    """The `error` object of ChatGPT's usage-limit answer (tests/transport_fixtures/codex_usage_limit.json)."""
    return {"type": "usage_limit_reached", "code": "usage_limit_reached",
            "message": "The usage limit has been reached for this account.", "plan_type": "plus", **reset}


class _ChatGPT:
    """The endpoint. Each step is "ok" (the streamed reply), a usage-limit `error` object, or a function of the
    clock's time returning one; every limit is answered as ChatGPT does, HTTP 429. The last step repeats."""

    def __init__(self, steps, *, clock=None, headers=None, on_request=None):
        self.steps, self.clock, self.headers, self.on_request = list(steps), clock, headers or {}, on_request
        self.requests: list[httpx.Request] = []
        self.at: list[float] = []                # the clock's time at each request, counted from its start

    def __call__(self, request: httpx.Request) -> httpx.Response:
        step = self.steps[min(len(self.requests), len(self.steps) - 1)]
        self.requests.append(request)
        if self.clock is not None:
            self.at.append(self.clock.now - self.clock.start)
        if self.on_request is not None:
            self.on_request()
        if step == "ok":
            return httpx.Response(200, content=REPLY, headers={"content-type": "text/event-stream"})
        error = step(self.clock.now) if callable(step) else step
        return httpx.Response(429, json={"error": error}, headers=self.headers)


def _in_an_hour(now: float) -> dict:
    return _limit(resets_at=int(now) + 3600)


def _codex(monkeypatch, wire, backend=None):
    """A hosted backend whose requests go through the real Codex transport to `wire`."""
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(wire))
    b = backend or _hosted(monkeypatch)
    b._transport = CodexResponsesTransport(credentials=_Signed(), session_id="session-604", model_card={"id": "m"},
                                           base_url="http://127.0.0.1:9/backend-api")
    return b


async def _turn(b):
    await b._transport.open()
    try:
        return [event async for event in b.ask("hi")]
    finally:
        await b._transport.aclose()


def _margin() -> float:
    """The moment after a limit's stated reset at which Dream asks again (the reset is stated to the second)."""
    return openai_compat._LIMIT_RESET_MARGIN_S


def _waits(events) -> list[str]:
    return [e.data for e in events if e.kind == "system" and "usage limit is reached" in e.data]


def _any_wait_or_re_ask(events) -> list[str]:
    return [e.data for e in events if e.kind == "system" and any(
        said in e.data for said in ("usage limit is reached", "asked Dream to wait", "trying again"))]


def _errors(events) -> list[str]:
    return [e.data for e in events if e.kind == "error"]


def _as_today(b, wire, events, clock, said: str) -> None:
    """The turn ended as a usage limit always did: one request, one error, nothing waited for or asked again."""
    assert len(wire.requests) == 1
    assert _errors(events) == [said] and events[-1].data["is_error"]
    assert events[-1].data["subtype"] == "request_failed" and events[-1].data["failure"]["status"] == 400
    assert not _any_wait_or_re_ask(events) and clock.slept == []
    assert [m["role"] for m in b.messages] == ["system", "user"]


# --- the decision: wait until the stated reset, as often as it is stated, and carry on ------------------------

async def test_a_usage_limit_that_resets_in_an_hour_is_waited_for_and_the_turn_carries_on(clock, monkeypatch):
    wire = _ChatGPT([_in_an_hour, "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    assert not _errors(events) and events[-1].data["subtype"] == "success"
    assert [e.data for e in events if e.kind == "assistant_done"] == ["Hello, world."]
    assert _waits(events) == [_NOTICE % "08:15 (about 1 hour)"]
    assert len(wire.requests) == 2                                # the refused request, and the same one again
    assert json.loads(wire.requests[1].content)["input"] == json.loads(wire.requests[0].content)["input"]
    assert 0 < _margin() <= 10
    assert wire.at == [0.0, HOUR + _margin()]                     # never at once: a moment after the stated reset
    assert clock.now - clock.start == HOUR + _margin()
    assert max(clock.slept) <= openai_compat._RETRY_AFTER_SLICE_S
    assert [m["role"] for m in b.messages] == ["system", "user", "assistant"]     # a wait adds nothing to the history


async def test_the_same_answer_twice_in_a_row_is_waited_for_twice(clock, monkeypatch):
    wire = _ChatGPT([_in_an_hour, _in_an_hour, "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    assert not _errors(events) and events[-1].data["subtype"] == "success"
    assert _waits(events) == [_NOTICE % "08:15 (about 1 hour)", _NOTICE % "09:15 (about 1 hour)"]
    assert wire.at == [0.0, HOUR + _margin(), 2 * (HOUR + _margin())]


async def test_there_is_no_count_of_such_waits_after_which_dream_gives_up(clock, monkeypatch):
    wire = _ChatGPT([_limit(resets_in_seconds=600)] * 30 + ["ok"], clock=clock)
    events = await _turn(_codex(monkeypatch, wire))
    assert len(_waits(events)) == 30 and events[-1].data["subtype"] == "success" and not _errors(events)
    assert len(wire.requests) == 31


@pytest.mark.parametrize("reset,said", [
    ({"resets_in_seconds": 3600}, "08:15 (about 1 hour)"),                     # a duration
    ({"resets_at": 0, "resets_in_seconds": 600}, "07:25 (about 10 minutes)"),   # the fixture's own shape
    ({"resets_at": int(_START) + 3600}, "08:15 (about 1 hour)"),                # a time, in unix seconds
    ({"resets_at": int(_START) + 3600, "resets_in_seconds": 1800}, "07:45 (about 30 minutes)"),
    ({"resets_in_seconds": 20}, "07:15 (about 20 seconds)"),
    ({"resets_in_seconds": 86400}, "07:15 on 20 November (about 24 hours)"),
], ids=["duration", "fixture_shape", "timestamp", "both_fields", "seconds", "a_whole_day"])
async def test_the_wait_is_the_providers_own_reset_field(clock, monkeypatch, reset, said):
    wire = _ChatGPT([_limit(**reset), "ok"], clock=clock)
    events = await _turn(_codex(monkeypatch, wire))
    assert events[-1].data["subtype"] == "success" and _waits(events) == [_NOTICE % said]
    assert len(wire.requests) == 2


async def test_the_limits_own_reset_is_followed_not_a_retry_after_header_beside_it(clock, monkeypatch):
    wire = _ChatGPT([_in_an_hour, "ok"], clock=clock, headers={"retry-after": "30"})
    events = await _turn(_codex(monkeypatch, wire))
    assert events[-1].data["subtype"] == "success" and _waits(events) == [_NOTICE % "08:15 (about 1 hour)"]
    assert len(wire.requests) == 2 and clock.now - clock.start == HOUR + _margin()


def test_the_notice_says_what_it_is_in_dream_600s_time_format(clock):
    assert openai_compat._stated_wait_notice("Codex", 3600.0, True) == _NOTICE % "08:15 (about 1 hour)"
    assert openai_compat._stated_wait_notice("ChatGPT · Codex", 5400.0, limit=True) == (
        "ChatGPT · Codex says this account's usage limit is reached and resets at 08:45 (about 1 hour 30 minutes). "
        "Dream will carry on then; press Stop to cancel.")
    assert openai_compat._stated_wait_notice("Codex", 17 * 3600.0, True) == (
        _NOTICE % "00:15 on 20 November (about 17 hours)")
    # A wait that is not for a usage limit is said as DREAM-600 says it.
    assert openai_compat._stated_wait_notice("Codex", 3600.0) == (
        "Codex asked Dream to wait until 08:15 (about 1 hour). Dream will try again then; press Stop to cancel.")


# --- Stop -----------------------------------------------------------------------------------------------------

async def test_stop_during_the_wait_ends_the_turn_at_once_and_sends_nothing_more(monkeypatch):
    wire = _ChatGPT([_limit(resets_in_seconds=3600), "ok"])       # the real sleep: an hour nobody waits out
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
        await asyncio.sleep(0.05)                                # the wait itself has begun
        assert not task.done()
        pressed = time.monotonic()
        await b.interrupt()
        with pytest.raises(asyncio.CancelledError):              # how a stopped turn has always ended
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert time.monotonic() - pressed < 0.5
        assert len(wire.requests) == 1
        assert not [e for e in events if e.kind in ("error", "result")]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await b._transport.aclose()


# --- what must not change -------------------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"retry-after": "30"}], ids=["bare", "with_a_retry_after_header"])
async def test_a_usage_limit_that_states_no_reset_ends_exactly_as_before(clock, monkeypatch, headers):
    wire = _ChatGPT([_limit(), "ok"], clock=clock, headers=headers)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    _as_today(b, wire, events, clock, _TODAY % "")
    assert events[-1].data["failure"]["code"] == "usage_limit_reached"


@pytest.mark.parametrize("reset,text", [
    ({"resets_at": 0}, ""), ({"resets_in_seconds": 0}, ""), ({"resets_at": None, "resets_in_seconds": None}, ""),
    ({"resets_at": "soon"}, ""), ({"resets_in_seconds": -5}, ""), ({"resets_at": True}, ""),
    ({"resets_at": int(_START) - 90}, " Try again in ~0 min."),                 # a reset already past
], ids=["zero_time", "zero_duration", "nulls", "a_word", "negative", "a_flag", "already_past"])
async def test_a_reset_field_that_states_nothing_or_is_over_is_no_wait(clock, monkeypatch, reset, text):
    wire = _ChatGPT([_limit(**reset), "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    _as_today(b, wire, events, clock, _TODAY % text)


async def test_a_reset_three_days_away_is_reported_as_before_and_names_the_time(clock, monkeypatch):
    wire = _ChatGPT([_limit(resets_at=int(clock.now) + 3 * 86400), "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    events = await _turn(b)
    today = _TODAY % " Try again in ~4320 min."
    _as_today(b, wire, events, clock, today + (" (The limit resets at 07:15 on 22 November. Dream waits by itself "
                                               "only for a reset within 24 hours, so it did not wait for this one.)"))


def test_which_limit_resets_are_followed(clock):
    def read(seconds):
        refusal = openai_compat._RequestFailed("x", status=400, retry_after=seconds, limit=True)
        return openai_compat._stated_wait(refusal)

    assert read(3600.0) == (3600.0, "") and read(86400.0) == (86400.0, "")
    assert read(0.0) == (None, "") and read(None) == (None, "")
    seconds, note = read(86400.5)
    assert seconds is None and "resets at 07:15 on 20 November" in note
    seconds, note = read(1e15)                                   # no such date: named as DREAM-600 names it
    assert seconds is None and "1,000,000,000,000,000 seconds" in note
    for unbelievable in (-1.0, float("nan"), float("inf")):
        seconds, note = read(unbelievable)
        assert seconds is None and "seconds" in note and "resets at" not in note
    # The same figure on a refusal that is not a usage limit keeps DREAM-600's sentence.
    plain = openai_compat._stated_wait(openai_compat._RequestFailed("x", status=429, retry_after=86400.5))
    assert plain[0] is None and "86,400 seconds" in plain[1] and "resets at" not in plain[1]


async def test_a_limit_after_part_of_a_reply_was_shown_is_not_waited_for_or_sent_again(clock, monkeypatch):
    b = _hosted(monkeypatch)
    cut = openai_compat._RequestFailed("HTTP 400: usage limit", status=400, code="usage_limit_reached",
                                       retry_after=3600.0, limit=True)
    b._client = _ScriptedClient([[_sse({"choices": [{"delta": {"content": "half an ans"}}]}), cut],
                                 _text_round("would duplicate")])
    events = [event async for event in b.ask("hi")]
    assert [e.data for e in events if e.kind == "text_delta"] == ["half an ans"]
    assert b._client.attempts == 1 and events[-1].data["subtype"] == "request_failed"
    assert not _any_wait_or_re_ask(events) and clock.slept == []


class _Refused:
    """A refusal as a transport hands it over: a status, a body, and what it read of the limit's reset."""

    def __init__(self, status: int, limit_wait, headers=None):
        self.status_code, self.limit_wait, self.headers = status, limit_wait, headers or {}

    async def aread(self):
        return b"refused"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _RefusingClient:
    def __init__(self, *steps):
        self.steps, self.attempts = steps, 0

    def stream(self, method, url, json=None):
        self.attempts += 1
        return self.steps[min(self.attempts, len(self.steps)) - 1]


async def test_a_reset_any_transport_read_is_waited_for_on_a_hosted_provider(clock, monkeypatch):
    b = _hosted(monkeypatch)
    b._client = _RefusingClient(_Refused(400, 3600.0), _Ctx(resp=_Resp(_text_round("ok"))))
    events = [event async for event in b.ask("hi")]
    assert events[-1].data["subtype"] == "success" and _waits(events) == [_NOTICE % "08:15 (about 1 hour)"]
    assert b._client.attempts == 2 and clock.now - clock.start == HOUR + _margin()


async def test_a_local_engine_keeps_its_own_rules(clock):
    b = _backend()                                               # MachX: the lease decides, the turn never waits
    b._client = _RefusingClient(_Refused(400, 3600.0))
    events = [event async for event in b.ask("hi")]
    assert b._client.attempts == 1 and len(_errors(events)) == 1
    assert not _any_wait_or_re_ask(events) and clock.slept == []


@pytest.mark.parametrize("not_a_number", [None, True, "3600", object()], ids=["none", "a_flag", "a_word", "an_object"])
async def test_only_a_number_from_the_transport_is_a_stated_reset(clock, monkeypatch, not_a_number):
    b = _hosted(monkeypatch)
    b._client = _RefusingClient(_Refused(400, not_a_number, {"retry-after": "3600"}))
    events = [event async for event in b.ask("hi")]
    assert b._client.attempts == 1 and _errors(events) == ["Codex HTTP 400: refused"]
    assert not _any_wait_or_re_ask(events) and clock.slept == []


async def test_a_passing_refusal_keeps_its_retry_after_and_dream_600s_words(clock, monkeypatch):
    b = _hosted(monkeypatch)                                     # no usage limit: the header is the stated wait
    # DREAM-613: one refusal is the whole request (it was three).
    b._client = _ScriptedClient([(429, {"retry-after": "3600"}), _text_round("ok")])
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)
    events = [event async for event in b.ask("hi")]
    assert events[-1].data["subtype"] == "success" and not _waits(events)
    assert [e.data for e in events if e.kind == "system" and "asked Dream to wait" in e.data] == [
        "Codex asked Dream to wait until 08:15 (about 1 hour). Dream will try again then; press Stop to cancel."]
    assert clock.now - clock.start == HOUR                       # exactly the stated wait: the margin is a limit's


@pytest.mark.parametrize("helper", ["advisor", "scoped_ask"])
async def test_a_helpers_own_turn_reports_the_limit_as_before(clock, monkeypatch, helper):
    wire = _ChatGPT([_in_an_hour, "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    if helper == "advisor":
        b.inspect_role = ("advisor", "council_http_consultation")
    else:
        b.tool_scope = frozenset({"remember"})
    events = await _turn(b)
    _as_today(b, wire, events, clock, _TODAY % " Try again in ~60 min.")


async def test_a_sub_agents_request_is_refused_as_before(clock, monkeypatch):
    async def handler(args):
        return {"content": [{"type": "text", "text": "x"}]}

    wire = _ChatGPT([_in_an_hour], clock=clock)
    b = _codex(monkeypatch, wire, _backend([_tool("web_search", handler), _tool("recall", handler)], _researcher()))
    b.provider.key, b.provider.label = "codex", "Codex"
    await b._transport.open()
    try:
        out, failed = await b._run_subagent("researcher", "t")
    finally:
        await b._transport.aclose()
    assert failed and out == "(subagent 'researcher' HTTP 400: " + _BODY % " Try again in ~60 min." + ")"
    assert clock.slept == [] and len(wire.requests) == 1


async def test_no_wait_when_the_request_limit_leaves_none_to_send(clock, monkeypatch):
    wire = _ChatGPT([_in_an_hour, "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    b._http_request_limit, b._http_requests_started = 1, 0
    events = await _turn(b)
    assert len(wire.requests) == 1 and _errors(events) == [_TODAY % " Try again in ~60 min."]
    assert not _any_wait_or_re_ask(events) and clock.slept == []


def _meter(tmp_path, **limits) -> RunMeter:
    profile = SimpleNamespace(**{"max_run_tools": 10 ** 6, "max_run_tokens": None, "max_run_seconds": None,
                                 "max_wall_seconds": None, **limits})
    return RunMeter("s", 1, profile, tmp_path / "runtime.jsonl")


def _rows(meter: RunMeter, kind: str) -> list[dict]:
    lines = meter.path.read_text().splitlines() if meter.path.exists() else []
    return [row for row in map(json.loads, lines) if row["event"] == kind]


async def test_no_wait_when_the_runs_budget_is_already_spent(clock, monkeypatch, tmp_path):
    def spend():
        b.runtime_meter.prompt_tokens = 100                      # spent by the time the refusal is read

    wire = _ChatGPT([_in_an_hour, "ok"], clock=clock, on_request=spend)
    b = _codex(monkeypatch, wire)
    b.runtime_meter = _meter(tmp_path, max_run_tokens=100)
    events = await _turn(b)
    assert len(wire.requests) == 1 and _errors(events) == [_TODAY % " Try again in ~60 min."]
    assert not _any_wait_or_re_ask(events) and clock.slept == [] and not _rows(b.runtime_meter, "retry_after_wait")


async def test_each_wait_is_one_row_in_the_runtime_log(clock, monkeypatch, tmp_path):
    wire = _ChatGPT([_in_an_hour, _in_an_hour, "ok"], clock=clock)
    b = _codex(monkeypatch, wire)
    b.runtime_meter = _meter(tmp_path)
    events = await _turn(b)
    assert events[-1].data["subtype"] == "success"
    rows = _rows(b.runtime_meter, "retry_after_wait")
    assert [(row["seconds"], row["status"], row["usage_limit"]) for row in rows] == [(3600.0, 400, True)] * 2
    assert not _rows(b.runtime_meter, "request_retry")           # a usage limit is never one of the fixed re-asks


# --- the transport: what ChatGPT said about the reset, and nothing else changed ---------------------------------

def test_the_wait_comes_from_the_providers_own_field_or_there_is_none():
    now, usage_limit_wait = _START, codex.usage_limit_wait
    assert usage_limit_wait({"resets_in_seconds": 600}, now=now) == 600.0
    assert usage_limit_wait({"resets_at": now + 90}, now=now) == 90.0
    assert usage_limit_wait({"resets_at": int(now) + 3 * 86400}, now=now) == 3 * 86400.0
    assert usage_limit_wait({"resets_at": now + 90, "resets_in_seconds": 45}, now=now) == 45.0
    assert usage_limit_wait({"resets_at": 0, "resets_in_seconds": 600}, now=now) == 600.0
    assert usage_limit_wait({"resets_at": now + 90, "resets_in_seconds": 0}, now=now) == 90.0
    assert usage_limit_wait({"resets_at": now - 90}, now=now) == 0.0             # already past: nothing to wait for
    for nothing in ({}, {"resets_at": 0}, {"resets_at": None}, {"resets_in_seconds": None}, {"resets_at": "2026-11-19"},
                    {"resets_at": True}, {"resets_in_seconds": -1}, {"resets_at": float("nan")},
                    {"resets_in_seconds": float("inf")}, {"plan_type": "plus", "message": "try again in an hour"}):
        assert usage_limit_wait(nothing, now=now) is None
    # The friendly text names the same reset, and none when none was stated.
    assert usage_limit_text({"plan_type": "Plus", "resets_at": now + 600}, now=now) == (
        "You have hit your ChatGPT usage limit (plus plan). Try again in ~10 min.")
    assert usage_limit_text({"resets_at": 0, "resets_in_seconds": 600}, now=now) == (
        "You have hit your ChatGPT usage limit. Try again in ~10 min.")
    assert usage_limit_text({"plan_type": "pro"}, now=now) == "You have hit your ChatGPT usage limit (pro plan)."
    assert usage_limit_text({"resets_at": 0}, now=now) == "You have hit your ChatGPT usage limit."


async def _refusal(monkeypatch, response: httpx.Response):
    """(status, headers, body, limit_wait) of one refused request, as the backend receives it from the transport."""
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(lambda request: response))
    transport = CodexResponsesTransport(credentials=_Signed(), session_id="s", model_card={"id": "m"},
                                        base_url="http://127.0.0.1:9/backend-api")
    await transport.open()
    try:
        async with transport.stream({"model": "m", "messages": [{"role": "user", "content": "hi"}]}) as resp:
            return resp.status_code, dict(resp.headers), json.loads(await resp.aread()), resp.limit_wait
    finally:
        await transport.aclose()


async def test_the_transport_hands_over_the_reset_beside_an_unchanged_answer(clock, monkeypatch):
    limit = json.loads((FIXTURES / "codex_usage_limit.json").read_text())
    limit["error"]["resets_at"] = int(clock.now) + 600
    status, headers, body, wait = await _refusal(monkeypatch, httpx.Response(429, json=limit,
                                                                             headers={"retry-after": "30"}))
    assert status == 400 and headers["retry-after"] == "30"      # still not retryable, its header still the wire's
    assert body == {"error": {"code": "usage_limit_reached",
                              "message": "You have hit your ChatGPT usage limit (plus plan). Try again in ~10 min."},
                    "status": 429}                               # nothing added to the body the owner may be shown
    assert wait == 600.0

    status, _, body, wait = await _refusal(monkeypatch, httpx.Response(429, json={"error": _limit()}))
    assert status == 400 and wait is None
    assert body["error"]["message"] == "You have hit your ChatGPT usage limit (plus plan)."

    # Any other refusal states no limit reset, whatever fields it carries: its Retry-After stays DREAM-600's.
    busy = {"error": {"code": "rate_limit_exceeded", "message": "Slow down.", "resets_in_seconds": 7}}
    status, headers, body, wait = await _refusal(monkeypatch, httpx.Response(429, json=busy,
                                                                             headers={"retry-after": "7"}))
    assert status == 429 and headers["retry-after"] == "7" and wait is None
    assert body == {"error": {"code": "rate_limit_exceeded", "message": "Slow down."}, "status": 429}
    status, _, body, wait = await _refusal(monkeypatch, httpx.Response(502, text="<html>bad gateway</html>"))
    assert status == 502 and wait is None and body["error"]["code"] == "http_502"
