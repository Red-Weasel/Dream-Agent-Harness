"""Desktop host hardening (DREAM-557, from the Codex audit).

- A terminal buffer of wide characters was sent as 12-byte escapes and passed the viewer's 2 MiB limit.
- A conversation's exit that could not be written to disk ended the host, and every other conversation's supervision.
- A process that outlived its host is recognised (so Stop can say why it does nothing) and is never signalled.
- "Stop all and close" closed the window with work still running; a page that never answered blocked closing.
"""
import json
import subprocess
import sys
from types import SimpleNamespace

from dream.workspaces.host import Host, encode_reply
from dream.workspaces.worker import orphan_alive, process_identity

LIMIT = 2 * 1024 * 1024          # dream/workspaces/client.py
BUFFER = 262144                  # dream/workspaces/worker.py


def test_a_full_terminal_buffer_of_wide_characters_fits_the_viewer_limit():
    text = '\U0001F600' * BUFFER
    reply = {'ok': True, 'result': {'text': text, 'next': BUFFER, 'trimmed': False}}
    assert len(json.dumps(reply).encode()) > LIMIT            # the old form: every new viewer was disconnected
    line = encode_reply(reply)
    assert len(line) < LIMIT and line.endswith(b'\n')
    assert json.loads(line)['result']['text'] == text


def test_the_worst_case_buffer_still_fits():
    for character in ('\x1b', '"', '\u4e2d', '\U0001F600'):
        line = encode_reply({'ok': True, 'result': {'text': character * BUFFER, 'next': 1, 'trimmed': False}})
        assert len(line) < LIMIT, repr(character)


def test_text_that_cannot_be_encoded_is_replaced_not_raised():
    assert json.loads(encode_reply({'ok': True, 'result': {'text': 'a\ud800b'}}))['result']['text'] == 'a?b'


class _Worker:
    def __init__(self, code):
        self.proc = SimpleNamespace(poll=lambda: code)
        self.closed = False

    def read(self):
        pass

    def close(self):
        self.closed = True


class _Registry:
    """Like the real one: the row changes in memory first, then the whole registry is saved."""
    def __init__(self, rows, failures):
        self.rows, self.failures, self.saves = rows, failures, 0

    def row(self, ident):
        return self.rows[ident]

    def update(self, row, **values):
        row.update(values)
        self.save()

    def save(self):
        if self.failures:
            self.failures -= 1
            raise OSError(28, 'No space left on device')
        self.saves += 1


def _host(rows, workers, failures):
    host = Host.__new__(Host)
    host.legacy_activity, host.workers, host.addresses, host.poll_index = set(), workers, {}, 0
    host.registry = _Registry(rows, failures)
    return host


def test_an_exit_that_cannot_be_written_to_disk_does_not_end_the_host():
    rows = {'a': {'id': 'a', 'state': 'running', 'workspace': '/w'}}
    host = _host(rows, {'a': _Worker(0)}, failures=2)
    host.poll()                                       # the disk is full: this used to raise out of the host's loop
    assert rows['a']['state'] == 'recoverable' and rows['a']['exit_code'] == 0
    assert host.workers['a'].closed and host.registry.saves == 0
    host.poll()                                       # still full
    assert host.registry.saves == 0
    host.poll()                                       # room again: the record reaches the disk
    assert host.registry.saves == 1 and not host.unsaved


def test_a_leftover_process_is_recognised_and_never_signalled():
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        saved = process_identity(process.pid)
        assert orphan_alive(saved)
        assert not orphan_alive(dict(saved, start=saved['start'] + 1))        # the same number, another process
        assert not orphan_alive(None) and not orphan_alive({})
        assert process.poll() is None                                          # looked at, not touched
    finally:
        process.kill()
        process.wait()


# --- DREAM-565: the notice appears without Stop, and goes when the process has ended ---

class _Rows:
    def __init__(self, rows):
        self.data, self.updates = {'sessions': rows}, 0

    def row(self, ident):
        return self.data['sessions'][ident]

    def update(self, row, **values):
        row.update(values)
        self.updates += 1

    def save(self):
        pass


def test_a_conversation_whose_old_process_still_runs_says_so_by_itself():
    from dream.workspaces.host import ORPHAN_ENDED, ORPHAN_RUNNING
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        rows = {'a': {'id': 'a', 'state': 'recoverable', 'error': 'Workspace host stopped',
                      'worker_identity': process_identity(process.pid)},
                'b': {'id': 'b', 'state': 'recoverable', 'error': 'Workspace host stopped', 'worker_identity': None},
                'c': {'id': 'c', 'state': 'stopped', 'error': None, 'worker_identity': process_identity(process.pid)}}
        host = Host.__new__(Host)
        host.legacy_activity, host.workers, host.addresses, host.poll_index = set(), {}, {}, 0
        host.registry = _Rows(rows)
        host.poll()
        assert rows['a']['error'] == ORPHAN_RUNNING and 'did not start' in ORPHAN_RUNNING
        assert rows['b']['error'] == 'Workspace host stopped' and rows['c']['error'] is None
        assert process.poll() is None                                          # looked at, never signalled
        host.poll()                                                            # within five seconds: not looked at again
        assert host.registry.updates == 1
    finally:
        process.kill()
        process.wait()
    host.orphans_checked = float('-inf')
    host.poll()
    assert rows['a']['error'] == ORPHAN_ENDED                                   # it has ended: recovery is open

