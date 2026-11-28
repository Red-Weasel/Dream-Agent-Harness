"""Bounded local design imports and workspace-private, content-addressed assets.

Original uploads are never retained. Previewing stores sanitized image assets;
only the separate revision-checked board API can insert the preview document.
"""
from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from uuid import uuid4
import zipfile
import zlib

from .. import config
from .design_board import (
    BoardBusy, BoardConflict, BoardError, _acquire_exclusive, _directory,
    _regular_private, validate_document,
)

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_ASSETS = 256
MAX_ASSET_BYTES = 256 * 1024 * 1024
MAX_SELECTION = 8
MAX_IMPORT_PIXELS = 32_000_000
MAX_SVG_TEXT = 10_000
MAX_SVG_GEOMETRY = 200_000
MAX_IMPORT_ASSET_BYTES = 64 * 1024 * 1024
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_REQUEST_BYTES = ((MAX_UPLOAD_BYTES + 2) // 3) * 4 + 8192
_ASSET_ID = re.compile(r'[0-9a-f]{64}\Z')
_IMPORT_GATE = threading.BoundedSemaphore(2)
_RASTER = {'png': 'PNG', 'jpg': 'JPEG', 'jpeg': 'JPEG', 'webp': 'WEBP',
           'gif': 'GIF', 'bmp': 'BMP', 'tif': 'TIFF', 'tiff': 'TIFF'}
_SVG_NS = 'http://www.w3.org/2000/svg'
_SVG_TAGS = {'svg', 'g', 'defs', 'path', 'rect', 'circle', 'ellipse', 'line', 'polyline',
             'polygon', 'text', 'tspan', 'title', 'desc', 'linearGradient', 'radialGradient',
             'stop', 'clipPath'}
_SVG_ATTRS = {'id', 'x', 'y', 'x1', 'x2', 'y1', 'y2', 'width', 'height', 'viewBox',
              'preserveAspectRatio', 'rx', 'ry', 'cx', 'cy', 'r', 'd', 'points', 'transform',
              'fill', 'fill-opacity', 'fill-rule', 'stroke', 'stroke-width', 'stroke-opacity',
              'stroke-linecap', 'stroke-linejoin', 'stroke-miterlimit', 'stroke-dasharray',
              'stroke-dashoffset', 'opacity', 'font-family', 'font-size', 'font-weight',
              'text-anchor', 'dominant-baseline', 'dx', 'dy', 'offset', 'stop-color',
              'stop-opacity', 'gradientUnits', 'gradientTransform', 'spreadMethod',
              'fx', 'fy', 'clip-path', 'clipPathUnits'}


def capabilities():
    """Honest format support; no filesystem scan, conversion or model call."""
    pdf = bool(shutil.which('pdftoppm') and shutil.which('pdfinfo'))
    return {'max_upload_bytes': MAX_UPLOAD_BYTES, 'max_pixels': MAX_PIXELS,
            'max_selection': MAX_SELECTION, 'selection_is_one_based': True,
            'formats': [
                {'extensions': sorted(_RASTER), 'mode': 'image', 'available': True,
                 'description': 'Static image; GIF and TIFF import the first frame. Metadata is removed.'},
                {'extensions': ['svg'], 'mode': 'image', 'available': True,
                 'description': 'Static vector image. Scripts, external resources and CSS are rejected.'},
                {'extensions': ['pdf'], 'mode': 'page_images', 'available': pdf,
                 'description': 'Selected pages become images, not editable PDF text.'},
                {'extensions': ['pptx', 'potx'], 'mode': 'editable_subset', 'available': True,
                 'description': 'Selected slides: text, basic rectangles and pictures. Unsupported elements are reported.'},
                {'extensions': ['dreamboard'], 'mode': 'portable_board', 'available': True,
                 'description': 'Dream board with its image assets. Preview before inserting or replacing.'},
                {'extensions': ['json'], 'mode': 'board', 'available': True,
                 'description': 'Use Import board JSON to restore a Dream board.'}],
            'unsupported': 'PPT, PPTM, DOCX, XLSX, PSD and other formats are not converted. Export to PNG, SVG or PDF first.'}


def _name(filename):
    if not isinstance(filename, str) or not filename or len(filename) > 240:
        raise BoardError('Choose a file with a name of at most 240 characters.')
    if any(ord(c) < 32 or ord(c) == 127 for c in filename) or '/' in filename or '\\' in filename:
        raise BoardError('A file name must not contain paths or control characters.')
    return filename


def _selection(value, total):
    values = [1] if value is None else value
    if (not isinstance(values, list) or not 1 <= len(values) <= MAX_SELECTION
            or any(type(n) is not int or not 1 <= n <= total for n in values)
            or len(set(values)) != len(values)):
        raise BoardError(f'Select 1–{MAX_SELECTION} distinct pages or slides between 1 and {total}.')
    return values


def _xml(data):
    from lxml import etree
    if len(data) > 4 * 1024 * 1024:
        raise BoardError('An XML part exceeds the 4 MiB limit.')
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                                 huge_tree=False, remove_comments=True, remove_pis=True)
        tree = etree.fromstring(data, parser)
        if tree.getroottree().docinfo.doctype or any(isinstance(x, etree._Entity) for x in tree.iter()):
            raise BoardError('XML document types and entities are not accepted.')
        return tree
    except BoardError:
        raise
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise BoardError('The XML file is malformed or contains unsupported entities.') from exc


