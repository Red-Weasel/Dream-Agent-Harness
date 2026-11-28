"""DREAM-427: Load model and start in the concurrent-projects window. Real GTK/WebKit window, fake workspace host
and a fake `startup load` process: no provider, no engine, no GPU and no model load."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

FAKE_LOADER = r'''
import json, sys, time
from pathlib import Path
request = json.loads(Path(sys.argv[1]).read_text())
status = Path(sys.argv[2])
options = json.loads((Path(sys.argv[3]) / 'options.json').read_text())
def publish(state, message):
    status.write_text(json.dumps(dict(state=state, message=message, updated_at=time.time())))
publish('loading', 'Loading fixture weights.')
path = request['choice']['path']
if 'slow' in path:
    time.sleep(1.0)
if 'fail' in path:
    publish('error', 'fixture load failure')
    sys.exit(1)
(status.parent / 'loaded-engine.json').write_text(json.dumps(dict(pid=4242, model='Fixture-Model-Q8', options=options)))
publish('ready', 'Fixture-Model-Q8 is loaded. Open terminals switch to it at their next message.')
'''

SCRIPT = r'''
import copy, json, sys, time, threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib
from dream.desktop import engine_controls
from dream.desktop.workspace_window import WorkspaceWindow
from dream.desktop.window import DreamWindow
from dream.workspaces.registry import validate_request

root = Path(sys.argv[1])
(root / 'project').mkdir(exist_ok=True)
REFUSAL = 'Load the local model using Load model first'
OPTIONS = {'temperature': 1.0, 'top_p': 0.95, 'thinking': True, 'max_tokens': 60000, 'context_overflow': 'compact'}
(root / 'options.json').write_text(json.dumps(OPTIONS))
# The window's real load path, with the loader replaced by a fixture that only writes what `startup load` writes.
engine_controls.load_command = lambda python, request, status: [sys.executable, str(root / 'fake_loader.py'),
                                                                 request, status, str(root)]
engine_controls.served_model = lambda *args, **kwargs: 'Fixture-Model-Q8'
DreamWindow._poll_engine = lambda self: False      # no live engine queries


class FakeClient:
    def __init__(self):
        self.root = root / 'host'
        self.calls, self.rows, self.selection = [], {}, None

    def list(self):
        return dict(sessions=list(copy.deepcopy(self.rows).values()), selection=self.selection)

    def select(self, ident, view='chat'):
        self.calls.append(('select', ident, view))

    def create(self, request, request_id=None):
        self.calls.append(('create', copy.deepcopy(request), request_id))
        ident = 'c%d' % len(self.rows)
        self.rows[ident] = dict(id=ident, generation=1, title='New conversation', workspace=request['workspace'],
                                provider=request['choice']['provider'], model=request['choice'].get('model'),
                                effort=request.get('effort'), state='starting', session_id=None,
                                updated_at=time.time())
        return copy.deepcopy(self.rows[ident])


client = FakeClient()
win = WorkspaceWindow(sys.executable, str(Path.cwd()), client=client, autostart=False)
win.onboarding.load_catalog = lambda: None


def drain(seconds=.2):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.005)


def until(check, seconds=8):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        drain(.03)
    assert check(), 'Timed out waiting for fixture condition'


def creates():
    return [call for call in client.calls if call[0] == 'create']


def message():
    return win.onboarding.message.get_text()


def local(path):
    return {'choice': {'id': path, 'kind': 'local', 'provider': 'machx', 'path': path, 'ready': True},
            'workspace': str(root / 'project'), 'context_self_edit': False,
            'context_management': {'mode': 'off', 'schedule': 'auto', 'rewrite_at': 50, 'rewrite_tokens': 64000,
                                   'target': 25, 'companion_model': ''},
            'bots_context_self_edit': False, 'effort': None,
            'selection': {'ctx': 32768, 'gpus': 2, 'options': dict(OPTIONS)}, 'identity': 'fixture-key',
            'revision': None}


# 1. A model is already loaded: say which, and how to use it; start nothing.
assert win.open_setup() and win.creating
win.engine_model = 'Already-Loaded-Model'
win.launch_selection(local('/fixture/ok.gguf'))
assert 'Already-Loaded-Model' in message() and 'already running' in message(), message()
assert win.engine_loader is None and not win.creating_pending and not creates()
win.engine_model = None

# 2. A failed load says why, creates nothing and leaves the chooser usable.
win.launch_selection(local('/fixture/fail.gguf'))
assert win.engine_loader is not None and win.creating_pending, message()
until(lambda: win.engine_loader is None)
drain()
assert 'fixture load failure' in message(), message()
assert not win.creating_pending and not creates() and win.engine_busy is None
assert win.onboarding.engines.get_sensitive()

# 3. Load model and start from Connect an agent: the window loads the model outside every conversation, then a
#    new conversation attaches to it with the settings it was loaded with, and opens.
win.launch_selection(local('/fixture/slow.gguf'))
assert win.engine_loader is not None and win.creating_pending and not creates(), message()
assert REFUSAL not in message()
assert win.open_setup() is False                       # one creation at a time
until(lambda: creates(), seconds=10)
request = creates()[0][1]
assert request['choice']['kind'] == 'attach' and request['choice']['provider'] == 'machx', request
assert request['choice']['model'] == 'Fixture-Model-Q8'
assert request['choice']['local_options'] == OPTIONS
assert request['workspace'] == str(root / 'project')
assert not {'selection', 'identity', 'revision'} & set(request)
validate_request(request)                              # the workspace host accepts exactly this request
until(lambda: win.active_id == 'c0')
assert not win.creating and not win.creating_pending
# A conversation that is still starting has no page yet: the window says so instead of showing a blank view
# (DREAM-451). Its page takes over once it has loaded (DREAM-465).
until(lambda: win.studio_stack.get_visible_child_name() == 'welcome'
      and win.welcome_title.get_text() == 'Opening this conversation…')

# 4. The sidebar's Load model with no live conversation offers Load model and start, and does that.
client.rows['c0']['state'] = 'stopped'
win._accept_rows(client.list())
assert not win.running
assert win._load_clicked(None) and win.onboarding.load_only and win.creating
win.launch_selection(local('/fixture/ok.gguf'))       # the chooser's button when no conversation is live
until(lambda: len(creates()) == 2, seconds=10)
assert creates()[1][1]['choice']['kind'] == 'attach' and creates()[1][1]['choice']['local_options'] == OPTIONS
until(lambda: win.active_id == 'c1')
assert not win.creating and REFUSAL not in message()


# 5. The sidebar's Load model over a live conversation: a poll does not replace the chooser, the load starts no
#    conversation, and the selected conversation comes back when it finishes.
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        page = (b'<!doctype html><h1>Fixture conversation</h1><script>window.DreamWorkspaceVisibility='
                b'{setActive(v){window.active=v},setConnected(v){window.connected=v}};'
                b'window.DreamDraftPersistence={flush(){return Promise.resolve(true)}};</script>')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(page)


server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
attachment = dict(base='http://127.0.0.1:%d' % server.server_port, token='fixture', backend_pid=1001,
                  session_id='saved-c1')
slot = win.conversations['c1']
assert win.running
win._attach_slot(slot, attachment, {})
until(lambda: win.studio_stack.get_visible_child_name() == 'web')
assert win._load_clicked(None) and win.onboarding.load_only and win.creating
win._attach_slot(slot, attachment, {}, binding=slot.key)   # what the 0.7 s poll does for a live conversation
drain()
assert win.studio_stack.get_visible_child_name() == 'welcome', 'A poll replaced the Load model chooser'
win.load_model(local('/fixture/ok.gguf'))             # the chooser's button over a live conversation
until(lambda: win.engine_loader is None)
drain()
assert len(creates()) == 2 and win.active_id == 'c1' and not win.creating
assert win.studio_stack.get_visible_child_name() == 'web'
win.close_background()
until(lambda: win.stopped)
server.shutdown()
print('local load journey passed: already-loaded refusal, failed load, load and start, sidebar load and start, '
      'sidebar load over a live conversation')
'''


def test_load_model_and_start_in_the_workspace_window(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK/WebKit')
    root = Path(__file__).resolve().parents[1]
    (tmp_path / 'fake_loader.py').write_text(FAKE_LOADER)
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / 'cache'),
               GDK_BACKEND='broadway', BROADWAY_DISPLAY=':94', NO_AT_BRIDGE='1', PYTHONPATH=str(root),
               LIBGL_ALWAYS_SOFTWARE='1', DREAM_ROOT=str(tmp_path / 'dream-state'))
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':94'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway95.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path)], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=90)
            assert result.returncode == 0, result.stdout + result.stderr
            assert 'local load journey passed' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
