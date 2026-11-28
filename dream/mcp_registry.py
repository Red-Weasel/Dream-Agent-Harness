"""Host-only MCP source identity and bounded atomic configuration publication."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import time
import threading

from . import mcp_limits as limits
from .settings_paths import require_resolved_path
from .projects.workspace import _directory

LOCK_TIMEOUT = 2.0
_FIELDS = ('name', 'command', 'args', 'env', 'inherit_env', 'transport', 'url', 'headers',
           'connection_id', 'revision', 'credential_ref', 'oauth_ref')
_PUBLICATION_SEAL = object()


class RegistryError(ValueError):
    pass


class PublicationUncertain(RegistryError):
    """The new credential must be retained because publication may have happened."""


def effective(spec):
    from .mcp_client import parse_config_document
    rows, warnings = parse_config_document({'servers': [{k: v for k, v in spec.items() if k in _FIELDS}]})
    if warnings or len(rows) != 1:
        raise RegistryError('Connection configuration is invalid.')
    return rows[0]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                                     allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class Origin:
    path: str
    canonical: str
    generation: tuple
    content: str
    entry: str


class PublicationResult(dict):
    """Private committed source proof; JSON serialization exposes only the dict."""
    def __init__(self, value, origin):
        super().__init__(value)
        self._origin, self._seal = origin, _PUBLICATION_SEAL


def published_origin(result):
    if (not isinstance(result, PublicationResult) or result._seal is not _PUBLICATION_SEAL
            or not isinstance(result._origin, Origin)):
        raise RegistryError('Authorization publication could not be confirmed.')
    return result._origin


class BoundConfig(dict):
    """Origin is an in-memory attribute, never a JSON authority field."""
    def __init__(self, value, origin, *, valid=True):
        super().__init__(value)
        self._origin = origin
        self._origin_valid = valid

    def __getitem__(self, key):
        if key == 'revision':
            return revision(self)
        if key not in self and key == 'connection_id':
            return self._origin.entry[:32]
        return super().__getitem__(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default


def read_document(path):
    path = Path(os.path.abspath(require_resolved_path(path, "DREAM_MCP_CONFIG")))
    # O_NONBLOCK avoids waiting forever on a FIFO substituted for configuration.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limits.MAX_CONFIG_BYTES:
            raise RegistryError('MCP configuration is not a bounded regular file.')
        with os.fdopen(fd, 'rb', closefd=False) as source:
            raw = source.read(limits.MAX_CONFIG_BYTES + 1)
            after = os.fstat(fd)
    finally:
        os.close(fd)
    generation = lambda s: (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size)
    if generation(before) != generation(after) or generation(after) != generation(os.stat(path)):
        raise RegistryError('MCP configuration changed while reading.')
    data = limits.decode_json(raw, limits.MAX_CONFIG_BYTES)
    return data, Origin(str(path), str(path.resolve()), generation(after), hashlib.sha256(raw).hexdigest(), '')


def bind_config(spec, origin):
    from dataclasses import replace
    return BoundConfig(spec, replace(origin, entry=digest(effective(spec))))


class OwnConfig(dict):
    """A server entry Dream itself made in code: its sandboxed live Blender (DREAM-109, DREAM-617).

    The name "blender" is refused to every configured server, because that server's tools run without
    approval. Dream's own entry has to pass that rule, and nothing IN an entry may say so: entries from
    settings files, plugins, apps and bots are plain data. Only this type says so, and only code makes it."""


def copy_config_origin(source, target):
    if isinstance(source, OwnConfig):
        # Carried across the copies the toggles make, and only while it is still the entry Dream made.
        same = all(source.get(key) == target.get(key) for key in ('name', 'command', 'args', 'env'))
        return OwnConfig(target) if same else dict(target)
    if not isinstance(source, BoundConfig):
        return dict(target)
    try:
        valid = source._origin_valid and digest(effective(target)) == source._origin.entry
    except (ValueError, TypeError):
        valid = False
    return BoundConfig(target, source._origin, valid=valid)


def _current(bound):
    if not isinstance(bound, BoundConfig) or not bound._origin_valid:
        return False
    try:
        origin = bound._origin
        if digest(effective(bound)) != origin.entry:
            return False
        data, latest = read_document(origin.path)
        if (latest.canonical, latest.generation, latest.content) != (origin.canonical, origin.generation, origin.content):
            return False
        return any(digest(effective(row)) == origin.entry for row in data.get('servers', []) if isinstance(row, dict))
    except (OSError, ValueError, TypeError):
        return False


async def check_current(bound):
    return await asyncio.to_thread(_current, bound)


def revision(spec):
    if isinstance(spec, BoundConfig):
        return digest({'entry': spec._origin.entry, 'generation': spec._origin.generation,
                       'source': spec._origin.canonical, 'content': spec._origin.content})
    return digest(effective(spec))


def acquire_lock(fd, cancelled=None, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        if cancelled is not None and cancelled.is_set():
            raise asyncio.CancelledError
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RegistryError('Connection settings are busy. Retry shortly.') from None
            time.sleep(min(.025, max(0, deadline - time.monotonic())))


def publish(path, transform, *, cancelled=None, write=True, guard=None):
    """Run in a worker thread. No network or keyring operations under this lock."""
    from .mcp_client import parse_config_document
    path = require_resolved_path(path, "DREAM_MCP_CONFIG")
    deadline = time.monotonic() + LOCK_TIMEOUT
    try:
        with _directory(path.parent, create=True) as directory:
            lock = os.open('.bots-mcp.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600, dir_fd=directory)
            try:
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    raise RegistryError('Connection settings cannot be locked safely.')
                acquire_lock(lock, cancelled, deadline)
                if cancelled is not None and cancelled.is_set():
                    raise asyncio.CancelledError
                from .bots.apps import _raw_at
                document = _raw_at(directory, path.name)
                if guard is not None and guard() is not True:
                    raise RegistryError('Connection changed or authorization stopped before publication.')
                prior_refs = {row.get('credential_ref') for row in document['servers'] if isinstance(row, dict)}
                from .extensions import transaction_boundary
                with transaction_boundary(cancelled, deadline):
                    result = transform(document)
                if not write:
                    return result
                staged_refs = {row.get('credential_ref') for row in document['servers'] if isinstance(row, dict)} - prior_refs - {None}
                _, warnings = parse_config_document(document)
                if warnings:
                    raise RegistryError('Connection configuration is invalid; existing settings were preserved.')
                payload = limits.encode_json(document, limits.MAX_CONFIG_BYTES)
                temporary = '.bots-mcp-' + secrets.token_hex(12)
                try:
                    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
                    with os.fdopen(fd, 'wb') as output:
                        output.write(payload)
                        output.flush()
                        os.fsync(output.fileno())
                        written = os.fstat(output.fileno())
                    if cancelled is not None and cancelled.is_set():
                        raise asyncio.CancelledError
                    if guard is not None and guard() is not True:
                        raise RegistryError('Connection changed or authorization stopped before publication.')
                    try:
                        os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
                        os.fsync(directory)
                    except OSError:
                        # replace may have succeeded before a directory fsync or
                        # wrapper failed. Never retire a now-published secret.
                        try:
                            actual = _raw_at(directory, path.name)
                        except (OSError, ValueError):
                            raise PublicationUncertain('Publication could not be confirmed. The staged credential was retained; reload settings before retrying.') from None
                        if actual != document:
                            actual_refs = {row.get('credential_ref') for row in actual['servers'] if isinstance(row, dict)}
                            if staged_refs & actual_refs:
                                raise PublicationUncertain('Settings changed after publication. The published credential was retained; reload before retrying.') from None
                            raise
                        result['cleanup_warning'] = 'Settings were published, but disk durability could not be confirmed. Reload before retrying.'
                    if guard is not None:
                        try:
                            actual, committed = read_document(path)
                            own = (written.st_dev, written.st_ino, written.st_mtime_ns, written.st_size)
                            observed = (committed.generation[0], committed.generation[1],
                                        committed.generation[2], committed.generation[4])
                            if actual != document or observed != own:
                                raise ValueError
                        except (OSError, ValueError):
                            raise PublicationUncertain('Authorization settings changed during publication. Reload before retrying.') from None
                        result = PublicationResult(result, committed)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                return result
            finally:
                os.close(lock)
    except OSError:
        raise RegistryError('Connection settings could not be saved safely.') from None


async def publish_async(path, transform, *, write=True, guard=None):
    cancel_event = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(publish, path, transform, cancelled=cancel_event, write=write, guard=guard))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            cancel_event.set()
    # Caller must reconcile the committed result before propagating cancellation.
    return task.result(), cancelled


async def snapshot_connection(identifier, expected_revision):
    from .bots.apps import snapshot_connection as snapshot
    return await snapshot(identifier, expected_revision)