def _svg(data):
    from lxml import etree
    root = _xml(data)
    if root.tag not in ('svg', f'{{{_SVG_NS}}}svg'):
        raise BoardError('The file is not an SVG image.')
    elements = list(root.iter())
    if len(elements) > 4000:
        raise BoardError('SVG images may contain at most 4,000 elements.')
    text_characters = 0
    geometry_characters = 0
    for element in elements:
        text_characters += len(element.text or '') + len(element.tail or '')
        if text_characters > MAX_SVG_TEXT:
            raise BoardError('SVG text exceeds the 10,000 character import limit. Export it as PNG instead.')
        tag = etree.QName(element)
        if tag.namespace not in (None, _SVG_NS) or tag.localname not in _SVG_TAGS:
            raise BoardError('SVG contains unsupported active or complex content. Export it as PNG instead.')
        for key, value in element.attrib.items():
            if key == 'version':
                if element is not root or value not in ('1.0', '1.1', '2.0'):
                    raise BoardError('SVG version must be 1.0, 1.1 or 2.0 on the root element only.')
                continue
            if key in ('d', 'points'):
                geometry_characters += len(value)
                if geometry_characters > MAX_SVG_GEOMETRY:
                    raise BoardError('SVG geometry exceeds 200,000 path and point characters. Export it as PNG instead.')
            if key not in _SVG_ATTRS or len(value) > 100_000:
                raise BoardError('SVG contains unsupported attributes or styles. Export it as PNG instead.')
            # No CSS escapes, external URLs, resource fetching or executable schemes.
            if '\\' in value or any(x in value.lower() for x in ('://', 'data:', 'javascript:', '@import')):
                raise BoardError('SVG external resources are not accepted.')
            if 'url' in value.lower() and not re.fullmatch(r'url\(#[A-Za-z_][A-Za-z0-9_.-]{0,100}\)', value):
                raise BoardError('SVG may refer only to a local gradient or clipping path.')
    view = root.get('viewBox', '').replace(',', ' ').split()
    try:
        if len(view) == 4:
            vx, vy, width, height = map(float, view)
            if not all(math.isfinite(n) for n in (vx, vy, width, height)):
                raise ValueError
        else:
            width = float(root.get('width', '300').removesuffix('px'))
            height = float(root.get('height', '150').removesuffix('px'))
        if not 1 <= width <= 8192 or not 1 <= height <= 8192 or width * height > MAX_PIXELS:
            raise ValueError
    except ValueError as exc:
        raise BoardError('SVG needs a finite viewBox or pixel dimensions within 16 million pixels.') from exc
    # Rebuild strips unused namespace declarations and any source processing instructions.
    root.set('width', str(round(width)))
    root.set('height', str(round(height)))
    output = etree.tostring(root, encoding='utf-8', xml_declaration=False)
    return output, 'image/svg+xml', round(width), round(height), []


