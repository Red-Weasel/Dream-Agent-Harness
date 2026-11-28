"""Synthetic regressions for Rust audit B-8 and B-17 through B-20.

All memory paths are isolated by conftest; no owner state is read or removed.
"""
import asyncio
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest
from starlette.applications import Starlette

from dream import config
from dream.gui import memory_routes
from dream.memory import longterm, project


@pytest.mark.parametrize("name", ["", "   ", None])
def test_empty_delete_does_not_remove_fallback_note(name):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Keep this real note.")
    with pytest.raises(ValueError, match="empty"):
        longterm.delete_markdown(name)
    assert path.read_text() == "Keep this real note."
    assert not config.MEMORY_INDEX_FILE.exists()


@pytest.mark.parametrize("memory", [{}, {"name": ""}, {"slug": "  "}])
def test_empty_memory_path_is_refused(memory):
    with pytest.raises(ValueError, match="empty"):
        longterm.path_for(memory)


@pytest.mark.parametrize("name,twin", [("Upper", "upper"), ("my_note", "my-note")])
def test_owner_delete_preserves_normalized_twin(name, twin):
    chosen = config.MEMORY_DIR / f"{name}.md"
    other = config.MEMORY_DIR / f"{twin}.md"
    chosen.write_text("Selected memory.")
    other.write_text("Keep the other memory.")
    assert name in {item["name"] for item in memory_routes.listing()["items"]}
    assert memory_routes.save("global", name, {"delete": True, "expected_version": memory_routes.read("global", name)["version"]})["deleted"]
    assert not chosen.exists()
    assert other.read_text() == "Keep the other memory."
    with pytest.raises(FileNotFoundError):
        memory_routes.save("global", name, {"delete": True})
    assert other.read_text() == "Keep the other memory."
    assert f"({name}.md)" not in config.MEMORY_INDEX_FILE.read_text()
    assert f"({twin}.md)" in config.MEMORY_INDEX_FILE.read_text()


def test_notebook_delete_preserves_project_state(tmp_path):
    workspace = tmp_path / "example"
    notebook = project.add_note(workspace, "Selected notebook.")
    siblings = {".workspace": str(workspace.resolve()).encode(),
                "ram.db": b"synthetic-ram", "extra.txt": b"keep"}
    for name, content in siblings.items():
        (notebook.parent / name).write_bytes(content)
    assert memory_routes.save("project", notebook.parent.name, {"delete": True, "expected_version": memory_routes.read("project", notebook.parent.name)["version"]})["deleted"]
    assert not notebook.exists()
    assert {p.name: p.read_bytes() for p in notebook.parent.iterdir()} == siblings
    assert project.known() == {notebook.parent.name: str(workspace.resolve())}


def test_invalid_marker_does_not_break_other_projects_or_notebook_listing(tmp_path):
    good = project.add_note(tmp_path / "good", "Good notebook.")
    bad = project.add_note(tmp_path / "bad", "Notebook with an unreadable marker.")
    (bad.parent / project.WORKSPACE_MARKER).write_bytes(b"\xff")
    assert project.known() == {good.parent.name: str(tmp_path / "good")}
    items = memory_routes.listing()["items"]
    assert {i["name"] for i in items} == {good.parent.name, bad.parent.name}
    assert next(i for i in items if i["name"] == bad.parent.name)["description"] == ""


def test_outside_symlink_is_not_read_for_listing(tmp_path, monkeypatch):
    outside = tmp_path / "outside.md"
    outside.write_text("---\ntitle: Private outside title\n---\nPrivate content.")
    (config.MEMORY_DIR / "link.md").symlink_to(outside)
    normal = config.MEMORY_DIR / "normal.md"
    normal.write_text("An ordinary memory.")
    original = longterm.parse_file_text
    seen = []

    def record(path, text, **kwargs):
        seen.append(path.name)
        return original(path, text, **kwargs)

    monkeypatch.setattr(longterm, "parse_file_text", record)
    items = memory_routes.listing()["items"]
    assert [i["name"] for i in items] == ["normal"]
    assert seen == ["normal.md"]
    for operation in (lambda: memory_routes.read("global", "link"),
                      lambda: memory_routes.save("global", "link", {"delete": True})):
        with pytest.raises(ValueError, match="Unknown memory"):
            operation()
    assert "Private content." in outside.read_text()


