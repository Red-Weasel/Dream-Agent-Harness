"""Stop ends a conversation that an earlier background service left running (DREAM-601, owner decision).

When the background service dies, its conversations' processes can live on. A new service shows such a
conversation as still running, and used to be unable to end it: a service never signals a process it did not start.
Now the owner's Stop on that conversation ends it -- and nothing else does. Before any signal the service proves
the process is that conversation's own: the saved birth (pid, start time, boot) and a mark saved at its launch
that only that process carries in its environment. Anything short of that proof signals nothing and says why.

Real conversation processes on real PTYs, the real service and registry; no model, no window (the window's two
methods run on a stand-in under the system Python, which has the GTK bindings).
"""
import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from dream.workspaces import host as host_module
from dream.workspaces import worker as worker_module
from dream.workspaces.client import Client
from dream.workspaces.host import ORPHAN_ENDED, ORPHAN_RUNNING, Host
from dream.workspaces.worker import Worker, orphan_alive, process_identity, same_process

APP = Path(__file__).resolve().parents[1]
CONVERSATION = r'''
import os, signal
from pathlib import Path
events = Path(os.environ['DREAM_FIXTURE_EVENTS'])
def note(kind):
    with events.open('a') as stream:
        stream.write(kind + '\n')
def term(*_):
    note('term')
    os._exit(0)
signal.signal(signal.SIGHUP, signal.SIG_IGN)        # like a real conversation, it outlives its terminal
signal.signal(signal.SIGTERM, term)
note('ready')
while True:
    signal.pause()
'''


