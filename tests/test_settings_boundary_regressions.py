"""Malformed settings and source-aware failures, with isolated files and no providers."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

import pytest

from dream.core import profiles, settings
from dream.core.providers import Provider
from dream.environment import NumericEnvironmentError, read_numeric
from dream.gui import settings_panel


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name, _ in profiles.PROFILE_ENVS.values():
        monkeypatch.delenv(name, raising=False)
    for name in ('DREAM_PROFILE', 'DREAM_RERANK_CANDIDATES', 'DREAM_GUI_PORT', 'DREAM_SEARXNG_PORT'):
        monkeypatch.delenv(name, raising=False)


def write_global(value):
    path = profiles.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path


def project(tmp_path, value):
    root = tmp_path / 'workspace'
    directory = root / '.dream'
    directory.mkdir(parents=True)
    (directory / 'settings.json').write_text(json.dumps(value))
    settings.set_workspace(root)
    return root


def test_directory_settings_refusal_closes_descriptor(tmp_path):
    before = len(os.listdir('/proc/self/fd'))
    for _ in range(10):
        with pytest.raises(ValueError, match='settings must be a regular file') as caught:
            profiles.read_settings(tmp_path)
        assert str(tmp_path) in str(caught.value)
    assert len(os.listdir('/proc/self/fd')) == before


@pytest.mark.parametrize('text', ['²', '①', '²' * 300, '9' * 4301])
def test_output_rejects_unicode_and_unbounded_digits(text):
    for setter in (lambda: settings.set_value('output.max_tokens', text),
                   lambda: settings_panel.save('output.max_tokens', text)):
        with pytest.raises(ValueError, match='output.max_tokens') as caught:
            setter()
        assert 'integer string conversion' not in str(caught.value)
    assert not profiles.settings_path().exists()


def test_long_zero_prefix_is_accepted_without_unbounded_int_conversion():
    settings.set_value('output.max_tokens', '0' * 5000 + '256')
    assert settings.read()['output']['max_tokens'] == 256


@pytest.mark.parametrize('host, local', [
    ('[::1%127.x]', True), ('[::ffff:127.0.0.1]', True), ('[fe80::1%x.localhost]', False),
    ('127.example.com', False), ('127.1.2.3', True), ('foo.localhost', True), ('0.0.0.0', True),
    ('127.0.0.1%remote.example', False),
])
def test_local_detection_parses_addresses_before_host_suffixes(host, local):
    assert profiles.is_local(Provider('openai', 'test', 'openai', f'http://{host}/')) is local


def test_searchable_workspace_is_not_silently_ignored(tmp_path):
    root = project(tmp_path, {'output': {'max_tokens': 512}})
    root.chmod(0o100)
    try:
        assert settings.read()['output']['max_tokens'] == 512
        assert settings.project_problem() is None
    finally:
        root.chmod(0o700)


def test_unopenable_workspace_is_reported(tmp_path):
    path = tmp_path / 'not-a-directory'
    path.write_text('fixture')
    settings.set_workspace(path)
    assert 'not a directory' in settings.project_problem()


def test_unrelated_global_roles_do_not_hide_project_behaviour(tmp_path):
    write_global({'roles': 42, 'behaviour': {'context_trigger': 80}})
    project(tmp_path, {'behaviour': {'context_trigger': 90, 'response_style': 'concise', 'vitals': False},
                       'output': {'max_tokens': 512}})
    assert settings.context_policy()['context_trigger'] == 90
    assert settings.vitals_enabled() is False
    assert settings._own_section(settings._validate_output)['max_tokens'] == 512


def test_unapproved_cloud_role_still_rejects_entire_project(tmp_path):
    write_global({'roles': 42, 'behaviour': {'context_trigger': 80}})
    project(tmp_path, {'roles': {'reviewer': {'model': 'unapproved'}}, 'behaviour': {'context_trigger': 90}})
    assert settings.context_policy()['context_trigger'] == 80


def test_effective_target_matches_runtime_normalization():
    write_global({'behaviour': {'context_target': 60}})
    row = settings.effective()['behaviour.context_target']
    assert row.value == settings.context_policy()['context_target'] == 49
    assert 'moved below' in row.source


@pytest.mark.parametrize('roles, key', [
    (42, 'roles.verifier.model'), ([], 'roles.verifier.model'),
    ({'verifier': 'bad'}, 'roles.verifier.model'), ({'verifier': None}, 'roles.verifier.model'),
    ({'subagents': []}, 'roles.subagents.default.model'),
])
def test_role_path_errors_name_file_and_preserve_bytes(roles, key):
    path = write_global({'roles': roles})
    before = path.read_bytes()
    with pytest.raises(ValueError, match='must be an object') as caught:
        settings.set_value(key, 'fixture-model')
    assert str(path) in str(caught.value)
    assert path.read_bytes() == before


@pytest.mark.parametrize('roles', [42, [], {'subagents': []}])
def test_whole_role_parent_errors_preserve_bytes(roles):
    path = write_global({'roles': roles})
    before = path.read_bytes()
    with pytest.raises(ValueError, match='must be an object'):
        settings.set_role('roles.subagents.default', {'model': 'fixture-model'})
    assert path.read_bytes() == before


def test_unresolvable_extension_path_does_not_hide_other_paths(monkeypatch):
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', '~no-such-dream-user-93837/config.json')
    paths = settings.paths()
    assert 'DREAM_EXTENSION_SETTINGS' in paths['extensions']
    assert 'could not be resolved' in paths['extensions']
    assert paths['global'] == str(profiles.settings_path())


@pytest.mark.parametrize('name, value', [('DREAM_PROFILE', 'bogus'), ('DREAM_CONTEXT_WINDOW', '0'),
                                       ('DREAM_RERANK_CANDIDATES', 'abc')])
def test_environment_errors_name_source_without_blaming_file(monkeypatch, name, value):
    path = write_global({})
    monkeypatch.setenv(name, value)
    result = settings_panel.view(provider='openai', model=None)
    assert not result['ok']
    assert name in result['error']
    assert 'repair it by hand' not in result['error']
    assert path.read_text() == '{}'


def test_unknown_provider_does_not_blame_settings_file():
    result = settings_panel.view(provider='not-a-provider', model=None)
    assert not result['ok']
    assert 'provider' in result['error']
    assert 'repair it by hand' not in result['error']


@pytest.mark.parametrize('key', ['output.max_tokens', 'overrides.output_tokens'])
def test_busy_save_is_retryable_not_a_value_error(monkeypatch, key):
    path = write_global({})
    monkeypatch.setattr(profiles, 'SETTINGS_LOCK_TIMEOUT_S', 0)
    with Path(str(path) + '.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match='busy.*retry'):
            settings_panel.save(key, '512')
    assert path.read_text() == '{}'
    settings_panel.save(key, '512')


@pytest.mark.parametrize('key', ['output.max_tokens', 'overrides.output_tokens'])
def test_fifo_lock_has_actionable_message(key):
    path = write_global({})
    os.mkfifo(str(path) + '.lock')
    with pytest.raises(ValueError, match='lock path must be a regular file'):
        settings_panel.save(key, '512')
    assert path.read_text() == '{}'


@pytest.mark.parametrize('value', ['nan', 'inf', '1e400'])
def test_nonfinite_override_is_value_error_without_file_blame(value):
    with pytest.raises(ValueError, match='finite number') as caught:
        settings_panel.save('overrides.output_tokens', value)
    assert 'repair' not in str(caught.value)
    assert not profiles.settings_path().exists()


@pytest.mark.parametrize('name', ['DREAM_GUI_PORT', 'DREAM_SEARXNG_PORT'])
@pytest.mark.parametrize('text', ['-1', '65536', '70000', str(10**20)])
def test_port_bounds_apply_at_shared_parser(name, text):
    with pytest.raises(NumericEnvironmentError, match='0 to 65535'):
        read_numeric(name, environ={name: text})


@pytest.mark.parametrize('value', ['0', '65535'])
def test_valid_port_saves_and_editor_bounds(value):
    settings_panel.save('numeric.gui_port', value)
    rows = [row for section in settings_panel.view(provider='openai', model=None)['sections'] for row in section['rows']]
    row = next(row for row in rows if row['key'] == 'numeric.gui_port')
    assert row['edit']['min'] == 0
    assert row['edit']['max'] == 65535
    assert row['edit']['value'] == int(value)


def test_malformed_json_save_names_file_syntax():
    path = write_global({})
    path.write_text('{ broken')
    with pytest.raises(ValueError, match='valid JSON'):
        settings_panel.save('overrides.output_tokens', '512')
    assert path.read_text() == '{ broken'


@pytest.mark.parametrize('missing', [True, False])
def test_unusable_workspace_save_names_folder(tmp_path, missing):
    path = tmp_path / 'unusable'
    if not missing:
        path.write_text('fixture')
    settings.set_workspace(path)
    with pytest.raises(ValueError, match='workspace folder cannot be opened'):
        settings_panel.save('output.max_tokens', '512', scope='project')


@pytest.mark.parametrize('key', ['behaviour.context_trigger', 'nested.max_agents'])
def test_sibling_integer_setters_do_not_expose_python_digit_limit(key):
    with pytest.raises(ValueError) as caught:
        settings.set_value(key, '9' * 4301)
    assert 'integer string conversion' not in str(caught.value)
    assert key in str(caught.value)


def test_invalid_port_panel_save_preserves_file():
    path = write_global({'numeric': {'gui_port': '1234'}})
    before = path.read_bytes()
    with pytest.raises(ValueError):
        settings_panel.save('numeric.gui_port', '70000')
    assert path.read_bytes() == before


def test_malformed_global_role_does_not_authorize_project_cloud_model(tmp_path):
    write_global({'roles': {'reviewer': {'provider': 'not-configured'}}, 'behaviour': {'context_trigger': 80}})
    project(tmp_path, {'roles': {'reviewer': {'model': 'unapproved'}}, 'behaviour': {'context_trigger': 90}})
    assert settings.context_policy()['context_trigger'] == 80
