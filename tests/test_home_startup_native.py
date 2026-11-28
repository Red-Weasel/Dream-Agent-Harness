"""Home-first native routing, private GTK display and no model/provider operations."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import pytest


SCRIPT = r'''
import sys
import time
from unittest.mock import Mock, patch
from types import SimpleNamespace
from dream.desktop import engine_controls
engine_controls.served_model = lambda *a, **k: None
from dream.desktop.window import DreamWindow, Gtk, WebKit2

def drain():
    for _ in range(20):
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.005)

window = DreamWindow(sys.executable, sys.argv[1], [], autostart=False)
window._poll_engine = lambda: False
calls = []
window.onboarding.load_catalog = lambda: calls.append('catalog')
window.start_terminal = lambda: calls.append('start')
try:
    drain()
    assert window.native_view == 'home'
    assert window.nav_buttons['home'].get_style_context().has_class('selected')
    assert not window.onboarding.get_visible()
    assert not window.running and window.child_pid is None and calls == []
    window._show_engine_state()
    assert window.load_button.get_sensitive()

    # The existing model-free process is reused across all startup destinations.
    process = Mock()
    process.poll.return_value = None
    with patch('dream.desktop.window.subprocess.Popen', return_value=process) as spawned:
        assert window._open_startup_view('home')
        assert '--startup' in spawned.call_args.args[0]
        window.navigate('chat')
        window.navigate('settings')
        assert spawned.call_count == 1
    assert window.native_view == 'settings'
    assert window.nav_buttons['settings'].get_style_context().has_class('selected')
    assert window.workspace.get_visible_child_name() == 'startup-settings'
    assert calls == []
    # Invalidate the fake process's pending address poll before proceeding.
    from gi.repository import GLib
    if window.settings_timer:
        GLib.source_remove(window.settings_timer)
        window.settings_timer = None
    window.settings_process = None

    # No-session chooser keeps explicit Start consent and returns to the originating tab.
    window.native_view = 'chat'
    assert window.open_setup()
    assert window.onboarding.headline.get_text() == 'Connect an agent'
    provider = dict(id='codex', kind='provider', provider='codex', ready=True, label='Codex', note='Fixture')
    window.onboarding.catalog_loaded(dict(choices=[provider], provider_choices=[]))
    assert not window.onboarding.library_actions.get_visible()
    assert calls == ['catalog'] and not window.running
    navigations = []
    original_navigate = window.navigate
    window.navigate = navigations.append
    window.cancel_setup()
    assert navigations == ['chat'] and calls == ['catalog']
    window.navigate = original_navigate

    # An empty local library still exposes browse and recovery after a provider selection.
    window.load_button.clicked()
    window.onboarding.catalog_loaded(dict(choices=[provider], provider_choices=[]))
    drain()
    assert window.onboarding.load_only
    assert window.onboarding.library_actions.get_visible()
    assert window.onboarding.locations.get_visible()
    assert window.onboarding.browse_file.get_mapped()
    assert 'No local models found' in window.onboarding.message.get_text()
    assert not window.onboarding.start.get_sensitive()
    assert not window.onboarding.main_model.get_visible()
    assert not window.onboarding.main_effort.get_visible()
    assert not window.running and 'start' not in calls

    # The complete form and error remain usable at desktop and compact native sizes.
    from gi.repository import Gdk
    shots = __import__('pathlib').Path(sys.argv[2])
    shots.mkdir(parents=True, exist_ok=True)
    for width, height in ((1440, 960), (900, 900)):
        window.resize(width, height)
        drain()
        assert window.onboarding.browse_file.get_mapped()
        assert window.onboarding.cancel.get_mapped()
        window.onboarding.browse_file.grab_focus()
        assert window.get_focus() is window.onboarding.browse_file
        window.onboarding.child_focus(Gtk.DirectionType.TAB_FORWARD)
        assert window.get_focus() is not None
        pix = Gdk.pixbuf_get_from_window(window.get_window(), 0, 0,
                                         window.get_allocated_width(), window.get_allocated_height())
        pix.savev(str(shots / f'native-empty-local-{width}.png'), 'png', [], [])

    # Local Start before a session uses the existing bootstrap; in-session Load stays in-session.
    local = dict(id='local', kind='local', provider='machx', ready=True,
                 label='Fixture local model', note='Fixture', path='/fixture/model.gguf')
    window.onboarding.query = lambda *args: None
    window.onboarding.catalog_loaded(dict(choices=[local], provider_choices=[]))
    window.onboarding.settings = dict(identity='fixture', revision=None)
    window.onboarding.fields = {}
    launches, loads = [], []
    window.launch_selection = launches.append
    window.load_model = loads.append
    window.onboarding.launch()
    assert len(launches) == 1 and not loads and not window.running
    window.running = True
    window.connected = True
    window.onboarding.launch()
    assert len(loads) == 1 and len(launches) == 1
    assert not window.open_setup(), 'An active conversation must not be silently replaced'
    window.native_view = 'chat'
    window._dispatch_view = Mock(return_value=True)
    window.navigate('home')
    assert window.running and window.native_view == 'home'
    assert window.studio_stack.get_visible_child_name() == 'web'
    assert len(launches) == 1 and len(loads) == 1
    window.engine_busy = 'Loading'
    assert not window._load_clicked(None)
    window.engine_busy = None

    # Native launch actions are accepted only from the visible authenticated root.
    bridge = Mock(settings_address=('http://127.0.0.1:3210', 'fixture-token'), connected=False)
    bridge.settings_view.get_uri.return_value = 'http://127.0.0.1:3210/?startup=1#token=fixture-token'
    bridge.workspace.get_visible_child_name.return_value = 'startup-settings'
    bridge._trusted_startup_document = lambda view: DreamWindow._trusted_startup_document(bridge, view)
    value = Mock()
    value.get_js_value.return_value.is_string.return_value = True
    value.get_js_value.return_value.to_string.return_value = 'setup'
    DreamWindow._startup_action(bridge, bridge.settings_view, value)
    bridge.open_setup.assert_called_once_with(focus_workspace=False)
    for uri in ('https://other.invalid/#token=fixture-token',
                'http://127.0.0.1:3210/api/accounts#token=fixture-token',
                'http://127.0.0.1:3210/#token=wrong'):
        bridge.settings_view.get_uri.return_value = uri
        assert not DreamWindow._startup_action(bridge, bridge.settings_view, value)
    assert bridge.open_setup.call_count == 1
    bridge.settings_view.get_uri.return_value = 'http://127.0.0.1:3210/#token=fixture-token'
    value.get_js_value.return_value.to_string.return_value = '{"command":"load"}'
    assert not DreamWindow._startup_action(bridge, bridge.settings_view, value)
    bridge.workspace.get_visible_child_name.return_value = 'terminal'
    value.get_js_value.return_value.to_string.return_value = 'setup'
    assert not DreamWindow._startup_action(bridge, bridge.settings_view, value)

    window.running = window.connected = False
    window.workspace.set_visible_child_name('startup-settings')
    window._startup_error('Home could not connect. Retry Home.')
    drain()
    assert window.startup_retry.get_visible() and not window.onboarding.get_visible()
    assert 'could not connect' in window.welcome_description.get_text()
    assert 'start' not in calls
    print('native Home startup, chooser, trust, busy and failure journeys passed')
finally:
    window.running = False
    window.settings_process = None
    window.destroy()
'''


@pytest.mark.skipif(not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists(),
                    reason='needs broadwayd and system GTK bindings')
def test_home_startup_native_journey(tmp_path):
    root = Path(__file__).resolve().parents[1]
    shots = root / 'artifacts/dream-home-settings-review-20261020'
    with tempfile.TemporaryDirectory(prefix='dream-home-display-') as runtime:
        env = dict(os.environ, XDG_RUNTIME_DIR=runtime, GDK_BACKEND='broadway', BROADWAY_DISPLAY=':63',
                   NO_AT_BRIDGE='1', PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1',
                   WEBKIT_DISABLE_COMPOSITING_MODE='1')
        env.pop('DISPLAY', None)
        env.pop('WAYLAND_DISPLAY', None)
        with open(Path(runtime) / 'display.log', 'w+') as log:
            display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', runtime + '/http.socket', ':63'],
                                       env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if display.poll() is not None:
                        log.seek(0)
                        raise AssertionError(log.read())
                    if Path(runtime, 'broadway64.socket').exists():
                        break
                    time.sleep(.02)
                result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT, str(tmp_path), str(shots)],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=60)
                assert result.returncode == 0, result.stdout + result.stderr
                assert 'journeys passed' in result.stdout
            finally:
                display.terminate()
                display.wait(timeout=5)


HELPER_SCRIPT = r'''
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch
from dream.desktop import engine_controls
engine_controls.served_model = lambda *a, **k: None
from dream.desktop.window import DreamWindow, Gtk
from gi.repository import Gdk

# Broadway has no physical resolution; WebKit otherwise scales from -1 DPI.
screen = Gdk.Screen.get_default()
if screen.get_resolution() <= 0:
    screen.set_resolution(96)

def drain():
    while Gtk.events_pending():
        Gtk.main_iteration_do(False)
    time.sleep(.01)

def wait(check, seconds=15):
    deadline = time.monotonic() + seconds
    while not check() and time.monotonic() < deadline:
        drain()
    assert check(), 'Native startup page did not become ready'

def js(view, script):
    results = []
    def received(v, result, _):
        try:
            results.append(v.run_javascript_finish(result).get_js_value().to_string())
        except Exception as exc:
            results.append('ERROR: ' + str(exc))
    view.run_javascript(script, None, received, None)
    wait(lambda: bool(results))
    assert not results[0].startswith('ERROR:'), results[0]
    return results[0]

# Keep the production helper/server/page while substituting account observation.
import subprocess
real_popen = subprocess.Popen
fixture_code = """
import runpy
from dream.gui.accounts import StudioAccounts
async def snapshot(self):
    return {'accounts': [{'provider': key, 'label': label, 'status': 'signed_out',
                          'detail': 'Fixture account. No sign-in performed.'}
                         for key, label in [('anthropic', 'Claude'), ('codex', 'Codex'),
                                            ('grok', 'Grok'), ('antigravity', 'Gemini')]], 'api_keys': []}
