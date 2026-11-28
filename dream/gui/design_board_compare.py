"""Read-only, identity-bound preparation for static board-to-HTML comparison.

No browser, model, source write or report persistence lives here. The caller must
render the returned HTML in an opaque sandbox with a nonce-only script policy,
no network, no forms and no navigation. Only the caller's trusted measurement
script may execute; implementation scripts are removed. A prepared digest binds
the actual returned bytes, including the current local dependencies of archived
artifact HTML, rather than implying historical dependency snapshots exist.
"""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
from pathlib import PurePosixPath
import re

from bs4 import BeautifulSoup, Comment, Declaration, Doctype, ProcessingInstruction
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from .artifacts import SKIP_DIRS
from .bundle import prepare_studio_media
from .design_board import BoardBusy, BoardConflict, BoardError, DesignBoardStore, _ID, _keys, _text
from .design_board_routes import _reject_constant, _strict_object

MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_PREPARED_BYTES = 48 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_HTML_BYTES * 6 + 16 * 1024  # JSON may escape every input character.
MAX_ELEMENTS = 20_000
MAX_DEPTH = 128
MAX_ATTRIBUTES = 100_000
MAX_SOURCES = 200
_IDENTITY_KEYS = {'workspace', 'session_id', 'expected_revision', 'artboard_id', 'breakpoint'}
_BREAKPOINT_WIDTHS = {'desktop': 1280, 'tablet': 768, 'phone': 390}
_ARTIFACT_ID = re.compile(r'a[1-9][0-9]{0,15}\Z')
_SESSION_ID = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,255}\Z')
_HEADERS = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
_REMOVE = {'script', 'noscript', 'base', 'meta', 'link', 'iframe', 'frame', 'frameset',
           'object', 'embed', 'portal', 'fencedframe', 'applet', 'template', 'foreignobject',
           'animate', 'animatemotion', 'animatetransform', 'set', 'discard'}
_DROP_ATTRIBUTES = {'nonce', 'integrity', 'autofocus', 'autoplay', 'action', 'formaction',
                    'formtarget', 'target', 'ping', 'download', 'srcdoc', 'is', 'xmlns',
                    'xmlns:xlink', 'manifest', 'codebase', 'archive', 'usemap'}
_RASTER_DATA = re.compile(r'data:image/(?:png|jpeg|gif|webp|avif|bmp);base64,[A-Za-z0-9+/=\s]+\Z', re.I)
_VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
         'param', 'source', 'track', 'wbr'}


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _html(value, limit):
    if not isinstance(value, str) or not value.strip() or '\0' in value or len(value.encode('utf-8')) > limit:
        raise BoardError('Comparison HTML must be nonempty UTF-8 text within the size limit.')
    return value


class _Preflight(HTMLParser):
    """Reject excessive structure before any DOM or bundler tree is allocated."""
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.elements = self.attributes = 0
        self.stack = []

    def _start(self, tag, attrs, self_closing=False):
        self.elements += 1
        self.attributes += len(attrs)
        if self.elements > MAX_ELEMENTS or self.attributes > MAX_ATTRIBUTES:
            raise BoardError('Comparison HTML contains too many elements or attributes.')
        if not self_closing and tag not in _VOID:
            self.stack.append(tag)
            if len(self.stack) > MAX_DEPTH:
                raise BoardError('Comparison HTML nesting exceeds the supported depth.')

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, self_closing=True)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index] == tag:
                del self.stack[index:]
                break


def _preflight(text, limit):
    _html(text, limit)
    parser = _Preflight()
    try:
        for offset in range(0, len(text), 16 * 1024):
            parser.feed(text[offset:offset + 16 * 1024])
        parser.close()
    except AssertionError as exc:
        raise BoardError('Comparison HTML contains unsupported markup.') from exc


def _session(server):
    # Studio has a live property; the isolated preview supplies a plain mapping.
    value = getattr(server, '_session', None)
    if value is None:
        value = getattr(server, 'session', None)
    value = value.get('session_id') if isinstance(value, dict) else None
    if not isinstance(value, str) or not value or len(value) > 256:
        raise BoardError('Choose an active conversation before comparing a design.')
    return value


