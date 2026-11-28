"""Four gaps an independent review found in DREAM-601 (DREAM-610).

1. Stop signalled a conversation's processes in one loop, the conversation's own process last. One process it
   was not allowed to signal -- something the conversation started with sudo -- raised out of that loop, so Stop did
   nothing at all. Each process is now handled on its own and the conversation says what was left running.
2. "Stop all and close" sent an ordinary stop for a conversation the window still believed live. If the background
   service had restarted, that left the process running and the window closed anyway.
3. A terminal viewer's output read named no process generation. One made just after Recover replaced the process
   showed the new process's output in the old view.
4. A selection that failed on its way to the service left the visible terminal on the slow fetch rate.

Real conversation processes on real PTYs, the real service and client; no model, no window. The window's methods
run on stand-ins under the system Python, which has the GTK bindings.
"""
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from dream.workspaces import client as client_module
from dream.workspaces import host as host_module
from dream.workspaces import worker as worker_module
from dream.workspaces.client import Client, terminal_bridge
from dream.workspaces.host import ORPHAN_ENDED, Host
from dream.workspaces.registry import private_dir
from dream.workspaces.worker import Worker, process_identity, same_process
from test_workspace_host_crash_425 import kill_exact

APP = Path(__file__).resolve().parents[1]
REQUEST = {'kind': 'provider', 'provider': 'anthropic', 'model': 'fixture', 'shared_signin': False}


