"""Bounded, no-follow source snapshots and explicitly reviewed integration.

Copies contain current regular-file bytes, including uncommitted edits. Private
runtime and credential paths never enter a worker workspace. Integration journals
are retained on failure; a partially applied integration is never replayed.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import difflib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import uuid

from .missions import MissionConflict, MissionError

MAX_FILES = 5000
MAX_ENTRIES = 10000
MAX_DIRS = 2000
MAX_BYTES = 128 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
EXCLUDED = {'.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__',
            '.pytest_cache', '.mypy_cache', '.ruff_cache', '.dream', '.codex', '.claude',
            '.aws', '.ssh', '.gnupg', 'credentials',
            'secrets', '.env', '.netrc', '.npmrc', '.pypirc', 'artifacts', 'build', 'dist',
            '.cache', '.next', 'coverage', '.coverage', 'htmlcov'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def relative(value):
    if not isinstance(value, str) or not value or '\x00' in value or '\\' in value:
        raise MissionError('Expected a relative workspace path.')
    p = PurePosixPath(value)
    if p.is_absolute() or any(x in ('', '.', '..') for x in value.split('/')):
        raise MissionError('Expected a relative workspace path.')
    if excluded(p.as_posix()):
        raise MissionError('Private runtime or credential paths are excluded.')
    return p.parts


def excluded(path):
    """Path-aware exclusions: runtime roots differ from package source names."""
    parts = PurePosixPath(path).parts
    if parts and parts[0].lower() in {'data', 'var', 'memory', 'sessions'}:
        return True
    for name in parts:
        lower = name.lower()
        if (lower in EXCLUDED or lower.startswith('.env.') or
                lower.endswith(('.pem', '.key', '.p12', '.pfx', '.sqlite', '.sqlite3', '.db')) or
                lower in ('credentials.json', 'auth.json', 'token.json', 'tokens.json')):
            return True
    return False


@contextmanager
def directory(path):
    absolute = Path(os.path.abspath(path))
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def parent_fd(root, path, *, create=False):
    parts = relative(path)
    fd = os.dup(root)
    try:
        for name in parts[:-1]:
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def read_file(root, path):
    with parent_fd(root, path) as (fd, name):
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            before = os.fstat(handle)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise MissionError('Only ordinary unlinked regular files may be copied.')
            if before.st_size > MAX_FILE_BYTES:
                raise MissionError('Workspace file exceeds the 8 MiB limit.')
            chunks, size = [], 0
            while chunk := os.read(handle, 65536):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise MissionError('Workspace file grew beyond its limit.')
                chunks.append(chunk)
            after = os.fstat(handle)
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise MissionConflict('Workspace changed while being read.')
            return b''.join(chunks), stat.S_IMODE(before.st_mode) & 0o777
        finally:
            os.close(handle)


def scan(workspace):
    """Return bounded content inventory and exclusions without following links."""
    records, skipped = {}, []
    total = 0
    entries, directories = 0, 0
    with directory(workspace) as root:
        def walk(fd, prefix='', depth=0):
            nonlocal total, entries, directories
            if depth > 32:
                raise MissionError('Workspace nesting exceeds 32 directories.')
            names = []
            with os.scandir(fd) as iterator:
                for entry in iterator:
                    entries += 1
                    if entries > MAX_ENTRIES:
                        raise MissionError('Workspace exceeds its entry limit.')
                    names.append(entry.name)
            for name in sorted(names):
                path = prefix + name
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if excluded(path):
                    skipped.append({'path': path, 'reason': 'private or generated'})
                elif stat.S_ISDIR(info.st_mode):
                    directories += 1
                    if directories > MAX_DIRS:
                        raise MissionError('Workspace exceeds its directory limit.')
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        walk(child, path + '/', depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    body, mode = read_file(root, path)
                    total += len(body)
                    records[path] = {'sha256': hashlib.sha256(body).hexdigest(), 'bytes': len(body), 'mode': mode}
                    if len(records) > MAX_FILES or total > MAX_BYTES:
                        raise MissionError('Workspace exceeds snapshot bounds: 5000 files / 128 MiB.')
                else:
                    skipped.append({'path': path, 'reason': 'symlink, hardlink or special file'})
                if len(skipped) > MAX_FILES:
                    raise MissionError('Too many excluded workspace entries.')
        walk(root)
    return {'files': records, 'source_digest': digest(records), 'bytes': total,
            'skipped': skipped, 'bounds': {'files': MAX_FILES, 'bytes': MAX_BYTES, 'file_bytes': MAX_FILE_BYTES, 'entries': MAX_ENTRIES, 'directories': MAX_DIRS}}


def snapshot(source, destination, expected_digest, *, archive=None):
    baseline = scan(source)
    if baseline['source_digest'] != expected_digest:
        raise MissionConflict('Source changed after preview. Review a new preview.')
    destination = Path(destination)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    if archive is not None:
        archive = Path(archive)
        archive.mkdir(mode=0o700, parents=True, exist_ok=False)
    with directory(source) as root, directory(destination) as target:
        for path, record in baseline['files'].items():
            body, mode = read_file(root, path)
            if hashlib.sha256(body).hexdigest() != record['sha256']:
                raise MissionConflict('Source changed during snapshot.')
            with parent_fd(target, path, create=True) as (fd, name):
                handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
                os.fchmod(handle, mode)
                with os.fdopen(handle, 'wb') as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
            if archive is not None:
                with directory(archive) as archive_fd, parent_fd(archive_fd, path, create=True) as (afd, name):
                    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=afd)
                    with os.fdopen(handle, 'wb') as stream:
                        stream.write(body)
                        stream.flush()
                        os.fsync(stream.fileno())
    if scan(source)['source_digest'] != expected_digest:
        raise MissionConflict('Source changed during snapshot.')
    if archive is not None:
        baseline['archive_workspace'] = str(archive)
    return baseline


def review(workspace, baseline):
    current = scan(workspace)
    changes = []
    for path in sorted(set(baseline['files']) | set(current['files'])):
        before, after = baseline['files'].get(path), current['files'].get(path)
        if before != after:
            item = {'path': path, 'before': before, 'after': after}
            archive = baseline.get('archive_workspace')
            if len(changes) >= 16:
                item['diff_notice'] = 'Diff preview limit reached; file metadata remains available.'
            elif archive or not before:
                old, new = b'', b''
                if before:
                    with directory(archive) as fd:
                        old, _ = read_file(fd, path)
                    if hashlib.sha256(old).hexdigest() != before['sha256']:
                        raise MissionConflict('Saved baseline bytes no longer match their digest.')
                if after:
                    with directory(workspace) as fd:
                        new, _ = read_file(fd, path)
                if max(len(old), len(new)) <= 65536 and b'\x00' not in old + new:
                    try:
                        item['diff'] = ''.join(difflib.unified_diff(old.decode('utf-8').splitlines(True), new.decode('utf-8').splitlines(True), fromfile='before/' + path, tofile='after/' + path))[:16384]
                        item['diff_truncated'] = len(item['diff']) == 16384
                    except UnicodeDecodeError:
                        item['diff_notice'] = 'Binary file; compare content hashes and byte counts.'
                else:
                    item['diff_notice'] = 'Binary or large file; compare content hashes and byte counts.'
            else:
                item['diff_notice'] = 'Original text archive is unavailable.'
            changes.append(item)
    result = {'changes': changes, 'source_digest': current['source_digest'], 'skipped': current['skipped']}
    result['review_sha256'] = digest(result)
    return result


def integrate(source, workspace, baseline, expected_review, journal_dir, allowed_paths, *, checked_digest=None):
    """Apply a pinned review, preserving originals in a durable private journal.

    Callers serialize this against their registry and require accepted managed
    receipts. A failure retains the journal and requires human reconciliation.
    """
    change = review(workspace, baseline)
    if checked_digest is not None:
        current = scan(workspace)
        # Match the runtime's sorted directory walk (files precede child directories).
        from .mission_execution import canonical_hash
        entries = []
        def ordered(prefix=''):
            direct = sorted((path, item) for path, item in current['files'].items() if path.rpartition('/')[0] == prefix.rstrip('/'))
            entries.extend([[path, item['mode'], item['sha256']] for path, item in direct])
            children = sorted({path[len(prefix):].split('/')[0] for path in current['files'] if path.startswith(prefix) and '/' in path[len(prefix):]})
            for child in children:
                ordered(prefix + child + '/')
        ordered()
        if canonical_hash(entries) != checked_digest or current['source_digest'] != change['source_digest']:
            raise MissionConflict('Reviewed output no longer matches the managed checked bytes.')
    if change['review_sha256'] != expected_review:
        raise MissionConflict('Changes differ from the reviewed diff.')
    if scan(source)['source_digest'] != baseline['source_digest']:
        raise MissionConflict('Original workspace diverged. Integration was not applied.')
    for item in change['changes']:
        if not any(item['path'] == p or item['path'].startswith(p.rstrip('/') + '/') for p in allowed_paths):
            raise MissionError('Changed file is outside the approved task paths: ' + item['path'])
    journal = Path(journal_dir)
    journal.mkdir(parents=True, mode=0o700, exist_ok=False)
    metadata = {'status': 'prepared', 'review': change, 'applied': []}
    def save():
        tmp = journal / 'journal.tmp'
        tmp.write_text(json.dumps(metadata), encoding='utf-8')
        with tmp.open('rb') as stream:
            os.fsync(stream.fileno())
        os.replace(tmp, journal / 'journal.json')
        with directory(journal) as fd:
            os.fsync(fd)
    with directory(source) as original, directory(workspace) as edited:
        staged = {}
        for i, item in enumerate(change['changes']):
            if item['before']:
                body, _ = read_file(original, item['path'])
                backup = journal / f'{i}.backup'
                with backup.open('xb') as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
            if item['after']:
                body, mode = read_file(edited, item['path'])
                if hashlib.sha256(body).hexdigest() != item['after']['sha256'] or mode != item['after']['mode']:
                    raise MissionConflict('Edited file changed during integration.')
                staged[item['path']] = body, mode
        save()
        for item in change['changes']:
            path = item['path']
            with parent_fd(original, path, create=bool(item['after'])) as (fd, name):
                if item['before']:
                    body, current_mode = read_file(original, path)
                    if hashlib.sha256(body).hexdigest() != item['before']['sha256'] or current_mode != item['before']['mode']:
                        raise MissionConflict('Source changed during integration; inspect the saved journal.')
                elif os.path.lexists(f'/proc/self/fd/{fd}/{name}'):
                    raise MissionConflict('A new source file conflicts with integration.')
                if item['after']:
                    body, mode = staged[path]
                    temp = '.dream-integration-' + uuid.uuid4().hex
                    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode & 0o777, dir_fd=fd)
                    os.fchmod(handle, mode)
                    with os.fdopen(handle, 'wb') as stream:
                        stream.write(body)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                else:
                    os.unlink(name, dir_fd=fd)
                os.fsync(fd)
            metadata['applied'].append(path)
            save()
    metadata['status'] = 'integrated'
    save()
    return metadata
