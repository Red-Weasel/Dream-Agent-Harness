"""DREAM-339: small opt-in workflows, request boundaries and effective packages."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from dream import config
from dream.skills import loader
from dream.skills.selection import select_for_task
from dream.tools.widgets import _QUIZ_SCHEMA, _check, _quiz_ok

NEW = ('go', 'blindspot-pass', 'diff-quiz')
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def curated():
    skills, warnings = loader.discover(config.bundled_skill_dirs())
    assert not warnings, warnings
    return skills


@pytest.mark.parametrize('name', NEW)
def test_small_packages_are_effectively_loaded_and_shipped(curated, name):
    skill = {s.name: s for s in curated}[name]
    assert skill.curated and skill.disable_model_invocation
    assert len(skill.manifest.read_text().splitlines()) <= 35
    manifest = json.loads((skill.root / 'manifest.json').read_text())
    assert manifest['name'] == name and manifest['format'] == 'dream-skill/v1'
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())
    targets = project['tool']['hatch']['build']['targets']
    assert f'skills/{name}' in targets['wheel']['only-include']
    assert f'skills/{name}' in targets['sdist']['only-include']
    guidance = select_for_task(f'${name}', curated)
    assert guidance.names == (name,)
    assert not guidance.warnings and '[Workflow shortened.' not in guidance.text
    assert set(manifest['capabilities']) <= set(guidance.tools)


@pytest.mark.parametrize('prompt, expected', [
    ('interview me', 'grill-me'),
    ('Please interview me about the importer design', 'grill-me'),
    ('Can you interview me on the next release?', 'grill-me'),
    ('Interview me: how should the upload work?', 'grill-me'),
    ('Run a blindspot pass on the current diff', 'blindspot-pass'),
    ('Do a blind spot pass on this plan', 'blindspot-pass'),
    ('quiz me on the diff', 'diff-quiz'),
    ('Please quiz me on this build diff after verification', 'diff-quiz'),
    ('Can you quiz me on the current diff?', 'diff-quiz'),
    ('$go finish checking this change', 'go'),
])
def test_requested_workflow_routes(curated, prompt, expected):
    assert expected in select_for_task(prompt, curated).names


@pytest.mark.parametrize('prompt', [
    'Go ahead with the build.',
    'The build passed. Report the result.',
    'Create an interview me button in the chat interface.',
    'The interviewer will interview me tomorrow.',
    'Interview metadata belongs in a table.',
    'Interview me is the label on the broken button.',
    'Do not interview me; just implement the fix.',
    'If you interview me later, ask about scope.',
    'What does interview me do?',
    'Write documentation for the phrase "interview me".',
    '"interview me"',
    '> interview me\nExplain this quote.',
    '```text\ninterview me\n```\nExplain this example.',
    'The report says run a blindspot pass.',
    'Do not run a blindspot pass.',
    'Add a quiz me on the diff command to the UI.',
    'Do not quiz me on the diff.',
    '"quiz me on the diff" is an example.',
    'Never use $go',
])
def test_mentions_and_build_completion_do_not_run_new_workflows(curated, prompt):
    assert not {'go', 'blindspot-pass', 'diff-quiz', 'grill-me'} & set(select_for_task(prompt, curated).names)


def test_interview_preserves_existing_grill_workflow_and_displaces_brainstorming(curated):
    guidance = select_for_task('Interview me about the plan before we build it', curated)
    assert 'grill-me' in guidance.names and 'brainstorming' not in guidance.names
    assert 'questions_v2' in guidance.tools


def test_diff_quiz_contract_accepts_supported_example_and_rejects_wrong_answer_id():
    example = {'title': 'Current diff', 'initial_mode': 'quiz', 'questions': [{
        'id': 'q1', 'question': 'Which request starts the new interview workflow?',
        'options': [{'id': 'a', 'text': 'interview me'}, {'id': 'b', 'text': 'add an interview button'}],
        'correct_option_id': 'a',
        'explanation': 'dream/skills/selection.py matches an opening owner request, not a UI task mentioning the phrase.',
    }]}
    assert _check(example, _QUIZ_SCHEMA) is None and _quiz_ok(example) is None
    example['questions'][0]['correct_option_id'] = 'missing'
    assert 'must match' in _quiz_ok(example)


@pytest.mark.parametrize('prompt, expected', [
    ('$go', ('go',)),
    ('$blindspot-pass', ('blindspot-pass',)),
    ('$diff-quiz', ('diff-quiz',)),
    ('interview me about the plan before we build it', ('grill-me',)),
    ('quiz me on the diff', ('diff-quiz',)),
    ('Run a blindspot pass on the current diff', ('blindspot-pass',)),
    ('Build a feature and verify it', ()),
    ('Add an interview me button', ()),
    ('Do not interview me', ()),
    ('$coding', ()),
])
def test_explicit_small_workflows_work_in_description_mode(curated, prompt, expected):
    guidance = select_for_task(prompt, curated, discovery_mode='descriptions')
    assert guidance.names == expected
    assert not guidance.warnings


def test_disabled_skill_stays_disabled_in_description_mode(curated, monkeypatch):
    from dream import extensions
    monkeypatch.setattr(extensions, 'is_enabled', lambda *args, **kwargs: False)
    assert not select_for_task('$go', curated, discovery_mode='descriptions').names
