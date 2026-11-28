"""Real GTK/WebKit workspace journey against a fake supervisor, never a provider."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

SCRIPT = r'''
import copy, json, sys, time, threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib
from dream.desktop.workspace_window import WorkspaceWindow
from dream.desktop.window import DreamWindow

root=Path(sys.argv[1]);root.mkdir(exist_ok=True)
for name in ('project-a','project-b'): (root/name).mkdir(exist_ok=True)
class FakeClient:
 def __init__(self):
  self.root=root/'host';self.calls=[];self.selection=None
  self.rows={name:dict(id=name,generation=1,title='Conversation '+name,workspace=str(root/project),
   provider=provider,model=model,effort='high',state='running',session_id='saved-'+name,updated_at=1)
   for name,project,provider,model in [('a','project-a','anthropic','model-a'),('b','project-b','codex','model-b-with-long-catalog-quantization-suffix')]}
 def list(self):return dict(sessions=list(copy.deepcopy(self.rows).values()),selection=self.selection)
 def select(self,ident,view='chat'):self.calls.append(('select',ident,view));self.selection=dict(id=ident,view=view)
 def stop(self,ident,generation):
  assert self.rows[ident]['generation']==generation
  self.calls.append(('stop',ident,generation));self.rows[ident]['state']='stopped';return copy.deepcopy(self.rows[ident])
 def recover(self,ident,generation,request_id=None):
  assert self.rows[ident]['generation']==generation
  self.calls.append(('recover',ident,generation));self.rows[ident]['generation']+=1
  self.rows[ident]['state']='starting';return copy.deepcopy(self.rows[ident])
 def create(self,request,request_id=None):
  self.calls.append(('create',request,request_id))
  raise ValueError('fixture create failure')
 def rename(self,ident,title):
  self.calls.append(('rename',ident,title));self.rows[ident].update(title=title,updated_at=self.rows[ident]['updated_at']+1)
  return copy.deepcopy(self.rows[ident])
 def delete(self,ident,generation):
  assert self.rows[ident]['generation']==generation and self.rows[ident]['state']=='stopped'
  self.calls.append(('delete',ident,generation));del self.rows[ident];return dict(deleted=ident)
client=FakeClient()
client.rows['c']=dict(client.rows['a'],id='c',title='Conversation c',model='model-c',state='stopped',session_id='saved-c')
# No live engine queries or startup helper/runner processes in this fixture.
DreamWindow._poll_engine=lambda self:False
win=WorkspaceWindow(sys.executable,str(Path.cwd()),client=client,autostart=False,max_views=2)
win.onboarding.load_catalog=lambda:None
win._accept_rows(client.list())

def drain(seconds=.25):
 until=time.monotonic()+seconds
 while time.monotonic()<until:
  while Gtk.events_pending():Gtk.main_iteration_do(False)
  time.sleep(.005)
def screenshot(name):
 pix=Gdk.pixbuf_get_from_window(win.get_window(),0,0,win.get_allocated_width(),win.get_allocated_height())
 assert pix is not None
 pix.savev(str(root/name),'png',[],[])
def until(check,seconds=6):
 end=time.monotonic()+seconds
 while not check() and time.monotonic()<end:drain(.03)
 assert check(), 'Timed out waiting for fixture condition'
def js(view,code):
 result=[]
 def done(source,res,_data):
  try:result.append(source.run_javascript_finish(res).get_js_value().to_string())
  except Exception as exc:result.append('ERROR:'+str(exc))
 view.run_javascript(code,None,done,None);until(lambda:bool(result));return result[0]

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def do_GET(self):
  html=b"""<!doctype html><style>body{background:#121018;color:#eee;font:18px sans-serif;padding:30px}textarea{width:80%;height:200px}</style><h1>Fixture conversation</h1><textarea id="draft"></textarea><script>
  window.DreamWorkspaceVisibility={setActive(value){window.active=value},setConnected(value){window.connected=value}};
  window.DreamDraftPersistence={flush(){return Promise.resolve(true)}};
  window.addEventListener('dream:navigate',e=>document.documentElement.dataset.dreamView=e.detail.view);
  </script>"""
  self.send_response(200);self.send_header('Content-Type','text/html');self.end_headers();self.wfile.write(html)
server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
threading.Thread(target=server.serve_forever,daemon=True).start()
base='http://127.0.0.1:'+str(server.server_port)
win.select_conversation('a');a=win.conversations['a']
win._attach_slot(a,dict(base=base,token='fixture-a',backend_pid=1001,session_id='saved-a'),{})
until(lambda: js(a.studio,"!!document.getElementById('draft')")=='true')
js(a.studio,"document.getElementById('draft').value='unsent project A'; 'ok'")
a_view,a_terminal=a.studio,a.terminal
win.navigate('nested');assert a.view=='nested'
win.select_conversation('b');b=win.conversations['b']
win._attach_slot(b,dict(base=base,token='fixture-b',backend_pid=1002,session_id='saved-b'),{})
until(lambda: js(b.studio,"!!document.getElementById('draft')")=='true')
js(b.studio,"document.getElementById('draft').value='unsent project B';'ok'")
assert a.studio is not b.studio and a.studio.get_context() is not b.studio.get_context()
assert a.terminal is not b.terminal
win.select_conversation('a');drain()
assert win.studio is a_view and win.terminal is a_terminal
assert win.native_view=='nested' and win.session_id=='saved-a'
assert win.workspace_path==str(root/'project-a') and win.session_label.get_text().endswith('model-a')
assert js(a.studio,"document.getElementById('draft').value")=='unsent project A'
assert js(b.studio,"document.getElementById('draft').value")=='unsent project B'
assert js(a.studio,'window.active')=='true' and js(b.studio,'window.active')=='false'
win._set_connection(a,False);assert js(a.studio,'window.connected')=='false'
win._set_connection(a,True);assert js(a.studio,'window.connected')=='true'
assert win.project_rail.get_visible() and win.rail_toggle.get_label()=='Conversations'
assert win.project_search.get_mapped() and win.row_buttons['a'].get_mapped()
assert win.stop_selected.get_mapped() and win.recover_selected.get_mapped()
assert win.selected_conversation_title.get_text()=='Conversation a'
# The rail follows the workspace without stopping or replacing a conversation.
before_actions=[call for call in client.calls if call[0] in ('stop','recover')]
win.navigate('deepsleep');drain();assert not win.project_rail.get_visible()
screenshot('workspace-factory.png')
win.rail_toggle.set_active(True);assert win.project_rail.get_visible()
win.navigate('nested');assert win.project_rail.get_visible()
win.navigate('deepsleep');assert win.project_rail.get_visible(), 'Factory forgot its explicit sidebar choice'
win.rail_toggle.set_active(False)
win.navigate('nested');drain();assert win.project_rail.get_visible()
assert win.studio is a_view and win.terminal is a_terminal
assert js(a.studio,"document.getElementById('draft').value")=='unsent project A'
assert before_actions==[call for call in client.calls if call[0] in ('stop','recover')]
screenshot('workspace-wide.png')
# Late view failure updates its own state, not the current conversation.
win._studio_terminated(b.studio,None)
assert b.failed and not a.failed and win.active_id=='a'
assert win.studio_stack.get_visible_child_name()=='web'
# The chooser does not stop or falsify the selected backend's runtime state.
assert win.open_setup(focus_workspace=True) and win.running
assert win.creating and a.row['state']=='running' and b.row['state']=='running'
win.cancel_setup();assert not win.creating and win.active_id=='a'
# Creation error leaves existing sessions, identity and views intact.
win.open_setup();win.launch_selection({'choice':{'kind':'provider','provider':'anthropic'},'workspace':str(root/'project-a')})
until(lambda:not win.creating_pending)
assert 'fixture create failure' in win.onboarding.message.get_text()
assert a.studio is a_view and a.row['state']=='running'
win.cancel_setup()
# Exact generation binding survives selection changes while an action is pending.
win.session_action('stop','b');win.select_conversation('a')
until(lambda:('stop','b',1) in client.calls and b.row['state']=='stopped')
assert a.row['state']=='running' and win.active_id=='a'
# A list response captured before recovery arrives after generation 2 is mounted.
# It must not roll back the generation or destroy the new page and its draft.
# Simulate edits whose durable PUT failed after the old backend disappeared.
js(b.studio,"window.DreamDraftPersistence.flush=()=>Promise.resolve(false);true")
js(b.studio,'window.DreamDraftPersistence.captureRecovery=()=>Object.assign('+json.dumps(dict(conversation_id='b',workspace=str(root/'project-b'),session_id='saved-b',revision=0))+',{body:{text:document.getElementById("draft").value,files:[]}});true')
old_list=client.list;stale_rows=old_list();poll_started=threading.Event();release_poll=threading.Event()
def delayed_list():
 poll_started.set();assert release_poll.wait(6);return stale_rows
client.list=delayed_list;win._host_ready=True;win._poll();until(poll_started.is_set)
win.session_action('recover','b');until(lambda:win.conversations['b'].row['generation']==2)
assert ('recover','b',1) in client.calls and win.active_id=='a'
assert b.studio is not None, 'Recovery discarded the unacknowledged old draft view'
until(lambda:bool(win.recovery_drafts[('b',1)]['archive']))
previous_draft=win.recovery_drafts[('b',1)]
assert previous_draft['capture']['body']['text']=='unsent project B'
assert json.loads(previous_draft['archive'].read_text())['capture']['body']['text']=='unsent project B'
assert previous_draft['archive'].stat().st_mode & 0o777 == 0o600
assert previous_draft['archive'].parent.stat().st_mode & 0o777 == 0o700
win.select_conversation('b');recovered=win.conversations['b']
win._attach_slot(recovered,dict(base=base,token='fixture-b-new',backend_pid=1003,session_id='saved-b'),{})
until(lambda:js(recovered.studio,"!!document.getElementById('draft')")=='true')
js(recovered.studio,"document.getElementById('draft').value='draft after recovery';true")
recovered_view,recovered_terminal=recovered.studio,recovered.terminal
win._host_ready=False;release_poll.set();until(lambda:not win._host_polling)
client.list=old_list
assert win.conversations['b'] is recovered and recovered.row['generation']==2, 'Stale poll rolled back recovery generation'
assert win.active_id=='b' and win.studio is recovered_view and win.terminal is recovered_terminal
assert win.child_pid==1003 and win.address_info==(base,'fixture-b-new')
assert js(recovered_view,"document.getElementById('draft').value")=='draft after recovery'
win.open_recovery_draft(('b',1));drain()
assert win.active_id=='b' and win.studio is recovered_view
panel=win.workspace.get_child_by_name('recovery-draft')
controls=panel.get_children()[2]
copy_button=next(widget for widget in controls.get_children() if widget.get_label()=='Copy draft text')
copy_button.clicked();assert Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text()=='unsent project B'
assert js(recovered_view,"document.getElementById('draft').value")=='draft after recovery'
screenshot('workspace-recovery-draft.png')
controls.get_children()[0].clicked();assert win.workspace.get_visible_child_name()=='studio'
# A late attachment from a disposed owner must also be rejected independently.
assert win._attach_slot(b,dict(base=base,token='old-token',backend_pid=1002,session_id='saved-b'),{},binding=('b',1)) is False
assert win._attach_slot(recovered,dict(base=base,token='old-token',backend_pid=1002,session_id='saved-b'),{},binding=('b',1)) is False
assert win.child_pid==1003 and win.studio is recovered_view
# Same-generation older status cannot overwrite a newer Stop/attention receipt.
recovered.row['updated_at']=3;newer_row=copy.deepcopy(recovered.row)
older_row=dict(newer_row,updated_at=2,state='stopped')
win._accept_rows({'sessions':[older_row]})
assert recovered.row==newer_row
win.select_conversation('a')
# Search and native keyboard activation, then narrow layout with rail still accessible.
win.project_search.set_text('model-a');drain();assert set(win.row_buttons)=={'a'}
win.project_search.set_text('');drain()
win.row_buttons['a'].grab_focus();assert win.row_buttons['a'].activate();drain()
assert win.active_id=='a' and win.get_focus() is win.row_buttons['a']
win.resize(800,700);drain(.5)
assert not win.project_rail.get_visible() and win.rail_toggle.get_visible()
screenshot('workspace-narrow.png')
# The destination list scrolls, keeping account/model controls reachable.
nav_scroll=win.sidebar.get_parent().get_parent()
adjustment=nav_scroll.get_vadjustment()
assert adjustment.get_upper()>adjustment.get_page_size()
adjustment.set_value(adjustment.get_upper()-adjustment.get_page_size());drain()
tail=win.sidebar.get_children()[-1]
position=tail.translate_coordinates(nav_scroll,0,0)
assert position is not None and 0<=position[1]<nav_scroll.get_allocated_height()
screenshot('workspace-narrow-scrolled.png')
adjustment.set_value(adjustment.get_lower())
win.rail_toggle.set_active(True);drain();assert win.project_rail.get_visible()
win.resize(1600,1000);drain(.5)
assert win.project_rail.get_allocated_width()>=230
# An explicit choice wins over the automatic width and is shared by Chat/Lucid.
assert win.project_rail.get_visible()
win.rail_toggle.set_active(False)
win.navigate('chat');assert not win.project_rail.get_visible()
win.navigate('nested');assert not win.project_rail.get_visible()
win.rail_toggle.set_active(True)
win.select_conversation('b');assert win.selected_conversation_title.get_text()=='Conversation b'
win.select_conversation('a');assert win.selected_conversation_title.get_text()=='Conversation a'
# DREAM-435: rename any conversation; delete only a stopped one, which leaves the list for good.
assert win.rename_selected.get_sensitive() and not win.delete_selected.get_sensitive()
win._rename('a','Anti-cheat review');until(lambda:win.conversations['a'].row['title']=='Anti-cheat review')
assert win.selected_conversation_title.get_text()=='Anti-cheat review'
stale_rows=client.list()
win._delete(('c',1),'Conversation c');until(lambda:'c' not in win.conversations)
assert ('delete','c',1) in client.calls and 'c' not in win.row_buttons and win.active_id=='a'
win._accept_rows(stale_rows);assert 'c' not in win.conversations
# LRU only evicts acknowledged drafts; unavailable persistence keeps a view.
win.max_views=1
win.select_conversation('b');b=win.conversations['b']
until(lambda:a.studio is None)
win.select_conversation('a');assert a.studio is not a_view
# Recreate the backend-owned page, rather than carrying draft or model across rows.
assert win.session_label.get_text().endswith('model-a') and win.workspace_path.endswith('project-a')
# A legacy/failing flush is retained, with an explicit warning.
win._attach_slot(a,dict(base=base,token='fixture-a',backend_pid=1001,session_id='saved-a'),{})
until(lambda:js(a.studio,"!!document.getElementById('draft')")=='true')
js(a.studio,'window.DreamDraftPersistence.flush=()=>Promise.resolve(false);true')
win.select_conversation('b');until(lambda:a.eviction_blocked)
assert a.studio is not None and 'could not be confirmed' in win.status_label.get_text()
# Background close must not send Stop or shutdown; dispose native viewers only.
before=[call for call in client.calls if call[0] in ('stop','recover')]
for slot in win.conversations.values():
 if slot.studio and slot.studio.get_uri() and slot.studio.get_uri().startswith('http'):
  js(slot.studio,'window.DreamDraftPersistence={flush:()=>Promise.resolve(true)};true')
win.close_background();until(lambda:win.stopped)
assert before==[call for call in client.calls if call[0] in ('stop','recover')]
assert win.stopped
# A fresh native window can read the private snapshot even without a running backend.
reopened=WorkspaceWindow(sys.executable,str(Path.cwd()),client=client,autostart=False)
reopened._recovery_archives_loaded(reopened._read_recovery_archives(),None)
assert reopened.recovery_drafts[('b',1)]['capture']['body']['text']=='unsent project B'
reopened.open_recovery_draft(('b',1));drain()
assert reopened.workspace.get_visible_child_name()=='recovery-draft' and reopened.active_id is None
assert not reopened.recovery_drafts[('b',1)].get('slot')
# DREAM-435: Stop all and close ends the workspace host too once nothing runs, so the next start runs current code.
for row in client.rows.values():row['state']='stopped'
client.shutdown=lambda:client.calls.append(('shutdown',))
reopened._stop_all_saved();until(lambda:reopened.stopped)
assert ('shutdown',) in client.calls
server.shutdown()
print('workspace journey passed: isolated views/drafts/model/terminal, chooser, targeted recovery, narrow layout, keyboard, guarded eviction, background close')
'''


def test_workspace_window_private_gtk(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK/WebKit')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / 'cache'),
               GDK_BACKEND='broadway', BROADWAY_DISPLAY=':95', NO_AT_BRIDGE='1', PYTHONPATH=str(root),
               LIBGL_ALWAYS_SOFTWARE='1', DREAM_ROOT=str(tmp_path / 'dream-state'))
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
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path)], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=65)
            assert result.returncode == 0, result.stdout + result.stderr
            assert 'workspace journey passed' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