def test_symlink_loop_is_unknown_memory():
    (config.MEMORY_DIR / "loop.md").symlink_to("loop.md")
    with pytest.raises(ValueError, match="Unknown memory"):
        memory_routes.read("global", "loop")
    assert memory_routes.listing()["items"] == []


def test_internal_alias_is_refused_without_touching_target():
    target = config.MEMORY_DIR / "target.md"
    target.write_text("Keep target.")
    alias = config.MEMORY_DIR / "alias.md"
    alias.symlink_to(target.name)
    with pytest.raises(ValueError, match="Unknown memory"):
        memory_routes.save("global", "alias", {"delete": True})
    assert alias.is_symlink()
    assert target.read_text() == "Keep target."


def test_project_directory_alias_cannot_delete_another_notebook(tmp_path):
    target = project.add_note(tmp_path / "target", "Keep this notebook.")
    alias = project.projects_dir() / "alias"
    alias.symlink_to(target.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="Unknown memory"):
        memory_routes.save("project", "alias", {"delete": True})
    assert target.exists()
    assert [i["name"] for i in memory_routes.listing()["items"]] == [target.parent.name]


@pytest.mark.parametrize("kind", ["outside", "loop", "directory"])
def test_unsafe_marker_does_not_supply_listing_metadata(tmp_path, kind):
    notebook = project.add_note(tmp_path / "example", "Keep notebook.")
    marker = notebook.parent / project.WORKSPACE_MARKER
    marker.unlink()
    if kind == "outside":
        outside = tmp_path / "private-marker"
        outside.write_text("/private/example")
        marker.symlink_to(outside)
    elif kind == "loop":
        marker.symlink_to(marker.name)
    else:
        marker.mkdir()
    assert project.known() == {}
    item, = memory_routes.listing()["items"]
    assert item["name"] == notebook.parent.name
    assert item["description"] == ""


def test_invalid_project_text_does_not_abort_registration_or_prompt(tmp_path):
    workspace = tmp_path / "example"
    notebook = project.add_note(workspace, "Initial notebook.")
    (notebook.parent / project.WORKSPACE_MARKER).write_bytes(b"\xff")
    assert project.register(workspace) == notebook.parent.name
    notebook.write_bytes(b"\xff")
    assert project.prompt_section(workspace) == ""


@pytest.mark.asyncio
async def test_owner_api_returns_actionable_loop_error_and_exact_delete():
    class Server:
        def _authorized(self, request):
            return request.headers.get("X-Dream-Token") == "fixture"

    (config.MEMORY_DIR / "loop.md").symlink_to("loop.md")
    chosen = config.MEMORY_DIR / "Upper.md"
    twin = config.MEMORY_DIR / "upper.md"
    chosen.write_text("Delete selected.")
    twin.write_text("Keep twin.")
    app = Starlette(routes=memory_routes.routes(Server()))
    async with asyncio.timeout(10), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test", headers={"X-Dream-Token": "fixture"}) as client:
        loop = await client.get("/api/memory/global/loop")
        assert loop.status_code == 400
        assert loop.json() == {"error": "Unknown memory."}
        assert (await client.post("/api/memory/global/Upper", json={"delete": True},
                                  headers={"X-Dream-Token": "wrong"})).status_code == 401
        assert chosen.exists()
        version = (await client.get("/api/memory/global/Upper")).json()["version"]
        missing = await client.post("/api/memory/global/Upper", json={"delete": True})
        assert missing.status_code == 409 and "version is missing" in missing.json()["error"]
        assert chosen.exists()
        response = await client.post("/api/memory/global/Upper", json={"delete": True, "expected_version": version})
        assert response.status_code == 200 and response.json()["deleted"]
        assert not chosen.exists() and twin.read_text() == "Keep twin."
        assert (await client.post("/api/memory/global/Upper", json={"delete": True})).status_code == 404


