"""Model Lab: discover workspace instruments, never start jobs or serve their HTML on Studio's origin."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from .bundle import prepare_studio_media
from .page_server import _open_pinned

PREFERRED = 'docs/research/sgrvq-live/live_status.json'
SKIP = {'node_modules', '__pycache__', 'site-packages', 'venv', 'target', 'vendor'}
LIMIT = 256


def discover(root: Path) -> dict:
    # Depth-first, research first. No link traversal. A wide workspace must not monopolize a worker.
    statuses: list[str] = []
    pages: list[str] = []
    remaining = 100_000
    limited = False
    for folder, dirs, files, fd in os.fwalk(root, follow_symlinks=False):
        dirs[:] = sorted((d for d in dirs if not d.startswith('.') and d not in SKIP),
                         key=lambda d: (d not in {'docs', 'research', 'sgrvq-live', 'sgrvq-architecture'}, d))
        prefix = Path(folder).relative_to(root)
        if len(prefix.parts) >= 64 and dirs:
            limited = True
            dirs.clear()
        for name in sorted(files):
            target = statuses if name == 'live_status.json' else pages if name.lower().endswith(('.html', '.htm')) else None
            if target is None or name.startswith('.'):
                continue
            try:
                if not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    continue
                (prefix / name).as_posix().encode()  # skip undecodable Unix filenames
            except (OSError, UnicodeError):
                continue
            if len(target) >= LIMIT:
                limited = True
                continue
            target.append((prefix / name).as_posix())
        remaining -= len(dirs) + len(files) + 1
        if remaining <= 0:
            limited = True
            break
    return {'sources': sorted(statuses, key=lambda p: (p != PREFERRED, p)),
            'pages': sorted(pages, key=lambda p: (not p.startswith('docs/research/'), p)), 'limited': limited}


def read(root: Path, relative: str, limit: int) -> tuple[str, float]:
    # relative is from the catalog only. Refuse even an intermediate folder exchanged for a symlink.
    fd, info = _open_pinned(root, Path(relative))
    with os.fdopen(fd, 'rb') as stream:
        if info.st_size > limit or len(data := stream.read(limit + 1)) > limit:
            raise ValueError('File exceeds the preview limit.')
    return data.decode('utf-8-sig'), info.st_mtime


def snapshot(root: Path, path: str) -> dict:
    try:
        raw, modified = read(root, path, 1024 * 1024)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        # Reject NaN, overflow to infinity, and unpaired surrogates before handing data to JSONResponse.
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
        return {'data': data, 'mtime': modified}
    except (ValueError, OSError, RecursionError):
        return {'error': 'Snapshot unreadable (expected a UTF-8 JSON object under 1 MiB). Retrying…'}


def routes(server) -> list[Route]:
    lock = asyncio.Lock()
    cached_root = None
    expires = 0.0
    catalog: dict[str, Any] = {}

    def answer(body: dict, status=200):
        return JSONResponse(body, status_code=status, headers={'Cache-Control': 'no-store'})

    async def endpoint(request):
        nonlocal cached_root, expires, catalog
        if not server._authorized(request):
            return answer({'error': 'Unauthorized'}, 401)
        root = server._workspace()
        if root is None:
            return answer({'error': 'Open a workspace to watch its runs.'}, 404)
        try:
            async with lock:
                if root != cached_root or time.monotonic() >= expires:
                    catalog = await run_in_threadpool(discover, root)
                    cached_root, expires = root, time.monotonic() + 15
                index = catalog
            page = request.query_params.get('page')
            source = request.query_params.get('source', '')
            if page is not None:
                if page not in index['pages']:
                    return answer({'error': 'Visualization not found.'}, 404)
                html, _ = await run_in_threadpool(read, root, page, 2 * 1024 * 1024)
                result = {'html': await run_in_threadpool(prepare_studio_media, root / page, html,
                                                          workspace=root, live_status=True)}
            else:
                if source and source not in index['sources']:
                    source = ''  # removed while following it; move to the first surviving source
                source = source or next(iter(index['sources']), '')
                result = {**index, 'source': source, 'run': await run_in_threadpool(snapshot, root, source) if source else {}}
                viewer = request.query_params.get('viewer', '')
                if viewer in index['pages']:
                    sibling = (Path(viewer).parent / 'live_status.json').as_posix()
                    if sibling in index['sources']:
                        peer = result['run'] if sibling == source else await run_in_threadpool(snapshot, root, sibling)
                        result['viewer_data'] = peer.get('data')
            if server._workspace() != root:
                return answer({'error': 'Workspace changed; refreshing.'}, 409)
            return answer(result)
        except (OSError, ValueError):
            return answer({'error': 'Workspace file inaccessible or exceeds the preview limit.'}, 422)

    return [Route('/api/model-lab', endpoint)]
