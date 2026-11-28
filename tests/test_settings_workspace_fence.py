"""Settings requests retain their workspace/session across queued and concurrent work."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from dream import config
from dream.core import settings
from dream.core.profiles import settings_path
from dream.gui import settings_panel
from dream.gui.settings_app import SettingsServer
from dream.tui.app import App


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ('DREAM_MAX_TOKENS', 'DREAM_PROFILE', 'DREAM_CONTEXT_WINDOW'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, 'MAX_OUTPUT_TOKENS_OVERRIDE', None)


def app_for(path, session='session-a'):
    app = App.__new__(App)
    app.workspace = path
    app.provider = 'machx'
    app.model = None
    app.mode = 'auto'
    app._settings_startup_id = 'startup:fixture'
    app.engine = SimpleNamespace(session_id=session, provider=SimpleNamespace(key='machx'),
                                 model='fixture', backend=SimpleNamespace(vitals=True))
    settings.set_workspace(path)
    return app


def request(view, *, key='output.max_tokens', value=11111, scope='project'):
    return dict(action='settings_save', key=key, value=value, scope=scope,
                expected_workspace=view['workspace'], expected_session_id=view['session_id'])


@pytest.mark.parametrize("scope", ["global", "project"])
@pytest.mark.parametrize("switch", ["workspace", "session", "both"])
def test_queued_save_refuses_new_workspace_and_session(tmp_path, scope, switch):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    app = app_for(a)
    payload = request({'workspace': str(a), 'session_id': 'session-a'}, scope=scope)
    if switch in ('workspace', 'both'):
        app.workspace = b
        settings.set_workspace(b)
    if switch in ('session', 'both'):
        app.engine.session_id = 'session-b'
    with pytest.raises(ValueError, match='[Rr]efresh'):
        app._studio_settings('settings_save', payload)
    assert not (a / settings.PROJECT_FILE).exists()
    assert not (b / settings.PROJECT_FILE).exists()
    assert not settings_path().exists()
    assert app.engine.backend.vitals is True


def test_workspace_change_during_write_cannot_redirect_it(tmp_path, monkeypatch):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    app = app_for(a)
    payload = request({'workspace': str(a), 'session_id': 'session-a'})
    original = settings._project_dir_fd

    def changed_workspace(*, create):
        if create:
            settings.set_workspace(b)
            app.workspace = b
            app.engine = SimpleNamespace(session_id='session-b', backend=SimpleNamespace(vitals=True))
        return original(create=create)

    monkeypatch.setattr(settings, '_project_dir_fd', changed_workspace)
    result = app._studio_settings('settings_save', payload)
    assert result['settings']['workspace'] == str(a)
    assert result['settings']['session_id'] == 'session-a'
    assert (a / settings.PROJECT_FILE).is_file()
    assert not (b / settings.PROJECT_FILE).exists()
    assert settings.workspace() == b


def test_global_save_cannot_mutate_replacement_backend(tmp_path, monkeypatch):
    app = app_for(tmp_path)
    old = app.engine.backend
    payload = request(app._studio_settings('settings_get', {}), key='behaviour.vitals', value=False, scope='global')
    original = settings_panel.save
    replacement = SimpleNamespace(vitals=True)

    def switch(*args, **kwargs):
        result = original(*args, **kwargs)
        app.engine = SimpleNamespace(session_id='session-b', backend=replacement)
        return result

    monkeypatch.setattr(settings_panel, 'save', switch)
    result = app._studio_settings('settings_save', payload)
    assert old.vitals is True
    assert replacement.vitals is True
    assert result['settings']['session_id'] == 'session-a'


@pytest.mark.parametrize('mutation', [
    lambda p: p.pop('expected_workspace'), lambda p: p.pop('expected_session_id'),
    lambda p: p.update(expected_workspace=[]), lambda p: p.update(expected_session_id=None),
    lambda p: p.update(expected_session_id=''), lambda p: p.update(expected_session_id='different'),
    lambda p: p.update(expected_workspace='relative'), lambda p: p.update(unexpected=True),
])
def test_missing_invalid_or_stale_identity_never_writes(tmp_path, mutation):
    app = app_for(tmp_path)
    payload = request(app._studio_settings('settings_get', {}), scope='global')
    mutation(payload)
    with pytest.raises(ValueError):
        app._studio_settings('settings_save', payload)
    assert not settings_path().exists()


def test_concurrent_views_are_bound_to_each_instance(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ('a', 'b')]
    for path in paths:
        path.mkdir()
    apps = [app_for(path, f'session-{i}') for i, path in enumerate(paths)]
    barrier = Barrier(2)
    original = settings_panel.view

    def simultaneous(**kwargs):
        barrier.wait(timeout=3)
        return original(**kwargs)

    monkeypatch.setattr(settings_panel, 'view', simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda app: app._studio_settings('settings_get', {}), apps))
    assert [v['project_file'] for v in results] == [str(p / settings.PROJECT_FILE) for p in paths]
    assert [v['workspace'] for v in results] == list(map(str, paths))


def test_startup_identity_and_reset_remain_bound(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    server = SettingsServer(a, startup=True)
    view = server.settings_action({'action': 'settings_get'})
    assert view['session_id'].startswith('startup:')
    assert view['settings_session_kind'] == 'startup'
    settings.set_workspace(b)
    result = server.settings_action(request(view))
    assert result['settings']['project_file'] == str(a / settings.PROJECT_FILE)
    server.settings_action(request(view, value=None))
    with settings.bind_workspace(a):
        assert 'max_tokens' not in settings.read_project().get('output', {})
    assert not (b / settings.PROJECT_FILE).exists()


def test_unbound_project_refused_and_nested_bindings_restore(tmp_path):
    settings.set_workspace(tmp_path)
    with settings.bind_workspace(None):
        assert settings.workspace() is None
        with settings.bind_workspace(tmp_path / 'nested'):
            assert settings.workspace() == tmp_path / 'nested'
        assert settings.project_path() is None
        with pytest.raises(ValueError):
            settings_panel.save('output.max_tokens', 9000, scope='project')
    assert settings.workspace() == tmp_path


@pytest.mark.parametrize('scope', ['project', 'global'])
def test_current_running_session_saves_and_resets(tmp_path, scope):
    app = app_for(tmp_path)
    view = app._studio_settings('settings_get', {})
    assert view['settings_session_kind'] == 'running'
    app._studio_settings('settings_save', request(view, key='behaviour.vitals', value=False, scope=scope))
    assert app.engine.backend.vitals is False
    app._studio_settings('settings_save', request(view, key='behaviour.vitals', value=None, scope=scope))
    assert app.engine.backend.vitals is True


def test_startup_identity_cannot_be_reused_by_another_window(tmp_path):
    first, second = SettingsServer(tmp_path), SettingsServer(tmp_path)
    payload = request(first.settings_action({'action': 'settings_get'}))
    with pytest.raises(ValueError, match='[Rr]efresh'):
        second.settings_action(payload)
    assert not (tmp_path / settings.PROJECT_FILE).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('startup', [False, True])
async def test_http_identity_and_authorization_boundaries(tmp_path, startup):
    import httpx
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer

    app = None if startup else app_for(tmp_path)
    server = SettingsServer(tmp_path, startup=True) if startup else StudioServer(
        EventBus(), on_control=app._runtime_control)
    headers = {'x-dream-token': server.token}
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1') as client:
        get = await client.post('/api/control', headers=headers, json={'action': 'settings_get'})
        assert get.status_code == 200, get.text
        view = get.json()['result']
        payload = request(view)
        unauthorized = await client.post('/api/control', json=payload)
        assert unauthorized.status_code == 401
        crossed = await client.post('/api/control', headers={**headers, 'origin': 'https://elsewhere.invalid'}, json=payload)
        assert crossed.status_code == 403
        missing = dict(payload)
        missing.pop('expected_session_id')
        refusal = await client.post('/api/control', headers=headers, json=missing)
        assert refusal.status_code == 400
        assert 'Refresh Settings' in refusal.json()['error']
        assert not (tmp_path / settings.PROJECT_FILE).exists()
        accepted = await client.post('/api/control', headers=headers, json=payload)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()['result']['settings']['session_id'] == view['session_id']
        assert (tmp_path / settings.PROJECT_FILE).is_file()
