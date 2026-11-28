"""Reusable defaults are complete role instructions, never saved-agent mutations."""
import json

import pytest

from dream.core.agent_templates import get_template, list_templates


EXPECTED = {
    'general-purpose', 'researcher', 'software-engineer', 'designer',
    'adversarial-reviewer', 'planner', 'verifier',
}


def test_catalog_is_self_contained_serializable_and_lookup_matches():
    templates = list_templates()
    assert {item['id'] for item in templates} == EXPECTED
    assert len(templates) == len(EXPECTED)
    assert json.loads(json.dumps(templates)) == templates
    for item in templates:
        assert set(item) == {'id', 'name', 'description', 'instructions'}
        assert all(isinstance(value, str) and value.strip() for value in item.values())
        assert get_template(item['id']) == item


def test_editing_a_selected_template_never_changes_defaults_or_another_selection():
    original = list_templates()
    selected = get_template('designer')
    selected['instructions'] = 'Owner custom instructions'
    selected['new_field'] = ['local edit']
    catalog = list_templates()
    catalog[0]['name'] = 'Renamed'
    catalog.pop()
    assert list_templates() == original
    assert get_template('designer') == next(t for t in original if t['id'] == 'designer')


@pytest.mark.parametrize('identifier', [None, False, 1, [], {}, '', ' ', 'Researcher',
                                      '../researcher', 'researcher\n', 'a' * 65,
                                      'not-a-template'])
def test_invalid_or_unknown_selection_fails_clearly_without_defaulting(identifier):
    with pytest.raises(ValueError, match='agent template'):
        get_template(identifier)


@pytest.mark.parametrize('identifier', sorted(EXPECTED))
def test_each_role_inherits_owner_authority_execution_evidence_and_recovery(identifier):
    instructions = get_template(identifier)['instructions']
    for obligation in (
        'Owner customization takes precedence over these template defaults',
        'Use the tools actually available',
        'Keep existing work',
        'Do not replay an action whose outcome is uncertain',
        'Never report an action, test, source, or result as observed',
        'leave a handoff',
    ):
        assert obligation in instructions
    assert '4096' not in instructions and '90 seconds' not in instructions


@pytest.mark.parametrize(('identifier', 'behaviors'), [
    ('general-purpose', ('requested deliverable', 'smallest useful plan', 'do not silently switch')),
    ('researcher', ('primary sources', 'publication date', 'conflicting evidence', 'source links')),
    ('software-engineer', ('file ownership', 'regression', 'public contracts', 'run the relevant checks')),
    ('designer', ('loading, empty, error', 'keyboard', 'editable source', 'rendered result')),
    ('adversarial-reviewer', ('reproduce', 'severity', 'false positives', 'No findings', 'verification limits')),
    # DREAM-780: the two build-pipeline specialists. A planner never builds; a verifier never fixes and ends on a verdict.
    ('planner', ('You plan; you do not build', 'outcomes that can be checked', 'the files it owns',
                 'acceptance checks, written before the work', 'Final verification')),
    ('verifier', ('you do not fix it', 'Verify, do not read', 'Zero findings is a valid result',
                  'VERDICT: PASS', 'VERDICT: FAIL', 'weakened, skipped or deleted')),
])
def test_roles_provide_distinct_actionable_workflows(identifier, behaviors):
    instructions = ' '.join(get_template(identifier)['instructions'].split())
    assert all(behavior in instructions for behavior in behaviors)


def test_templates_do_not_embed_provider_identity_personal_paths_or_runtime_limits():
    text = json.dumps(list_templates()).lower()
    for forbidden in ('claude', 'codex', 'gemini', 'grok', '/home/', 'api_key', 'max_tokens',
                      'timeout_seconds', 'you have no tools', 'always ask permission'):
        assert forbidden not in text
