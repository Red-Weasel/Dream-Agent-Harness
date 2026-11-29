"""A helper of the owner's own conversation is not stopped by rules made for Bots, and its chip leads to it
(DREAM-805).

Owner, 2026-11-29: his main model, in Auto with Auto Sandman on, had started four helpers. Each stood at "Needs
your OK"; the chip opened a panel that said there were no agents, so there was nothing to approve; and
approving in the chat did not count. The questions were a folder listing outside the project folder and a tool
program: Dream's own rules allow both in every mode.

What must hold: a helper reads what the conversation that started it reads, without the owner being asked; a
tool Dream has not classified is decided by Dream's rules, not asked about afresh; what is off limits is still
refused; a write outside the folder is still asked about; an email send and a purchase are still confirmed; a
Bot left to itself is asked exactly as before; and the panel lists every helper of the conversation."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dream.bots import host as bots_host
from dream.bots.host import BotHost
from dream.core.session_agents import _ProjectBotHost
from dream.gui.dream_agents import AgentRuntime

PREFERENCES = {"ask_before_external_email": True, "ask_before_purchases": True, "flag_unexpected_actions": True}


def bot_rule(name, args, workspace):
    """A Bot's own rules, as dream.bots.policy.refuse answers for these calls."""
    path = str(args.get("path") or "")
    if ".ssh" in path:
        return "deny", "Bots keeps this path off limits for bots"
    if path.startswith("/elsewhere"):
        return "ask", "this path is outside the bot's own folder"
    return None


def a_host(kind, permission, monkeypatch, tmp_path):
    monkeypatch.setattr(bots_host.runner_settings, "read", lambda: {"preferences": dict(PREFERENCES)})
    host = object.__new__(kind)
    host.procs = {"b": SimpleNamespace(instance=None, always=set(), current=None)}
    host._bot = lambda bot_id: SimpleNamespace(id=bot_id)
    host._mode = lambda bot: SimpleNamespace(refuse=bot_rule, work=lambda: tmp_path)
    host._permission = lambda bot: permission
    host.request_permission = AsyncMock(return_value="n")
    return host


