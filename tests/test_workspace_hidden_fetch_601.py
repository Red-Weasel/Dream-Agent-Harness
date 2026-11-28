"""A conversation that is not on screen has its terminal output fetched once a second (DREAM-601, owner decision).

Every conversation's terminal viewer asked the background service for output about 12 times a second, on screen or
not: with twenty open, about 300 calls a second for output nobody was looking at. Now the service's status answer
says whether the conversation is the selected one, and a viewer that is told "not selected" fetches once a second.
Nothing is lost by that, and a viewer talking to an older service (no such answer) keeps the usual rate.

A real service process, real conversation processes on real PTYs and the real client; no model, no window. The
rate checks run the viewer's loop on a pretend clock, so a "second" costs no waiting.
"""
import codecs
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from dream.workspaces import client as client_module
from dream.workspaces.client import Client, terminal_bridge
from dream.workspaces.host import Host
from dream.workspaces.registry import private_dir
from dream.workspaces.worker import Worker

APP = Path(__file__).resolve().parents[1]
TOKENS = 75000                       # 75,000 numbered tokens of 8 characters: a burst of 600,000 characters
BURST = ''.join('%07d;' % number for number in range(TOKENS))
CONVERSATION = r'''
import sys
print('ready', flush=True)
for line in sys.stdin:
    if line.strip() == 'burst':
        sys.stdout.write(''.join('%07d;' % number for number in range(75000)) + 'end')
        sys.stdout.flush()
'''


