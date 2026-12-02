"""Actual private GTK chooser behavior, without model or provider connections."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

SCRIPT = r'''
import json, sys, time
from pathlib import Path
from types import SimpleNamespace
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk
from dream.desktop.onboarding import Onboarding
Gdk.Screen.get_default().set_resolution(96)
css=Gtk.CssProvider();css.load_from_path('dream/desktop/style.css')
Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(),css,Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
launched=[]
owner=SimpleNamespace(cwd=sys.argv[1],stopped=False,running=False,python=sys.executable,child_env=dict,
 open_accounts=lambda:None,cancel_setup=lambda:None,open_terminal=lambda:None,
 launch_selection=launched.append,load_model=lambda _:None)
panel=Onboarding(owner);win=Gtk.Window();win.set_default_size(1000,1000)
scroll=Gtk.ScrolledWindow();scroll.add(panel);win.add(scroll);win.show_all()
def drain():
 until=time.monotonic()+.4
 while time.monotonic()<until:
  while Gtk.events_pending():Gtk.main_iteration_do(False)
  time.sleep(.005)
limits=dict(model='fixture-model',profile='auto',resolved_profile='frontier',profile_source='default',
 fields={k:dict(value=v,source='Fixture default') for k,v in dict(context_limit=500000,output_tokens=16384,max_run_tools=400,idle_timeout_s=300).items()},
 recommended=dict(context_limit=500000,output_tokens=16384,max_run_tools=400,idle_timeout_s=300),note='No provider contacted.')
panel.query=lambda action,callback,*args:callback(json.loads(json.dumps({'state':'ready','models':[{'id':'fixture-model','label':'Fixture model','efforts':[]}]} if action=='models' else limits)))
choices=[dict(id=p,kind='provider',provider=p,ready=True,label=p,note='Fixture',model='fixture-model',shared_signin=True)
 for p in ('anthropic','codex','grok','antigravity')]
panel.catalog_loaded(dict(choices=choices,provider_choices=[]))
for index in range(len(choices)):
 panel.engines.set_active(index);drain()
 assert panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
 panel.clm_toggle.grab_focus();assert panel.clm_toggle.activate();drain()
 assert panel.clm_options.get_sensitive(), (index,panel.clm_toggle.get_active(),panel.clm_available())
 assert panel.clm_schedule.get_active_id()=='auto'
 panel.launch();assert launched[-1]['context_management']['schedule']=='auto'
 panel.clm_manager.set_active_id('companion');panel.clm_schedule.set_active_id('step')
 panel.launch();assert launched[-1]['context_management']['mode']=='companion'
 assert launched[-1]['context_management']['schedule']=='step'
 assert launched[-1]['context_self_edit'] is True
 panel.clm_toggle.set_active(False);panel.launch()
 assert launched[-1]['context_management']['mode']=='off'
 assert launched[-1]['context_self_edit'] is False
# A saved missing model cannot silently become the first returned model.
panel.clm_toggle.set_active(True)
panel.provider_models_loaded({'state':'ready','models':[{'id':'available','label':'Available','efforts':['high']}]})
assert panel.main_model.get_text()=='fixture-model'
assert panel.provider_model_select.get_active_id()=='__saved__'
assert not panel.provider_model_valid()
panel.provider_model_select.set_active_id('available');drain()
assert panel.main_model.get_text()=='available' and panel.provider_model_valid()
# DREAM-439: no typed model ID is offered; the model is always chosen from the list.
texts=lambda:[row[0] for row in panel.provider_model_select.get_model()]
assert not panel.provider_model_select.set_active_id('__custom__')
assert not any(t.startswith('Custom') for t in texts()) and not panel.main_model.get_visible()
assert panel.provider_model_select.get_active_id()=='available' and panel.provider_model_valid()
# A signed-out provider list offers Dream's known models, marked as suggestions.
panel.provider_models_loaded({'state':'signed_out','models':[],'error':'Fixture sign-in absent.',
 'fallback':[{'id':'known-model','label':'Known model','efforts':[],'catalog_source':'bundled','suggested':True}]})
assert 'Known model · suggested' in texts() and not any(t.startswith('Custom') for t in texts())
assert "Dream's known models" in panel.provider_model_note.get_text()
panel.provider_model_select.set_active_id('known-model');drain()
assert panel.main_model.get_text()=='known-model'
# Overall refresh invalidates an older provider-model callback.
callbacks=[];model_completions=[]
original_query=panel.query;original_loaded=panel.provider_models_loaded
panel.query=lambda action,callback,*args:callbacks.append((action,callback))
panel.provider_models_loaded=model_completions.append
panel.refresh_provider_models()
older_model_callback=callbacks[-1][1]
panel.load_catalog()
older_model_callback({'state':'ready','models':[]})
assert not model_completions, 'Overall refresh accepted an older provider-model response'
panel.query=original_query;panel.provider_models_loaded=original_loaded
panel.provider_model_refresh.set_sensitive(True)
# A limit preview must not discard a pending catalog response.
import threading
import dream.desktop.onboarding as onboarding
release=threading.Event();received=[]
def delayed_catalog(*args,**kwargs):
 assert release.wait(3)
 return SimpleNamespace(returncode=0,stdout=json.dumps({'state':'ready','models':[]}),stderr='')
onboarding.subprocess.run=delayed_catalog
Onboarding.query(panel,'models',received.append,'{}')
panel.queue_limits();drain()
release.set();drain()
assert len(received)==1, 'Limit edit discarded current catalog response'
panel.clm_toggle.set_active(False)
assert not panel.clm_options.get_sensitive()
panel.set_load_only(True);assert not panel.clm_toggle.get_sensitive()
assert not panel.clm_toggle.get_active()
win.destroy();print('context rewrite chooser passed')
'''


def test_context_rewrite_shared_signin_chooser(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), GDK_BACKEND='broadway', BROADWAY_DISPLAY=':91',
               NO_AT_BRIDGE='1', PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1',
               DREAM_ROOT=str(tmp_path))   # DREAM-827: the chooser starts from saved settings; not this machine's
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':91'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway92.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path)], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=30)
            assert result.returncode == 0, result.stdout + result.stderr
            assert 'chooser passed' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