def _identity(payload):
    identity = {key: payload[key] for key in _IDENTITY_KEYS}
    _text(identity['workspace'], 4096, 'Workspace', empty=False)
    _text(identity['session_id'], 256, 'Session', empty=False)
    revision = identity['expected_revision']
    if type(revision) is not int or not 0 <= revision <= 2**53 - 2:
        raise BoardError('Comparison requires an integer saved board revision.')
    if not isinstance(identity['artboard_id'], str) or not _ID.fullmatch(identity['artboard_id']):
        raise BoardError('Select one saved artboard by its ID.')
    if not isinstance(identity['breakpoint'], str) or identity['breakpoint'] not in {'base', *_BREAKPOINT_WIDTHS}:
        raise BoardError('Choose base, desktop, tablet or phone for comparison.')
    return identity


def _checked(server, store, identity, workspace, session):
    if not _current(server, workspace, session):
        raise BoardConflict('The workspace or conversation changed. Reopen the comparison.')
    if identity['workspace'] != str(store.workspace) or identity['session_id'] != session:
        raise BoardConflict('The workspace or conversation changed. Reopen the comparison.')
    state = store._checked_state(identity['expected_revision'])
    board = state['board']
    artboard = next((item for item in board['artboards'] if item['id'] == identity['artboard_id']), None) if board else None
    if artboard is None:
        raise BoardError('Select an artboard in the saved design before comparing.')
    return {'width': _BREAKPOINT_WIDTHS.get(identity['breakpoint'], artboard['width']),
            'height': artboard['height']}


def _current(server, workspace, session):
    try:
        return server._workspace() == workspace and _session(server) == session
    except BoardError:
        return False


def _safe_path(registry, workspace, value):
    """Revalidate stored metadata; never trust a stale/corrupted index as a path."""
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise BoardError('The selected artifact has an invalid workspace path.')
    path = PurePosixPath(value)
    if ('\\' in value or ':' in value or path.is_absolute() or path.suffix.lower() not in {'.html', '.htm'}
            or any(not part or part in {'.', '..'} or part.startswith('.') or part in SKIP_DIRS
                   for part in value.split('/')) or registry._inside(value) != value):
        raise BoardError('Select registered HTML inside the active workspace, outside private folders.')
    # Do not follow a workspace file/directory replaced with a symlink since registration.
    target = workspace
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise BoardError('The selected artifact path changed. Register its current file again.')
    if not target.is_file():
        raise BoardError('The selected artifact file is no longer available in this workspace.')
    return target


def _library(server, workspace, session):
    registry = getattr(server, 'artifacts', None)
    if registry is None:
        return None, []
    if registry.workspace != workspace:
        raise BoardConflict('The artifact workspace changed. Reopen the comparison.')
    library = registry.library()
    if library.get('session_id') != session:
        raise BoardConflict('The artifact conversation changed. Reopen the comparison.')
    rows = []
    for row in [*library.get('session', []), *library.get('earlier', [])]:
        if row.get('type') != 'page':
            continue
        if (not isinstance(row.get('id'), str) or not _ARTIFACT_ID.fullmatch(row['id'])
                or not isinstance(row.get('session'), str) or not _SESSION_ID.fullmatch(row['session'])
                or type(row.get('version')) is not int or row['version'] < 1):
            continue
        try:
            _safe_path(registry, workspace, row.get('path'))
            _text(row.get('title'), 300, 'Artifact title')
        except BoardError:
            continue
        rows.append({key: row[key] for key in ('id', 'version', 'session', 'title', 'path')})
        if len(rows) == MAX_SOURCES:
            break
    return registry, rows


