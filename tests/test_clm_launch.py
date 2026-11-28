"""CLM chooser decisions stay local to the conversation, never saved settings."""
from types import SimpleNamespace
import json

import pytest

from dream.core import profiles, settings
from dream.desktop import startup
from test_frontier_launch_limits import choice, isolated as _isolated

isolated = _isolated


@pytest.mark.parametrize('value', [True, False])
async def test_startup_passes_explicit_clm_choice_without_settings_write(tmp_path, monkeypatch, value):
    from dream.core import project_bootstrap
    from dream.tui import app
    from dream.local import machx
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)
    monkeypatch.setattr(machx, 'served_model_id', lambda: 'fixture-local')
    monkeypatch.setattr(machx, 'served_model_path', lambda: None)
    profiles.settings_path().write_text(json.dumps({'version': 1, 'behaviour': {'context_self_edit': not value}}))
    before = profiles.settings_path().read_bytes()
    observed = []

    class FakeApp:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def run(self):
            observed.append((self.initial_context_self_edit, settings.context_policy()['context_self_edit']))

    monkeypatch.setattr(app, 'App', FakeApp)
    request = {'workspace': str(tmp_path), 'choice': {'kind': 'attach', 'provider': 'machx', 'model': 'fixture-local'},
               'context_self_edit': value}
    await startup.run(request, tmp_path / 'status.json')
    assert observed == [(value, not value)]
    assert profiles.settings_path().read_bytes() == before


@pytest.mark.parametrize('value', ['on', 'false', 0, 1, None, {}, []])
async def test_invalid_clm_type_refused_before_session_initialization(tmp_path, monkeypatch, value):
    from dream.core import project_bootstrap
    touched = []
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: touched.append(True))
    request = {'workspace': str(tmp_path), 'choice': choice(), 'context_self_edit': value}
    with pytest.raises(ValueError, match='CLM|Context rewriting'):
        await startup.run(request, tmp_path / 'status.json')
    assert touched == []


async def test_cloud_clm_can_be_enabled_and_false_is_explicit(tmp_path, monkeypatch):
    from dream.core import project_bootstrap
    from dream.tui import app
    touched = []
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: touched.append(True) or [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)
    observed = []

    class FakeApp:
        def __init__(self, **kwargs):
            pass

        async def run(self):
            observed.append(self.initial_context_self_edit)

    monkeypatch.setattr(app, 'App', FakeApp)
    request = {'workspace': str(tmp_path), 'choice': choice(), 'context_self_edit': True}
    await startup.run(request, tmp_path / 'status.json')
    assert touched == [True]
    request['context_self_edit'] = False
    await startup.run(request, tmp_path / 'status.json')
    assert observed == [True, False]


@pytest.mark.parametrize('value', [None, False, True])
def test_app_boot_and_new_session_keep_its_own_clm_choice(tmp_path, monkeypatch, value):
    from dream.tui import app
    owner = object.__new__(app.App)
    owner.provider, owner.model, owner.workspace, owner.moe = 'machx', 'fixture-local', tmp_path, None
    if value is not None:
        owner.initial_context_self_edit = value
    monkeypatch.setattr(app, 'Engine', lambda **kwargs: SimpleNamespace(**kwargs))
    first, second = owner._boot_engine(), owner._boot_engine()
    assert first.context_self_edit_override is second.context_self_edit_override is value


def test_invalid_app_clm_choice_rejected_without_constructing_engine(tmp_path, monkeypatch):
    from dream.tui import app
    owner = object.__new__(app.App)
    owner.initial_context_self_edit = 'on'
    monkeypatch.setattr(app, 'Engine', lambda **_: pytest.fail('must validate before constructing Engine'))
    with pytest.raises(ValueError, match='CLM|Context rewriting'):
        owner._boot_engine()
