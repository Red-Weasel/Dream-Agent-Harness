"""A document's pages in the preview panel (DREAM-431).

The panel used to show a card ("The preview cannot render this kind of file here") for every PDF, Word, PowerPoint
and Excel file. Neither engine Dream's page runs in can be relied on for that: WebKitGTK (the desktop window) has no
PDF viewer it will put in a frame, and an Office file has none anywhere. So the pages are drawn here, on this
computer, and the panel shows them as pictures, one under the other, the same in every engine:

- a PDF: Poppler's ``pdfinfo`` (page count and sizes) and ``pdftoppm`` (one page to PNG), as the design board's PDF
  import already uses them;
- a Word, PowerPoint, Excel, OpenDocument or RTF file: LibreOffice converts it to PDF once (headless, its own
  profile, a copy of the file so nothing is written beside the owner's), and that PDF's pages are drawn as above;
- a TIFF, which browsers do not decode: Pillow draws each frame.

Everything drawn is kept under ``var/preview-pages`` by a key of the file's path, size and modification time, so a
page is drawn once and an edited file is drawn again; the folder is trimmed to ``CACHE_MAX_BYTES``. The converters
run with resource limits set in a fresh interpreter (as ``design_board_files._limited_process``), in their own
process group so a timeout stops LibreOffice's helper processes too. A missing tool, a password-protected or
damaged file and a timeout come back as one sentence the panel shows on the file's card, with Open in app and
Download beside it.

Routes: ``GET /api/preview-pages?path=`` (the token header) -> the page count, the shown pages' sizes and a stamp;
``GET /api/preview-page?path=&page=&w=&token=`` (the token in the query, as ``/api/download``: an <img> cannot send a
header) -> one page as PNG.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import config

PDF_SUFFIXES = frozenset({".pdf"})
OFFICE_SUFFIXES = frozenset({".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp", ".xlsx", ".xls", ".ods"})
RASTER_SUFFIXES = frozenset({".tif", ".tiff"})
PAGED_SUFFIXES = PDF_SUFFIXES | OFFICE_SUFFIXES | RASTER_SUFFIXES
MAX_PAGES = 200                       # pages the panel lists; Open in app has the rest
WIDTHS = (800, 1200, 1600, 2000)      # the pixel widths a page is drawn at (the panel asks for the one it needs)
MAX_SOURCE_BYTES = 200 * 1024 * 1024
CACHE_MAX_BYTES = 512 * 1024 * 1024
CONVERT_TIMEOUT_S = 120
RENDER_TIMEOUT_S = 30
_OUT_CAP = 256 * 1024

_NEEDS_POPPLER = ("Showing PDF pages needs Poppler's pdfinfo and pdftoppm, which are not installed on this computer. "
                  "Open in app or Download instead.")
_NEEDS_OFFICE = ("Showing Word, PowerPoint, Excel and OpenDocument files needs LibreOffice, which is not installed on "
                 "this computer. Open in app or Download instead.")


class PreviewError(Exception):
    """One sentence for the owner, and the HTTP status the route answers with."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def cache_dir() -> Path:
    return config.VAR_DIR / "preview-pages"


def source_key(src: Path) -> str:
    """The cache name of a file as it is now: an edit (new size or time) is a new key."""
    info = src.stat()
    return hashlib.sha256(f"{src}\0{info.st_mtime_ns}\0{info.st_size}".encode()).hexdigest()[:32]


# Resource limits are set in a fresh interpreter, never preexec_fn in a server thread (design_board_files).
# argv: cpu seconds, address-space bytes (0: unlimited, LibreOffice maps far more than it uses), file-size bytes.
_WRAPPER = ("import os,resource,sys;"
            "c,m,f=(int(x) for x in sys.argv[1:4]);"
            "resource.setrlimit(resource.RLIMIT_CPU,(c,c));"
            "m and resource.setrlimit(resource.RLIMIT_AS,(m,m));"
            "resource.setrlimit(resource.RLIMIT_FSIZE,(f,f));"
            "os.execv(sys.argv[4],sys.argv[4:])")


