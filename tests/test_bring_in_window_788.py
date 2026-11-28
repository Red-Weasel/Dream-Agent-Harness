"""DREAM-788, the way in (the owner, 2026-11-28: [feedback]). Beside New conversation the list has one button; it lists what those tools
hold, saves the chosen conversation as a Dream conversation and opens the usual chooser, and the conversation that is
then created lives in the folder the original was held in and starts from its saved messages. Real GTK on a private
Broadway display with a stand-in conversation service; the importer itself is run for real once, against stand-in
files. No provider, no model."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

SCRIPT = r"""
import copy, json, os, sys, time
from pathlib import Path
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from dream.desktop.workspace_window import WorkspaceWindow
from dream.desktop.window import DreamWindow

root, dream_python = Path(sys.argv[1]), sys.argv[2]
(root / 'host').mkdir(mode=0o700, parents=True, exist_ok=True)
project = root / 'repos' / 'My-Project'
project.mkdir(parents=True)
elsewhere = root / 'repos' / 'Elsewhere'
elsewhere.mkdir()

class FakeClient:
    def __init__(self):
        self.root, self.selection, self.rows, self.created, self.fail = root / 'host', None, {}, [], None
    def list(self):
        return dict(sessions=list(copy.deepcopy(self.rows).values()), selection=self.selection)
    def select(self, ident, view='chat'):
        self.selection = dict(id=ident, view=view)
    def create(self, request, request_id=None):
        self.created.append(copy.deepcopy(request))
        if self.fail:
            raise ValueError(self.fail)
        ident = f'n{len(self.created)}'
        self.rows[ident] = dict(id=ident, generation=1, title=request.get('title') or 'New conversation',
                                workspace=request['workspace'], provider=request['choice']['provider'],
                                model=request['choice'].get('model'), effort=None, state='stopped',
                                session_id=None, updated_at=len(self.created))
        return copy.deepcopy(self.rows[ident])

def drain(seconds=.3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.005)

def until(check, seconds=20):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        drain(.05)
    assert check(), 'timed out'

DreamWindow._poll_engine = lambda self: False
client = FakeClient()
win = WorkspaceWindow(dream_python, str(Path.cwd()), client=client, autostart=False, max_views=2)
win.onboarding.load_catalog = lambda: None
win.set_default_size(1200, 700)
win.show_all()
win._accept_rows(client.list())
win.rail_toggle.set_active(True)
drain(.8)

# one button, beside New conversation
assert win.bring_in.get_label() == 'Bring in from Claude or Codex…' and win.bring_in.get_mapped()
buttons = [child for child in win.project_rail.get_children() if isinstance(child, Gtk.Button)]
assert buttons.index(win.bring_in) == buttons.index(win.new_conversation) + 1

LISTED = [
    dict(source='claude', label='Claude Code', path='/c/one.jsonl', title='Dream Harness Main', workspace=str(project),
         folder='My-Project', folder_exists=True, modified=1795900000, size=34_000_000, session_id='s-one', imported=False),
    dict(source='codex', label='Codex', path='/x/two.jsonl', title='Why is the build slow?', workspace=str(project),
         folder='My-Project', folder_exists=True, modified=1795800000, size=1_000_000, session_id='s-two', imported=True),
    dict(source='codex', label='Codex', path='/x/three.jsonl', title='Old experiment', workspace='/gone/away',
         folder='away', folder_exists=False, modified=1795700000, size=10, session_id='s-three', imported=False),
]
assert [r['title'] for r in WorkspaceWindow._bring_matches(LISTED, 'codex my-project')] == ['Why is the build slow?']
assert WorkspaceWindow._bring_matches(LISTED, '') == LISTED and WorkspaceWindow._bring_matches(LISTED, 'zzz') == []
detail = [WorkspaceWindow._bring_detail(row) for row in LISTED]
assert detail[0].startswith('Claude Code · My-Project · ') and 'already' not in detail[0]
assert detail[1].endswith('already in Dream') and detail[2].endswith('its folder is gone')

# the picker: what is listed, what can be chosen
dialog, parts = win._bring_dialog()
dialog.show_all()
drain()
assert 'Looking' in parts.note.get_text() and not parts.accept.get_sensitive() and not parts.search.get_sensitive()
parts.fill(LISTED)
drain()
lines = parts.rows.get_children()
assert len(lines) == 3 and '3 of 3' in parts.note.get_text() and parts.search.get_sensitive()
assert lines[0].get_sensitive() and lines[1].get_sensitive() and not lines[2].get_sensitive()
assert not lines[2].get_selectable() and 'no longer there' in lines[2].get_tooltip_text()
assert parts.chosen() is None and not parts.accept.get_sensitive()
parts.rows.select_row(lines[0])
drain()
assert parts.chosen() == LISTED[0] and parts.accept.get_sensitive()
parts.search.set_text('build')
drain()
assert [line._found['title'] for line in parts.rows.get_children()] == ['Why is the build slow?']
assert '1 of 3' in parts.note.get_text() and parts.chosen() is None and not parts.accept.get_sensitive()
parts.fill([], 'the importer is missing')
drain()
assert 'Could not read them: the importer is missing' in parts.note.get_text() and not parts.rows.get_children()
parts.fill([])
assert 'No Claude Code or Codex conversations' in parts.note.get_text()
dialog.destroy()
drain()

