"""Bounded Git inspection for the UI. Never invokes a model or worktree filters."""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
from pathlib import Path
import stat
import time

MAX_FILE = 128 * 1024
MAX_OUTPUT = 192 * 1024
MAX_FILES = 3000
MAX_SCAN_BYTES = 24 * 1024 * 1024
_GIT_LIMIT = 2 * 1024 * 1024


class GitReadError(ValueError):
    def __init__(self, message: str, returncode: int | None = None):
        super().__init__(message)
        self.returncode = returncode


async def _git(root: Path, *args: str, limit: int = _GIT_LIMIT) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    command = ['git', '--no-pager', '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
               '-c', 'protocol.allow=never', '-c', 'submodule.recurse=false', *args]
    proc = await asyncio.create_subprocess_exec(*command, cwd=root, env=env,
                                               stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(5):
            chunks, size = [], 0
            while chunk := await proc.stdout.read(min(65536, limit + 1 - size)):
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    raise GitReadError('Git output exceeds the inspection limit.')
            code = await proc.wait()
            if code:
                raise GitReadError('Git could not read this workspace.', code)
            return b''.join(chunks)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def _regular(root_fd: int, path: str) -> tuple[bytes | None, str, str]:
    """Read using directory descriptors. Neither final nor parent links are followed."""
    parts = path.split('/')
    if any(p in ('', '.', '..') for p in parts):
        return None, '', 'Unsafe path omitted.'
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        target = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        try:
            info = os.fstat(target)
            if not stat.S_ISREG(info.st_mode):
                return None, '', 'Special file contents are not read.'
            mode = '100755' if info.st_mode & stat.S_IXUSR else '100644'
            if info.st_size > MAX_FILE:
                return None, mode, 'File exceeds the 128 KiB preview limit.'
            data = os.read(target, MAX_FILE + 1)
            if len(data) > MAX_FILE:
                return None, mode, 'File exceeds the 128 KiB preview limit.'
            return data, mode, ''
        finally:
            os.close(target)
    except FileNotFoundError:
        return b'', '', 'deleted'
    except OSError:
        return None, '', 'Unreadable file or symbolic link. Contents are not read.'
    finally:
        os.close(fd)


def _patch(path: str, before: bytes, after: bytes) -> tuple[str, str]:
    if b'\0' in before or b'\0' in after:
        return '', 'Binary file. Text preview is unavailable.'
    try:
        old, new = before.decode('utf-8'), after.decode('utf-8')
    except UnicodeDecodeError:
        return '', 'Non-UTF-8 file. Text preview is unavailable.'
    lines = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                 fromfile='a/' + path, tofile='b/' + path, n=3)
    # Preserve separate display lines when the input has no trailing newline.
    output, size = [], 0
    for line in lines:
        if not line.endswith('\n'):
            line += '\n\\ No newline at end of file\n'
        output.append(line)
        size += len(line.encode('utf-8'))
        if size >= 24000:
            return ''.join(output)[:24000], 'Diff preview was truncated.'
    return ''.join(output), ''


async def snapshot(workspace: str | Path) -> dict:
    async with asyncio.timeout(12):
        return await _snapshot(workspace)


