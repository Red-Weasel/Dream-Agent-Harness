"""Explicit owner-reviewed, literal source mappings with private recovery copies.

No source is executed. Board edits alone never invoke this module. Manual apply
requires both the saved board revision and the exact source digest last reviewed.
"""
from __future__ import annotations

import ast
import copy
from datetime import datetime, timezone
import difflib
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import PurePosixPath
import re
from uuid import uuid4

from .design_board import BoardError, _directory, _keys, _objects, _regular_private, _text

MAX_SOURCE_BYTES = 256 * 1024
MAX_DIFF_BYTES = 64 * 1024
MAX_BACKUPS = 128
_EXTENSIONS = {'.html', '.htm', '.css', '.js', '.jsx', '.ts', '.tsx', '.json', '.md', '.txt'}
_PROPERTIES = {'text', 'color', 'background', 'fontSize', 'fontFamily'}
_FORMATS = {'raw', 'html-text', 'js-string', 'css-value'}
_SHA = re.compile('[0-9a-f]{64}\\Z')


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _relative(path):
    if not isinstance(path, str) or not path or len(path) > 512 or any(ord(c) < 32 for c in path):
        raise BoardError('Choose a plain relative source path.')
    parts = path.split('/')
    if ('\\' in path or ':' in path or any(not part or part in ('.', '..') or part.startswith('.') for part in parts)
            or PurePosixPath(path).is_absolute() or PurePosixPath(path).suffix.lower() not in _EXTENSIONS):
        raise BoardError('Source links require a supported text file inside this workspace, without hidden or parent paths.')
    return PurePosixPath(path)


def _binding(value):
    _keys(value, {'path', 'component'}, {'property', 'match', 'format', 'prefix', 'suffix'})
    _relative(value['path'])
    _text(value['component'], 120, 'Component', empty=False)
    present = {key for key in ('property', 'match', 'format') if key in value}
    if present and len(present) != 3:
        raise BoardError('Complete the property, source match and format mapping together.')
    if present:
        if (not isinstance(value['property'], str) or value['property'] not in _PROPERTIES
                or not isinstance(value['format'], str) or value['format'] not in _FORMATS):
            raise BoardError('Choose a supported source property and format.')
        _text(value['match'], 2000, 'Exact source match', empty=False)
    for key in ('prefix', 'suffix'):
        if key in value:
            context = value[key]
            if not isinstance(context, str) or len(context) > 500:
                raise BoardError('Source context must be plain text, at most 500 characters.')
            _text(context.replace('\r\n', '\n'), 500, 'Source context')
    if ('prefix' in value) != ('suffix' in value):
        raise BoardError('Source contexts must be a complete pair.')
    return copy.deepcopy(value)


def _node(state, identifier):
    if state['board'] is None:
        raise BoardError('Create or import a design first.')
    if not isinstance(identifier, str):
        raise BoardError('Select one mapped design layer.')
    entry = _objects(state['board']).get(identifier)
    if entry is None or not entry[0].get('type'):
        raise BoardError('Select a design layer, not an artboard or annotation.')
    node, _, locked = entry
    if locked:
        raise BoardError('The design object or its parent is locked.')
    return node


