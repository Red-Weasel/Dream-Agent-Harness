"""Strict saved Council JSON and consistent empty/home settings overrides."""
import importlib.util
import json
from pathlib import Path

import pytest

from dream import config, extensions
from dream.core import moe
from dream.local.model_presets import Presets


@pytest.mark.parametrize('fragment', [
    '"timeout_seconds":NaN', '"timeout_seconds":Infinity',
    '"timeout_seconds":-Infinity', '"timeout_seconds":1e400',
    '"advisor_efforts":{"codex":-1e400}',
    '"advisor_models":{"codex":"\\ud800"}', '"\\udc80":true',
    '"advisors":["\\ud800"]',
    '"timeout_seconds":NaN,"timeout_seconds":90',
    '"advisor_models":{"codex":"\\ud800","codex":"ok"}',
    '"max_concurrency":2,"max_concurrency":3',
])
def test_invalid_council_json_is_file_error_and_never_rewritten(tmp_path, monkeypatch, fragment):
    path = tmp_path / 'council.json'
    raw = '{"orchestrator":"machx","advisors":[],%s}' % fragment
    path.write_text(raw)
    monkeypatch.setattr(moe, 'CONFIG_PATH', path)
    with pytest.raises(ValueError):
        moe._read_config()
    assert moe.load_config() is None
    entry, reason = moe.config_problem()
    assert entry is None and reason.isprintable()
    assert 'could not be used' in moe.config_note()
    assert path.read_text() == raw


def test_valid_council_unicode_and_finite_numbers(tmp_path, monkeypatch):
    path = tmp_path / 'council.json'
    raw = {'orchestrator': 'machx', 'advisors': ['codex'],
           'advisor_models': {'codex': 'fixture-🌙'}, 'timeout_seconds': 12.5}
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(moe, 'CONFIG_PATH', path)
    assert moe._read_config() == raw
    assert moe.load_config().timeout_seconds == 12.5
    assert moe.config_problem() is None


def _fresh_config():
    # Evaluate the real import-time MCP path without reloading global config
    # out from underneath other tests. Import performs no writes.
    spec = importlib.util.spec_from_file_location('dream._path_config_fixture', config.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('value', [None, '', '~/settings.json', 'relative/settings.json'])
def test_runtime_settings_path_overrides(tmp_path, monkeypatch, value):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('DREAM_ROOT', str(tmp_path / 'root'))
    monkeypatch.chdir(tmp_path)
    for variable in ('DREAM_EXTENSION_SETTINGS', 'DREAM_MODEL_PRESETS', 'DREAM_MCP_CONFIG'):
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
    fresh = _fresh_config()
    if not value:
        assert extensions.settings_path() == config.DATA_DIR / 'config/extensions.json'
        assert Presets().path == config.DATA_DIR / 'config/model-presets.json'
        assert fresh.MCP_CONFIG_PATH == tmp_path / 'root/mcp.json'
    else:
        expected = tmp_path / 'home/settings.json' if value.startswith('~') else Path(value)
        assert extensions.settings_path() == Presets().path == fresh.MCP_CONFIG_PATH == expected
    assert not (tmp_path / 'home').exists()
    assert not (tmp_path / 'root').exists()


def test_home_override_is_used_by_actual_settings_readers(tmp_path, monkeypatch):
    from dream.mcp_client import load_config

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', '~/extensions.json')
    monkeypatch.setenv('DREAM_MODEL_PRESETS', '~/presets.json')
    monkeypatch.setenv('DREAM_MCP_CONFIG', '~/mcp.json')
    (tmp_path / 'extensions.json').write_text('{"version":1,"overrides":{"tool:fixture":false}}')
    (tmp_path / 'presets.json').write_text('{"version":1,"models":{"fixture":{}}}')
    server = {'name': 'fixture', 'command': 'never-executed', 'args': [], 'env': {}}
    (tmp_path / 'mcp.json').write_text(json.dumps({'servers': [server]}))
    assert extensions.settings()['overrides'] == {'tool:fixture': False}
    assert Presets()._read() == {'version': 1, 'models': {'fixture': {}}}
    assert load_config(_fresh_config().MCP_CONFIG_PATH) == ([server], [])


def test_explicit_preset_path_keeps_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_MODEL_PRESETS', '~/other.json')
    assert Presets(tmp_path / 'explicit.json').path == tmp_path / 'explicit.json'


@pytest.mark.parametrize('literal_exists', [False, True])
def test_unknown_home_is_rejected_without_startup_crash_or_literal_access(tmp_path, monkeypatch, literal_exists):
    from dream.mcp_client import load_config
    from dream.mcp_registry import publish
    from dream.bots.apps import add_server
    from dream.core.settings import paths

    unknown = '~no-such-dream-user-93837/settings.json'
    monkeypatch.chdir(tmp_path)
    for name in ('DREAM_MCP_CONFIG', 'DREAM_MODEL_PRESETS', 'DREAM_EXTENSION_SETTINGS'):
        monkeypatch.setenv(name, unknown)
    # An attacker-controlled literal folder must not be read or overwritten.
    literal = tmp_path / unknown
    if literal_exists:
        literal.parent.mkdir()
        literal.write_text('{"version":1,"models":{},"servers":[],"overrides":{}}')
    before = literal.read_bytes() if literal_exists else None
    fresh = _fresh_config()
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', fresh.MCP_CONFIG_PATH)
    presets = Presets()  # constructing settings and importing config stays safe
    assert extensions.settings_path() == presets.path == fresh.MCP_CONFIG_PATH == Path(unknown)
    with pytest.raises(extensions.SettingsError, match='DREAM_EXTENSION_SETTINGS.*could not be resolved'):
        extensions.settings()
    assert extensions.is_enabled('tool:fixture') is False
    with pytest.raises(extensions.SettingsError, match='DREAM_EXTENSION_SETTINGS'):
        extensions.set_enabled('tool:fixture', True)
    with pytest.raises(ValueError, match='DREAM_MODEL_PRESETS.*could not be resolved'):
        presets._read()
    with pytest.raises(ValueError, match='DREAM_MODEL_PRESETS'):
        with presets._locked():
            pytest.fail('must not enter write lock')
    servers, warnings = load_config(fresh.MCP_CONFIG_PATH)
    assert not servers
    assert len(warnings) == 1 and 'DREAM_MCP_CONFIG' in warnings[0]
    assert 'could not be resolved' in warnings[0] and 'Unset' in warnings[0]
    with pytest.raises(ValueError, match='DREAM_MCP_CONFIG'):
        publish(fresh.MCP_CONFIG_PATH, lambda document: pytest.fail('must not transform'))
    with pytest.raises(ValueError, match='DREAM_MCP_CONFIG'):
        add_server('fixture', 'fixture-command')
    shown = paths()
    for key, variable in [('extensions', 'DREAM_EXTENSION_SETTINGS'),
                          ('model_presets', 'DREAM_MODEL_PRESETS'), ('mcp', 'DREAM_MCP_CONFIG')]:
        assert variable in shown[key] and 'could not be resolved' in shown[key]
    if literal_exists:
        assert literal.read_bytes() == before
        assert sorted(item.name for item in literal.parent.iterdir()) == ['settings.json']
    else:
        assert not literal.parent.exists()


def test_known_named_home_expands_consistently(monkeypatch):
    import os
    import pwd
    user = pwd.getpwuid(os.getuid())
    for name in ('DREAM_MCP_CONFIG', 'DREAM_MODEL_PRESETS', 'DREAM_EXTENSION_SETTINGS'):
        monkeypatch.setenv(name, f'~{user.pw_name}/settings-fixture.json')
    expected = Path(user.pw_dir) / 'settings-fixture.json'
    assert extensions.settings_path() == Presets().path == _fresh_config().MCP_CONFIG_PATH == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['add', 'edit', 'delete'])
