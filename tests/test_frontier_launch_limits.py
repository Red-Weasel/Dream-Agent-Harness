"""Chooser limits use real resolution without launching or contacting providers."""
import os
from pathlib import Path
import json

import pytest

from dream import config
from dream.core import profiles, settings
from dream.desktop import launch_limits


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path / 'runtime-settings.json')
    monkeypatch.setattr(settings, 'settings_path', profiles.settings_path)
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    for name in (*[item[0] for item in profiles.PROFILE_ENVS.values()], 'DREAM_PROFILE', 'DREAM_VISION', 'DREAM_VISION_HELPER'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, 'MAX_OUTPUT_TOKENS', 500000)
    monkeypatch.setattr(config, 'MODEL', None)
    old = settings.workspace()
    yield
    settings.set_workspace(old)


def choice(model='claude-opus-5-5'):
    return dict(kind='provider', provider='anthropic', model=model, shared_signin=True)


def saved(data):
    profiles.settings_path().write_text(json.dumps({'version': 1, **data}))


def test_model_defaults_do_not_inherit_small_profile_context(tmp_path):
    saved({'profile': 'balanced'})
    data = launch_limits.preview(choice(), tmp_path)
    assert data['fields']['context_limit']['value'] == 1000000
    assert data['fields']['output_tokens']['value'] == 8192
    assert data['recommended']['context_limit'] == 1000000
    assert data['resolved_profile'] == 'balanced'


def test_unknown_model_uses_honest_fallback_and_local_is_rejected(tmp_path):
    unknown = dict(kind='provider', provider='openai', model='unknown-fixture-model')
    data = launch_limits.preview(unknown, tmp_path)
    assert data['fields']['context_limit']['value'] == 131072
    assert 'capacity unknown' in data['fields']['context_limit']['source']
    with pytest.raises(ValueError, match='cloud agent'):
        launch_limits.preview(dict(kind='local', provider='machx'), tmp_path)


def test_inherited_global_model_environment_and_conversation_precedence(tmp_path, monkeypatch):
    saved({'overrides': {'context_limit': 800000, 'output_tokens': 12000},
           'models': {'anthropic:claude-opus-5-5': {'context_limit': 700000}}})
    data = launch_limits.preview(choice(), tmp_path)
    assert data['fields']['context_limit']['value'] == 700000
    assert 'models[' in data['fields']['context_limit']['source']
    monkeypatch.setenv('DREAM_CONTEXT_WINDOW', '32000')
    monkeypatch.setenv('DREAM_MAX_TOKENS', '2048')
    data = launch_limits.preview(choice(), tmp_path)
    assert data['fields']['context_limit']['value'] == 32000
    assert 'DREAM_CONTEXT_WINDOW' in data['fields']['context_limit']['source']
    values = {'context_limit': 500000, 'output_tokens': 10000, 'max_run_tools': 120, 'idle_timeout_s': 600}
    preview = launch_limits.preview(choice(), tmp_path, values)
    before = profiles.settings_path().read_bytes()
    with launch_limits.applied(values):
        profile = profiles.resolve_profile(__import__('dream.core.providers', fromlist=['get_provider']).get_provider('anthropic'), model=choice()['model'])
        assert profile.window() == preview['fields']['context_limit']['value'] == 500000
        assert profile.output_tokens == config.MAX_OUTPUT_TOKENS == preview['fields']['output_tokens']['value']
        assert profile.max_run_tools == 120 and profile.idle_timeout_s == 600
    assert profiles.settings_path().read_bytes() == before
    assert os.environ['DREAM_CONTEXT_WINDOW'] == '32000'
    assert config.MAX_OUTPUT_TOKENS == 500000


def test_recommendations_explicitly_replace_small_inherited_caps_without_saving(tmp_path, monkeypatch):
    saved({'overrides': {'context_limit': 32768, 'output_tokens': 1024}})
    monkeypatch.setenv('DREAM_CONTEXT_WINDOW', '48000')
    before = profiles.settings_path().read_bytes()
    initial = launch_limits.preview(choice(), tmp_path)
    reset = launch_limits.preview(choice(), tmp_path, initial['recommended'])
    assert reset['fields']['context_limit']['value'] == 1000000
    assert reset['fields']['output_tokens']['value'] == 16384
    assert profiles.settings_path().read_bytes() == before
    assert os.environ['DREAM_CONTEXT_WINDOW'] == '48000'


