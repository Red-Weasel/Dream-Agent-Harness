"""Bounded all-bot output inventory and offline static previews.

Every file read re-enters the descriptor-based owner resource boundary. Inventory
metadata is not a grant to read a cached path after a bot or file changes.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import PurePosixPath
import time
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from ..gui.artifacts import kind_of
from ..projects.workspace import _directory
from . import paths, resources

MAX_ARTIFACTS = 2000
MAX_BOTS = 256
MAX_ROOT_ENTRIES = 10000
MAX_SECONDS = 2.0
MAX_MEDIA = 8 * 1024 * 1024
MAX_ASSETS = 16
MAX_EMBEDDED = 4 * 1024 * 1024
MAX_TAGS = 10000
STATIC_CSP = ("default-src 'none'; script-src 'none'; connect-src 'none'; "
              "style-src 'unsafe-inline'; img-src data: blob:; media-src 'none'; "
              "frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
_FORBIDDEN = {'script', 'iframe', 'frame', 'frameset', 'object', 'embed', 'base', 'meta',
              'foreignobject', 'animate', 'animatemotion', 'animatetransform', 'set', 'portal'}
_URL_ATTRS = {'href', 'xlink:href', 'src', 'srcset', 'action', 'formaction', 'background', 'poster', 'data', 'ping'}
_MEDIA = {'.mp4': ('video', 'video/mp4'), '.webm': ('video', 'video/webm'),
          '.mp3': ('audio', 'audio/mpeg'), '.wav': ('audio', 'audio/wav')}


def list_artifacts(store):
    started = time.monotonic()
    rows, problems, candidates = [], [], []
    truncated = False
    try:
        with _directory(store.root()) as fd, os.scandir(fd) as entries:
            for n, entry in enumerate(entries):
                if n >= MAX_ROOT_ENTRIES or time.monotonic() - started >= MAX_SECONDS:
                    truncated = True
                    break
                if paths.BOT_ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                    candidates.append(entry.name)
    except FileNotFoundError:
        return {'artifacts': [], 'truncated': False, 'problems': []}
    if len(candidates) > MAX_BOTS:
        truncated = True
    for bot_id in sorted(candidates)[:MAX_BOTS]:
        if len(rows) >= MAX_ARTIFACTS or time.monotonic() - started >= MAX_SECONDS:
            truncated = True
            break
        try:
            bot = resources.resource_bot(store, bot_id)
            listing = resources.list_files(bot, areas=('output',))
            truncated |= listing['truncated']
            for row in listing['files']:
                kind = kind_of(row['path'])
                if kind is None:
                    continue
                if len(rows) >= MAX_ARTIFACTS:
                    truncated = True
                    break
                rows.append({**row, 'id': hashlib.sha256((bot.id + '\0' + row['path']).encode()).hexdigest()[:32],
                             'bot_id': bot.id, 'bot_name': bot.name, 'type': kind, 'title': row['name']})
        except (OSError, ValueError, KeyError):
            if not problems:
                problems.append('Some bot outputs could not be listed. Protected or damaged folders were skipped.')
    rows.sort(key=lambda row: (-row['modified'], row['bot_id'], row['path']))
    return {'artifacts': rows, 'truncated': truncated, 'problems': problems}


def _asset_path(relative, value):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError('Unsupported asset path.')
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith('/'):
        raise ValueError('Only local output assets can be embedded.')
    parts = list(PurePosixPath(relative).parent.parts)
    for part in unquote(parsed.path).split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            if not parts:
                raise ValueError('Asset outside output folder.')
            parts.pop()
        else:
            parts.append(part)
    result = '/'.join(parts)
    resources._parts(result)
    return result


def _static_html(bot, relative, text):
    soup = BeautifulSoup(text, 'html.parser')
    tags = list(soup.find_all(True))
    if len(tags) > MAX_TAGS:
        raise ValueError('This page is too complex for a bounded static preview.')
    embedded, assets = 0, 0
    for tag in tags:
        if tag.parent is None:
            continue
        name = tag.name.lower()
        if name in _FORBIDDEN:
            tag.decompose()
            continue
        original_source = tag.get('src') if name == 'img' else tag.get('href') if name == 'link' else None
        for key in list(tag.attrs):
            if key.lower().startswith('on') or key.lower() in _URL_ATTRS:
                del tag.attrs[key]
        if name == 'link':
            try:
                if 'stylesheet' not in (tag.get('rel') or []) or assets >= MAX_ASSETS:
                    raise ValueError('Not a local stylesheet.')
                asset = _asset_path(relative, original_source)
                if not asset.lower().endswith('.css'):
                    raise ValueError('Unsupported stylesheet.')
                row = resources.read_file(bot, 'output', asset)
                css = row.get('text')
                if css is None or row.get('truncated'):
                    raise ValueError('Stylesheet unavailable.')
                embedded += len(css.encode('utf-8'))
                if embedded > MAX_EMBEDDED:
                    raise ValueError('Static preview asset limit reached.')
                # CSS is HTML raw text. Escape '<' so a local stylesheet cannot
                # terminate this element and insert fresh markup after sanitizing.
                style = soup.new_tag('style'); style.string = css.replace('<', r'\3c ')
                tag.replace_with(style); assets += 1
            except (ValueError, OSError):
                tag.decompose()
        elif name == 'img':
            try:
                if assets >= MAX_ASSETS:
                    raise ValueError('Static preview asset limit reached.')
                row = resources.read_file(bot, 'output', _asset_path(relative, original_source))
                if row.get('preview') != 'image' or not row.get('base64'):
                    raise ValueError('Not a validated raster image.')
                embedded += len(row['base64'])
                if embedded > MAX_EMBEDDED:
                    raise ValueError('Static preview asset limit reached.')
                tag['src'] = 'data:' + row['mime'] + ';base64,' + row['base64']; assets += 1
            except (ValueError, OSError):
                pass
        elif name == 'form':
            tag.unwrap()
        elif name in {'button', 'input', 'select', 'textarea'}:
            tag['disabled'] = ''
    # Put the trusted policy before all artifact markup. Scripts and navigation
    # are also disabled by the caller's empty iframe sandbox.
    document = BeautifulSoup('<!doctype html><html><head></head><body></body></html>', 'html.parser')
    meta = document.new_tag('meta'); meta['http-equiv'] = 'Content-Security-Policy'; meta['content'] = STATIC_CSP
    document.head.append(meta)
    policy_style = document.new_tag('style'); policy_style.string = '*{animation:none!important;transition:none!important}body{overflow-wrap:anywhere}'
    document.head.append(policy_style)
    if soup.head:
        for child in list(soup.head.contents):
            document.head.append(child.extract())
    source = soup.body if soup.body else soup
    for child in list(source.contents):
        if getattr(child, 'name', None) == 'html':
            for nested in list(child.contents):
                document.body.append(nested.extract())
        else:
            document.body.append(child.extract())
    return str(document)


def read_artifact(bot, relative):
    resources._parts(relative)
    kind = kind_of(relative)
    if kind is None:
        raise ValueError('This output file is not an artifact preview type.')
    suffix = PurePosixPath(relative).suffix.lower()
    if suffix in _MEDIA:
        try:
            row, data = resources.read_bytes(bot, 'output', relative, limit=MAX_MEDIA)
        except ValueError:
            # Preserve the safe download option without reading oversized bytes.
            row = resources.file_metadata(bot, 'output', relative)
            return {**row, 'preview': None, 'reason': 'Media preview is limited to 8 MiB. Download to open this file.'}
        preview, mime = _MEDIA[suffix]
        return {**row, 'type': kind, 'preview': preview, 'mime': mime, 'base64': base64.b64encode(data).decode('ascii')}
    row = resources.read_file(bot, 'output', relative)
    if kind in ('page', 'svg') and 'text' in row:
        try:
            return {**row, 'type': kind, 'preview': 'html', 'html': _static_html(bot, relative, row['text'])}
        except ValueError:
            return {**row, 'type': kind, 'preview': 'text', 'reason': 'Showing source because the static preview exceeds its complexity limit.'}
    return {**row, 'type': kind}