def _run(command: list[str], *, cwd: Path, timeout: float, cpu: int, memory: int, fsize: int,
         env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Run one converter; (exit code, stdout, stderr), each output capped. A timeout kills its whole process group."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen([sys.executable, "-c", _WRAPPER, str(cpu), str(memory), str(fsize), *command],
                                    cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    env=env or {"PATH": os.defpath, "LC_ALL": "C"}, start_new_session=True)
        except OSError as exc:
            raise PreviewError(f"{Path(command[0]).name} could not be started: {exc.strerror or exc}.", 503) from exc
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
            raise PreviewError(f"Drawing this file took longer than {int(timeout)} seconds and was stopped. "
                               "Open in app or Download instead.", 504) from None
        out.seek(0)
        err.seek(0)
        return (code, out.read(_OUT_CAP).decode("utf-8", "replace"), err.read(_OUT_CAP).decode("utf-8", "replace"))


def _tool(name: str, missing: str) -> str:
    found = shutil.which(name)
    if not found:
        raise PreviewError(missing, 503)
    return found


def _ensure_cache() -> Path:
    folder = cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    return folder


# --- the PDF a file's pages come from ----------------------------------------------------------------------------

_convert_lock = threading.Lock()      # one LibreOffice at a time: its profile is shared, and it is heavy


def _office_pdf(src: Path, key: str) -> Path:
    folder = _ensure_cache()
    out = folder / f"{key}.pdf"
    if out.is_file():
        return out
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise PreviewError(_NEEDS_OFFICE, 503)
    with _convert_lock:
        if out.is_file():
            return out
        # Its own profile and home: no clash with a LibreOffice the owner has open, and fonts are indexed once.
        home = folder / ".libreoffice"
        home.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="convert-", dir=folder) as tmp:
            # A copy under a plain name: LibreOffice leaves no lock file beside the owner's file and cannot read the
            # name as an option.
            work = Path(tmp) / ("input" + src.suffix.lower())
            shutil.copyfile(src, work)
            code, _, err = _run([soffice, f"-env:UserInstallation={home.as_uri()}", "--headless", "--invisible",
                                 "--norestore", "--nolockcheck", "--nodefault", "--nologo",
                                 "--convert-to", "pdf", "--outdir", tmp, str(work)],
                                cwd=Path(tmp), timeout=CONVERT_TIMEOUT_S, cpu=CONVERT_TIMEOUT_S, memory=0,
                                fsize=256 * 1024 * 1024,
                                env={"PATH": os.defpath, "HOME": str(home), "LANG": "C.UTF-8"})
            made = Path(tmp) / "input.pdf"
            if code or not made.is_file() or made.stat().st_size == 0:
                raise PreviewError(f"LibreOffice could not convert {src.name} for the preview; the file may be damaged, "
                                   "password-protected or not what its name says. Open in app or Download instead.")
            os.replace(made, out)
    _prune(force=True)
    return out


def _pdf_of(src: Path, key: str) -> Path:
    return src if src.suffix.lower() in PDF_SUFFIXES else _office_pdf(src, key)


_PAGES = re.compile(r"^Pages:\s+(\d+)\s*$", re.M)
_SIZE = re.compile(r"^Page\s+(\d+)\s+size:\s+([\d.]+)\s+x\s+([\d.]+)", re.M)
_ROT = re.compile(r"^Page\s+(\d+)\s+rot:\s+(\d+)", re.M)