def _sanitize(text):
    """Bound parsing and remove executable/navigation surfaces, preserving static layout.

    This is defense in depth, not an HTML security policy substitute. CSS stays
    intact for measurement and may contain URLs: the caller's network-denying CSP
    is mandatory. Only embedded raster image URLs survive HTML attributes.
    """
    _preflight(text, MAX_PREPARED_BYTES)
    soup = BeautifulSoup(text, 'html.parser')
    elements = list(soup.find_all(True, limit=MAX_ELEMENTS + 1))
    if len(elements) > MAX_ELEMENTS or sum(len(node.attrs) for node in elements) > MAX_ATTRIBUTES:
        raise BoardError('Comparison HTML contains too many elements or attributes.')
    for node in elements:
        depth, parent = 0, node.parent
        while parent is not None:
            depth += 1
            if depth > MAX_DEPTH:
                raise BoardError('Comparison HTML nesting exceeds the supported depth.')
            parent = parent.parent
    script_removed = any(node.name == 'script' or any(str(key).lower().startswith('on') for key in node.attrs)
                         for node in elements)
    # Reverse traversal avoids touching a descendant after its parent decomposes.
    for node in reversed(elements):
        name = node.name.lower()
        if name in _REMOVE or ':' in name:
            node.decompose()
            continue
        for key in list(node.attrs):
            lowered = str(key).lower()
            if (lowered.startswith('on') or lowered in _DROP_ATTRIBUTES or ':' in lowered
                    or lowered in {'href', 'srcset', 'form', 'formmethod', 'formenctype'}):
                del node.attrs[key]
            elif lowered in {'src', 'poster', 'background', 'data'}:
                value = node.attrs[key]
                if name not in {'img', 'image', 'video', 'body', 'table', 'td'} or not isinstance(value, str) or not _RASTER_DATA.fullmatch(value):
                    del node.attrs[key]
    for node in list(soup.find_all(string=lambda item: isinstance(item, (Comment, Declaration, Doctype, ProcessingInstruction)))):
        node.extract()
    result = _html(str(soup), MAX_PREPARED_BYTES)
    warnings = ['Static HTML rendering only; this comparison does not verify application behavior.',
                'Network and local URLs are disabled. External styles, fonts and images may be missing.']
    if script_removed:
        warnings.append('Implementation scripts and event handlers were removed. Dynamic applications need rendered screenshot evidence.')
    return result, warnings


def _prepare(server, workspace, session, source):
    if not isinstance(source, dict) or not isinstance(source.get('kind'), str):
        raise BoardError('Select registered HTML or supply an HTML file.')
    if source['kind'] == 'html':
        _keys(source, {'kind', 'name', 'html'})
        name = _text(source['name'], 240, 'HTML file name', empty=False)
        if (name != name.strip() or name.startswith('.') or '/' in name or '\\' in name or ':' in name
                or any(ord(char) < 32 for char in name)
                or PurePosixPath(name).suffix.lower() not in {'.html', '.htm'}):
            raise BoardError('Use a plain .html or .htm file name, without a path.')
        raw = _html(source['html'], MAX_HTML_BYTES)
        _preflight(raw, MAX_HTML_BYTES)
        prepared = raw
        provenance = {'kind': 'html', 'name': name}
        extra = []
    elif source['kind'] == 'artifact':
        _keys(source, {'kind', 'id', 'version'}, {'session'})
        if not isinstance(source['id'], str) or not _ARTIFACT_ID.fullmatch(source['id']):
            raise BoardError('Select a registered artifact ID.')
        if type(source['version']) is not int or not 1 <= source['version'] <= 2**53 - 2:
            raise BoardError('Select an integer artifact version.')
        source_session = source.get('session', session)
        if not isinstance(source_session, str) or not _SESSION_ID.fullmatch(source_session):
            raise BoardError('Select a registered artifact session.')
        registry, rows = _library(server, workspace, session)
        row = next((row for row in rows if row['id'] == source['id'] and row['session'] == source_session), None)
        if registry is None or row is None:
            raise BoardError('The selected HTML artifact is unavailable in this workspace.')
        target = _safe_path(registry, workspace, row['path'])
        got = registry.read(source['id'], source['version'], source_session)
        if (got is None or got.get('type') != 'page' or got.get('path') != row['path']
                or got.get('_workspace') != str(workspace)):
            raise BoardError('The selected HTML artifact version is unavailable.')
        raw = _html(got.get('text'), MAX_HTML_BYTES)
        _preflight(raw, MAX_HTML_BYTES)
        try:
            prepared = prepare_studio_media(target, raw, workspace=workspace)
        except (OSError, ValueError, RuntimeError) as exc:
            raise BoardError('The selected artifact dependencies could not be prepared. Use a self-contained HTML file or rendered screenshot.') from exc
        _safe_path(registry, workspace, row['path'])
        provenance = {'kind': 'artifact', 'name': row['title'], 'path': row['path'],
                      'id': source['id'], 'version': source['version'], 'session': source_session}
        extra = ['Artifact HTML uses the selected saved version with current local dependencies. The prepared digest identifies this static rendering.']
        if '__dream_notice' in prepared:
            extra.append('Some artifact dependencies could not be inlined; the preview contains a preparation notice. Rendered screenshot evidence may be needed.')
    else:
        raise BoardError('Select registered HTML or supply an HTML file.')
    html, warnings = _sanitize(prepared)
    digest = _digest(html)
    provenance.update({'raw_sha256': _digest(raw), 'prepared_sha256': digest, 'rendering': 'static HTML rendering'})
    return {'html': html, 'warnings': warnings + extra, 'source_digest': digest, 'provenance': provenance}


