"""Literal terminal settings, safe scope parsing, and honest runtime provenance."""
import io
import json
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.core import settings
from dream.core.profiles import PROFILES, settings_path
from dream.tui.app import App


def app(backend=None):
    instance = App.__new__(App)
    instance.engine = SimpleNamespace(provider=SimpleNamespace(key='openai'), model='m:100:',
                                     backend=backend or SimpleNamespace(), store=None)
    instance.renderer = SimpleNamespace(console=Console(file=io.StringIO(), width=500,
                                                       force_terminal=False, color_system=None))
    return instance


def output(instance):
    return instance.renderer.console.file.getvalue()


@pytest.mark.parametrize('command', ['show', 'get literal', 'path', 'get nope:x:'])
async def test_settings_preserves_rich_emoji_codes(monkeypatch, command):
    monkeypatch.setattr(settings, 'effective', lambda **_: {'literal': settings.Effective('value:x:', 'source:100:')})
    monkeypatch.setattr(settings, 'paths', lambda: {'workspace': '/project:x:1 [draft]'})
    instance = app()
    await instance._settings_command(command)
    text = output(instance)
    assert '❌' not in text and '💯' not in text
    expected = '/project:x:1 [draft]' if command == 'path' else 'nope:x:' if command.startswith('get nope') else 'm:100:'
    assert expected in text


@pytest.mark.parametrize('value', ['[bold]x[/bold]', r'a\\[1]\\'])
async def test_settings_columns_preserve_literal_text_and_alignment(monkeypatch, value):
    monkeypatch.setattr(settings, 'effective', lambda **_: {'literal': settings.Effective(value, 'SOURCE')})
    instance = app()
    await instance._settings_command('get literal')
    line = next(line for line in output(instance).splitlines() if line.startswith('literal'))
    assert value in line
    assert line.index('SOURCE') == 78


async def test_unknown_setting_cannot_emit_escape_sequence(monkeypatch):
    monkeypatch.setattr(settings, 'effective', lambda **_: {})
    instance = app()
    await instance._settings_command('get \x1b[2J')
    assert '\x1b' not in output(instance)
    assert r'\x1b[2J' in output(instance)


async def test_check_preserves_paths_and_model_names(monkeypatch):
    monkeypatch.setattr(settings, 'check', lambda **_: {'path': '/project:x:1', 'model': 'm:100:'})
    instance = app()
    await instance._settings_command('check')
    assert '/project:x:1' in output(instance)
    assert 'm:100:' in output(instance)


@pytest.mark.parametrize('command', ['set behaviour.vitals off--project',
    'unset behaviour.vitals --projct', 'unset behaviour.vitals unexpected'])
async def test_invalid_scope_syntax_cannot_change_global_settings(command):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'behaviour': {'vitals': True}}))
    before = path.read_bytes()
    await app()._settings_command(command)
    assert path.read_bytes() == before


async def test_noop_unset_does_not_refresh_invalid_behaviour():
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'behaviour': 'malformed'}))
    before = path.read_bytes()
    backend = SimpleNamespace(vitals=True)
    instance = app(backend)
    await instance._settings_command('unset behaviour.vitals')
    assert 'was not set' in output(instance)
    assert backend.vitals is True
    assert path.read_bytes() == before


@pytest.mark.parametrize('reported,limit', [(None, None), (100000, 16000)])
async def test_assumed_or_capped_context_is_not_claimed_as_server_report(monkeypatch, reported, limit):
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from dataclasses import replace
    backend = OpenAICompatBackend.__new__(OpenAICompatBackend)
    backend.n_ctx = None
    backend.profile = replace(PROFILES['balanced'], context_limit=limit)
    backend.capability_status = lambda: {'context_tokens': {'known': reported is not None, 'value': reported}}
    monkeypatch.setattr(settings, 'effective', lambda **_: {})
    instance = app(backend)
    await instance._settings_command('show')
    assert f'context window in use: {backend._window():,}' in output(instance)
    assert 'as the model server reports it' not in output(instance)
