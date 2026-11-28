"""Owner-managed UTF-8 group references; no member receives a shared host path."""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import stat
from pathlib import Path

FILE_MAX = 128 * 1024
TOTAL_MAX = 512 * 1024
COUNT_MAX = 20
CONTEXT_MAX = 20_000
EXCERPT_MAX = 4_000
EXTENSIONS = {'.md', '.txt', '.csv', '.json'}


def _name(name):
    if (not isinstance(name, str) or not name or len(name) > 120 or name.startswith('.')
            or '/' in name or '\\' in name or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or Path(name).suffix.lower() not in EXTENSIONS):
        raise ValueError('Use a plain .md, .txt, .csv or .json filename of up to 120 characters.')
    return name


class GroupFiles:
    def __init__(self, root):
        self.root = Path(root)

    @contextlib.contextmanager
    def _folder(self, group_id, *, create=False):
        if not isinstance(group_id, str) or not re.fullmatch(r'[0-9a-f]{16}', group_id):
            raise ValueError('Invalid group identity.')
        opened = []
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened.append(fd)
            for name in ('.groups', group_id, 'files'):
                if create:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                opened.append(fd)
            # All callers, including other host instances, serialize limits and replacement.
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError('Group project files are unavailable or their folder is unsafe.') from exc
        finally:
            for fd in reversed(opened):
                os.close(fd)

    @staticmethod
    def _rows(fd):
        rows = []
        for name in sorted(os.listdir(fd)):
            # Interrupted temporary writes are never exposed as references.
            if name.startswith('.upload-'):
                continue
            _name(name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > FILE_MAX:
                raise ValueError('A group reference is unsafe or exceeds the file size limit.')
            rows.append({'name': name, 'size': info.st_size})
        if len(rows) > COUNT_MAX or sum(row['size'] for row in rows) > TOTAL_MAX:
            raise ValueError('Group files exceed the 20-file or 512 KiB group limit.')
        return rows

    @staticmethod
    def _read(fd, name):
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > FILE_MAX:
                raise ValueError('That group reference is unsafe or too large.')
            with os.fdopen(handle, 'rb', closefd=False) as stream:
                data = stream.read(FILE_MAX + 1)
            if len(data) > FILE_MAX:
                raise ValueError('A group reference can contain up to 128 KiB.')
            try:
                return data.decode('utf-8')
            except UnicodeDecodeError:
                raise ValueError('Group references must contain UTF-8 text.') from None
        finally:
            os.close(handle)

    def list(self, group_id):
        try:
            with self._folder(group_id) as fd:
                return self._rows(fd)
        except FileNotFoundError:
            return []

    def read(self, group_id, name):
        name = _name(name)
        try:
            with self._folder(group_id) as fd:
                return self._read(fd, name)
        except FileNotFoundError:
            raise ValueError('That group reference no longer exists.') from None

    def add(self, group_id, name, text):
        name = _name(name)
        if not isinstance(text, str) or '\x00' in text:
            raise ValueError('Group references must contain UTF-8 text without NUL characters.')
        try:
            data = text.encode('utf-8')
        except UnicodeEncodeError:
            raise ValueError('Group references must contain valid UTF-8 text.') from None
        if len(data) > FILE_MAX:
            raise ValueError('A group reference can contain up to 128 KiB.')
        with self._folder(group_id, create=True) as fd:
            rows = self._rows(fd)
            others = [row for row in rows if row['name'] != name]
            if len(others) >= COUNT_MAX or sum(row['size'] for row in others) + len(data) > TOTAL_MAX:
                raise ValueError('A group can hold up to 20 references and 512 KiB of text.')
            temp = '.upload-' + secrets.token_hex(12)
            handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(handle, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass
        return {'name': name, 'size': len(data)}

    def remove(self, group_id, name):
        name = _name(name)
        try:
            with self._folder(group_id) as fd:
                # Refuse links and nonregular files rather than touching their targets.
                self._read(fd, name)
                os.unlink(name, dir_fd=fd)
                os.fsync(fd)
        except FileNotFoundError:
            pass  # A retried removal is already successful.

    def context(self, group_id):
        """A single bounded snapshot, identical for every member in the round."""
        result = {'files': [], 'omitted': 0}
        remaining = CONTEXT_MAX
        try:
            with self._folder(group_id) as fd:
                rows = self._rows(fd)
                for row in rows:
                    if remaining <= 0:
                        result['omitted'] += 1
                        continue
                    text = self._read(fd, row['name'])
                    excerpt = text[:min(EXCERPT_MAX, remaining)]
                    result['files'].append({'name': row['name'], 'text': excerpt,
                                            'truncated': len(excerpt) < len(text)})
                    remaining -= len(excerpt)
        except FileNotFoundError:
            pass
        except ValueError:
            result['unavailable'] = True
        return result
