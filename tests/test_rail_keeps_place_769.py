"""DREAM-769 (the owner, 2026-11-26: [feedback]). After a
click on a conversation, a rebuild of the Conversations list (any conversation changing state, title or model) kept
the list at the top. Real GTK on a private Broadway display; no provider, no model."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

SCRIPT = r'''
import copy, sys, time
from pathlib import Path
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from dream.desktop.workspace_window import WorkspaceWindow
from dream.desktop.window import DreamWindow

root = Path(sys.argv[1])
class FakeClient:
    def __init__(self):
        self.root, self.selection, self.rows = root / 'host', None, {}
        for i in range(40):
            project = root / f'project-{i % 4}'
            project.mkdir(parents=True, exist_ok=True)
            self.rows[f'c{i}'] = dict(id=f'c{i}', generation=1, title=f'Conversation {i}', workspace=str(project),
                                      provider='anthropic', model='model', effort='high', state='stopped',
                                      session_id=f's{i}', updated_at=i)
    def list(self):
        return dict(sessions=list(copy.deepcopy(self.rows).values()), selection=self.selection)
    def select(self, ident, view='chat'):
        self.selection = dict(id=ident, view=view)

def drain(seconds=.3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.005)

DreamWindow._poll_engine = lambda self: False
client = FakeClient()
win = WorkspaceWindow(sys.executable, str(Path.cwd()), client=client, autostart=False, max_views=2)
win.onboarding.load_catalog = lambda: None
win.set_default_size(1200, 700)
win.show_all()
win._accept_rows(client.list())
win.rail_toggle.set_active(True)
drain(1.0)
place = win.project_rows.get_parent().get_parent().get_vadjustment()     # the list's scrolled window
assert place.get_upper() - place.get_page_size() > 1000, 'the fixture list must be taller than the window'
for field, value in (('state', 'running'), ('title', 'Renamed'), ('model', 'other-model')):
    win.row_buttons['c39'].grab_focus()                      # the owner clicked a conversation
    place.set_value(1200)                                    # and scrolled down
    drain()
    client.rows['c7'][field] = value                         # another conversation changes
    win._accept_rows(client.list())
    drain(.6)
    assert abs(place.get_value() - 1200) < 1, (field, place.get_value())
    assert win.get_focus() is win.row_buttons['c39']          # the keyboard focus is still on the clicked row
print('rail keeps its place')
'''


def test_the_conversations_list_keeps_its_place_when_it_is_rebuilt(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / 'cache'),
               GDK_BACKEND='broadway', BROADWAY_DISPLAY=':97', NO_AT_BRIDGE='1', GIO_USE_VFS='local',
               PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1', DREAM_ROOT=str(tmp_path / 'dream-state'))
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':97'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway98.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path / 'rail')], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=65)
            assert result.returncode == 0, result.stdout + result.stderr[-3000:]
            assert 'rail keeps its place' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