def _raster(data, expected=None):
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(data), formats=list(set(_RASTER.values()))) as source:
            if expected and source.format != expected:
                raise BoardError('The file contents do not match its extension.')
            width, height = source.size
            if not 1 <= width <= 8192 or not 1 <= height <= 8192 or width * height > MAX_PIXELS:
                raise BoardError('Images must contain at most 16 million pixels.')
            notices = []
            if getattr(source, 'n_frames', 1) > 1:
                notices.append('Only the first frame was imported; animation or additional image pages were omitted.')
            source.seek(0)
            normalized = ImageOps.exif_transpose(source).convert('RGBA')
            clean = Image.new('RGBA', normalized.size)
            clean.paste(normalized)
            output = io.BytesIO()
            clean.save(output, format='PNG')
            encoded = output.getvalue()
            if len(encoded) > MAX_UPLOAD_BYTES:
                raise BoardError('The normalized image exceeds the 20 MiB asset limit.')
            return encoded, 'image/png', clean.width, clean.height, notices
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        if isinstance(exc, BoardError):
            raise
        raise BoardError('The image is damaged, too large, or uses an unavailable image codec.') from exc


def _asset(data, media_type, width, height):
    return {'id': hashlib.sha256(data).hexdigest(), 'media_type': media_type,
            'width': width, 'height': height, 'size': len(data)}


