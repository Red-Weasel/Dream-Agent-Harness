import pytest

from dream import config
from dream.memory import project
from dream.tools.memory_tools import recall, remember
from test_project_scoped_memory import call, two  # noqa: F401


@pytest.mark.parametrize("scope_arg", [{}, {"scope": "project"}])
async def test_project_slug_collision_preserves_shared_file_row_and_recall(two, scope_arg):
    a, b = two["a"], two["b"]
    shared = {"title": "Reference units", "slug": "units", "body": "Metric everywhere."}
    assert not (await call(a, remember, {**shared, "scope": "user"})).get("is_error")
    path = config.MEMORY_DIR / "units.md"
    before = path.read_bytes()
    result = await call(a, remember, {**shared, **scope_arg, "body": "Alpha private oscillators."})
    assert result.get("is_error") and path.read_bytes() == before
    assert "Metric everywhere." in b.store.get_memory("units")["body"]
    assert "private oscillators" not in (await call(b, recall, {"query": "oscillators"}))["content"][0]["text"]
    assert not (await call(a, remember, {**shared, "scope": "user", "body": "Updated preference."})).get("is_error")
    assert "Updated preference." in b.store.get_memory("units")["body"]


async def test_explicit_promotion_only_from_current_project(two):
    a, b = two["a"], two["b"]
    fields = {"title": "Units", "slug": "units", "body": "Metric."}
    assert not (await call(a, remember, fields)).get("is_error")
    assert (await call(b, remember, {**fields, "scope": "user"})).get("is_error")
    assert a.store.get_memory("units")["project"] == a.key
    assert not (await call(a, remember, {**fields, "scope": "user"})).get("is_error")
    assert a.store.get_memory("units")["project"] == project.USER


@pytest.mark.parametrize("file_owner", ["user", "other", "missing"])
async def test_newer_markdown_owner_overrides_stale_index(two, file_owner):
    a, b = two["a"], two["b"]
    fields = {"title": "Units", "slug": "units", "body": "Metric."}
    assert not (await call(a, remember, fields)).get("is_error")
    path = config.MEMORY_DIR / "units.md"
    old_row = a.store.get_memory("units")
    raw = path.read_text()
    replacement = "" if file_owner == "missing" else f"project: {project.USER if file_owner == 'user' else b.key}\n"
    raw = raw.replace(f"project: {a.key}\n", replacement)
    path.write_text(raw)
    before = path.read_bytes()
    result = await call(a, remember, {**fields, "body": "Private replacement."})
    assert result.get("is_error")
    assert path.read_bytes() == before
    assert a.store.get_memory("units") == old_row


async def test_slash_remember_title_collision_preserves_shared_memory(two):
    from types import SimpleNamespace
    from dream.tui.app import App

    a, b = two["a"], two["b"]
    assert not (await call(a, remember, {"title": "Units", "slug": "units", "body": "Metric everywhere.", "scope": "user"})).get("is_error")
    path = config.MEMORY_DIR / "units.md"
    before = path.read_bytes()
    app = object.__new__(App)
    app.engine = SimpleNamespace(store=a.store, project=a.key, session_id=a.sid)
    app.renderer = SimpleNamespace(console=SimpleNamespace(print=lambda *a, **k: None))
    assert not await app._command("/remember Units :: Private oscillators.")
    assert path.read_bytes() == before
    assert "Metric everywhere." in b.store.get_memory("units")["body"]
    own = [row for row in a.store.all_memories() if row["project"] == a.key]
    assert any("Private oscillators." in row["body"] for row in own)
    assert "Private oscillators." not in (await call(b, recall, {"query": "oscillators"}))["content"][0]["text"]


@pytest.mark.parametrize("entry_kind", ["symlink", "fifo"])
async def test_strict_owner_read_refuses_nonregular_target(two, tmp_path, entry_kind):
    import os

    a = two["a"]
    target = config.MEMORY_DIR / "units.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.md"
    outside.write_text(f"---\nproject: {a.key}\n---\nOutside marker.\n")
    if entry_kind == "symlink":
        target.symlink_to(outside)
    else:
        os.mkfifo(target)
    result = await call(a, remember, {"title": "Units", "slug": "units", "body": "Replacement."})
    assert result.get("is_error")
    assert a.store.get_memory("units") is None
    assert "Outside marker." in outside.read_text()
    assert target.is_symlink() if entry_kind == "symlink" else __import__("stat").S_ISFIFO(target.stat().st_mode)
