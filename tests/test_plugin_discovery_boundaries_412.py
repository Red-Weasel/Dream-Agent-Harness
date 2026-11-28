"""Plugin inventory stays usable and retains activation/provenance boundaries."""
from pathlib import Path

import pytest

from dream import plugins
from dream.skills import loader


def package(root, folder, manifest):
    path = root / folder
    path.mkdir(parents=True)
    (path / 'plugin.yaml').write_text(manifest, encoding='utf-8')
    return path


def skill(root, name):
    path = root / name / 'SKILL.md'
    path.parent.mkdir(parents=True)
    path.write_text(f'---\nname: {name}\ndescription: Example\n---\nInstructions\n')
    return path


@pytest.fixture(autouse=True)
def clean_plugins(monkeypatch):
    monkeypatch.setattr(plugins, '_LOADED', [])
    monkeypatch.setattr(plugins, '_WARNINGS', [])
    monkeypatch.setattr(plugins, '_EXTRA_WARNINGS', [])


def test_unsearchable_plugin_does_not_cost_other_plugins(tmp_path, monkeypatch):
    good = package(tmp_path / "catalog", 'good', 'name: good\n')
    bad = package(tmp_path / "catalog", 'bad', 'name: bad\n')
    original = Path.is_file
    def guarded(path):
        if path.parent == bad:
            raise PermissionError('synthetic unsearchable directory')
        return original(path)
    monkeypatch.setattr(Path, 'is_file', guarded)
    found, warnings = plugins.discover(tmp_path / "catalog")
    assert [p.path for p in found] == [good]
    assert any('bad' in w and 'PermissionError' in w for w in warnings)


def test_manifest_uses_top_level_values_comments_and_bom(tmp_path):
    package(tmp_path / "catalog", 'folder', '\ufeffname: nested\nenabled: false # off\ndescription: "has # inline"\nmeta:\n  name: inner\n')
    found, warnings = plugins.discover(tmp_path / "catalog")
    assert not warnings
    assert len(found) == 1
    assert found[0].name == 'nested'
    assert found[0].default_enabled is False
    assert found[0].description == 'has # inline'


def test_disabled_plugin_inventory_does_not_activate_parts(tmp_path):
    p = package(tmp_path / "catalog", 'off', 'name: off\nenabled: off\n')
    skill(p / 'skills', 'sample')
    (p / 'tools').mkdir()
    (p / 'tools' / 'example.py').write_text('raise AssertionError("never import me")\n')
    (p / 'agents').mkdir()
    (p / 'agents' / 'helper.md').write_text('---\nname: sample-helper\n---\nHelp\n')
    (p / 'mcp.json').write_text('{"servers":[{"name":"sample","command":"never-run-me"}]}')
    found, warnings = plugins.load(tmp_path / "catalog")
    assert not warnings
    assert found[0].parts == ['skills:1', 'tools:1', 'agents:1', 'mcp:1']
    assert not plugins.skill_dirs() and not plugins.tool_dirs()
    assert not plugins.agent_specs() and not plugins.mcp_servers()


def test_skill_count_matches_loader_traversal(tmp_path):
    p = package(tmp_path / "catalog", 'kit', 'name: kit\n')
    root = p / 'skills'
    real = skill(root, 'real')
    (root / 'alias').symlink_to(real.parent, target_is_directory=True)
    (root / 'broken').mkdir()
    (root / 'broken' / 'SKILL.md').symlink_to(tmp_path / 'missing')
    (root / 'directory' / 'SKILL.md').mkdir(parents=True)
    outside = skill(tmp_path / 'external', 'linked')
    (root / 'linked').symlink_to(outside.parent, target_is_directory=True)
    skill(real.parent, 'nested')
    found, _ = plugins.discover(tmp_path / "catalog")
    kit = next(p for p in found if p.name == 'kit')
    assert kit.skills == 2


