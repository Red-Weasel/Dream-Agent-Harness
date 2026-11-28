"""A batch of parallel calls starts no more than the turn's tool-call limit allows (DREAM-561, Codex audit).

With one call left and three helpers asked for together, all three used to start; the turn was ended at the first
result and the other two, already working, were cut off and recorded as "(interrupted -- no result recorded)".
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lease_isolation import isolated_lease_dir  # noqa: F401  (leases under tmp_path, never the live folder)

sys.path.insert(0, str(Path(__file__).parent))
from test_parallel_subagents import _Meter, _backend_for, _round, _task, _tool_msgs  # noqa: E402
from test_schema_deferral import _FakeClient, _text_round  # noqa: E402
from dream.core.backends.openai_compat import _INTERRUPTED, _NOT_RUN_LIMIT  # noqa: E402
from dream.core.budget import ToolBudget  # noqa: E402

pytestmark = pytest.mark.asyncio


async def _turn(backend, budget):
    """What Engine._ask does with the per-turn limit: count each announced call, end the turn at the result that
    reaches the limit."""
    backend.tool_allowance = budget.remaining
    stream = backend.ask("go")
    try:
        async for event in stream:
            if event.kind == "tool_use":
                budget.record()
            elif event.kind == "tool_result" and budget.exhausted():
                break
    finally:
        await stream.aclose()


def _three(monkeypatch):
    backend = _backend_for("openai")
    meter = _Meter()
    monkeypatch.setattr(backend, "_run_subagent", meter.run)
    backend._client = _FakeClient([_round([_task("c1", "one"), _task("c2", "two"), _task("c3", "three")]),
                                   _text_round("ok")])
    return backend, meter


async def test_with_one_call_left_only_one_helper_starts(monkeypatch):
    backend, meter = _three(monkeypatch)
    budget = ToolBudget(5)
    budget.count = 4
    await _turn(backend, budget)
    assert meter.order == ["start one", "end one"]                  # two and three used to start and be cut off
    assert [m["content"] for m in _tool_msgs(backend)] == ["did one", _NOT_RUN_LIMIT, _NOT_RUN_LIMIT]
    assert [m["tool_call_id"] for m in _tool_msgs(backend)] == ["c1", "c2", "c3"]      # every call still paired


async def test_with_two_left_two_run_together_and_both_results_are_kept(monkeypatch):
    backend, meter = _three(monkeypatch)
    budget = ToolBudget(5)
    budget.count = 3
    await _turn(backend, budget)
    assert meter.peak == 2 and "start three" not in meter.order
    assert [m["content"] for m in _tool_msgs(backend)] == ["did one", "did two", _NOT_RUN_LIMIT]


async def test_room_for_all_or_no_limit_changes_nothing(monkeypatch):
    for limit in (50, None):
        backend, meter = _three(monkeypatch)
        await _turn(backend, ToolBudget(limit))
        assert meter.peak == 3
        assert [m["content"] for m in _tool_msgs(backend)] == ["did one", "did two", "did three"]


async def test_a_call_cut_off_while_running_is_still_recorded_as_interrupted(monkeypatch):
    """Only a call that never started is said not to have run. One stopped mid-flight keeps the uncertain wording."""
    backend, meter = _three(monkeypatch)
    backend.tool_allowance = lambda: None                            # no limit: all three start together
    stream = backend.ask("go")
    async for event in stream:
        if event.kind == "tool_use":
            break                                                    # the consumer leaves at the first announcement
    await stream.aclose()
    assert [m["content"] for m in _tool_msgs(backend)] == [_INTERRUPTED] * 3


async def test_an_unreadable_allowance_is_no_limit():
    backend = _backend_for("openai")
    for source in (None, lambda: -1, lambda: "3", lambda: 1 / 0):
        backend.tool_allowance = source
        assert backend._calls_left() is None
    backend.tool_allowance = lambda: 0
    assert backend._calls_left() == 0


async def test_the_engine_takes_the_allowance_off_when_the_turn_ends():
    from dream.core.engine import Engine

    async def events():
        yield 1
        yield 2

    backend = SimpleNamespace(tool_allowance=lambda: 3)
    assert [e async for e in Engine._allowance_cleared(None, backend, events())] == [1, 2]
    assert backend.tool_allowance is None
    backend.tool_allowance = lambda: 3                               # and when the turn is ended early
    stream = Engine._allowance_cleared(None, backend, events())
    assert await stream.__anext__() == 1
    await stream.aclose()
    assert backend.tool_allowance is None
