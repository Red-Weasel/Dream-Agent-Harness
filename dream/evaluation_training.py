"""Observe an explicitly selected training log without running or controlling training.

Only numeric metric fields leave this reader. A reported reward is training
telemetry, not independently verified evidence of improved harness quality.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import stat
import threading

from .mission_workspaces import directory

MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_LINE_BYTES = 64 * 1024
MAX_LINES_PER_POLL = 256
_METRICS = frozenset({'loss', 'reward', 'learning_rate', 'eval_success_rate', 'elapsed_seconds'})


def _pairs(items):
    value = {}
    for key, item in items:
        if key in value:
            raise ValueError('Duplicate metric fields.')
        value[key] = item
    return value


def _constant(_value):
    raise ValueError('Nonfinite JSON number.')


class TrainingLogMonitor:
    """Pinned, append-only JSONL observation; no subprocesses or model imports."""

    def __init__(self, workspace, path):
        self._lock = threading.RLock()
        if (not isinstance(path, str) or not path or len(path.encode()) > 1024
                or '\\' in path or any(ord(c) < 32 for c in path)):
            raise ValueError('Select a workspace-relative JSONL metrics file.')
        parts = path.split('/')
        if (len(parts) > 32 or any(not p or p in {'.', '..'} or p.startswith('.') for p in parts)
                or PurePosixPath(path).suffix.lower() not in {'.jsonl', '.ndjson'}):
            raise ValueError('Select a non-hidden workspace-relative JSONL metrics file.')
        self.workspace = Path(os.path.abspath(workspace))
        self.path = path
        self.parts = parts
        self._root_fd = None
        self._closed = False
        self._status = 'monitoring'
        self._reason = ''
        self._offset = 0
        self._line = 0
        self._total_points = 0
        self._ignored = 0
        self._last_step = -1
        self._digest = hashlib.sha256()
        with directory(self.workspace) as fd:
            self._root_identity = self._identity(os.fstat(fd))
            self._root_fd = os.dup(fd)
        try:
            with self._source() as stream:
                self._file_identity = self._identity(os.fstat(stream.fileno()))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _identity(info):
        return info.st_dev, info.st_ino

    @contextmanager
    def _source(self):
        current = os.stat(self.workspace, follow_symlinks=False)
        if not stat.S_ISDIR(current.st_mode) or self._identity(current) != self._root_identity:
            raise ValueError('The workspace identity changed; monitoring stopped.')
        parent = os.dup(self._root_fd)
        handle = None
        try:
            for part in self.parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = child
            handle = os.open(self.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('The metrics source must be a regular file with one link.')
            if info.st_size > MAX_LOG_BYTES:
                raise ValueError('The metrics source exceeds the 16 MiB monitoring limit.')
            stream = os.fdopen(handle, 'rb')
            handle = None
            with stream:
                yield stream
        finally:
            if handle is not None:
                os.close(handle)
            os.close(parent)

    def _record(self, row):
        if not isinstance(row, dict):
            raise ValueError('A metric record must be a JSON object.')
        if not any(key in row for key in _METRICS):
            return None
        step = row.get('step')
        if type(step) is not int or not 0 <= step <= 2**53 - 1 or step < self._last_step:
            raise ValueError('Metric steps must be nonnegative integers in nondecreasing order.')
        point = {'step': step}
        for key in sorted(_METRICS & row.keys()):
            value = row[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError('Metric values must be finite numbers.')
            if key in {'learning_rate', 'elapsed_seconds'} and value < 0:
                raise ValueError('A nonnegative metric contains a negative value.')
            if key == 'eval_success_rate' and not 0 <= value <= 1:
                raise ValueError('Evaluation success rate must be between zero and one.')
            point[key] = value
        self._last_step = step
        self._total_points += 1
        return point

    def _result(self, points):
        return {'status': self._status, 'reason': self._reason, 'points': points,
                'source': {'path': self.path, 'format': 'jsonl', 'bytes_read': self._offset,
                           'records_read': self._line, 'total_points': self._total_points,
                           'ignored_records': self._ignored, 'prefix_sha256': self._digest.hexdigest(),
                           'authority': 'Reported training telemetry; not independent outcome verification.'}}

    def _finish(self, status, reason=''):
        self._status, self._reason = status, reason
        if self._root_fd is not None:
            os.close(self._root_fd)
            self._root_fd = None

    def poll(self):
        with self._lock:
            return self._poll()

    def _poll(self):
        if self._status != 'monitoring':
            return self._result([])
        if self._closed:
            raise ValueError('This training monitor is closed.')
        points = []
        try:
            with self._source() as stream:
                info = os.fstat(stream.fileno())
                if self._identity(info) != self._file_identity or info.st_size < self._offset:
                    raise ValueError('The metrics file was replaced or truncated; start a new monitor.')
                prefix = hashlib.sha256()
                remaining = self._offset
                while remaining:
                    block = stream.read(min(64 * 1024, remaining))
                    if not block:
                        raise ValueError('Previously observed metrics changed.')
                    prefix.update(block)
                    remaining -= len(block)
                if prefix.digest() != self._digest.digest():
                    raise ValueError('Previously observed metrics changed; start a new monitor.')
                for _ in range(MAX_LINES_PER_POLL):
                    body = stream.readline(MAX_LINE_BYTES + 1)
                    if not body:
                        break
                    if len(body) > MAX_LINE_BYTES:
                        raise ValueError('A metrics record exceeds the 64 KiB line limit.')
                    if not body.endswith(b'\n'):
                        break  # Incomplete appended UTF-8/JSON waits for its newline.
                    row = json.loads(body.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_constant)
                    point = self._record(row)
                    if point is not None:
                        points.append(point)
                    else:
                        self._ignored += 1
                    self._digest.update(body)
                    self._offset += len(body)
                    self._line += 1
                    if row.get('event') in {'completed', 'failed'}:
                        failed = row['event'] == 'failed'
                        self._finish('failed' if failed else 'completed', 'The training log reports failure.' if failed else '')
                        break
        except (OSError, ValueError, UnicodeError, OverflowError):
            # Never echo file contents or exception strings from private sources.
            self._finish('failed', 'The training metrics source changed or contains an invalid bounded record near line '
                         + str(self._line + 1) + '. Inspect the selected JSONL file and start a new monitor.')
        return self._result(points)

    def close(self):
        with self._lock:
            self._closed = True
            if self._root_fd is not None:
                os.close(self._root_fd)
                self._root_fd = None
