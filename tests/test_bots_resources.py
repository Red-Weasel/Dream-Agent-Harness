"""Owner file API and private skill imports: no providers, accounts or OS opener."""
import base64
import io
import os
from pathlib import Path

import httpx
import pytest
from PIL import Image

from dream.bots import resources
from dream.bots.server import BotsServer
from dream.bots.store import BotStore
from dream.skills.loader import FileSkill


@pytest.fixture
def setup(tmp_path):
    store = BotStore(tmp_path / "bots")
    bot = store.create("Resource fixture", "Work on fixture files.", "claude")
    server = BotsServer(state_provider=lambda: {})
    server.resources_store = store
    server.port = 8123
    return store, bot, server


def client(server):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1:8123")


def auth(server):
    return {"X-Dream-Token": server.token}


async def test_files_require_header_auth_and_same_page(setup):
    _, bot, server = setup
    (bot.work() / "result.txt").write_text("Owner output")
    async with client(server) as c:
        for route in ("/api/files", "/api/file"):
            params = {"bot": bot.id, "area": "output", "path": "result.txt"}
            assert (await c.get(route, params=params)).status_code == 401
            assert (await c.get(route, params={**params, "token": server.token})).status_code == 401
            assert (await c.get(route, params=params, headers={"X-Dream-Token": "wrong"})).status_code == 401
            assert (await c.get(route, params=params, headers={**auth(server), "Origin": "https://other.invalid"})).status_code == 403
            response = await c.get(route, params=params, headers=auth(server))
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
        missing = await c.get("/api/files", params={"bot": "not-a-bot"}, headers=auth(server))
        assert missing.status_code == 404
        assert str(bot.home()) not in missing.text


async def test_list_preview_and_download_contract(setup):
    store, bot, server = setup
    (bot.work() / "nested").mkdir()
    (bot.work() / "nested" / "result.html").write_text("<script>alert(1)</script>")
    store.add_file(bot, "reference.txt", b"Source material")
    image = io.BytesIO()
    Image.new("RGB", (3, 3), "blue").save(image, format="PNG")
    (bot.work() / "picture.png").write_bytes(image.getvalue())
    async with client(server) as c:
        listing = (await c.get("/api/files", params={"bot": bot.id}, headers=auth(server))).json()
        assert not listing["truncated"]
        assert {(row["area"], row["path"]) for row in listing["files"]} == {
            ("output", "nested/result.html"), ("output", "picture.png"), ("reference", "reference.txt")}
        assert all(str(bot.home()) not in str(row) for row in listing["files"])
        params = {"bot": bot.id, "area": "output", "path": "nested/result.html"}
        response = await c.get("/api/file", params=params, headers=auth(server))
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["text"] == "<script>alert(1)</script>"
        assert response.json()["preview"] == "text"
        response = await c.get("/api/file", params={**params, "download": "1"}, headers=auth(server))
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''result.html"
        assert "sandbox" in response.headers["content-security-policy"]
        response = await c.get("/api/file", params={**params, "path": "picture.png"}, headers=auth(server))
        row = response.json()
        assert row["mime"] == "image/png" and row["preview"] == "image"
        assert base64.b64decode(row["base64"]) == image.getvalue()
        response = await c.get("/api/file", params={**params, "area": "reference", "path": "reference.txt"}, headers=auth(server))
        assert response.json()["text"] == "Source material"


@pytest.mark.parametrize("relative", ["../settings.json", "/etc/passwd", "a/../../BOT.md", "a\\file", ".env",
    "nested/.ssh/id_rsa", "credentials.json", "token.txt", "key.pem", "id_ed25519", "BOT.md", "MEMORY.md",
    "nested//file", "nested/./file", "bad\nname.txt"])
async def test_protected_and_traversal_paths_never_read(setup, relative):
    _, bot, server = setup
    async with client(server) as c:
        response = await c.get("/api/file", params={"bot": bot.id, "area": "output", "path": relative}, headers=auth(server))
    assert response.status_code == 400
    assert relative not in response.text


def test_lists_skip_hidden_protected_links_and_bound_work(setup, tmp_path, monkeypatch):
    _, bot, _ = setup
    (bot.work() / ".env").write_text("not listed")
    (bot.work() / "token.json").write_text("not listed")
    (bot.work() / "visible.txt").write_text("visible")
    private = tmp_path / "private.txt"
    private.write_text("private")
    (bot.work() / "symlink.txt").symlink_to(private)
    os.link(private, bot.work() / "hardlink.txt")
    rows = resources.list_files(bot)["files"]
    assert [row["path"] for row in rows] == ["visible.txt"]
    for relative in ("symlink.txt", "hardlink.txt"):
        with pytest.raises((OSError, ValueError)):
            resources.read_file(bot, "output", relative)
    monkeypatch.setattr(resources, "MAX_ENTRIES", 2)
    assert resources.list_files(bot)["truncated"]


@pytest.mark.parametrize("where", ["bot", "area", "nested", "record"])
async def test_symlink_ancestors_and_bot_record_are_refused(setup, tmp_path, where):
    store, bot, server = setup
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("private")
    if where == "bot":
        moved = tmp_path / "moved"
        bot.home().rename(moved)
        bot.home().symlink_to(moved)
    elif where == "area":
        bot.work().rmdir()
        bot.work().symlink_to(outside)
    elif where == "nested":
        (bot.work() / "nested").symlink_to(outside)
    else:
        record = bot.home() / "settings.json"
        record.rename(outside / "settings.json")
        record.symlink_to(outside / "settings.json")
    async with client(server) as c:
        response = await c.get("/api/file", params={"bot": bot.id, "area": "output",
            "path": "nested/private.txt" if where == "nested" else "private.txt"}, headers=auth(server))
    assert response.status_code == 400 and "private" not in response.text


