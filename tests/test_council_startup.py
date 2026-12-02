"""Lead launch and retired roster contracts; CPU fixtures without provider/model calls."""
from dataclasses import asdict, replace
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from rich.console import Console

from dream.core import moe
from dream.desktop import startup
from dream.local import machx
from dream.tui import picker


@pytest.fixture
def saved(monkeypatch, tmp_path):
    monkeypatch.setattr(moe, 'CONFIG_PATH', tmp_path / 'council.json')
    cfg = moe.MoeConfig('codex', ['antigravity'], max_concurrency=1,
                        timeout_seconds=147, legal_review=True,
                        advisor_models={'antigravity': 'chosen-advisor'}, orchestrator_effort='high')
    moe.save_config(cfg)
    return cfg


@pytest.mark.asyncio
async def test_boot_passes_explicit_main_without_loading_or_saved_roster(monkeypatch, tmp_path, saved):
    from dream.tui import app
    constructor = Mock(return_value=SimpleNamespace(run=AsyncMock()))
    monkeypatch.setattr(app, 'App', constructor)
    monkeypatch.setattr(machx, 'serve', Mock(side_effect=AssertionError('Unexpected load')))
    before = moe.CONFIG_PATH.read_bytes()
    monkeypatch.setattr(moe, 'load_config', Mock(side_effect=AssertionError('Hidden roster read')))
    await startup.run(dict(workspace=str(tmp_path), effort='high',
                           # as the chooser's row for a subscription sign-in says it (startup.catalog)
                           choice=dict(provider='codex', kind='provider', model='chosen-main',
                                       shared_signin=True)),
                      tmp_path / 'status.json')
    assert 'moe' not in constructor.call_args.kwargs
    assert constructor.call_args.kwargs['model'] == 'chosen-main'
    assert constructor.call_args.kwargs['provider'] == 'codex'
    assert constructor.call_args.kwargs['shared_signin'] is True
    assert constructor.return_value.initial_effort == 'high'
    constructor.return_value.run.assert_awaited_once()
    assert moe.CONFIG_PATH.read_bytes() == before


@pytest.mark.asyncio
async def test_conflicting_council_rejected_before_attach_probe(monkeypatch, tmp_path, saved):
    probe = Mock(side_effect=AssertionError('Council must validate before probes'))
    monkeypatch.setattr(machx, 'served_model_id', probe)
    with pytest.raises(ValueError, match='Dream Agents in Chat'):
        await startup.run(dict(workspace=str(tmp_path), council=asdict(saved),
                               choice=dict(provider='machx', kind='attach', model='loaded')),
                          tmp_path / 'status.json')
    probe.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('model', [25, 'bad\x7fmodel', 'bad\nmodel', 'x' * 257])
async def test_invalid_main_model_is_rejected_before_session(monkeypatch, tmp_path, model):
    from dream.tui import app
    constructor = Mock(return_value=SimpleNamespace(run=AsyncMock()))
    monkeypatch.setattr(app, 'App', constructor)
    with pytest.raises(ValueError, match='[Mm]odel'):
        await startup.run(dict(workspace=str(tmp_path), choice=dict(kind='provider', provider='codex', model=model)),
                          tmp_path / 'status.json')
    constructor.assert_not_called()


def providers():
    return [picker.ProviderRow(key, key.title(), 'fixture', True, '')
            for key in ('codex', 'antigravity', 'anthropic')]


@pytest.mark.parametrize('installed', [False, True])
def test_single_provider_picker_never_offers_retired_roster(monkeypatch, installed):
    monkeypatch.setattr(picker, '_cli_installed', lambda name: installed and name == 'claude')
    rows = picker.detect_providers()
    assert 'moe' not in {row.key for row in rows}
    assert {row.key for row in rows} == {'anthropic', 'codex', 'grok', 'antigravity'}
    assert next(row for row in rows if row.key == 'anthropic').ready is installed
    assert not any(row.ready for row in rows if row.key != 'anthropic')


