"""Two chooser decisions route to independent Chat and Bots state."""
import json

import pytest

from dream.bots import settings as bot_settings
from dream.core import profiles, settings
from dream.desktop import startup
from test_frontier_launch_limits import choice, isolated as _isolated

isolated = _isolated


@pytest.fixture(autouse=True)
def private_bots(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_BOTS_ROOT', str(tmp_path / 'bots'))


@pytest.mark.parametrize('chat,bots', [(False, False), (True, False), (False, True), (True, True)])
async def test_launch_routes_independent_clm_choices(tmp_path, monkeypatch, chat, bots):
    from dream.core import project_bootstrap
    from dream.local import machx
    from dream.tui import app

    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)
    monkeypatch.setattr(machx, 'served_model_id', lambda: 'fixture-local')
    monkeypatch.setattr(machx, 'served_model_path', lambda: None)
    profiles.settings_path().write_text(json.dumps({'version': 1, 'behaviour': {'context_self_edit': not chat}}))
    before = profiles.settings_path().read_bytes()
    bot_settings.save({'preferences': {'stream_replies': False}})
    observed = []

    class FakeApp:
        def __init__(self, **kwargs):
            pass

        async def run(self):
            observed.append((self.initial_context_self_edit,
                             bot_settings.read()['preferences']['context_self_edit'],
                             settings.context_policy()['context_self_edit']))

    monkeypatch.setattr(app, 'App', FakeApp)
    await startup.run({'workspace': str(tmp_path),
        'choice': {'kind': 'attach', 'provider': 'machx', 'model': 'fixture-local'},
        'context_self_edit': chat, 'bots_context_self_edit': bots}, tmp_path / 'status.json')
    assert observed == [(chat, bots, not chat)]
    assert profiles.settings_path().read_bytes() == before
    assert bot_settings.read()['preferences']['stream_replies'] is False


@pytest.mark.parametrize('invalid', [None, 0, 1, 'on', 'false', {}, []])
async def test_invalid_bots_clm_refused_before_any_launch_write(tmp_path, monkeypatch, invalid):
    from dream.core import project_bootstrap
    touched = []
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: touched.append(True))
    with pytest.raises(ValueError, match='Bots CLM'):
        await startup.run({'workspace': str(tmp_path), 'choice': choice(),
                           'context_self_edit': False, 'bots_context_self_edit': invalid}, tmp_path / 'status.json')
    assert touched == []
    assert not (tmp_path / 'bots' / 'settings.json').exists()


async def test_hosted_chat_can_choose_local_bots_clm_without_enabling_chat(tmp_path, monkeypatch):
    from dream.core import project_bootstrap
    from dream.tui import app
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)
    observed = []

    class FakeApp:
        def __init__(self, **kwargs):
            pass

        async def run(self):
            observed.append((self.initial_context_self_edit, bot_settings.read()['preferences']['context_self_edit']))

    monkeypatch.setattr(app, 'App', FakeApp)
    await startup.run({'workspace': str(tmp_path), 'choice': choice(),
                       'context_self_edit': False, 'bots_context_self_edit': True}, tmp_path / 'status.json')
    assert observed == [(False, True)]


async def test_legacy_launch_does_not_reset_saved_bots_choice(tmp_path, monkeypatch):
    from dream.core import project_bootstrap
    from dream.tui import app
    bot_settings.save({'preferences': {'context_self_edit': True}})
    before = (tmp_path / 'bots' / 'settings.json').read_bytes()
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)

    class FakeApp:
        def __init__(self, **kwargs):
            pass

        async def run(self):
            pass

    monkeypatch.setattr(app, 'App', FakeApp)
    await startup.run({'workspace': str(tmp_path), 'choice': choice()}, tmp_path / 'status.json')
    assert (tmp_path / 'bots' / 'settings.json').read_bytes() == before


async def test_unreadable_bots_preferences_refuse_launch_without_replacing_file(tmp_path, monkeypatch):
    from dream.core import project_bootstrap
    from dream.tui import app
    path = tmp_path / 'bots' / 'settings.json'
    path.parent.mkdir()
    path.write_text('{unfinished owner settings')
    before = path.read_bytes()
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(startup, 'publish', lambda *args: None)
    monkeypatch.setattr(startup, '_stop_loaded', lambda *args: None)

    class FakeApp:
        def __init__(self, **kwargs):
            pass

        async def run(self):
            pytest.fail('must not start after the independent preference failed to save')

    monkeypatch.setattr(app, 'App', FakeApp)
    with pytest.raises(ValueError, match='cannot be saved'):
        await startup.run({'workspace': str(tmp_path), 'choice': choice(),
                           'context_self_edit': False, 'bots_context_self_edit': True}, tmp_path / 'status.json')
    assert path.read_bytes() == before


def test_catalog_reports_separate_bots_preference_without_contacting_model(tmp_path, monkeypatch):
    from dream.local import machx
    monkeypatch.setattr(machx, 'served_model_id', lambda: None)
    monkeypatch.setattr(machx, 'available', lambda: False)
    monkeypatch.setattr(startup, 'account_choices', lambda: ([], []))
    assert startup.catalog()['bots_context_self_edit'] is False
    bot_settings.save({'preferences': {'context_self_edit': True}})
    before = (tmp_path / 'bots' / 'settings.json').read_bytes()
    assert startup.catalog()['bots_context_self_edit'] is True
    assert (tmp_path / 'bots' / 'settings.json').read_bytes() == before