def wait_for(probe, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError('condition did not become true')


def serve(root, script):
    def factory(command, workspace, env):
        return Worker([sys.executable, script], workspace, env)
    Host(sys.executable, APP, root, worker_factory=factory).serve()


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    """One real service with two running conversations; `one` is the selected one."""
    base = tmp_path_factory.mktemp('hidden-fetch')
    root = private_dir(base / 'host')
    script = base / 'conversation.py'
    script.write_text(CONVERSATION)
    process = multiprocessing.get_context('spawn').Process(target=serve, args=(root, str(script)))
    process.start()
    client = Client(sys.executable, APP, root)

    def ready():
        try:
            return client._call('ping')
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    try:
        wait_for(ready)
        rows = {}
        for name in ('one', 'two'):
            (base / name).mkdir()
            rows[name] = client.create({'workspace': str(base / name), 'choice': {
                'kind': 'provider', 'provider': 'anthropic', 'model': 'fixture', 'shared_signin': False}})['id']
            wait_for(lambda: 'ready' in client.terminal(rows[name])['text'])
        client.select(rows['one'])
        yield client, rows
    finally:
        try:
            for row in client.list()['sessions']:
                client.stop(row['id'], row['generation'])
            wait_for(lambda: all(r['state'] in ('stopped', 'recoverable') for r in client.list()['sessions']))
            client.shutdown()
        except (OSError, ValueError, AssertionError):
            pass
        process.join(3)
        if process.is_alive():
            process.terminate()
            process.join(3)


class Finished(Exception):
    pass


class Watched(Client):
    """The real client, noting each call the viewer makes and when, by the viewer's own clock."""
    def __init__(self, root, clock, old_service=False):
        super().__init__(sys.executable, APP, root)
        self.clock, self.calls, self.old_service = clock, [], old_service

    def _call(self, operation, **payload):
        self.calls.append((self.clock[0], operation))
        return super()._call(operation, **payload)

    def status(self, ident):
        answer = super().status(ident)
        if self.old_service:
            answer.pop('selected', None)      # a service from before DREAM-601 does not send it
        return answer

    def count(self, operation, start, end):
        return sum(1 for at, name in self.calls if name == operation and start <= at < end)


def view(monkeypatch, root, ident, seconds, events=(), old_service=False):
    """Run the real viewer loop for `seconds` of its own clock; `events` are (time, action) pairs on that clock."""
    clock, pending = [0.0], sorted(events, key=lambda event: event[0], reverse=True)

    def idle(readers, writers, errors, timeout=None):       # no keys are typed; the wait still takes its time
        clock[0] += timeout or 0
        while pending and pending[-1][0] <= clock[0]:
            pending.pop()[1]()
        if clock[0] >= seconds:
            raise Finished
        return [], [], []
    monkeypatch.setattr(client_module.os, 'isatty', lambda fd: False)
    monkeypatch.setattr(client_module, 'select', SimpleNamespace(select=idle))
    monkeypatch.setattr(client_module, 'time', SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    watched = Watched(root, clock, old_service)
    with pytest.raises(Finished):
        terminal_bridge(watched, ident, 1)
    return watched


def test_the_service_says_which_conversation_is_selected(service):
    client, rows = service
    assert client.status(rows['one'])['selected'] is True
    assert client.status(rows['two'])['selected'] is False


def test_an_unselected_conversation_is_fetched_once_a_second_and_the_selected_one_twelve_times(service, monkeypatch):
    client, rows = service
    hidden = view(monkeypatch, client.root, rows['two'], 10)
    shown = view(monkeypatch, client.root, rows['one'], 10)
    assert 9 <= hidden.count('terminal', 0, 10) <= 12, hidden.calls         # one at once, then one a second
    assert 115 <= shown.count('terminal', 0, 10) <= 126, shown.count('terminal', 0, 10)     # every 80 ms, as before
    # The status poll is the same for both, and the same as before: about every 0.4 s.
    assert 20 <= hidden.count('status', 0, 10) <= 26 and 20 <= shown.count('status', 0, 10) <= 26
    assert {name for _, name in hidden.calls + shown.calls} == {'status', 'terminal'}


def test_selecting_a_conversation_changes_its_rate_within_one_status_poll(service, monkeypatch):
    client, rows = service
    control = Client(sys.executable, APP, client.root)
    try:
        watched = view(monkeypatch, client.root, rows['two'], 9, events=[
            (3.0, lambda: control.select(rows['two'])), (6.0, lambda: control.select(rows['one']))])
    finally:
        client.select(rows['one'])
    fetched = [at for at, name in watched.calls if name == 'terminal']
    pairs = list(zip(fetched, fetched[1:]))
    one_poll = 0.4 + 2 * 0.08                                                # a status poll, on the loop's 80 ms steps
    assert watched.count('terminal', 0, 3.0) <= 4                           # not selected: about one a second
    fast_from = next(first for first, second in pairs if first >= 3.0 and second - first < 0.1)
    assert fast_from - 3.0 <= one_poll, fast_from                            # selected: the usual rate within one poll
    assert watched.count('terminal', 3.6, 6.0) >= 27                         # ... and it stays there
    slow_from = next(first for first, second in pairs if first >= 6.0 and second - first > 0.9)
    assert slow_from - 6.0 <= one_poll, slow_from                            # deselected: slow again within one poll
    assert watched.count('terminal', 6.6, 9.0) <= 3


def test_an_older_service_that_does_not_say_keeps_the_usual_rate(service, monkeypatch):
    client, rows = service
    watched = view(monkeypatch, client.root, rows['two'], 10, old_service=True)
    assert 115 <= watched.count('terminal', 0, 10) <= 126, watched.count('terminal', 0, 10)


def numbered(text):
    """The token numbers the viewer printed, as one run per stretch between gap notices."""
    return [[int(number) for number in re.findall(r'(\d{7});', part)] for part in text.split(client_module.GAP)]


def check_nothing_twice_and_gaps_marked(text):
    runs = numbered(text)
    printed = [number for run in runs for number in run]
    assert printed == sorted(set(printed)), 'a token was printed twice or out of order'
    for run in runs:
        assert run == list(range(run[0], run[0] + len(run))) if run else True, 'tokens missing with no notice'
    assert printed[-1] == TOKENS - 1 and text.endswith('end')
    if len(runs) == 1:
        assert printed == list(range(TOKENS))             # no notice: every character arrived
    else:
        assert len(printed) < TOKENS                      # a notice stands only where something is missing
    return len(runs) - 1


def test_a_burst_from_an_unselected_conversation_arrives_whole_or_with_the_gap_marked(service):
    """The real viewer program, as the window starts it, on a conversation that is not the selected one."""
    client, rows = service
    assert client.status(rows['two'])['selected'] is False
    viewer = subprocess.Popen(
        [sys.executable, '-m', 'dream.workspaces.client', 'terminal', '--state-root', str(client.root),
         '--id', rows['two'], '--generation', '1', '--python', sys.executable, '--cwd', str(APP)],
        cwd=APP, env=dict(os.environ, PYTHONPATH=str(APP)), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    chunks = []

    def read():
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        while True:
            data = viewer.stdout.read1(65536)
            if not data:
                return
            chunks.append(decoder.decode(data))
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        wait_for(lambda: 'ready' in ''.join(chunks))
        before = len(''.join(chunks))
        client.input(rows['two'], 1, 'burst\n')
        wait_for(lambda: ''.join(chunks).endswith('end'))
        check_nothing_twice_and_gaps_marked(''.join(chunks)[before:])
    finally:
        viewer.kill()
        viewer.wait()
        reader.join(2)


# --- the two outcomes of a burst, each made to happen: the service's own output memory, fed through a pipe ---

class Memory:
    """What the service keeps of one conversation's output: the real Worker.read/terminal, with a pipe as its PTY."""
    def __init__(self):
        reader, self.writer = os.pipe()
        os.set_blocking(reader, False)
        self.worker = object.__new__(Worker)
        self.worker.fd, self.worker.text, self.worker.offset, self.worker.closed = reader, '', 0, False
        self.worker.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.fetches = []

    def printed(self, text):
        # One page at a time: a busy machine hands out pipes that hold no more, and a larger write would block.
        for start in range(0, len(text), 4096):
            os.write(self.writer, text[start:start + 4096].encode())
            self.worker.read()                 # the service drains every conversation on each pass of its loop

    def status(self, ident):
        return {'generation': 1, 'state': 'running', 'selected': False}

    def terminal(self, ident, after):
        answer = self.worker.terminal(after)
        self.fetches.append((self.clock[0], len(answer['text']), answer['trimmed']))
        return answer

    def close(self):
        os.close(self.writer)
        self.worker.close()


def burst(monkeypatch, capsys, per_tick, seconds=12):
    """An unselected conversation prints BURST, `per_tick` characters every 80 ms, starting two seconds in."""
    memory, clock, sent = Memory(), [0.0], [0]
    memory.clock = clock

    def idle(readers, writers, errors, timeout=None):
        clock[0] += timeout or 0
        if clock[0] >= 2.0 and sent[0] < len(BURST):
            memory.printed(BURST[sent[0]:sent[0] + per_tick])
            sent[0] += per_tick
            if sent[0] >= len(BURST):
                memory.printed('end')
        if clock[0] >= seconds:
            raise Finished
        return [], [], []
    monkeypatch.setattr(client_module.os, 'isatty', lambda fd: False)
    monkeypatch.setattr(client_module, 'select', SimpleNamespace(select=idle))
    monkeypatch.setattr(client_module, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda delay: None))
    try:
        with pytest.raises(Finished):
            terminal_bridge(memory, 'conversation', 1)
    finally:
        memory.close()
    return memory, capsys.readouterr().out


def test_a_steady_burst_is_read_faster_and_nothing_is_lost(monkeypatch, capsys):
    memory, text = burst(monkeypatch, capsys, per_tick=8000)           # 100,000 characters a second for six seconds
    assert check_nothing_twice_and_gaps_marked(text) == 0 and client_module.GAP not in text
    assert not any(trimmed for _, _, trimmed in memory.fetches)
    during = [at for at, _, _ in memory.fetches if 3.5 <= at < 7.5]
    assert len(during) >= 40, len(during)                              # above BUSY a second: the usual rate
    assert 100000 > client_module.BUSY * client_module.HIDDEN_FETCH
    assert len([at for at, _, _ in memory.fetches if at >= 9.5]) <= 3   # quiet again: once a second again


def test_a_burst_too_fast_to_keep_is_shown_with_the_gap_marked(monkeypatch, capsys):
    memory, text = burst(monkeypatch, capsys, per_tick=len(BURST))      # all 600,000 characters at once
    assert check_nothing_twice_and_gaps_marked(text) == 1               # one notice, exactly where output is missing
    assert [trimmed for _, _, trimmed in memory.fetches].count(True) == 1
    kept = numbered(text)[1]
    assert kept[-1] == TOKENS - 1 and len(kept) >= 262144 // 8 - 1      # everything the service still had


def test_a_viewer_that_starts_late_is_not_told_of_a_gap(monkeypatch, capsys):
    """Opening a long conversation shows what the service still has, as before: nothing was shown before it."""
    memory = Memory()
    memory.clock = [0.0]
    memory.printed(BURST + 'end')
    memory.status = lambda ident: {'generation': 1, 'state': 'stopped'}
    monkeypatch.setattr(client_module.os, 'isatty', lambda fd: False)
    try:
        terminal_bridge(memory, 'conversation', 1)
    finally:
        memory.close()
    text = capsys.readouterr().out
    assert client_module.GAP not in text and len(text) == 262144 and text.endswith('end')