def wait_for(probe, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError('condition did not become true')


@pytest.fixture
def leftover(tmp_path, monkeypatch):
    """A conversation started by one service that is then gone, and the new service that finds it."""
    events = tmp_path / 'events'
    monkeypatch.setenv('DREAM_FIXTURE_EVENTS', str(events))
    script = tmp_path / 'conversation.py'
    script.write_text(CONVERSATION)
    workspace = tmp_path / 'project'
    workspace.mkdir()
    started = []

    def factory(command, folder, env):
        started.append(Worker([sys.executable, str(script)], folder, env))
        return started[-1]

    def seen():
        return events.read_text().split() if events.exists() else []
    earlier = Host(sys.executable, APP, tmp_path / 'host', worker_factory=factory)
    ident = earlier.dispatch({'op': 'create', 'request': {'workspace': str(workspace), 'choice': {
        'kind': 'provider', 'provider': 'anthropic', 'model': 'fixture', 'shared_signin': False}}})['id']
    try:
        wait_for(lambda: seen() == ['ready'])
        started[0].close()                      # the earlier service is gone: its end of the terminal closes
        del earlier
        service = Host(sys.executable, APP, tmp_path / 'host', worker_factory=factory)   # reads what the first saved
        service.registry.abandoned()                                                      # as serve() does at start-up
        yield SimpleNamespace(service=service, id=ident, process=started[0].proc, seen=seen,
                              row=lambda: service.registry.row(ident),
                              stop=lambda **extra: service.dispatch({'op': 'stop', 'id': ident, 'generation': 1, **extra}))
    finally:
        for worker in started:
            if worker.proc.poll() is None:
                worker.proc.kill()
            worker.proc.wait(5)
            worker.close()


def test_only_the_owners_stop_ends_a_process_an_earlier_service_left_running(leftover):
    service, process = leftover.service, leftover.process
    assert leftover.row()['state'] == 'recoverable' and process.poll() is None      # start-up left it running
    service.dispatch({'op': 'list'})
    assert process.poll() is None                                                    # listing left it running
    service.poll()
    assert leftover.row()['error'] == ORPHAN_RUNNING and 'press Stop to end it' in ORPHAN_RUNNING
    service.dispatch({'op': 'status', 'id': leftover.id})
    assert process.poll() is None                                                    # the poll left it running
    assert leftover.stop()['error'] == ORPHAN_RUNNING                                # a stop that does not say so
    with pytest.raises(ValueError, match='Previous process may still be running'):
        service.dispatch({'op': 'recover', 'id': leftover.id, 'generation': 1})
    time.sleep(0.1)
    assert process.poll() is None and leftover.seen() == ['ready']                   # nothing so far signalled it

    answer = leftover.stop(leftover=True)                                            # the owner's Stop
    assert answer['error'] == host_module.ORPHAN_STOPPING and answer['state'] == 'recoverable'
    assert process.wait(5) == 0 and leftover.seen() == ['ready', 'term']             # asked politely; it ended
    service.poll()                                                                   # the very next poll sees it
    assert leftover.row()['error'] == ORPHAN_ENDED
    recovered = service.dispatch({'op': 'recover', 'id': leftover.id, 'generation': 1})   # reopened as today
    assert recovered['generation'] == 2 and recovered['state'] == 'starting'
    service.dispatch({'op': 'stop', 'id': leftover.id, 'generation': 2})
    wait_for(lambda: service.poll() or leftover.row()['state'] == 'stopped')


def test_another_process_under_the_same_number_is_not_signalled_and_the_answer_says_so(leftover):
    service, process = leftover.service, leftover.process
    saved = leftover.row()['worker_identity']
    assert orphan_alive(saved)
    saved['start'] += 1                              # the saved process is gone; its number is in use by another
    answer = leftover.stop(leftover=True)
    assert answer['error'] == host_module.ORPHAN_GONE and 'there was nothing to stop' in answer['error']
    saved['start'] -= 1

    marks = leftover.row()['worker_mark']
    leftover.row()['worker_mark'] = 'f' * 32         # the right birth, but not the process this launch marked
    answer = leftover.stop(leftover=True)
    assert answer['error'] == host_module.ORPHAN_REFUSED['unproven'] and 'Dream left it alone' in answer['error']
    leftover.row()['worker_mark'] = marks

    other = dict(leftover.row(), id='another-conversation')      # the right mark, on another conversation's record
    service.registry.data['sessions'][other['id']] = other
    answer = service.dispatch({'op': 'stop', 'id': other['id'], 'generation': 1, 'leftover': True})
    assert answer['error'] == host_module.ORPHAN_REFUSED['unproven']

    time.sleep(0.1)
    assert process.poll() is None and leftover.seen() == ['ready']
    service.orphans_checked = float('-inf')
    service.poll()                                   # a poll does not put "press Stop" back over the reason
    assert service.registry.row(other['id'])['error'] == host_module.ORPHAN_REFUSED['unproven']


def test_a_record_from_an_older_dream_is_not_signalled_and_says_it_must_end_on_its_own(leftover):
    service, process = leftover.service, leftover.process
    del leftover.row()['worker_mark']                # what a Dream before DREAM-601 saved: the birth only
    service.poll()
    assert leftover.row()['error'] == ORPHAN_RUNNING
    answer = leftover.stop(leftover=True)
    assert answer['error'] == host_module.ORPHAN_REFUSED['older']
    assert 'older Dream' in answer['error'] and 'end on its own or be closed from the system' in answer['error']
    time.sleep(0.1)
    assert process.poll() is None and leftover.seen() == ['ready']
    process.terminate()                              # it ends by itself later
    process.wait(5)
    service.orphans_checked = float('-inf')
    service.poll()
    assert leftover.row()['error'] == ORPHAN_ENDED


def test_a_process_of_another_user_is_not_signalled(leftover, monkeypatch):
    service, process = leftover.service, leftover.process
    saved, mark = leftover.row()['worker_identity'], leftover.row()['worker_mark']
    assert worker_module.leftover_refusal(saved, leftover.id, mark) is None          # proven, as it stands
    with monkeypatch.context() as patch:
        patch.setattr(worker_module.os, 'getuid', lambda: os.geteuid() + 1)          # as seen by another user
        assert worker_module.leftover_refusal(saved, leftover.id, mark) == 'user'
    monkeypatch.setattr(host_module, 'leftover_refusal', lambda *_: 'user')
    answer = leftover.stop(leftover=True)
    assert answer['error'] == host_module.ORPHAN_REFUSED['user'] and 'another user' in answer['error']
    time.sleep(0.1)
    assert process.poll() is None and leftover.seen() == ['ready']


def test_the_proof_needs_the_saved_birth_and_the_mark():
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                               env=dict(os.environ, DREAM_WORKSPACE_SESSION_ID='a', **{worker_module.MARK: 'm' * 32}))
    try:
        saved = process_identity(process.pid)
        wait_for(lambda: worker_module.leftover_refusal(saved, 'a', 'm' * 32) is None)
        assert worker_module.leftover_refusal(saved, 'a', None) == 'older'
        assert worker_module.leftover_refusal(saved, 'a', 'n' * 32) == 'unproven'
        assert worker_module.leftover_refusal(saved, 'b', 'm' * 32) == 'unproven'
        assert worker_module.leftover_refusal(dict(saved, start=saved['start'] + 1), 'a', 'm' * 32) == 'gone'
        assert worker_module.leftover_refusal(dict(saved, boot='another-boot'), 'a', 'm' * 32) == 'gone'
        assert worker_module.leftover_refusal(None, 'a', 'm' * 32) == 'gone'
        assert process.poll() is None                                                # looked at, never touched
    finally:
        process.kill()
        process.wait()
    assert worker_module.leftover_refusal(saved, 'a', 'm' * 32) == 'gone'