def test_project_output_cap_and_model_bound_are_shown(tmp_path):
    project = tmp_path / '.dream'
    project.mkdir()
    (project / 'settings.json').write_text(json.dumps({'version': 1, 'output': {'max_tokens': 3072}}))
    data = launch_limits.preview(choice(), tmp_path, {'context_limit': 2000000})
    assert data['fields']['context_limit']['value'] == 1000000
    assert data['fields']['output_tokens']['value'] == 3072
    assert 'project' in data['fields']['output_tokens']['source']


@pytest.mark.parametrize('values', [{'context_limit': 32}, {'output_tokens': True}, {'idle_timeout_s': float('nan')},
                                   {'max_run_tools': 0}, {'profile': 'nope'}, {'unrecognized': 3}, {'context_limit': None}])
def test_bad_values_cannot_launch(values):
    with pytest.raises(ValueError):
        launch_limits.validate(values)


@pytest.mark.asyncio
async def test_launch_receives_preview_values_and_restores_process_environment(tmp_path, monkeypatch):
    from dream.desktop import startup
    from dream.tui import app
    from dream.core import project_bootstrap
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)
    observed = []
    class FakeApp:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
        async def run(self):
            from dream.core.providers import get_provider
            profile = profiles.resolve_profile(get_provider(self.kwargs['provider']), model=self.kwargs['model'])
            observed.append((profile.window(), profile.output_tokens, config.MAX_OUTPUT_TOKENS))
    monkeypatch.setattr(app, 'App', FakeApp)
    values = {'context_limit': 400000, 'output_tokens': 12000}
    request = dict(choice=choice(), workspace=str(tmp_path), limits=values,
                   limits_preview=launch_limits.preview(choice(), tmp_path, values))
    await startup.run(request, tmp_path / 'status.json')
    assert observed == [(400000, 12000, 12000)]
    assert 'DREAM_CONTEXT_WINDOW' not in os.environ
    assert config.MAX_OUTPUT_TOKENS == 500000
    # Metadata changed after the preview. Refuse before initializing a session.
    request['limits_preview']['fields']['context_limit']['value'] = 12345
    with pytest.raises(ValueError, match='limits changed'):
        await startup.run(request, tmp_path / 'status.json')
    assert len(observed) == 1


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
launched = []
owner = SimpleNamespace(cwd=sys.argv[1], stopped=False, running=False, python=sys.executable,
    open_accounts=lambda: None, cancel_setup=lambda: None, open_terminal=lambda: None,
    launch_selection=launched.append)
panel = Onboarding(owner)
win = Gtk.Window()
win.set_default_size(1440, 1100)
scroll = Gtk.ScrolledWindow()
scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
scroll.add(panel)
win.add(scroll)
win.show_all()
base = dict(model='gpt-6.1-sol', profile='auto', resolved_profile='frontier', profile_source='default',
    fields={key: dict(value=value, source=source) for key, value, source in (
        ('context_limit',500000,'Installed Codex model catalog'),
        ('output_tokens',16384,'profile default'),('max_run_tools',400,'profile default'),
        ('idle_timeout_s',300,'profile default'))},
    recommended=dict(context_limit=500000, output_tokens=16384, max_run_tools=400, idle_timeout_s=300),
    note="Output is Dream's reservation for a reply. Codex manages its own output length.")
requests = []
catalog_requests = []
def query(action, callback, *args):
    payload = json.loads(args[0])
    if action == 'models':
        catalog_requests.append(payload)
        callback({'state': 'ready', 'models': [
            {'id': 'gpt-6.1-sol', 'label': 'GPT-6.1 Sol', 'efforts': []},
            {'id': 'fixture-second-model', 'label': 'Second fixture model', 'efforts': []},
        ]})
        return
    assert action == 'limits', action
    requests.append(payload)
    data = json.loads(json.dumps(base))
    data['model'] = payload['choice']['model']
    for key, value in payload['limits'].items():
        if key == 'profile':
            data['profile'] = value
        else:
            data['fields'][key] = dict(
                value=min(value, 500000) if key == 'context_limit' else value,
                source='This conversation')
    callback(data)
