"""DREAM-754 (the owner, 2026-11-23: [feedback]): in a real GTK window, the model list of a frontier provider can be opened and changed from the
start screen. Fixture catalogs; no provider is contacted and no model is loaded."""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

NATIVE_SCRIPT = r'''
import json
import sys
import time
from types import SimpleNamespace

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from dream.desktop.onboarding import Onboarding

MODELS = {'anthropic': [{'id': 'claude-fable-5-2', 'label': 'Fable 5.2', 'efforts': ['low', 'high']},
                        {'id': 'claude-opus-5-5', 'label': 'Opus 5.5', 'efforts': ['low', 'high']}],
          'codex': [{'id': 'gpt-6.2-sol', 'label': 'GPT-6.2 Sol', 'efforts': ['high']},
                    {'id': 'gpt-6.2-astra', 'label': 'GPT-6.2 Astra', 'efforts': ['high']}]}
LIMITS = dict(profile='auto', resolved_profile='frontier', profile_source='default',
              fields={key: dict(value=value, source='fixture') for key, value in (
                  ('context_limit', 500000), ('output_tokens', 16384), ('max_run_tools', 400), ('idle_timeout_s', 300))},
              recommended=dict(context_limit=500000, output_tokens=16384, max_run_tools=400, idle_timeout_s=300), note='fixture')


def drain(seconds=0.45):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.01)


def query(action, callback, *args):
    if action == 'models':
        callback({'state': 'ready', 'models': MODELS[json.loads(args[0])['provider']]})
    elif action == 'limits':
        callback(json.loads(json.dumps({**LIMITS, 'model': json.loads(args[0])['choice']['model']})))


def provider(key, label):
    return dict(id=key, label=label, display_name=label, provider=key, model=None, ready=True, kind='provider',
                shared_signin=True, load_method='Use shared account', note='')


owner = SimpleNamespace(cwd=sys.argv[1], stopped=False, running=False, python=sys.executable, open_accounts=lambda: None,
                        cancel_setup=lambda: None, open_terminal=lambda: None, launch_selection=lambda request: None)
panel = Onboarding(owner)
panel.query = query
window = Gtk.Window()
window.set_default_size(1440, 1100)
scroll = Gtk.ScrolledWindow()
scroll.add(panel)
window.add(scroll)
window.show_all()
picker = panel.provider_model_select

# As the window opens the start screen: reset first, with nothing chosen yet, then the list arrives.
panel.set_running(False)
assert not picker.get_sensitive(), 'nothing is chosen yet'
panel.catalog_loaded({'choices': [provider('anthropic', 'Claude'), provider('codex', 'Codex'),
                                  dict(id='local', label='Fixture GGUF', path='/fixture.gguf', kind='local', provider='machx', ready=True, note='')],
                      'provider_choices': [dict(key='anthropic', models=[], efforts=[], effort_note=''),
                                           dict(key='codex', models=[], efforts=[], effort_note='')]})
drain()
assert picker.get_active_id() == 'claude-fable-5-2', picker.get_active_id()
assert picker.get_sensitive(), 'CLAUDE: the model list is greyed out'
assert picker.set_active_id('claude-opus-5-5')
drain()
assert panel.main_model.get_text() == 'claude-opus-5-5' and panel.start.get_sensitive()
panel.engines.set_active(1)
drain()
assert picker.get_active_id() == 'gpt-6.2-sol' and picker.get_sensitive(), 'CODEX: the model list is greyed out'
assert picker.set_active_id('gpt-6.2-astra')
drain()
assert panel.main_model.get_text() == 'gpt-6.2-astra' and panel.start.get_sensitive()
panel.set_running(True)                    # a launch in progress keeps the list shut, even if the selection is redrawn
assert not picker.get_sensitive()
panel.selected()
assert not picker.get_sensitive(), 'a launch in progress must keep it shut'
panel.set_running(False)
assert picker.get_sensitive()
panel.engines.set_active(2)                 # a local model has no provider list
drain(0.1)
assert not picker.get_sensitive()
print('journey passed')
'''


def test_the_model_list_of_a_frontier_provider_can_be_changed_at_the_start(tmp_path):
    broadway = shutil.which("broadwayd")
    if not broadway or not Path("/usr/bin/python3").exists():
        pytest.skip("needs private Broadway and system GTK")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), GDK_BACKEND="broadway", BROADWAY_DISPLAY=":73", NO_AT_BRIDGE="1",
               PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE="1", HOME=str(tmp_path), GSETTINGS_BACKEND="memory",
               GIO_USE_VFS="local", PYTHONDONTWRITEBYTECODE="1", XDG_CONFIG_HOME=str(tmp_path / "config"),
               XDG_CACHE_HOME=str(tmp_path / "cache"), XDG_DATA_HOME=str(tmp_path / "data"))
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        env.pop(name, None)
    with (tmp_path / "display.log").open("w+") as log:
        display = subprocess.Popen([broadway, "--unixsocket", str(tmp_path / "http.socket"), ":73"], env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / "broadway74.socket").exists():
                    break
                time.sleep(.02)
            result = subprocess.run(["/usr/bin/python3", "-c", NATIVE_SCRIPT, str(tmp_path)], cwd=root, env=env, text=True,
                                    capture_output=True, timeout=40)
            assert result.returncode == 0, result.stdout + result.stderr
            assert "journey passed" in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)
