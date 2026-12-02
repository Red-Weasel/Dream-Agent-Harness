"""DREAM-825: a Codex model opens at the most context the installed catalog allows, not at Codex's starting size.

The owner, 2026-12-01: he opened GPT-6.2 Astra with his saved 1,000,000 context and it reported about 262,000. The
catalog's entry carries `context_window` (272,000: what Codex starts a model with; 95 % of it is the 258,400 it
reports) and `max_context_window` (872,000: the most Codex accepts, and clamps a request to). Dream read the first
as the model's limit. His saved cloud defaults are 1,000,000 context and 500,000 output for every cloud model; a
model's own maximum is the only thing that lowers the context, and the output stays his."""
import json

import pytest

from dream.core import profiles
from dream.core.model_catalog import _cached_codex, codex_context
from dream.core.model_context import model_context
from dream.core.providers import PROVIDERS

CATALOG = [
    {'slug': 'gpt-6.2-astra', 'visibility': 'list', 'context_window': 272000, 'max_context_window': 872000},
    {'slug': 'gpt-6.2-sol', 'visibility': 'list', 'context_window': 500000, 'max_context_window': 872000},
    {'slug': 'gpt-6-sol', 'visibility': 'list', 'context_window': 272000},                      # an older catalog
    {'slug': 'gpt-6-luna', 'visibility': 'list', 'context_window': 272000, 'max_context_window': 'many'},
    {'slug': 'gpt-5.6-sol', 'visibility': 'list', 'context_window': 272000, 'max_context_window': 200000},
]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path / 'runtime-settings.json')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    for name in ('DREAM_PROFILE', 'DREAM_CONTEXT_WINDOW'):
        monkeypatch.delenv(name, raising=False)
    profiles.save_settings('balanced')
    (tmp_path / 'codex').mkdir()
    (tmp_path / 'codex' / 'models_cache.json').write_text(json.dumps({'models': CATALOG}))


def test_the_catalogs_maximum_is_the_models_size():
    assert codex_context(CATALOG[0]) == 872000 and codex_context(CATALOG[1]) == 872000
    assert codex_context(CATALOG[2]) == 272000              # no maximum listed: the size it has
    assert codex_context(CATALOG[3]) == 272000              # a maximum that is not a number is not used
    assert codex_context(CATALOG[4]) == 272000              # never below the size Codex itself starts with
    assert codex_context({'max_context_window': 872000}) == 872000 and codex_context({}) is None
    sizes = {row['id']: row.get('context_window') for row in _cached_codex()}
    assert sizes['gpt-6.2-astra'] == 872000 and sizes['gpt-6-sol'] == 272000


def test_a_codex_model_opens_at_the_maximum_under_the_owners_saved_million():
    fact = model_context(PROVIDERS['codex'], 'gpt-6.2-astra')
    assert fact['value'] == 872000 and fact['source'] == 'Installed Codex model catalog'
    plain = profiles.resolve_profile(PROVIDERS['codex'], model='gpt-6.2-astra')
    assert plain.window() == 872000
    saved = profiles.resolve_profile(PROVIDERS['codex'], model='gpt-6.2-astra', overrides={'context_limit': 1_000_000})
    assert saved.window() == 872000                         # his million, lowered only to what Codex accepts
    smaller = profiles.resolve_profile(PROVIDERS['codex'], model='gpt-6.2-astra', overrides={'context_limit': 300_000})
    assert smaller.window() == 300_000                      # a smaller number he typed is still his


def test_the_native_and_account_lists_carry_the_same_size(tmp_path):
    from dream.core import account_model_catalog, native_model_catalog
    import inspect
    for module in (account_model_catalog, native_model_catalog):
        source = inspect.getsource(module)
        assert 'codex_context(' in source
        assert '.get("context_window")' not in source and "entry.get('context_window')" not in source
