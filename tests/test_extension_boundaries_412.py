import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream import config, extensions, hooks, mcp_client, mcp_limits, mcp_registry, plugins
from dream.tools import installed_skill_tools


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(tmp_path / 'extensions.json'))
    monkeypatch.setattr(extensions, '_RUNTIME', {})
    monkeypatch.setattr(extensions, '_USAGE_WARNINGS', [])
    monkeypatch.setattr(config, 'CUSTOM_TOOLS_DIR', tmp_path / 'tools')
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', tmp_path / 'mcp.json')
    monkeypatch.setattr(plugins, 'loaded', lambda: [])
    monkeypatch.setattr(installed_skill_tools, 'installed', lambda **_: [])


def spec(tmp_path, **updates):
    return dict(name='check', command=[sys.executable, '-c', 'print(1)'], cwd=str(tmp_path),
                events=['before_tool'], mode='gate', timeout_s=1, **updates)


def test_overlong_tool_is_omitted_without_losing_other_tools():
    bad = SimpleNamespace(name='a' * 128 + '__' + 'b' * 128)
    good = SimpleNamespace(name='read_file')
    assert extensions.filter_tools([bad, good]) == [good]
    assert not extensions.tool_enabled(bad)


@pytest.mark.parametrize('bad_timeout', [10 ** 400, -(10 ** 400), float('inf'), float('nan')])
def test_hook_timeout_refused_as_validation_error(tmp_path, bad_timeout):
    raw = spec(tmp_path); raw['timeout_s'] = bad_timeout
    with pytest.raises(ValueError, match='timeout_s'):
        hooks.validate_spec(raw)


def test_hook_loop_cwd_is_validation_error_and_catalog_warning(tmp_path):
    loop = tmp_path / 'loop'; loop.symlink_to(loop)
    raw = spec(tmp_path); raw['cwd'] = str(loop / 'inside')
    with pytest.raises(ValueError, match='cwd'):
        hooks.validate_spec(raw)
    with extensions._transaction() as data:
        data['hooks']['check'] = raw
    assert any('cwd' in w for w in extensions.catalog()['warnings'])


def test_mcp_reencoded_row_near_limit_is_warning(tmp_path):
    # 244 bounded string arguments plus booleans fit the original document;
    # normalization quotes booleans and adds env, crossing the byte bound.
    data = {'servers': [{'name': 'srv', 'command': 'server', 'args': ['x' * 8192] * 244 + [True] * 11 + ['']}]}
    raw = json.dumps(data)
    pad = mcp_limits.MAX_CONFIG_BYTES - len(raw)
    data['servers'][0]['args'][-1] = 'x' * pad
    raw = json.dumps(data)
    assert len(raw) == mcp_limits.MAX_CONFIG_BYTES
    assert not mcp_client.parse_config_document(data)[1]
    path = tmp_path / 'mcp.json'; path.write_text(raw)
    rows, warnings = mcp_client.load_config(path)
    assert rows == [] and warnings


@pytest.mark.parametrize('elsewhere', [False, True])
def test_runtime_overrides_are_visible_for_current_settings(tmp_path, monkeypatch, elsewhere):
    extensions.register_runtime('tool:sample', name='sample', kind='tool')
    if elsewhere:
        monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(tmp_path / 'another.json'))
    extensions.set_enabled('tool:sample', False)
    row = next(r for r in extensions.catalog()['extensions'] if r['id'] == 'tool:sample')
    assert row['override'] is False
    assert row['enabled'] is False
    if elsewhere:
        assert row['provenance'] == 'saved-override'


@pytest.mark.parametrize('kind', ['module', 'mcp'])
def test_directory_read_closes_descriptor_and_names_type(tmp_path, kind):
    path = tmp_path / ('folder.py' if kind == 'module' else 'mcp.json'); path.mkdir()
    opened = set(os.listdir('/proc/self/fd'))
    reader = extensions._module_source if kind == 'module' else mcp_registry.read_document
    for _ in range(3):
        with pytest.raises(ValueError, match='regular file'):
            reader(path)
    assert set(os.listdir('/proc/self/fd')) == opened


async def test_deep_hook_answer_is_failed_receipt_and_denies(tmp_path):
    raw = spec(tmp_path); raw['command'] = [sys.executable, '-c', "print('[' * 20000)"]
    hooks.register_hook(raw)
    extensions.set_enabled('hook:check', True, trusted=True)
    report = await hooks.run_hooks('before_tool')
    assert not report.allowed
    assert report.outcomes[0].status == 'error'
    assert 'invalid JSON' in report.outcomes[0].reason
    assert extensions.usage('hook:check')['counts'] == {'attempted': 1, 'failed': 1}