def wait_for(probe, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError('condition did not become true')


# --- 1. one process that cannot be signalled no longer keeps the rest, or the conversation itself, running ---

FAMILY = r'''
import os, signal, subprocess, sys
from pathlib import Path
events = Path(os.environ['DREAM_FIXTURE_EVENTS'])
name = sys.argv[1]
def note(kind):
    with events.open('a') as stream:
        stream.write(kind + '\n')
def term(*_):
    note(name + ':term')
    os._exit(0)
signal.signal(signal.SIGHUP, signal.SIG_IGN)        # like a real conversation, it outlives its terminal
signal.signal(signal.SIGTERM, term)
if name == 'parent':
    for _ in range(2):
        note('child:%d' % subprocess.Popen([sys.executable, __file__, 'child']).pid)
note(name + ':ready')
while True:
    signal.pause()
'''


@pytest.fixture
def family(tmp_path, monkeypatch):
    """A conversation whose process has started two programs of its own."""
    events = tmp_path / 'events'
    monkeypatch.setenv('DREAM_FIXTURE_EVENTS', str(events))
    script = tmp_path / 'family.py'
    script.write_text(FAMILY)
    (tmp_path / 'project').mkdir()
    started, children = [], []

    def factory(command, folder, env):
        started.append(Worker([sys.executable, str(script), 'parent'], folder, env))
        return started[-1]

    def seen():
        return events.read_text().split() if events.exists() else []
    host = Host(sys.executable, APP, tmp_path / 'host', worker_factory=factory)
    ident = host.dispatch({'op': 'create', 'request': {'workspace': str(tmp_path / 'project'), 'choice': REQUEST}})['id']
    try:
        wait_for(lambda: seen().count('child:ready') == 2 and 'parent:ready' in seen())
        children.extend(process_identity(int(event[6:])) for event in seen() if event[6:].isdigit())
        assert len(children) == 2 and all(children)
        yield SimpleNamespace(host=host, id=ident, worker=started[0], children=children, seen=seen, factory=factory,
                              root=tmp_path / 'host', row=lambda: host.registry.row(ident))
    finally:
        for worker in started:
            if worker.proc.poll() is None:
                worker.proc.kill()
            worker.proc.wait(5)
            worker.close()
        for birth in children:
            kill_exact(birth)


def out_of_reach(patch, refused, another_user):
    """As if `refused` could not be signalled (the system says no) and `another_user` ran as someone else."""
    real_open, real_send, opened = os.pidfd_open, signal.pidfd_send_signal, {}
    attempts = []

    def pidfd_open(pid, *args):
        fd = real_open(pid, *args)
        opened[fd] = pid
        return fd

    def pidfd_send_signal(fd, *args):
        attempts.append(opened.get(fd))
        if opened.get(fd) == refused['pid']:
            raise PermissionError(1, 'Operation not permitted')
        return real_send(fd, *args)
    real_owner = getattr(worker_module, 'process_owner', lambda pid: os.getuid())
    patch.setattr(worker_module.os, 'pidfd_open', pidfd_open)
    patch.setattr(worker_module.signal, 'pidfd_send_signal', pidfd_send_signal)
    patch.setattr(worker_module, 'process_owner',
                  lambda pid: os.getuid() + 1 if pid == another_user['pid'] else real_owner(pid), raising=False)
    return attempts


def alive(birth):
    return same_process(process_identity(birth['pid']), birth)


def test_stop_reaches_the_conversation_past_processes_it_may_not_signal(family, monkeypatch):
    refused, another_user = family.children
    root = family.worker.proc.pid
    with monkeypatch.context() as patch:
        attempts = out_of_reach(patch, refused, another_user)
        outcome = family.worker.stop()                       # used to raise PermissionError before reaching the root
    assert {birth['pid']: what for birth, what in outcome} == {
        refused['pid']: 'refused', another_user['pid']: 'user', root: 'signalled'}
    assert outcome[-1][0]['pid'] == root                     # its own process last, as before
    assert another_user['pid'] not in attempts               # one that runs as someone else is not even tried
    assert family.worker.proc.wait(5) == 0 and family.seen().count('parent:term') == 1
    time.sleep(0.1)
    assert alive(refused) and alive(another_user) and 'child:term' not in family.seen()


def test_a_stopped_conversation_says_what_its_stop_could_not_reach(family, monkeypatch):
    refused, another_user = family.children
    with monkeypatch.context() as patch:
        out_of_reach(patch, refused, another_user)
        answer = family.host.dispatch({'op': 'stop', 'id': family.id, 'generation': 1})
    assert answer['state'] == 'stopping' and host_module.LEFT_RUNNING in answer['error'], answer
    assert f"process {refused['pid']} (the system refused)" in answer['error']
    assert f"process {another_user['pid']} (it runs as another user)" in answer['error']
    assert 'closed from the system' in answer['error']
    family.worker.proc.wait(5)
    family.host.poll()                                       # the conversation itself has ended
    assert family.row()['state'] == 'stopped' and family.row()['error'] == answer['error']   # ... and still says so


def test_a_process_whose_parent_ended_first_is_not_signalled_and_is_named(family, monkeypatch):
    """Between listing the processes and reaching one, its parent can end: it is then no longer provably this
    conversation's, so it is left alone as before -- but no longer without a word."""
    drifted, other = family.children
    real, asked = worker_module.descendant, {}

    def descendant(pid, ancestor):
        asked[pid] = asked.get(pid, 0) + 1
        return real(pid, ancestor) if pid != drifted['pid'] or asked[pid] == 1 else False
    with monkeypatch.context() as patch:
        patch.setattr(worker_module, 'descendant', descendant)
        answer = family.host.dispatch({'op': 'stop', 'id': family.id, 'generation': 1})
    assert f"process {drifted['pid']} (its parent ended first" in (answer['error'] or ''), answer
    assert str(other['pid']) not in answer['error']
    family.worker.proc.wait(5)
    time.sleep(0.1)
    assert alive(drifted) and family.seen().count('child:term') == 1


def test_an_ordinary_stop_reaches_everything_and_says_nothing_more(family):
    answer = family.host.dispatch({'op': 'stop', 'id': family.id, 'generation': 1})
    assert answer['state'] == 'stopping' and answer['error'] is None
    family.worker.proc.wait(5)
    wait_for(lambda: family.seen().count('child:term') == 2)
    family.host.poll()
    assert family.row()['state'] == 'stopped' and family.row()['error'] is None


def test_a_leftover_that_ends_says_what_its_stop_could_not_reach(family, monkeypatch):
    refused, another_user = family.children
    family.worker.close()                                    # the service that started it is gone
    service = Host(sys.executable, APP, family.root, worker_factory=family.factory)
    service.registry.abandoned()
    with monkeypatch.context() as patch:
        out_of_reach(patch, refused, another_user)
        answer = service.dispatch({'op': 'stop', 'id': family.id, 'generation': 1, 'leftover': True})
    assert answer['error'] == host_module.ORPHAN_STOPPING, answer
    assert family.worker.proc.wait(5) == 0
    service.poll()
    ended = service.registry.row(family.id)['error']
    assert ended.startswith(ORPHAN_ENDED + ' ' + host_module.LEFT_RUNNING), ended
    assert str(refused['pid']) in ended and str(another_user['pid']) in ended
    assert ended not in host_module.LEFTOVER_ALIVE           # the window treats it as ended, with the note


def test_process_owner_reads_the_real_user():
    assert worker_module.process_owner(os.getpid()) == os.getuid()
    assert worker_module.process_owner(2 ** 22 + 4321) is None               # no such process


# --- 3. a viewer's read is bound to the process generation it shows ---

VIEWED = r'''
import os, sys
from pathlib import Path
if Path(sys.argv[1]).parent.name == '1':
    print('first process ready', flush=True)
else:
    print('SECOND-PROCESS ' * 40, flush=True)
for line in sys.stdin:
    if line.strip() == 'die':
        os._exit(3)
'''


def serve(root, script):
    def factory(command, workspace, env):
        return Worker([sys.executable, script, command[-2]], workspace, env)
    Host(sys.executable, APP, root, worker_factory=factory).serve()


@pytest.fixture
def service(tmp_path):
    root = private_dir(tmp_path / 'host')
    script = tmp_path / 'viewed.py'
    script.write_text(VIEWED)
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
        (tmp_path / 'project').mkdir()
        ident = client.create({'workspace': str(tmp_path / 'project'), 'choice': REQUEST})['id']
        wait_for(lambda: 'first process ready' in client.terminal(ident)['text'])
        client.select(ident)
        yield client, ident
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


def pretend_clock(monkeypatch, events=(), seconds=6):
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


def test_a_viewer_never_shows_the_output_of_the_process_that_replaced_its_own(service, monkeypatch, capsys):
    """The viewer program as the window starts it. Its status answer is up to 0.4 s old; Recover lands in that gap."""
    client, ident = service
    control = Client(sys.executable, APP, client.root)

    def replaced():
        control.input(ident, 1, 'die\n')
        wait_for(lambda: control.status(ident)['state'] == 'recoverable')
        assert control.recover(ident, 1)['generation'] == 2
        wait_for(lambda: 'SECOND-PROCESS' in control.terminal(ident)['text'])
    pretend_clock(monkeypatch, events=[(1.0, replaced)])
    monkeypatch.setattr(sys, 'argv', ['client', 'terminal', '--python', sys.executable, '--cwd', str(APP),
                                      '--state-root', str(client.root), '--id', ident, '--generation', '1'])
    client_module.main()                                     # it leaves by itself, as on any generation change
    shown = capsys.readouterr()
    assert 'first process ready' in shown.out
    assert 'SECOND-PROCESS' not in shown.out, shown.out[-300:]
    assert 'disconnected' not in shown.err


def test_the_service_answers_a_read_for_a_replaced_process_plainly(service):
    client, ident = service
    assert client._call('terminal', id=ident, after=0, generation=1)['text'].startswith('first process ready')
    assert client._call('terminal', id=ident, after=0, generation=7) == {
        'text': '', 'next': 0, 'trimmed': False, 'replaced': True}
    assert 'first process ready' in client.terminal(ident)['text']          # a read that names none: as before
    with pytest.raises(ValueError):
        client._call('terminal', id=ident, after=0, generation='1')


class Older:
    """A service from before DREAM-610: a read for a replaced process is refused with an error."""
    def __init__(self, replaced):
        self.replaced, self.generation, self.reads = replaced, 1, 0

    def status(self, ident):
        return {'generation': self.generation, 'state': 'running'}

    def terminal(self, ident, after):
        self.reads += 1
        if self.reads == 1:
            return {'text': 'first process ', 'next': 14, 'trimmed': False}
        if self.replaced:
            self.generation = 2
        raise ValueError('Conversation changed; refresh before acting')


def test_a_viewer_leaves_quietly_when_an_older_service_refuses_the_read(monkeypatch, capsys):
    pretend_clock(monkeypatch)
    terminal_bridge(Older(replaced=True), 'conversation', 1)                 # no error: its process was replaced
    assert capsys.readouterr().out == 'first process '
    with pytest.raises(ValueError, match='Conversation changed'):            # the same error for another reason
        terminal_bridge(Older(replaced=False), 'conversation', 1)


# --- 2 and 4. the window ---

WINDOW = r"""
import threading
from types import SimpleNamespace
import dream.desktop.workspace_window as ww
import dream.workspaces.host as host
from dream.workspaces.host import ORPHAN_ENDED, ORPHAN_REFUSED, ORPHAN_RUNNING, ORPHAN_STOPPING

LEFT_RUNNING = getattr(host, 'LEFT_RUNNING', 'Dream could not stop everything this conversation started.')

clock = [0.0]
ww.time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
ABANDONED = 'Workspace host stopped; previous action outcomes are unknown'

class Widget:
    text = None
    def set_text(self, text):
        self.text = text
    def __getattr__(self, name):
        return lambda *args, **kwargs: None

class Restarted:
    '''The service restarted after the window last looked: it does not own the process, and an ordinary stop
    leaves it running.'''
    def __init__(self, rows, answers):
        self.rows, self.answers, self.stops, self.shut = rows, list(answers), [], 0
    def stop(self, ident, generation, **extra):
        self.stops.append((ident, generation, extra))
        self.rows[ident].update(state='recoverable', error=self.answers.pop(0))
        return dict(self.rows[ident])
    def list(self):
        for row in self.rows.values():
            if row.get('error') == ORPHAN_STOPPING:
                row['error'] = self.answers.pop(0)            # what the next poll of the service finds
        return {'sessions': [dict(row) for row in self.rows.values()]}
    def shutdown(self):
        self.shut += 1

def closing(answers, client=Restarted):
    row = dict(id='a', generation=4, title='Long job', state='running', error=None)      # as the window last saw it
    closed = []
    stand_in = SimpleNamespace(conversations={'a': ww.Conversation(row=dict(row))}, client=client({'a': row}, answers),
                               closing=False, closed=closed, rail_message=Widget(), destroy=lambda: closed.append(True),
                               _async=lambda work, done: done(work(), None))
    ww.WorkspaceWindow._stop_all_saved(stand_in)
    return stand_in

# Still running under the new service: Stop all asks for it by name, and closes only once it has ended.
win = closing([ORPHAN_RUNNING, ORPHAN_STOPPING, ORPHAN_STOPPING, ORPHAN_ENDED])
assert win.client.stops == [('a', 4, {}), ('a', 4, {'leftover': True})], win.client.stops
assert win.closed == [True] and win.client.shut == 1 and clock[0] >= 0.5, (win.closed, clock)

# Refused: the window stays open once and shows the reason; the next Stop all closes.
win = closing([ORPHAN_RUNNING, ORPHAN_REFUSED['older']])
assert not win.closed and win.closing is False and win.client.shut == 0
assert 'Long job' in win.rail_message.text and 'older Dream' in win.rail_message.text, win.rail_message.text
win.conversations['a'].row = dict(win.client.rows['a'])
ww.WorkspaceWindow._stop_all_saved(win)
assert win.closed == [True] and len(win.client.stops) == 2

# The service already refused it before this window looked again: the reason is shown once here too.
win = closing([ORPHAN_REFUSED['user']])
assert not win.closed and 'another user' in win.rail_message.text and len(win.client.stops) == 1

# Already gone: nothing to ask for; the window closes.
win = closing([ABANDONED])
assert win.client.stops == [('a', 4, {})] and win.closed == [True]

# It never ends: the window stays open and names it, as for any conversation.
clock[0] = 0.0
win = closing([ORPHAN_RUNNING] + [ORPHAN_STOPPING] * 200)
assert not win.closed and 'had not stopped' in win.rail_message.text and win.client.shut == 0

# A conversation this service runs stops, but something it started could not be reached: said once, then closes.
class Owned(Restarted):
    def stop(self, ident, generation, **extra):
        self.stops.append((ident, generation, extra))
        self.rows[ident]['state'] = 'stopping'
        return dict(self.rows[ident])
    def list(self):
        self.rows['a'].update(state='stopped', error=self.answers[0])
        return {'sessions': [dict(row) for row in self.rows.values()]}
note = LEFT_RUNNING + ' Left running: process 4242 (it runs as another user). That has to be closed from the system.'
win = closing([note], client=Owned)
assert not win.closed and 'process 4242' in win.rail_message.text, win.rail_message.text
win.conversations['a'].row = dict(win.client.rows['a'])
ww.WorkspaceWindow._stop_all_saved(win)
assert win.closed == [True] and win.client.stops == [('a', 4, {})]
win = closing([None], client=Owned)                             # nothing left behind: closes, as before
assert win.closed == [True] and win.client.shut == 1

# ---- 4. a selection that did not reach the service is sent again ----
class Service:
    def __init__(self, stored, failures=0):
        self.selection, self.failures, self.selects = stored, failures, []
        self.listed = [dict(id='a', generation=1, state='running'), dict(id='b', generation=1, state='running')]
    def select(self, ident, view='chat'):
        self.selects.append((ident, view))
        if self.failures:
            self.failures -= 1
            raise ConnectionResetError(104, 'Connection reset by peer')
        self.selection = dict(id=ident, view=view)
    def list(self):
        return {'sessions': [dict(row) for row in self.listed], 'selection': self.selection and dict(self.selection)}
    def attach(self, ident, generation):
        return dict(base='http://127.0.0.1:1', token='fixture')

ww.session_status = lambda base, token: {}

def looking_at(ident, client, view='chat'):
    said = []
    def run(work, done):
        try:
            value, error = work(), None
        except Exception as exc:
            value, error = None, str(exc)
        done(value, error)
    stand_in = SimpleNamespace(
        conversations={name: ww.Conversation(row=dict(id=name, generation=1, state='running')) for name in 'ab'},
        active_id=ident, client=client, stopped=False, settings_view=None, _host_ready=True, _host_polling=False,
        _selection_serial=0, _selection_saving=0, _selection_lock=threading.Lock(), _async=run, said=said,
        status=said.append, rail_message=Widget(), host_retry=Widget(), _accept_rows=lambda payload: None,
        _attach_slot=lambda *args, **kwargs: None, connected=False, creating=False)
    stand_in.conversations[ident].view = view
    stand_in._persist_selection = lambda slot: ww.WorkspaceWindow._persist_selection(stand_in, slot)
    stand_in._reconcile_selection = lambda payload, serial: ww.WorkspaceWindow._reconcile_selection(
        stand_in, payload, serial)
    return stand_in

# The owner switches from a to b; the request is lost on its way. The next poll sends it again; then it rests.
client = Service(stored=dict(id='a', view='chat'), failures=1)
win = looking_at('b', client)
win._persist_selection(win.conversations['b'])
assert client.selection == dict(id='a', view='chat') and 'Selection was not saved' in win.said[-1]
ww.WorkspaceWindow._poll(win)
assert client.selects == [('b', 'chat'), ('b', 'chat')] and client.selection == dict(id='b', view='chat')
ww.WorkspaceWindow._poll(win)
ww.WorkspaceWindow._poll(win)
assert len(client.selects) == 2 and win._selection_saving == 0          # the service has it: nothing more is sent

# The view counts too (Chat or the nested one), since the service restores it at the next start.
client = Service(stored=dict(id='b', view='chat'))
win = looking_at('b', client, view='nested')
ww.WorkspaceWindow._poll(win)
assert client.selects == [('b', 'nested')]

# An answer from before a newer selection is not acted on: only the newest selection is ever sent.
client = Service(stored=dict(id='a', view='chat'))
win = looking_at('b', client)
stale, started_from = client.list(), win._selection_serial
win._persist_selection(win.conversations['b'])                 # reaches the service
ww.WorkspaceWindow._reconcile_selection(win, stale, started_from)
assert client.selects == [('b', 'chat')]

# Not while one is on its way, and not for a conversation the service does not list.
win = looking_at('b', Service(stored=dict(id='a', view='chat')))
win._selection_saving = 1
ww.WorkspaceWindow._poll(win)
assert win.client.selects == []
win = looking_at('b', Service(stored=dict(id='a', view='chat')))
win.client.listed = [dict(id='a', generation=1, state='running')]
ww.WorkspaceWindow._poll(win)
assert win.client.selects == []
print('PASS: window 610')
"""


@pytest.mark.skipif(not Path('/usr/bin/python3').exists(), reason='system Python with GTK bindings')
def test_stop_all_waits_for_every_conversation_and_a_lost_selection_is_sent_again():
    probe = subprocess.run(['/usr/bin/python3', '-c', 'import gi'], capture_output=True)
    if probe.returncode:
        pytest.skip('system Python has no GTK bindings')
    env = dict(os.environ, PYTHONPATH=str(APP), NO_AT_BRIDGE='1')
    result = subprocess.run(['/usr/bin/python3', '-c', WINDOW], cwd=APP, env=env, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
    assert 'PASS: window 610' in result.stdout