def _pdf_info(src: Path, pdf: Path) -> dict[str, Any]:
    pdfinfo = _tool("pdfinfo", _NEEDS_POPPLER)
    _tool("pdftoppm", _NEEDS_POPPLER)
    # -l past the last page is clamped by pdfinfo itself; one call gives the count and every shown page's size.
    code, out, err = _run([pdfinfo, "-f", "1", "-l", str(MAX_PAGES), str(pdf)], cwd=pdf.parent,
                          timeout=RENDER_TIMEOUT_S, cpu=RENDER_TIMEOUT_S, memory=1 << 30, fsize=1 << 20)
    if code:
        if "password" in err.lower():
            raise PreviewError(f"{src.name} is password-protected, so the preview cannot open it. "
                               "Open in app or Download instead.")
        raise PreviewError(f"{src.name} could not be read as a PDF; it may be damaged. Open in app or Download instead.")
    match = _PAGES.search(out)
    pages = int(match[1]) if match else 0
    if pages < 1:
        raise PreviewError(f"{src.name} has no pages to show.")
    sizes = {int(n): (float(w), float(h)) for n, w, h in _SIZE.findall(out)}
    for n, rot in _ROT.findall(out):
        if int(rot) % 180 and int(n) in sizes:
            w, h = sizes[int(n)]
            sizes[int(n)] = (h, w)
    shown = min(pages, MAX_PAGES)
    fallback = sizes.get(1, (612.0, 792.0))
    return {"pages": pages, "shown": shown,
            "sizes": [[round(sizes.get(n, fallback)[0], 2), round(sizes.get(n, fallback)[1], 2)]
                      for n in range(1, shown + 1)]}


def _raster_info(src: Path) -> dict[str, Any]:
    from PIL import Image

    try:
        with Image.open(src) as im:
            pages = max(1, int(getattr(im, "n_frames", 1)))
            sizes = []
            for n in range(min(pages, MAX_PAGES)):
                im.seek(n)
                sizes.append([im.width, im.height])
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise PreviewError(f"{src.name} could not be read as an image: {exc}. Open in app or Download instead.") from exc
    return {"pages": pages, "shown": len(sizes), "sizes": sizes}


def page_info(src: Path) -> dict[str, Any]:
    """The page count, each shown page's size (any unit: the panel uses only the ratio) and a stamp that changes when
    the file does. A Word, PowerPoint or Excel file is converted here, so the first call for one can take seconds."""
    key = source_key(src)
    folder = _ensure_cache()
    memo = folder / f"{key}.json"
    try:
        info = json.loads(memo.read_text())
        if isinstance(info, dict) and isinstance(info.get("sizes"), list):
            return info
    except (OSError, ValueError):
        pass
    suffix = src.suffix.lower()
    if suffix in RASTER_SUFFIXES:
        info = _raster_info(src)
        info["source"] = "image"
    else:
        info = _pdf_info(src, _pdf_of(src, key))
        info["source"] = "pdf" if suffix in PDF_SUFFIXES else "converted"
    info["stamp"] = key
    try:
        memo.write_text(json.dumps(info))
    except OSError:
        pass
    return info


# --- one page as a picture ---------------------------------------------------------------------------------------

_render_slots = threading.BoundedSemaphore(2)   # a long document's pages are asked for as the owner scrolls


def page_width(raw: Any) -> int:
    """The smallest drawn width at least as wide as asked (the panel asks for its width times the pixel ratio)."""
    try:
        asked = int(raw)
    except (TypeError, ValueError):
        return WIDTHS[1]
    return next((w for w in WIDTHS if w >= asked), WIDTHS[-1])


