"""Host-observed fingerprints for the workspace files named in a gated build check."""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

MAX_FILES = 128
MAX_BYTES = 2 * 1024**3  # total per phase, including large media; no unbounded reads


def paths(raw: object) -> list[str]:
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        raise ValueError(f'files must be a list of at most {MAX_FILES} workspace-relative file paths.')
    keep = set()
    for name in raw:
        if (not isinstance(name, str) or len(name) > 1024 or not name or not name.isprintable()
                or '\\' in name or PureWindowsPath(name).drive
                or any(part in ('', '.', '..') for part in name.split('/'))):
            raise ValueError('files must use workspace-relative file paths without links, traversal or empty parts.')
        if name == 'PLAN.md' or name.startswith('.dream/plans/'):
            raise ValueError('Dream rewrites its plan as the gate runs; list the deliverables, not the plan file.')
        keep.add(name)
    return sorted(keep)


@contextmanager
def _directory(fd: int, parts: tuple[str, ...], *, track: bool = False):
    current = os.dup(fd)
    ancestors = []
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
            if track:
                ancestors.append(_directory_stamp(current))
        yield current, ancestors
    finally:
        os.close(current)


def _directory_stamp(fd: int) -> list[int]:
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino, info.st_ctime_ns]


def _stamp(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink]


def capture(workspace: Path | str, names: list[str]) -> dict:
    """Pin regular files without following links; reject concurrent writes observed during each read."""
    names = paths(names)
    root = Path(os.path.abspath(workspace))
    remaining = MAX_BYTES
    entries = {}
    anchor = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with _directory(anchor, root.parts[1:]) as (workspace_fd, _):
            workspace_stamp = _directory_stamp(workspace_fd)
            for name in names:
                *parents, leaf = name.split('/')
                try:
                    with _directory(workspace_fd, tuple(parents), track=True) as (parent, ancestors):
                        initial = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                        if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
                            raise ValueError('not a regular file with a single link')
                        if initial.st_size > remaining:
                            raise ValueError('the phase exceeds the 2 GiB total file limit')
                        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                        with os.fdopen(os.open(leaf, flags, dir_fd=parent), 'rb') as stream:
                            stamp = _stamp(initial)
                            if _stamp(os.fstat(stream.fileno())) != stamp:
                                raise ValueError('changed while opening')
                            digest = hashlib.sha256()
                            left = initial.st_size
                            while left:
                                chunk = stream.read(min(left, 1024**2))
                                if not chunk:
                                    raise ValueError('changed while hashing')
                                digest.update(chunk)
                                left -= len(chunk)
                            if (_stamp(os.fstat(stream.fileno())) != stamp
                                    or _stamp(os.stat(leaf, dir_fd=parent, follow_symlinks=False)) != stamp):
                                raise ValueError('changed while hashing')
                            # A directory can be renamed out and back while the verifier runs without
                            # touching the leaf at all. Compare ancestry at verdict time, not later reuse.
                            entries[name] = {'sha256': digest.hexdigest(), 'stamp': stamp,
                                             'ancestors': [workspace_stamp, *ancestors]}
                            remaining -= initial.st_size
                except (OSError, ValueError) as exc:
                    raise ValueError(f'Cannot fingerprint {name!r}: {exc}') from exc
    finally:
        os.close(anchor)
    return {'workspace': str(root), 'files': entries}


def mismatch(workspace: Path | str, saved: object, *, during_check: bool = False) -> str | None:
    """Why a manifest no longer represents the work, or None when still usable."""
    if not isinstance(saved, dict) or not isinstance(saved.get('files'), dict):
        return 'The earlier verifier has no file fingerprints.'
    if saved.get('workspace') != os.path.abspath(workspace):
        return 'The verifier checked a different workspace.'
    try:
        old = saved['files']
        current = capture(workspace, list(old))['files']
        for name, now in current.items():
            then = old[name]
            if not isinstance(then, dict) or not isinstance(then.get('stamp'), list) or len(then['stamp']) != 7:
                return f'The stored fingerprint for {name!r} cannot be read.'
            if (then.get('sha256') != now['sha256'] or then['stamp'][2] != now['stamp'][2]
                    or (during_check and then['stamp'] != now['stamp'])):
                return f'Checked file {name!r} changed.'
            if during_check and then.get('ancestors') != now['ancestors']:
                return f'A directory containing checked file {name!r} changed while verification was running.'
    except (OSError, ValueError) as exc:
        return str(exc)
    return None