# choosing one: it is saved as a Dream conversation, then the usual chooser asks who continues it
calls = []
def fake_command(*arguments):
    calls.append(arguments)
    if arguments[0] == 'import' and arguments[2] == '/bad':
        raise ValueError('That conversation file is not there.')
    return dict(session_id='20261120-100000-abcd1234', title='Dream\tHarness  Main', workspace=str(project),
                project='my-project-1', added=7, total=7, created=True, source='claude', label='Claude Code')
win._bring_command = fake_command
assert win._bring(dict(LISTED[0], path='/bad'))
assert not win.bring_in.get_sensitive() and 'Bringing in “Dream Harness Main” from Claude Code' in win.rail_message.get_text()
until(lambda: win.bring_in.get_sensitive())
assert 'Could not bring it in: That conversation file is not there.' in win.rail_message.get_text()
assert win._bring_in is None and not win.creating

assert win._bring(LISTED[0])
until(lambda: win._bring_in is not None)
assert calls[-1] == ('import', 'claude', '/c/one.jsonl')
assert win.creating and win.onboarding.folder.get_filename() == str(project)
said = win.onboarding.message.get_text()
assert 'Choose who continues “Dream Harness Main” (from Claude Code)' in said and 'nothing is replayed' in said
assert 'It stays in its own folder, My-Project.' in said
assert win._bring_in == dict(session_id='20261120-100000-abcd1234', workspace=str(project), title='Dream Harness Main')

# gate 10: New conversation pressed while the brought-in one is still being created forgets nothing
brought = win._bring_in
win.creating_pending = True
assert win.new_session() is False and win._bring_in is brought
win.creating_pending = False

# the service refuses: the brought-in conversation is still the one being started, so another agent can be tried
client.fail = 'no such model'
choice = dict(kind='provider', provider='anthropic', model='claude-opus-5-5', shared_signin=True)
win._create_conversation(dict(workspace=str(elsewhere), choice=choice, effort='high'))
until(lambda: not win.creating_pending)
assert 'Could not create conversation: no such model' in win.onboarding.message.get_text() and win._bring_in is not None
client.fail = None
win._create_conversation(dict(workspace=str(elsewhere), choice=choice, effort='high'))
until(lambda: not win.creating_pending)
sent = client.created[-1]
assert sent == dict(workspace=str(project), choice=choice, effort='high', title='Dream Harness Main',
                    source_conversation_id='20261120-100000-abcd1234'), sent      # its own folder, its saved messages
assert win._bring_in is None
drain(.5)
assert 'n2' in win.conversations and win.conversations['n2'].row['title'] == 'Dream Harness Main'
assert win.row_buttons['n2'].get_mapped()

# the request the window sent is one the workspace service takes
from dream.workspaces.registry import validate_request
validate_request(dict(sent, choice=dict(choice)))

# an ordinary New conversation afterwards carries nothing over; Cancel and New both forget a brought-in one
win._bring_in = dict(session_id='x', workspace=str(project), title='t')
win.cancel_setup()
assert win._bring_in is None
win._bring_in = dict(session_id='x', workspace=str(project), title='t')
win.new_session()
assert win._bring_in is None
win._create_conversation(dict(workspace=str(elsewhere), choice=choice))
until(lambda: not win.creating_pending)
assert client.created[-1] == dict(workspace=str(elsewhere), choice=choice)

# gate 10: a brought-in conversation belongs to ONE opening of the chooser. Left by choosing a conversation or a
# page and opened again by any other way, the chooser starts an ordinary conversation in the folder it shows.
for leave in (lambda: win.select_conversation('n2'), lambda: win.navigate('chat')):
    assert win._bring(LISTED[0])
    until(lambda: win._bring_in is not None)
    leave()
    drain(.3)
    assert win.open_setup() and win._bring_in is None and win._continue_target is None
    win.onboarding.folder.set_filename(str(elsewhere))
    win._create_conversation(dict(workspace=str(elsewhere), choice=choice))
    until(lambda: not win.creating_pending)
    assert client.created[-1] == dict(workspace=str(elsewhere), choice=choice), client.created[-1]
    win.cancel_setup()
# and the same for a conversation that was being continued with another agent (the gap was there before this)
assert win.continue_with_agent('n2') and win._continue_target == 'n2'
win.select_conversation('n3')
assert win.open_setup() and win._continue_target is None
win.cancel_setup()

# gate 10: a name with a control character in it (a pasted colour code) is made one the service takes
def coloured(*arguments):
    return dict(session_id='20261120-100000-abcd1234', title='\x1b[31mRed\x07 alert next', workspace=str(project),
                project='p', added=1, total=1, created=True, source='codex', label='Codex')
