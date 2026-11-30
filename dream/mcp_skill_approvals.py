"""Linux system-admin authority for exact remote MCP skill grants (DREAM-808).

The Dream process only reads. The independent administrator runs a reviewed,
root-owned copy of this standard-library-only file, never the workspace copy.
There is no approval socket, Studio route, or environment-configured trust root.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from urllib.parse import urlsplit

_STORE = Path('/var/lib/dream-skill-approvals')
_MAX_BYTES = 128 * 1024
_MAX_GRANTS = 64
_HEX = re.compile(r'[a-f0-9]{64}')
_STAMP = re.compile(r'[a-f0-9]{32}')
_APP = re.compile(r'[A-Za-z0-9_.-]{1,128}')
_SKILL = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')


@dataclass(frozen=True)
class ExactSkill:
    app: str
    endpoint: str
    connection: str
    skill: str
    manifest: str

    def reference(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(',', ':'))

    @classmethod
    def parse(cls, row):
        if not isinstance(row, dict) or set(row) != {'app', 'endpoint', 'connection', 'skill', 'manifest'}:
            raise ValueError('Expected an exact approval reference.')
        if (not all(isinstance(value, str) for value in row.values()) or not _APP.fullmatch(row['app'])
                or not _eligible_url(row['endpoint']) or not _HEX.fullmatch(row['connection'])
                or len(row['skill']) > 64 or not _SKILL.fullmatch(row['skill']) or not _HEX.fullmatch(row['manifest'])):
            raise ValueError('Invalid exact skill reference.')
        return cls(**row)


def _eligible_url(url: str) -> bool:
    if not url.isascii() or not 1 <= len(url) <= 512 or any(not 33 <= ord(c) <= 126 for c in url):
        return False
    if any(c in url for c in '?#\\\"\'<>'):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and bool(parsed.hostname) and '@' not in parsed.netloc
                and parsed.port != 0)
    except ValueError:
        return False


def anonymous_connection(source, wire) -> tuple[str, str] | None:
    """Only direct credential-free HTTPS. Never infer an account from an endpoint for other configurations."""
    if (sys.platform != 'linux' or wire.get('transport') != 'http' or wire.get('headers')
            or any(key in source for key in ('oauth_ref', 'credential_ref', '_dream_plugin'))):
        return None
    url = wire['url']
    if not _eligible_url(url) or not _APP.fullmatch(source['name']):
        return None
    origin = getattr(getattr(source, '_origin', None), 'canonical', None)
    digest = hashlib.sha256(json.dumps([origin, source.get('connection_id'), source['name'], url],
                                      ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()
    return url, digest


def _protected(info, uid):
    return info.st_uid == uid and not info.st_mode & 0o022


@contextmanager
def _directory(path: Path, uid: int):
    """Open each ancestor by descriptor; no symlinks or model-writable path components."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Invalid system approval directory.')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        if not _protected(os.fstat(fd), uid):
            raise ValueError('Unprotected system approval directory.')
        for name in path.parts[1:]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if not _protected(os.fstat(fd), uid):
                raise ValueError('Unprotected system approval directory.')
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, uid: int, system_uid: int, *, missing_ok=True) -> dict[ExactSkill, str]:
    try:
        fd = os.open(f'{uid}.json', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or not _protected(info, system_uid) or info.st_nlink != 1
                or info.st_size > _MAX_BYTES):
            raise ValueError('Unprotected system approval file.')
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError('Oversized system approval file.')
    rows = json.loads(raw)
    if (not isinstance(rows, dict) or set(rows) != {'version', 'uid', 'grants'} or rows['version'] != 1
            or type(rows['uid']) is not int or rows['uid'] != uid or not isinstance(rows['grants'], list)
            or len(rows['grants']) > _MAX_GRANTS):
        raise ValueError('Invalid system approval file.')
    grants = {}
    for row in rows['grants']:
        if (not isinstance(row, dict) or set(row) != {'skill', 'stamp'} or not isinstance(row['stamp'], str)
                or not _STAMP.fullmatch(row['stamp'])):
            raise ValueError('Invalid system approval record.')
        key = ExactSkill.parse(row['skill'])
        if key in grants:
            raise ValueError('Duplicate system approval record.')
        grants[key] = row['stamp']
    return grants


def lookup(key: ExactSkill) -> tuple[bool, str | None]:
    """Provisioned and optional exact generation. An empty protected file is provisioned."""
    if sys.platform != 'linux' or os.geteuid() == 0:
        return False, None
    try:
        with _directory(_STORE, 0) as directory:
            return True, _read(directory, os.geteuid(), 0, missing_ok=False).get(key)
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except (OSError, ValueError, RecursionError):
        # An unsafe or unreadable store is not a grant and is not a reason to reuse old chat yeses.
        return True, None


def _save(directory: int, uid: int, grants: dict[ExactSkill, str]):
    if len(grants) > _MAX_GRANTS:
        raise ValueError('Grant limit reached. Revoke an older grant first.')
    data = json.dumps({'version': 1, 'uid': uid, 'grants': [{'skill': asdict(key), 'stamp': stamp}
                      for key, stamp in grants.items()]}, ensure_ascii=True).encode()
    if len(data) > _MAX_BYTES:
        raise ValueError('Approval file exceeds size limit.')
    name = '.approval-' + secrets.token_hex(16)
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, f'{uid}.json', src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def main() -> int:
    """Independent administrator console. Input is JSON data, never a command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('init', 'list', 'approve', 'revoke'))
    parser.add_argument('--uid', type=int, required=True, help='Unix UID of the non-admin Dream account')
    args = parser.parse_args()
    if sys.platform != 'linux' or os.getuid() != 0 or os.geteuid() != 0:
        parser.exit(1, 'Use the independent Linux administrator console.\n')
    if not 1 <= args.uid < 2**32 - 1:
        parser.error('Expected a non-root Unix UID.')
    import fcntl

    try:
        if args.action != 'list' and (not sys.stdin.isatty() or not sys.stdout.isatty()):
            raise ValueError('Use a local administrator terminal for changes.')
        if args.action in ('approve', 'revoke'):
            print('Paste the exact JSON reference as text, then press Enter.', flush=True)
            key = ExactSkill.parse(json.loads(sys.stdin.readline(4097)))
            print(f'{args.action.upper()} for Unix UID {args.uid}:\n{key.reference()}')
            if input(f'Type {args.action} to confirm: ') != args.action:
                print('No change.')
                return 1
        with _directory(_STORE, 0) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            grants = _read(directory, args.uid, 0)
            if args.action == 'list':
                for key in grants:
                    print(key.reference())
                return 0
            if args.action == 'approve':
                grants[key] = secrets.token_hex(16)
            elif args.action == 'revoke' and grants.pop(key, None) is None:
                print('No matching remembered approval.')
                return 1
            _save(directory, args.uid, grants)
        print({'init': 'Approval store provisioned.', 'approve': 'Approval saved.',
               'revoke': 'Approval revoked for future reads.'}[args.action])
        return 0
    except (OSError, ValueError, RecursionError, EOFError):
        parser.exit(1, 'Could not complete the approval operation. List the current records before retrying.\n')


if __name__ == '__main__':
    raise SystemExit(main())