class BoardFileStore:
    """One private asset namespace per canonical workspace, with atomic deduplication."""
    def __init__(self, workspace, root=None):
        self.workspace = Path(workspace).expanduser().resolve(strict=True)
        if not self.workspace.is_dir():
            raise BoardError('Choose a workspace directory.')
        self.root = Path(root) if root is not None else Path(config.VAR_DIR) / 'design-board-assets'
        self.path = self.root / hashlib.sha256(str(self.workspace).encode()).hexdigest()

    @contextmanager
    def _open(self, create=False):
        with _directory(self.root, create=create) as root:
            info = os.fstat(root)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise BoardError('Asset storage must be a private directory.')
        with _directory(self.path, create=create) as directory:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise BoardError('Asset storage must be a private directory.')
            yield directory

    @staticmethod
    def _read(directory, asset_id, body=True):
        if not isinstance(asset_id, str) or not _ASSET_ID.fullmatch(asset_id):
            raise BoardError('Invalid image asset ID.')
        fd = os.open(asset_id + '.asset', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            _regular_private(stream.fileno())
            if os.fstat(stream.fileno()).st_mode & 0o077:
                raise BoardError('Image assets must be private files.')
            header = stream.readline(1025)
            if not header.endswith(b'\n') or len(header) > 1024:
                raise BoardError('Saved image metadata is damaged.')
            try:
                meta = json.loads(header)
                if (not isinstance(meta, dict) or set(meta) != {'id', 'media_type', 'width', 'height', 'size'}
                        or meta['id'] != asset_id or meta['media_type'] not in ('image/png', 'image/svg+xml')
                        or any(type(meta[k]) is not int or not 1 <= meta[k] <= 8192 for k in ('width', 'height'))
                        or meta['width'] * meta['height'] > MAX_PIXELS
                        or type(meta['size']) is not int or not 1 <= meta['size'] <= MAX_UPLOAD_BYTES
                        or os.fstat(stream.fileno()).st_size != len(header) + meta['size']):
                    raise ValueError
            except (ValueError, TypeError, KeyError) as exc:
                raise BoardError('Saved image metadata is damaged.') from exc
            data = stream.read(MAX_UPLOAD_BYTES + 1) if body else None
            if body and (len(data) != meta['size'] or hashlib.sha256(data).hexdigest() != asset_id):
                raise BoardError('Saved image bytes failed their integrity check.')
            return meta, data

    def list_assets(self):
        try:
            with self._open() as directory:
                return {'assets': self._list(directory)}
        except FileNotFoundError:
            return {'assets': []}

    def _list(self, directory):
        names = sorted(n for n in os.listdir(directory) if n.endswith('.asset'))
        if len(names) > MAX_ASSETS:
            raise BoardError('Asset storage exceeds its file limit.')
        return [self._read(directory, name[:-6], body=False)[0] for name in names]

    def read_asset(self, asset_id):
        try:
            with self._open() as directory:
                meta, data = self._read(directory, asset_id)
                return data, meta['media_type']
        except FileNotFoundError as exc:
            raise BoardError('Image asset was not found in this workspace.') from exc

    def put_many(self, assets):
        """Inputs are sanitized tuples. Failure can leave reusable assets, never a board edit."""
        unique = {}
        for data, mime, width, height in assets:
            meta = _asset(data, mime, width, height)
            unique[meta['id']] = (meta, data)
        with self._open(create=True) as directory:
            lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600, dir_fd=directory)
            try:
                _regular_private(lock)
                _acquire_exclusive(lock)
                existing = {item['id']: item for item in self._list(directory)}
                additions = {key: value for key, value in unique.items() if key not in existing}
                if len(existing) + len(additions) > MAX_ASSETS:
                    raise BoardError('This workspace has reached its 256 image asset limit.')
                if sum(x['size'] for x in existing.values()) + sum(x[0]['size'] for x in additions.values()) > MAX_ASSET_BYTES:
                    raise BoardError('This workspace has reached its 256 MiB image storage limit.')
                for asset_id in unique.keys() & existing.keys():
                    self._read(directory, asset_id)  # Never silently reuse corrupt bytes.
                for asset_id, (meta, data) in additions.items():
                    temporary = '.asset-' + uuid4().hex
                    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
                    try:
                        with os.fdopen(fd, 'wb') as stream:
                            stream.write(json.dumps(meta, separators=(',', ':')).encode() + b'\n')
                            stream.write(data)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, asset_id + '.asset', src_dir_fd=directory, dst_dir_fd=directory)
                        os.fsync(directory)
                    finally:
                        try:
                            os.unlink(temporary, dir_fd=directory)
                        except FileNotFoundError:
                            pass
                return [value[0] for value in unique.values()]
            finally:
                os.close(lock)

    def import_file(self, data, filename, selection=None):
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD_BYTES:
            raise BoardError('Choose a nonempty file of at most 20 MiB.')
        filename = _name(filename)
        extension = filename.rsplit('.', 1)[-1].lower()
        if not _IMPORT_GATE.acquire(blocking=False):
            raise BoardBusy('Two file previews are already running. Try again when one finishes.')
        try:
            return self._import(data, filename, extension, selection)
        finally:
            _IMPORT_GATE.release()

    def _import(self, data, filename, extension, selection):
        if extension == 'dreamboard':
            from .design_board_bundle import import_bundle
            if selection is not None:
                raise BoardError('Portable board imports include all artboards; page selection does not apply.')
            return import_bundle(data, self, filename)
        pending = []
        warnings = []
        reconciliation = {}
        document = {'schema_version': 1, 'title': filename[:200], 'revision': 0, 'artboards': [], 'notes': []}
        if extension in _RASTER or extension == 'svg':
            if selection is not None:
                _selection(selection, 1)
            converted = _svg(data) if extension == 'svg' else _raster(data, _RASTER[extension])
            encoded, mime, width, height, notices = converted
            _append_asset(pending, (encoded, mime, width, height))
            warnings.extend(notices)
            document['artboards'].append(_image_board(filename, pending[-1], 0))
            total, selected, editable = 1, [1], False
        elif extension == 'pdf':
            document['artboards'], pending, warnings, total, selected = _pdf(data, filename, selection)
            editable = False
        elif extension in ('pptx', 'potx'):
            document['artboards'], pending, warnings, total, selected, reconciliation = _pptx(data, filename, selection)
            editable = True
        elif extension == 'json':
            raise BoardError('Use Import board JSON to restore a Dream design document.')
        else:
            raise BoardError('Unsupported file type. Export to PNG, SVG or PDF; PowerPoint slides must use PPTX or POTX without macros.')
        nodes = sum(len(board['children']) for board in document['artboards'])
        if nodes > 400 or len(json.dumps(document).encode()) > 256 * 1024:
            raise BoardError('The selected content exceeds the board limit. Import fewer slides or pages.')
        for board, page in zip(document['artboards'], selected, strict=True):
            board['import_source'] = {'name': filename, 'sha256': hashlib.sha256(data).hexdigest(),
                                      'format': {'jpg': 'jpeg', 'tif': 'tiff'}.get(extension, extension), 'page': page}
        document = validate_document(document)
        # Complete every parser before writing any asset. A failed parse creates no asset files.
        assets = self.put_many(pending) if pending else []
        return {'format': extension, 'editable': editable, 'document': document,
                'assets': assets, 'warnings': list(dict.fromkeys(warnings)),
                'source': {'name': filename, 'sha256': hashlib.sha256(data).hexdigest()},
                'counts': {'total': total, 'selected': selected, 'artboards': len(document['artboards']),
                           'objects': nodes, 'assets': len(assets), **reconciliation}}