@pytest.fixture
def onboarding_class(monkeypatch):
    """Import native controller logic with GTK replaced, without opening a display."""
    import importlib.util
    import sys
    from pathlib import Path
    from types import ModuleType
    gi = ModuleType('gi.repository')
    gi.Gtk = SimpleNamespace(Box=object, ComboBoxText=type('ComboBoxText', (), {}))
    gi.GLib = gi.Pango = SimpleNamespace()
    browser = ModuleType('dream.desktop.browser')
    browser.label = lambda *args: None
    monkeypatch.setitem(sys.modules, 'gi', ModuleType('gi'))
    monkeypatch.setitem(sys.modules, 'gi.repository', gi)
    monkeypatch.setitem(sys.modules, 'dream.desktop.browser', browser)
    spec = importlib.util.spec_from_file_location('dream.desktop._onboarding_fixture',
                                                Path(startup.__file__).with_name('onboarding.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Onboarding


@pytest.fixture
def panel(onboarding_class, tmp_path):
    """The chooser's current initialized fields, with GTK controls replaced only."""
    panel = onboarding_class.__new__(onboarding_class)
    panel.owner = SimpleNamespace(running=False, cwd=str(tmp_path), launch_selection=Mock())
    panel.load_only = False
    panel.engines = SimpleNamespace(get_active=lambda: 0)
    panel.choices = [dict(provider='codex', kind='provider', model=None)]
    panel.folder = SimpleNamespace(get_filename=lambda: str(tmp_path))
    panel.main_model = SimpleNamespace(get_text=lambda: ' chosen-main ')
    # the catalog-driven model picker: a listed model is chosen ("__saved__" would be one no longer listed)
    panel.provider_model_select = SimpleNamespace(get_active_id=lambda: 'chosen-main')
    panel.provider_models = [{'id': 'chosen-main', 'efforts': ['low', 'high']}]   # what the catalog reported
    panel.main_effort = SimpleNamespace(get_active_id=lambda: 'high')
    panel.clm_toggle = SimpleNamespace(get_active=lambda: False)
    panel.bots_clm_toggle = SimpleNamespace(get_active=lambda: False)
    panel.clm_manager = SimpleNamespace(get_active_id=lambda: 'self')
    panel.clm_schedule = SimpleNamespace(get_active_id=lambda: 'manual')
    from dream.desktop.launch_limits import preview
    panel.limit_values = {'context_limit': 500000, 'output_tokens': 8192}
    panel.limit_snapshot = preview(dict(panel.choices[0], model='chosen-main'), tmp_path, panel.limit_values)
    panel.message = Mock()
    return panel


def test_native_launch_carries_main_limits_and_effort_without_saved_roster(panel, saved):
    before = moe.CONFIG_PATH.read_bytes()
    panel.launch()
    request = panel.owner.launch_selection.call_args.args[0]
    assert request['choice'] == dict(provider='codex', kind='provider', model='chosen-main')
    assert request['effort'] == 'high'
    assert request['limits'] == panel.limit_values
    assert request['limits_preview'] == panel.limit_snapshot
    assert request['context_self_edit'] is False and request['bots_context_self_edit'] is False
    assert 'council' not in request
    assert panel.choices[0]['model'] is None
    assert moe.CONFIG_PATH.read_bytes() == before


@pytest.mark.asyncio
async def test_native_main_model_and_effort_survive_boot_without_same_provider_advisor(panel, saved, monkeypatch, tmp_path):
    from dream.tui import app
    moe.save_config(replace(saved, advisors=['codex'], advisor_models={'codex': 'independent-model'},
                            advisor_efforts={'codex': 'low'}))
    before = moe.CONFIG_PATH.read_bytes()
    monkeypatch.setattr(moe, 'load_config', Mock(side_effect=AssertionError('Hidden roster read')))
    monkeypatch.setattr(machx, 'serve', Mock(side_effect=AssertionError('Unexpected load')))
    constructor = Mock(return_value=SimpleNamespace(run=AsyncMock()))
    monkeypatch.setattr(app, 'App', constructor)
    panel.choices = [dict(panel.choices[0], shared_signin=True)]     # as the chooser's subscription row says it
    panel.launch()
    request = panel.owner.launch_selection.call_args.args[0]
    await startup.run(request, tmp_path / 'status.json')
    assert constructor.call_args.kwargs['model'] == 'chosen-main'
    assert constructor.call_args.kwargs['provider'] == 'codex'
    assert constructor.call_args.kwargs['shared_signin'] is True
    assert 'moe' not in constructor.call_args.kwargs
    assert constructor.return_value.initial_effort == 'high'
    assert constructor.return_value.initial_context_self_edit is False
    constructor.return_value.run.assert_awaited_once()
    assert moe.CONFIG_PATH.read_bytes() == before


def test_native_launch_waits_for_the_limit_preview_and_a_subscription_account_needs_a_listed_model(panel):
    """A subscription account no longer launches on a guessed default model ("A shared account must never silently
    select a bundled suggestion", bench_calls.shared_model): the screen asks for a listed model, and the limits
    preview refuses one without it. With a model chosen, launch still waits for the preview."""
    from dream.desktop.launch_limits import preview
    panel.main_effort = SimpleNamespace(get_active_id=lambda: '')
    panel.limit_snapshot = None
    panel.launch()                                          # a model is chosen (the fixture's), the preview is not in
    panel.owner.launch_selection.assert_not_called()
    assert 'conversation limits' in panel.message.set_text.call_args.args[0]
    with pytest.raises(ValueError, match="Choose a model from this provider's list"):
        preview(panel.choices[0], panel.owner.cwd, panel.limit_values)          # the choice names no model
    panel.choices = [dict(panel.choices[0], shared_signin=True)]                # as the startup catalogue lists it
    panel.main_model = SimpleNamespace(get_text=lambda: '')
    panel.provider_model_select = SimpleNamespace(get_active_id=lambda: '')
    panel.limit_snapshot = preview(dict(panel.choices[0], model='chosen-main'), panel.owner.cwd, panel.limit_values)
    panel.launch()
    panel.owner.launch_selection.assert_not_called()
    assert 'Choose a model from the list' in panel.message.set_text.call_args.args[0]
    panel.main_model = SimpleNamespace(get_text=lambda: 'chosen-main')
    panel.provider_model_select = SimpleNamespace(get_active_id=lambda: 'chosen-main')
    panel.launch()
    request = panel.owner.launch_selection.call_args.args[0]
    assert request['choice']['model'] == 'chosen-main'
    assert request['effort'] is None and 'council' not in request
    assert request['limits_preview'] == panel.limit_snapshot


def test_native_local_launch_preserves_model_settings_and_effort(panel, saved):
    before = moe.CONFIG_PATH.read_bytes()
    panel.choices = [dict(provider='machx', kind='local', path='/fixture.gguf')]
    panel.main_model = SimpleNamespace(get_text=lambda: 'must-not-override-weights')
    panel.main_effort = SimpleNamespace(get_active_id=lambda: '')
    panel.clm_toggle = SimpleNamespace(get_active=lambda: True)
    panel.settings = dict(identity='fixture-key', revision='fixture-revision')
    panel.fields = {
        'ctx': (SimpleNamespace(get_text=lambda: '32768'), dict(kind='int')),
        'gpus': (SimpleNamespace(get_text=lambda: '2'), dict(kind='int')),
        'reasoning_effort': (SimpleNamespace(get_text=lambda: 'high'), dict(kind='enum')),
    }
    panel.launch()
    request = panel.owner.launch_selection.call_args.args[0]
    assert request['choice'] == dict(provider='machx', kind='local', path='/fixture.gguf')
    assert request['selection'] == dict(ctx=32768, gpus=2, options={'reasoning_effort': 'high'})
    assert request['identity'] == 'fixture-key'
    assert request['revision'] == 'fixture-revision'
    assert request['effort'] is None and 'limits' not in request and 'council' not in request
    assert request['context_self_edit'] is True and request['bots_context_self_edit'] is False
    assert moe.CONFIG_PATH.read_bytes() == before


def test_catalog_returns_account_metadata_without_loading_or_reading_roster(monkeypatch, saved):
    from dream.core import api_keys
    from dream.core.backends import direct
    before = moe.CONFIG_PATH.read_bytes()
    monkeypatch.setattr(api_keys, 'state', lambda provider: {'configured': False, 'detail': 'Fixture key absent'})
    # "Provider catalogs are fetched on selection, not guessed at startup" (startup.py): no model list is built here
    monkeypatch.setattr(direct, 'direct_model_choices', Mock(side_effect=AssertionError('Model list at startup')))
    monkeypatch.setattr(machx, 'served_model_id', lambda: 'existing')
    monkeypatch.setattr(machx, 'available', lambda: False)
    monkeypatch.setattr(machx, 'serve', Mock(side_effect=AssertionError('Unexpected load')))
    monkeypatch.setattr(picker, 'detect_providers', Mock(side_effect=AssertionError('Legacy CLI catalog')))
    monkeypatch.setattr(moe, 'load_config', Mock(side_effect=AssertionError('Hidden roster read')))
    # DREAM-833: Gemini's row is about Google's own program, not a saved sign-in. It is not installed here.
    from dream.core.backends.transports import antigravity_cli
    monkeypatch.setattr(antigravity_cli, 'installed', lambda: None)
    data = startup.catalog()  # conftest uses empty MemoryStore, no keyring, temporary Bots preferences.
    assert data['choices'][0]['kind'] == 'attach'
    assert data['choices'][0]['model'] == 'existing'
    assert 'saved_council' not in data and 'council_choices' not in data
    assert {'codex', 'anthropic', 'antigravity', 'grok', 'copilot', 'openai', 'xai'} == {
        row['key'] for row in data['provider_choices']}
    subscriptions = [row for row in data['choices'] if row.get('shared_signin')]
    assert len(subscriptions) == 5
    gemini = [row for row in subscriptions if row['provider'] == 'antigravity']
    signed_in = [row for row in subscriptions if row['provider'] != 'antigravity']
    assert len(signed_in) == 4 and all(row['ready'] is False and 'Sign in' in row['note'] for row in signed_in)
    assert len(gemini) == 1 and gemini[0]['ready'] is False
    assert gemini[0]['note'] == "Install Google's Antigravity program (agy) and sign in with it, then Refresh."
    assert all(row['kind'] == 'provider' for row in subscriptions)
    assert all(row['models'] == [] and row['efforts'] == [] for row in data['provider_choices'])
    assert moe.CONFIG_PATH.read_bytes() == before


@pytest.mark.parametrize('fields', [{'thinking': (Mock(), {})}, {}])
def test_native_load_screen_says_when_a_model_has_no_recommendation(onboarding_class, fields):
    # DREAM-180: an uncarded model (or an engine `recommended: null`) has no Mode/Effort row. Since the owner's plan of
    # 2026-10-01 the Recommended settings card says so (protocol.recommended_card), in the place the snapshot had.
    from dream.desktop.protocol import recommended_card
    panel = onboarding_class.__new__(onboarding_class)
    panel.settings, panel.fields = {'modes': None, 'notes': []}, fields
    panel.mode_box, rendered = Mock(), []
    panel.render_card = lambda: rendered.append(recommended_card(panel.modes, panel.settings['notes']))
    panel.fill_mode()
    panel.mode_box.hide.assert_called_once()
    assert [card['empty'] for card in rendered] == [
        "This model's card gives no recommended settings, so the fields show the engine's own defaults."]
