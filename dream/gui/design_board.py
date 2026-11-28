"""Private, revisioned design documents. No rendering, executable imports or model calls.

Every mutation reads under the same cross-process lock and atomically replaces
one bounded JSON envelope. A document revision is a compare-and-swap token;
undo/redo restore content, never an old token. Patch operations are the model's
restricted edit surface; a full save is the owner's direct editing surface.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
from contextlib import contextmanager
from time import monotonic as _lock_monotonic, sleep as _lock_sleep
from urllib.parse import urlsplit
from uuid import uuid4

from .. import config

MAX_DOCUMENT_BYTES = 256 * 1024
MAX_HISTORY = 20
MAX_STATE_BYTES = (MAX_HISTORY + 12) * MAX_DOCUMENT_BYTES + 1024 * 1024 + 16 * 1024
MAX_NODES = 400
MAX_MARKS = 200
LOCK_WAIT_SECONDS = 2.0
_ID = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}\Z')
_COLOR = re.compile(r'#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\Z')
_FONT = re.compile(r'[A-Za-z][A-Za-z0-9 ,_-]{0,119}\Z')
_CONTROL_FIELDS = {'kind', 'label', 'value', 'placeholder', 'options', 'disabled', 'href', 'input_type', 'help', 'action'}


class BoardError(ValueError):
    """A rejected document, operation or private storage envelope."""


class BoardConflict(BoardError):
    """The board/workspace has changed since this edit began."""


class BoardBusy(BoardError):
    """Private storage is occupied; retrying later does not lose the owner's draft."""


def _acquire_exclusive(fd):
    """Bound lock waiting; the caller validates and closes its private descriptor.

    Check both sides of the nonblocking syscall so a delayed scheduling return
    cannot start a mutation after the deadline. This helper is not reentrant.
    """
    deadline = _lock_monotonic() + LOCK_WAIT_SECONDS
    while _lock_monotonic() < deadline:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, InterruptedError):
            remaining = deadline - _lock_monotonic()
            if remaining > 0:
                _lock_sleep(min(0.025, remaining))
        else:
            if _lock_monotonic() < deadline:
                return
            fcntl.flock(fd, fcntl.LOCK_UN)
            break
    raise BoardBusy('Design storage is busy. No changes were made by this request; retry shortly.')


def _keys(value, required, optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        raise BoardError('Missing or unknown design fields.')


def _text(value, maximum, label='Text', empty=True):
    if (not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip())
            or any(ord(c) < 32 and c not in '\n\t' for c in value)):
        raise BoardError(f'{label} must be plain text, at most {maximum} characters.')
    return value


def _number(value, low, high, label='Number', integer=False):
    if (type(value) not in (int, float) or not low <= value <= high
            or not math.isfinite(value) or (integer and type(value) is not int)):
        raise BoardError(f'{label} must be {"an integer" if integer else "a finite number"} from {low} to {high}.')
    return value


def _color(value):
    if not isinstance(value, str) or (value != 'transparent' and not _COLOR.fullmatch(value)):
        raise BoardError('Use a hex color or transparent.')


