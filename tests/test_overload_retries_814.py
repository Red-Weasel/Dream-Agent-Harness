"""DREAM-814: a busy provider is waited out instead of ending the turn.

The owner, 2026-11-30, after a Codex turn ended on "server_is_overloaded: Our servers are currently overloaded":
[feedback]. Retry after 30 seconds, then every 60 seconds; stop only after five failures in a row. Codex's `server_is_overloaded` was not a failure Dream waited out at all; the waits were 3 s and
10 s. The same schedule covers a worker's request, which had no such retry."""
import asyncio

import pytest

from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import _passing_failure, _retry_notice, _ServerGenerationError
from test_backend_resilience import _backend, _hosted, _PostResp, _researcher, _ScriptedClient, _sse, _text_round, _tool

OVERLOADED = [_sse({"error": {"code": "server_is_overloaded",
                              "message": "Our servers are currently overloaded. Please try again later."}})]


def test_the_schedule_is_thirty_seconds_then_every_sixty_five_times():
    assert openai_compat._ROUND_RETRY_WAITS_S == (30.0, 60.0, 60.0, 60.0, 60.0)


def test_codex_overloaded_is_waited_out_and_a_spent_allowance_is_not():
    overloaded = _ServerGenerationError({"code": "server_is_overloaded", "message": "busy"})
    assert _passing_failure(overloaded)
    assert not _passing_failure(_ServerGenerationError({"code": "insufficient_quota", "message": "no"}))
    assert _retry_notice("Codex", overloaded, 1, 30.0) == "Codex server overloaded, retry 1/5 in 30 seconds."
    assert _retry_notice("Codex", overloaded, 2, 60.0) == "Codex server overloaded, retry 2/5 in 60 seconds."


@pytest.fixture
def instant(monkeypatch):
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.0,) * 5)      # five retries, no real wait


async def test_four_overloads_then_an_answer_carries_on(monkeypatch, instant):
    b = _hosted(monkeypatch)
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.0,) * 5)     # _hosted set two
    b._client = _ScriptedClient([OVERLOADED] * 4 + [_text_round("ok")])
    events = [ev async for ev in b.ask("hi")]
    said = [e.data for e in events if e.kind == "system" and ", retry " in e.data]
    assert said == [f"Codex server overloaded, retry {n}/5 in 0 seconds." for n in (1, 2, 3, 4)]
    assert events[-1].data["subtype"] == "success" and not [e for e in events if e.kind == "error"]
    assert [m["role"] for m in b.messages] == ["system", "user", "assistant"]


class _BusyThenFine:
    """A helper's plain request: the server is overloaded (no stated wait) for the first `busy` posts."""

    def __init__(self, busy):
        self.busy, self.attempts = busy, 0

    async def post(self, url, json=None):
        self.attempts += 1
        if self.attempts <= self.busy:
            return _PostResp({"error": {"code": "server_is_overloaded", "message": "busy"}}, status=503)
        return _PostResp({"choices": [{"message": {"role": "assistant", "content": "the report"},
                                       "finish_reason": "stop"}]})


async def test_a_helper_waits_out_an_overloaded_server_and_finishes(monkeypatch, instant):
    monkeypatch.setattr(openai_compat, "_retry_sleep", lambda seconds: asyncio.sleep(0), raising=False)

    async def handler(args):
        return {"content": [{"type": "text", "text": "x"}]}

    b = _backend([_tool("web_search", handler), _tool("recall", handler)], _researcher())
    b.provider.key, b.provider.label = "codex", "Codex"
    said = []
    real = b._agent_activity
    monkeypatch.setattr(b, "_agent_activity", lambda kind, **kw: (said.append(kw.get("text")), real(kind, **kw))[1])
    b._client = _BusyThenFine(busy=4)
    out, failed = await b._run_subagent("researcher", "t")
    assert not failed and "the report" in out
    assert "Codex server overloaded, retry 1/5 in 0 seconds." in said


async def test_six_overloads_in_a_row_stop_after_the_fifth_retry(monkeypatch, instant):
    b = _hosted(monkeypatch)
    monkeypatch.setattr(openai_compat, "_ROUND_RETRY_WAITS_S", (0.0,) * 5)     # _hosted set two
    b._client = _ScriptedClient([OVERLOADED])
    events = [ev async for ev in b.ask("hi")]
    assert sum(e.kind == "system" and ", retry " in e.data for e in events) == 5
    assert b._client.attempts == 6 and events[-1].data["is_error"]
    assert len([e for e in events if e.kind == "error"]) == 1
