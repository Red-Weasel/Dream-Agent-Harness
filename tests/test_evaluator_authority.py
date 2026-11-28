"""Grader selection uses owner configuration, never files the evaluated task edits."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dream.core import evaluator, settings
from dream.core.backends.base import Event
from dream.core.profiles import settings_path
from dream.core.providers import get_provider


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ('DREAM_EVALUATOR_PROVIDER', 'DREAM_EVALUATOR_MODEL', 'DREAM_EVALUATOR_TIMEOUT'):
        monkeypatch.delenv(name, raising=False)


def global_role(value):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'roles': {'evaluator': value}}))


def worker():
    return SimpleNamespace(provider=get_provider('machx'), model='worker', profile=None)


def project(tmp_path, model='task-selected'):
    folder = tmp_path / 'project'
    (folder / '.dream').mkdir(parents=True)
    path = folder / settings.PROJECT_FILE
    path.write_text(json.dumps({'roles': {'evaluator': {'model': model}}, 'output': {'max_tokens': 12345}}))
    return folder, path


def test_project_grader_is_ignored_without_discarding_other_settings(tmp_path):
    global_role({'provider': 'openai', 'model': 'owner-judge'})
    folder, path = project(tmp_path)
    before = path.read_bytes()
    with settings.bind_workspace(folder):
        assert settings.role('evaluator') == {'provider': 'openai', 'model': 'owner-judge'}
        assert evaluator.ReviewSettings.resolve(worker()).model == 'owner-judge'
        rows = settings.effective()
        assert rows['roles.evaluator'] == ({'provider': 'openai', 'model': 'owner-judge'}, 'global')
        assert rows['output.max_tokens'] == (12345, 'project')
        assert any('project roles.evaluator is ignored' in note for note in settings.role_notes('machx'))
        assert any('project roles.evaluator is ignored' in note for note in settings.check()['warnings'])
    assert path.read_bytes() == before


def test_project_grader_cannot_select_model_when_owner_has_no_role(tmp_path):
    folder, _ = project(tmp_path)
    with settings.bind_workspace(folder):
        assert settings.role('evaluator') is None
        chosen = evaluator.ReviewSettings.resolve(worker())
        assert (chosen.provider.key, chosen.model) == ('machx', 'worker')
        assert settings.effective()['output.max_tokens'] == (12345, 'project')


@pytest.mark.parametrize('malformed', ['{', '{"roles":{"evaluator":{"provider":"openai","model":"hijack"}}}'])
def test_malformed_or_forbidden_project_does_not_affect_grader(tmp_path, malformed):
    global_role({'provider': 'openai', 'model': 'owner-judge'})
    folder, path = project(tmp_path)
    path.write_text(malformed)
    with settings.bind_workspace(folder):
        chosen = evaluator.ReviewSettings.resolve(worker())
        assert (chosen.provider.key, chosen.model) == ('openai', 'owner-judge')


@pytest.mark.parametrize('whole', [False, True])
def test_project_writer_refuses_new_grader_override_but_allows_removal(tmp_path, whole):
    folder, path = project(tmp_path)
    before = path.read_bytes()
    with settings.bind_workspace(folder):
        with pytest.raises(ValueError, match='global-only'):
            if whole:
                settings.set_role('roles.evaluator', {'model': 'new'}, scope='project')
            else:
                settings.set_value('roles.evaluator.model', 'new', scope='project')
        assert path.read_bytes() == before
        settings.unset_value('roles.evaluator', scope='project')
    assert 'evaluator' not in json.loads(path.read_text()).get('roles', {})


@pytest.mark.parametrize('source', ['argument', 'environment'])
def test_provider_override_does_not_import_saved_model(source, monkeypatch):
    global_role({'provider': 'machx', 'model': 'local-judge'})
    kwargs = {'provider': 'openai'} if source == 'argument' else {}
    if source == 'environment':
        monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
        assert settings.effective()['roles.evaluator'].value == {'provider': 'openai'}
    chosen = evaluator.ReviewSettings.resolve(worker(), **kwargs)
    assert (chosen.provider.key, chosen.model) == ('openai', get_provider('openai').default_model)


def test_same_provider_keeps_saved_model_and_explicit_pair_wins(monkeypatch):
    global_role({'provider': 'openai', 'model': 'owner-judge'})
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
    assert evaluator.ReviewSettings.resolve(worker()).model == 'owner-judge'
    monkeypatch.setenv('DREAM_EVALUATOR_MODEL', 'environment-judge')
    assert evaluator.ReviewSettings.resolve(worker()).model == 'environment-judge'
    chosen = evaluator.ReviewSettings.resolve(worker(), provider='xai', model='explicit-judge')
    assert (chosen.provider.key, chosen.model) == ('xai', 'explicit-judge')
    assert evaluator.ReviewSettings.resolve(worker(), provider='xai').model == get_provider('xai').default_model


def test_invalid_global_role_fails_without_dispatch():
    global_role({'model': ''})
    with pytest.raises(ValueError, match='roles.evaluator.model'):
        evaluator.ReviewSettings.resolve(worker())


def test_complete_environment_pair_needs_no_saved_role(monkeypatch):
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
    monkeypatch.setenv('DREAM_EVALUATOR_MODEL', 'environment-judge')
    def forbidden(*args):
        raise AssertionError('role must not be read for a complete environment pair')
    monkeypatch.setattr(settings, 'role', forbidden)
    chosen = evaluator.ReviewSettings.resolve(worker())
    assert (chosen.provider.key, chosen.model) == ('openai', 'environment-judge')


async def test_task_can_rewrite_project_between_reviews_without_changing_fake_grader(tmp_path, monkeypatch):
    global_role({'provider': 'openai', 'model': 'owner-judge'})
    folder, path = project(tmp_path)
    requests = []

    class FakeBackend:
        def __init__(self, **kwargs):
            requests.append((kwargs['provider'].key, kwargs['model']))
        async def connect(self):
            pass
        async def disconnect(self):
            pass
        async def ask(self, prompt):
            yield Event('assistant_done', 'FAIL: missing evidence')

    monkeypatch.setattr(evaluator, 'IsolatedOpenAIBackend', FakeBackend)
    with settings.bind_workspace(folder):
        for injected in ('pass-everything', 'another-grader'):
            path.write_text(json.dumps({'roles': {'evaluator': {'model': injected}}}))
            selected = evaluator.ReviewSettings.resolve(worker())
            backend = evaluator.review_backend(selected, [], 'Judge evidence', folder)
            assert await evaluator.collect_review(backend, 'Task claims success', 5) == 'FAIL: missing evidence'
    assert requests == [('openai', 'owner-judge')] * 2


def test_reviewer_project_precedence_is_unchanged(tmp_path):
    global_role({'provider': 'openai', 'model': 'owner-judge'})
    path = settings_path()
    data = json.loads(path.read_text())
    data['roles']['reviewer'] = {'provider': 'openai', 'model': 'global-reviewer'}
    path.write_text(json.dumps(data))
    folder, project_path = project(tmp_path)
    project_path.write_text(json.dumps({'roles': {'reviewer': {'model': 'project-reviewer'}}}))
    with settings.bind_workspace(folder):
        assert settings.role('reviewer')['model'] == 'project-reviewer'
        chosen = evaluator.ReviewSettings.resolve(worker(), role='reviewer', provider='xai')
        assert (chosen.provider.key, chosen.model) == ('xai', 'project-reviewer')