async def control(self, payload):
    raise ValueError('Account actions are disabled in this fixture')
StudioAccounts.snapshot = snapshot
StudioAccounts.control = control
runpy.run_module('dream.gui.settings_app', run_name='__main__')
"""
def fixture_popen(command, *args, **kwargs):
    if command[1:3] == ['-m', 'dream.gui.settings_app']:
        command = [command[0], '-c', fixture_code, *command[3:]]
    return real_popen(command, *args, **kwargs)
patcher = patch('dream.desktop.window.subprocess.Popen', side_effect=fixture_popen)
patcher.start()
window = DreamWindow(sys.argv[1], sys.argv[2], [], autostart=False)
window._poll_engine = lambda: False
catalog_calls = []
window.onboarding.load_catalog = lambda: catalog_calls.append('catalog')
shots = Path(sys.argv[3]); shots.mkdir(parents=True, exist_ok=True)
try:
    window._open_startup_view('home')
    wait(lambda: bool(window.settings_address) and window._trusted_startup_document(window.settings_view))
    # Wait for the actual packaged page, rather than only its authenticated address.
    wait(lambda: js(window.settings_view, 'String(!!window.DreamWorkspace)') == 'true')
    geometry = json.loads(js(window.settings_view, """JSON.stringify({
        viewport:innerWidth,
        font:parseFloat(getComputedStyle(document.body).fontSize),
        content:document.querySelector('.dh-content').getBoundingClientRect().width
    })"""))
    assert 12 <= geometry['font'] <= 24, geometry
    assert 600 <= geometry['viewport'] < 3000, geometry
    assert geometry['content'] >= 250, geometry
    assert window.settings_process.poll() is None
    helper_pid = window.settings_process.pid
    for destination in ('home', 'chat', 'settings'):
        assert window.navigate(destination)
        wait(lambda: js(window.settings_view, 'document.documentElement.dataset.dreamView') == destination)
        assert window.native_view == destination
        assert window.nav_buttons[destination].get_style_context().has_class('selected')
        assert window.settings_process.pid == helper_pid
        assert not window.running and window.child_pid is None and catalog_calls == []
        assert js(window.settings_view, 'String(window.DREAM_SESSION.startup_only)') == 'true'
        for width, height in ((1440, 960), (900, 900)):
            for _ in range(3):
                window.resize(width, height)
                deadline = time.monotonic() + .2
                while time.monotonic() < deadline:
                    drain()
            pix = Gdk.pixbuf_get_from_window(window.get_window(), 0, 0,
                                             window.get_allocated_width(), window.get_allocated_height())
            pix.savev(str(shots / f'native-startup-{destination}-{width}.png'), 'png', [], [])
    window.navigate('chat')
    wait(lambda: js(window.settings_view, 'document.documentElement.dataset.dreamView') == 'chat')
    js(window.settings_view, "window.webkit.messageHandlers.dreamStartupAction.postMessage('setup');'sent'")
    wait(lambda: window.onboarding.get_mapped())
    assert window.setup_return_view == 'chat' and catalog_calls == ['catalog']
    assert not window.running and window.child_pid is None
    window.onboarding.cancel.clicked()
    wait(lambda: window.workspace.get_visible_child_name() == 'startup-settings')
    assert window.native_view == 'chat'
    print('actual model-free native Home Chat Settings and chooser return passed')
finally:
    process = window.settings_process
    window.destroy()
    if process is not None:
        process.wait(timeout=8)
    patcher.stop()
'''


@pytest.mark.skipif(not shutil.which('broadwayd') or not Path('/usr/bin/python3').exists(),
                    reason='needs broadwayd and system GTK bindings')
def test_actual_model_free_startup_shell(tmp_path):
    root = Path(__file__).resolve().parents[1]
    shots = root / 'artifacts/dream-home-settings-review-20261020'
    with tempfile.TemporaryDirectory(prefix='dream-home-shell-') as runtime:
        env = dict(os.environ, XDG_RUNTIME_DIR=runtime, GDK_BACKEND='broadway', BROADWAY_DISPLAY=':64',
                   NO_AT_BRIDGE='1', PYTHONPATH=str(root), LIBGL_ALWAYS_SOFTWARE='1',
                   WEBKIT_DISABLE_COMPOSITING_MODE='1', DREAM_ROOT=str(tmp_path), DREAM_SEMANTIC_MEMORY='0',
                   DREAM_EXTERNAL_SKILLS='0', XDG_CACHE_HOME=str(tmp_path / 'cache'))
        env.pop('DISPLAY', None)
        env.pop('WAYLAND_DISPLAY', None)
        with open(Path(runtime) / 'display.log', 'w+') as log:
            display = subprocess.Popen([shutil.which('broadwayd'), '--unixsocket', runtime + '/http.socket', ':64'],
                                       env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if display.poll() is not None:
                        log.seek(0)
                        raise AssertionError(log.read())
                    if Path(runtime, 'broadway65.socket').exists():
                        break
                    time.sleep(.02)
                result = subprocess.run(['/usr/bin/python3', '-c', HELPER_SCRIPT,
                                         str(root / '.venv/bin/python'), str(tmp_path), str(shots)],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=90)
                assert result.returncode == 0, result.stdout + result.stderr
                assert 'chooser return passed' in result.stdout
            finally:
                display.terminate()
                display.wait(timeout=5)