def render_page(src: Path, page: int, width: int) -> Path:
    """Page ``page`` (1-based) of ``src`` as a PNG ``width`` pixels wide, drawn once and kept."""
    info = page_info(src)
    if not 1 <= page <= int(info["shown"]):
        raise PreviewError(f"{src.name} has no page {page} to show.", 404)
    key = str(info["stamp"])
    folder = _ensure_cache()
    out = folder / f"{key}-p{page}-w{width}.png"
    if out.is_file():
        return out
    with _render_slots:
        if out.is_file():
            return out
        with tempfile.TemporaryDirectory(prefix="page-", dir=folder) as tmp:
            made = Path(tmp) / "page.png"
            if src.suffix.lower() in RASTER_SUFFIXES:
                _raster_page(src, page, width, made)
            else:
                pdftoppm = _tool("pdftoppm", _NEEDS_POPPLER)
                code, _, _ = _run([pdftoppm, "-f", str(page), "-l", str(page), "-singlefile", "-png",
                                   "-scale-to-x", str(width), "-scale-to-y", "-1",
                                   str(_pdf_of(src, key)), str(Path(tmp) / "page")],
                                  cwd=Path(tmp), timeout=RENDER_TIMEOUT_S, cpu=RENDER_TIMEOUT_S, memory=2 << 30,
                                  fsize=96 * 1024 * 1024)
                if code or not made.is_file():
                    raise PreviewError(f"Page {page} of {src.name} could not be drawn.")
            os.replace(made, out)
    _prune()
    return out


def _raster_page(src: Path, page: int, width: int, out: Path) -> None:
    from PIL import Image

    try:
        with Image.open(src) as im:
            im.seek(page - 1)
            frame = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        if frame.width > width:
            frame = frame.resize((width, max(1, round(frame.height * width / frame.width))), Image.LANCZOS)
        frame.save(out, "PNG")
    except (OSError, ValueError, EOFError, Image.DecompressionBombError) as exc:
        raise PreviewError(f"Page {page} of {src.name} could not be drawn: {exc}.") from exc


# --- keeping the cache bounded -----------------------------------------------------------------------------------

_prune_lock = threading.Lock()
_writes = 0


def _prune(*, force: bool = False) -> None:
    """Oldest drawn pages and converted PDFs go first once the folder is over its cap (checked every 25 pages)."""
    global _writes
    with _prune_lock:
        _writes += 1
        if not force and _writes % 25:
            return
        entries = []
        for p in cache_dir().iterdir():
            try:
                if p.is_file():
                    info = p.stat()
                    entries.append((info.st_mtime, info.st_size, p))
            except OSError:
                continue
        total = sum(size for _, size, _ in entries)
        if total <= CACHE_MAX_BYTES:
            return
        for _, size, p in sorted(entries):
            p.unlink(missing_ok=True)
            total -= size
            if total <= CACHE_MAX_BYTES * 0.8:
                break


# --- routes ------------------------------------------------------------------------------------------------------

def routes(server: Any) -> list[Route]:
    def target(request: Any) -> Path:
        p = server._inside(request.query_params.get("path") or "")
        try:
            found = p is not None and p.is_file()
        except OSError:
            found = False
        if not found:
            raise PreviewError("path must name a file inside the workspace", 400)
        if p.suffix.lower() not in PAGED_SUFFIXES:
            raise PreviewError(f"The preview does not draw pages for {p.name}.", 415)
        if p.stat().st_size > MAX_SOURCE_BYTES:
            raise PreviewError(f"{p.name} is larger than the preview's {MAX_SOURCE_BYTES >> 20} MB limit. "
                               "Open in app or Download instead.", 413)
        return p

    async def pages(request: Any) -> Response:
        if not server._authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            info = await run_in_threadpool(page_info, target(request))
        except PreviewError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        return JSONResponse(info, headers={"Cache-Control": "no-store"})

    async def page(request: Any) -> Response:
        if not server._authorized(request, query=True):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            number = int(request.query_params.get("page") or 1)
        except ValueError:
            return JSONResponse({"error": "page must be a number"}, status_code=400)
        try:
            src = target(request)
            png = await run_in_threadpool(render_page, src, number, page_width(request.query_params.get("w")))
            data = await run_in_threadpool(png.read_bytes)
        except PreviewError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except OSError:   # trimmed from the cache between drawing and reading: the next request draws it again
            return JSONResponse({"error": "the page is being redrawn; try again"}, status_code=503)
        # The URL carries the file's stamp, so a cached page is never a stale one.
        return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    return [Route("/api/preview-pages", pages), Route("/api/preview-page", page)]
