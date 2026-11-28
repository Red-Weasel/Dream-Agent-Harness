"""DREAM-451: a conversation that is not running, or whose page failed to load, never shows a blank page; a Recover
whose process ends at once leaves no "Previous draft" button. Real window on a private display."""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = r'''
import copy, sys, time, threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from dream.desktop.workspace_window import WorkspaceWindow
from dream.desktop.window import DreamWindow
from dream.desktop import engine_controls
import dream.desktop.workspace_window as ww

root=Path(sys.argv[1])
for name in ('project-a','project-r','project-b'): (root/name).mkdir(exist_ok=True)
class FakeClient:
 def __init__(self):
  self.root=root/'host';self.selection=None
  self.rows={
   'a':dict(id='a',generation=1,title='Live conversation',workspace=str(root/'project-a'),provider='machx',model='Qwen-Loaded',effort='high',state='ready',session_id='saved-a',updated_at=1),
   'b':dict(id='b',generation=1,title='Unreachable conversation',workspace=str(root/'project-b'),provider='machx',model='Qwen-Loaded',effort='high',state='ready',session_id='saved-b',updated_at=1),
   'r':dict(id='r',generation=3,title='Previous conversation',workspace=str(root/'project-r'),provider='machx',model='DeepSeek-Saved',effort='high',state='recoverable',session_id='saved-r',updated_at=2,error='Conversation process ended; review before recovery')}
 def list(self):return dict(sessions=list(copy.deepcopy(self.rows).values()),selection=self.selection)
 def select(self,ident,view='chat'):self.selection=dict(id=ident,view=view)
 def attach(self,ident,generation):
  if ident=='a':return dict(base=BASE,token='fixture-a',backend_pid=1001,session_id='saved-a')
  if ident=='b':return dict(base=DEAD,token='fixture-b',backend_pid=1002,session_id='saved-b')
  raise ValueError('Conversation process is not running')
 def recover(self,ident,generation,request_id=None,choice=None,effort=None):
  row=self.rows[ident];row['generation']+=1;row['state']='starting';row['updated_at']+=1;row.pop('error',None)
  return copy.deepcopy(row)
 def die(self,ident):
  row=self.rows[ident];row['state']='recoverable';row['updated_at']+=1;row['error']='Conversation process ended; review before recovery'
client=FakeClient()
DreamWindow._poll_engine=lambda self:False
engine_controls.served_model=lambda:'Qwen-Loaded'
ww.session_status=lambda base,token:{}
win=WorkspaceWindow(sys.executable,str(Path.cwd()),client=client,autostart=False,max_views=3)
win.onboarding.load_catalog=lambda:None
win._host_ready=True

def drain(seconds=.25):
 end=time.monotonic()+seconds
 while time.monotonic()<end:
  while Gtk.events_pending():Gtk.main_iteration_do(False)
  time.sleep(.005)
def until(check,what,seconds=8):
 end=time.monotonic()+seconds
 while time.monotonic()<end:
  drain(.05)
  if check():return
 raise AssertionError(what+' | '+shown())
def shown():
 slot=win.conversations.get(win.active_id)
 return repr((win.active_id,win.workspace.get_visible_child_name(),win.studio_stack.get_visible_child_name(),
  slot.studio.get_uri() if slot and slot.studio else None,win.welcome_title.get_text()))
page=lambda:win.studio_stack.get_visible_child_name()

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def do_GET(self):
  html=b"""<!doctype html><h1>Fixture conversation page</h1><script>
  window.DreamWorkspaceVisibility={setActive(value){},setConnected(value){}};
  window.DreamDraftPersistence={flush(){return Promise.resolve(true)}};</script>"""
  self.send_response(200);self.send_header('Content-Type','text/html');self.end_headers();self.wfile.write(html)
server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
threading.Thread(target=server.serve_forever,daemon=True).start()
BASE='http://127.0.0.1:'+str(server.server_port)
closed=ThreadingHTTPServer(('127.0.0.1',0),Handler);DEAD='http://127.0.0.1:'+str(closed.server_port);closed.server_close()

win._accept_rows(client.list());drain(.3)
win.select_conversation('a');win._poll()
until(lambda:page()=='web' and win.conversations['a'].studio.get_uri(),'a running conversation shows its page')

# The owner's case: a previous conversation is clicked, then Chat in the left menu.
win.select_conversation('r');drain(.3)
assert page()=='welcome' and win.welcome_title.get_text()=='This conversation is not running',shown()
win._poll();drain(.6)
win.navigate('chat');drain(.4)
assert page()=='welcome' and win.welcome_title.get_text()=='This conversation is not running','the left menu showed a blank page: '+shown()

# Recover whose process ends at once: the reason again, and no "Previous draft" button for a view that never loaded.
win.session_action('recover','r');drain(.6);win._poll();drain(.6)
client.die('r');win._poll();drain(1.0)
assert page()=='welcome' and win.welcome_title.get_text()=='This conversation is not running',shown()
assert not win.recovery_drafts,'a failed Recover left a Previous draft button: '+repr(list(win.recovery_drafts))

# A running conversation whose page cannot be loaded says so instead of showing a blank view.
win.select_conversation('b');win._poll()
until(lambda:win.conversations['b'].load_failed,'the unreachable page was reported as failed')
drain(.4)
assert page()=='welcome' and 'did not load' in win.welcome_title.get_text(),shown()
win.navigate('chat');drain(.4)
assert page()=='welcome','the left menu showed the failed page: '+shown()

# The running conversation's page is still there when it is picked again.
win.select_conversation('a');win._poll()
until(lambda:page()=='web' and win.active_id=='a','the running conversation shows its page again')
print('resume-451 ok',flush=True)
'''


def test_not_running_or_unloaded_conversation_never_shows_a_blank_page(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs broadwayd and the system Python with GTK and WebKit')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), XDG_CACHE_HOME=str(tmp_path / 'cache'),
               GDK_BACKEND='broadway', BROADWAY_DISPLAY=':91', NO_AT_BRIDGE='1', PYTHONPATH=str(root),
               LIBGL_ALWAYS_SOFTWARE='1', DREAM_ROOT=str(tmp_path / 'dream-state'))
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':91'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(150):
                if (tmp_path / 'broadway92.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path)], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=120)
        finally:
            display.terminate()
            display.wait(timeout=5)
    assert result.returncode == 0 and 'resume-451 ok' in result.stdout, result.stdout[-2500:] + result.stderr[-2500:]