@pytest.mark.parametrize("delete", [False, True])
def test_missing_or_stale_version_never_mutates_memory(delete):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    version = memory_routes.read("global", "note")["version"]
    payload = {"delete": True} if delete else {"text": "Stale draft."}
    with pytest.raises(longterm.MemoryVersionError):
        memory_routes.save("global", "note", payload)
    assert path.read_text() == "Original."
    path.write_text("Newer edit.")
    with pytest.raises(longterm.MemoryVersionError):
        memory_routes.save("global", "note", {**payload, "expected_version": version})
    assert path.read_text() == "Newer edit."
    assert not config.MEMORY_INDEX_FILE.exists()


def test_concurrent_editors_share_the_memory_lock():
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    version = memory_routes.read("global", "note")["version"]
    barrier = Barrier(2)

    def update(text):
        barrier.wait(timeout=5)
        try:
            return memory_routes.save("global", "note", {"text": text, "expected_version": version})
        except longterm.MemoryVersionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(update, "First draft.")
        second = pool.submit(update, "Second draft.")
        results = [first.result(timeout=5), second.result(timeout=5)]
    assert sum(result is not None for result in results) == 1
    assert path.read_text() in ("First draft.", "Second draft.")
    winner = next(result for result in results if result is not None)
    assert memory_routes.read("global", "note")["version"] == winner["version"]