def _append_asset(pending, asset):
    digest = hashlib.sha256(asset[0]).digest()
    if any(hashlib.sha256(existing[0]).digest() == digest for existing in pending):
        return
    if (sum(existing[2] * existing[3] for existing in pending) + asset[2] * asset[3] > MAX_IMPORT_PIXELS
            or sum(len(existing[0]) for existing in pending) + len(asset[0]) > MAX_IMPORT_ASSET_BYTES):
        raise BoardError('Selected images exceed the 32 million pixel or 64 MiB import budget. Import fewer pages or slides.')
    pending.append(asset)


def _image_node(name, asset, frame):
    data, mime, width, height = asset
    return {'id': 'image_' + uuid4().hex, 'type': 'image', 'name': name[:120], 'locked': False,
            'style': {}, 'frame': frame,
            'image': {'asset_id': hashlib.sha256(data).hexdigest(), 'alt': name[:500], 'fit': 'contain'}}


def _image_board(name, asset, index):
    width, height = asset[2:]
    scale = min(1, 1600 / max(width, height))
    width, height = max(100, round(width * scale)), max(100, round(height * scale))
    return {'id': 'board_' + uuid4().hex, 'title': name[:200], 'x': index * 1700, 'y': 0,
            'width': width, 'height': height, 'background': '#ffffff', 'layout': 'free',
            'children': [_image_node(name, asset, {'x': 0, 'y': 0, 'width': width, 'height': height})]}


def _limited_process(command, directory):
    # Resource limits are established in a fresh interpreter, never preexec_fn in a server thread.
    wrapper = ('import os,resource,sys;'
               'resource.setrlimit(resource.RLIMIT_CPU,(10,10));'
               'resource.setrlimit(resource.RLIMIT_AS,(536870912,536870912));'
               'resource.setrlimit(resource.RLIMIT_FSIZE,(33554432,33554432));'
               'resource.setrlimit(resource.RLIMIT_NOFILE,(64,64));'
               'os.execv(sys.argv[1],sys.argv[1:])')
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            result = subprocess.run([sys.executable, '-c', wrapper, *command], cwd=directory,
                                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                    timeout=15, check=False, env={'PATH': os.defpath, 'LC_ALL': 'C'})
            stdout.seek(0)
            stderr.seek(0)
            result.stdout = stdout.read(128 * 1024 + 1)
            result.stderr = stderr.read(128 * 1024 + 1)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BoardError('PDF conversion is unavailable or exceeded its 15 second limit.') from exc
    if result.returncode or len(result.stdout) > 128 * 1024 or len(result.stderr) > 128 * 1024:
        raise BoardError('PDF conversion failed. Encrypted, damaged or overly complex PDFs are not accepted.')
    return result.stdout


def _pdf(data, filename, selection):
    info, render = shutil.which('pdfinfo'), shutil.which('pdftoppm')
    if not info or not render:
        raise BoardError('PDF import requires the local Poppler pdfinfo and pdftoppm tools. Export pages to PNG instead.')
    if not data.startswith(b'%PDF-'):
        raise BoardError('The file contents do not match a PDF.')
    with tempfile.TemporaryDirectory(prefix='dream-board-pdf-') as folder:
        path = Path(folder) / 'input.pdf'
        path.write_bytes(data)
        report = _limited_process([info, str(path)], folder).decode('utf-8', errors='replace')
        match = re.search(r'^Pages:\s+(\d+)\s*$', report, re.MULTILINE)
        if not match or re.search(r'^Encrypted:\s+yes', report, re.MULTILINE):
            raise BoardError('Encrypted or malformed PDFs cannot be imported.')
        total = int(match[1])
        if not 1 <= total <= 5000:
            raise BoardError('PDF page count exceeds the 5,000 page limit.')
        selected = _selection(selection, total)
        boards, pending = [], []
        for index, page in enumerate(selected):
            output = Path(folder) / f'page-{page}'
            _limited_process([render, '-f', str(page), '-l', str(page), '-singlefile', '-scale-to', '1600',
                              '-png', str(path), str(output)], folder)
            encoded = output.with_suffix('.png').read_bytes()
            asset = _raster(encoded)[:4]
            _append_asset(pending, asset)
            boards.append(_image_board(f'{filename} · Page {page}', asset, index))
        return boards, pending, ['PDF pages are static images; text, links, forms and layers are not editable.'], total, selected


