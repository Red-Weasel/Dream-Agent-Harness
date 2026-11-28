"""Immutable private imports with bounded extracted, explicitly selected references.

Original + extraction publish first. Reference publication is independently retryable
using a deterministic document ID and never overwrites an owner's edited reference.
No imported bytes execute, and no original path is accepted from the browser.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid

from .. import config
from .documents import ProjectDocuments, _id
from .workspace import ProjectError, ProjectWorkspace, StaleRevision, _directory

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_METADATA_BYTES = 125_000
MAX_SOURCES = 100
TEXT_TYPES = {'.txt', '.md', '.markdown', '.rst', '.csv', '.tsv', '.json', '.yaml', '.yml', '.xml', '.log'}
DOCUMENT_TYPES = {'.pdf', '.docx', '.xlsx', '.pptx'}


class ProjectSources:
    def __init__(self, project_id):
        self.project_id = _id(project_id)
        self.root = config.DATA_DIR / 'project-sources' / self.project_id
        self.documents = ProjectDocuments(project_id)

    @contextmanager
    def _locked(self):
        with _directory(self.root, create=True) as directory:
            fd = os.open('.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ProjectError('Source lock must be a regular file.')
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise StaleRevision('Another source import is in progress. Retry shortly.') from exc
                yield directory
            finally:
                os.close(fd)

    @staticmethod
    def _read_bytes(directory, name, maximum):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
                raise ProjectError('Source is not a bounded regular file.')
            raw = stream.read(maximum + 1)
            after = os.fstat(stream.fileno())
            if len(raw) > maximum or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ProjectError('Source changed while reading. Retry the import.')
            return raw

    def _read(self, directory, identifier):
        if not re.fullmatch('[0-9a-f]{64}', identifier):
            raise ProjectError('Invalid source identity.')
        try:
            row = json.loads(self._read_bytes(directory, identifier + '.json', MAX_METADATA_BYTES))
        except (ValueError, RecursionError) as exc:
            raise ProjectError('Source metadata is invalid; preserve it for recovery.') from exc
        if (not isinstance(row, dict) or row.get('id') != identifier or row.get('sha256') != identifier
                or row.get('state') not in {'extracted', 'partial', 'unreadable'}
                or type(row.get('size')) is not int or not 0 <= row['size'] <= MAX_SOURCE_BYTES
                or not isinstance(row.get('name'), str) or not 1 <= len(row['name']) <= 160
                or not isinstance(row.get('content'), str) or len(row['content'].encode()) > 120_000
                or not isinstance(row.get('error'), str) or len(row['error']) > 1000
                or row.get('document_id') != (None if row['state'] == 'unreadable' else 'source-' + identifier)):
            raise ProjectError('Source metadata is invalid; preserve it for recovery.')
        return row

    def _public(self, row):
        result = {key: row[key] for key in ('id', 'name', 'size', 'sha256', 'state', 'error', 'document_id')}
        result['extracted_chars'] = len(row['content'])
        result['created_at'] = row.get('created_at', '')
        if result['document_id']:
            try:
                self.documents.get(result['document_id'])
            except FileNotFoundError:
                result['error'] = 'Original saved; reference publication is pending. Import the same file again to recover.'
                result['document_id'] = None
        return result

    def list(self):
        try:
            with _directory(self.root) as directory:
                names = []
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.name.endswith('.json'):
                            names.append(entry.name[:-5])
                            if len(names) > MAX_SOURCES:
                                raise ProjectError('Project source limit is 100.')
                return [self._public(self._read(directory, name)) for name in sorted(names)]
        except FileNotFoundError:
            if self.root.exists():
                raise ProjectError('Source changed during listing. Refresh the project.')
            return []

    @staticmethod
    def _extract(name, data):
        suffix = Path(name).suffix.lower()
        if suffix in TEXT_TYPES:
            if b'\0' in data:
                raise ProjectError('Binary source has no text reader.')
            text = data.decode('utf-8')
            raw = text.encode()[:120_000]
            content = raw.decode('utf-8', errors='ignore')[:50_000]
            return content, len(content) < len(text)
        # Existing reader stages an immutable copy and applies parser process timeout,
        # PDF page and Office archive/XML limits. It never runs embedded macros.
        value, partial = ProjectWorkspace._extract(None, name, data)
        value = value.encode()[:120_000].decode('utf-8', errors='ignore')
        return value, partial

    def import_file(self, name, data):
        if (not isinstance(name, str) or not 1 <= len(name) <= 160 or name in {'.', '..'}
                or any(c in name for c in '/\\\0') or any(ord(c) < 32 for c in name)):
            raise ProjectError('Choose a plain filename of 1–160 characters.')
        if Path(name).suffix.lower() not in TEXT_TYPES | DOCUMENT_TYPES:
            raise ProjectError('Import text, Markdown, CSV, JSON, YAML, XML, PDF, DOCX, XLSX or PPTX files.')
        if not isinstance(data, bytes) or len(data) > MAX_SOURCE_BYTES:
            raise ProjectError('Each project source must be at most 2 MiB.')
        identifier = hashlib.sha256(data).hexdigest()
        with self._locked() as directory:
            try:
                row = self._read(directory, identifier)
            except FileNotFoundError:
                with os.scandir(directory) as entries:
                    if sum(entry.name.endswith('.blob') for entry in entries) >= MAX_SOURCES:
                        # Existing orphan can still finish publication without another original.
                        try:
                            self._read_bytes(directory, identifier + '.blob', MAX_SOURCE_BYTES)
                        except FileNotFoundError:
                            raise ProjectError('Project has reached 100 imported sources.')
                try:
                    original = self._read_bytes(directory, identifier+'.blob', MAX_SOURCE_BYTES)
                except FileNotFoundError:
                    staged = '.original-'+uuid.uuid4().hex
                    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
                    try:
                        with os.fdopen(fd, 'wb') as target:
                            target.write(data); target.flush(); os.fsync(target.fileno())
                        # Hard-link publication is atomic and refuses any existing name.
                        # A crash cannot expose a prefix as an immutable original.
                        os.link(staged, identifier+'.blob', src_dir_fd=directory, dst_dir_fd=directory,
                                follow_symlinks=False)
                        os.fsync(directory)
                    finally:
                        try: os.unlink(staged, dir_fd=directory)
                        except FileNotFoundError: pass
                else:
                    if original != data:
                        raise ProjectError('Existing source content does not match its identity.')
                content, state, error = '', 'unreadable', ''
                try:
                    content, partial = self._extract(name, data)
                    if not content.strip():
                        raise ProjectError('No text could be extracted; scanned PDFs require OCR outside this importer.')
                    state = 'partial' if partial else 'extracted'
                except (ProjectError, UnicodeError, OSError, subprocess.TimeoutExpired):
                    error = 'Text extraction failed or timed out. Original retained; this source is not included in context.'
                row = {'id': identifier, 'name': name, 'sha256': identifier, 'size': len(data),
                       'created_at': datetime.now(timezone.utc).isoformat(), 'state': state,
                       'error': error, 'content': content,
                       'document_id': None if state == 'unreadable' else 'source-'+identifier}
                encoded = (json.dumps(row, ensure_ascii=False)+'\n').encode()
                while len(encoded) > MAX_METADATA_BYTES:
                    row['content'] = row['content'][:len(row['content']) // 2]
                    row['state'] = 'partial'
                    encoded = (json.dumps(row, ensure_ascii=False)+'\n').encode()
                temporary = '.source-'+uuid.uuid4().hex
                fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, 'wb') as target:
                        target.write(encoded); target.flush(); os.fsync(target.fileno())
                    os.replace(temporary, identifier+'.json', src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                finally:
                    try: os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError: pass
            # Validate the retained original even for an idempotent retry.
            original = self._read_bytes(directory, identifier+'.blob', MAX_SOURCE_BYTES)
            if hashlib.sha256(original).hexdigest() != identifier:
                raise ProjectError('Retained original changed; preserve it for recovery.')
            document = None
            publication_error = ''
            if row['document_id']:
                try:
                    document = self.documents.import_reference(identifier, row['name'], row['content'])
                except (ProjectError, OSError) as exc:
                    publication_error = str(exc)
            source = self._public(row)
            if publication_error:
                source['error'] = 'Original saved; reference unavailable: ' + publication_error
            return {'source': source, 'document': document}
