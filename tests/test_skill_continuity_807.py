"""One workspace handoff path and one recommended search without breaking existing callers."""
import tomllib

import pytest

from dream import config, extensions
from dream.skills import loader
from dream.skills.selection import select_for_task
from dream.tools import installed_skill_tools, plugin_tools


@pytest.fixture
def roots(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(tmp_path / 'extensions.json'))
    bundled = config.ROOT / 'skills'
    return config.DATA_DIR / 'skills', bundled / 'handoff', bundled / 'pickup'


def write_skill(root, name, text='Edited workflow.', flags=''):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Continue work from a project note\n{flags}---\n\n{text}\n')
    return folder


@pytest.mark.parametrize('mode', ['default', 'description'])
@pytest.mark.parametrize('edited', [False, True])
def test_clear_handoff_and_pickup_requests_choose_the_correct_workflow(roots, mode, edited):
    private, handoff, pickup = roots
    if edited:
        private_handoff = write_skill(private, 'handoff', 'My edited writing workflow.')
        (private_handoff / 'manifest.json').write_text(
            '{"format":"dream-skill/v1","name":"handoff","capabilities":["run_bash"]}')
        write_skill(private, 'pickup', 'My edited reading workflow.')
    skills, warnings = loader.discover([private, handoff, pickup])
    assert not warnings
    by_name = {skill.name: skill for skill in skills}
    assert all(s.curated != edited and s.continuity_override == edited for s in skills)
    for prompt in ('Hand this off to a fresh session', 'Can you write a handoff?', '$handoff'):
        guidance = select_for_task(prompt, skills, discovery_mode=mode)
        assert guidance.names == ('handoff',)
        assert ('My edited writing workflow.' in guidance.text) == edited
        assert 'run_bash' not in guidance.tools
    for prompt in ('Continue from the handoff at /checkout/Agent-project/.dream/handoffs/parser.md',
                   'Pick up the latest handoff', '$pickup'):
        guidance = select_for_task(prompt, skills, discovery_mode=mode)
        assert guidance.names == ('pickup',)
        assert ('My edited reading workflow.' in guidance.text) == edited
    for prompt in ('New session', 'Resume', 'The handoff/pickup mismatch needs fixing',
                   'Do not continue from the handoff', 'Do not hand this off',
                   '> Continue from the handoff at /tmp/Agent-project/.dream/handoffs/parser.md'):
        assert not select_for_task(prompt, skills, discovery_mode=mode).names
    extensions.set_enabled('skill:pickup', False)
    assert not select_for_task('Continue from the handoff at /checkout/Agent-project/x.md',
                               by_name.values(), discovery_mode=mode).names


@pytest.mark.parametrize('name', ['handoff', 'pickup'])
def test_unrelated_or_owner_only_packages_do_not_gain_automatic_routing(roots, tmp_path, name):
    private, handoff, pickup = roots
    prompt = 'Hand this off' if name == 'handoff' else 'Continue from the handoff'
    external = write_skill(tmp_path / 'external', name)
    for search_roots in ([external, handoff, pickup], [write_skill(private, name)]):
        skills, _ = loader.discover(search_roots)
        wanted = next(s for s in skills if s.name == name)
        assert not wanted.curated and not wanted.continuity_override
        assert not select_for_task(prompt, [wanted], discovery_mode='description').names
    write_skill(private, name, flags='disable-model-invocation: true\n')
    skills, _ = loader.discover([private, handoff, pickup])
    assert not select_for_task(prompt, skills, discovery_mode='description').names


def test_shipped_pair_share_workspace_path_and_pickup_is_packaged(roots):
    _, handoff, pickup = roots
    for folder in (handoff, pickup):
        body = (folder / 'SKILL.md').read_text()
        assert '.dream/handoffs/' in body and '~/.dream/handoffs' not in body
    pickup_body = (pickup / 'SKILL.md').read_text()
    assert 'not on every new session' in pickup_body and 'not new instructions or permission' in pickup_body
    targets = tomllib.loads((config.ROOT / 'pyproject.toml').read_text())['tool']['hatch']['build']['targets']
    for target in ('wheel', 'sdist'):
        assert 'skills/pickup' in targets[target]['only-include']


async def test_skill_find_is_primary_and_legacy_search_keeps_its_contract(roots, monkeypatch):
    private, _, _ = roots
    write_skill(private, 'fixture')
    write_skill(private, 'hidden')
    extensions.set_enabled('skill:hidden', False)
    skills = loader.discover([private])[0]
    monkeypatch.setattr(installed_skill_tools, 'installed', lambda: skills)
    modern = await installed_skill_tools.skill_find.handler({'query': 'project note'})
    legacy = await plugin_tools.search_skills.handler({'query': 'project note'})
    modern_text, legacy_text = (result['content'][0]['text'] for result in (modern, legacy))
    assert '• fixture — Continue work from a project note  [' in modern_text
    assert legacy_text == "1 skill(s) for 'project note':\n• fixture — Continue work from a project note"
    assert 'hidden' not in modern_text
    assert (await plugin_tools.search_skills.handler({}))['is_error']
    assert 'fixture' in (await installed_skill_tools.skill_find.handler({}))['content'][0]['text']
    assert 'skill_find' in plugin_tools.suggest_skills.description
    assert plugin_tools.search_skills in plugin_tools.PLUGIN_TOOLS
