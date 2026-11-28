import httpx
import pytest
from pathlib import Path

from dream.gui import bundle
from test_artifact_route import make, written
from test_design_board_compare_routes import client, payload, register


def relocation_probe(tmp_path, monkeypatch, page, original):
    outside = tmp_path / "relocated"
    outside.mkdir()
    stylesheet = outside / "theme.css"
    stylesheet.write_text("p { --outside-fixture: purple }")
    (outside / "page.html").write_text("<p>Synthetic other page</p>")
    reads = []
    read = bundle._read_studio_media
    resolve = Path.resolve
    def record(path, limit):
        reads.append(path)
        return read(path, limit)
    def relocated(path, *args, **kwargs):
        if path == page:
            return outside / "page.html"
        return resolve(path, *args, **kwargs)
    def prepare(*args, **kwargs):
        # Only the resolution inside the bundler changes. Admission and the
        # Design Board postcheck still see the same original page location.
        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "resolve", relocated)
            return original(*args, **kwargs)
    monkeypatch.setattr(bundle, "_read_studio_media", record)
    return prepare, reads, stylesheet


async def test_archive_enrichment_uses_the_registered_workspace(tmp_path, monkeypatch):
    ws, _, registry, server = make(tmp_path)
    source = '<link rel="stylesheet" href="theme.css"><p>Archived sample</p>'
    written(registry, ws, "sample/page.html", source)
    page = ws / "sample" / "page.html"
    page.with_name("theme.css").write_text("p { color: blue }")
    aid = registry.snapshot()[0]["id"]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://127.0.0.1",
                                 headers={"X-Dream-Token": server.token}) as client:
        response = await client.get(f"/api/artifact/{aid}")
        assert response.status_code == 200
        assert "p { color: blue }" in response.json()["content"]
        prepare, reads, outside_css = relocation_probe(tmp_path, monkeypatch, page, bundle.prepare_studio_media)
        monkeypatch.setattr(bundle, "prepare_studio_media", prepare)
        response = await client.get(f"/api/artifact/{aid}")
        assert response.status_code == 200
        assert outside_css not in reads
        assert not reads, "a rejected root must not reach any asset read"
        assert "--outside-fixture" not in response.text
        assert response.json()["content"] == source
        assert "_workspace" not in response.json()


async def test_design_board_bundling_is_bound_to_registered_workspace(client, tmp_path, monkeypatch):
    from dream.gui import design_board_compare as compare
    source = '<link rel="stylesheet" href="theme.css"><p>Archived sample</p>'
    aid = register(client, source)
    page = client.workspace / "site" / "index.html"
    page.with_name("theme.css").write_text("p { color: blue }")
    request = payload(client, source={"kind": "artifact", "id": aid, "version": 1})
    response = await client.post("/api/design-board/compare/prepare", json=request)
    assert response.status_code == 200
    assert "p { color: blue }" in response.json()["html"]
    prepare, reads, outside_css = relocation_probe(tmp_path, monkeypatch, page, compare.prepare_studio_media)
    monkeypatch.setattr(compare, "prepare_studio_media", prepare)
    response = await client.post("/api/design-board/compare/prepare", json=request)
    assert response.status_code == 200
    assert outside_css not in reads
    assert not reads, "a rejected root must not reach any asset read"
    assert "--outside-fixture" not in response.text
    assert "Archived sample" in response.json()["html"]


async def test_studio_refuses_a_different_registry_workspace(tmp_path, monkeypatch):
    ws, _, registry, server = make(tmp_path)
    written(registry, ws, "sample.html", "<p>Fixture</p>")
    aid = registry.snapshot()[0]["id"]
    original = registry.read
    def changed(*args, **kwargs):
        return {**original(*args, **kwargs), "_workspace": str(tmp_path / "other")}
    monkeypatch.setattr(registry, "read", changed)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://127.0.0.1",
                                 headers={"X-Dream-Token": server.token}) as http:
        response = await http.get(f"/api/artifact/{aid}")
    assert response.status_code == 404


async def test_design_board_refuses_a_different_registry_workspace(client, tmp_path, monkeypatch):
    aid = register(client)
    original = client.server.artifacts.read
    def changed(*args, **kwargs):
        return {**original(*args, **kwargs), "_workspace": str(tmp_path / "other")}
    monkeypatch.setattr(client.server.artifacts, "read", changed)
    response = await client.post("/api/design-board/compare/prepare", json=payload(client, source={
        "kind": "artifact", "id": aid, "version": 1}))
    assert response.status_code == 400


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
def test_failed_resolution_returns_archived_source(tmp_path, monkeypatch, error):
    page = tmp_path / "page.html"
    source = '<link rel="stylesheet" href="theme.css"><p>Fixture</p>'
    def fail(*args, **kwargs):
        raise error("fixture resolution failure")
    monkeypatch.setattr(Path, "resolve", fail)
    monkeypatch.setattr(bundle, "_read_studio_media", lambda *args: pytest.fail("unexpected read"))
    assert bundle.prepare_studio_media(page, source, workspace=tmp_path) == source
