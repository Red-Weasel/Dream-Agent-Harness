"""The Memory page (owner request, DREAM-083): read, edit and delete what Dream
remembers -- global long-term memories (memory/<name>.md) and project notebooks
(memory/projects/<project>/PROJECT.md). Authenticated like the skill editor; a
save or delete touches only files inside Dream's memory folder."""
import json
import re
import os
import hashlib
import errno
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import config
from ..memory import longterm, project as project_memory
from .server import RequestBodyTooLarge, StudioServer

MAX_JSON = 768_000
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")


def _stamp(info: os.stat_result) -> str:
    return datetime.fromtimestamp(info.st_mtime).isoformat(timespec="minutes")


def _project_label(owner: str, known: dict[str, str]) -> str:
    """How a memory's project reads to the owner (DREAM-185): the workspace's folder name, "Everywhere" for a user-wide
    memory, "Unassigned" for one no project claimed."""
    if owner == project_memory.USER:
        return "Everywhere"
    if owner in known:
        return Path(known[owner]).name or owner
    return "Unassigned" if owner in ("", project_memory.UNASSIGNED) else owner


def listing() -> dict:
    """Every memory with its project and dates (DREAM-185), so the list can group by project and sort by time."""
    from ..core import settings as runtime_settings
    known = project_memory.known()
    workspace = runtime_settings.workspace()
    current = project_memory.project_key(workspace) if workspace is not None else None
    items = []
    try:
        with longterm.memory_directory() as root:
            for filename in sorted(os.listdir(root)):
                if not filename.endswith(".md"):
                    continue
                name = filename[:-3]
                try:
                    path = _path("global", name)
                    raw, info = longterm.read_memory_entry(root, filename)
                except (ValueError, OSError):
                    continue
                mem = longterm.parse_file_text(path, raw.decode("utf-8", errors="replace")) or {}
                owner = project_memory.valid_owner(mem.get("project")) or project_memory.UNASSIGNED
                items.append({"scope": "global", "name": name, "title": str(mem.get("title") or name),
                              "description": mem.get("description", ""), "path": str(path),
                              "size": info.st_size, "updated": _stamp(info),
                              "created": str(mem.get("created_at") or "")[:10], "kind": mem.get("kind") or "",
                              "project": owner, "project_label": _project_label(owner, known),
                              "current": owner == current})
            try:
                with longterm.memory_directory(project_memory.PROJECTS_DIR_NAME, root_fd=root) as projects:
                    names = sorted(os.listdir(projects))
            except OSError:
                names = []
            for name in names:
                try:
                    path = _path("project", name)
                    with _directory("project", name, root_fd=root) as directory:
                        _, info = longterm.read_memory_entry(directory, path.name)
                except (ValueError, OSError):
                    continue
                workspace = known.get(name, "")
                items.append({"scope": "project", "name": name,
                              "title": (Path(workspace).name if workspace else name) + " — project notebook",
                              "description": workspace, "path": str(path), "size": info.st_size, "updated": _stamp(info),
                              "created": "", "kind": "notebook", "project": name,
                              "project_label": Path(workspace).name if workspace else name, "current": name == current})
    except FileNotFoundError:
        pass
    return {"items": items, "memory_dir": str(config.MEMORY_DIR),
            "current_project": _project_label(current, known) if current else None}


def _path(scope: str, name: str) -> Path:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or scope not in ("global", "project"):
        raise ValueError("Unknown memory.")
    path = (config.MEMORY_DIR / f"{name}.md" if scope == "global"
            else project_memory.projects_dir() / name / project_memory.NOTEBOOK)
    if scope == "global" and longterm.is_reserved(path.name):
        raise ValueError("That file is not a memory.")
    return path


@contextmanager
def _directory(scope: str, name: str, *, root_fd: int | None = None):
    parts = () if scope == "global" else (project_memory.PROJECTS_DIR_NAME, name)
    try:
        with longterm.memory_directory(*parts, root_fd=root_fd) as directory:
            yield directory
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Unknown memory.") from exc
        raise


