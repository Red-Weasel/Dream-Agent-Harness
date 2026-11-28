"""DREAM-714 (the owner, 2026-11-21, when Fable answered with his usage limit: [feedback]). A stated wait the turn sits out is its own state, said by the line by the
message box and by the conversations rail, instead of looking like a working turn."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from dream.core.backends import openai_compat
from dream.core.backends.base import Event
from test_backend_resilience import _ScriptedClient, _hosted, _text_round
from test_nested_view import open_nested, studio  # noqa: F401
from test_retry_after_wait_600 import _BUSY, _turn, clock  # noqa: F401  (clock is the fixture)


async def test_the_turn_says_what_it_waits_for_then_goes_on(clock, monkeypatch):
    b = _hosted(monkeypatch)
    events = await _turn(b, [_BUSY, _text_round("here now")])
    kinds = [e.kind for e in events if e.kind in ("system", "provider_wait", "assistant_done")]
    assert kinds == ["system", "provider_wait", "assistant_done"]                # said, held, then the answer
    held = next(e.data for e in events if e.kind == "provider_wait")
    notice = next(e.data for e in events if e.kind == "system")
    assert held["label"] == "Codex" and held["until_text"] == "08:15" and held["seconds"] == 3600 and held["limit"] is False
    assert held["until"] == clock.now                                            # the clock slept exactly to the stated time
    assert "until 08:15" in notice
    assert b.provider_wait_status() is None                                     # over once the turn went on


async def test_while_the_wait_lasts_the_session_reports_it_and_stop_clears_it(monkeypatch):
    monkeypatch.setattr(openai_compat, "_retry_delay", lambda attempt, wait: 0.0)
    b = _hosted(monkeypatch)
    b._client = _ScriptedClient([_BUSY])
    waiting = asyncio.Event()

    async def turn():
        async for event in b.ask("hi"):
            if event.kind == "provider_wait":
                waiting.set()
    task = asyncio.create_task(turn())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.sleep(0.05)
        held = b.provider_wait_status()
        assert held and held["label"] == "Codex" and held["seconds"] == 3600 and held["until"] > time.time() + 3500
        await b.interrupt()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert b.provider_wait_status() is None                                 # Stop ended it: nothing is held
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_the_activity_report_carries_the_wait_for_the_rail():
    from dream.tui.app import App
    held = {"label": "Claude · Anthropic", "until": 1.0, "until_text": "14:59", "seconds": 19440, "limit": True}
    meter = SimpleNamespace(summary=lambda: {"finished": False, "approval_pending": False})
    engine = SimpleNamespace(runtime_meter=meter, workspace="/w", backend=SimpleNamespace(provider_wait_status=lambda: held))
    assert App._studio_activity_info(SimpleNamespace(engine=engine))["run"] == {"finished": False, "approval_pending": False, "held": held}
    engine.backend = SimpleNamespace()                                          # a backend without the report
    assert App._studio_activity_info(SimpleNamespace(engine=engine))["run"]["held"] is None


def test_the_rail_words_a_held_turn_and_colours_it_as_attention():
    """The desktop rail's own rule, read from its source: a running row with a wait is 'Waiting for <who> · until
    <time>' in the attention colour, never the breathing green Working."""
    from pathlib import Path
    import dream
    source = (Path(dream.__file__).parent / "desktop" / "workspace_window.py").read_text()   # its module needs GTK
    assert "held = row.get('held') if state == 'running' and isinstance(row.get('held'), dict) else None" in source
    assert "word = f\"Waiting for {held.get('label') or 'the provider'} · until {held.get('until_text') or '?'}\"" in source
    assert "elif state in ('Reconnect', 'Needs attention', 'Still running', 'waiting', 'held'):" in source
    import dream.workspaces.host as host
    assert "self.registry.update(row, state=state, error=None, held=held)" in Path(host.__file__).read_text()


@pytest.mark.asyncio
async def test_the_line_by_the_message_box_says_the_wait_in_chat_and_in_lucid_dream(studio):
    async with studio(width=2554, height=1338) as s:
        page = s.page
        live = page.locator("#cw-live")
        await expect(live).to_have_text("Idle · waiting for your message")
        s.srv.bus.publish(Event("turn_start", {}))
        await expect(live).to_contain_text("Working")
        until = time.time() + 5 * 3600 + 23 * 60 + 58
        s.srv.bus.publish(Event("system", "Claude · Anthropic says this account's usage limit is reached and resets at 14:59 (about 5 hours 23 minutes). Dream will carry on then; press Stop to cancel."))
        s.srv.bus.publish(Event("provider_wait", {"label": "Claude · Anthropic", "until": until, "until_text": "14:59", "seconds": 19380, "limit": True}))
        await expect(live).to_contain_text("Waiting for Claude · Anthropic · usage limit resets at 14:59 · 5 h 23 min left · Stop to cancel")
        await expect(live).to_have_attribute("data-state", "waiting")
        await expect(page.locator("#cw-phase")).to_have_text("Waiting for Claude · Anthropic")
        await page.wait_for_timeout(1500)
        await expect(live).to_contain_text("5 h 23 min left")                  # what is left, not a clock counting up
        assert "nothing new" not in await live.inner_text()
        await open_nested(s)                                                    # the same line under Lucid Dream's composer
        await expect(page.locator("#dream-nested-page #cw-live")).to_contain_text("Waiting for Claude · Anthropic")
        s.srv.bus.publish(Event("text_delta", "ok"))                            # the provider came back: a working turn again
        await expect(live).to_contain_text("Working · Writing response")
        await expect(live).to_have_attribute("data-state", "working")
        s.srv.bus.publish(Event("provider_wait", {"label": "Grok", "until": until, "until_text": "14:59", "seconds": 60, "limit": False}))
        await expect(live).to_contain_text("Waiting for Grok · it asked Dream to wait until 14:59")
        s.srv.bus.publish(Event("turn_end", {}))                                # Stop pressed: idle
        await expect(live).to_have_text("Idle · waiting for your message")
        await expect(live).to_have_attribute("data-state", "idle")
