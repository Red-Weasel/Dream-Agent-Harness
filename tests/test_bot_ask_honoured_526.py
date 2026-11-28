"""DREAM-526: where a Bot's own rules say "ask the owner", the owner is asked -- whatever the session mode allows.

Reproduced before the fix: in ask, accept-edits and auto alike, a Bot's reader pointed outside its folder returned
allowed with the owner never asked, because the mode's [feedback] was consulted first and the Bot's "ask"
verdict was dropped (DREAM-481).
"""
from types import SimpleNamespace

import pytest

from dream.bots import computer_policy
from dream.core.engine import Engine
from dream.core.execution import ExecutionScope
from dream.core.permission_refusal import PermissionRefused


def _bot_engine(tmp_path, monkeypatch, mode, owner, verdict):
    monkeypatch.setattr(computer_policy, "protected_tool_allowed", lambda engine, name: True)
    engine = object.__new__(Engine)
    engine.bot = SimpleNamespace(refuse=lambda name, args, workspace: verdict)
    engine._user_can_use_tool, engine.workspace = owner, tmp_path
    engine._mode_getter = lambda: mode
    engine.execution_scope, engine.execution_capability = ExecutionScope(workspace=tmp_path), None
    engine.runtime_meter, engine._command_approvals = None, {}
    return engine


@pytest.mark.parametrize("mode", ["ask", "accept-edits", "auto"])
@pytest.mark.parametrize("answer", [True, False])
async def test_a_bots_ask_reaches_the_owner_in_every_mode(tmp_path, monkeypatch, mode, answer):
    asked = []

    async def owner(name, args):
        asked.append(name)
        return answer

    engine = _bot_engine(tmp_path, monkeypatch, mode, owner, ("ask", "This path is outside the bot's folder."))
    assert await engine._authorize_tool("read_file", {"path": "/etc/hostname"}) is answer
    assert asked == ["read_file"]


async def test_a_bots_ask_with_nobody_to_ask_is_refused_with_the_reason(tmp_path, monkeypatch):
    engine = _bot_engine(tmp_path, monkeypatch, "auto", None, ("ask", "This path is outside the bot's folder."))
    assert await engine._authorize_tool("read_file", {"path": "/etc/hostname"}) is False
    with pytest.raises(PermissionRefused, match="nobody to ask"):
        await engine._permission_for_backend("read_file", {"path": "/etc/hostname"})


@pytest.mark.parametrize("answer", [True, False])
async def test_every_gated_call_of_a_bot_goes_to_the_bots_hosts_own_check(tmp_path, monkeypatch, answer):
    # DREAM-542: for a Bot the callback is the Bots host's check (its mode, the owner's safety preferences,
    # remembered answers). The engine does not answer "allowed" for it, even where the mode alone would.
    consulted = []

    async def hosts_check(name, args):
        consulted.append(name)
        return answer

    engine = _bot_engine(tmp_path, monkeypatch, "auto", hosts_check, None)
    assert await engine._authorize_tool("read_file", {"path": str(tmp_path / "notes.txt")}) is answer
    assert consulted == ["read_file"]


async def test_an_ordinary_session_still_decides_by_its_mode_without_asking(tmp_path, monkeypatch):
    asked = []

    async def owner(name, args):
        asked.append(name)
        return False

    engine = _bot_engine(tmp_path, monkeypatch, "auto", owner, None)
    engine.bot = None                                   # not a Bot: DREAM-481 stands
    assert await engine._authorize_tool("read_file", {"path": str(tmp_path / "notes.txt")}) is True
    assert asked == []


async def test_a_bot_with_no_host_to_ask_follows_the_mode(tmp_path, monkeypatch):
    engine = _bot_engine(tmp_path, monkeypatch, "auto", None, None)
    assert await engine._authorize_tool("read_file", {"path": str(tmp_path / "notes.txt")}) is True


async def test_a_bot_with_no_host_is_held_to_ask_whatever_its_own_mode_says(tmp_path, monkeypatch):
    # DREAM-553 (second review): with no host to ask, the Bot's permissive mode decided, so a write ran unasked.
    engine = _bot_engine(tmp_path, monkeypatch, "auto", None, None)
    target = {"path": str(tmp_path / "out.txt"), "content": "x"}
    assert await engine._authorize_tool("write_file", target) is False
    with pytest.raises(PermissionRefused, match="nobody to ask"):
        await engine._permission_for_backend("write_file", target)
    assert await engine._authorize_tool("read_file", {"path": str(tmp_path / "notes.txt")}) is True   # ask allows a read

