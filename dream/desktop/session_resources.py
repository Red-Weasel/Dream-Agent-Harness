"""Cross-process leases protecting a shared Mach-X server from destructive lifecycle actions.

Locks are kernel-owned, released on process death and never inherited by exec.
No engine process is launched, inspected or stopped here.
"""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat


def _open(root=None, name='engine.lock'):
    if root is None:
        from .. import config
        root = config.DATA_DIR / 'runtime-leases'
    root = Path(root).expanduser().absolute()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or root.resolve() != root):
        raise ValueError('Engine lease directory must be private and owned by this user')
    fd = os.open(root / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1):
        os.close(fd)
        raise ValueError('Unsafe engine lease file')
    os.set_inheritable(fd, False)
    return fd


class EngineLease:
    def __init__(self, root=None):
        self.fd = _open(root)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise ValueError('The local engine is being changed; try again when it finishes') from None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def acquire_engine_user(root=None):
    return EngineLease(root)


CHANGING = 'The local engine is being changed; try again when it finishes'


@contextmanager
def engine_operation(root=None, *, by_owner=False):
    """Hold across a complete load/unload operation; refuse while any user exists.

    DREAM-700: `by_owner` is the owner's own Unload model or Load model, confirmed by him in the window. It goes
    ahead with conversations open: they stay open, a local reply in flight stops, and they use the next model at
    their next message. Everything else is refused while a conversation holds the engine, as before. Every operation
    holds a second lock for its length, so two changes to the engine never run at once."""
    change = _open(root, 'engine-change.lock')
    fd = None
    try:
        try:
            fcntl.flock(change, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(CHANGING) from None
        fd = _open(root)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)      # with no conversation open, new ones wait for the change
        except BlockingIOError:
            if not by_owner:
                raise ValueError('The local engine is used by an open conversation. Stop its conversations first.') from None
        yield
    finally:
        if fd is not None:
            os.close(fd)
        os.close(change)


def engine_users_active(root=None):
    try:
        with engine_operation(root):
            return False
    except ValueError as exc:
        if str(exc).startswith('The local engine is used') or str(exc) == CHANGING:
            return True
        raise