panel.query = query
panel.catalog_loaded(dict(choices=[dict(id='codex', kind='provider', provider='codex', ready=True,
    label='ChatGPT · Codex', model='gpt-6.1-sol', note='Synthetic signed-in account')], provider_choices=[]))
def drain():
    until = time.monotonic() + .4
    while time.monotonic() < until:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.005)
drain()
assert panel.limit_box.get_visible() and panel.start.get_sensitive()
assert panel.limit_fields['context_limit'].get_text() == '500000'
assert 'catalog' in panel.limit_sources['context_limit'].get_text()
assert not launched
panel.limit_fields['context_limit'].set_text('bad')
drain()
assert not panel.start.get_sensitive() and not launched
assert 'positive numbers' in panel.message.get_text()
panel.limit_fields['context_limit'].set_text('240000')
assert not panel.start.get_sensitive()
drain()
panel.limit_fields['output_tokens'].set_text('12000')
drain()
assert 'Effective 240,000' in panel.limit_sources['context_limit'].get_text()
panel.limit_fields['context_limit'].grab_focus()
assert win.get_focus() is panel.limit_fields['context_limit']
assert panel.limit_box.child_focus(Gtk.DirectionType.TAB_FORWARD)
assert win.get_focus() is not None and win.get_focus() is not panel.limit_fields['context_limit']
panel.launch()
assert len(launched) == 1 and launched[0]['limits']['context_limit'] == 240000
assert launched[0]['limits']['output_tokens'] == 12000
panel.limit_reset.clicked()
drain()
assert panel.limit_fields['context_limit'].get_text() == '500000'
assert catalog_requests == [{'provider': 'codex', 'transport': 'native'}]
assert not panel.main_model.get_mapped()
picker = panel.provider_model_select
assert picker.get_mapped() and picker.get_active_id() == 'gpt-6.1-sol'
assert picker.set_active_id('fixture-second-model')
assert not panel.start.get_sensitive()
drain()
assert requests[-1]['choice']['model'] == 'fixture-second-model'
assert panel.limit_snapshot['model'] == 'fixture-second-model'
assert panel.start.get_sensitive()
assert picker.set_active_id('gpt-6.1-sol')
drain()
assert requests[-1]['choice']['model'] == 'gpt-6.1-sol'
assert panel.start.get_sensitive()
# Sources and controls remain readable at desktop and compact native widths.
shots = Path(sys.argv[2]);shots.mkdir(parents=True,exist_ok=True)
frames = []
for width in (1440,900):
    win.resize(width,1100)
    drain()
    # get_size is what resize sets; the allocation also counts the frame GTK draws round the window (+52 px here)
    assert win.get_size()[0] == width, (width, win.get_size(), win.get_allocated_width())
    frames.append(win.get_allocated_width() - width)
    assert 0 <= frames[-1] <= 60 and len(set(frames)) == 1, (width, frames)      # the same small frame at every width
    assert scroll.get_allocated_width() <= width, (width, scroll.get_allocated_width())
    assert panel.get_allocated_width() <= scroll.get_allocated_width(), (panel.get_allocated_width(), scroll.get_allocated_width())
    assert panel.limit_fields['context_limit'].get_mapped()
    assert panel.get_allocated_width() <= win.get_allocated_width()
    pix=Gdk.pixbuf_get_from_window(win.get_window(),0,0,win.get_allocated_width(),win.get_allocated_height())
    pix.savev(str(shots/f'native-frontier-limits-{width}.png'),'png',[],[])
