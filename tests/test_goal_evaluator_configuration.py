"""Goal grading resolves only settings it uses and advertises adapter limits."""
from types import SimpleNamespace

import pytest

from dream.core import settings
from dream.core.evaluator import ReviewSettings
from dream.core.profiles import settings_path
from dream.core.providers import get_provider
from dream.core.session_goal import goal_evaluator_settings
from dream.gui import settings_panel


@pytest.mark.parametrize('bad', ['{', '{"profile":"invalid-profile"}'])
def test_complete_goal_override_ignores_unneeded_broken_profile_file(monkeypatch, bad):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(bad)
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
    monkeypatch.setenv('DREAM_EVALUATOR_MODEL', 'fixture-judge')
    engine = SimpleNamespace(provider=get_provider('machx'), model='worker', profile=None)
    selected = goal_evaluator_settings(engine)
    assert (selected.provider.key, selected.model) == ('openai', 'fixture-judge')
    assert selected.profile is None
    assert path.read_text() == bad
    # Reviews actually consume profiles and still report their invalid file.
    with pytest.raises(ValueError):
        ReviewSettings.resolve(engine)


@pytest.mark.parametrize('provider', ['codex', 'grok', 'gemini'])
def test_native_goal_adapter_limitation_is_visible_in_check_and_settings(monkeypatch, provider):
    monkeypatch.delenv('DREAM_EVALUATOR_PROVIDER', raising=False)
    monkeypatch.delenv('DREAM_EVALUATOR_MODEL', raising=False)
    settings.set_role('roles.evaluator', {'provider': provider, 'model': 'fixture-judge'})
    reports = [settings.check(provider='machx'),
               settings_panel.view(provider='machx', model='worker', include_engine_layout=False)]
    for report in reports:
        assert any('/goal' in note and 'tool-free' in note and 'shared sign-in' in note
                   for note in report['warnings'])
    engine = SimpleNamespace(provider=get_provider('machx'), model='worker', profile=None)
    with pytest.raises(ValueError, match='tool-free|configured HTTP'):
        goal_evaluator_settings(engine)


@pytest.mark.parametrize('worker', ['machx', 'codex', 'anthropic'])
def test_copilot_goal_uses_its_http_adapter_independent_of_worker(monkeypatch, worker):
    monkeypatch.delenv('DREAM_EVALUATOR_PROVIDER', raising=False)
    monkeypatch.delenv('DREAM_EVALUATOR_MODEL', raising=False)
    settings.set_role('roles.evaluator', {'provider': 'copilot', 'model': 'fixture-judge'})
    engine = SimpleNamespace(provider=get_provider(worker), model='worker', profile=None,
                             shared_signin=False)
    selected = goal_evaluator_settings(engine)
    assert (selected.provider.key, selected.model, selected.shared_signin) == ('copilot', 'fixture-judge', True)
    assert engine.shared_signin is False
    # Ordinary work review resolution keeps its independent existing contract.
    assert ReviewSettings.resolve(engine).shared_signin is False
    for report in (settings.check(provider=worker),
                   settings_panel.view(provider=worker, model='worker', include_engine_layout=False)):
        assert not any('/goal' in note and 'tool-free' in note for note in report['warnings'])


def test_incomplete_goal_override_still_requires_valid_saved_settings(monkeypatch):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{')
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
    monkeypatch.delenv('DREAM_EVALUATOR_MODEL', raising=False)
    engine = SimpleNamespace(provider=get_provider('machx'), model='worker', profile=None)
    with pytest.raises(ValueError, match='Cannot read runtime settings'):
        goal_evaluator_settings(engine)


def test_http_environment_override_does_not_warn_for_saved_cli_role(monkeypatch):
    settings.set_role('roles.evaluator', {'provider': 'codex', 'model': 'saved-cli'})
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
    monkeypatch.setenv('DREAM_EVALUATOR_MODEL', 'http-judge')
    reports = [settings.check(provider='machx'),
               settings_panel.view(provider='machx', model='worker', include_engine_layout=False)]
    assert all(not any('tool-free' in note for note in report['warnings']) for report in reports)
