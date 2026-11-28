"""Semantic tool suggestions over an already authorized catalog. Never executes."""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

MEMORY_INDEXES = 4
# DREAM-666: a search waits this long for a catalogue's index, then answers by word matching while the build
# carries on. A 200-tool build measured about 3 s; two stalled for minutes on a completely saturated machine.
BUILD_WAIT_SECONDS = 8.0
BUILD_CHUNK = 16
# DREAM-668: the query's own embedding gets what is left of that wait, and never less than this.
QUERY_WAIT_SECONDS = 2.0
_STOP = threading.Event()        # set at exit: builds stop between chunks and no new one starts
_LIVE = set()                    # build threads still running, joined briefly at exit
_SHARED = {}                     # index folder -> the process's one ToolRetriever for it
_SHARED_LOCK = threading.Lock()
_LIVE_LOCK = threading.Lock()   # guards _LIVE: the exit handler snapshots it, builds enter and leave it
# DREAM-654: the on-disk index. Dream's own files carry this prefix and suffix; nothing else in the folder is touched.
INDEX_PREFIX = 'tool-index-'
INDEX_SUFFIX = '.idx'
INDEX_FILES_KEPT = 8
INDEX_MAX_BYTES = 32 * 1024 * 1024
INDEX_HEADER_BYTES = 256
INDEX_NAME = re.compile(re.escape(INDEX_PREFIX) + r'[0-9a-f]{40}' + re.escape(INDEX_SUFFIX))
# DREAM-692: one vector per tool line, kept per pinned model, so a catalogue that differs from an earlier one by a
# few tools embeds only those (every Factory terminal, bot and helper has a tool list of its own).
ROWS_PREFIX = 'tool-rows-'
ROWS_NAME = re.compile(re.escape(ROWS_PREFIX) + r'[0-9a-f]{40}' + re.escape(INDEX_SUFFIX))
ROWS_KEPT = 4096                 # tool lines remembered per model; the least recently used go first
ROWS_FILES_KEPT = 4
KEY_BYTES = 20


def tool_text(function):
    """DREAM-664 (the owner's design): one tool as the embedding model reads it -- its one-liner, the same line the
    catalogue shows the model. Never the definition: a whole definition per tool, for about 200 tools, took a
    quarter of an hour of CPU on a conversation's first search. The tool's name travels as the title."""
    from .discovery import concise
    from .tool_one_liners import ONE_LINERS
    if not isinstance(function, dict):
        return ''
    name = function.get('name')
    written = ONE_LINERS.get(name) if isinstance(name, str) else None
    if isinstance(written, str) and written:
        return written
    return concise(function.get('description'))       # the catalogue's own normaliser, whatever the type


def fuse_ranks(keyword, semantic, limit=8):
    """Reciprocal-rank fusion, before truncation, with deterministic ties."""
    scores, order = {}, {}
    for ranking in (keyword, semantic):
        for rank, name in enumerate(dict.fromkeys(ranking), 1):
            order.setdefault(name, len(order))
            scores[name] = scores.get(name, 0.0) + 1.0 / (60 + rank)
    return sorted(scores, key=lambda name: (-scores[name], order[name]))[:limit]