def _checked_zip(data):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        members = archive.infolist()
        names = [entry.filename for entry in members]
        if len(members) > 2000 or len(names) != len(set(names)):
            raise BoardError('Presentation archive has too many or duplicate parts.')
        if sum(entry.file_size for entry in members) > MAX_ZIP_BYTES:
            raise BoardError('Presentation expands beyond the 64 MiB limit.')
        parts = {}
        for entry in members:
            name = entry.filename
            path = PurePosixPath(name)
            mode = entry.external_attr >> 16
            if (path.is_absolute() or '..' in path.parts or '\\' in name or ':' in name
                    or '\x00' in name or stat.S_ISLNK(mode) or entry.flag_bits & 1
                    or entry.file_size > MAX_UPLOAD_BYTES
                    or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or entry.file_size > max(1, entry.compress_size) * 200):
                raise BoardError('Presentation archive contains unsafe or oversized parts.')
            lower = name.lower()
            if any(marker in lower for marker in ('vbaproject', 'activex', 'embeddings/')):
                raise BoardError('Presentations with macros, active controls or embedded files are not accepted.')
            # Bounded reads prevent a forged central-directory size from causing an
            # unbounded inflate before zipfile checks CRC/declared length.
            decoded = bytearray()
            with archive.open(entry) as stream:
                while chunk := stream.read(65536):
                    decoded.extend(chunk)
                    if len(decoded) > MAX_UPLOAD_BYTES:
                        raise BoardError('Presentation part exceeds the 20 MiB decoded limit.')
            parts[name] = bytes(decoded)
            if lower.endswith(('.xml', '.rels')):
                root = _xml(parts[name])
                for element in root.iter():
                    if element.get('TargetMode', '').lower() == 'external':
                        raise BoardError('Presentation contains external relationships. Remove linked resources and hyperlinks first.')
                    if element.get('ContentType', '').lower().find('macroenabled') >= 0:
                        raise BoardError('Macro-enabled presentations are not accepted.')
        if '[Content_Types].xml' not in names or 'ppt/presentation.xml' not in names:
            raise BoardError('The archive is not a PowerPoint presentation.')
        archive.close()
        return parts
    except BoardError:
        raise
    except (zipfile.BadZipFile, zlib.error, ValueError, RuntimeError, NotImplementedError, OSError) as exc:
        raise BoardError('The PowerPoint archive is damaged or encrypted.') from exc


