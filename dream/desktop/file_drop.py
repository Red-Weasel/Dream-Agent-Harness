"""DREAM-445: a file dragged onto a conversation becomes an attachment.

WebKitGTK does not hand a dragged local file to the page. The page is offered only a link whose location is hidden
from it, so its own drop-to-attach code never runs, and the default action types the file's location into the
message box: it looked attached and nothing was sent (the owner, 2026-11-14; reproduced on WebKitGTK 2.52.6 with a
GTK drag source offering text/uri-list, the same with the web sandbox off). The window can see the file, so it
takes the drop before the web view does, uploads the file to the conversation exactly as the page's own upload
does, and gives the page the stored record through its existing `draftAttachments.adopt`.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

MAX_FILES, MAX_BYTES = 8, 25 * 1024 * 1024
# What the page's own upload needs to know, read from the page that will hold the files.
IDENTITY = ("JSON.stringify((s => s ? {workspace: s.workspace || '', session_id: s.session_id || '', "
            "held: (typeof draftAttachments === 'object' ? draftAttachments.ids().length : 0)} : null)"
            "(window.DREAM_SESSION))")


def local_paths(uris) -> list[Path]:
    """The regular local files among dragged URIs, in order, without duplicates."""
    found: list[Path] = []
    for uri in uris or []:
        parts = urlsplit(str(uri).strip())
        if parts.scheme != 'file' or parts.netloc not in ('', 'localhost'):
            continue
        path = Path(unquote(parts.path))
        try:
            if path.is_file() and path not in found:
                found.append(path)
        except OSError:
            continue
    return found


def upload(base: str, token: str, identity: dict, path: Path) -> dict:
    """Store one file in the conversation's workspace through its own upload route; returns the stored record."""
    if path.stat().st_size > MAX_BYTES:
        raise ValueError(f'{path.name} is over 25 MiB. Choose a smaller file.')
    request = Request(f'{base}/api/upload?name={quote(path.name, safe="")}', data=path.read_bytes(), method='POST',
                      headers={'Content-Type': 'application/octet-stream', 'X-Dream-Token': token,
                               'X-Dream-Workspace': quote(identity['workspace'], safe=''),
                               'X-Dream-Session': quote(identity['session_id'], safe='')})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=60) as response:
            record = json.loads(response.read())
    except HTTPError as exc:
        try:
            message = json.loads(exc.read()).get('error')
        except (ValueError, OSError):
            message = None
        raise ValueError(f'{path.name}: {message or "Dream could not store this file."}') from None
    except (OSError, ValueError):
        raise ValueError(f'{path.name}: Dream could not store this file. Try again.') from None
    if not isinstance(record, dict) or not isinstance(record.get('id'), str) or not isinstance(record.get('path'), str):
        raise ValueError(f'{path.name}: Dream did not confirm the stored file. Try again.')
    return {key: record.get(key) for key in ('id', 'name', 'size', 'path', 'workspace', 'session_id')}


def _say(view, text: str) -> None:
    view.run_javascript('typeof sysline === "function" && sysline(' + json.dumps(text) + ', "error")', None, None, None)


def _attach(view, paths: list[Path], address) -> None:
    from gi.repository import GLib

    where = address(view)
    if not where:
        _say(view, 'This conversation is still connecting. Drop the file again in a moment.')
        return
    base, token = where

    def identified(source, result):
        try:
            identity = json.loads(source.run_javascript_finish(result).get_js_value().to_string())
        except Exception:
            identity = None
        if not isinstance(identity, dict) or not identity.get('workspace') or not identity.get('session_id'):
            _say(view, 'Choose a workspace for this conversation before attaching files.')
            return
        room = MAX_FILES - int(identity.get('held') or 0)
        chosen, notes = paths[:max(room, 0)], []
        if len(chosen) < len(paths):
            notes.append('A message holds at most 8 files. Send these first or remove one, then drop the rest.')

        def work():
            records = []
            for path in chosen:
                try:
                    records.append(upload(base, token, identity, path))
                except (ValueError, OSError) as exc:
                    notes.append(str(exc))
            GLib.idle_add(done, records)

        def done(records):
            if records:
                view.run_javascript('try { draftAttachments.adopt(' + json.dumps(records) + '); } catch (error) '
                                    '{ sysline(error.message, "error"); }', None, None, None)
            if notes:
                _say(view, ' '.join(notes))
            return False

        threading.Thread(target=work, daemon=True).start()

    view.run_javascript(IDENTITY, None, identified)


def watch(view, address) -> None:
    """Take local-file drops on `view` before the web view does. `address(view)` returns the conversation's
    (base URL, token), or None while it is not connected. Drags that carry no local file are left to the page."""
    from gi.repository import Gtk

    seen: dict = {}

    def received(_view, context, _x, _y, selection, _info, _time):
        # The web view asks for the dragged data while the pointer moves; the same answer reaches this handler.
        uris = selection.get_uris()
        if uris:
            seen['context'], seen['uris'] = context, list(uris)
        return False

    def dropped(widget, context, _x, _y, time):
        if seen.get('context') is not context:
            return False
        paths = local_paths(seen.pop('uris', []))
        seen.clear()
        if not paths:
            return False
        Gtk.drag_finish(context, True, False, time)
        _attach(widget, paths, address)
        return True

    view.connect('drag-data-received', received)
    view.connect('drag-drop', dropped)
