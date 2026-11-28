"""DREAM-766 (the engine session, 2026-11-25: 37 of 125 and 36 of 156 headless Dream sessions refused at their first
step with "lease_refused", twelve sessions sharing one `ie serve --parallel 12`). A cut-off request's lease record is
cleared when the engine reports a free lane, not only when it is idle; with every lane busy, work queued, or no lane
count reported, the old rule stands. Model-free: the engine's /health report is scripted."""
import asyncio

import pytest

from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import _EngineReport, _RequestFailed
from test_local_request_coordination import local_backend
from test_schema_deferral import _FakeClient, _text_round


async def cut_off(tmp_path):
    a = local_backend(tmp_path)
    entered = asyncio.Event()

    class Hang:
        async def post(self, *args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
    a._client = Hang()
    task = asyncio.create_task(a._post_with_retry({}))
    await entered.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert a.coordination_status()["state"] == "uncertain"


def reporting(b, report):
    asked = []

    async def activity(generation):
        asked.append(report)
        return report
    b._engine_activity = activity
    return asked


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(openai_compat, "_LEASE_WAIT_S", 0.3)
    monkeypatch.setattr(openai_compat, "_LEASE_POLL_S", 0.05)


async def test_a_cut_off_record_is_cleared_when_the_shared_engine_has_a_free_lane(tmp_path, quick):
    await cut_off(tmp_path)
    b = local_backend(tmp_path)
    asked = reporting(b, _EngineReport("busy", "still reports 11 requests in flight and 0 queued", 11, 0, 12))
    b._client = _FakeClient([_text_round("sent")])
    events = [e async for e in b.ask("hello")]
    assert not any(e.kind == "error" for e in events), [e.data for e in events if e.kind == "error"]
    assert [e.data for e in events if e.kind == "assistant_done"] == ["sent"]
    assert asked and b.coordination_status()["state"] == "idle"


@pytest.mark.parametrize("report", [
    _EngineReport("busy", "still reports 12 requests in flight and 0 queued", 12, 0, 12),     # every lane busy
    _EngineReport("busy", "still reports 3 requests in flight and 2 queued", 3, 2, 12),       # work is waiting
    _EngineReport("busy", "still reports 1 request in flight and 0 queued", 1, 0, None),      # lanes not reported
])
async def test_without_a_free_lane_the_old_rule_stands(tmp_path, quick, report):
    await cut_off(tmp_path)
    b = local_backend(tmp_path)
    reporting(b, report)
    b._client = object()                                   # nothing may be sent
    with pytest.raises(_RequestFailed, match="uncertain"):
        await b._post_with_retry({})
    assert b.coordination_status()["state"] == "uncertain"