# Model selection invalidates a pending provider preview and hides its controls.
assert picker.set_active_id('fixture-second-model')
assert panel.limit_timer is not None and not panel.start.get_sensitive()
panel.choices.append(dict(id='local',kind='local',provider='machx',path='/fixture/model',ready=True,label='Local',note='Fixture local'))
local_queries = []
panel.query = lambda action, *args: local_queries.append(action)
panel.engines.set_choices(panel.choices)
panel.engines.set_active(1)
drain()
assert local_queries == ['settings'] and panel.limit_timer is None
assert not panel.limit_box.get_visible() and panel.limit_snapshot is None
win.destroy()
print('native frontier limits journey passed')
'''


def test_native_frontier_limits_journey(tmp_path):
    import shutil
    import subprocess
    import time

    broadway = shutil.which('broadwayd')
    if not broadway or not Path('/usr/bin/python3').exists():
        pytest.skip('needs private Broadway and system GTK')
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), GDK_BACKEND='broadway',
               BROADWAY_DISPLAY=':69', NO_AT_BRIDGE='1', PYTHONPATH=str(root),
               LIBGL_ALWAYS_SOFTWARE='1')
    env.update(HOME=str(tmp_path), GSETTINGS_BACKEND='memory', GIO_USE_VFS='local',
               PYTHONDONTWRITEBYTECODE='1', XDG_CONFIG_HOME=str(tmp_path / 'config'),
               XDG_CACHE_HOME=str(tmp_path / 'cache'), XDG_DATA_HOME=str(tmp_path / 'data'))
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    env.pop('DBUS_SESSION_BUS_ADDRESS', None)
    with (tmp_path / 'display.log').open('w+') as log:
        display = subprocess.Popen(
            [broadway, '--unixsocket', str(tmp_path / 'http.socket'), ':69'],
            env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                if display.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                if (tmp_path / 'broadway70.socket').exists():
                    break
                time.sleep(.02)
            result = subprocess.run(
                ['/usr/bin/python3', '-c', NATIVE_SCRIPT, str(tmp_path),
                 str(tmp_path / 'native-frontier-shots')],
                cwd=root, env=env, text=True, capture_output=True, timeout=40)
            assert result.returncode == 0, result.stdout + result.stderr
            assert 'Traceback (most recent call last):' not in result.stderr, result.stderr
            assert 'journey passed' in result.stdout
        finally:
            display.terminate()
            display.wait(timeout=5)


def test_blank_api_model_uses_same_environment_override_as_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'MODEL', 'different-fixture-model')
    data = launch_limits.preview(dict(kind='provider', provider='openai', model=None), tmp_path)
    assert data['model'] == 'different-fixture-model'
    from dream.core.engine import Engine
    engine = Engine(provider='openai', model=None, workspace=tmp_path, shared_signin=True)
    assert engine.model == data['model']
    assert engine.profile.window() == data['fields']['context_limit']['value']
    assert 'capacity unknown' in data['fields']['context_limit']['source']


def test_local_compatible_endpoint_keeps_loaded_context_authority(tmp_path, monkeypatch):
    from dataclasses import replace
    from dream.core import providers
    monkeypatch.setitem(providers.PROVIDERS, 'openai',
                        replace(providers.get_provider('openai'), base_url='http://127.0.0.1:9999/v1'))
    data = launch_limits.preview(dict(kind='provider', provider='openai', model='fixture-local'), tmp_path)
    assert data['fields']['context_limit']['value'] == profiles.PROFILES['lean'].assumed_context
    assert data['recommended']['context_limit'] != 1000000
    assert 'loaded server context' in data['note']


def test_cloud_unlimited_idle_preview_and_launch_roundtrip(tmp_path):
    saved({'profile': 'balanced'})
    data = launch_limits.preview(choice(), tmp_path)
    assert data['fields']['idle_timeout_s']['value'] is None
    assert data['recommended']['idle_timeout_s'] is None
    with launch_limits.applied({'idle_timeout_s': None}):
        assert profiles.resolve_profile(profiles.PROVIDERS['anthropic']).idle_timeout_s is None
    with launch_limits.applied({'idle_timeout_s': .5}):
        assert profiles.resolve_profile(profiles.PROVIDERS['anthropic']).idle_timeout_s == .5
