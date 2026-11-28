"""A document's pages in the preview panel (DREAM-431): the routes that draw a PDF's, an Office file's and a TIFF's
pages as pictures, what they refuse and how they say it, the drawn-page cache, and the wider set of formats the
preview's file list and Open in app accept -- without making any of them an artifact. Real Poppler and LibreOffice
where installed (skipped, and said so, where not); no browser, no model."""
from __future__ import annotations

import io
import shutil

import pytest
from PIL import Image
from starlette.testclient import TestClient

from dream.gui import document_preview as dp
from dream.gui.artifacts import kind_of, view_kind_of
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer

needs_poppler = pytest.mark.skipif(not (shutil.which("pdfinfo") and shutil.which("pdftoppm")),
                                   reason="Poppler's pdfinfo and pdftoppm are not installed")
needs_office = pytest.mark.skipif(not (shutil.which("soffice") or shutil.which("libreoffice")),
                                  reason="LibreOffice is not installed")


def pdf_bytes(*sizes):
    """A PDF whose pages are white pictures of these pixel sizes; at 72 dpi a page's points are its pixels."""
    pages = [Image.new("RGB", size, (255, 255, 255)) for size in sizes]
    out = io.BytesIO()
    pages[0].save(out, "PDF", save_all=True, append_images=pages[1:], resolution=72)
    return out.getvalue()


def deck_bytes(*titles):
    from pptx import Presentation

    prs = Presentation()
    for title in titles:
        prs.slides.add_slide(prs.slide_layouts[5]).shapes.title.text = title
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def png_size(data):
    with Image.open(io.BytesIO(data)) as im:
        return im.format, im.size


