"""Malformed third-party metadata must not disable healthy skill discovery."""
from dataclasses import replace
import json

import pytest

from dream.skills import loader


def write_skill(root, folder, metadata):
    path = root / folder / 'SKILL.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('---\n' + metadata + '\n---\nProcedure\n', encoding='utf-8')
    return path


@pytest.fixture
def healthy(tmp_path):
    write_skill(tmp_path, 'healthy', 'name: healthy\ndescription: Healthy example')
    return tmp_path


BAD_YAML = [
    'name: 2026-02-31', 'name: !!timestamp nope', 'name: !!int ""',
    'name: !!float ""', 'name: !!bool nope', 'name: ' + '9' * 5000,
    'name: !!timestamp {=: nope}', 'name: ' + '59:' * 175 + '59.0',
    'name: ' + '[' * 1500 + '0' + ']' * 1500,
    'name: &a !!str {=: *a}',
]


@pytest.mark.parametrize('metadata', BAD_YAML)
def test_bad_yaml_is_isolated_and_fallback_cannot_be_auto_invoked(healthy, metadata):
    write_skill(healthy, 'broken', metadata)
    skills, warnings = loader.discover([healthy])
    assert [s.name for s in skills] == ['broken', 'healthy']
    assert skills[0].disable_model_invocation is True
    assert any('does not parse' in w for w in warnings)
    assert loader.find(skills, 'healthy')[0].name == 'healthy'


@pytest.mark.parametrize('value', ['yes', '=', '<<', 'yes\\n', '.inf\\n', '12', '*'])
def test_bang_tag_explicitly_means_string(value):
    assert loader._frontmatter('---\nname: ! "' + value + '"\n---\n')['name'] == value.replace('\\n', '\n')


def test_bom_and_literal_fences_use_same_exact_line_rule(healthy):
    path = write_skill(healthy, 'bom', 'name: declared\ndescription: |\n  first\n  ---\n  ----\n  --- suffix\n  last')
    path.write_text('\ufeff' + path.read_text(), encoding='utf-8')
    skills, warnings = loader.discover([healthy])
    assert skills[0].name == 'declared'
    assert skills[0].description == 'first\n---\n----\n--- suffix\nlast'
    assert not warnings


@pytest.mark.parametrize('fence', ['----', '--- suffix', ' ---', '\t---'])
def test_only_exact_fence_terminates_header(healthy, fence):
    path = write_skill(healthy, 'fence', 'name: fence\ndescription: fine\n' + fence)
    assert loader._read_header(path).endswith(fence + '\n---\n')


@pytest.mark.parametrize('name', ['x' * 241, 'ß' * 121, 'tab\there', 'control\x01here'])
def test_invalid_extension_names_skipped_at_discovery(healthy, name):
    write_skill(healthy, 'broken', 'name: ' + json.dumps(name) + '\ndescription: invalid name')
    skills, warnings = loader.discover([healthy])
    assert [s.name for s in skills] == ['healthy']
    assert any('invalid extension name' in w for w in warnings)
    legacy = replace(skills[0], name=name)
    assert loader.enabled(legacy) is False
    assert loader.index_lines([legacy, *skills]) == ['healthy — Healthy example']
    assert isinstance(loader.load_body(legacy), loader.SkillReadFailure)
    assert isinstance(loader.bundled_file(legacy, 'x'), loader.SkillReadFailure)


@pytest.mark.parametrize('value', ['null', '0', '"false"', '[]', '{}'])
def test_nonboolean_invocation_flag_refuses_entry(healthy, value):
    write_skill(healthy, 'broken', 'name: broken\ndisable-model-invocation: ' + value)
    skills, warnings = loader.discover([healthy])
    assert [s.name for s in skills] == ['healthy']
    assert any('disable-model-invocation must be boolean' in w for w in warnings)


@pytest.mark.parametrize(('value', 'disabled'), [('true', True), ('false', False), ('no', False)])
def test_boolean_invocation_flags_remain_supported(healthy, value, disabled):
    write_skill(healthy, 'flag', 'name: flag\ndescription: flag\ndisable-model-invocation: ' + value)
    skills, _ = loader.discover([healthy])
    assert skills[0].disable_model_invocation is disabled


def test_unknown_user_root_does_not_block_healthy(healthy):
    skills, warnings = loader.discover(['~dream-test-user-not-present-1278761', healthy])
    assert [s.name for s in skills] == ['healthy']
    assert warnings


