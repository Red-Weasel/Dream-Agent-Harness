"""DREAM-789 (the owner, 2026-11-28: [feedback]). Each repository's row in the Conversations list is a
control that says so, a collapsed one still says when something inside needs the owner, and what is collapsed is
remembered across restarts. Real GTK on a private Broadway display; no provider, no model."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

SCRIPT = r"""
import copy, json, sys, time
from pathlib import Path
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from dream.desktop.workspace_window import WorkspaceWindow
from dream.desktop.window import DreamWindow

root = Path(sys.argv[1])
(root / 'host').mkdir(mode=0o700, parents=True, exist_ok=True)
class FakeClient:
    def __init__(self):
        self.root, self.selection, self.rows = root / 'host', None, {}
        for i in range(7):
            project = root / ('big-repo' if i < 4 else 'small-repo' if i < 6 else 'solo')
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

def window(client):
    win = WorkspaceWindow(sys.executable, str(Path.cwd()), client=client, autostart=False, max_views=2)
    win.onboarding.load_catalog = lambda: None
    win.set_default_size(1200, 700)
    win.show_all()
    win._accept_rows(client.list())
    win.rail_toggle.set_active(True)
    drain(.8)
    return win

def groups(win):
    found = {}
    for expander in win.project_rows.get_children():
        labels = [child for child in expander.get_label_widget().get_children() if isinstance(child, Gtk.Label)]
        name = labels[0].get_text()
        found[name] = dict(expander=expander, count=labels[-1].get_text(),
                           mark=next((l for l in labels[1:-1]), None),
                           rows=len(expander.get_child().get_children()))
    return found

DreamWindow._poll_engine = lambda self: False
client = FakeClient()
win = window(client)
seen = groups(win)
assert {name: (g['count'], g['rows']) for name, g in seen.items()} == {
    'big-repo': ('4', 4), 'small-repo': ('2', 2), 'solo': ('1', 1)}, seen
assert all(g['expander'].get_expanded() for g in seen.values())            # nothing is collapsed to begin with
assert 'workspace-project' in seen['big-repo']['expander'].get_label_widget().get_children()[0].get_style_context().list_classes()
record = root / 'host' / 'rail.json'
assert not record.exists()

# the owner collapses the repository with four conversations
big = str(root / 'big-repo')
seen['big-repo']['expander'].set_expanded(False)
drain()
assert win._collapsed_projects == {big} and json.loads(record.read_text()) == {'collapsed': [big]}
assert oct(record.stat().st_mode & 0o777) == '0o600'
assert not seen['big-repo']['expander'].get_child().get_mapped()             # its conversations are out of sight

# a conversation inside it starts working: the list is rebuilt, the group stays collapsed and says so
client.rows['c1']['state'] = 'running'
win._accept_rows(client.list())
drain(.6)
seen = groups(win)
assert not seen['big-repo']['expander'].get_expanded() and seen['small-repo']['expander'].get_expanded()
mark = seen['big-repo']['mark']
assert mark is not None and mark.get_text() == '● Working' and mark.get_visible()
assert 'working' in mark.get_style_context().list_classes()
assert seen['small-repo']['mark'] is None
client.rows['c2']['state'] = 'waiting'                                      # and another needs the owner: that comes first
win._accept_rows(client.list())
drain(.6)
mark = groups(win)['big-repo']['mark']
assert mark.get_text() == 'Needs you' and 'attention' in mark.get_style_context().list_classes() and mark.get_visible()
groups(win)['big-repo']['expander'].set_expanded(True)                      # opened: the rows say it themselves
drain()
assert not groups(win)['big-repo']['mark'].get_visible() and win._collapsed_projects == set()
assert json.loads(record.read_text()) == {'collapsed': []}
groups(win)['big-repo']['expander'].set_expanded(False)
groups(win)['solo']['expander'].set_expanded(False)
drain()
assert json.loads(record.read_text()) == {'collapsed': sorted([big, str(root / 'solo')])}

# a search opens every group without forgetting what was collapsed
win.project_search.set_text('Conversation 1')
drain(.6)
seen = groups(win)
assert list(seen) == ['big-repo'] and seen['big-repo']['expander'].get_expanded() and seen['big-repo']['count'] == '1'
win.project_search.set_text('')
drain(.6)
seen = groups(win)
assert not seen['big-repo']['expander'].get_expanded() and not seen['solo']['expander'].get_expanded()
assert seen['small-repo']['expander'].get_expanded() and seen['big-repo']['count'] == '4'
assert json.loads(record.read_text()) == {'collapsed': sorted([big, str(root / 'solo')])}

# Dream is closed and opened again: what was collapsed still is
win.destroy()
drain()
again = window(FakeClient())
seen = groups(again)
assert not seen['big-repo']['expander'].get_expanded() and not seen['solo']['expander'].get_expanded()
assert seen['small-repo']['expander'].get_expanded()

# a repository with no conversation left is dropped from the record at the next change; a damaged record is nothing
again.conversations.pop('c6')                    # as the window's own Delete leaves it: the last one in 'solo' is gone
again._render_rail(force=True)
drain(.6)
assert 'solo' not in groups(again)
groups(again)['small-repo']['expander'].set_expanded(False)
drain()
assert json.loads(record.read_text()) == {'collapsed': sorted([big, str(root / 'small-repo')])}
again.destroy()
drain()
record.write_text('{not json')
third = window(FakeClient())
assert all(g['expander'].get_expanded() for g in groups(third).values())
print('rail collapse remembered')
"""


def test_a_repository_row_is_a_control_and_what_is_collapsed_is_remembered(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / 'cache'),
               GDK_BACKEND='broadway', BROADWAY_DISPLAY=':96', NO_AT_BRIDGE='1', GIO_USE_VFS='local',
               PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1', DREAM_ROOT=str(tmp_path / 'dream-state'))
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':96'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway97.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path / 'work')], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=120)
            assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
            assert 'rail collapse remembered' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
