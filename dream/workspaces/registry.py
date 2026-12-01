"""Private durable launch identities; no conversation content or credentials in rows."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import time

ACTIVE = {'starting', 'ready', 'running', 'waiting', 'stopping'}


def private_dir(path):
    path = Path(path).expanduser().absolute()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Workspace state directory must be private and owned by this user')
    if path.resolve() != path:
        raise ValueError('Workspace state directory cannot contain symlinks')
    return path


def read_private(path, limit=4 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError('Unsafe private workspace file')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError('Workspace file too large')
        return data


def write_private(path, data):
    path = Path(path)
    if path.exists() or path.is_symlink():
        read_private(path)
    temporary = path.with_name('.' + path.name + '.' + secrets.token_hex(8))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def project_identity(workspace):
    path = Path(workspace).expanduser().resolve(strict=True)
    info = path.stat()
    if not path.is_dir():
        raise ValueError('Choose an existing repository folder')
    # DREAM-819: a folder is its path and its inode. The device number is recorded, but it is no part of the
    # identity or of the project id: the kernel gives a disk its number when the machine starts, and it need not be
    # the same one next time. The owner's restart (2026-12-01) turned 66306 into 66307 on one drive and 66308 into
    # 66309 on another; every conversation from before it was then refused as "folder was replaced".
    key = f'{path}\0{info.st_ino}'
    return str(path), info.st_dev, info.st_ino, hashlib.sha256(key.encode()).hexdigest()[:24]


def validate_project(row):
    """Refuse a conversation whose folder is no longer the one it was opened in: another path once resolved, or
    another inode at that path. For the same folder, what the row recorded about it is brought up to date (the
    device number of this start; the project id of a row written before DREAM-819), and is saved with the row's
    next change."""
    workspace, device, inode, project_id = project_identity(row['workspace'])
    if (workspace, inode) != (row['workspace'], row['inode']):
        raise ValueError('Repository folder was replaced; open a new conversation')
    row['device'], row['project_id'] = device, project_id


def _local_options_shape(options):
    """The load screen's MachX settings as Load model and start passes them on (DREAM-427): names and plain values.
    startup.run checks every name and range against the engine's controls before the conversation starts."""
    def plain(value):
        if value is None or isinstance(value, (bool, int, float)):
            return True
        if isinstance(value, str):
            return len(value) <= 512
        return isinstance(value, list) and len(value) <= 64 and all(
            isinstance(item, str) and len(item) <= 512 for item in value)
    return isinstance(options, dict) and len(options) <= 64 and all(
        isinstance(name, str) and 0 < len(name) <= 64 and plain(value) for name, value in options.items())


def validate_request(request):
    if not isinstance(request, dict) or not isinstance(request.get('choice'), dict):
        raise ValueError('A launch choice is required')
    request = json.loads(json.dumps(request, allow_nan=False))
    if len(json.dumps(request)) > 65536:
        raise ValueError('Launch request too large')
    allowed = {'workspace', 'choice', 'effort', 'context_self_edit', 'context_management',
               'bots_context_self_edit', 'limits', 'limits_preview', 'title', 'source_conversation_id'}
    if set(request) - allowed:
        raise ValueError('Unsupported workspace launch option')
    choice = request['choice']
    if choice.get('kind') not in ('provider', 'attach'):
        raise ValueError('Open an explicit provider or attach to an already running local model')
    if choice.get('provider') not in ('anthropic', 'codex', 'grok', 'antigravity', 'copilot', 'machx', 'openai', 'xai'):
        raise ValueError('Unsupported provider')
    if (choice['kind'] == 'attach') != (choice['provider'] == 'machx'):
        raise ValueError('Local sessions must attach to the running model')
    if type(choice.get('shared_signin', False)) is not bool:
        raise ValueError('Invalid transport')
    for value in (choice.get('model'), request.get('effort'), request.get('title')):
        if value is not None and (not isinstance(value, str) or len(value) > 512 or any(ord(c) < 32 for c in value)):
            raise ValueError('Invalid model, effort or title')
    # DREAM-427: carried in the choice, so a workspace host started before this change passes them through.
    options = choice.get('local_options')
    if options is not None:
        if choice['kind'] != 'attach':
            raise ValueError('Only a conversation attached to the running local model takes local model settings')
        if not _local_options_shape(options):
            raise ValueError('Invalid local model settings')
    source = request.get('source_conversation_id')
    if source is not None:
        import re
        if not isinstance(source, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', source):
            raise ValueError('Invalid source conversation identity')
    if not isinstance(request.get('workspace'), str) or not request['workspace']:
        raise ValueError('An explicit repository folder is required')
    identity = project_identity(request['workspace'])
    request['workspace'] = identity[0]
    return request, identity


class Registry:
    def __init__(self, root):
        self.root = private_dir(root)
        self.path = self.root / 'registry.json'
        try:
            self.data = json.loads(read_private(self.path))
        except FileNotFoundError:
            self.data = {'version': 1, 'sessions': {}, 'requests': {}, 'selection': None}
        if self.data.get('version') != 1 or not isinstance(self.data.get('sessions'), dict):
            raise ValueError('Unsupported workspace registry')

    def save(self):
        encoded = json.dumps(self.data, allow_nan=False).encode()
        if len(encoded) > 4 * 1024 * 1024:
            raise ValueError('Workspace registry capacity reached')
        write_private(self.path, encoded)

    def check_capacity(self):
        # Leave room for bounded lifecycle fields to settle after new launches stop.
        if (len(self.data['sessions']) > 256 or len(self.data['requests']) > 2048
                or len(json.dumps(self.data).encode()) > 3 * 1024 * 1024):
            raise ValueError('Workspace capacity reached; no conversation was started')

    def row(self, ident, generation=None):
        row = self.data['sessions'].get(ident)
        if row is None:
            raise ValueError('Unknown conversation')
        if generation is not None and (type(generation) is not int or row['generation'] != generation):
            raise ValueError('Conversation changed; refresh before acting')
        return row

    @staticmethod
    def public(row):
        keys = ('id', 'generation', 'title', 'workspace', 'project_id', 'provider', 'transport',
                'model', 'effort', 'state', 'session_id', 'context_revision', 'error', 'updated_at', 'worker_pid', 'exit_code')
        return {key: row.get(key) for key in keys}

    def update(self, row, **values):
        row.update(values, updated_at=time.time())
        self.save()

    def abandoned(self):
        for row in self.data['sessions'].values():
            if row['state'] in ACTIVE:
                row.update(state='recoverable', error='Workspace host stopped; previous action outcomes are unknown', worker_pid=None)
        self.save()