CALLS = {
    "a folder outside the project": ("list_dir", {"path": "/elsewhere/skills"}),
    "a file outside the project": ("read_file", {"path": "/elsewhere/skills/SKILL.md"}),
    "a tool program": ("program_execute", {"tools": ["read_file"], "code": "return 1"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", ["plan", "ask", "accept-edits", "auto"])
@pytest.mark.parametrize("what", sorted(CALLS))
async def test_a_helper_is_not_asked_about_what_dreams_own_rules_allow(monkeypatch, tmp_path, permission, what):
    host = a_host(_ProjectBotHost, permission, monkeypatch, tmp_path)
    name, args = CALLS[what]
    assert await host._authorize("b", name, args) is True
    host.request_permission.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("what", sorted(CALLS))
async def test_a_bot_left_to_itself_is_asked_exactly_as_before(monkeypatch, tmp_path, what):
    host = a_host(BotHost, "auto", monkeypatch, tmp_path)
    name, args = CALLS[what]
    assert await host._authorize("b", name, args) is False       # the stand-in owner answers no
    host.request_permission.assert_called_once()


@pytest.mark.asyncio
async def test_what_is_off_limits_is_still_refused_and_nobody_is_asked(monkeypatch, tmp_path):
    host = a_host(_ProjectBotHost, "auto", monkeypatch, tmp_path)
    assert await host._authorize("b", "read_file", {"path": "/srv/keys/.ssh/id_ed25519"}) is False
    host.request_permission.assert_not_called()


@pytest.mark.asyncio
async def test_a_helpers_write_outside_its_folder_is_still_asked_about(monkeypatch, tmp_path):
    host = a_host(_ProjectBotHost, "auto", monkeypatch, tmp_path)
    assert await host._authorize("b", "write_file", {"path": "/elsewhere/notes.txt", "content": "x"}) is False
    host.request_permission.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["send_email", "complete_purchase"])
async def test_an_email_send_and_a_purchase_are_still_confirmed_for_a_helper(monkeypatch, tmp_path, name):
    host = a_host(_ProjectBotHost, "auto", monkeypatch, tmp_path)
    assert await host._authorize("b", name, {}) is False
    host.request_permission.assert_called_once()
    assert host.request_permission.call_args.kwargs["choices"] == {"y": "Allow once", "n": "Deny"}


@pytest.mark.asyncio
async def test_a_read_only_helper_still_cannot_write_or_run_commands(monkeypatch, tmp_path):
    host = a_host(_ProjectBotHost, "plan", monkeypatch, tmp_path)
    assert await host._authorize("b", "write_file", {"path": str(tmp_path / "x.txt"), "content": "x"}) is False
    assert await host._authorize("b", "run_bash", {"command": "ls"}) is False
    host.request_permission.assert_not_called()       # plan mode refuses; it does not ask


# ---------------------------------------------------------------------------------------------- the panel

def a_panel(session_helpers, own=()):
    panel = object.__new__(AgentRuntime)
    panel.runs = {row["run_id"]: dict(row) for row in own}
    asked = []

    async def call(payload):
        asked.append(payload)
        if isinstance(session_helpers, Exception):
            raise session_helpers
        return {"runs": session_helpers}
    panel.dispatch, panel.call = object(), call
    return panel, asked


@pytest.mark.asyncio
async def test_the_panel_lists_the_helpers_the_main_model_started():
    started_by_the_model = [
        {"run_id": "r1", "session_id": "s", "name": "Dream tool inventory audit", "state": "waiting_for_approval"},
        {"run_id": "r2", "session_id": "s", "name": "Pocock skill evaluation", "state": "running"},
        {"run_id": "r9", "session_id": "another conversation", "name": "not this one", "state": "running"},
        {"run_id": "own", "session_id": "s", "name": "started from the panel", "state": "running"}]
    panel, asked = a_panel(started_by_the_model, own=[{"run_id": "own", "session_id": "s", "state": "running"}])
    listed = await panel._other_helpers("s")
    assert [row["run_id"] for row in listed] == ["r1", "r2"], "this conversation's, and not the panel's own twice"
    assert asked == [{"action": "session_agent_status", "session_id": "s"}]
    listed[0]["state"] = "changed"
    assert started_by_the_model[0]["state"] == "waiting_for_approval", "a copy, never the runtime's own row"


@pytest.mark.asyncio
async def test_the_panel_still_shows_its_own_list_when_the_helpers_cannot_be_read():
    panel, _ = a_panel(RuntimeError("the session changed"))
    assert await panel._other_helpers("s") == []
    panel, asked = a_panel([])
    assert await panel._other_helpers("") == [] and asked == [], "no conversation, nothing asked"


@pytest.mark.asyncio
async def test_a_look_that_fails_for_a_moment_does_not_blank_the_list():
    """The owner saw the panel flash between its helpers and "No agents yet"."""
    helper = {"run_id": "r1", "session_id": "s", "name": "Dream tool inventory audit", "state": "running"}
    panel, _ = a_panel([helper])
    assert [row["run_id"] for row in await panel._other_helpers("s")] == ["r1"]

    async def failing(payload):
        raise RuntimeError("busy")
    panel.call = failing
    assert [row["run_id"] for row in await panel._other_helpers("s")] == ["r1"], "the last list read, not nothing"
    assert await panel._other_helpers("another conversation") == [], "never another conversation's helpers"


@pytest.mark.asyncio
async def test_the_answer_to_an_action_never_waits_on_a_look():
    """A Stop pressed in the panel is answered with the list as last read; it does not ask the session again."""
    helper = {"run_id": "r1", "session_id": "s", "name": "Dream tool inventory audit", "state": "running"}
    panel, asked = a_panel([helper])
    assert await panel._other_helpers("s", look=False) == [], "nothing read yet, nothing shown, nothing asked"
    assert asked == []
    await panel._other_helpers("s")
    asked.clear()
    assert [row["run_id"] for row in await panel._other_helpers("s", look=False)] == ["r1"] and asked == []