win._bring_command = coloured
assert win._bring(LISTED[1])
until(lambda: win._bring_in is not None)
assert win._bring_in['title'] == '[31mRed alert next', win._bring_in['title']
win._create_conversation(dict(workspace=str(elsewhere), choice=choice))
until(lambda: not win.creating_pending)
validate_request(dict(client.created[-1], choice=dict(choice)))
assert client.created[-1]['title'] == '[31mRed alert next'

# the importer itself, run by the window as it is in real use: Dream's Python, stand-in files, a private database
claude_root = root / 'claude-projects'
file = claude_root / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl'
file.parent.mkdir(parents=True)
base = dict(sessionId='11111111-2222-3333-4444-555555555555', cwd=str(project), entrypoint='cli', isSidechain=False)
with file.open('w') as handle:
    handle.write(json.dumps({**base, 'parentUuid': None, 'type': 'user', 'timestamp': '2026-11-20T10:00:01.000Z',
                             'turnOrigin': 'human', 'message': {'role': 'user', 'content': 'Please fix the parser.'}}) + '\n')
    handle.write(json.dumps({**base, 'parentUuid': 'p', 'type': 'assistant', 'timestamp': '2026-11-20T10:00:02.000Z',
                             'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Fixed.'}]}}) + '\n')
os.environ.update(DREAM_IMPORT_CLAUDE_ROOT=str(claude_root), DREAM_IMPORT_CODEX_ROOT=str(root / 'no-codex'),
                  DREAM_DB=str(root / 'private.db'), DREAM_ROOT=str(root / 'dream-root'))
del win._bring_command                                        # the real one again
listed = win._bring_command('list')['conversations']
assert [(r['label'], r['title'], r['folder'], r['folder_exists'], r['imported']) for r in listed] == [
    ('Claude Code', 'Please fix the parser.', 'My-Project', True, False)], listed
result = win._bring_command('import', 'claude', listed[0]['path'])
assert result['added'] == 2 and result['workspace'] == str(project.resolve()) and result['session_id'] == listed[0]['session_id']
assert win._bring_command('list')['conversations'][0]['imported']
try:
    win._bring_command('import', 'claude', str(root / 'nope.jsonl'))
    raise SystemExit('a missing file was accepted')
except ValueError as refused:
    assert 'not there' in str(refused)

# gate 10: a name holding a character that some line splitters split on does not break the answer
second = claude_root / '-repos-My-Project' / '22222222-2222-3333-4444-555555555555.jsonl'
with second.open('w') as handle:
    handle.write(json.dumps({**base, 'sessionId': '22222222-2222-3333-4444-555555555555', 'parentUuid': None,
                             'type': 'user', 'timestamp': '2026-11-21T10:00:01.000Z', 'turnOrigin': 'human',
                             'message': {'role': 'user', 'content': 'hello'}}) + '\n')
    handle.write(json.dumps({'type': 'custom-title', 'sessionId': '22222222-2222-3333-4444-555555555555',
                             'customTitle': 'Tab\tand sep \x1b[1mbold\u0085 name'}) + '\n')
titles = sorted(row['title'] for row in win._bring_command('list')['conversations'])
assert titles == ['Please fix the parser.', 'Tab and sep [1mbold name'], titles

# gate 10: when the importer cannot be run or does not answer, the owner is told in a plain sentence
def said_for(change):
    try:
        change()
        win._bring_command('list')
    except ValueError as refused:
        return str(refused)
    raise SystemExit('no refusal')
real_python = win.python
win.python = str(root / 'no-such-python')
assert said_for(lambda: None) == 'Dream could not start its own importer.'
win.python = real_python
import subprocess as real_subprocess
from dream.desktop import workspace_window as module
real_run = module.subprocess.run
def too_long(*a, **k):
    raise real_subprocess.TimeoutExpired(a[0], 900)
module.subprocess.run = too_long
assert said_for(lambda: None) == 'Reading the conversations took too long.'
def crashed(*a, **k):
    return real_subprocess.CompletedProcess(a[0], 1, stdout='Traceback (most recent call last):\n  boom\n', stderr='x')
module.subprocess.run = crashed
assert said_for(lambda: None) == 'The importer stopped without an answer.'
def warned(*a, **k):
    return real_subprocess.CompletedProcess(a[0], 0, stdout='a warning first\n{"conversations": []}\n\n', stderr='')
module.subprocess.run = warned
assert win._bring_command('list') == {'conversations': []}
module.subprocess.run = real_run
print('brought in')
"""


def test_the_list_has_a_way_to_bring_a_conversation_in_and_it_continues_in_its_own_folder(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / 'cache'),
               GDK_BACKEND='broadway', BROADWAY_DISPLAY=':95', NO_AT_BRIDGE='1', GIO_USE_VFS='local',
               PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1', DREAM_ROOT=str(tmp_path / 'dream-state'))
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':95'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway96.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path / 'work'), sys.executable],
                                    cwd=root, env=env, text=True, capture_output=True, timeout=180)
            assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
            assert 'brought in' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