def routes(server, *, store_factory=DesignBoardStore):
    async def endpoint(request):
        if not server._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401, headers=_HEADERS)
        origin = request.headers.get('origin')
        if ((origin is not None and origin.rstrip('/') != str(request.base_url).rstrip('/'))
                or request.headers.get('sec-fetch-site', 'same-origin').lower() not in {'same-origin', 'none'}):
            return JSONResponse({'error': 'Origin does not match this session.'}, status_code=403, headers=_HEADERS)
        try:
            workspace = server._workspace()
            store = store_factory(workspace)
            session = _session(server)
            if request.method != 'POST':
                query = request.query_params
                if set(query) != _IDENTITY_KEYS or any(len(query.getlist(key)) != 1 for key in query):
                    raise BoardError('Comparison requires one workspace, session, revision, artboard and breakpoint.')
                payload = dict(query)
                revision = payload['expected_revision']
                if not revision.isascii() or not revision.isdecimal() or len(revision) > 16:
                    raise BoardError('Comparison requires an integer saved board revision.')
                payload['expected_revision'] = int(revision)
            else:
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
                        return JSONResponse({'error': 'Comparison request exceeds the size limit.'}, status_code=413, headers=_HEADERS)
                    raw.extend(chunk)
                payload = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
                _keys(payload, _IDENTITY_KEYS | {'source'})
            identity = _identity(payload)

            def perform():
                viewport = _checked(server, store, identity, workspace, session)
                if request.method != 'POST':
                    _, rows = _library(server, store.workspace, session)
                    result = {'sources': rows}
                else:
                    result = _prepare(server, store.workspace, session, payload['source'])
                _checked(server, store, identity, workspace, session)
                return {**result, 'identity': identity, 'viewport': viewport}
            result = await run_in_threadpool(perform)
            # Check again after the worker's completion, before releasing bytes.
            await run_in_threadpool(_checked, server, store, identity, workspace, session)
            if not _current(server, workspace, session):
                raise BoardConflict('The workspace or conversation changed. Reopen the comparison.')
            return JSONResponse(result, headers=_HEADERS)
        except BoardBusy as exc:
            return JSONResponse({'error': str(exc)}, status_code=503, headers={**_HEADERS, 'Retry-After': '1'})
        except BoardConflict as exc:
            return JSONResponse({'error': str(exc)}, status_code=409, headers=_HEADERS)
        except BoardError as exc:
            return JSONResponse({'error': str(exc)}, status_code=400, headers=_HEADERS)
        except (ValueError, TypeError, UnicodeError, RecursionError, RuntimeError):
            return JSONResponse({'error': 'Comparison input or saved state is invalid. Check the selection and reload the saved board.'},
                                status_code=400, headers=_HEADERS)
        except OSError:
            return JSONResponse({'error': 'Comparison storage is unavailable; no changes were made.'}, status_code=400, headers=_HEADERS)
    return [Route('/api/design-board/compare/sources', endpoint, methods=['GET']),
            Route('/api/design-board/compare/prepare', endpoint, methods=['POST'])]
