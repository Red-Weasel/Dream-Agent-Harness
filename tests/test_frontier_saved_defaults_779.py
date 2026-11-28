"""DREAM-779 (the owner, 2026-11-27): a saved `frontier` section sets limits for every cloud model and for no local
endpoint. His saved output reserve of 60,000 was chosen for the local engine and held every cloud conversation too,
so he typed 1,000,000 / 500,000 on the start screen each time. No provider is contacted and nothing is loaded."""
import json

import pytest

from dream import config
from dream.core import profiles, settings
from dream.core.providers import get_provider
from dream.desktop import launch_limits
from dream.gui import settings_panel

OWNER = {'profile': 'balanced', 'overrides': {'output_tokens': 60000, 'context_limit': 1000000},
         'output': {'max_tokens': 500000}}
FRONTIER = {'context_limit': 1000000, 'output_tokens': 500000}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path / 'runtime-settings.json')
    monkeypatch.setattr(settings, 'settings_path', profiles.settings_path)
    monkeypatch.setattr(settings_panel, 'settings_path', profiles.settings_path, raising=False)
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    for name in (*[item[0] for item in profiles.PROFILE_ENVS.values()], 'DREAM_PROFILE', 'DREAM_VISION',
                 'DREAM_VISION_HELPER'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, 'MAX_OUTPUT_TOKENS', 500000)
    monkeypatch.setattr(config, 'MODEL', None)
    old = settings.workspace()
    yield
    settings.set_workspace(old)


def saved(data):
    profiles.settings_path().write_text(json.dumps({'version': 1, **data}))


def choice(provider='anthropic', model='claude-opus-5-5'):
    return dict(kind='provider', provider=provider, model=model, shared_signin=True)


def test_cloud_models_take_the_frontier_section_and_local_keeps_the_overrides():
    saved({**OWNER, 'frontier': FRONTIER})
    cloud = profiles.resolve_profile(get_provider('anthropic'), model='claude-opus-5-5')
    assert (cloud.window(), cloud.output_tokens) == (1000000, 500000)
    local = profiles.resolve_profile(get_provider('machx'), model='any-local-model')
    assert local.output_tokens == 60000 and local.context_limit == 1000000
    # without the section nothing changes for anyone: the all-model override still holds a cloud model
    saved(OWNER)
    assert profiles.resolve_profile(get_provider('anthropic'), model='claude-opus-5-5').output_tokens == 60000


def test_start_screen_shows_the_frontier_numbers_without_typing(tmp_path):
    saved({**OWNER, 'frontier': FRONTIER})
    data = launch_limits.preview(choice(), tmp_path)
    assert data['fields']['context_limit']['value'] == 1000000
    assert data['fields']['output_tokens']['value'] == 500000
    assert 'frontier' in data['fields']['context_limit']['source']
    # a model whose own window is smaller is never stretched to the saved cap
    smaller = launch_limits.preview(choice('grok', 'grok-4.7'), tmp_path)
    assert smaller['fields']['context_limit']['value'] == smaller['recommended']['context_limit'] <= 1000000
    assert smaller['fields']['output_tokens']['value'] == 500000


def test_exact_model_environment_and_one_conversation_still_win(tmp_path, monkeypatch):
    saved({**OWNER, 'frontier': FRONTIER,
           'models': {'anthropic:claude-opus-5-5': {'context_limit': 700000, 'output_tokens': 90000}}})
    profile = profiles.resolve_profile(get_provider('anthropic'), model='claude-opus-5-5')
    assert (profile.window(), profile.output_tokens) == (700000, 90000)
    other = profiles.resolve_profile(get_provider('anthropic'), model='claude-fable-5-2')
    assert other.output_tokens == 500000
    monkeypatch.setenv('DREAM_MAX_TOKENS', '2048')
    assert profiles.resolve_profile(get_provider('anthropic'), model='claude-fable-5-2').output_tokens == 2048
    monkeypatch.delenv('DREAM_MAX_TOKENS')
    typed = launch_limits.preview(choice(), tmp_path, {'context_limit': 400000, 'output_tokens': 12000})
    assert typed['fields']['context_limit']['value'] == 400000
    assert typed['fields']['output_tokens']['value'] == 12000


@pytest.mark.parametrize('section', [{'output_tokens': '500000'}, {'context_limit': 32}, {'no_such_limit': 1}, []])
def test_a_bad_frontier_section_is_refused_by_name(section):
    saved({'frontier': section})
    with pytest.raises(ValueError, match='frontier'):
        profiles.read_settings()