class ToolRetriever:
    def __init__(self, index_dir=None):
        self._cache = OrderedDict()
        self._lock = threading.RLock()
        self._builds = {}                    # (catalogue key, model object) -> Event set when its build has finished
        self._queries = {}                   # model object -> its one query thread still running (DREAM-676)
        self._rows = {}                      # rows file -> OrderedDict(line key -> vector), least recently used first
        # Where a pinned embedding model's tool vectors are kept between conversations (None: memory only).
        self._index_dir = Path(index_dir) if index_dir else None

    # --- the saved index ---------------------------------------------------------------------------------------------

    def _index_file(self, key, embedder):
        """The file for this model and catalogue, or None when nothing may be kept: no folder, or a model that
        does not say its vectors are safe to keep and how wide they are."""
        if self._index_dir is None or getattr(embedder, 'persistent_index', False) is not True:
            return None                      # memory only: nothing else about the embedder is asked (as before)
        width = getattr(embedder, 'index_width', None)
        if type(width) is not int or width < 1:
            return None
        name = hashlib.sha256(json.dumps(['dream-tool-index-v3', *key, width]).encode()).hexdigest()[:40]
        return self._index_dir / f'{INDEX_PREFIX}{name}{INDEX_SUFFIX}'

    @staticmethod
    def _read_index(path, rows, width, np):
        """The saved vectors, or None for anything that is not a whole index of exactly this shape, written for
        exactly this file name (the caller rebuilds). Never follows a link, never waits on a pipe, never trusts a
        size the file declares, and always closes what it opened."""
        expected = rows * width * 4
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        except OSError:
            return None
        try:
            info = os.fstat(fd)              # before anything wraps it: a directory opens but cannot be read
            if (not stat.S_ISREG(info.st_mode) or info.st_size > INDEX_MAX_BYTES
                    or not expected < info.st_size <= expected + INDEX_HEADER_BYTES):
                return None
            raw, want = b'', expected + INDEX_HEADER_BYTES + 1
            while len(raw) < want:
                piece = os.read(fd, want - len(raw))
                if not piece:
                    break
                raw += piece
        except OSError:
            return None
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        head, newline, payload = raw.partition(b'\n')
        if not newline or len(head) >= INDEX_HEADER_BYTES or len(payload) != expected:
            return None
        try:
            header = json.loads(head.decode('ascii'))
        except (ValueError, UnicodeError):
            return None
        if (not isinstance(header, dict) or header.get('rows') != rows or header.get('width') != width
                or header.get('name') != path.name                      # built for this model and catalogue
                or header.get('sha256') != hashlib.sha256(payload).hexdigest()):
            return None
        matrix = np.frombuffer(payload, dtype='<f4').reshape(rows, width).astype('float32', copy=True)
        if not bool(np.isfinite(matrix).all()):
            return None
        lengths = np.linalg.norm(matrix, axis=1)                          # the model's rows are unit length
        return matrix if bool((np.abs(lengths - 1.0) < 1e-3).all()) else None

    def _write_index(self, path, matrix):
        """Best effort: a failed save costs the next conversation one more embedding pass, nothing else."""
        scratch = None
        try:
            if matrix.shape[0] * matrix.shape[1] * 4 + INDEX_HEADER_BYTES > INDEX_MAX_BYTES:
                return                       # the reader would refuse it: never publish what cannot be read back
            payload = matrix.astype('<f4', copy=False).tobytes()
            head = json.dumps({'rows': int(matrix.shape[0]), 'width': int(matrix.shape[1]), 'name': path.name,
                               'sha256': hashlib.sha256(payload).hexdigest()}).encode('ascii')
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, scratch = tempfile.mkstemp(prefix=INDEX_PREFIX, suffix='.tmp', dir=path.parent)
            with os.fdopen(fd, 'wb') as out:
                out.write(head + b'\n' + payload)
            os.replace(scratch, path)
            scratch = None
            self._prune(path.parent)
        except OSError:
            pass
        finally:
            if scratch is not None:
                with contextlib.suppress(OSError):
                    os.unlink(scratch)

    @staticmethod
    def _prune(folder):
        def age(entry):
            try:
                return entry.lstat().st_mtime
            except OSError:
                return 0.0
        # exactly the names _index_file makes; a file that merely starts the same way is someone else's
        mine = sorted((entry for entry in folder.glob(INDEX_PREFIX + '*' + INDEX_SUFFIX) if INDEX_NAME.fullmatch(entry.name)),
                      key=age, reverse=True)
        for stale in mine[INDEX_FILES_KEPT:]:
            with contextlib.suppress(OSError):
                stale.unlink()
        rows = sorted((entry for entry in folder.glob(ROWS_PREFIX + '*' + INDEX_SUFFIX) if ROWS_NAME.fullmatch(entry.name)),
                      key=age, reverse=True)
        for stale in rows[ROWS_FILES_KEPT:]:
            with contextlib.suppress(OSError):
                stale.unlink()
        for scratch in [*folder.glob(INDEX_PREFIX + '*.tmp'), *folder.glob(ROWS_PREFIX + '*.tmp')]:   # a process died mid-write
            if time.time() - age(scratch) > 86400:
                with contextlib.suppress(OSError):
                    scratch.unlink()

    # --- one vector per tool line (DREAM-692) ------------------------------------------------------------------------

    def _rows_file(self, embedder):
        """The file of this model's remembered tool lines, or None under the same rule as `_index_file`."""
        if self._index_dir is None or getattr(embedder, 'persistent_index', False) is not True:
            return None
        width = getattr(embedder, 'index_width', None)
        if type(width) is not int or width < 1:
            return None
        name = hashlib.sha256(json.dumps(['dream-tool-rows-v1', embedder.fingerprint, width]).encode()).hexdigest()[:40]
        return self._index_dir / f'{ROWS_PREFIX}{name}{INDEX_SUFFIX}'

    @staticmethod
    def _usable(part, width, np):
        """Rows this file may hold and hand back: this width, finite, unit length (as the saved index requires)."""
        return bool(part.ndim == 2 and part.shape[1] == width and np.isfinite(part).all()
                    and (np.abs(np.linalg.norm(part, axis=1) - 1.0) < 1e-3).all())

    @classmethod
    def _read_rows(cls, path, width, np):
        """The remembered lines, least recently used first; empty for anything that is not a whole rows file of
        exactly this shape written for exactly this name. Read with the saved index's care: no link, no pipe, a
        bounded size, the digest of what was read."""
        rows, record = OrderedDict(), KEY_BYTES + width * 4
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        except OSError:
            return rows
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > INDEX_MAX_BYTES:
                return rows
            raw = b''
            while len(raw) <= INDEX_MAX_BYTES:
                piece = os.read(fd, 1 << 20)
                if not piece:
                    break
                raw += piece
        except OSError:
            return rows
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        head, newline, payload = raw.partition(b'\n')
        if not newline or len(head) >= INDEX_HEADER_BYTES or not payload or len(payload) % record:
            return rows
        count = len(payload) // record
        try:
            header = json.loads(head.decode('ascii'))
        except (ValueError, UnicodeError):
            return rows
        if (not isinstance(header, dict) or header.get('rows') != count or header.get('width') != width
                or count > ROWS_KEPT or header.get('name') != path.name
                or header.get('sha256') != hashlib.sha256(payload).hexdigest()):
            return rows
        matrix = np.frombuffer(payload[count * KEY_BYTES:], dtype='<f4').reshape(count, width).astype('float32', copy=True)
        if not cls._usable(matrix, width, np):
            return rows
        for index in range(count):
            rows[payload[index * KEY_BYTES:(index + 1) * KEY_BYTES]] = matrix[index]
        return rows if len(rows) == count else OrderedDict()             # a repeated key: not a file this code wrote

    def _write_rows(self, path, rows, width, np):
        """Best effort, whole or not at all: a failed save costs a later build some embedding, nothing else."""
        scratch = None
        try:
            items = list(rows.items())[-ROWS_KEPT:]
            if not items:
                return
            payload = b''.join(key for key, _ in items) + np.stack([vector for _, vector in items]).astype('<f4').tobytes()
            if len(payload) + INDEX_HEADER_BYTES > INDEX_MAX_BYTES:
                return                       # the reader would refuse it
            head = json.dumps({'rows': len(items), 'width': width, 'name': path.name,
                               'sha256': hashlib.sha256(payload).hexdigest()}).encode('ascii')
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, scratch = tempfile.mkstemp(prefix=ROWS_PREFIX, suffix='.tmp', dir=path.parent)
            with os.fdopen(fd, 'wb') as out:
                out.write(head + b'\n' + payload)
            os.replace(scratch, path)
            scratch = None
            self._prune(path.parent)
        except (OSError, ValueError):
            pass
        finally:
            if scratch is not None:
                with contextlib.suppress(OSError):
                    os.unlink(scratch)

    def _embed_some(self, pairs, embedder, np, width):
        """Vectors for as many of `pairs`, in order, as the model gives before it fails or Dream is closing; and
        whether its rows can be kept at all (False: another width than it declared, or rows not of unit length)."""
        done = []
        for start in range(0, len(pairs), BUILD_CHUNK):
            if _STOP.is_set():
                break
            chunk = pairs[start:start + BUILD_CHUNK]
            vectors = embedder.embed_documents([text for _, text in chunk], titles=[name for name, _ in chunk])
            if vectors is None:
                break
            part = np.asarray(vectors, dtype='float32')
            if part.ndim != 2 or part.shape[0] != len(chunk):
                break
            if not self._usable(part, width, np):
                return done, False
            done.extend(part)
        return done, True

    def _vectors(self, pairs, embedder, np):
        """The catalogue's matrix. With a pinned model, only the lines it has not embedded before go to it, and
        what it embeds is remembered at once, even when the build is cut off. Otherwise the plain build."""
        path = self._rows_file(embedder)
        if path is None:
            return self._embed(pairs, embedder, np, _STOP)
        width = embedder.index_width
        with self._lock:
            rows = self._rows.get(path)
        if rows is None:
            loaded = self._read_rows(path, width, np)                      # the disk read is outside the lock
            with self._lock:
                rows = self._rows.setdefault(path, loaded)
        keys = [hashlib.sha256(json.dumps(pair).encode()).digest()[:KEY_BYTES] for pair in pairs]
        with self._lock:
            have = {key: rows[key] for key in keys if key in rows}
        todo = [(key, pair) for key, pair in dict(zip(keys, pairs)).items() if key not in have]
        fresh, keepable = self._embed_some([pair for _, pair in todo], embedder, np, width) if todo else ([], True)
        if not keepable:
            # Rows this file could not hold or hand back: the plain build, in memory only, as before DREAM-692.
            return self._embed(pairs, embedder, np, _STOP)
        for (key, _), vector in zip(todo, fresh):
            have[key] = vector
        with self._lock:
            for key in dict.fromkeys(keys):
                if key in have:
                    rows[key] = have[key]
                    rows.move_to_end(key)
            while len(rows) > ROWS_KEPT:
                rows.popitem(last=False)
            snapshot = OrderedDict(rows) if fresh else None
        if snapshot is not None:
            self._write_rows(path, snapshot, width, np)
        if len(fresh) < len(todo):
            return None
        return np.stack([have[key] for key in keys])

    # --- ranking -----------------------------------------------------------------------------------------------------

    def _remember(self, key, matrix):
        self._cache[key] = matrix
        self._cache.move_to_end(key)
        while len(self._cache) > MEMORY_INDEXES:
            self._cache.popitem(last=False)

    @staticmethod
    def _embed(pairs, embedder, np, stop=None):
        """Vectors for (name, one-liner) pairs, a few at a time; None when the model fails or `stop` is set."""
        parts = []
        for start in range(0, len(pairs), BUILD_CHUNK):       # the model's lock is free between chunks (memory recall)
            if stop is not None and stop.is_set():
                return None
            chunk = pairs[start:start + BUILD_CHUNK]
            vectors = embedder.embed_documents([text for _, text in chunk], titles=[name for name, _ in chunk])
            if vectors is None:
                return None
            part = np.asarray(vectors, dtype='float32')
            if part.ndim != 2 or part.shape[0] != len(chunk) or (parts and part.shape[1] != parts[0].shape[1]):
                return None
            parts.append(part)
        matrix = np.concatenate(parts)
        if matrix.shape[0] != len(pairs) or not np.isfinite(matrix).all():
            return None
        return matrix

    def _build(self, key, pairs, embedder, done):
        """Runs on the build thread: read the saved index, or embed and save; remember. The disk read is here, not
        under the caller's lock or outside its time limit (DREAM-676). Whatever happens, the waiting search is released."""
        try:
            import numpy as np
            saved = self._index_file(key, embedder)
            matrix = self._read_index(saved, len(pairs), embedder.index_width, np) if saved is not None else None
            if matrix is None:
                matrix = self._vectors(pairs, embedder, np)
                if matrix is not None and saved is not None and matrix.shape[1] == embedder.index_width:
                    self._write_index(saved, matrix)
            if matrix is not None:
                with self._lock:
                    self._remember(key, matrix)
        except Exception:
            pass
        finally:
            with self._lock:
                self._builds.pop((key, id(embedder)), None)
            done.set()
            with _LIVE_LOCK:
                _LIVE.discard(threading.current_thread())

    def _matrix(self, key, pairs, embedder, np, wait):
        """The catalogue's vectors: from memory, or from a build (disk, else the model) this waits on for at most
        `wait` seconds. None when they are not ready yet (the build carries on) or could not be made. The lock is
        held for dictionary work only."""
        with self._lock:
            matrix = self._cache.get(key)
            if matrix is not None:
                self._cache.move_to_end(key)
                return matrix
            job = (key, id(embedder))            # per model object: a stuck one does not hold up a healthy one
            done = self._builds.get(job)
            if done is None:
                if _STOP.is_set():
                    return None                  # the process is closing: no new work
                done = threading.Event()
                worker = threading.Thread(target=self._build, args=(key, pairs, embedder, done),
                                          name='dream-tool-index', daemon=True)
                try:
                    worker.start()
                except Exception:                # no thread to be had: nothing is registered, nobody waits on it
                    return None
                self._builds[job] = done         # the worker cannot finish before this: its last step needs our lock
                with _LIVE_LOCK:
                    _LIVE.add(worker)
        done.wait(wait)
        with self._lock:
            matrix = self._cache.get(key)
            if matrix is not None:
                self._cache.move_to_end(key)
            return matrix

    def _query(self, embedder, query, seconds):
        """The query's vector, or None when the model does not give one within `seconds` (it may be held by a build
        or by memory recall), or when an earlier query is still waiting on it: one at a time per model, so stuck
        searches never pile up threads behind the model's lock (DREAM-676)."""
        box, done = [], threading.Event()

        def work():
            try:
                if not _STOP.is_set():
                    box.append(embedder.embed_query(query))
            except Exception:
                pass
            finally:
                done.set()
        with self._lock:
            for ident in [ident for ident, worker in self._queries.items() if not worker.is_alive()]:
                del self._queries[ident]
            if id(embedder) in self._queries:
                return None
            worker = threading.Thread(target=work, name='dream-tool-query', daemon=True)
            try:
                worker.start()
            except Exception:
                return None
            self._queries[id(embedder)] = worker
        done.wait(seconds)
        return box[0] if box else None

    def rank(self, schemas, query, embedder, limit=8, wait=None):
        """Return schema suggestions, or None when the optional model is unavailable, the catalogue's index is still
        being built, or the model does not answer in time (DREAM-666, DREAM-668: the caller keeps word matching, and
        a build carries on for the next search).

        The caller supplies only enabled, in-scope tools. Cache identity includes
        the complete catalog so edits, removals and scope switches invalidate it.
        """
        if not schemas or not query.strip() or limit <= 0 or embedder is None:
            return None
        try:
            import numpy as np
            # The catalogue is what the model reads of it, in order: a change elsewhere in a definition is not one.
            # The same immutable pairs give the identity and go to the build thread.
            pairs = tuple((s['function']['name'], tool_text(s['function'])) for s in schemas)
            signature = hashlib.sha256(json.dumps(pairs).encode()).hexdigest()
            key = (embedder.fingerprint, signature)
            if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
                wait = BUILD_WAIT_SECONDS
            started = time.monotonic()
            matrix = self._matrix(key, pairs, embedder, np, wait)
            if matrix is None:
                return None
            vector = self._query(embedder, query, max(QUERY_WAIT_SECONDS, wait - (time.monotonic() - started)))
            if vector is None:
                return None
            vector = np.asarray(vector, dtype='float32')
            if vector.shape != (matrix.shape[1],) or not np.isfinite(vector).all():
                return None
            scores = matrix @ vector
            order = sorted(range(len(schemas)), key=lambda i: (-float(scores[i]), i))
            return [schemas[i] for i in order[:limit]]
        except Exception:
            return None


def shared_retriever(index_dir=None):
    """DREAM-668: the process's one retriever for an index folder, so every conversation object shares its builds
    and its in-memory indexes instead of starting its own."""
    key = str(index_dir) if index_dir else ''
    with _SHARED_LOCK:
        found = _SHARED.get(key)
        if found is None:
            found = _SHARED[key] = ToolRetriever(index_dir=index_dir)
        return found


def _shutdown(seconds=3.0):
    """At exit: no new builds, running ones stop between chunks, and each is given a moment to leave the model."""
    _STOP.set()
    deadline = time.monotonic() + seconds
    with _LIVE_LOCK:
        workers = list(_LIVE)
    for worker in workers:
        try:
            worker.join(max(0.0, deadline - time.monotonic()))
        except RuntimeError:
            pass


atexit.register(_shutdown)
