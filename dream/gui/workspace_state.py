"""Private presentation checkpoints for one managed conversation (DREAM-425).

This is not model context, a raw transcript, or an action replay log. Tool bodies
and reasoning are deliberately absent. Every retained event and its cursor commit
together before a caller publishes it. Callers must catch storage failures and
show an unsaved state; a display failure must never stop the model.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from urllib.parse import quote


class WorkspaceStateConflict(ValueError):
    """A stale revision or reused command ID; existing state remains intact."""


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'), sort_keys=True, allow_nan=False)


def _text(value, limit=65536):
    return value[:limit] if isinstance(value, str) else ''


_TRUNCATED = '\n[Saved display text truncated.]'


def _display(event):
    kind = event.get('kind') if isinstance(event, dict) else getattr(event, 'kind', None)
    data = event.get('data') if isinstance(event, dict) else getattr(event, 'data', None)
    if kind in {'user', 'text_delta', 'system', 'error'} or kind == 'assistant_done' and isinstance(data, str):
        if not isinstance(data, str):
            return None
        return kind, data if len(data) <= 65536 else data[:65536-len(_TRUNCATED)] + _TRUNCATED
    if kind == 'tool_use' and isinstance(data, dict):
        return kind, {'id': _text(data.get('id'), 256), 'name': _text(data.get('name'), 256), 'input': {}}
    if kind == 'tool_result' and isinstance(data, dict):
        return kind, {'id': _text(data.get('id'), 256), 'is_error': data.get('is_error') is True,
                      'content': '[Tool output omitted from saved display history.]'}
    if kind in {'assistant_done', 'result', 'turn_start', 'turn_end', 'turn_timing'}:
        allowed = {'interrupted', 'is_error', 'num_turns', 'duration_ms', 'duration_api_ms',
                   'input_tokens', 'output_tokens', 'total_cost_usd', 'elapsed', 'first_answer', 'failed'}
        clean = {k: v for k, v in (data.items() if isinstance(data, dict) else [])
                 if k in allowed and type(v) in {bool, int, float}}
        if isinstance(data, dict) and data.get('subtype') in {
                'success', 'error_max_turns', 'error_during_execution', 'error_max_budget_usd',
                'error_max_structured_output_retries', 'refusal', 'length', 'partial', 'interrupted'}:
            clean['subtype'] = data['subtype']
        return kind, clean
    # Nested activity can contain thinking/tool arguments too; only its routing
    # and lifecycle metadata belongs in this projection.
    if kind in {'agent_activity', 'council_activity', 'bench_activity', 'background_work'} and isinstance(data, dict):
        if data.get('kind') in {'thinking_delta', 'reasoning', 'thinking'}:
            return None
        allowed = {'id', 'run_id', 'agent_id', 'name', 'provider', 'model', 'status', 'kind'}
        return kind, {k: _text(v, 256) for k, v in data.items() if k in allowed and isinstance(v, str)}
    return None


def _private_directory(path):
    """Walk without following symlinks; never change ancestor permissions."""
    path = Path(os.path.abspath(path))
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise ValueError('Workspace state directory must belong to the current user.')
        os.fchmod(fd, 0o700)
        return path, fd
    except BaseException:
        os.close(fd)
        raise


class WorkspaceState:
    VERSION = 1
    MAX_DRAFT_TEXT = 262144
    MAX_COMMANDS = 10000  # Never prune IDs silently: reject admission when full.

    def __init__(self, root, conversation_id, workspace, *, max_events=10000, max_bytes=2_000_000):
        if not isinstance(conversation_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', conversation_id):
            raise ValueError('Invalid conversation ID.')
        if type(max_events) is not int or max_events < 1 or type(max_bytes) is not int or max_bytes < 128:
            raise ValueError('Invalid display retention bounds.')
        self.conversation_id = conversation_id
        self.workspace = str(Path(workspace).resolve(strict=True))
        if not Path(self.workspace).is_dir():
            raise ValueError('Workspace must be a directory.')
        self.max_events, self.max_bytes = max_events, max_bytes
        self._lock = threading.RLock()
        self.root, self._dir_fd = _private_directory(root)
        self.path = self.root / (hashlib.sha256(conversation_id.encode()).hexdigest() + '.sqlite3')
        self._db = None
        try:
            try:
                fd = os.open(self.path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=self._dir_fd)
            except FileExistsError:
                self._check_files()
            else:
                os.close(fd)
            self._check_files()
            self._identity = os.stat(self.path.name, dir_fd=self._dir_fd, follow_symlinks=False)
            self._db = sqlite3.connect('file:' + quote(str(self.path)) + '?mode=rw', uri=True,
                                       timeout=2, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.execute('PRAGMA journal_mode=DELETE')
            self._db.execute('PRAGMA synchronous=FULL')
            self._db.execute('PRAGMA secure_delete=ON')
            with self._db:
                self._db.execute('BEGIN IMMEDIATE')
                self._db.execute('CREATE TABLE IF NOT EXISTS metadata(version INTEGER NOT NULL, conversation_id TEXT NOT NULL, workspace TEXT NOT NULL)')
                rows = self._db.execute('SELECT * FROM metadata').fetchall()
                if not rows:
                    self._db.execute('INSERT INTO metadata VALUES(?,?,?)', (self.VERSION, conversation_id, self.workspace))
                elif len(rows) != 1 or rows[0]['version'] != self.VERSION:
                    raise ValueError('Unsupported workspace state schema version.')
                elif rows[0]['conversation_id'] != conversation_id or rows[0]['workspace'] != self.workspace:
                    raise ValueError('Workspace state scope does not match this conversation.')
                self._db.execute('CREATE TABLE IF NOT EXISTS events(sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL, size INTEGER NOT NULL)')
                self._db.execute('CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL, trimmed INTEGER NOT NULL, event_count INTEGER NOT NULL, bytes INTEGER NOT NULL, reset_sequence INTEGER NOT NULL)')
                self._db.execute('INSERT OR IGNORE INTO checkpoint VALUES(1,0,0,0,0,0)')
                self._db.execute('CREATE TABLE IF NOT EXISTS draft(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, body TEXT NOT NULL)')
                self._db.execute('INSERT OR IGNORE INTO draft VALUES(1,0,?)', (_json({'text': '', 'files': []}),))
                self._db.execute('CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, digest TEXT NOT NULL, status TEXT NOT NULL, result TEXT)')
                checkpoint = self._db.execute('SELECT * FROM checkpoint WHERE id=1').fetchone()
                actual = self._db.execute('SELECT count(*),coalesce(sum(size),0),coalesce(max(sequence),0) FROM events').fetchone()
                if (actual[0] != checkpoint['event_count'] or actual[1] != checkpoint['bytes']
                        or actual[2] > checkpoint['sequence'] or checkpoint['reset_sequence'] > checkpoint['sequence']):
                    raise ValueError('Workspace display checkpoint is inconsistent; preserve this file for recovery.')
            self._check_files()
        except BaseException:
            self.close()
            raise

    def _check_files(self):
        directory = os.stat(self.root, follow_symlinks=False)
        opened = os.fstat(self._dir_fd)
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077
                or (directory.st_dev, directory.st_ino) != (opened.st_dev, opened.st_ino)):
            raise ValueError('Workspace state directory changed.')
        for name in (self.path.name, self.path.name + '-journal', self.path.name + '-wal', self.path.name + '-shm'):
            try:
                info = os.stat(name, dir_fd=self._dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                if name == self.path.name and hasattr(self, '_identity'):
                    raise ValueError('Workspace state database disappeared.')
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('Workspace state files must be private regular files without links.')
            if name == self.path.name and hasattr(self, '_identity'):
                if (info.st_dev, info.st_ino) != (self._identity.st_dev, self._identity.st_ino):
                    raise ValueError('Workspace state database changed.')

    def append(self, event):
        kind = event.get('kind') if isinstance(event, dict) else getattr(event, 'kind', None)
        data = event.get('data') if isinstance(event, dict) else getattr(event, 'data', None)
        replace = kind == 'history'
        if replace:
            if not isinstance(data, dict) or not isinstance(data.get('events'), list):
                raise ValueError('Invalid display history replacement.')
            displays = [value for row in data['events'][-self.max_events:] if (value := _display(row)) is not None]
        else:
            display = _display(event)
            if display is None:
                return None
            displays = [display]
        with self._lock, self._db:
            self._check_files()
            self._db.execute('BEGIN IMMEDIATE')
            checkpoint = self._db.execute('SELECT * FROM checkpoint WHERE id=1').fetchone()
            sequence = checkpoint['sequence']
            reset_sequence = checkpoint['reset_sequence']
            count, total, trimmed = checkpoint['event_count'], checkpoint['bytes'], checkpoint['trimmed']
            if replace:
                self._db.execute('DELETE FROM events')
                sequence += 1  # Empty reset still advances the durable cursor.
                reset_sequence = sequence
                count, total = 0, 0
                trimmed = bool(data.get('trimmed')) or len(data['events']) > self.max_events
            for kind, data in displays:
                if isinstance(data, str) and data.endswith(_TRUNCATED):
                    trimmed = True
                encoded = _json(data)
                if len(encoded.encode()) > self.max_bytes:
                    kind = 'system'
                    encoded = _json('[Display event exceeded retained history limit.]')
                    trimmed = True
                size = len(encoded.encode())
                sequence += 1
                self._db.execute('INSERT INTO events VALUES(?,?,?,?)', (sequence, kind, encoded, size))
                count, total = count + 1, total + size
                while count > self.max_events or total > self.max_bytes:
                    oldest = self._db.execute('SELECT sequence,size FROM events ORDER BY sequence LIMIT 1').fetchone()
                    self._db.execute('DELETE FROM events WHERE sequence=?', (oldest['sequence'],))
                    count -= 1
                    total -= oldest['size']
                    trimmed = True
            self._db.execute('UPDATE checkpoint SET sequence=?,trimmed=?,event_count=?,bytes=?,reset_sequence=? WHERE id=1',
                             (sequence, trimmed, count, total, reset_sequence))
        return sequence

    def snapshot(self, after=None):
        if after is not None and (type(after) is not int or after < 0):
            raise ValueError('Invalid display cursor.')
        with self._lock, self._db:
            self._check_files()
            self._db.execute('BEGIN')
            checkpoint = self._db.execute('SELECT * FROM checkpoint WHERE id=1').fetchone()
            first = self._db.execute('SELECT MIN(sequence) FROM events').fetchone()[0]
            reset = (after is None or after > checkpoint['sequence'] or after < checkpoint['reset_sequence']
                     or (first is not None and after < first - 1))
            rows = self._db.execute('SELECT sequence,kind,data FROM events WHERE sequence>? ORDER BY sequence',
                                    (0 if reset else after,)).fetchall()
            return {'events': [{'id': str(row['sequence']), 'sequence': row['sequence'], 'kind': row['kind'],
                                'data': json.loads(row['data'])} for row in rows],
                    'sequence': checkpoint['sequence'], 'trimmed': bool(checkpoint['trimmed']), 'reset': reset,
                    'conversation_id': self.conversation_id, 'workspace': self.workspace}

    def _draft(self, row, session_id):
        body = json.loads(row['body'])
        for item in body['files']:
            item['reattach_required'] = not session_id or item['session_id'] != session_id
        return {**body, 'revision': row['revision'], 'conversation_id': self.conversation_id, 'workspace': self.workspace}

    def draft_get(self, session_id=None):
        with self._lock:
            self._check_files()
            return self._draft(self._db.execute('SELECT * FROM draft WHERE id=1').fetchone(), session_id)

    def draft_save(self, expected_revision, body, session_id=None):
        if type(expected_revision) is not int or expected_revision < 0 or not isinstance(body, dict):
            raise ValueError('Invalid draft revision or body.')
        text = body.get('text', '')
        files = body.get('files', [])
        if not isinstance(text, str) or len(text) > self.MAX_DRAFT_TEXT:
            raise ValueError('Draft text exceeds the supported size or is invalid.')
        if not isinstance(files, list) or len(files) > 8:
            raise ValueError('Attach at most 8 files.')
        with self._lock, self._db:
            self._check_files()
            self._db.execute('BEGIN IMMEDIATE')
            row = self._db.execute('SELECT * FROM draft WHERE id=1').fetchone()
            if expected_revision != row['revision']:
                raise WorkspaceStateConflict('Draft changed in another view. Your edits are still in this view; reload or reconcile before saving.')
            prior = {f['id']: f for f in json.loads(row['body'])['files']}
            normalized, seen = [], set()
            for item in files:
                if not isinstance(item, dict):
                    raise ValueError('Invalid attachment metadata.')
                identifier, path = item.get('id'), item.get('path')
                if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', identifier):
                    raise ValueError('Invalid attachment identifier.')
                if identifier in seen:
                    raise ValueError('Refusing duplicate attachment identifiers.')
                seen.add(identifier)
                if item.get('workspace') != self.workspace:
                    raise ValueError('Attachment belongs to another workspace.')
                if (not isinstance(path, str) or not path.startswith('uploads/') or len(path) > 4096
                        or '\\' in path or any(p in {'', '.', '..'} for p in path.split('/'))
                        or not isinstance(item.get('name'), str) or not 1 <= len(item['name']) <= 200
                        or type(item.get('size')) is not int or not 0 <= item['size'] <= 25 * 1024 * 1024
                        or not isinstance(item.get('session_id'), str) or not 1 <= len(item['session_id']) <= 256):
                    raise ValueError('Invalid attachment metadata; attach the file again.')
                clean = {key: item[key] for key in ('id', 'name', 'path', 'size', 'workspace', 'session_id')}
                if not session_id or item['session_id'] != session_id:
                    if prior.get(identifier) != clean:
                        raise ValueError('Attachment belongs to another session; attach the file again.')
                normalized.append(clean)
            clean_body = {'text': text, 'files': normalized}
            for key in ('model', 'effort'):
                if key in body and body[key] is not None:
                    if not isinstance(body[key], str) or len(body[key]) > 256:
                        raise ValueError('Invalid draft model or effort metadata.')
                    clean_body[key] = body[key]
            revision = expected_revision + 1
            self._db.execute('UPDATE draft SET revision=?,body=? WHERE id=1', (revision, _json(clean_body)))
            return self._draft({'body': _json(clean_body), 'revision': revision}, session_id)

    def command_begin(self, command_id, payload):
        if not isinstance(command_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', command_id):
            raise ValueError('Invalid command ID.')
        encoded = _json(payload)
        if len(encoded) > 1_000_000:
            raise ValueError('Command payload is too large.')
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self._lock, self._db:
            self._check_files()
            self._db.execute('BEGIN IMMEDIATE')
            row = self._db.execute('SELECT * FROM commands WHERE id=?', (command_id,)).fetchone()
            if row:
                if row['digest'] != digest:
                    raise WorkspaceStateConflict('Command ID already belongs to another request.')
                return {'created': False, 'status': row['status'], 'result': json.loads(row['result']) if row['result'] else None}
            if self._db.execute('SELECT count(*) FROM commands').fetchone()[0] >= self.MAX_COMMANDS:
                raise ValueError('Command receipt capacity reached. Create a new conversation; receipts were not discarded.')
            self._db.execute('INSERT INTO commands VALUES(?,?,?,NULL)', (command_id, digest, 'pending'))
            return {'created': True, 'status': 'pending', 'result': None}

    def command_complete(self, command_id, result):
        if not isinstance(result, dict):
            raise ValueError('Invalid command receipt.')
        clean = {k: v for k, v in result.items() if k in {'accepted', 'sequence', 'status'}
                 and (type(v) in {bool, int} or isinstance(v, str) and len(v) <= 128)}
        with self._lock, self._db:
            self._check_files()
            self._db.execute('BEGIN IMMEDIATE')
            row = self._db.execute('SELECT * FROM commands WHERE id=?', (command_id,)).fetchone()
            if row is None:
                raise ValueError('Unknown command receipt.')
            if row['status'] == 'complete' and row['result'] != _json(clean):
                raise WorkspaceStateConflict('Command receipt already completed with a different result.')
            self._db.execute('UPDATE commands SET status=?,result=? WHERE id=?', ('complete', _json(clean), command_id))
            return {'created': False, 'status': 'complete', 'result': clean}

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
            if self._dir_fd is not None:
                os.close(self._dir_fd)
                self._dir_fd = None