def read(scope: str, name: str) -> dict:
    path = _path(scope, name)
    with _directory(scope, name) as directory:
        raw, _ = longterm.read_memory_entry(directory, path.name)
    return {"scope": scope, "name": name, "path": str(path),
            "text": raw.decode("utf-8", errors="replace"), "version": hashlib.sha256(raw).hexdigest()}


def save(scope: str, name: str, payload: dict) -> dict:
    path = _path(scope, name)
    with longterm.memory_edit_lock() as root:
        with _directory(scope, name, root_fd=root) as directory:
            raw, info = longterm.read_memory_entry(directory, path.name)
            expected = payload.get("expected_version")
            if not isinstance(expected, str) or expected != hashlib.sha256(raw).hexdigest():
                raise longterm.MemoryVersionError(
                    "Memory changed or its version is missing. Your draft is kept; reopen the memory before saving or deleting.")

            def unchanged():
                latest, current = longterm.read_memory_entry(directory, path.name)
                if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                        or hashlib.sha256(latest).hexdigest() != expected):
                    raise longterm.MemoryVersionError("Memory changed during the edit. Reopen it before retrying.")

            if payload.get("delete") is True:
                unchanged()
                os.unlink(path.name, dir_fd=directory)
                try:
                    os.fsync(directory)
                except OSError as exc:
                    raise longterm.MemoryDurabilityError(path, exc, action="deleted") from exc
                result = {"deleted": True, "scope": scope, "name": name}
            else:
                text = payload.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Memory text must not be empty; use Delete to remove it.")
                longterm.write_memory_entry(directory, path.name, text, before_replace=unchanged)
                result = {"saved": True, "scope": scope, "name": name, "path": str(path),
                          "version": hashlib.sha256(text.encode("utf-8")).hexdigest()}
        if scope == "global":
            try:
                longterm.write_index(directory=root)
                result["index_updated"] = True
            except Exception as exc:
                # The target is already committed. Preserve its receipt/version
                # so the UI neither claims rollback nor replays the mutation.
                result["index_updated"] = False
                result["index_error"] = type(exc).__name__
                result["warning"] = (
                    "Memory change applied, but its index could not be refreshed. "
                    "The index will be rebuilt on the next successful memory write or startup.")
        return result


def routes(server):
    async def endpoint(request):
        if not server._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401)
        origin = request.headers.get('origin')
        if request.method == 'POST' and origin and origin.rstrip('/') != str(request.base_url).rstrip('/'):
            return JSONResponse({'error': 'Origin does not match this session.'}, status_code=403)
        try:
            scope, name = request.path_params.get('scope'), request.path_params.get('name')
            if request.method != 'POST':
                result = await run_in_threadpool(read, scope, name) if name else await run_in_threadpool(listing)
            else:
                payload = await StudioServer._bounded_body(request, max_bytes=MAX_JSON)
                if not isinstance(payload, dict):
                    raise ValueError('Expected a memory object.')
                result = await run_in_threadpool(save, scope, name, payload)
            return JSONResponse(result, headers={'Cache-Control': 'no-store'})
        except RequestBodyTooLarge:
            return JSONResponse({'error': 'Memory request is too large.'}, status_code=413)
        except longterm.MemoryDurabilityError as exc:
            return JSONResponse({'error': str(exc)}, status_code=503)
        except longterm.MemoryVersionError as exc:
            return JSONResponse({'error': str(exc)}, status_code=409)
        except FileNotFoundError:
            return JSONResponse({'error': 'That memory no longer exists.'}, status_code=404)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({'error': 'Cannot safely access the memory files.'}, status_code=400)
    return [Route('/api/memory', endpoint, methods=['GET']),
            Route('/api/memory/{scope}/{name}', endpoint, methods=['GET', 'POST'])]