async def _snapshot(workspace: str | Path) -> dict:
    """Return staged, unstaged and untracked entries. Poll only while visible."""
    result = {'is_git': False, 'files': [], 'warnings': [], 'truncated': False,
              'checked_at': time.time(), 'counts': {'staged': 0, 'unstaged': 0, 'untracked': 0}}
    root = Path(workspace).resolve()
    try:
        repo = (await _git(root, 'rev-parse', '--show-toplevel')).decode().strip()
    except (GitReadError, FileNotFoundError):
        return result
    # Inspect the actual repository root; never interpolate names into a shell.
    root = Path(repo)
    result['is_git'] = True
    result['repository'] = root.name
    index = {}
    for record in (await _git(root, 'ls-files', '--stage', '-z')).split(b'\0'):
        if not record:
            continue
        meta, path = record.split(b'\t', 1)
        mode, oid, stage = meta.decode('ascii').split()
        name = os.fsdecode(path)
        if stage != '0':
            index[name] = (mode, oid, 'conflict')
        elif name not in index or index[name][2] != 'conflict':
            index[name] = (mode, oid, '')
    head = {}
    try:
        records = await _git(root, 'ls-tree', '-r', '-z', 'HEAD')
    except GitReadError:
        # An unborn branch has an index but no HEAD. Other failures must not
        # silently make every tracked file appear newly added.
        try:
            await _git(root, 'rev-parse', '--verify', '--quiet', 'HEAD')
        except GitReadError as error:
            if error.returncode != 1:
                raise GitReadError('Unable to inspect HEAD.') from error
            ref = (await _git(root, 'symbolic-ref', '-q', 'HEAD')).decode().strip()
            try:
                await _git(root, 'show-ref', '--verify', '--quiet', ref)
            except GitReadError as missing:
                if missing.returncode != 1:
                    raise GitReadError('Unable to inspect HEAD.') from missing
                records = b''
            else:
                raise GitReadError('Unable to inspect HEAD.')
        else:
            raise GitReadError('Unable to inspect HEAD.') from None
    for record in records.split(b'\0'):
        if record:
            meta, path = record.split(b'\t', 1)
            mode, kind, oid = meta.decode('ascii').split()
            head[os.fsdecode(path)] = (mode, oid, '')
    names = sorted(set(index) | set(head))
    if len(names) > MAX_FILES:
        result['warnings'].append('Only the first 3,000 tracked paths were inspected.')
        result['truncated'] = True
    cache, scan_bytes, output_bytes = {}, 0, 0
    async def blob(oid):
        if len(result['files']) >= 300 or output_bytes >= MAX_OUTPUT:
            return None
        if oid not in cache:
            size = int(await _git(root, 'cat-file', '-s', oid, limit=100))
            cache[oid] = None if size > MAX_FILE else await _git(root, 'cat-file', 'blob', oid, limit=MAX_FILE)
        return cache[oid]
    def add(path, area, change, before=None, after=None, note=''):
        nonlocal output_bytes
        result['counts'][area] += 1
        if len(result['files']) >= 300 or output_bytes >= MAX_OUTPUT:
            result['truncated'] = True
            return
        path = path.encode('utf-8', 'replace').decode('utf-8')
        patch = ''
        if before is not None and after is not None:
            patch, patch_note = _patch(path, before, after)
            note = note or patch_note
        raw_patch = patch.encode('utf-8')
        remaining = max(0, MAX_OUTPUT - output_bytes)
        if len(raw_patch) > remaining:
            result['truncated'] = True
        patch = raw_patch[:remaining].decode('utf-8', 'ignore')
        output_bytes += len(patch.encode('utf-8'))
        result['files'].append({'path': path, 'area': area, 'change': change, 'patch': patch, 'note': note})
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for path in names[:MAX_FILES]:
            before, staged = head.get(path), index.get(path)
            if before != staged:
                special = any(v and v[0] not in ('100644', '100755') for v in (before, staged))
                a = b'' if before is None else None if special else await blob(before[1])
                b = b'' if staged is None else None if special else await blob(staged[1])
                note = 'Symbolic link or submodule. Contents are not read.' if special else ''
                if staged and staged[2]: note = 'Merge conflict. Resolve in your editor.'
                if a is None or b is None: note = note or 'File exceeds the 128 KiB preview limit.'
                add(path, 'staged', 'added' if before is None else 'deleted' if staged is None else 'modified', a, b, note)
            if staged is None:
                continue
            if staged[0] not in ('100644', '100755'):
                add(path, 'unstaged', 'uninspected', note='Symbolic link or submodule. Worktree contents are not read.')
                continue
            if scan_bytes >= MAX_SCAN_BYTES:
                result['truncated'] = True
                result['warnings'].append('Tracked-file scan reached its 24 MiB budget. Remaining paths were not inspected.')
                break
            work, mode, note = _regular(root_fd, path)
            scan_bytes += len(work) if work is not None else 0
            if work is None:
                add(path, 'unstaged', 'uninspected', note=note)
                continue
            digest = hashlib.sha256 if len(staged[1]) == 64 else hashlib.sha1
            oid = digest(b'blob ' + str(len(work)).encode() + b'\0' + work).hexdigest()
            if oid == staged[1] and mode == staged[0]:
                continue
            old = await blob(staged[1])
            if old is None:
                add(path, 'unstaged', 'uninspected', note='Index blob exceeds the preview limit.')
            elif work != old or mode != staged[0]:
                add(path, 'unstaged', 'deleted' if note == 'deleted' else 'modified', old, work,
                    'File mode changed.' if work == old else '')
    finally:
        os.close(root_fd)
    for record in (await _git(root, 'ls-files', '--others', '--exclude-standard', '-z')).split(b'\0'):
        if record:
            add(os.fsdecode(record), 'untracked', 'new', note='New file. Contents are not read until tracked by Git.')
    if result['truncated']:
        result['warnings'].append('This is a bounded preview, not a complete repository audit.')
    return result