async def test_unknown_mcp_home_rejected_before_discovery_or_secret_changes(monkeypatch, operation):
    from dream.bots import apps
    from dream.core import app_credentials, app_oauth_runtime
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', Path('~no-such-dream-user-93837/mcp.json'))
    touched = []
    def forbidden(*args, **kwargs):
        touched.append('called')
        raise AssertionError('invalid path must be rejected before discovery or secret storage')
    monkeypatch.setattr(apps, '_configured', forbidden)
    monkeypatch.setattr(apps, '_snapshot', forbidden)
    monkeypatch.setattr(app_credentials, 'default_store', forbidden)
    monkeypatch.setattr(app_oauth_runtime, 'default_grant_store', forbidden)
    credential = {'kind': 'bearer', 'value': 'synthetic-fixture'}
    with pytest.raises(ValueError, match='DREAM_MCP_CONFIG.*could not be resolved'):
        if operation == 'add':
            await apps.add_connection(apps.connection_spec('fixture', 'http', 'https://fixture.invalid'), credential=credential)
        elif operation == 'edit':
            await apps.edit_connection('fixture', 'revision', {}, credential=credential)
        else:
            await apps.delete_connection('fixture', 'revision')
    assert touched == []


@pytest.mark.parametrize('prefix', ['~', '~fixture-user'])
def test_explicit_home_preset_path_used_for_read_lock_and_write(tmp_path, monkeypatch, prefix):
    import pwd
    from types import SimpleNamespace
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    real_lookup = pwd.getpwnam
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: SimpleNamespace(pw_dir=str(tmp_path / 'home'))
                        if name == 'fixture-user' else real_lookup(name))
    monkeypatch.chdir(tmp_path)
    preset = Presets(prefix + '/presets.json')
    model = tmp_path / 'fixture.gguf'
    model.write_bytes(b'fixture')
    selection = {'gpus': None, 'ctx': 1024, 'options': {}}
    revision = preset.save(model, selection, expected=None)
    target = tmp_path / 'home/presets.json'
    assert preset.path == target
    assert target.is_file() and target.with_suffix('.lock').is_file()
    assert Presets(prefix + '/presets.json').load(model)['revision'] == revision
    preset.clear(model, expected=revision)
    assert preset.load(model) is None
    assert not (tmp_path / prefix).exists()