def test_duplicate_warning_identifies_actual_owner(tmp_path):
    package(tmp_path / "catalog", 'm1', 'name: shared\n')
    package(tmp_path / "catalog", 'm2', 'name: shared\n')
    found, warnings = plugins.discover(tmp_path / "catalog")
    assert len(found) == 1 and found[0].path.name == 'm1'
    assert any('m2' in w and 'm1' in w and 'shared' in w for w in warnings)


@pytest.mark.parametrize('name', ['ROOT', ' root ', 'Root'])
def test_mcp_name_collision_uses_extension_identity(name):
    from dream.core.engine import merge_mcp_configs
    root = {'name': 'root', 'command': 'owner'}
    merged, warnings = merge_mcp_configs([root], [{'name': name, 'command': 'plugin'}])
    assert merged == [root]
    assert len(warnings) == 1 and 'taken' in warnings[0]


def test_spelling_a_plugin_skill_root_differently_keeps_ownership(tmp_path):
    root = tmp_path / 'plugins'
    p = package(root, 'kit', 'name: kit\nenabled: false\n')
    external = tmp_path / 'external'
    skill(external, 'sample')
    (p / 'skills').symlink_to(external, target_is_directory=True)
    plugins.load(root)
    spelling = root / '..' / 'plugins' / 'kit' / 'skills'
    found, warnings = loader.discover([spelling])
    assert len(found) == 1 and not warnings
    assert found[0].parent_extension == 'plugin:kit'
    assert loader.enabled(found[0]) is False
    assert plugins.skill_owner(external).name == 'kit'


@pytest.mark.parametrize('manifest', ['[', '- item', 'name: [' + '[' * 1500, 'name: &a {foo: *a}\n'])
def test_bad_manifest_is_a_warning_or_ignores_nested_fields(tmp_path, manifest):
    root = tmp_path / 'catalog'
    package(root, 'good', 'name: good\n')
    package(root, 'broken', manifest)
    found, warnings = plugins.discover(root)
    assert any(p.name == 'good' for p in found)
    assert all(p.name in {'good', 'broken'} for p in found)


@pytest.mark.parametrize('manifest', ['', '# empty\n', 'name: off\nversion: 1.20\n',
                                      'name: off\ndescription: |\n  first\n  second\n'])
def test_manifest_preserves_empty_and_scalar_spelling(tmp_path, manifest):
    package(tmp_path / 'catalog', 'off', manifest)
    found, warnings = plugins.discover(tmp_path / 'catalog')
    assert not warnings and found[0].name == 'off'
    if 'version:' in manifest:
        assert found[0].version == '1.20'
    if 'description:' in manifest:
        assert found[0].description == 'first\nsecond'


def test_colliding_plugin_mcp_cannot_reparent_owner_server(tmp_path):
    from dream import extensions
    from dream.core.engine import merge_mcp_configs
    from dream import config
    p = package(tmp_path / 'catalog', 'kit', 'name: kit\n')
    (p / 'mcp.json').write_text('{"servers":[{"name":"ROOT","command":"plugin-command"}]}')
    plugins.load(tmp_path / 'catalog')
    own = {'name': 'root', 'command': 'owner-command'}
    merged, warnings = merge_mcp_configs([own], plugins.mcp_servers())
    filtered = extensions.filter_mcp_configs(merged)
    assert filtered == [own] and warnings
    assert extensions._RUNTIME['mcp:root']['parent'] is None
    assert extensions._RUNTIME['mcp:root']['source'] == str(config.MCP_CONFIG_PATH)


@pytest.mark.parametrize('first_enabled', [True, False])
@pytest.mark.parametrize('alternate_spelling', [False, True])
def test_shared_link_destination_keeps_the_offering_plugin(tmp_path, first_enabled, alternate_spelling):
    root = tmp_path / 'plugins'
    external = tmp_path / 'external'
    skill(external, 'shared')
    expected = {'first': first_enabled, 'second': not first_enabled}
    for name, enabled in expected.items():
        p = package(root, name, f'name: {name}\nenabled: {str(enabled).lower()}\n')
        (p / 'skills').symlink_to(external, target_is_directory=True)
    plugins.load(root)
    for name, enabled in expected.items():
        spelling = root / name / 'skills'
        if alternate_spelling:
            spelling = root / '..' / 'plugins' / name / 'skills'
        found, warnings = loader.discover([spelling])
        assert len(found) == 1 and not warnings
        assert found[0].parent_extension == 'plugin:' + name
        assert loader.enabled(found[0]) is enabled