def test_preview_bounds_and_invalid_images(setup, monkeypatch):
    _, bot, _ = setup
    monkeypatch.setattr(resources, "MAX_TEXT", 4)
    monkeypatch.setattr(resources, "MAX_DOWNLOAD", 8)
    (bot.work() / "large.txt").write_text("0123456789")
    row = resources.read_file(bot, "output", "large.txt")
    assert row["text"] == "0123" and row["truncated"]
    with pytest.raises(ValueError, match="size limit"):
        resources.read_file(bot, "output", "large.txt", download=True)
    (bot.work() / "fake.png").write_bytes(b"\x89PNG\r\n\x1a\n<script>alert(1)</script>")
    assert resources.read_file(bot, "output", "fake.png")["preview"] is None
    image = io.BytesIO()
    Image.new("RGB", (3, 3)).save(image, format="PNG")
    broken = bytearray(image.getvalue())
    broken[broken.index(b"IDAT") + 5] ^= 1
    (bot.work() / "checksum.png").write_bytes(broken)
    assert resources.read_file(bot, "output", "checksum.png")["preview"] is None
    (bot.work() / "drawing.svg").write_text("<svg onload='evil()'></svg>")
    assert resources.read_file(bot, "output", "drawing.svg")["preview"] == "text"
    monkeypatch.setattr(resources, "MAX_IMAGE_PIXELS", 3)
    data = io.BytesIO()
    Image.new("RGB", (3, 3)).save(data, format="PNG")
    (bot.work() / "large.png").write_bytes(data.getvalue())
    assert resources.read_file(bot, "output", "large.png")["preview"] is None


@pytest.fixture
def skill(tmp_path, monkeypatch):
    root = tmp_path / "installed" / "example"
    (root / "references").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "SKILL.md").write_text("---\nname: example\ndescription: Example skill\n---\nRead references/guide.md")
    (root / "references" / "guide.md").write_text("Original guide")
    script = root / "scripts" / "run.sh"
    script.write_text("#!/bin/sh\nprintf example\n")
    script.chmod(0o700)
    row = FileSkill("example", "Example skill", root / "SKILL.md", root, "installed")
    monkeypatch.setattr(resources, "_inventory", lambda: [row])
    return row


def test_library_import_copies_assets_and_own_edit_does_not_change_source(setup, skill):
    _, bot, _ = setup
    library = resources.library()
    assert len(library) == 1 and set(library[0]) == {"id", "name", "about"}
    assert str(skill.root) not in str(library)
    imported = resources.import_skill(bot, library[0]["id"])
    target = bot.home() / "skills" / imported["id"]
    assert imported["on"] and len(imported["id"]) == 16
    assert (target / "SKILL.md").read_text() == imported["text"]
    assert (target / "references" / "guide.md").read_text() == "Original guide"
    assert (target / "scripts" / "run.sh").stat().st_mode & 0o100
    (target / "references" / "guide.md").write_text("Edited private copy")
    (target / "SKILL.md").write_text("Edited private skill")
    assert (skill.root / "references" / "guide.md").read_text() == "Original guide"
    assert skill.manifest.read_text() == imported["text"]
    assert not (bot.home() / ".state" / "skills.json").exists()  # host owns enabling and metadata


@pytest.mark.parametrize("unsafe", ["symlink", "hidden", "secret", "fifo", "oversize", "manifest_size"])
def test_library_and_import_refuse_unsafe_bundles(setup, skill, tmp_path, monkeypatch, unsafe):
    _, bot, _ = setup
    identifier = resources.library()[0]["id"]
    if unsafe == "symlink":
        (skill.root / "escape").symlink_to(tmp_path)
    elif unsafe == "hidden":
        (skill.root / ".env").write_text("secret")
    elif unsafe == "secret":
        (skill.root / "credentials.json").write_text("secret")
    elif unsafe == "fifo":
        os.mkfifo(skill.root / "pipe")
    elif unsafe == "oversize":
        monkeypatch.setattr(resources, "MAX_SKILL_BYTES", 5)
    else:
        skill.manifest.write_text("x" * 16001)
    assert resources.library() == []
    with pytest.raises((OSError, ValueError)):
        resources.import_skill(bot, identifier)


@pytest.mark.parametrize("destination", ["symlink", "collision"])
def test_import_cannot_escape_destination_or_overwrite_existing_skill(setup, skill, tmp_path, monkeypatch, destination):
    _, bot, _ = setup
    identifier = resources.library()[0]["id"]
    if destination == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (bot.home() / "skills").rmdir()
        (bot.home() / "skills").symlink_to(outside)
    else:
        monkeypatch.setattr(resources.secrets, "token_hex", lambda n: "a" * 16)
        existing = bot.home() / "skills" / ("a" * 16)
        existing.mkdir()
        (existing / "SKILL.md").write_text("Existing skill")
    with pytest.raises(ValueError, match="copied safely"):
        resources.import_skill(bot, identifier)
    if destination == "symlink":
        assert list(outside.iterdir()) == []
    else:
        assert (existing / "SKILL.md").read_text() == "Existing skill"


async def test_folder_opener_only_runs_on_explicit_call(setup, monkeypatch):
    _, bot, _ = setup
    opened = []

    async def launch(path):
        opened.append(path)

    monkeypatch.setattr(resources, "_launch_folder", launch)
    resources.list_files(bot)
    assert opened == []
    await resources.open_folder(bot)
    assert opened == [bot.home()]