@pytest.fixture
def studio(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(dp, "cache_dir", lambda: tmp_path / "cache")
    srv = StudioServer(EventBus(), session={"workspace": str(ws), "session_id": "s1"})
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        yield ws, srv, client


def pages(client, srv, path):
    return client.get("/api/preview-pages", params={"path": path}, headers={"X-Dream-Token": srv.token})


def page(client, srv, path, n, w=800):
    return client.get("/api/preview-page", params={"path": path, "page": n, "w": w, "token": srv.token})


@needs_poppler
def test_a_pdf_lists_its_pages_and_each_page_is_drawn_once_at_the_width_asked(studio, monkeypatch):
    ws, srv, client = studio
    (ws / "paper.pdf").write_bytes(pdf_bytes((600, 800), (800, 600), (600, 800)))
    assert client.get("/api/preview-pages", params={"path": "paper.pdf"}).status_code == 401
    assert client.get("/api/preview-pages", params={"path": "paper.pdf", "token": srv.token}).status_code == 401  # a header route
    got = pages(client, srv, "paper.pdf")
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    info = got.json()
    assert (info["pages"], info["shown"], info["source"]) == (3, 3, "pdf")
    assert info["sizes"] == [[600, 800], [800, 600], [600, 800]]                     # a landscape page stays one
    drawn = page(client, srv, "paper.pdf", 2, w=900)                                  # 900 asked: the 1200 drawing
    assert drawn.status_code == 200 and drawn.headers["content-type"] == "image/png"
    assert png_size(drawn.content) == ("PNG", (1200, 900))
    assert client.get("/api/preview-page", params={"path": "paper.pdf", "page": 1}).status_code == 401
    assert page(client, srv, "paper.pdf", 4).status_code == 404
    assert client.get("/api/preview-page", params={"path": "paper.pdf", "page": "x", "token": srv.token}).status_code == 400
    # drawn once: the second request is the kept picture, nothing runs
    with monkeypatch.context() as m:
        m.setattr(dp, "_run", lambda *a, **k: pytest.fail("a kept page was drawn again"))
        assert page(client, srv, "paper.pdf", 2, w=900).content == drawn.content
        assert pages(client, srv, "paper.pdf").json() == info
    # an edited file is a new stamp, so neither its pages nor the browser's copy of them are the old ones
    (ws / "paper.pdf").write_bytes(pdf_bytes((600, 800)))
    again = pages(client, srv, "paper.pdf").json()
    assert again["pages"] == 1 and again["stamp"] != info["stamp"]


def test_the_routes_refuse_what_they_do_not_draw_with_one_sentence(studio, tmp_path):
    ws, srv, client = studio
    (tmp_path / "outside.pdf").write_bytes(b"%PDF-1.7")
    (ws / "code.py").write_text("print(1)")
    assert pages(client, srv, "../outside.pdf").status_code == 400
    assert pages(client, srv, str(tmp_path / "outside.pdf")).status_code == 400
    assert pages(client, srv, "missing.pdf").status_code == 400
    refused = pages(client, srv, "code.py")
    assert refused.status_code == 415 and refused.json()["error"] == "The preview does not draw pages for code.py."


@needs_poppler
def test_a_damaged_pdf_is_said_plainly(studio):
    ws, srv, client = studio
    (ws / "broken.pdf").write_bytes(b"%PDF-1.7 not really")
    got = pages(client, srv, "broken.pdf")
    assert got.status_code == 422
    assert got.json()["error"] == ("broken.pdf could not be read as a PDF; it may be damaged. "
                                   "Open in app or Download instead.")


def test_a_missing_tool_says_which_one(studio, monkeypatch):
    ws, srv, client = studio
    (ws / "paper.pdf").write_bytes(pdf_bytes((60, 80)))
    (ws / "letter.docx").write_bytes(b"PK")
    monkeypatch.setattr(dp.shutil, "which", lambda name: None)
    got = pages(client, srv, "paper.pdf")
    assert got.status_code == 503 and got.json()["error"] == dp._NEEDS_POPPLER
    got = pages(client, srv, "letter.docx")
    assert got.status_code == 503 and got.json()["error"] == dp._NEEDS_OFFICE


def test_a_tiff_is_drawn_frame_by_frame_and_never_enlarged(studio):
    ws, srv, client = studio
    frames = [Image.new("RGB", (300, 200), (200, 30, 30)), Image.new("RGB", (200, 300), (30, 30, 200))]
    out = io.BytesIO()
    frames[0].save(out, "TIFF", save_all=True, append_images=frames[1:])
    (ws / "scan.tiff").write_bytes(out.getvalue())
    info = pages(client, srv, "scan.tiff").json()
    assert (info["pages"], info["sizes"], info["source"]) == (2, [[300, 200], [200, 300]], "image")
    assert png_size(page(client, srv, "scan.tiff", 2).content) == ("PNG", (200, 300))


@needs_office
@needs_poppler
def test_a_powerpoint_deck_is_converted_once_and_nothing_is_written_beside_it(studio, monkeypatch):
    ws, srv, client = studio
    (ws / "deck.pptx").write_bytes(deck_bytes("Launch plan", "Timeline"))
    info = pages(client, srv, "deck.pptx").json()
    assert (info["pages"], info["source"]) == (2, "converted"), info
    w, h = info["sizes"][0]
    assert abs(w / h - 4 / 3) < 0.01                                                 # python-pptx's 4:3 slide
    assert png_size(page(client, srv, "deck.pptx", 1).content) == ("PNG", (800, 600))
    assert sorted(p.name for p in ws.iterdir()) == ["deck.pptx"]                      # no lock file, no PDF beside it
    assert (dp.cache_dir() / f"{info['stamp']}.pdf").is_file()
    real = shutil.which
    monkeypatch.setattr(dp.shutil, "which",
                        lambda name: pytest.fail("converted again") if name in ("soffice", "libreoffice") else real(name))
    assert png_size(page(client, srv, "deck.pptx", 2).content) == ("PNG", (800, 600))  # the kept PDF, no new run


def test_the_cache_is_trimmed_oldest_first(tmp_path, monkeypatch):
    import os

    cache = tmp_path / "cache"
    (cache / ".libreoffice").mkdir(parents=True)                                       # a folder is never trimmed
    monkeypatch.setattr(dp, "cache_dir", lambda: cache)
    monkeypatch.setattr(dp, "CACHE_MAX_BYTES", 2500)
    for n in range(4):
        (cache / f"page{n}.png").write_bytes(b"x" * 1000)
        os.utime(cache / f"page{n}.png", (1000 + n, 1000 + n))
    dp._prune(force=True)
    assert sorted(p.name for p in cache.iterdir()) == [".libreoffice", "page2.png", "page3.png"]


def test_the_preview_shows_more_formats_without_making_them_artifacts():
    shown = {"code.py": "text", "data.csv": "text", "notes.txt": "text", "README": "text", "Makefile": "text",
             "scan.tiff": "image", "photo.avif": "image", "clip.mov": "video", "song.flac": "audio",
             "notes.odt": "document", "budget.ods": "document", "old.doc": "document",
             "DREAM.md": "report", "paper.pdf": "document", "deck.pptx": "document"}
    for name, kind in shown.items():
        assert view_kind_of(name) == kind, name
    for name in ("code.py", "data.csv", "scan.tiff", "song.flac", "notes.odt", "README", "DREAM.md"):
        assert kind_of(name) is None, name                                            # no card, nothing opens by itself
    assert kind_of("paper.pdf") == kind_of("deck.pptx") == "document"                 # the artifact kinds are as they were
    assert view_kind_of("tool.exe") is None and view_kind_of("archive.zip") is None


def test_the_file_list_and_open_in_app_follow_the_viewable_formats(studio, monkeypatch):
    from dream.gui import server as server_mod

    ws, srv, client = studio
    for name in ("code.py", "data.csv", "notes.odt", "scan.tiff", "tool.exe"):
        (ws / name).write_bytes(b"x")
    listed = client.get("/api/preview-files", headers={"X-Dream-Token": srv.token}).json()["files"]
    assert {f["path"]: f["type"] for f in listed} == {"code.py": "text", "data.csv": "text", "notes.odt": "document",
                                                      "scan.tiff": "image"}
    opened = []
    monkeypatch.setattr(server_mod, "open_in_app", opened.append)
    head = {"X-Dream-Token": srv.token}
    assert client.post("/api/open_file", json={"path": "notes.odt"}, headers=head).status_code == 200
    assert client.post("/api/open_file", json={"path": "code.py"}, headers=head).status_code == 400   # may be a script
    assert opened == [ws.resolve() / "notes.odt"]