@pytest.mark.parametrize("operation", ["read", "listing", "save", "delete"])
def test_file_swapped_to_symlink_before_open_cannot_escape(tmp_path, monkeypatch, operation):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    version = memory_routes.read("global", "note")["version"]
    outside = tmp_path / "private.md"
    outside.write_text("Outside private content.")
    original = os.open
    swapped = False

    def swap(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if name == "note.md" and dir_fd is not None and not swapped:
            swapped = True
            path.unlink()
            path.symlink_to(outside)
        return original(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap)
    if operation == "listing":
        assert memory_routes.listing()["items"] == []
    else:
        with pytest.raises(ValueError, match="Unknown memory"):
            if operation == "read":
                memory_routes.read("global", "note")
            else:
                payload = {"delete": True} if operation == "delete" else {"text": "Edited."}
                memory_routes.save("global", "note", {**payload, "expected_version": version})
    assert swapped and outside.read_text() == "Outside private content."


def test_marker_swapped_to_symlink_before_open_is_not_read(tmp_path, monkeypatch):
    notebook = project.add_note(tmp_path / "example", "Notebook.")
    marker = notebook.parent / project.WORKSPACE_MARKER
    outside = tmp_path / "private-marker"
    outside.write_text("/private/location")
    original = os.open
    swapped = False

    def swap(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if name == project.WORKSPACE_MARKER and dir_fd is not None and not swapped:
            swapped = True
            marker.unlink()
            marker.symlink_to(outside)
        return original(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap)
    assert project.known() == {}
    assert swapped and outside.read_text() == "/private/location"


def test_project_parent_replacement_does_not_redirect_atomic_save(tmp_path, monkeypatch):
    notebook = project.add_note(tmp_path / "example", "Original.")
    name = notebook.parent.name
    version = memory_routes.read("project", name)["version"]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / project.NOTEBOOK).write_text("Outside notebook.")
    moved = notebook.parent.with_name("moved")
    original = os.replace
    swapped = False

    def swap(source, target, **kwargs):
        nonlocal swapped
        if target == project.NOTEBOOK and not swapped:
            swapped = True
            notebook.parent.rename(moved)
            notebook.parent.symlink_to(outside, target_is_directory=True)
        return original(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", swap)
    memory_routes.save("project", name, {"text": "Saved to pinned directory.", "expected_version": version})
    assert swapped
    assert (outside / project.NOTEBOOK).read_text() == "Outside notebook."
    assert (moved / project.NOTEBOOK).read_text() == "Saved to pinned directory."


def test_save_checks_version_again_after_staging(tmp_path, monkeypatch):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    version = memory_routes.read("global", "note")["version"]
    original = os.fsync
    changed = False

    def edit(fd):
        nonlocal changed
        if not changed:
            changed = True
            path.write_text("Concurrent external edit.")
        return original(fd)

    monkeypatch.setattr(os, "fsync", edit)
    with pytest.raises(longterm.MemoryVersionError):
        memory_routes.save("global", "note", {"text": "Stale draft.", "expected_version": version})
    assert path.read_text() == "Concurrent external edit."
    assert not list(config.MEMORY_DIR.glob("*.tmp"))


def test_index_symlink_cannot_redirect_owner_save(tmp_path):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    outside = tmp_path / "outside-index.md"
    outside.write_text("Keep outside index.")
    config.MEMORY_INDEX_FILE.symlink_to(outside)
    memory_routes.save("global", "note", {"text": "Updated.",
                       "expected_version": memory_routes.read("global", "note")["version"]})
    assert outside.read_text() == "Keep outside index."
    assert not config.MEMORY_INDEX_FILE.is_symlink()
    assert "(note.md)" in config.MEMORY_INDEX_FILE.read_text()


def test_lifecycle_edit_invalidates_open_owner_draft(tmp_path):
    from dream.memory.store import MemoryStore

    store = MemoryStore(tmp_path / "memory.db")
    try:
        store.upsert_memory("semantic", "Note", "Original.", slug="note", project="user", embed=False,
                            persist_markdown=True)
        version = memory_routes.read("global", "note")["version"]
        longterm.update_lifecycle(store, "note", {"version": 1, "invalidated_at": "2026-01-01T00:00:00Z"},
                                  expected_version=version, scope=("user",))
        with pytest.raises(longterm.MemoryVersionError):
            memory_routes.save("global", "note", {"text": "Stale draft.", "expected_version": version})
        assert '"invalidated_at"' in (config.MEMORY_DIR / "note.md").read_text()
    finally:
        store.close()


@pytest.mark.parametrize("delete", [False, True])
def test_owner_reports_partial_durability_without_claiming_rollback(monkeypatch, delete):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    version = memory_routes.read("global", "note")["version"]
    original = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic directory sync failure")
        return original(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    payload = {"delete": True} if delete else {"text": "Applied change."}
    with pytest.raises(longterm.MemoryDurabilityError, match="deleted" if delete else "replaced"):
        memory_routes.save("global", "note", {**payload, "expected_version": version})
    if delete:
        assert not path.exists()
    else:
        assert path.read_text() == "Applied change."


@pytest.mark.parametrize("delete", [False, True])
def test_index_failure_reports_applied_target_and_current_version(monkeypatch, delete):
    path = config.MEMORY_DIR / "note.md"
    path.write_text("Original.")
    version = memory_routes.read("global", "note")["version"]

    def fail_index(**kwargs):
        raise OSError("synthetic index failure")

    monkeypatch.setattr(longterm, "write_index", fail_index)
    payload = {"delete": True} if delete else {"text": "Applied change."}
    result = memory_routes.save("global", "note", {**payload, "expected_version": version})
    assert result["deleted" if delete else "saved"] is True
    assert result["index_updated"] is False
    assert "applied" in result["warning"] and "index" in result["warning"]
    if delete:
        assert not path.exists()
    else:
        assert path.read_text() == "Applied change."
        assert result["version"] == memory_routes.read("global", "note")["version"]
        # A subsequent owner edit uses the returned version, without reopening.
        followup = memory_routes.save("global", "note", {"text": "Next edit.",
                                                        "expected_version": result["version"]})
        assert followup["saved"] and path.read_text() == "Next edit."


def test_registration_preserves_nonregular_marker_without_crashing(tmp_path):
    workspace = tmp_path / "example"
    directory = project.project_dir(workspace)
    directory.mkdir(parents=True)
    marker = directory / project.WORKSPACE_MARKER
    os.mkfifo(marker)
    assert project.register(workspace) == directory.name
    assert stat.S_ISFIFO(marker.lstat().st_mode)
    assert project.known() == {}
