import errno
import os
from pathlib import Path
import re
import signal

import pytest

from dream import config, presets
from dream.skills import editor, loader, selection
from dream.core.invocations import expand_invocation


def test_legacy_plugin_description_keeps_plugin_visible():
    from dream.plugins import parse_flat_yaml

    meta = parse_flat_yaml('name: legacy\ndescription: old format: still supported # note\n'
                           'enabled: false # disabled\nmeta:\n  name: nested\n')
    assert meta == {'name': 'legacy', 'description': 'old format: still supported',
                    'enabled': 'false'}
    with pytest.raises(ValueError, match='valid YAML'):
        parse_flat_yaml('name: [broken\ndescription: old format: supported\n')


@pytest.fixture
def skill(tmp_path):
    root = tmp_path / 'example'
    root.mkdir()
    (root / 'SKILL.md').write_text('---\nname: example\ndescription: Fixture\n---\nUse it.\n')
    (root / 'notes.txt').write_text('notes')
    return loader.discover([root])[0][0]


@pytest.mark.parametrize('path', ['bad\x00name', 'loop'])
def test_bundle_invalid_paths_are_refusals(skill, path):
    (skill.root / 'loop').symlink_to('loop')
    assert isinstance(loader.bundled_file(skill, path), loader.SkillReadFailure)


def test_bundle_stat_denial_is_a_refusal(skill, monkeypatch):
    monkeypatch.setattr(Path, 'is_file', lambda _: (_ for _ in ()).throw(PermissionError('denied')))
    assert isinstance(loader.bundled_file(skill, 'notes.txt'), loader.SkillReadFailure)


@pytest.mark.parametrize('limit', [0, -1])
def test_bundle_nonpositive_limit_is_empty(skill, limit):
    assert loader.bundled_names(skill, limit) == []


def test_missing_saved_preset_is_named_accurately(monkeypatch, skill):
    monkeypatch.setattr(presets, '_read_user', lambda: ({'active': 'Gone'}, 'sha'))
    monkeypatch.setattr(presets, 'presets', lambda: {})
    names, label, warning = presets.initial_skill_names([skill])
    assert names == []
    assert 'Gone' in warning and 'does not exist or is malformed' in warning
    assert 'could not be read' not in warning


def test_preset_name_and_reserved_name_errors_identify_rule():
    with pytest.raises(ValueError, match='control'):
        presets._new_name('bad\x01name', {})
    with pytest.raises(presets.PresetsError, match='reserved'):
        presets._normal('Default', {k: [] for k in presets.KEYS})


def test_bad_builtin_override_is_not_labeled_edited(monkeypatch):
    monkeypatch.setattr(presets, '_builtins', lambda: {'Fixture': {'skills': ['example']}})
    monkeypatch.setattr(presets, '_read_user', lambda: ({'presets': {'Fixture': {'skills': 2}}}, 'sha'))
    result = presets.overview([])
    row = next(r for r in result['presets'] if r['name'] == 'Fixture')
    assert row['origin'] == 'builtin'
    assert row['warning'] and 'ignored' in row['warning']


def test_explicit_invocation_accepts_unicode_separator(skill, monkeypatch):
    monkeypatch.setattr('dream.tools.installed_skill_tools.installed', lambda: [skill])
    assert expand_invocation('/skill example\u3000do the task').endswith('do the task')


@pytest.mark.parametrize('text', ['/skill "example do the task', '/skill example\\'])
def test_unfinished_invocation_has_actionable_error(text):
    with pytest.raises(ValueError, match='quote or escape'):
        expand_invocation(text)


@pytest.mark.parametrize('prefix', ['', 'hey ', 'please ', 'ok ', 'can you ',
                                    'okay, then can you please ', 'first ',
                                    'read a file, then can you please '])
def test_understand_opening_does_not_rescan_leading_whitespace(prefix):
    def expired(*_):
        raise AssertionError('leading whitespace caused repeated full-string scanning')
    prior = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 2)
    try:
        for name in ('understand', 'understand-dashboard', 'understand-domain'):
            for rule in selection._RULES[name]:
                assert re.search(rule, prefix + ' ' * 24000 + '$codingx', re.I) is None
        for name, request in [('understand', 'map this repo'),
                              ('understand-dashboard', 'open the understand dashboard'),
                              ('understand-domain', 'build a domain graph for this repo')]:
            assert re.search(selection._RULES[name][0], prefix + ' ' * 24000 + request, re.I)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prior)


def test_editor_permission_error_does_not_claim_symlink(monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError(errno.EACCES, 'denied')
    monkeypatch.setattr(os, 'open', denied)
    with pytest.raises(ValueError, match='permission') as error:
        editor._bytes_at(10, 'SKILL.md', 100)
    assert 'symlink' not in str(error.value)


def test_linked_private_skill_is_not_advertised_as_managed(skill, monkeypatch):
    private = config.DATA_DIR / 'skills'
    private.mkdir(parents=True, exist_ok=True)
    (private / 'example').symlink_to(skill.root, target_is_directory=True)
    skills, warnings = loader.discover([private])
    assert skills == []
    assert any('links in the private' in warning for warning in warnings)
    # The same independently configured external root is still supported.
    skills, _ = loader.discover([private, skill.root])
    assert len(skills) == 1 and skills[0].root == skill.root