@pytest.mark.parametrize('first_enabled', [True, False])
def test_plugin_parent_alias_preserves_final_skill_link_identity(tmp_path, first_enabled):
    root = tmp_path / 'plugins'
    external = tmp_path / 'external'
    skill(external, 'shared')
    expected = {'first': first_enabled, 'second': not first_enabled}
    for name, enabled in expected.items():
        p = package(root, name, f'name: {name}\nenabled: {str(enabled).lower()}\n')
        (p / 'skills').symlink_to(external, target_is_directory=True)
    aliases = tmp_path / 'links'
    aliases.mkdir()
    for name in expected:
        (aliases / name).symlink_to(root / name, target_is_directory=True)
    plugins.load(root)
    for name, enabled in expected.items():
        found, warnings = loader.discover([aliases / name / 'skills'])
        assert len(found) == 1 and not warnings
        assert found[0].parent_extension == 'plugin:' + name
        assert loader.enabled(found[0]) is enabled
    # The shared target alone cannot identify which package offered it.
    with pytest.raises(ValueError, match='ambiguous plugin ownership'):
        plugins.skill_owner(external)


def test_ambiguous_shared_root_cannot_escape_disabled_plugins(tmp_path):
    root = tmp_path / 'plugins'
    external = tmp_path / 'external'
    skill(external, 'shared')
    for name in ('first', 'second'):
        p = package(root, name, f'name: {name}\nenabled: false\n')
        (p / 'skills').symlink_to(external, target_is_directory=True)
    plugins.load(root)
    found, warnings = loader.discover([external])
    assert found == []
    assert any('ambiguous plugin ownership' in warning for warning in warnings)


def test_ambiguous_root_does_not_hide_later_explicit_owner(tmp_path):
    root = tmp_path / 'plugins'
    external = tmp_path / 'external'
    skill(external, 'shared')
    for name in ('first', 'second'):
        p = package(root, name, f'name: {name}\n')
        (p / 'skills').symlink_to(external, target_is_directory=True)
    plugins.load(root)
    found, warnings = loader.discover([external, root / 'second' / 'skills'])
    assert len(found) == 1 and found[0].parent_extension == 'plugin:second'
    assert loader.enabled(found[0]) is True
    assert any('ambiguous plugin ownership' in warning for warning in warnings)


def test_offering_plugin_owns_skill_linked_into_another_plugin(tmp_path):
    root = tmp_path / 'plugins'
    first = package(root, 'first', 'name: first\n')
    skill(first / 'skills', 'shared')
    second = package(root, 'second', 'name: second\nenabled: false\n')
    (second / 'skills').symlink_to(first / 'skills', target_is_directory=True)
    plugins.load(root)
    found, warnings = loader.discover([second / 'skills'])
    assert len(found) == 1 and not warnings
    assert found[0].parent_extension == 'plugin:second'
    assert loader.enabled(found[0]) is False


def test_shared_skill_subdirectory_requires_offering_provenance(tmp_path):
    root = tmp_path / 'plugins'
    external = tmp_path / 'external'
    skill(external, 'shared')
    for name in ('first', 'second'):
        p = package(root, name, f'name: {name}\nenabled: false\n')
        (p / 'skills').symlink_to(external, target_is_directory=True)
    plugins.load(root)
    found, warnings = loader.discover([external / 'shared'])
    assert found == []
    assert any('ambiguous plugin ownership' in warning for warning in warnings)
    found, warnings = loader.discover([root / 'second' / 'skills' / 'shared'])
    assert len(found) == 1 and not warnings
    assert found[0].parent_extension == 'plugin:second'
    assert loader.enabled(found[0]) is False