def _rgb(color):
    try:
        value = color.rgb
        return '#' + str(value) if value is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _pptx(data, filename, selection):
    from pptx import Presentation
    from pptx.exc import InvalidXmlError
    from pptx.oxml.ns import qn
    from pptx.text.text import Font
    from pptx.enum.shapes import MSO_AUTO_SHAPE_TYPE, MSO_SHAPE_TYPE
    from pptx.enum.dml import MSO_FILL_TYPE
    parts = _checked_zip(data)
    # Repack the bounded decoded parts before python-pptx opens them. This removes
    # untrusted compression headers; POTX only needs its main MIME normalized.
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_STORED) as converted:
        for name, payload in parts.items():
            if name == '[Content_Types].xml':
                payload = payload.replace(b'presentationml.template.main+xml', b'presentationml.presentation.main+xml')
            converted.writestr(name, payload)
    data = output.getvalue()
    del parts
    try:
        presentation = Presentation(io.BytesIO(data))
        total = len(presentation.slides)
        selected = _selection(selection, total)
        if not presentation.slide_width or not presentation.slide_height:
            raise BoardError('Slides need positive dimensions.')
        scale = min(1600 / presentation.slide_width, 1600 / presentation.slide_height)
        width = max(100, round(presentation.slide_width * scale))
        height = max(100, round(presentation.slide_height * scale))
        boards, pending = [], []
        warnings = ['Slide import preserves a supported subset. Master artwork, themes, animations, notes and exact typography are not reproduced.']
        count = 0
        image_cache = {}
        for index, slide_no in enumerate(selected):
            slide = presentation.slides[slide_no - 1]
            board = {'id': 'board_' + uuid4().hex, 'title': f'{filename[:170]} · Slide {slide_no}',
                     'x': index * 1700, 'y': 0, 'width': width, 'height': height,
                     'background': '#ffffff', 'layout': 'free', 'children': []}
            try:
                if slide.background.fill.type == MSO_FILL_TYPE.SOLID:
                    board['background'] = _rgb(slide.background.fill.fore_color) or '#ffffff'
            except (AttributeError, ValueError):
                pass
            for shape in slide.shapes:
                count += 1
                if count > 400:
                    raise BoardError('Selected slides contain more than 400 objects. Import fewer slides.')
                if shape.rotation:
                    warnings.append(f'Slide {slide_no}: object rotation was not retained.')
                frame = {'x': round(shape.left * scale, 2), 'y': round(shape.top * scale, 2),
                         'width': max(1, round(shape.width * scale, 2)),
                         'height': max(1, round(shape.height * scale, 2))}
                if (any(abs(frame[k]) > 8192 for k in ('x', 'y'))
                        or any(frame[k] > 8192 for k in ('width', 'height'))):
                    warnings.append(f'Slide {slide_no}: an out-of-bounds object was skipped.')
                    continue
                node = {'id': 'object_' + uuid4().hex, 'type': 'shape', 'name': (shape.name or 'Object')[:120],
                        'locked': False, 'style': {}, 'frame': frame}
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    try:
                        blob = shape.image.blob
                        digest = hashlib.sha256(blob).hexdigest()
                        asset = image_cache.get(digest)
                        if asset is None:
                            asset = _raster(blob)[:4]
                            image_cache[digest] = asset
                    except BoardError:
                        warnings.append(f'Slide {slide_no}: an unsupported picture was skipped; export that picture to PNG.')
                        continue
                    _append_asset(pending, asset)
                    node = _image_node(node['name'], asset, frame)
                    if any((shape.crop_left, shape.crop_right, shape.crop_top, shape.crop_bottom)):
                        warnings.append(f'Slide {slide_no}: picture cropping was not retained.')
                elif shape.has_text_frame or shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE:
                    is_rect = (shape.shape_type != MSO_SHAPE_TYPE.AUTO_SHAPE
                               or shape.auto_shape_type in (MSO_AUTO_SHAPE_TYPE.RECTANGLE, MSO_AUTO_SHAPE_TYPE.ROUNDED_RECTANGLE))
                    if not is_rect:
                        warnings.append(f'Slide {slide_no}: a complex shape was simplified to a rectangle.')
                    text = shape.text.replace('\v', '\n') if shape.has_text_frame else ''
                    if len(text) > 10000 or any(ord(c) < 32 and c not in '\n\t' for c in text):
                        raise BoardError('A slide text object exceeds the supported text limit.')
                    node['text'] = text
                    node['style'] = {'color': '#222222', 'background': 'transparent', 'padding': 0}
                    if shape.shape_type in (MSO_SHAPE_TYPE.TEXT_BOX, MSO_SHAPE_TYPE.PLACEHOLDER):
                        node['type'] = 'text'
                    if shape.fill.type == MSO_FILL_TYPE.SOLID:
                        node['style']['background'] = _rgb(shape.fill.fore_color) or 'transparent'
                    if shape.has_text_frame:
                        # Public paragraph.runs eagerly creates every run wrapper.
                        # Read only the two XML runs needed for style and the mixed-style notice.
                        runs = (run for paragraph in shape.text_frame._txBody.iterchildren(qn('a:p'))
                                for run in paragraph.iterchildren(qn('a:r')))
                        first_run = next(runs, None)
                        second_run = next(runs, None)
                        if first_run is not None:
                            font = Font(first_run.get_or_add_rPr())
                            if font.size:
                                node['style']['fontSize'] = min(160, max(6, round(font.size * scale, 2)))
                            if font.name and re.fullmatch(r'[A-Za-z][A-Za-z0-9 ,_-]{0,119}', font.name):
                                node['style']['fontFamily'] = font.name
                            if font.bold:
                                node['style']['fontWeight'] = 'bold'
                            node['style']['color'] = _rgb(font.color) or '#222222'
                            if second_run is not None:
                                warnings.append(f'Slide {slide_no}: mixed text formatting uses the first run style.')
                else:
                    warnings.append(f'Slide {slide_no}: unsupported object type {shape.shape_type} was skipped.')
                    continue
                board['children'].append(node)
            if not board['children']:
                warnings.append(f'Slide {slide_no}: no supported objects were found.')
            boards.append(board)
        imported = sum(len(board['children']) for board in boards)
        return boards, pending, warnings, total, selected, {'source_objects': count, 'skipped_objects': count - imported}
    except BoardError:
        raise
    except (InvalidXmlError, ValueError, KeyError, TypeError, AttributeError, IndexError, zipfile.BadZipFile) as exc:
        raise BoardError('The PowerPoint document is malformed or uses unsupported presentation structures.') from exc