def _json_bytes(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise BoardError('Design must contain finite, bounded JSON data.') from exc


def _style(style):
    limits = {'fontSize': (6, 160), 'padding': (0, 200), 'gap': (0, 200),
              'borderRadius': (0, 200), 'borderWidth': (0, 20), 'opacity': (0, 1), 'width': (0, 8192), 'height': (0, 8192)}
    colors = {'color', 'background', 'borderColor'}
    _keys(style, (), set(limits) | colors | {'fontFamily', 'fontWeight', 'layout', 'align'})
    for key, value in style.items():
        if key in colors:
            _color(value)
        elif key in limits:
            if key in {'width', 'height'} and value == 'auto':
                continue
            _number(value, *limits[key], label=key)
        elif key == 'fontFamily':
            if not isinstance(value, str) or not _FONT.fullmatch(value):
                raise BoardError('Use plain font family names.')
        elif key == 'fontWeight':
            if value not in ('normal', 'bold'):
                _number(value, 100, 900, label=key, integer=True)
                if value % 100:
                    raise BoardError('Font weight must be a multiple of 100.')
        elif key == 'layout' and value not in ('row', 'column'):
            raise BoardError('Layout must be row or column.')
        elif key == 'align' and value not in ('start', 'center', 'end', 'stretch', 'flex-start', 'flex-end'):
            raise BoardError('Unknown alignment.')


def _control_href(value):
    """Bounded link destinations, never fetched or executed by the board store."""
    _text(value, 2048, 'Link', empty=False)
    if ('\\' in value or value != value.strip()
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise BoardError('Links cannot contain whitespace padding, controls or backslashes.')
    if value.startswith('#') or (value.startswith('/') and not value.startswith('//')):
        return
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme.lower() in ('http', 'https') and parsed.hostname
                 and parsed.username is None and parsed.password is None
                 and not any(c.isspace() for c in parsed.netloc))
        # Accessing port also validates malformed and out-of-range port values.
        parsed.port
    except ValueError as exc:
        raise BoardError('Invalid link destination.') from exc
    if not valid:
        raise BoardError('Use a fragment, root-relative path or HTTP(S) link without credentials.')


def _control(control):
    """Validate saved defaults without adding absent fields to older documents."""
    _keys(control, {'kind', 'label'}, _CONTROL_FIELDS - {'kind', 'label'})
    kind = control['kind']
    if kind not in ('select', 'input', 'textarea', 'checkbox', 'radio', 'toggle', 'button', 'link'):
        raise BoardError('Unknown control kind.')
    _text(control['label'], 200, 'Control label')
    if 'help' in control:
        _text(control['help'], 500, 'Control help')
    if 'disabled' in control and type(control['disabled']) is not bool:
        raise BoardError('Control disabled must be true or false.')
    if 'placeholder' in control:
        if kind not in ('input', 'textarea', 'select'):
            raise BoardError('Only inputs, textareas and selects have placeholders.')
        _text(control['placeholder'], 200, 'Placeholder')
    option_values = set()
    if kind in ('select', 'radio'):
        options = control.get('options')
        if not isinstance(options, list) or not 1 <= len(options) <= 50:
            raise BoardError('Select and radio controls need 1–50 options.')
        for option in options:
            _keys(option, {'label', 'value'})
            _text(option['label'], 200, 'Option label')
            value = _text(option['value'], 120, 'Option value', empty=False)
            if value in option_values:
                raise BoardError('Control option values must be unique.')
            option_values.add(value)
    elif 'options' in control:
        raise BoardError('Only select and radio controls have options.')
    if 'value' in control:
        value = control['value']
        if kind in ('checkbox', 'toggle'):
            if type(value) is not bool:
                raise BoardError('Checkbox and toggle values must be true or false.')
        elif kind in ('select', 'radio'):
            _text(value, 120, 'Selected value')
            if value != '' and value not in option_values:
                raise BoardError('The selected value must match an option or be empty.')
        else:
            _text(value, 2000, 'Control value')
    if 'href' in control:
        if kind != 'link':
            raise BoardError('Only link controls have destinations.')
        _control_href(control['href'])
    if 'action' in control:
        from .design_board_studio import validate_action
        validate_action(control['action'])
    if 'input_type' in control:
        if kind != 'input' or control['input_type'] not in ('text', 'email', 'number', 'password', 'search', 'tel', 'url'):
            raise BoardError('Unknown input type or non-input control.')


def validate_document(document):
    """Validate a complete document and return an independent plain-JSON copy."""
    from .design_board_studio import validate_document_references, validate_node_extensions

    encoded = _json_bytes(document)
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise BoardError('Design exceeds 256 KiB.')
    _keys(document, {'schema_version', 'title', 'revision', 'artboards', 'notes'})
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        raise BoardError('Unsupported design schema version.')
    _number(document['revision'], 0, 2**53 - 1, 'Revision', integer=True)
    _text(document['title'], 200, 'Title', empty=False)
    if not isinstance(document['artboards'], list) or len(document['artboards']) > 16:
        raise BoardError('A board may contain at most 16 artboards.')
    if not isinstance(document['notes'], list) or len(document['notes']) > 100:
        raise BoardError('A board may contain at most 100 notes.')
    identifiers = set()
    node_artboards = {}
    artboard_ids = set()
    mark_count = 0

    def identifier(value):
        if not isinstance(value, str) or not _ID.fullmatch(value) or value in identifiers:
            raise BoardError('Each object needs a unique, safe ID of at most 64 characters.')
        identifiers.add(value)

    def nodes(children, artboard_id, depth=1):
        if not isinstance(children, list) or depth > 10:
            raise BoardError('Design nesting is limited to 10 levels.')
        for node in children:
            _keys(node, {'id', 'type', 'name', 'locked', 'style'}, {'text', 'children', 'control', 'image', 'frame', 'responsive', 'component', 'source_binding'})
            identifier(node['id'])
            node_artboards[node['id']] = artboard_id
            if len(node_artboards) > MAX_NODES:
                raise BoardError('A board may contain at most 400 objects.')
            _text(node['name'], 120, 'Object name', empty=False)
            if type(node['locked']) is not bool:
                raise BoardError('Locked must be true or false.')
            _style(node['style'])
            kind = node['type']
            if kind != 'control' and 'control' in node:
                raise BoardError('Only control objects can have control configuration.')
            if kind == 'text':
                if 'children' in node or 'text' not in node:
                    raise BoardError('Text objects require text and cannot contain children.')
                _text(node['text'], 10000)
            elif kind == 'group':
                if 'text' in node or 'children' not in node:
                    raise BoardError('Groups require children and cannot contain text.')
                nodes(node['children'], artboard_id, depth + 1)
            elif kind == 'shape':
                if 'children' in node:
                    raise BoardError('Shapes cannot contain children.')
                if 'text' in node:
                    _text(node['text'], 10000)
            elif kind == 'image':
                if 'image' not in node or any(key in node for key in ('text', 'children', 'control')):
                    raise BoardError('Image objects require image configuration and cannot have text or children.')
            elif kind == 'control':
                if 'control' not in node or 'text' in node or 'children' in node:
                    raise BoardError('Controls require configuration and cannot contain text or children.')
                _control(node['control'])
            else:
                raise BoardError('Unknown design object type.')
            validate_node_extensions(node)

    for artboard in document['artboards']:
        _keys(artboard, {'id', 'title', 'x', 'y', 'width', 'height', 'background', 'children'}, {'reference', 'markup', 'layout', 'import_source'})
        identifier(artboard['id'])
        artboard_ids.add(artboard['id'])
        _text(artboard['title'], 200, 'Artboard title', empty=False)
        for axis in ('x', 'y'):
            _number(artboard[axis], -100000, 100000, axis)
        for dimension in ('width', 'height'):
            _number(artboard[dimension], 100, 4096, dimension)
        _color(artboard['background'])
        if artboard.get('layout', 'flow') not in ('flow', 'free'):
            raise BoardError('Artboard layout must be flow or free.')
        if 'import_source' in artboard:
            from .design_board_studio import validate_import_source
            validate_import_source(artboard['import_source'])
        if 'reference' in artboard:
            ref = artboard['reference']
            _keys(ref, {'key', 'title', 'kind'}, {'path', 'session', 'id', 'version'})
            _text(ref['key'], 512, 'Reference key', empty=False)
            _text(ref['title'], 200, 'Reference title', empty=False)
            if ref['kind'] not in ('html', 'svg', 'report', 'image', 'video', 'audio', 'document'):
                raise BoardError('Unknown reference kind.')
            for key in ('session', 'id', 'version'):
                if key in ref:
                    _text(ref[key], 200, f'Reference {key}')
            if 'path' in ref:
                path = _text(ref['path'], 1024, 'Reference path', empty=False)
                if PurePosixPath(path).is_absolute() or '\\' in path or ':' in path or '..' in path.split('/'):
                    raise BoardError('Reference paths must stay relative to the workspace.')
            if artboard['children']:
                raise BoardError('Referenced artifacts are read-only.')
        nodes(artboard['children'], artboard['id'])
        if 'markup' in artboard:
            marks = artboard['markup']
            if not isinstance(marks, list):
                raise BoardError('Artboard markup must be a list.')
            mark_count += len(marks)
            if mark_count > MAX_MARKS:
                raise BoardError('A board may contain at most 200 marks.')
            for mark in marks:
                _keys(mark, {'id', 'type', 'points', 'color', 'width'}, {'node_id', 'locked'})
                identifier(mark['id'])
                if mark['type'] not in ('pen', 'arrow', 'rectangle', 'highlight'):
                    raise BoardError('Unknown markup type.')
                points = mark['points']
                limit = 512 if mark['type'] == 'pen' else 2
                if not isinstance(points, list) or not 2 <= len(points) <= limit:
                    raise BoardError('Pen marks need 2–512 points; other marks need exactly two.')
                for point in points:
                    if not isinstance(point, list) or len(point) != 2:
                        raise BoardError('Each markup point needs x and y coordinates.')
                    for coordinate in point:
                        _number(coordinate, -8192, 8192, 'Markup coordinate')
                _color(mark['color'])
                _number(mark['width'], 1, 24, 'Markup width')
                if 'locked' in mark and type(mark['locked']) is not bool:
                    raise BoardError('Markup locked must be true or false.')
                if 'node_id' in mark and (not isinstance(mark['node_id'], str)
                                         or node_artboards.get(mark['node_id']) != artboard['id']):
                    raise BoardError('Markup object does not belong to its artboard.')
    for note in document['notes']:
        _keys(note, {'id', 'artboard_id', 'text'}, {'node_id', 'x', 'y'})
        identifier(note['id'])
        if not isinstance(note['artboard_id'], str) or note['artboard_id'] not in artboard_ids:
            raise BoardError('Note artboard does not exist.')
        if 'node_id' in note and (not isinstance(note['node_id'], str)
                                  or node_artboards.get(note['node_id']) != note['artboard_id']):
            raise BoardError('Note object does not belong to its artboard.')
        _text(note['text'], 2000, 'Note')
        if ('x' in note) != ('y' in note):
            raise BoardError('Pinned notes need both x and y coordinates.')
        if 'x' in note:
            _number(note['x'], -8192, 8192, 'Note x')
            _number(note['y'], -8192, 8192, 'Note y')
    validate_document_references(document)
    return json.loads(encoded)


def _node(identifier, text, size=16, color='#eeeeF4', **style):
    return {'id': identifier, 'type': 'text', 'name': text[:80] or 'Text', 'text': text,
            'locked': False, 'style': {'fontFamily': 'Inter, system-ui, sans-serif', 'fontSize': size,
                                        'color': color, **style}}


def _group(identifier, name, children, **style):
    return {'id': identifier, 'type': 'group', 'name': name, 'locked': False,
            'style': {'layout': 'column', 'gap': 12, **style}, 'children': children}


def template_document(template):
    """Editable starting points. Status and activity are illustrative design text."""
    if template not in ('lucid', 'blank'):
        raise BoardError('Choose lucid or blank as the template.')
    document = {'schema_version': 1, 'title': 'Lucid agent cards' if template == 'lucid' else 'Untitled board',
                'revision': 0, 'artboards': [], 'notes': []}
    if template == 'blank':
        document['artboards'] = [{'id': 'artboard-1', 'title': 'Untitled artboard', 'x': 0, 'y': 0,
                                  'width': 420, 'height': 560, 'background': '#111118', 'children': []}]
    else:
        for index, (name, role, status, color, task) in enumerate([
            ('Builder', 'Implementation', 'Working', '#91e6bc', 'Build the settings interface'),
            ('Reviewer', 'Independent review', 'Ready', '#c1a5ff', 'Review the implementation'),
            ('Researcher', 'Evidence & discovery', 'Waiting', '#f2c978', 'Verify the interface contract'),
        ]):
            prefix = f'agent-{index + 1}'
            children = [
                _group(f'{prefix}-header', 'Agent identity', [
                    _node(f'{prefix}-eyebrow', role.upper(), 11, '#a2a0b4', fontWeight=600),
                    _node(f'{prefix}-title', name, 30, fontWeight=700),
                    _node(f'{prefix}-status', f'●  {status}', 13, color),
                ], gap=10),
                _group(f'{prefix}-task', 'Current task', [
                    _node(f'{prefix}-task-label', 'CURRENT TASK', 11, '#a2a0b4', fontWeight=600),
                    _node(f'{prefix}-task-text', task, 18, fontWeight=600),
                    _node(f'{prefix}-detail', 'A focused role. A clear handoff. Every change reviewable.', 14, '#b4b1c6'),
                ], padding=18, gap=12, background='#1b1b26', borderRadius=12),
                _group(f'{prefix}-metrics', 'Metrics', [
                    _group(f'{prefix}-progress', 'Progress', [
                        _node(f'{prefix}-progress-label', 'PROGRESS', 10, '#a2a0b4'),
                        _node(f'{prefix}-progress-value', '4 / 6', 22, fontWeight=600),
                    ], gap=8),
                    _group(f'{prefix}-elapsed', 'Elapsed', [
                        _node(f'{prefix}-elapsed-label', 'ELAPSED', 10, '#a2a0b4'),
                        _node(f'{prefix}-elapsed-value', '02:48', 22, fontWeight=600),
                    ], gap=8),
                ], layout='row', gap=44),
                _group(f'{prefix}-activity', 'Latest activity', [
                    _node(f'{prefix}-activity-label', 'LATEST ACTIVITY', 11, '#a2a0b4', fontWeight=600),
                    _node(f'{prefix}-activity-text', 'Updated the component layout\nChecking behavior and accessibility', 13, '#b4b1c6'),
                ], gap=10),
                _group(f'{prefix}-actions', 'Actions', [
                    _node(f'{prefix}-open', 'Open agent ↗', 13, '#f194c1', fontWeight=600,
                          background='#302130', padding=12, borderRadius=8),
                    _node(f'{prefix}-message', 'Send a message', 13, '#b4b1c6', padding=12),
                ], layout='row', gap=12),
            ]
            document['artboards'].append({'id': prefix, 'title': f'{name} · Agent card', 'x': index * 480,
                'y': 0, 'width': 420, 'height': 640, 'background': '#111118', 'children': children})
    return validate_document(document)


@contextmanager
def _directory(path, create=False):
    """Walk directory descriptors without following any symlink components."""
    path = Path(os.path.abspath(path))
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = following
        yield fd
    finally:
        os.close(fd)


def _regular_private(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise BoardError('Design state must be a private regular file.')


class DesignBoardStore:
    def __init__(self, workspace, root=None):
        if not isinstance(workspace, (str, Path)) or not str(workspace).strip():
            raise BoardError('Choose a workspace first.')
        self.workspace = Path(workspace).expanduser().resolve(strict=True)
        if not self.workspace.is_dir():
            raise BoardError('Choose a workspace directory.')
        self.root = Path(root) if root is not None else Path(config.VAR_DIR) / 'design-boards'
        digest = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        self.path = self.root / f'{digest}.json'
        self._lock_name = f'{digest}.lock'

    def _empty(self):
        return {'workspace': str(self.workspace), 'board': None, 'undo': [], 'redo': []}

    @staticmethod
    def _public(state):
        from .design_board_exchange import change_summary, library_summary
        from .design_board_studio import version_summary

        review = None
        if state.get('model_review'):
            review = {'revision': state['board']['revision'], 'can_revert': True,
                      'changes': change_summary(state['undo'][-1], state['board'])}
        return {'workspace': state['workspace'], 'board': copy.deepcopy(state['board']),
                'can_undo': bool(state['undo']), 'can_redo': bool(state['redo']),
                'library': library_summary(state.get('library', [])), 'model_review': review,
                'versions': version_summary(state.get('versions', []))}

    def _read(self, directory):
        try:
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return self._empty()
        with os.fdopen(fd, 'rb') as stream:
            _regular_private(stream.fileno())
            data = stream.read(MAX_STATE_BYTES + 1)
        if len(data) > MAX_STATE_BYTES:
            raise BoardError('Saved design history exceeds the storage limit.')
        try:
            state = json.loads(data)
            _keys(state, {'workspace', 'board', 'undo', 'redo'}, {'library', 'model_review', 'versions'})
            if state['workspace'] != str(self.workspace) or state['board'] is None:
                raise BoardError('Saved design has an invalid workspace or document.')
            state['board'] = validate_document(state['board'])
            total = 0
            for stack in ('undo', 'redo'):
                if not isinstance(state[stack], list):
                    raise BoardError('Invalid design history.')
                total += len(state[stack])
                if total > MAX_HISTORY:
                    raise BoardError('Design history exceeds its entry limit.')
                state[stack] = [validate_document(doc) for doc in state[stack]]
            from .design_board_exchange import validate_library

            if 'library' in state:
                state['library'] = validate_library(state['library'])
            if 'versions' in state:
                from .design_board_studio import validate_versions
                state['versions'] = validate_versions(state['versions'])
            if state.get('model_review') is not None:
                review = state['model_review']
                _keys(review, {'revision', 'before_revision'})
                for value in review.values():
                    _number(value, 0, 2**53 - 1, 'Review revision', integer=True)
                if (review['revision'] != state['board']['revision'] or not state['undo']
                        or review['before_revision'] != state['undo'][-1]['revision']
                        or review['revision'] != review['before_revision'] + 1):
                    raise BoardError('Saved model review no longer matches its history.')
            return state
        except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
            raise BoardError('Saved design is invalid; it was not changed.') from exc

    def state(self):
        try:
            with _directory(self.root) as directory:
                return self._public(self._read(directory))
        except FileNotFoundError:
            return self._public(self._empty())

    def _write(self, directory, state):
        data = _json_bytes(state)
        if len(data) > MAX_STATE_BYTES:
            raise BoardError('Design history exceeds the storage limit.')
        temporary = f'.{self.path.name}.{uuid4().hex}.tmp'
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    def _change(self, expected_revision, operation):
        _number(expected_revision, 0, 2**53 - 2, 'Expected revision', integer=True)
        with _directory(self.root, create=True) as directory:
            lock = os.open(self._lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600, dir_fd=directory)
            try:
                _regular_private(lock)
                _acquire_exclusive(lock)
                state = self._read(directory)
                revision = state['board']['revision'] if state['board'] else 0
                if revision != expected_revision:
                    raise BoardConflict('The design changed. Reload it before applying this edit.')
                original = copy.deepcopy(state)
                operation(state)
                if state != original:
                    state['board']['revision'] = revision + 1
                    state['board'] = validate_document(state['board'])
                    self._write(directory, state)
                return self._public(state)
            finally:
                os.close(lock)

    def create(self, template, expected_revision):
        document = template_document(template)
        def apply(state):
            if state['board'] is not None:
                raise BoardConflict('A design already exists in this workspace.')
            state['board'] = document
        return self._change(expected_revision, apply)

    @staticmethod
    def _replace(state, document):
        if state['board'] is None:
            raise BoardError('Create a design first.')
        if document == state['board']:
            return
        state.pop('model_review', None)
        state['undo'] = (state['undo'] + [state['board']])[-MAX_HISTORY:]
        state['redo'] = []
        state['board'] = document

    def save(self, document, expected_revision, label=None):
        document = validate_document(document)
        if label is not None:
            _text(label, 120, 'Save label')
        if document['revision'] != expected_revision:
            raise BoardConflict('The document revision does not match this edit.')
        return self._change(expected_revision, lambda state: self._replace(state, document))

    def _travel(self, expected_revision, source, destination):
        def apply(state):
            if not state[source]:
                return
            state.pop('model_review', None)
            state[destination].append(state['board'])
            state['board'] = state[source].pop()
        return self._change(expected_revision, apply)

    def undo(self, expected_revision):
        return self._travel(expected_revision, 'undo', 'redo')

    def redo(self, expected_revision):
        return self._travel(expected_revision, 'redo', 'undo')

    def patch(self, operations, expected_revision):
        if not isinstance(operations, list) or len(operations) > 100 or len(_json_bytes(operations)) > MAX_DOCUMENT_BYTES:
            raise BoardError('Provide at most 100 bounded design operations.')
        def apply(state):
            if state['board'] is None:
                raise BoardError('Create a design first.')
            document = copy.deepcopy(state['board'])
            for operation in operations:
                _apply_patch(document, operation)
            document = validate_document(document)
            if document != state['board']:
                self._replace(state, document)
                state['model_review'] = {'revision': expected_revision + 1,
                                         'before_revision': expected_revision}
        return self._change(expected_revision, apply)

    def _checked_state(self, expected_revision):
        _number(expected_revision, 0, 2**53 - 2, 'Expected revision', integer=True)
        # Atomic file replacement makes a single read coherent without a write lock.
        try:
            with _directory(self.root) as directory:
                state = self._read(directory)
        except FileNotFoundError:
            state = self._empty()
        revision = state['board']['revision'] if state['board'] else 0
        if revision != expected_revision:
            raise BoardConflict('The design changed. Reload it before applying this edit.')
        return state

    def import_preview(self, document, expected_revision):
        from .design_board_exchange import counts, parse_import

        imported, drafts = parse_import(document)
        result = self._public(self._checked_state(expected_revision))
        result['import_preview'] = {**counts(imported), 'title': imported['title'],
                                    'draft_count': len(drafts)}
        return result

    def import_document(self, document, expected_revision):
        from .design_board_exchange import parse_import

        imported, drafts = parse_import(document)
        imported['revision'] = expected_revision
        def apply(state):
            state.pop('model_review', None)
            if state['board'] is None:
                state['board'] = imported
            else:
                self._replace(state, imported)
        result = self._change(expected_revision, apply)
        result['unapplied_option_drafts'] = drafts
        return result

    def review(self, expected_revision):
        state = self._checked_state(expected_revision)
        result = self._public(state)
        result['review'] = None
        if result['model_review']:
            result['review'] = {**result['model_review'], 'before': copy.deepcopy(state['undo'][-1]),
                                'after': copy.deepcopy(state['board'])}
        return result

    def review_keep(self, expected_revision):
        def apply(state):
            state.pop('model_review', None)
        return self._change(expected_revision, apply)

    def review_revert(self, expected_revision):
        def apply(state):
            if not state.get('model_review'):
                raise BoardConflict('This model change is no longer current; later edits are preserved.')
            document = copy.deepcopy(state['undo'][-1])
            document['revision'] = expected_revision
            self._replace(state, document)
        return self._change(expected_revision, apply)

    def version_save(self, name, expected_revision):
        from datetime import datetime, timezone
        from .design_board_studio import validate_versions

        _text(name, 120, 'Version name', empty=False)
        def apply(state):
            if state['board'] is None:
                raise BoardError('Create or import a design first.')
            entry = {'id': 'version-' + uuid4().hex, 'name': name,
                     'revision': state['board']['revision'],
                     'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                     'document': copy.deepcopy(state['board'])}
            state['versions'] = validate_versions([*state.get('versions', []), entry])
            state.pop('model_review', None)
        return self._change(expected_revision, apply)

    @staticmethod
    def _version(state, version_id):
        if not isinstance(version_id, str):
            raise BoardError('Choose a named version.')
        entry = next((item for item in state.get('versions', []) if item['id'] == version_id), None)
        if entry is None:
            raise BoardError('This named version no longer exists.')
        return entry

    def version_compare(self, version_id, expected_revision):
        from .design_board_exchange import change_summary

        state = self._checked_state(expected_revision)
        version = self._version(state, version_id)
        result = self._public(state)
        result['version_review'] = {'before': copy.deepcopy(version['document']),
                                    'after': copy.deepcopy(state['board']),
                                    'changes': change_summary(version['document'], state['board']),
                                    'version_id': version_id, 'name': version['name']}
        return result

    def version_restore(self, version_id, expected_revision):
        def apply(state):
            document = copy.deepcopy(self._version(state, version_id)['document'])
            document['revision'] = expected_revision
            self._replace(state, document)
        return self._change(expected_revision, apply)

    def version_delete(self, version_id, expected_revision):
        def apply(state):
            self._version(state, version_id)
            state['versions'] = [item for item in state['versions'] if item['id'] != version_id]
            state.pop('model_review', None)
        return self._change(expected_revision, apply)

    def design_check(self, expected_revision, breakpoint='base'):
        from .design_board_studio import design_checks

        state = self._checked_state(expected_revision)
        result = self._public(state)
        result['checks'] = design_checks(state['board'], breakpoint) if state['board'] else []
        return result

    def append_document(self, document, expected_revision):
        from .design_board_exchange import fresh_copy, insert_snapshot

        imported = fresh_copy(validate_document(document))
        inserted = []
        def apply(state):
            if state['board'] is None:
                imported['revision'] = expected_revision
                state['board'] = copy.deepcopy(imported)
                inserted.extend(item['id'] for item in imported['artboards'])
            else:
                result, identifiers = insert_snapshot(state['board'], {'document': imported, 'selection_type': 'board'})
                self._replace(state, result)
                inserted.extend(identifiers)
        result = self._change(expected_revision, apply)
        result['inserted_ids'] = inserted
        return result

    @staticmethod
    def _entry(state, template_id):
        if not isinstance(template_id, str):
            raise BoardError('Choose a saved template, style or component.')
        entry = next((item for item in state.get('library', []) if item['id'] == template_id), None)
        if entry is None:
            raise BoardError('This library item no longer exists. Detached copies remain usable.')
        return entry

    @staticmethod
    def _save_entry(state, entry, template_id=None):
        from .design_board_exchange import validate_library

        if state['board'] is None:
            raise BoardError('Create or import a design first.')
        library = copy.deepcopy(state.get('library', []))
        if template_id is not None:
            existing = DesignBoardStore._entry(state, template_id)
            if existing['kind'] != entry['kind']:
                raise BoardError('A library item cannot overwrite a different kind of item.')
            entry['id'] = template_id
            library[library.index(existing)] = entry
        else:
            entry['id'] = 'template-' + uuid4().hex
            library.append(entry)
        validated = validate_library(library)
        if validated != state.get('library', []):
            state['library'] = validated
            state.pop('model_review', None)

    def component_save(self, name, target_id, expected_revision, component_id=None, state_name='default'):
        from .design_board_studio import MAX_COMPONENT_HISTORY, _safe_id, component_snapshot, normalize_component_root

        _text(name, 120, 'Component name', empty=False)
        _safe_id(state_name, 'State name')
        def apply(state):
            if state['board'] is None:
                raise BoardError('Create or import a design first.')
            document = component_snapshot(state['board'], target_id)
            entry = {'name': name, 'kind': 'component', 'version': 1,
                     'states': {state_name: document}, 'history': []}
            if component_id is not None:
                old = self._entry(state, component_id)
                if old['kind'] != 'component':
                    raise BoardError('Choose a component definition to update.')
                canonical_root = next(iter(old['states'].values()))['artboards'][0]['children'][0]['id']
                document = normalize_component_root(document, canonical_root)
                if old['name'] == name and old['states'].get(state_name) == document:
                    return
                entry['version'] = old['version'] + 1
                entry['states'] = {**old['states'], state_name: document}
                entry['history'] = [*old['history'], {'version': old['version'],
                                                    'states': old['states']}][-MAX_COMPONENT_HISTORY:]
            self._save_entry(state, entry, component_id)
        return self._change(expected_revision, apply)

    def component_insert(self, component_id, parent_id, expected_revision, state_name='default'):
        from .design_board_studio import component_insert

        inserted = []
        def apply(state):
            entry = self._entry(state, component_id)
            if entry['kind'] != 'component':
                raise BoardError('Choose a component definition.')
            document, identifier = component_insert(state['board'], entry, parent_id, state_name)
            self._replace(state, document)
            inserted.append(identifier)
        result = self._change(expected_revision, apply)
        result['inserted_ids'] = inserted
        return result

    def component_sync(self, target_ids, expected_revision, state_name=None):
        from .design_board_exchange import selected_roots
        from .design_board_studio import component_sync

        def apply(state):
            if state['board'] is None:
                raise BoardError('Create or import a design first.')
            document = copy.deepcopy(state['board'])
            roots = selected_roots(document, target_ids)
            for node in roots:
                if 'component' not in node:
                    raise BoardError('Select linked component instances to sync.')
                entry = self._entry(state, node['component']['id'])
                if entry['kind'] != 'component':
                    raise BoardError('The linked component definition is unavailable.')
                document = component_sync(document, entry, node['id'], state_name)
            self._replace(state, document)
        return self._change(expected_revision, apply)

    def component_detach(self, target_ids, expected_revision):
        from .design_board_exchange import selected_roots

        def apply(state):
            if state['board'] is None:
                raise BoardError('Create or import a design first.')
            document = copy.deepcopy(state['board'])
            objects = _objects(document)
            roots = selected_roots(document, target_ids)
            for node in roots:
                if 'component' not in node:
                    raise BoardError('Select linked component instances to detach.')
                if objects[node['id']][2] or _subtree_locked(node):
                    raise BoardError('Unlock this instance and its contents before detaching.')
                node.pop('component')
            self._replace(state, document)
        return self._change(expected_revision, apply)

    def template_save(self, name, expected_revision, target_ids=None, template_id=None):
        from .design_board_exchange import snapshot

        _text(name, 120, 'Template name', empty=False)
        def apply(state):
            if state['board'] is None:
                raise BoardError('Create or import a design first.')
            document, selection_type = snapshot(state['board'], target_ids)
            self._save_entry(state, {'name': name, 'kind': 'board', 'selection_type': selection_type,
                                     'document': document}, template_id)
        return self._change(expected_revision, apply)

    def template_insert(self, template_id, expected_revision, parent_id=None):
        from .design_board_exchange import insert_snapshot

        inserted = []
        def apply(state):
            entry = self._entry(state, template_id)
            if entry['kind'] != 'board':
                raise BoardError('Choose a saved template; styles and linked components use their own actions.')
            document, identifiers = insert_snapshot(state['board'], entry, parent_id)
            self._replace(state, document)
            inserted.extend(identifiers)
        result = self._change(expected_revision, apply)
        result['inserted_ids'] = inserted
        return result

    def template_delete(self, template_id, expected_revision):
        def apply(state):
            self._entry(state, template_id)
            state['library'] = [item for item in state['library'] if item['id'] != template_id]
            state.pop('model_review', None)
        return self._change(expected_revision, apply)

    def style_save(self, name, style, expected_revision, template_id=None):
        _text(name, 120, 'Style name', empty=False)
        _style(style)
        def apply(state):
            self._save_entry(state, {'name': name, 'kind': 'style', 'style': copy.deepcopy(style)}, template_id)
        return self._change(expected_revision, apply)

    def style_apply(self, template_id, target_ids, expected_revision):
        from .design_board_exchange import selected_roots

        def apply(state):
            entry = self._entry(state, template_id)
            if entry['kind'] != 'style':
                raise BoardError('Choose a saved style.')
            document = copy.deepcopy(state['board'])
            # Validate all explicit targets, including descendants, without broad propagation.
            selected_roots(document, target_ids)
            for identifier in target_ids:
                _apply_patch(document, {'op': 'set_style', 'id': identifier, 'style': entry['style']})
            self._replace(state, validate_document(document))
        return self._change(expected_revision, apply)


def _objects(document):
    objects = {}
    def visit(obj, parent=None, inherited=False):
        locked = inherited or obj.get('locked', False)
        objects[obj['id']] = (obj, parent, locked)
        for child in obj.get('children', []):
            visit(child, obj, locked)
    for artboard in document['artboards']:
        visit(artboard)
    return objects


def _subtree_locked(node):
    return node.get('locked', False) or any(_subtree_locked(child) for child in node.get('children', []))


def _apply_patch(document, operation):
    if not isinstance(operation, dict):
        raise BoardError('Each design operation must be an object.')
    op = operation.get('op')
    fields = {'set_text': ({'id', 'text'}, set()), 'set_style': ({'id', 'style'}, set()),
              'reorder': ({'parent_id', 'children'}, set()), 'add_node': ({'parent_id', 'node'}, {'index'}),
              'remove_node': ({'id'}, set()), 'set_control': ({'id', 'control'}, set()),
              'set_image': ({'id', 'image'}, set()), 'set_frame': ({'id', 'frame'}, set()),
              'set_responsive': ({'id', 'breakpoint', 'style'}, set())}
    if not isinstance(op, str) or op not in fields:
        raise BoardError('Unknown design operation.')
    required, optional = fields[op]
    _keys(operation, required | {'op'}, optional)
    objects = _objects(document)
    target = operation.get('parent_id', operation.get('id'))
    if not isinstance(target, str) or target not in objects:
        raise BoardError('The target design object does not exist.')
    node, parent, locked = objects[target]
    if locked:
        raise BoardError('This object or its parent is locked.')
    if 'reference' in node:
        raise BoardError('Referenced artifact content is read-only.')
    if op == 'set_text':
        if node.get('type') not in ('text', 'shape'):
            raise BoardError('Only text and shape objects can receive text.')
        _text(operation['text'], 10000)
        node['text'] = operation['text']
    elif op == 'set_control':
        if node.get('type') != 'control':
            raise BoardError('Only control objects can receive control configuration.')
        partial = operation['control']
        _keys(partial, (), _CONTROL_FIELDS)
        if 'kind' in partial and partial['kind'] != node['control']['kind']:
            raise BoardError('Control kind cannot change through a patch.')
        merged = {**node['control'], **copy.deepcopy(partial)}
        _control(merged)
        node['control'] = merged
    elif op in ('set_image', 'set_frame', 'set_responsive'):
        from .design_board_studio import validate_node_extensions
        if parent is None:
            raise BoardError('Studio edits target objects inside artboards.')
        if _subtree_locked(node):
            raise BoardError('This group contains locked objects.')
        if op == 'set_image':
            if node.get('type') != 'image':
                raise BoardError('Only image objects can receive image configuration.')
            _keys(operation['image'], (), {'asset_id', 'alt', 'fit', 'crop'})
            node['image'] = {**node['image'], **copy.deepcopy(operation['image'])}
        elif op == 'set_frame':
            node['frame'] = copy.deepcopy(operation['frame'])
        else:
            breakpoint = operation['breakpoint']
            if not isinstance(breakpoint, str) or breakpoint not in ('phone', 'tablet', 'desktop'):
                raise BoardError('Choose phone, tablet or desktop for responsive styles.')
            _style(operation['style'])
            node.setdefault('responsive', {}).setdefault(breakpoint, {}).update(copy.deepcopy(operation['style']))
        validate_node_extensions(node)
    elif op == 'set_style':
        if parent is None:
            raise BoardError('Style edits target objects inside artboards.')
        if _subtree_locked(node):
            raise BoardError('This group contains locked objects.')
        _style(operation['style'])
        node['style'].update(operation['style'])
    elif op == 'remove_node':
        if parent is None:
            raise BoardError('Remove objects, not artboards, with a patch.')
        if _subtree_locked(node):
            raise BoardError('This group contains locked objects.')
        index = parent['children'].index(node)
        if any(_subtree_locked(child) for child in parent['children'][index + 1:]):
            raise BoardError('Removing here would move a locked object.')
        removed = set()
        def collect(item):
            removed.add(item['id'])
            for child in item.get('children', []):
                collect(child)
        collect(node)
        for artboard in document['artboards']:
            if any(mark.get('locked', False) and mark.get('node_id') in removed
                   for mark in artboard.get('markup', [])):
                raise BoardError('Removing this object would delete locked markup.')
        parent['children'].remove(node)
        document['notes'] = [note for note in document['notes'] if note.get('node_id') not in removed]
        for artboard in document['artboards']:
            if 'markup' in artboard:
                artboard['markup'] = [mark for mark in artboard['markup'] if mark.get('node_id') not in removed]
    elif op == 'reorder':
        children = node.get('children')
        order = operation['children']
        if (children is None or not isinstance(order, list) or not all(isinstance(i, str) for i in order)
                or len(order) != len(children) or set(order) != {child['id'] for child in children}):
            raise BoardError('Reordering must contain each existing child exactly once.')
        for i, child in enumerate(children):
            if _subtree_locked(child) and order[i] != child['id']:
                raise BoardError('Reordering would move a locked object.')
        by_id = {child['id']: child for child in children}
        node['children'] = [by_id[i] for i in order]
    elif op == 'add_node':
        if 'children' not in node:
            raise BoardError('New objects need an artboard or group parent.')
        index = operation.get('index', len(node['children']))
        _number(index, 0, len(node['children']), 'Insertion index', integer=True)
        if any(_subtree_locked(child) for child in node['children'][index:]):
            raise BoardError('Inserting here would move a locked object.')
        def has_source_binding(item):
            if not isinstance(item, dict):
                return False
            children = item.get('children', [])
            return 'source_binding' in item or (isinstance(children, list) and any(
                has_source_binding(child) for child in children))
        if has_source_binding(operation['node']):
            raise BoardError('Only the owner can author source bindings.')
        from .design_board_studio import place_inserted_node
        inserted = copy.deepcopy(operation['node'])
        place_inserted_node(inserted, node)
        node['children'].insert(index, inserted)
        # Validate now so subsequent operations cannot traverse malformed/cyclic input.
        validate_document(document)
