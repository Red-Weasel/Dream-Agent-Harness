"""Progress-guard identity checks through Engine's real tool-event consumer."""
import pytest

from dream import config
from dream.core.progress_guard import PLAN_NUDGE_AFTER
from dream.core.backends.base import Event
from test_fresh_start import live  # noqa: F401


CALLS = PLAN_NUDGE_AFTER      # as many calls as it takes for the plan to be mentioned once (40; it was 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("identity,reads,plan_notes", [
    ("update_plan", 0, 0),
    ("own:update_plan", 0, 0),
    ("mcp__other__update_plan", 0, 1),
    ("own:read_file", CALLS, 1),
    ("mcp__other__read_file", 0, 1),
    ("own:remember", CALLS, 1),
])
async def test_engine_preserves_tool_identity_for_progress_guard(live, monkeypatch, identity, reads, plan_notes):
    name = identity.replace("own:", f"mcp__{config.MCP_SERVER_NAME}__")
    plan = live.workspace / "PLAN.md"
    plan.write_text("# Unchanged plan\n")

    async def ask(_prompt):
        # A fake provider event stream, without dispatching tools or contacting a model.
        for _ in range(CALLS):
            yield Event("tool_use", {"name": name, "input": {}})
        yield Event("result", {"subtype": "success", "is_error": False})

    monkeypatch.setattr(live.backend, "ask", ask)
    events = [event async for event in live.ask_chat("Check progress")]
    assert not [event for event in events if event.kind == "error"]
    assert live._progress_guard.reads == reads
    notes = [turn["content"] for turn in live.store.session_turns(live.session_id, limit=1000)
             if turn.get("tool_name") == "dream:progress_guard"]
    assert sum("update it with update_plan" in note for note in notes) == plan_notes
    # the read-only note comes at 12 steps and then every 6: 12, 18, 24, 30, 36 within these calls
    assert sum("consecutive read-only" in note for note in notes) == (1 + (CALLS - 12) // 6 if reads else 0)
    assert plan.read_text() == "# Unchanged plan\n"