def file_routes(server, *, store_factory=BoardFileStore):
    """Authenticated routes; binary assets require headers, never URL credentials."""
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route
    from .design_board_routes import _strict_object, _reject_constant
    headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}

    async def endpoint(request):
        if not server._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401, headers=headers)
        origin = request.headers.get('origin')
        if ((origin is not None and origin.rstrip('/') != str(request.base_url).rstrip('/'))
                or request.headers.get('sec-fetch-site', 'same-origin').lower() not in ('same-origin', 'none')):
            return JSONResponse({'error': 'Origin does not match this session.'}, status_code=403, headers=headers)
        try:
            workspace = server._workspace()
            if workspace is None:
                raise BoardError('Choose a workspace first.')
            service = store_factory(workspace)
            if request.method == 'POST':
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
                        return JSONResponse({'error': 'File request exceeds the 20 MiB upload limit.'}, status_code=413, headers=headers)
                    raw.extend(chunk)
                payload = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
                if (not isinstance(payload, dict) or set(payload) - {'workspace', 'filename', 'content_base64', 'selection'}
                        or not isinstance(payload.get('content_base64'), str)):
                    raise BoardError('Expected workspace, filename and content_base64, with optional selection.')
                supplied = payload.get('workspace')
            else:
                supplied = request.query_params.get('workspace')
            if supplied != str(service.workspace):
                raise BoardConflict('The workspace changed. Reopen the design board.')

            def perform():
                if server._workspace() != workspace:
                    raise BoardConflict('The workspace changed. Reopen the design board.')
                if request.method == 'POST':
                    try:
                        data = base64.b64decode(payload['content_base64'], validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise BoardError('File upload is not valid base64.') from exc
                    return service.import_file(data, payload.get('filename'), payload.get('selection'))
                if request.url.path.endswith('/capabilities'):
                    return capabilities()
                if 'asset_id' in request.path_params:
                    return service.read_asset(request.path_params['asset_id'])
                return service.list_assets()
            result = await run_in_threadpool(perform)
            if server._workspace() != workspace:
                raise BoardConflict('The workspace changed while importing. Reopen the design board.')
            if isinstance(result, tuple):
                return Response(result[0], media_type=result[1], headers={**headers,
                                'Content-Security-Policy': "default-src 'none'; sandbox",
                                'Content-Disposition': 'inline', 'Cross-Origin-Resource-Policy': 'same-origin'})
            return JSONResponse(result, headers=headers)
        except BoardBusy as exc:
            return JSONResponse({'error': str(exc)}, status_code=503, headers={**headers, 'Retry-After': '1'})
        except BoardConflict as exc:
            return JSONResponse({'error': str(exc)}, status_code=409, headers=headers)
        except (BoardError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400, headers=headers)
        except OSError:
            return JSONResponse({'error': 'Private asset storage is unavailable. No board edit was made.'}, status_code=400, headers=headers)
    return [Route('/api/design-board/files/preview', endpoint, methods=['POST']),
            Route('/api/design-board/files/capabilities', endpoint, methods=['GET']),
            Route('/api/design-board/assets', endpoint, methods=['GET']),
            Route('/api/design-board/assets/{asset_id}', endpoint, methods=['GET'])]
