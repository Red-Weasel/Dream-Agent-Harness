"""DREAM-600: a provider that says "try again later" is waited for, and the turn carries on by itself.

A hosted provider that kept answering 429 with `Retry-After: 3600` was given up on after about nine requests and
three minutes: the attempts inside one request honour a stated wait only up to 30 seconds, and the turn's two
fixed re-asks ignored it. The owner decided Dream waits as long as the provider states, as often as it states it,
says when it will ask again, and stops at once on Stop. A failure that states no wait is handled exactly as
before. No network and no real waiting: the wait's clock and sleep are replaced.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends import openai_compat
from dream.telemetry.runtime import RunMeter
from test_backend_resilience import (_backend, _hosted, _PostResp, _researcher, _ScriptedClient, _sse, _text_round,
                                     _tool)

_BUSY = (429, {"retry-after": "3600"})
# One whole request. DREAM-613: a refusal that states an hour is not asked again inside the request (it was, twice,
# about 30 seconds apart), so one response is the whole of it; this was three.
_REFUSED = [_BUSY]
_TODAY = "Codex HTTP 429: server busy"                   # the error a refused request has always ended with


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
    """07:15 on 19 November 2026 in a local time two hours ahead of UTC, so a message in UTC would be wrong."""
    monkeypatch.setenv("TZ", "XYZ-2")
    time.tzset()
    clock = _Clock(datetime(2026, 11, 19, 5, 15, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(openai_compat, "_retry_wall_clock", clock.time, raising=False)
    monkeypatch.setattr(openai_compat, "_retry_sleep", clock.sleep, raising=False)
    # DREAM-613: the wait is measured on a clock of its own, no longer on the wall clock; here one clock plays both.
    monkeypatch.setattr(openai_compat, "_retry_elapsed", clock.time, raising=False)
    # The attempts inside one request keep their own clamped wait (test_backend_resilience pins it); not slept here.
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)
    yield clock
    monkeypatch.undo()
    time.tzset()


async def _turn(backend, script):
    backend._client = _ScriptedClient(script)
    return [event async for event in backend.ask("hi")]


def _waits(events) -> list[str]:
    return [e.data for e in events if e.kind == "system" and "asked Dream to wait" in e.data]


def _re_asks(events) -> list[str]:
    return [e.data for e in events if e.kind == "system" and ", retry " in e.data]


def _errors(events) -> list[str]:
    return [e.data for e in events if e.kind == "error"]


def _as_today(backend, events, clock, requests=3, attempts=openai_compat._RETRY_ATTEMPTS) -> None:
    """The turn ended as it always did: the first request and the two fixed re-asks, one error, no stated wait.
    `attempts` is how many each request made: one where the refusal stated a wait longer than the attempts inside a
    request ever wait (DREAM-613)."""
    assert backend._client.attempts == requests * attempts
    assert len(_errors(events)) == 1 and events[-1].data["is_error"]
    assert not _waits(events) and clock.slept == []
    assert [m["role"] for m in backend.messages] == ["system", "user"]


# --- the decision: wait as stated, as often as stated, and carry on -------------------------------------------

async def test_a_provider_that_keeps_saying_wait_is_waited_for_and_the_turn_carries_on(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, _REFUSED * 3 + [_text_round("here now")])
    assert not _errors(events) and events[-1].data["subtype"] == "success"
    assert [e.data for e in events if e.kind == "assistant_done"] == ["here now"]
    assert len(_waits(events)) == 3 and not _re_asks(events)
    assert b._client.attempts == 3 + 1          # DREAM-613: one request per stated wait (it was three), and the answer
    assert clock.now - clock.start == 3 * 3600                    # each stated hour was waited in full
    assert max(clock.slept) <= openai_compat._RETRY_AFTER_SLICE_S
    assert [m["role"] for m in b.messages] == ["system", "user", "assistant"]     # a wait adds nothing to the history


async def test_there_is_no_count_of_waits_after_which_dream_gives_up(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, _REFUSED * 40 + [_text_round("a day and a half later")])
    assert len(_waits(events)) == 40 and events[-1].data["subtype"] == "success" and not _errors(events)


async def test_the_two_fixed_re_asks_are_still_whole_after_such_waits(clock, monkeypatch):
    b = _hosted(monkeypatch)
    dropped = [httpx.ReadError("connection reset")]              # a passing failure that states no wait
    events = await _turn(b, _REFUSED * 3 + [dropped, dropped, _text_round("ok")])
    assert len(_waits(events)) == 3 and events[-1].data["subtype"] == "success"
    assert [said.split(", retry ", 1)[1] for said in _re_asks(events)] == ["1/2 in 0 seconds.", "2/2 in 0 seconds."]
    assert b._client.attempts == 3 + 3          # DREAM-613: one request per stated wait, it was three


async def test_a_failure_without_a_stated_wait_after_such_waits_still_ends_after_two_re_asks(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, _REFUSED * 2 + [[httpx.ReadError("connection reset")]])
    assert len(_waits(events)) == 2 and len(_re_asks(events)) == 2
    assert len(_errors(events)) == 1 and events[-1].data["subtype"] == "stream_error"
    assert b._client.attempts == 2 + 3          # DREAM-613: one request per stated wait, it was three


@pytest.mark.parametrize("status,header,about", [(429, "5", "5 seconds"), (503, "120", "2 minutes"),
                                                  (500, "1", "1 second"), (429, "86400", "24 hours")])
async def test_any_passing_refusal_with_a_stated_wait_is_waited_for_in_full(clock, monkeypatch, status, header, about):
    b = _hosted(monkeypatch)
    # DREAM-613: a stated wait within the attempts' own clamp is still asked three times inside the request; a longer
    # one is handed to the turn after the first refusal (it was three for both).
    refusals = openai_compat._RETRY_ATTEMPTS if float(header) <= openai_compat._RETRY_MAX_WAIT_S else 1
    events = await _turn(b, [(status, {"retry-after": header})] * refusals + [_text_round("ok")])
    assert events[-1].data["subtype"] == "success" and len(_waits(events)) == 1
    assert b._client.attempts == refusals + 1
    assert f"(about {about})" in _waits(events)[0]
    assert clock.now - clock.start == float(header)


async def test_a_real_http_refusal_is_waited_for_through_the_real_client(clock, monkeypatch):
    b = _hosted(monkeypatch)
    calls = []

    def answer(request):
        calls.append(request)
        if len(calls) == 1:                     # DREAM-613: the one refusal of the request (it was three)
            return httpx.Response(429, headers={"Retry-After": "3600"},
                                  json={"error": {"code": "rate_limit_exceeded", "message": "Slow down."}})
        return httpx.Response(200, text="".join(line + "\n\n" for line in _text_round("back again")))

    b._client = httpx.AsyncClient(base_url="http://x/v1", transport=httpx.MockTransport(answer),
                                  timeout=httpx.Timeout(None, connect=15.0))
    try:
        events = [event async for event in b.ask("hi")]
    finally:
        await b._client.aclose()
    assert not _errors(events) and events[-1].data["subtype"] == "success"
    assert [e.data for e in events if e.kind == "assistant_done"] == ["back again"]
    assert len(_waits(events)) == 1 and len(calls) == 1 + 1
    assert clock.now - clock.start == 3600


async def test_a_wait_stated_as_an_http_date_is_followed_too(clock, monkeypatch):
    b = _hosted(monkeypatch)
    at = format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)
    events = await _turn(b, [(429, {"retry-after": at})] + [_text_round("ok")])      # DREAM-613: one refusal, not three
    assert events[-1].data["subtype"] == "success" and len(_waits(events)) == 1
    assert "(about 1 hour)" in _waits(events)[0] and 3590 < clock.now - clock.start <= 3600


# --- the wait is said in plain words, with the right local time -----------------------------------------------

async def test_each_wait_says_the_local_time_dream_will_ask_again(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, _REFUSED * 2 + [_text_round("ok")])
    assert _waits(events) == [
        "Codex asked Dream to wait until 08:15 (about 1 hour). Dream will try again then; press Stop to cancel.",
        "Codex asked Dream to wait until 09:15 (about 1 hour). Dream will try again then; press Stop to cancel."]


@pytest.mark.parametrize("seconds,said", [
    (1, "07:15 (about 1 second)"), (20, "07:15 (about 20 seconds)"), (60, "07:16 (about 1 minute)"),
    (3480, "08:13 (about 58 minutes)"), (3600, "08:15 (about 1 hour)"), (5400, "08:45 (about 1 hour 30 minutes)"),
    (17 * 3600, "00:15 on 20 November (about 17 hours)"), (86400, "07:15 on 20 November (about 24 hours)")])
def test_the_notice_names_the_time_and_the_date_when_it_is_not_today(clock, seconds, said):
    assert openai_compat._stated_wait_notice("Grok", seconds) == (
        f"Grok asked Dream to wait until {said}. Dream will try again then; press Stop to cancel.")


# --- Stop -----------------------------------------------------------------------------------------------------

async def test_stop_during_the_wait_ends_the_turn_at_once_and_sends_nothing_more(monkeypatch):
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)
    b = _hosted(monkeypatch)
    b._client = _ScriptedClient([_BUSY])                         # the real sleep: an hour nobody waits out
    events, waiting = [], asyncio.Event()

    async def turn():
        async for event in b.ask("hi"):
            events.append(event)
            if event.kind == "system" and "asked Dream to wait" in event.data:
                waiting.set()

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
        assert b._client.attempts == 1          # DREAM-613: the one refused request (it was three attempts)
        assert not [e for e in events if e.kind in ("error", "result")]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_the_wait_sleeps_through_the_callers_own_pause_and_ends_at_the_stated_time(clock):
    paused = []

    async def pause(seconds):
        paused.append(seconds)
        clock.now += 2000 if len(paused) == 1 else seconds      # the machine was suspended during the first slice

    await openai_compat._wait_stated(3600.0, pause)
    assert clock.now - clock.start == 3600                       # asked at the time the owner was told, not later
    assert len(paused) < 3600 / openai_compat._RETRY_AFTER_SLICE_S


# --- what must not change -------------------------------------------------------------------------------------

async def test_a_refusal_that_states_no_wait_ends_exactly_as_before(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, [(429, {})])
    _as_today(b, events, clock)
    assert _errors(events) == [_TODAY] and len(_re_asks(events)) == 2
    assert events[-1].data["subtype"] == "request_failed"


@pytest.mark.parametrize("header", ["0", "Wed, 21 Oct 2015 07:28:00 GMT"], ids=["zero", "a_date_already_past"])
async def test_a_stated_wait_that_is_already_over_needs_no_wait(clock, monkeypatch, header):
    b = _hosted(monkeypatch)
    events = await _turn(b, [(429, {"retry-after": header})])
    _as_today(b, events, clock)
    assert _errors(events) == [_TODAY] and len(_re_asks(events)) == 2


@pytest.mark.parametrize("header,named", [("-5", "-5 seconds"), ("nan", "nan seconds"), ("90000", "90,000 seconds"),
                                          ("inf", "inf seconds")])
async def test_a_stated_wait_that_cannot_be_believed_is_reported_as_before_and_named(clock, monkeypatch, header, named):
    b = _hosted(monkeypatch)
    events = await _turn(b, [(429, {"retry-after": header})])
    # DREAM-613: 25 hours and "inf" are longer than the attempts inside a request wait, so each request asks once.
    _as_today(b, events, clock, attempts=1 if header in ("90000", "inf") else openai_compat._RETRY_ATTEMPTS)
    assert len(_re_asks(events)) == 2
    assert _errors(events)[0].startswith(_TODAY) and named in _errors(events)[0]


async def test_a_date_more_than_a_day_away_is_not_followed_either(clock, monkeypatch):
    b = _hosted(monkeypatch)
    at = format_datetime(datetime.now(timezone.utc) + timedelta(days=3), usegmt=True)
    events = await _turn(b, [(429, {"retry-after": at})])
    _as_today(b, events, clock, attempts=1)     # DREAM-613: each request asks once (it was three times)
    assert _errors(events)[0].startswith(_TODAY) and "259," in _errors(events)[0]      # three days, in seconds


def test_which_stated_waits_are_followed():
    read = lambda value: openai_compat._stated_wait(SimpleNamespace(retry_after=value))  # noqa: E731
    assert read(3600.0) == (3600.0, "") and read(1) == (1.0, "") and read(86400.0) == (86400.0, "")
    assert read(None) == (None, "") and read(0.0) == (None, "") and read(True) == (None, "")
    for unbelievable, named in ((-1.0, "-1"), (-0.4, "-0.4"), (float("nan"), "nan"), (86400.5, "86,400"),
                                (2e6, "2,000,000"), (float("inf"), "inf")):
        seconds, note = read(unbelievable)
        assert seconds is None and f"wait {named} seconds" in note
    assert openai_compat._stated_wait(httpx.ReadError("no such field")) == (None, "")


async def test_a_refusal_after_part_of_a_reply_was_shown_is_not_waited_for_or_sent_again(clock, monkeypatch):
    b = _hosted(monkeypatch)
    cut = openai_compat._RequestFailed("HTTP 429: cut off", status=429)
    cut.retry_after = 3600.0
    dying = [_sse({"choices": [{"delta": {"content": "half an ans"}}]}), cut]
    events = await _turn(b, [dying, _text_round("would duplicate")])
    assert [e.data for e in events if e.kind == "text_delta"] == ["half an ans"]
    assert b._client.attempts == 1 and events[-1].data["subtype"] == "request_failed"
    assert not _waits(events) and clock.slept == []


async def test_a_bad_request_with_a_retry_after_is_not_waited_for(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, [(400, {"retry-after": "3600"}), _text_round("never reached")])
    assert b._client.attempts == 1 and len(_errors(events)) == 1
    assert not _waits(events) and clock.slept == []


async def test_a_local_engine_keeps_its_own_rules(clock):
    b = _backend()                                               # MachX: the lease decides, the turn never re-asks
    events = await _turn(b, [_BUSY])
    assert b._client.attempts == openai_compat._RETRY_ATTEMPTS and len(_errors(events)) == 1
    assert not _waits(events) and clock.slept == []


@pytest.mark.parametrize("helper", ["advisor", "scoped_ask"])
async def test_a_helpers_own_turn_reports_the_refusal_as_before(clock, monkeypatch, helper):
    b = _hosted(monkeypatch)
    if helper == "advisor":
        b.inspect_role = ("advisor", "council_http_consultation")
    else:
        b.tool_scope = frozenset({"remember"})
    events = await _turn(b, [_BUSY])
    # DREAM-613: each request asks once (it was three times). DREAM-632 (Codex 14a): and the turn makes ONE
    # request: a provider that said an hour is not asked again three and ten seconds later.
    _as_today(b, events, clock, requests=1, attempts=1)
    assert _errors(events) == [_TODAY]


class _BusyPosts:
    """A sub-agent's plain request, refused every time with an hour's stated wait."""

    def __init__(self):
        self.attempts = 0

    async def post(self, url, json=None):
        self.attempts += 1
        return _PostResp({"error": {"code": "rate_limit_exceeded", "message": "slow down"}}, status=429,
                         headers={"retry-after": "3600"})


async def test_a_sub_agents_refused_request_is_reported_as_before(clock, monkeypatch):
    async def handler(args):
        return {"content": [{"type": "text", "text": "x"}]}

    b = _backend([_tool("web_search", handler), _tool("recall", handler)], _researcher())
    b.provider.key, b.provider.label = "codex", "Codex"
    b._client = _BusyPosts()
    out, failed = await b._run_subagent("researcher", "t")
    assert failed and "researcher" in out and "429" in out
    assert b._client.attempts == 1 and clock.slept == []         # DREAM-613: reported after one request, not three


async def test_a_refused_request_carries_the_wait_its_refusal_stated(clock, monkeypatch):
    b = _hosted(monkeypatch)
    b._client = _BusyPosts()
    with pytest.raises(openai_compat._RequestFailed) as failure:
        await b._post_retry({"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert failure.value.status == 429 and failure.value.retry_after == 3600.0
    assert b._client.attempts == 1 and clock.slept == []         # a helper never waits here; DREAM-613: one request


async def test_no_wait_when_the_request_limit_leaves_none_to_send(clock, monkeypatch):
    b = _hosted(monkeypatch)
    b._http_request_limit, b._http_requests_started = 1, 0       # DREAM-613: the refused request is one, not three
    events = await _turn(b, [_BUSY])
    assert b._client.attempts == 1
    assert len(_errors(events)) == 1 and "request limit" in _errors(events)[0]
    assert not _waits(events) and clock.slept == []


def _meter(tmp_path, **limits) -> RunMeter:
    profile = SimpleNamespace(**{"max_run_tools": 10 ** 6, "max_run_tokens": None, "max_run_seconds": None,
                                 "max_wall_seconds": None, **limits})
    return RunMeter("s", 1, profile, tmp_path / "runtime.jsonl")


def _rows(meter: RunMeter, kind: str) -> list[dict]:
    lines = meter.path.read_text().splitlines() if meter.path.exists() else []
    return [row for row in map(json.loads, lines) if row["event"] == kind]


async def test_no_wait_when_the_runs_budget_is_already_spent(clock, monkeypatch, tmp_path):
    b = _hosted(monkeypatch)
    b.runtime_meter = _meter(tmp_path, max_run_tokens=100)

    class Spending(_ScriptedClient):
        def stream(self, method, url, json=None):
            b.runtime_meter.prompt_tokens = 100                  # the budget is spent by the time the refusal is read
            return super().stream(method, url, json=json)

    b._client = Spending([_BUSY])
    events = [event async for event in b.ask("hi")]
    assert b._client.attempts == 1              # DREAM-613: the one refused request (it was three attempts)
    assert events[-1].data["subtype"] == "run_budget" and "token budget" in _errors(events)[0]
    assert not _waits(events) and clock.slept == [] and not _rows(b.runtime_meter, "retry_after_wait")


async def test_each_wait_is_one_row_in_the_runtime_log(clock, monkeypatch, tmp_path):
    b = _hosted(monkeypatch)
    b.runtime_meter = _meter(tmp_path)
    events = await _turn(b, _REFUSED * 3 + [_text_round("ok")])
    assert events[-1].data["subtype"] == "success"
    rows = _rows(b.runtime_meter, "retry_after_wait")
    assert [(row["seconds"], row["status"]) for row in rows] == [(3600.0, 429)] * 3
    assert not _rows(b.runtime_meter, "request_retry")           # none of the fixed re-asks was used