# --- the whole path: a service killed outright, a new one, and the client the window uses ---

def scenario(root):
    """Run as its own process so it can adopt and reap the leftover, as the system does for a real one."""
    from test_workspace_host_crash_425 import HOST_LAUNCHER, kill_exact, reap
    assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0      # PR_SET_CHILD_SUBREAPER, here only
    launcher, backend, events_path = root / 'host_launcher.py', root / 'conversation.py', root / 'events'
    launcher.write_text(HOST_LAUNCHER)
    backend.write_text(CONVERSATION)
    env = {key: value for key, value in os.environ.items() if not key.startswith('DREAM_')}
    env.update(PYTHONPATH=str(APP), DREAM_FIXTURE_EVENTS=str(events_path))
    client = Client(sys.executable, APP, root / 'host')
    hosts, workers = [], []

    def launch_host():
        process = subprocess.Popen([sys.executable, str(launcher), str(client.root), str(backend), str(APP)],
                                   env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        hosts.append((process, process_identity(process.pid)))

        def ready():
            try:
                return client._call('ping')['pid'] == process.pid
            except (FileNotFoundError, ConnectionRefusedError):
                return False
        wait_for(ready)
        return hosts[-1]

    def seen():
        return events_path.read_text().split() if events_path.exists() else []

    def alive(birth):
        return same_process(process_identity(birth['pid']), birth)

    try:
        first, first_birth = launch_host()
        (root / 'project').mkdir()
        row = client.create({'workspace': str(root / 'project'), 'choice': {
            'kind': 'provider', 'provider': 'openai', 'model': 'fixture-model', 'shared_signin': False}})
        birth = process_identity(row['worker_pid'])
        workers.append(birth)
        wait_for(lambda: seen() == ['ready'])
        kill_exact(first_birth)                                              # the service dies outright
        assert first.wait(timeout=5) == -signal.SIGKILL and alive(birth)

        launch_host()
        assert client.status(row['id'])['state'] == 'recoverable' and alive(birth)          # start-up
        client.list()
        wait_for(lambda: client.status(row['id'])['error'] == ORPHAN_RUNNING)               # a poll has looked
        client.stop(row['id'], row['generation'])                                           # not the owner's Stop
        time.sleep(0.2)
        assert alive(birth) and seen() == ['ready']                          # start-up, list, poll: none signalled it

        answer = client.stop(row['id'], row['generation'], leftover=True)
        assert answer['error'] == host_module.ORPHAN_STOPPING, answer
        reap(birth['pid'])
        assert seen() == ['ready', 'term'] and process_identity(birth['pid']) is None
        wait_for(lambda: client.status(row['id'])['error'] == ORPHAN_ENDED)
        recovered = client.recover(row['id'], row['generation'])
        workers.append(process_identity(recovered['worker_pid']))
        assert recovered['generation'] == row['generation'] + 1
        client.stop(row['id'], recovered['generation'])
        wait_for(lambda: client.status(row['id'])['state'] == 'stopped')
        print('PASS: the owner\'s Stop ended the leftover; nothing else touched it')
    finally:
        for process, identity in hosts:
            kill_exact(identity)
            process.wait(timeout=5)
        for identity in workers:
            kill_exact(identity)
            if identity and process_identity(identity['pid']) is not None:
                reap(identity['pid'])


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux pidfd, PTY and subreaper integration')
def test_stop_over_the_socket_ends_the_leftover_of_a_killed_service(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(APP))
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--scenario', str(tmp_path)],
                            env=env, cwd=APP, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith('PASS: the owner\'s Stop ended the leftover')


# --- the window: Stop is offered for such a conversation, and Stop all ends it too ---

WINDOW = r"""
from types import SimpleNamespace
import dream.desktop.workspace_window as ww
from dream.workspaces.host import ORPHAN_ENDED, ORPHAN_GONE, ORPHAN_REFUSED, ORPHAN_RUNNING, ORPHAN_STOPPING

class Widget:
    def __init__(self):
        self.sensitive, self.text = None, None
    def set_sensitive(self, value):
        self.sensitive = value
    def set_text(self, text):
        self.text = text
    def set_tooltip_text(self, text):
        pass

class Client:
    def __init__(self, rows, answers=()):
        self.rows, self.answers, self.stops, self.shut = rows, list(answers), [], 0
    def stop(self, ident, generation, **extra):
        self.stops.append((ident, generation, extra))
        if extra.get('leftover'):
            self.rows[ident]['error'] = self.answers.pop(0)
        else:
            self.rows[ident]['state'] = 'stopping'
        return dict(self.rows[ident])
    def list(self):
        for row in self.rows.values():
            if row.get('error') == ORPHAN_STOPPING:
                row['error'] = self.answers.pop(0)            # what the next poll of the service finds
        return {'sessions': [dict(row) for row in self.rows.values()]}
    def shutdown(self):
        self.shut += 1

def window(rows, **client):
    names = ('selected_conversation_title', 'stop_selected', 'recover_selected', 'rename_selected',
             'delete_selected', 'rail_message')
    closed = []
    stand_in = SimpleNamespace(
        conversations={ident: ww.Conversation(row=row) for ident, row in rows.items()}, active_id=next(iter(rows)),
        _action_pending=set(), client=Client(rows, **client), closing=False, closed=closed,
        destroy=lambda: closed.append(True), _async=lambda work, done: done(work(), None),
        **{name: Widget() for name in names})
    stand_in._update_controls = lambda: ww.WorkspaceWindow._update_controls(stand_in)
    stand_in._accept_rows = lambda payload: [stand_in.conversations[row['id']].__setattr__('row', dict(row))
                                             for row in payload['sessions']]
    stand_in._update_controls()
    return stand_in

def row(error, state='recoverable', ident='a'):
    return dict(id=ident, generation=4, title='Long job', state=state, error=error)

# Stop is offered where the service says its earlier process still runs and can be ended, and nowhere new.
for error, offered in ((ORPHAN_RUNNING, True), (ORPHAN_STOPPING, True), (ORPHAN_ENDED, False), (ORPHAN_GONE, False),
                       (ORPHAN_REFUSED['older'], False), (ORPHAN_REFUSED['user'], False), (None, False),
                       ('Its process from before Dream\'s background service restarted is still running. Dream does '
                        'not stop a process it did not start; Recover becomes available when that process ends.', False),
                       ('Workspace host stopped; previous action outcomes are unknown', False)):
    assert window({'a': row(error)}).stop_selected.sensitive is offered, error
assert window({'a': row(None, state='running')}).stop_selected.sensitive is True
assert ww.leftover_running(row(ORPHAN_RUNNING)) and not ww.leftover_running(row(ORPHAN_RUNNING, state='stopping'))

# Pressing it asks the service to end that process, and the conversation then says what happened.
win = window({'a': row(ORPHAN_RUNNING)}, answers=[ORPHAN_STOPPING])
ww.WorkspaceWindow.session_action(win, 'stop')
assert win.client.stops == [('a', 4, {'leftover': True})], win.client.stops
assert win.rail_message.text == ORPHAN_STOPPING and win.stop_selected.sensitive is True
win = window({'a': row(ORPHAN_RUNNING)}, answers=[ORPHAN_REFUSED['older']])
ww.WorkspaceWindow.session_action(win, 'stop')
assert 'older Dream' in win.rail_message.text and win.stop_selected.sensitive is False

# A conversation this service runs is stopped exactly as before.
win = window({'a': row(None, state='running')})
ww.WorkspaceWindow.session_action(win, 'stop')
assert win.client.stops == [('a', 4, {})], win.client.stops

# Stop all and close ends it too, and waits until it has ended.
clock = [0.0]
ww.time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
win = window({'a': row(ORPHAN_RUNNING), 'b': row(None, state='stopped', ident='b')},
             answers=[ORPHAN_STOPPING, ORPHAN_STOPPING, ORPHAN_STOPPING, ORPHAN_ENDED])
ww.WorkspaceWindow._stop_all_saved(win)
assert win.client.stops == [('a', 4, {'leftover': True})] and win.closed == [True] and win.client.shut == 1
assert clock[0] >= 1.0, clock                                 # it waited through the polls that still said "ending"

# One that does not end in time keeps the window open and is named, like any other.
clock[0] = 0.0
win = window({'a': row(ORPHAN_RUNNING)}, answers=[ORPHAN_STOPPING] * 200)
ww.WorkspaceWindow._stop_all_saved(win)
assert not win.closed and win.closing is False and win.client.shut == 0
assert 'Long job' in win.rail_message.text and 'had not stopped' in win.rail_message.text, win.rail_message.text

# One the service will not signal keeps the window open once, with the reason; the next Stop all closes.
win = window({'a': row(ORPHAN_RUNNING)}, answers=[ORPHAN_REFUSED['older']])
ww.WorkspaceWindow._stop_all_saved(win)
assert not win.closed and 'Long job' in win.rail_message.text and 'older Dream' in win.rail_message.text
win.conversations['a'].row = dict(win.client.rows['a'])
ww.WorkspaceWindow._stop_all_saved(win)
assert win.closed == [True] and len(win.client.stops) == 1

# The list calls such a conversation "Still running", not "Recoverable". The toolkit is a stand-in: no window.
labels = []
class Anything(type):
    def __getattr__(cls, name):
        return cls
class Part(metaclass=Anything):
    def __init__(self, *args, label=None, **kwargs):
        self.label, self.classes = label, []
        if label is not None:
            labels.append(self)
    def get_style_context(self):
        return self
    def add_class(self, name):
        self.classes.append(name)
    def get_children(self):
        return []
    def get_text(self):
        return ''
    def __getattr__(self, name):
        return lambda *args, **kwargs: self
ww.Gtk = ww.Pango = Part

def listed(shown):
    labels.clear()
    shown = dict(shown, workspace='/tmp/project', model='fixture')
    stand_in = SimpleNamespace(
        project_rows=Part(), project_search=Part(), rail_message=Part(), active_id=None, _rail_signature=None,
        conversations={shown['id']: ww.Conversation(row=shown)}, _collapsed_projects=set(), get_focus=lambda: None,
        _update_controls=lambda: None, select_conversation=lambda ident: None)
    ww.WorkspaceWindow._render_rail(stand_in)
    return {part.label: part.classes for part in labels}

for error in (ORPHAN_RUNNING, ORPHAN_STOPPING, ORPHAN_REFUSED['older']):
    assert 'attention' in listed(row(error))['Still running'], error
for error in (ORPHAN_ENDED, ORPHAN_GONE, None):
    names = listed(row(error))
    assert 'Recoverable' in names and 'Still running' not in names, (error, names)
assert 'Still running' not in listed(row(ORPHAN_RUNNING, state='running'))
print('PASS: window leftover stop')
"""


@pytest.mark.skipif(not Path('/usr/bin/python3').exists(), reason='system Python with GTK bindings')
def test_the_window_offers_stop_for_a_leftover_and_stop_all_ends_it():
    probe = subprocess.run(['/usr/bin/python3', '-c', 'import gi'], capture_output=True)
    if probe.returncode:
        pytest.skip('system Python has no GTK bindings')
    env = dict(os.environ, PYTHONPATH=str(APP), NO_AT_BRIDGE='1')
    result = subprocess.run(['/usr/bin/python3', '-c', WINDOW], cwd=APP, env=env, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
    assert 'PASS: window leftover stop' in result.stdout


if __name__ == '__main__':
    assert len(sys.argv) == 3 and sys.argv[1] == '--scenario'
    scenario(Path(sys.argv[2]))
