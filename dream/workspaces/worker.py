"""A host-owned PTY and process identity. No model or application imports."""
from __future__ import annotations
import codecs
import fcntl
import os
from pathlib import Path
import pty
import signal
import struct
import subprocess
import sys
import termios


def process_identity(pid):
    try:
        raw = Path(f'/proc/{pid}/stat').read_text()
        fields = raw[raw.rfind(')') + 2:].split()
        return {'pid': int(pid), 'parent': int(fields[1]), 'start': int(fields[19]),
                'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
    except (OSError, ValueError, IndexError):
        return None


def same_process(left, right):
    return bool(left and right and all(left.get(key) == right.get(key) for key in ('pid', 'start', 'boot')))


def orphan_alive(saved) -> bool:
    """DREAM-557: whether the conversation process recorded as `saved` (pid, start time, boot id) is still running
    as that same process. Read-only: a host never signals a process it did not start (the crash fence,
    tests/test_workspace_host_crash_425.py)."""
    return isinstance(saved, dict) and same_process(process_identity(saved.get('pid')), saved)


# DREAM-601: each launch's process carries a mark of its own in its environment; the host saves the same mark.
MARK = 'DREAM_WORKSPACE_WORKER_MARK'


def leftover_refusal(saved, conversation, mark):
    """DREAM-601: why a host must not signal the process saved as `saved` as the worker an earlier host started for
    `conversation` -- 'gone', 'older', 'user' or 'unproven' -- or None once it is proven to be that worker.
    Read-only. The proof is the saved birth (pid, start time, boot) AND the launch mark and conversation id in the
    live process's environment, so another process that reused the number is never taken for it. A record saved
    before the mark existed cannot be proven."""
    if not orphan_alive(saved) or type(saved['pid']) is not int or saved['pid'] <= 1:
        return 'gone'
    if not isinstance(mark, str) or len(mark) < 32:
        return 'older'
    try:
        if os.stat(f"/proc/{saved['pid']}").st_uid != os.getuid():
            return 'user'
        with open(f"/proc/{saved['pid']}/environ", 'rb') as stream:
            environment = stream.read(4 * 1024 * 1024).split(b'\0')
    except PermissionError:
        return 'unproven'
    except OSError:
        return 'gone'
    if (f'{MARK}={mark}'.encode() not in environment
            or f'DREAM_WORKSPACE_SESSION_ID={conversation}'.encode() not in environment):
        return 'unproven'
    # The number could have been reused while the proof was read: the birth must still be the saved one.
    return None if orphan_alive(saved) else 'gone'


def process_owner(pid):
    """DREAM-610: the user a process runs as (its real user id), or None when it can no longer be read."""
    try:
        with open(f'/proc/{pid}/status') as stream:
            for line in stream:
                if line.startswith('Uid:'):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def descendant(pid, ancestor):
    for _ in range(64):
        identity = process_identity(pid)
        if not identity:
            return False
        if pid == ancestor:
            return True
        pid = identity['parent']
        if pid <= 1:
            return False
    return False


class Worker:
    def __init__(self, command, workspace, env):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 140, 0, 0))
        try:
            # The tiny exec shim attaches the PTY as controlling terminal after setsid.
            # This delivers resize/interactive job-control signals to the owned backend.
            wrapped = [command[0], '-m', 'dream.workspaces.worker', '--', *command]
            self.proc = subprocess.Popen(wrapped, cwd=workspace, env=env, stdin=slave, stdout=slave,
                                         stderr=slave, close_fds=True, start_new_session=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.fd = master
        os.set_blocking(master, False)
        self.identity = process_identity(self.proc.pid)
        self.text = ''
        self.offset = 0
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.closed = False

    def read(self):
        if self.closed:
            return
        remaining = 262144
        while remaining > 0:
            try:
                chunk = os.read(self.fd, min(32768, remaining))
                remaining -= len(chunk)
                if not chunk:
                    break
                self.text += self.decoder.decode(chunk)
                if len(self.text) > 262144:
                    removed = len(self.text) - 262144
                    self.offset += removed
                    self.text = self.text[removed:]
            except BlockingIOError:
                break
            except OSError:
                break

    def terminal(self, after):
        self.read()
        after = max(0, after)
        start = max(self.offset, after)
        return {'text': self.text[max(0, start - self.offset):],
                'next': self.offset + len(self.text), 'trimmed': after < self.offset}

    def input(self, data):
        if self.proc.poll() is not None:
            raise ValueError('Conversation process ended')
        content = data.encode()
        if len(content) > 16384:
            raise ValueError('Terminal input too large')
        written = os.write(self.fd, content)
        if written != len(content):
            raise ValueError('Terminal input partially written; do not replay automatically')

    def resize(self, rows, cols):
        if type(rows) is not int or type(cols) is not int or not (1 <= rows <= 500 and 1 <= cols <= 1000):
            raise ValueError('Invalid terminal dimensions')
        if self.closed or self.proc.poll() is not None:
            raise ValueError('Conversation process ended')
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))

    def stop(self):
        # Popen owns this child; verify its birth identity before signalling its group.
        if self.proc.poll() is not None or not same_process(process_identity(self.proc.pid), self.identity):
            return []
        return self.signal_tree(self.proc.pid, self.identity)

    @staticmethod
    def signal_tree(root, birth):
        """SIGTERM the process born as `birth` under the number `root`, and every process it started. One path for
        a worker this host owns and, on the owner's Stop only, a proven leftover of an earlier host (DREAM-601).

        DREAM-610: each process is handled on its own, the root last, and the answer says what happened to each:
        a list of (birth, outcome), outcome 'signalled', 'gone', 'user' (it runs as another user: something the
        conversation started with sudo), 'refused' (the system would not deliver the signal) or 'adrift' (still
        running, but its parent ended first, so it is no longer provably this conversation's and is not
        signalled). One process that could not be signalled used to raise out of the loop before the root was
        reached, so Stop did nothing at all."""
        # pidfds bind signals to process births, never a recycled numeric PID.
        targets = []
        for entry in Path('/proc').iterdir():
            if entry.name.isdigit():
                pid = int(entry.name)
                identity = process_identity(pid)
                if identity and descendant(pid, root) and same_process(identity, process_identity(pid)):
                    targets.append((pid, identity))
        targets.sort(key=lambda item: item[0] == root)
        return [(identity, Worker._signal(pid, identity, root, birth)) for pid, identity in targets]

    @staticmethod
    def _signal(pid, identity, root, birth):
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return 'gone'
        except OSError:
            return 'refused'
        try:
            if not same_process(identity, process_identity(pid)):
                return 'gone'
            if not (descendant(pid, root) and same_process(birth, process_identity(root))):
                return 'gone' if pid == root else 'adrift'
            owner = process_owner(pid)
            if owner is None:
                return 'gone'
            if owner != os.getuid():
                return 'user'
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            return 'signalled'
        except ProcessLookupError:
            return 'gone'
        except OSError:
            return 'refused'
        finally:
            os.close(fd)

    def close(self):
        if not self.closed:
            self.closed = True
            os.close(self.fd)


def main():
    if len(sys.argv) < 3 or sys.argv[1] != '--':
        raise SystemExit('Worker requires a fixed host launch command')
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())
    os.execvpe(sys.argv[2], sys.argv[2:], os.environ)


if __name__ == '__main__':
    main()
