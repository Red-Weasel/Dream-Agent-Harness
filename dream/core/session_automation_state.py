"""Private session automation checkpoints; one live owner per saved session."""
import fcntl
import json
import math
import os
import re
import stat

from .. import config
from ..projects.workspace import _directory

MAX_BYTES = 2_000_000


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('Nonfinite checkpoint')
    return number


class AutomationState:
    def __init__(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', session_id):
            raise ValueError('Invalid automation session identity')
        self.session_id, self.fd, self.lock = session_id, None, None
        self._directory_context = _directory(config.DATA_DIR / 'session-automation', create=True)
        try:
            self.fd = self._directory_context.__enter__()
            if os.fstat(self.fd).st_uid != os.getuid():
                raise ValueError('Automation state must belong to this user')
            self.lock = os.open(session_id+'.lock', os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK, 0o600, dir_fd=self.fd)
            if not stat.S_ISREG(os.fstat(self.lock).st_mode):
                raise ValueError('Invalid automation owner lock')
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError('This automation session is open in another Dream process') from exc
        except BaseException:
            self.close()
            raise

    def read(self):
        try:
            source = os.open(self.session_id+'.json', os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise ValueError('Invalid or oversized automation checkpoint')
            stream = os.fdopen(source, 'rb')
        except BaseException:
            os.close(source)
            raise
        with stream:
            raw = stream.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            raise ValueError('Automation checkpoint exceeds its size limit')
        try:
            data = json.loads(raw, parse_float=_finite_float,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite checkpoint')))
        except RecursionError as exc:
            raise ValueError('Automation checkpoint nesting exceeds its limit') from exc
        if not isinstance(data, dict) or data.get('schema') != 1 or data.get('session_id') != self.session_id:
            raise ValueError('Automation checkpoint identity or schema mismatch')
        return data

    def write(self, data):
        if data.get('schema') != 1 or data.get('session_id') != self.session_id:
            raise ValueError('Automation checkpoint identity mismatch')
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if len(raw)>MAX_BYTES:
            raise ValueError('Automation checkpoint exceeds its size limit')
        temporary = '.automation-'+os.urandom(12).hex()
        try:
            out = os.open(temporary, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
            with os.fdopen(out,'wb') as stream:
                stream.write(raw);stream.flush();os.fsync(stream.fileno())
            os.replace(temporary, self.session_id+'.json',src_dir_fd=self.fd,dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try: os.unlink(temporary,dir_fd=self.fd)
            except FileNotFoundError: pass

    def close(self):
        if self.lock is not None:
            os.close(self.lock);self.lock=None
        if self.fd is not None:
            self._directory_context.__exit__(None,None,None);self.fd=None