def test_settings_names_the_frontier_source_for_cloud_only_and_the_rows_stay_editable():
    saved({**OWNER, 'frontier': FRONTIER})
    cloud = settings.effective(provider='anthropic', model='claude-opus-5-5')
    assert cloud['overrides.output_tokens'] == (500000, settings.FRONTIER_SOURCE)
    assert cloud['overrides.context_limit'].source == settings.FRONTIER_SOURCE
    assert cloud['output.ceiling'].value == 500000
    local = settings.effective(provider='machx', model='any-local-model')
    assert local['overrides.output_tokens'] == (60000, 'global')
    report = settings.check(provider='anthropic', model='claude-opus-5-5')
    assert report['ok'] and 'frontier' not in report['unknown_sections']
    # a limit the frontier section decides stays editable (a read-only row is omitted from the Settings view)
    row = settings_panel._row('overrides.output_tokens', 500000, settings.FRONTIER_SOURCE, profiles.read_settings(),
                              'anthropic')
    assert row['edit']['kind'] == 'number' and row['locked'] is None and 'frontier' in row['source_text']
    # the two controls that edit these limits (Runtime form: output; Chat's context control) show, for every cloud
    # provider, the number its next conversation uses -- and the local engine's own for the local provider
    for provider, model in (('anthropic', 'claude-opus-5-5'), ('codex', 'gpt-6.2-sol'), ('grok', 'grok-4.7'),
                            ('antigravity', 'gemini-4-neon-high')):
        view = settings_panel.view(provider=provider, model=model, include_engine_layout=False)
        assert view['profile_default']['overrides']['output_tokens'] == 500000, provider
        assert view['context_default']['configured_limit'] == 1000000, provider
    view = settings_panel.view(provider='machx', model=None, include_engine_layout=False)
    assert view['profile_default']['overrides']['output_tokens'] == 60000
    assert view['context_default']['configured_limit'] == 1000000


def test_the_runtime_form_in_a_cloud_conversation_saves_the_frontier_output_in_one_write():
    saved({**OWNER, 'frontier': FRONTIER})
    form = {'action': 'profile', 'profile': 'balanced', 'overrides': {'output_tokens': 300000},
            'replace': ['output_tokens', 'idle_timeout_s', 'vision']}
    settings_panel.save_profile(form, 'codex')
    assert frontier_and_overrides() == ({'context_limit': 1000000, 'output_tokens': 300000},
                                        {'output_tokens': 60000, 'context_limit': 1000000})
    # the same form from a local conversation, or with no conversation, is the all-model value as before
    settings_panel.save_profile({**form, 'overrides': {'output_tokens': 50000}}, 'machx')
    settings_panel.save_profile({**form, 'overrides': {'output_tokens': 60000}})
    assert frontier_and_overrides() == ({'context_limit': 1000000, 'output_tokens': 300000},
                                        {'output_tokens': 60000, 'context_limit': 1000000})
    with pytest.raises(ValueError):
        settings_panel.save_profile({**form, 'overrides': {'output_tokens': -5}}, 'grok')
    assert frontier_and_overrides()[0]['output_tokens'] == 300000


def frontier_and_overrides():
    data = profiles.read_settings()
    return data.get('frontier', {}), data['overrides']


def test_an_edit_in_a_cloud_conversation_saves_the_frontier_default_and_leaves_local_alone():
    saved({**OWNER, 'frontier': FRONTIER})
    settings_panel.save('overrides.output_tokens', '400,000', provider='grok')
    settings_panel.save('overrides.context_limit', 800000, provider='codex')
    assert frontier_and_overrides() == ({'context_limit': 800000, 'output_tokens': 400000},
                                        {'output_tokens': 60000, 'context_limit': 1000000})
    assert profiles.resolve_profile(get_provider('anthropic'), model='claude-opus-5-5').output_tokens == 400000
    # a limit the frontier section does not hold is saved where it always was
    settings_panel.save('overrides.max_run_tools', '500', provider='anthropic')
    assert frontier_and_overrides()[1]['max_run_tools'] == 500 and 'max_run_tools' not in frontier_and_overrides()[0]
    with pytest.raises(ValueError, match='overrides.context_limit'):
        settings_panel.save('overrides.context_limit', '32', provider='anthropic')
    assert frontier_and_overrides()[0]['context_limit'] == 800000


def test_an_edit_in_a_local_conversation_or_with_no_conversation_saves_overrides():
    saved({**OWNER, 'frontier': FRONTIER})
    settings_panel.save('overrides.output_tokens', '70000', provider='machx')
    assert frontier_and_overrides() == (FRONTIER, {'output_tokens': 70000, 'context_limit': 1000000})
    settings_panel.save('overrides.output_tokens', '60000')
    assert frontier_and_overrides() == (FRONTIER, {'output_tokens': 60000, 'context_limit': 1000000})
    # without a frontier section a cloud conversation's edit is the all-model override, as before
    saved(OWNER)
    settings_panel.save('overrides.output_tokens', '90000', provider='anthropic')
    assert frontier_and_overrides() == ({}, {'output_tokens': 90000, 'context_limit': 1000000})


def test_the_start_screen_reset_button_keeps_the_frontier_output(tmp_path):
    saved({**OWNER, 'frontier': FRONTIER})
    first = launch_limits.preview(choice(), tmp_path)
    assert first['recommended']['output_tokens'] == 500000
    reset = launch_limits.preview(choice(), tmp_path, first['recommended'])
    assert reset['fields']['output_tokens']['value'] == 500000
    assert reset['fields']['context_limit']['value'] == 1000000