def _read(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        _regular_private(stream.fileno())
        info = os.fstat(stream.fileno())
        data = stream.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise BoardError('Source files and backups are limited to 256 KiB.')
    return data, info


def _decode(data):
    try:
        value = data.decode('utf-8')
    except UnicodeError as exc:
        raise BoardError('Source links require UTF-8 text.') from exc
    if '\0' in value:
        raise BoardError('Source links require text, not a binary file.')
    return value


def _span(text, binding):
    if 'prefix' not in binding:
        match = binding['match']
        if text.count(match) != 1:
            raise BoardError('The source match must be unique. Choose a more precise anchor.')
        start = text.index(match)
        return start, start + len(match)
    prefix, suffix = binding['prefix'], binding['suffix']
    if prefix and text.count(prefix) != 1:
        raise BoardError('Source context changed or is no longer unique. Review and rebind this layer.')
    start = text.index(prefix) + len(prefix) if prefix else 0
    if suffix:
        if text.count(suffix, start) != 1:
            raise BoardError('Source context changed or is no longer unique. Review and rebind this layer.')
        end = text.index(suffix, start)
    else:
        end = len(text)
    if end - start > 32000:
        raise BoardError('The mapped source region changed size. Review and rebind it.')
    return start, end


def _string_context(text, start, end):
    """Recognize a complete quoted token in a deliberately small JS subset.

    A substring can look quoted while living in a template, regular expression,
    JSX attribute or comment. Refuse ambiguous syntax before the anchor rather
    than pretending to parse the full JavaScript/TypeScript language.
    """
    index = 0
    while index <= start:
        char = text[index]
        if text.startswith('//', index):
            following = text.find('\n', index + 2)
            index = len(text) if following < 0 else following + 1
            continue
        if text.startswith('/*', index):
            following = text.find('*/', index + 2)
            if following < 0:
                raise BoardError('Source mapping is inside an incomplete comment context.')
            index = following + 2
            continue
        if char in ('`', '/', '<'):
            raise BoardError('This source context contains template, markup or expression syntax. Choose a plain string literal or a JSON mapping.')
        if char in ('"', "'"):
            stop = index + 1
            while stop < len(text):
                if text[stop] == '\\':
                    stop += 2
                    continue
                if text[stop] in '\r\n':
                    raise BoardError('The source string literal has an unsupported line break.')
                if text[stop] == char:
                    stop += 1
                    break
                stop += 1
            else:
                raise BoardError('The source string literal is incomplete.')
            if index == start and stop == end:
                return
            index = stop
        else:
            index += 1
    raise BoardError('The mapped region is not a complete string literal in a supported context.')


def _html_text_context(text, start, end):
    class TextRegions(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.open_tags = []
            self.regions = []
            self.lines = [0]
            self.lines.extend(index + 1 for index, char in enumerate(text) if char == '\n')

        def handle_starttag(self, tag, attrs):
            if ':' in tag and tag.rsplit(':', 1)[-1] in {'script', 'style'}:
                raise BoardError('Namespaced script/style contexts cannot be mapped safely as HTML text.')
            if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
                self.open_tags.append(tag)

        def handle_endtag(self, tag):
            if tag in self.open_tags:
                self.open_tags = self.open_tags[:len(self.open_tags) - 1 - self.open_tags[::-1].index(tag)]

        def handle_startendtag(self, tag, attrs):
            # HTML ignores a self-closing slash on script/style. Treat even
            # namespaced forms conservatively; XML/foreign-content subtleties
            # should refuse a mapping rather than widen its interpretation.
            if tag.rsplit(':', 1)[-1] in {'script', 'style'}:
                raise BoardError('Self-closing script/style contexts cannot be mapped safely as HTML text.')

        def region(self, data):
            if not any(tag.rsplit(':', 1)[-1] in {'script', 'style'} for tag in self.open_tags):
                line, column = self.getpos()
                first = self.lines[line - 1] + column
                self.regions.append((first, first + len(data)))

        def handle_data(self, data):
            self.region(data)

        def handle_entityref(self, name):
            self.region('&' + name + ';')

        def handle_charref(self, name):
            self.region('&#' + name + ';')

    parser = TextRegions()
    try:
        parser.feed(text)
        parser.close()
    except (ValueError, AssertionError, RecursionError) as exc:
        raise BoardError('This HTML context cannot be mapped safely as text.') from exc
    position = start
    for first, last in parser.regions:
        if first <= position < last:
            position = min(end, last)
            if position == end:
                return
    raise BoardError('HTML mappings require text outside attributes, comments, scripts and styles.')


def _replacement(node, binding, text, start, end):
    prop, fmt = binding['property'], binding['format']
    before = text[start:end]
    value = node.get('text') if prop == 'text' else node.get('style', {}).get(prop)
    if value is None or isinstance(value, (dict, list, bool)):
        raise BoardError('This design layer has no supported value for the mapped property.')
    extension = PurePosixPath(binding['path']).suffix.lower()
    if fmt == 'raw':
        if prop != 'text' or extension not in ('.txt', '.md'):
            raise BoardError('Raw text mappings are limited to text and Markdown files.')
        return str(value)
    if fmt == 'html-text':
        if (prop != 'text' or extension not in ('.html', '.htm')
                or not re.search(r'>\s*\Z', text[:start]) or not re.match(r'\s*<', text[end:])):
            raise BoardError('HTML mappings must select the complete text between tags.')
        _html_text_context(text, start, end)
        return html.escape(str(value), quote=False)
    if fmt == 'js-string':
        if extension not in ('.js', '.jsx', '.ts', '.tsx', '.json'):
            raise BoardError('String-literal mappings require a JavaScript, TypeScript or JSON file.')
        if len(before) < 2 or before[0] not in ('"', "'") or before[-1] != before[0]:
            raise BoardError('Select the whole quoted string literal, including its quotes.')
        _string_context(text, start, end)
        try:
            old = json.loads(before) if before[0] == '"' else ast.literal_eval(before)
        except (ValueError, SyntaxError, RecursionError) as exc:
            raise BoardError('The mapped source is not a supported string literal.') from exc
        if not isinstance(old, str) or (extension == '.json' and before[0] != '"'):
            raise BoardError('Choose a valid string literal for this source format.')
        replacement = str(value) + ('px' if prop == 'fontSize' and old.endswith('px') else '')
        encoded = json.dumps(replacement, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
        if before[0] == "'":
            encoded = "'" + encoded[1:-1].replace('\\"', '"').replace("'", "\\'") + "'"
        return encoded
    if extension != '.css' or prop == 'text':
        raise BoardError('CSS value mappings require a matching CSS declaration.')
    names = {'color': 'color', 'background': 'background(?:-color)?',
             'fontSize': 'font-size', 'fontFamily': 'font-family'}
    if (not re.search(r'(?<![\w-])' + names[prop] + r'\s*:\s*\Z', text[:start])
            or not re.match(r'\s*(?:[;}]|$)', text[end:])):
        raise BoardError('Select the complete value of the corresponding CSS declaration.')
    return str(value) + ('px' if prop == 'fontSize' else '')


def _proposal(node, binding, data, revision):
    if not {'property', 'match', 'format'} <= binding.keys():
        raise BoardError('This source hint needs a complete literal mapping before it can propose changes.')
    text = _decode(data)
    start, end = _span(text, binding)
    replacement = _replacement(node, binding, text, start, end)
    after = text[:start] + replacement + text[end:]
    encoded = after.encode('utf-8')
    if len(encoded) > MAX_SOURCE_BYTES:
        raise BoardError('The proposed source exceeds 256 KiB.')
    if binding['path'].lower().endswith('.json'):
        try:
            json.loads(after)
        except (ValueError, RecursionError) as exc:
            raise BoardError('The proposed JSON would not parse; no source was changed.') from exc
    diff = ''.join(difflib.unified_diff(text.splitlines(True), after.splitlines(True),
                                      fromfile='a/' + binding['path'], tofile='b/' + binding['path']))
    if len(diff.encode('utf-8')) > MAX_DIFF_BYTES:
        raise BoardError('The source diff exceeds 64 KiB. Choose a smaller mapping.')
    return {'node_id': node['id'], 'path': binding['path'], 'component': binding['component'],
            'property': binding['property'], 'board_revision': revision, 'source_sha256': _digest(data),
            'diff': diff, 'before_value': text[start:end], 'after_value': replacement,
            'changed': data != encoded}, encoded


def _backup_directory(store):
    return store.root / 'source-backups' / _digest(str(store.workspace).encode())


def _backup_name(path, digest):
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        raise BoardError('A source backup requires its exact SHA-256 digest.')
    return _digest(path.encode()) + '-' + digest + '.bak'


def _private_backup_directory(directory):
    info = os.fstat(directory)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BoardError('Source recovery storage must be private to this user.')


def _read_backup(directory, name):
    _private_backup_directory(directory)
    data, info = _read(directory, name)
    if info.st_mode & 0o077:
        raise BoardError('Source recovery copies must be private to this user.')
    return data


def _history(store, binding, data):
    backups = []
    prefix = _digest(binding['path'].encode()) + '-'
    try:
        with _directory(_backup_directory(store)) as directory:
            _private_backup_directory(directory)
            names = os.listdir(directory)
            if len(names) > MAX_BACKUPS:
                raise BoardError('Source recovery storage exceeds its file limit; inspect it before continuing.')
            for name in names:
                if not name.startswith(prefix) or not name.endswith('.bak'):
                    continue
                digest = name[len(prefix):-4]
                if not _SHA.fullmatch(digest) or digest == _digest(data):
                    continue
                previous = _read_backup(directory, name)
                if _digest(previous) != digest:
                    raise BoardError('A saved source backup failed its integrity check.')
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                backups.append({'backup_sha256': digest, 'size': len(previous),
                                'created_at': datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec='seconds')})
    except FileNotFoundError:
        pass
    return {'path': binding['path'], 'source_sha256': _digest(data),
            'backups': sorted(backups, key=lambda item: (item['created_at'], item['backup_sha256']), reverse=True)}


def _restore_proposal(node, binding, before, after, revision, backup_sha256):
    original, restored = _decode(before), _decode(after)
    diff = ''.join(difflib.unified_diff(original.splitlines(True), restored.splitlines(True),
                                      fromfile='a/' + binding['path'], tofile='b/' + binding['path']))
    if len(diff.encode('utf-8')) > MAX_DIFF_BYTES:
        raise BoardError('The source restoration diff exceeds 64 KiB; inspect the recovery copy separately.')
    return {'node_id': node['id'], 'path': binding['path'], 'component': binding['component'],
            'property': 'source-backup', 'board_revision': revision, 'source_sha256': _digest(before),
            'diff': diff, 'before_value': '', 'after_value': '', 'changed': before != after,
            'backup_sha256': backup_sha256}


def _backup(store, path, data):
    digest = _digest(data)
    name = _backup_name(path, digest)
    with _directory(_backup_directory(store), create=True) as directory:
        _private_backup_directory(directory)
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        except FileExistsError:
            previous = _read_backup(directory, name)
            if previous != data:
                raise BoardError('The existing source backup does not match its digest.')
            return digest
        try:
            if len(os.listdir(directory)) > MAX_BACKUPS:
                raise BoardError('Source recovery storage has reached its 128-file limit. Review backups before applying more changes.')
            with os.fdopen(fd, 'wb') as stream:
                fd = None
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
        except BaseException:
            if fd is not None:
                os.close(fd)
            os.unlink(name, dir_fd=directory)
            raise
    return digest


def _replace_source(store, binding, directory, name, before, info, after, expected_digest):
    if not isinstance(expected_digest, str) or _digest(before) != expected_digest:
        raise BoardError('Source changed after the preview. Review it again before applying.')
    if before == after:
        return {'applied': False, 'path': binding['path'], 'source_sha256': expected_digest, 'backup_sha256': None}
    backup = _backup(store, binding['path'], before)
    temporary = '.dream-source-' + uuid4().hex + '.tmp'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(after)
            stream.flush()
            os.fchmod(stream.fileno(), info.st_mode & 0o777)
            os.fsync(stream.fileno())
        current, current_info = _read(directory, name)
        if (current != before or (current_info.st_dev, current_info.st_ino) != (info.st_dev, info.st_ino)):
            raise BoardError('Source changed while preparing the edit. No replacement was applied.')
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
    return {'applied': True, 'path': binding['path'], 'source_sha256': _digest(after), 'backup_sha256': backup}


def source_action(store, action, payload):
    allowed = {'source_bind': {'binding'}, 'source_proposal': set(),
               'source_history': set(), 'source_restore_proposal': {'backup_sha256'},
               'source_apply': {'source_sha256', 'confirmed'},
               'source_restore': {'backup_sha256', 'source_sha256', 'confirmed'}}
    if action not in allowed or not isinstance(payload, dict):
        raise BoardError('Unknown source-link action.')
    _keys(payload, {'expected_revision', 'node_id'} | allowed[action], {'action', 'workspace'})
    if 'workspace' in payload and payload['workspace'] != str(store.workspace):
        raise BoardError('The source-link workspace changed.')
    if action in ('source_apply', 'source_restore') and payload['confirmed'] is not True:
        raise BoardError('Confirm the reviewed source change explicitly before applying it.')
    output = {}

    def apply(state):
        node = _node(state, payload['node_id'])
        if action == 'source_bind':
            binding = _binding(payload['binding'])
            if 'property' in binding:
                relative = _relative(binding['path'])
                with _directory(store.workspace / relative.parent) as directory:
                    data, _ = _read(directory, relative.name)
                text = _decode(data)
                # Rebinding always starts with an exact unique literal; imported
                # context hints do not bypass owner selection of that anchor.
                binding.pop('prefix', None)
                binding.pop('suffix', None)
                start, end = _span(text, binding)
                _replacement(node, binding, text, start, end)
                binding['prefix'] = text[max(0, start - 500):start]
                binding['suffix'] = text[end:end + 500]
                if _span(text, binding) != (start, end):
                    raise BoardError('Choose a unique source mapping with stable context.')
            document = copy.deepcopy(state['board'])
            _objects(document)[node['id']][0]['source_binding'] = binding
            store._replace(state, document)
            return
        binding = _binding(node.get('source_binding', {}))
        relative = _relative(binding['path'])
        with _directory(store.workspace / relative.parent) as directory:
            data, info = _read(directory, relative.name)
            if action == 'source_history':
                output['source_history'] = _history(store, binding, data)
                return
            if action in ('source_restore', 'source_restore_proposal'):
                name = _backup_name(binding['path'], payload['backup_sha256'])
                with _directory(_backup_directory(store)) as backup_dir:
                    after = _read_backup(backup_dir, name)
                if _digest(after) != payload['backup_sha256']:
                    raise BoardError('The source backup does not match its digest.')
                _decode(after)
                if action == 'source_restore_proposal':
                    output['source_proposal'] = _restore_proposal(node, binding, data, after,
                                                                 state['board']['revision'], payload['backup_sha256'])
                    return
            else:
                proposal, after = _proposal(node, binding, data, state['board']['revision'])
                if action == 'source_proposal':
                    output['source_proposal'] = proposal
                    return
            output['source_result'] = _replace_source(store, binding, directory, relative.name,
                                                     data, info, after, payload['source_sha256'])
    try:
        result = store._change(payload['expected_revision'], apply)
    except OSError as exc:
        raise BoardError('Source storage is unavailable. Inspect the source and recovery copies before retrying.') from exc
    return {**result, **output}
