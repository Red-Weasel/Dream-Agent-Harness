"""Private software GTK journey for independent Chat and Bots CLM choices."""
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest


NATIVE_SCRIPT = r'''
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk
from dream.desktop.onboarding import Onboarding

Gdk.Screen.get_default().set_resolution(96)
css = Gtk.CssProvider()
css.load_from_path('dream/desktop/style.css')
Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
launched, loaded, inspected = [], [], []
owner = SimpleNamespace(cwd=sys.argv[1], stopped=False, running=False, python=sys.executable,
    child_env=dict, open_accounts=lambda: None, cancel_setup=lambda: None, open_terminal=lambda: None,
    launch_selection=launched.append, load_model=loaded.append)
panel = Onboarding(owner)
win = Gtk.Window()
win.set_default_size(1440, 1100)
scroll = Gtk.ScrolledWindow()
scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
scroll.add(panel)
win.add(scroll)
win.show_all()

def drain():
    until = time.monotonic() + .4
    while time.monotonic() < until:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.005)

limits = dict(model='fixture-model', profile='auto', resolved_profile='frontier', profile_source='default',
    fields={key: dict(value=value, source='Fixture default') for key, value in
            dict(context_limit=500000, output_tokens=16384, max_run_tools=400, idle_timeout_s=300).items()},
    recommended=dict(context_limit=500000, output_tokens=16384, max_run_tools=400, idle_timeout_s=300),
    note='Synthetic metadata. No model contacted.')
local = dict(selection=dict(ctx=32768, gpus=None, options={}), controls=[], identity='fixture', revision=None,
             sources=dict(ctx='Fixture context'), modes=None, notes=[])
def query(action, callback, *args):
    inspected.append(action)
    assert action in ('models', 'limits', 'settings')
    callback(json.loads(json.dumps({'state':'ready','models':[{'id':'fixture-model','label':'Fixture model','efforts':[]}]} if action=='models' else limits if action == 'limits' else local)))
panel.query = query
choices = [dict(id=kind, kind=kind, provider='machx', ready=True, label='Fixture '+kind,
                path='/fixture/model.gguf', note='Local metadata only.') for kind in ('local', 'attach')]
choices += [dict(id=provider, kind='provider', provider=provider, ready=True,
                 label=provider, note='Synthetic provider.', model='fixture-model',
                 shared_signin=provider in ('codex','anthropic','gemini'))
            for provider in ('codex', 'anthropic', 'gemini', 'xai', 'openai')]

assert not panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
assert not panel.bots_clm_toggle.get_sensitive() and not panel.bots_clm_toggle.get_active()
assert panel.clm_box.get_parent() is panel
panel.catalog_loaded(dict(choices=choices, provider_choices=[]))
drain()
assert panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
assert panel.bots_clm_toggle.get_sensitive() and not panel.bots_clm_toggle.get_active()
assert not panel.bots_clm_edited
# Saved preference can populate a pristine chooser; refresh preserves user edits.
panel.catalog_loaded(dict(choices=choices, provider_choices=[], bots_context_self_edit=True))
drain()
assert panel.bots_clm_toggle.get_active() and not panel.bots_clm_edited
panel.bots_clm_toggle.set_active(False)
panel.catalog_loaded(dict(choices=choices, provider_choices=[], bots_context_self_edit=True))
drain()
assert not panel.bots_clm_toggle.get_active() and panel.bots_clm_edited
# Exercise the real window entry/cancel methods with inert shell widgets. The
# same Onboarding instance is reused, as it is in Dream; no window or process starts.
from dream.desktop.window import DreamWindow
shell = SimpleNamespace(engine_busy=False, engine_loader=None, running=False, native_view='chat', setup_return_view='chat',
    onboarding=panel, workspace=SimpleNamespace(set_visible_child_name=lambda _: None),
    studio_stack=SimpleNamespace(set_visible_child_name=lambda _: None),
    welcome_title=Gtk.Label(), welcome_description=Gtk.Label(), startup_retry=Gtk.Button(),
    _highlight_navigation=lambda _: None, status=lambda _: None, navigate=lambda _: True)
saved_bots = {'value': False}
panel.load_catalog = lambda: panel.catalog_loaded(dict(choices=choices, provider_choices=[],
                                                       bots_context_self_edit=saved_bots['value']))
panel.bots_clm_toggle.set_active(True)
assert DreamWindow.cancel_setup(shell)
assert DreamWindow.open_setup(shell)
drain()
assert not panel.bots_clm_toggle.get_active() and not panel.bots_clm_edited
# A normal Refresh in the reopened chooser must still retain an unsaved edit.
panel.bots_clm_toggle.set_active(True)
panel.load_catalog()
drain()
assert panel.bots_clm_toggle.get_active() and panel.bots_clm_edited
panel.launch()
assert launched[-1]['bots_context_self_edit'] is True
saved_bots['value'] = True  # simulate the successful startup saving the preference
assert DreamWindow.open_setup(shell)
drain()
assert panel.bots_clm_toggle.get_active() and not panel.bots_clm_edited
saved_bots['value'] = False  # an independent Bots settings change before reopening
assert DreamWindow.open_setup(shell)
drain()
assert not panel.bots_clm_toggle.get_active() and not panel.bots_clm_edited
assert not panel.clm_toggle.get_active()
assert not panel.limit_box.get_visible()
assert 'Saved separately' in panel.bots_clm_note.get_text()
assert 'Durable Memories are separate' in panel.clm_note.get_text()
assert not panel.advanced.get_expanded() and panel.clm_toggle.get_mapped()
assert panel.clm_toggle.get_accessible().get_name() == 'Chat: Ctx Rewrite'
assert panel.bots_clm_toggle.get_accessible().get_name() == 'Bots: context rewriting'
panel.launch()
assert launched[-1]['context_self_edit'] is False
assert launched[-1]['bots_context_self_edit'] is False

# The focused native checkbox exposes GTK's standard keyboard activation action.
panel.clm_toggle.grab_focus()
assert win.get_focus() is panel.clm_toggle
assert panel.clm_toggle.activate()
drain()
assert panel.clm_toggle.get_active()
assert panel.fields['ctx'][0].get_text() == '32768'
panel.launch()
assert launched[-1]['context_self_edit'] is True
assert launched[-1]['selection']['ctx'] == 32768
# All four combinations are explicit, independent booleans in conversation requests.
for chat in (False, True):
    for bots in (False, True):
        panel.clm_toggle.set_active(chat)
        panel.bots_clm_toggle.set_active(bots)
        panel.launch()
        assert launched[-1]['context_self_edit'] is chat
        assert launched[-1]['bots_context_self_edit'] is bots
panel.fields['ctx'][0].set_text('invalid')
before = len(launched)
panel.launch()
assert len(launched) == before and 'whole number' in panel.message.get_text()
assert panel.clm_toggle.get_active(), 'Failed validation must preserve the explicit choice'
assert panel.bots_clm_toggle.get_active()
panel.fields['ctx'][0].set_text('32768')
panel.settings_loaded(local)
panel.advanced.set_expanded(False)

# Pending launch freezes the choice; a failed launch can restore it.
panel.set_running(True)
assert not panel.clm_toggle.is_sensitive()
assert not panel.bots_clm_toggle.is_sensitive()
panel.set_running(False)
assert panel.clm_toggle.is_sensitive() and panel.clm_toggle.get_active()
assert panel.bots_clm_toggle.is_sensitive() and panel.bots_clm_toggle.get_active()
panel.bots_clm_toggle.set_active(False)

shots = Path(sys.argv[2]); shots.mkdir(parents=True, exist_ok=True)
for width in (1440, 900, 620):
    win.resize(width, 1100)
    drain()
    assert panel.clm_toggle.get_mapped() and panel.clm_note.get_mapped()
    assert panel.bots_clm_toggle.get_mapped() and panel.bots_clm_note.get_mapped()
    assert panel.get_allocated_width() <= win.get_allocated_width()
    assert panel.clm_note.get_allocated_height() >= panel.clm_note.get_preferred_height_for_width(
        panel.clm_note.get_allocated_width())[0]
    pix = Gdk.pixbuf_get_from_window(win.get_window(), 0, 0, win.get_allocated_width(), win.get_allocated_height())
    pix.savev(str(shots / f'clm-local-{width}.png'), 'png', [], [])

panel.bots_clm_toggle.grab_focus()
assert win.get_focus() is panel.bots_clm_toggle
assert panel.bots_clm_toggle.activate()
drain()
assert panel.bots_clm_toggle.get_active()
panel.engines.set_active(1)
drain()
assert panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
assert panel.bots_clm_toggle.get_active(), 'Changing Chat agent must preserve Bots choice'
panel.launch()
assert launched[-1]['context_self_edit'] is False and launched[-1]['choice']['kind'] == 'attach'
assert launched[-1]['bots_context_self_edit'] is True
panel.clm_toggle.set_active(True)
panel.launch()
assert launched[-1]['context_self_edit'] is True

for i in range(2, len(choices)):
    panel.engines.set_active(i)
    drain()
    assert panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
    assert panel.bots_clm_toggle.get_sensitive() and panel.bots_clm_toggle.get_active()
    assert panel.clm_toggle.get_mapped() and 'Durable Memories are separate' in panel.clm_note.get_text()
    assert panel.limit_box.get_visible() and panel.limit_snapshot is not None
    assert panel.limit_fields['context_limit'].get_text() == '500000'
    panel.launch()
    assert launched[-1]['context_self_edit'] is False
    assert launched[-1]['bots_context_self_edit'] is True
    assert launched[-1]['limits_preview']['fields']['context_limit']['value'] == 500000
    if i == 2:
        win.resize(900, 1100)
        drain()
        pix = Gdk.pixbuf_get_from_window(win.get_window(), 0, 0, win.get_allocated_width(), win.get_allocated_height())
        pix.savev(str(shots / 'clm-provider-900.png'), 'png', [], [])
    # Shared-sign-in and direct API agents explicitly opt in just like local.
    panel.clm_toggle.set_active(True)
    panel.launch()
    assert launched[-1]['context_self_edit'] is True

# Returning to local starts Off; changing load-only mode also clears the choice.
panel.engines.set_active(0)
drain()
assert panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
panel.clm_toggle.set_active(True)
panel.set_load_only(True)
assert not panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
assert not panel.bots_clm_toggle.get_sensitive() and panel.bots_clm_toggle.get_active()
assert 'Loading weights does not change' in panel.clm_note.get_text()
assert 'Loading weights does not change' in panel.bots_clm_note.get_text()
drain()
pix = Gdk.pixbuf_get_from_window(win.get_window(), 0, 0, win.get_allocated_width(), win.get_allocated_height())
pix.savev(str(shots / 'clm-load-only-900.png'), 'png', [], [])
owner.running = True
panel.launch()
assert loaded[-1]['context_self_edit'] is False
assert 'bots_context_self_edit' not in loaded[-1]
owner.running = False
panel.launch()
assert launched[-1]['context_self_edit'] is False
assert 'bots_context_self_edit' not in launched[-1]
panel.set_load_only(False)
assert panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
assert panel.bots_clm_toggle.get_sensitive() and panel.bots_clm_toggle.get_active()

# No selected agent and failed metadata keep launch unavailable.
panel.catalog_loaded(dict(choices=[], provider_choices=[]))
assert not panel.start.get_sensitive()
assert not panel.clm_toggle.get_sensitive() and not panel.clm_toggle.get_active()
assert not panel.bots_clm_toggle.get_sensitive() and panel.bots_clm_toggle.get_active()
panel.catalog_loaded(dict(choices=choices, provider_choices=[]))
panel.query = lambda *_: None
panel.engines.set_active(1)
panel.engines.set_active(0)
assert panel.settings is None
before = len(launched)
panel.clm_toggle.set_active(True)
panel.launch()
assert len(launched) == before and 'Wait for model settings' in panel.message.get_text()
assert set(inspected) == {'settings', 'limits', 'models'}, 'Only settings, limits and explicit model discovery may query'
win.destroy()
print('native CLM chooser journey passed')
'''


def test_native_clm_chooser_journey(tmp_path):
    if not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), GDK_BACKEND='broadway', BROADWAY_DISPLAY=':73',
               NO_AT_BRIDGE='1', PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1',
               DREAM_ROOT=str(tmp_path))   # DREAM-827: the chooser starts from saved settings; not this machine's
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', str(tmp_path / 'http.socket'), ':73'],
                                   env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway74.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(['/usr/bin/python3', '-c', NATIVE_SCRIPT, str(tmp_path),
                                     str(root / 'artifacts/dream360-review')], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=40)
            assert result.returncode == 0, result.stdout + result.stderr
            assert 'journey passed' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
