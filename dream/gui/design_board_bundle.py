"""Portable design documents with only their referenced, sanitized image assets.

A bundle is an inert ZIP container, never extracted to disk. Import previews do
not change the current board. Source bindings and read-only artifact references
cannot carry executable/source recovery material across workspaces.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import stat
import zipfile
import zlib

from .design_board import BoardError, MAX_DOCUMENT_BYTES, validate_document
from .design_board_files import (
    MAX_ASSETS, MAX_UPLOAD_BYTES, MAX_ZIP_BYTES, _append_asset, _asset, _name, _raster, _svg,
)

MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 128 * 1024
_ASSET_PATH = re.compile(r'assets/([0-9a-f]{64})\.(png|svg)\Z')
_STRIPPED_BINDINGS = 'Source-file bindings and their recovery text were omitted from this portable board.'
_DETACHED_COMPONENTS = 'Component instances became independent copies; workspace component definitions are not bundled.'


def _nodes(document):
    def walk(children):
        for node in children:
            yield node
            yield from walk(node.get('children', []))
    for artboard in document['artboards']:
        yield from walk(artboard['children'])


def _portable_document(document, *, exporting=False):
    document = validate_document(document)
    warnings = []
    if any('reference' in board for board in document['artboards']):
        raise BoardError('Portable boards cannot contain read-only artifact references. Import those artifacts as board images first.')
    for artboard in document['artboards']:
        if 'import_source' in artboard:
            _name(artboard['import_source']['name'])
    bindings = [node for node in _nodes(document) if 'source_binding' in node]
    components = [node for node in _nodes(document) if 'component' in node]
    if (bindings or components) and not exporting:
        raise BoardError('Portable boards cannot contain source-file bindings, recovery text or workspace component links.')
    for node in bindings:
        del node['source_binding']
    if bindings:
        warnings.append(_STRIPPED_BINDINGS)
    for node in components:
        del node['component']
    if components:
        warnings.append(_DETACHED_COMPONENTS)
    return document, warnings


def _canonical_asset(data, media_type, asset_id):
    if media_type not in ('image/png', 'image/svg+xml'):
        raise BoardError('Portable boards support sanitized PNG and SVG assets only.')
    if hashlib.sha256(data).hexdigest() != asset_id:
        raise BoardError('A portable image does not match its declared SHA-256 ID.')
    normalized, mime, width, height, _ = _raster(data, 'PNG') if media_type == 'image/png' else _svg(data)
    if normalized != data:
        raise BoardError('A portable image is not in the sanitized canonical format. Re-import the image before exporting.')
    return normalized, mime, width, height


def _json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise BoardError('Portable JSON cannot contain duplicate fields.')
            result[key] = value
        return result

    def constant(value):
        raise BoardError('Portable JSON numbers must be finite.')
    try:
        return json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, BoardError):
            raise
        raise BoardError('The portable board contains malformed JSON.') from exc


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def export_bundle(document, asset_store):
    """Return an inert portable ZIP for the caller's already revision-fenced board.

    Only read_asset is used; unrelated workspace assets and histories are never
    enumerated. The caller must authorize export and fence workspace/revision.
    """
    document, warnings = _portable_document(document, exporting=True)
    asset_ids = sorted({node['image']['asset_id'] for node in _nodes(document) if node['type'] == 'image'})
    if len(asset_ids) > MAX_ASSETS:
        raise BoardError('The portable board exceeds its 256 image asset limit.')
    pending = []
    for asset_id in asset_ids:
        data, mime = asset_store.read_asset(asset_id)
        _append_asset(pending, _canonical_asset(data, mime, asset_id))
    assets = [_asset(*asset) for asset in pending]
    manifest = {'schema_version': MANIFEST_VERSION, 'kind': 'dream-design-board', 'board': 'board.json',
                'assets': assets, 'warnings': warnings}
    members = [('manifest.json', _encoded(manifest)), ('board.json', _encoded(document))]
    for asset, meta in zip(pending, assets, strict=True):
        extension = 'png' if meta['media_type'] == 'image/png' else 'svg'
        members.append((f'assets/{meta["id"]}.{extension}', asset[0]))
    # ZIP_STORED keeps exports reproducible and avoids compression-ratio ambiguity.
    if sum(len(data) for _, data in members) > MAX_UPLOAD_BYTES:
        raise BoardError('This portable board exceeds the 20 MiB file limit. Export a smaller selection or use board JSON.')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_STORED) as archive:
        for name, data in members:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, data)
    result = output.getvalue()
    if len(result) > MAX_UPLOAD_BYTES:
        raise BoardError('This portable board exceeds the 20 MiB file limit. Export a smaller selection or use board JSON.')
    return result


def _members(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD_BYTES:
        raise BoardError('Portable board files must be nonempty and at most 20 MiB.')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            names = [entry.filename for entry in infos]
            if (not 2 <= len(infos) <= MAX_ASSETS + 2 or len(set(names)) != len(names)
                    or sum(entry.file_size for entry in infos) > MAX_ZIP_BYTES):
                raise BoardError('Portable board archive has duplicate, excessive or oversized entries.')
            if 'manifest.json' not in names or 'board.json' not in names:
                raise BoardError('Portable board archive needs manifest.json and board.json.')
            result = {}
            for entry in infos:
                name = entry.filename
                if name == 'manifest.json':
                    maximum = MAX_MANIFEST_BYTES
                elif name == 'board.json':
                    maximum = MAX_DOCUMENT_BYTES
                elif _ASSET_PATH.fullmatch(name):
                    maximum = MAX_UPLOAD_BYTES
                else:
                    raise BoardError('Portable board archive contains an unexpected or unsafe file name.')
                mode = entry.external_attr >> 16
                if (entry.is_dir() or stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG))
                        or entry.flag_bits & 1 or entry.file_size > maximum
                        or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or entry.file_size > max(1, entry.compress_size) * 200):
                    raise BoardError('Portable board archive contains encrypted, unsafe or oversized data.')
                decoded = bytearray()
                with archive.open(entry) as stream:
                    while chunk := stream.read(65536):
                        if len(decoded) + len(chunk) > maximum:
                            raise BoardError('A portable board entry exceeds its decoded size limit.')
                        decoded.extend(chunk)
                result[name] = bytes(decoded)
            return result
    except BoardError:
        raise
    except (zipfile.BadZipFile, zlib.error, ValueError, RuntimeError, NotImplementedError, OSError) as exc:
        raise BoardError('The portable board ZIP is damaged or encrypted.') from exc


def import_bundle(data, asset_store, filename='design.dreamboard'):
    """Validate all input, persist reusable sanitized images, return a board preview."""
    filename = _name(filename)
    members = _members(data)
    manifest = _json(members['manifest.json'])
    if (not isinstance(manifest, dict)
            or set(manifest) != {'schema_version', 'kind', 'board', 'assets', 'warnings'}
            or type(manifest['schema_version']) is not int or manifest['schema_version'] != MANIFEST_VERSION
            or manifest['kind'] != 'dream-design-board' or manifest['board'] != 'board.json'
            or not isinstance(manifest['assets'], list) or len(manifest['assets']) > MAX_ASSETS
            or not isinstance(manifest['warnings'], list)
            or any(not isinstance(warning, str) or warning not in (_STRIPPED_BINDINGS, _DETACHED_COMPONENTS) for warning in manifest['warnings'])
            or len(manifest['warnings']) > 2 or len(set(manifest['warnings'])) != len(manifest['warnings'])):
        raise BoardError('Unsupported or malformed portable board manifest.')
    document, _ = _portable_document(_json(members['board.json']))
    referenced = {node['image']['asset_id'] for node in _nodes(document) if node['type'] == 'image'}
    pending, seen, expected_files = [], set(), {'board.json', 'manifest.json'}
    for meta in manifest['assets']:
        if not isinstance(meta, dict) or set(meta) != {'id', 'media_type', 'width', 'height', 'size'}:
            raise BoardError('Malformed portable image metadata.')
        asset_id, mime = meta['id'], meta['media_type']
        if (not isinstance(asset_id, str) or not re.fullmatch(r'[0-9a-f]{64}', asset_id)
                or asset_id in seen or mime not in ('image/png', 'image/svg+xml')):
            raise BoardError('Portable image IDs must be unique SHA-256 values with supported media types.')
        seen.add(asset_id)
        extension = 'png' if mime == 'image/png' else 'svg'
        name = f'assets/{asset_id}.{extension}'
        expected_files.add(name)
        if name not in members:
            raise BoardError('A portable board image is missing.')
        asset = _canonical_asset(members[name], mime, asset_id)
        actual = _asset(*asset)
        if meta != actual or any(type(meta[key]) is not int for key in ('width', 'height', 'size')):
            raise BoardError('Portable image metadata does not match its decoded content.')
        _append_asset(pending, asset)
    if seen != referenced or set(members) != expected_files:
        raise BoardError('Portable board assets must exactly match its referenced image objects.')
    # All structure, hashes, images and quotas are checked before the first asset write.
    assets = asset_store.put_many(pending) if pending else []
    return {'format': 'dreamboard', 'editable': True, 'document': copy.deepcopy(document),
            'assets': assets, 'warnings': manifest['warnings'],
            'source': {'name': filename, 'sha256': hashlib.sha256(data).hexdigest()},
            'counts': {'total': len(document['artboards']),
                       'selected': list(range(1, len(document['artboards']) + 1)),
                       'artboards': len(document['artboards']), 'objects': sum(1 for _ in _nodes(document)),
                       'assets': len(assets)}}
