from types import SimpleNamespace

import httpx
import pytest

from dream.gui.page_server import PageServer


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_project_transition_retires_old_binding(tmp_path, rolled_back):
    first, second = tmp_path / "one", tmp_path / "two"
    for ws in (first, second):
        ws.mkdir()
        (ws / "example.txt").write_text(ws.name)

    pages = PageServer()
    pages.port = 8123
    pages._task = SimpleNamespace(done=lambda: False)
    pages.bind_workspace(first)
    old = pages.url_for(first / "example.txt")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pages.app)) as client:
        assert (await client.get(old)).text == "one"
        pages.bind_workspace(None)
        assert pages.base_url is None
        assert (await client.get(old)).status_code == 404
        current = first if rolled_back else second
        pages.bind_workspace(current)
        new = pages.url_for(current / "example.txt")
        assert new != old
        assert (await client.get(old)).status_code == 404
        assert (await client.get(new)).text == current.name



async def test_library_read_cannot_attach_the_next_workspaces_credential(tmp_path, monkeypatch):
    import asyncio
    import threading
    from test_artifact_route import make

    first, _, registry, server = make(tmp_path)
    second = tmp_path / "second"
    second.mkdir()
    for ws in (first, second):
        (ws / "sample.html").write_text("<p>" + ws.name + "</p>")
    current = [first]
    monkeypatch.setattr(server, "_session_source", lambda: {"workspace": str(current[0]), "session_id": "fixture"})
    server.pages.port = 8123
    server.pages._task = SimpleNamespace(done=lambda: False)
    if hasattr(server.pages, "bind_workspace"):
        server.pages.bind_workspace(first)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    def delayed_library():
        result = {"session_id": "first", "session": [
            {"id": "a1", "exists": True, "type": "page", "path": "sample.html"}], "earlier": []}
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "fixture read was not released"
        return result
    monkeypatch.setattr(registry, "library", delayed_library)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://127.0.0.1",
                                 headers={"X-Dream-Token": server.token}) as client:
        pending = asyncio.create_task(client.get("/api/artifacts"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            current[0] = second
            if hasattr(server.pages, "bind_workspace"):
                server.pages.bind_workspace(None)
                server.pages.bind_workspace(second)
            release.set()
            response = await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
        assert response.status_code == 409
        assert response.json() == {"error": "Preview workspace changed"}
        assert response.headers["cache-control"] == "no-store"
        assert server.pages.token not in response.text


@pytest.mark.parametrize("replacement", ["root", "ancestor"])
def test_pinned_open_refuses_replaced_root_or_ancestor(tmp_path, replacement):
    import os
    from pathlib import Path
    from dream.gui.page_server import _open_pinned

    parent = tmp_path / "parent"
    root = parent / "workspace"
    root.mkdir(parents=True)
    (root / "sample.txt").write_text("admitted fixture")
    fd, _ = _open_pinned(root, Path("sample.txt"))
    with os.fdopen(fd) as stream:
        assert stream.read() == "admitted fixture"
    moved = tmp_path / "moved"
    selected = root if replacement == "root" else parent
    selected.rename(moved)
    selected.symlink_to(moved, target_is_directory=True)
    with pytest.raises(OSError):
        fd, _ = _open_pinned(root, Path("sample.txt"))
        os.close(fd)