def test_shadowed_symlink_reported_once(healthy, tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second'
    write_skill(first, 'same', 'name: same\ndescription: First')
    write_skill(second, 'same', 'name: same\ndescription: Second')
    (second / 'loop').symlink_to(second, target_is_directory=True)
    skills, warnings = loader.discover([first, second])
    assert [s.name for s in skills] == ['same']
    assert len([w for w in warnings if 'shadowed' in w]) == 1


@pytest.mark.parametrize('name', ['x' * 241, 'bad\tplugin'])
def test_bad_copy_marker_isolated(healthy, monkeypatch, name):
    from dream import config
    private = healthy / 'private'
    monkeypatch.setattr(config, 'DATA_DIR', private)
    path = write_skill(private / 'skills', 'copied', 'name: copied\ndescription: copied')
    (path.parent / loader.COPY_MARKER).write_text(json.dumps({'plugin': name}))
    skills, warnings = loader.discover([private / 'skills', healthy / 'healthy'])
    assert [s.name for s in skills] == ['healthy']
    assert any('invalid extension name' in w for w in warnings)


def test_recursive_optional_manifest_retains_skill_with_warning(healthy):
    path = write_skill(healthy, 'package', 'name: package\ndescription: package')
    (path.parent / 'manifest.json').write_text('[' * 15000 + '0' + ']' * 15000)
    skills, warnings = loader.discover([healthy])
    assert [s.name for s in skills] == ['healthy', 'package']
    assert any('invalid manifest.json' in w for w in warnings)


@pytest.mark.parametrize('field', ['name', 'description'])
@pytest.mark.parametrize('value', ['[]', '{}', '0', 'true', '&a {child: *a}'])
def test_nontext_fields_do_not_coerce_into_skill_identity(healthy, field, value):
    write_skill(healthy, 'broken', field + ': ' + value)
    skills, warnings = loader.discover([healthy])
    assert [s.name for s in skills] == ['healthy']
    assert any('must be text' in w for w in warnings)


def test_recursive_copy_marker_skips_only_copy(healthy, monkeypatch):
    from dream import config
    private = healthy / 'private'
    monkeypatch.setattr(config, 'DATA_DIR', private)
    path = write_skill(private / 'skills', 'copy', 'name: copy\ndescription: copy')
    (path.parent / loader.COPY_MARKER).write_text('[' * 15000 + '0' + ']' * 15000)
    skills, warnings = loader.discover([private / 'skills', healthy / 'healthy'])
    assert [s.name for s in skills] == ['healthy']
    assert any('RecursionError' in w for w in warnings)


def test_unsearchable_manifest_check_preserves_other_roots(healthy, monkeypatch):
    from pathlib import Path
    bad = write_skill(healthy, 'inaccessible', 'name: inaccessible')
    real = Path.is_file
    def check(path):
        if path == bad:
            raise PermissionError('fixture denies manifest stat')
        return real(path)
    monkeypatch.setattr(Path, 'is_file', check)
    skills, _ = loader.discover([healthy])
    assert [s.name for s in skills] == ['healthy']


@pytest.mark.parametrize('name', ['x' * 241, 'tab\there'])
async def test_inventory_consumers_keep_healthy_skill_and_commands(healthy, monkeypatch, name):
    from types import SimpleNamespace
    from dream import config, extensions, plugins, presets
    from dream.gui import server
    from dream.skills import editor
    from dream.skills.activation import SkillSelection
    from dream.tools import installed_skill_tools as installed
    write_skill(healthy, 'invalid', 'name: ' + json.dumps(name) + '\ndescription: invalid')
    monkeypatch.setattr(config, 'skill_dirs', lambda: [healthy])
    monkeypatch.setattr(config, 'PLUGINS_DIR', healthy / 'no-plugins')
    monkeypatch.setattr(config, 'CUSTOM_TOOLS_DIR', healthy / 'no-tools')
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', healthy / 'no-mcp.json')
    monkeypatch.setattr(installed, '_CACHE', None)
    monkeypatch.setattr(installed, '_WARNINGS', [])
    monkeypatch.setattr(installed, '_NOTES', [])
    monkeypatch.setattr(extensions, '_RUNTIME', {})
    monkeypatch.setattr(extensions, '_USAGE_WARNINGS', [])
    monkeypatch.setattr(presets, '_read_user', lambda: ({'active': presets.DEFAULT}, 'fixture'))
    plugins.load()
    inventory = installed.inventory(refresh=True)
    assert [s.name for s in inventory] == ['healthy']
    assert [s.name for s in SkillSelection.from_saved(inventory).eligible(inventory)] == ['healthy']
    rows = extensions.catalog(refresh=True)
    assert [r['id'] for r in rows['extensions'] if r['kind'] == 'skill'] == ['skill:healthy']
    assert rows['warnings']
    assert [r['name'] for r in editor.listing()['skills']] == ['healthy']
    # Exercise the actual route without starting a server or worker thread.
    async def in_current_thread(fn):
        return fn()
    monkeypatch.setattr(server, 'run_in_threadpool', in_current_thread)
    response = await server.StudioServer._commands(SimpleNamespace(_authorized=lambda _: True), None)
    commands = json.loads(response.body)['commands']
    assert 'Factory' in [c['name'] for c in commands]
    assert [c['name'] for c in commands if c['kind'] == 'skill'] == ['healthy']
    assert response.status_code == 200
    denied = await server.StudioServer._commands(SimpleNamespace(_authorized=lambda _: False), None)
    assert denied.status_code == 401


@pytest.mark.parametrize('inventory_kind', ['session', 'bot', 'captured-bot'])
@pytest.mark.parametrize('metadata', ['name: blocked\ndescription: blocked\ndisable-model-invocation: true', 'name: !!bool invalid'])
async def test_model_paths_refuse_manual_skills_but_owner_can_read(healthy, monkeypatch, inventory_kind, metadata):
    from types import SimpleNamespace
    from dream import config, plugins
    from dream.core.invocations import expand_invocation
    from dream.skills import editor
    from dream.skills.activation import SkillSelection
    from dream.tools import installed_skill_tools as installed
    from dream.tools.context import ToolContext, bind_context
    path = write_skill(healthy, 'blocked', metadata)
    (path.parent / 'note.txt').write_text('BLOCKED REFERENCE')
    monkeypatch.setattr(config, 'skill_dirs', lambda: [healthy])
    monkeypatch.setattr(plugins, 'loaded', lambda: [])
    monkeypatch.setattr(installed, '_CACHE', None)
    monkeypatch.setattr(installed, '_WARNINGS', [])
    monkeypatch.setattr(installed, '_NOTES', [])
    skills = installed.inventory(refresh=True)
    assert next(s for s in skills if s.name == 'blocked').disable_model_invocation
    context = ToolContext(None, None, None, 'fixture-session', workspace=healthy,
                          skill_selection=SkillSelection(['blocked', 'healthy']))
    if inventory_kind != 'session':
        context.bot = SimpleNamespace(captured_skills=skills if inventory_kind == 'captured-bot' else None)
        context.bot_skills = skills
    async def in_current_thread(fn, *args):
        return fn(*args)
    monkeypatch.setattr(installed, 'in_thread', in_current_thread)
    with bind_context(context):
        assert {s.name for s in installed.installed()} == {'blocked', 'healthy'}
        assert all('blocked' not in line for line in installed.index_lines())
        assert all('blocked' not in line for line in installed.description_index()[0])
        found = await installed.skill_find.handler({'query': ''})
        assert 'blocked' not in found['content'][0]['text']
        assert 'healthy' in found['content'][0]['text']
        for tool, args in [(installed.skill_open, {'name': 'blocked'}),
                           (installed.skill_file, {'name': 'blocked', 'path': 'note.txt'})]:
            result = await tool.handler(args)
            assert result.get('is_error') is True
            assert 'Procedure' not in result['content'][0]['text']
            assert 'BLOCKED REFERENCE' not in result['content'][0]['text']
        assert not (await installed.skill_open.handler({'name': 'healthy'})).get('is_error')
        assert 'Procedure' in expand_invocation('/skill blocked Owner explicitly requests this')
        assert 'Procedure' in editor.read('blocked')['content']
        from dream.skills.selection import select_for_task
        from dream.tools import plugin_tools
        for supplied_inventory in (None, skills):
            assert select_for_task('Use $blocked for this work', skills=supplied_inventory,
                                   discovery_mode='default').names == ()
            assert select_for_task('Use $healthy for this work', skills=supplied_inventory,
                                   discovery_mode='default').names == ('healthy',)
        searched = await plugin_tools.search_skills.handler({'query': 'blocked'})
        assert '• blocked' not in searched['content'][0]['text']
        suggested = await plugin_tools.suggest_skills.handler({'ids': ['blocked']})
        assert suggested.get('is_error') is True
        refreshed = await installed.skill_refresh.handler({})
        assert 'Re-scanned: 1 installed skills.' in refreshed['content'][0]['text']
        assert installed._by_name('blocked') is None


@pytest.mark.parametrize('tool_name', ['skill_open', 'skill_file'])
async def test_model_read_rechecks_flag_after_lookup(healthy, monkeypatch, tool_name):
    from dream.tools import installed_skill_tools as installed
    path = write_skill(healthy, 'blocked', 'name: blocked\ndescription: blocked\ndisable-model-invocation: true')
    (path.parent / 'note.txt').write_text('BLOCKED REFERENCE')
    skill = next(s for s in loader.discover([healthy])[0] if s.name == 'blocked')
    # A stale lookup or captured inventory must not bypass the final read gate.
    monkeypatch.setattr(installed, '_by_name', lambda _: skill)
    async def in_current_thread(fn, *args):
        return fn(*args)
    monkeypatch.setattr(installed, 'in_thread', in_current_thread)
    result = await getattr(installed, tool_name).handler({'name': 'blocked', 'path': 'note.txt'})
    assert result.get('is_error') is True
    assert 'Procedure' not in result['content'][0]['text']
    assert 'BLOCKED REFERENCE' not in result['content'][0]['text']
