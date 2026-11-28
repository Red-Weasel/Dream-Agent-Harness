"""B141/B142: bad plan shapes and concurrent session title ownership."""
import asyncio
import json
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream import config
from dream.library.store import Library
from dream.tools import context, library_tools, project
from dream.tools.context import ToolContext, bind_context
from dream.tui import library_cmd
from dream.tui.app import App


def tool_context(path, sid):
    return ToolContext(store=None, working=None, browser=None, session_id=sid, workspace=path)


@pytest.mark.parametrize("steps", [5, True, 1.5, 0, False, "task", "", {}, {"name": "task"}])
async def test_invalid_steps_is_actionable_and_does_not_change_plan(tmp_path, steps):
    plan = tmp_path / "PLAN.md"
    plan.write_text("existing plan\n")
    emitted = []
    owner = tool_context(tmp_path, "owner")
    owner.emit = emitted.append
    with bind_context(owner):
        result = await project.update_plan.handler({"phases": [
            {"name": "Build", "status": "pending", "steps": steps},
        ]})
    assert result.get("is_error")
    assert "phases[0].steps" in result["content"][0]["text"]
    assert "list" in result["content"][0]["text"]
    assert plan.read_text() == "existing plan\n"
    assert emitted == []


@pytest.mark.parametrize("optional", [{}, {"steps": []}, {"steps": None}])
async def test_optional_empty_steps_remains_compatible(tmp_path, optional):
    with bind_context(tool_context(tmp_path, "owner")):
        result = await project.update_plan.handler({"phases": [
            {"name": "Build", "status": "pending", **optional},
        ]})
    assert not result.get("is_error")
    assert "1. Build" in (tmp_path / "PLAN.md").read_text()


async def test_titles_are_owned_by_concurrent_sessions_even_in_same_workspace(tmp_path, monkeypatch):
    first, second = tool_context(tmp_path, "one"), tool_context(tmp_path, "two")
    monkeypatch.setattr(context, "_CTX", second)
    first_set, second_set = asyncio.Event(), asyncio.Event()

    async def one():
        with bind_context(first):
            await project.set_project_title.handler({"title": "First project"})
            first_set.set()
            await second_set.wait()
            assert project.project_title() == "First project"

    async def two():
        await first_set.wait()
        with bind_context(second):
            assert project.project_title() == ""
            await project.set_project_title.handler({"title": "Second project"})
            second_set.set()
            assert project.project_title() == "Second project"

    try:
        await asyncio.wait_for(asyncio.gather(one(), two()), 2)
    finally:
        second_set.set()
    with bind_context(tool_context(tmp_path, "new")):
        assert project.project_title() == ""


def log_file(sid):
    config.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.SESSIONS_DIR / f"{sid}.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "hello"}) + "\n")
    return path


async def test_export_command_uses_its_engine_title_not_another_binding(tmp_path, monkeypatch):
    owner, other = tool_context(tmp_path, "owner"), tool_context(tmp_path, "other")
    with bind_context(owner):
        await project.set_project_title.handler({"title": "Owner title"})
    with bind_context(other):
        await project.set_project_title.handler({"title": "Other title"})
    monkeypatch.setattr(context, "_CTX", other)
    log_file(owner.session_id)
    lib = Library(tmp_path / "library.db", tmp_path / "blobs")
    monkeypatch.setattr(library_tools, "_LIB", lib)
    app = App.__new__(App)
    app.engine = SimpleNamespace(store=None, session_id=owner.session_id, _tool_context=owner)
    app.renderer = SimpleNamespace(console=Console(file=StringIO()))
    try:
        with bind_context(other):
            assert await app._command("/export library") is False
        stored, = lib.by_name("session-owner.md", folder="/sessions")
        body = lib.read(stored.id)[0]
        assert "Owner title" in body
        assert "Other title" not in body
    finally:
        lib.close()


async def test_export_without_owner_title_does_not_borrow_global_context(tmp_path, monkeypatch):
    other = tool_context(tmp_path, "other")
    monkeypatch.setattr(context, "_CTX", other)
    await project.set_project_title.handler({"title": "Unrelated private title"})
    lib = Library(tmp_path / "library.db", tmp_path / "blobs")
    try:
        await library_cmd.file_session(log_file("owner"), "owner", lib, lambda line: None)
        stored, = lib.by_name("session-owner.md", folder="/sessions")
        assert "Unrelated private title" not in lib.read(stored.id)[0]
    finally:
        lib.close()
