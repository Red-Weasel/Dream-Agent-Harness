"""Synchronous standard-library client and disposable VTE terminal bridge."""
from __future__ import annotations
import argparse
import codecs
import fcntl
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
import termios
import time
import tty
from .registry import private_dir, read_private


class Client:
    def __init__(self, python, cwd, state_root=None):
        self.python = str(Path(python).absolute())
        self.cwd = str(Path(cwd).resolve(strict=True))
        default = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local' / 'state')) / 'dream' / 'workspaces'
        self.root = private_dir(state_root or default)
        self.state_root = self.root

    def _call(self, operation, **payload):
        token = read_private(self.root / 'auth', 128).decode()
        target = self.root / 'host.sock'
        info = target.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe workspace host socket')
        deadline = time.monotonic() + 8
        while True:
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(8)
            try:
                connection.connect(str(target))
                break
            except BlockingIOError:
                # DREAM-505: the host answers one request at a time; while it is busy its accept queue can be
                # full, and a full queue refuses instantly (EAGAIN). That means "busy", not "gone": wait, retry.
                connection.close()
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
            except BaseException:
                connection.close()
                raise
        with connection:
            connection.sendall(json.dumps({'op': operation, 'auth': token, **payload}).encode() + b'\n')
            data = bytearray()
            while b'\n' not in data:
                chunk = connection.recv(65536)
                if not chunk or len(data) + len(chunk) > 2 * 1024 * 1024:
                    raise ValueError('Invalid workspace host response')
                data.extend(chunk)
        response = json.loads(data.split(b'\n', 1)[0])
        if not response.get('ok'):
            raise ValueError(response.get('error', 'Workspace operation failed'))
        return response['result']

    def ensure(self):
        try:
            return self._call('ping')
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        lock = self.root / 'start.lock'
        if lock.exists() or lock.is_symlink():
            read_private(lock)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+'):
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                return self._call('ping')
            except (FileNotFoundError, ConnectionRefusedError):
                pass
            # No shell, no service install, no model work; this process only supervises explicit later launches.
            env = dict(os.environ, PYTHONPATH=self.cwd)
            process = subprocess.Popen([self.python, '-m', 'dream.workspaces.host', '--python', self.python,
                                        '--cwd', self.cwd, '--state-root', str(self.root)],
                                       cwd=self.cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
            for _ in range(100):
                try:
                    return self._call('ping')
                except (FileNotFoundError, ConnectionRefusedError):
                    if process.poll() is not None:
                        raise ValueError('Workspace host could not start') from None
                    time.sleep(0.05)
            raise ValueError('Workspace host did not become ready')

    def list(self):
        return self._call('list')

    def create(self, request, request_id=None):
        return self._call('create', request=request, request_id=request_id)

    def status(self, ident):
        return self._call('status', id=ident)

    def attach(self, ident, generation):
        return self._call('attach', id=ident, generation=generation)

    def stop(self, ident, generation, leftover=False):
        # DREAM-601: leftover=True is the owner's Stop on a conversation whose process an earlier background
        # service left running. Without it the host never signals a process it did not start.
        extra = {'leftover': True} if leftover else {}
        return self._call('stop', id=ident, generation=generation, **extra)

    def recover(self, ident, generation, request_id=None, choice=None, effort=None):
        # DREAM-432: `choice` continues the same conversation with another agent (the chooser's choice, as in create).
        extra = {'choice': choice, 'effort': effort} if choice is not None else {}
        return self._call('recover', id=ident, generation=generation, request_id=request_id, **extra)

    def terminal(self, ident, after=0):
        return self._call('terminal', id=ident, after=after)

    def input(self, ident, generation, data):
        return self._call('input', id=ident, generation=generation, data=data)

    def resize(self, ident, generation, rows, cols):
        return self._call('resize', id=ident, generation=generation, rows=rows, cols=cols)

    def select(self, ident, view='chat'):
        return self._call('select', id=ident, view=view)

    def rename(self, ident, title):
        return self._call('rename', id=ident, title=title)

    def delete(self, ident, generation):
        return self._call('delete', id=ident, generation=generation)

    def shutdown(self):
        return self._call('shutdown')


class Viewer(Client):
    """DREAM-610: the client of one terminal viewer. Every output read names the process generation the viewer
    shows, and the host checks it in the same step that reads the output. A read made just after Recover replaced
    that process used to be answered from the new process, at a position that belonged to the old one."""
    def __init__(self, python, cwd, state_root, generation):
        super().__init__(python, cwd, state_root)
        self.generation = generation

    def terminal(self, ident, after=0):
        return self._call('terminal', id=ident, after=after, generation=self.generation)


# DREAM-601 (owner decision): a conversation that is not the one on screen has its output fetched once a second, not
# twelve times: with twenty open that was about 300 calls a second to the host for output nobody was looking at.
# It goes back to the usual rate at once when selected, and for as long as output arrives faster than BUSY
# characters a second, so the host's 262,144-character memory is read well before it can overflow.
HIDDEN_FETCH = 1.0
BUSY = 65536
GAP = '\r\n[Dream: some output is missing here; it was printed faster than this view could read it.]\r\n'


def terminal_bridge(client, ident, generation):
    original = termios.tcgetattr(0) if os.isatty(0) else None
    cursor = 0
    dimensions = None
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    try:
        if original:
            tty.setraw(0)
        status, status_at, lost_at = None, 0.0, None
        fetched_at, busy = None, False
        while True:
            try:
                now = time.monotonic()
                if status is None or now - status_at >= 0.4:   # DREAM-505: was asked on every pass, 12 times a second
                    status = client.status(ident)
                    status_at = now
                if status['generation'] != generation:
                    return
                if os.isatty(0):
                    current = os.get_terminal_size(0)
                    if current != dimensions and current.lines > 0 and current.columns > 0:
                        client.resize(ident, generation, current.lines, current.columns)
                        dimensions = current
                live = status['state'] in ('starting', 'ready', 'running', 'waiting', 'stopping')
                # Only a host that says "not selected" slows the fetch; an older host says nothing: usual rate.
                hidden = live and status.get('selected') is False
                output = None
                if not hidden or busy or fetched_at is None or now - fetched_at >= HIDDEN_FETCH:
                    try:
                        output = client.terminal(ident, cursor)
                    except ValueError:
                        # DREAM-610: an older host refuses a read for a replaced process with an error. Leave as
                        # on any generation change; anything else is still a failure.
                        if client.status(ident)['generation'] == generation:
                            raise
                        return
                    if output.get('replaced'):
                        return      # DREAM-610: Recover replaced the process this viewer shows; nothing was read
                lost_at = None
            except OSError:
                # DREAM-505: the host is busy or restarting, not gone. This viewer is only a window onto a
                # conversation that keeps running: hold on and retry instead of dying and leaving "Reconnect".
                now = time.monotonic()
                lost_at = lost_at or now
                if now - lost_at > 15:
                    raise
                status = None
                time.sleep(0.25)
                continue
            if output is not None:
                trimmed = bool(output.get('trimmed'))
                if trimmed and fetched_at is not None and cursor < output['next']:
                    # The host no longer has what came since the last fetch; it used to be skipped without a
                    # word. (A viewer's first fetch starts wherever the host's memory starts: no gap in the view.)
                    sys.stdout.write(GAP)
                span = HIDDEN_FETCH if fetched_at is None else max(now - fetched_at, 0.08)
                busy = trimmed or len(output['text']) >= BUSY * span
                fetched_at = now
                cursor = output['next']
                if output['text']:
                    sys.stdout.write(output['text'])
                    sys.stdout.flush()
            if not live:
                return
            if select.select([sys.stdin], [], [], 0.08)[0]:
                content = os.read(0, 4096)
                if not content:
                    return
                decoded = decoder.decode(content)
                if decoded:
                    try:
                        client.input(ident, generation, decoded)
                    except OSError:
                        status = None       # not resent: a repeat could type the same keys twice
    finally:
        if original:
            termios.tcsetattr(0, termios.TCSADRAIN, original)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=('terminal',))
    parser.add_argument('--python', required=True)
    parser.add_argument('--cwd', required=True)
    parser.add_argument('--state-root', required=True)
    parser.add_argument('--id', required=True)
    parser.add_argument('--generation', required=True, type=int)
    args = parser.parse_args()
    try:
        terminal_bridge(Viewer(args.python, args.cwd, args.state_root, args.generation), args.id, args.generation)
    except (OSError, ValueError):
        print('\r\nConversation disconnected. Reconnect from the conversation list; work was not replayed.', file=sys.stderr)


if __name__ == '__main__':
    main()
