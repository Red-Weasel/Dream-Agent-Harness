"""DREAM-663: a model's capacity comes from the provider's own list when the hand-kept table has none."""
import pytest

from dream import config
from dream.core import model_picker, profiles
from dream.core.account_model_catalog import parse_models
from dream.core.model_context import model_context
from dream.core.providers import PROVIDERS

GOOGLE = {"models": {
    "gemini-9-nova-high": {"displayName": "Gemini 9 Nova (High)", "maxTokens": 2097152, "maxOutputTokens": 262144},
    "gemini-9-nova-low": {"displayName": "Gemini 9 Nova (Low)", "maxTokens": 2097152},
    "gemini-9-odd": {"displayName": "Gemini 9 Odd", "maxTokens": "2097152"},          # a number that is not a number
    "gemini-9-tiny": {"displayName": "Gemini 9 Tiny", "maxTokens": 12},
    "gemini-9-none": {"displayName": "Gemini 9 None"}}}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(profiles, "settings_path", lambda: tmp_path / "runtime-settings.json")
    for name in ("DREAM_PROFILE", "DREAM_CONTEXT_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    profiles.save_settings("balanced")


def test_the_providers_listed_size_rides_on_the_row_only_when_it_is_a_sane_number():
    rows = {row["id"]: row for row in parse_models("gemini", GOOGLE)}
    assert rows["gemini-9-nova-high"]["context_window"] == 2097152 and rows["gemini-9-nova-low"]["context_window"] == 2097152
    assert all("context_window" not in rows[name] for name in ("gemini-9-odd", "gemini-9-tiny", "gemini-9-none"))
    codex = parse_models("codex", {"models": [{"slug": "gpt-9", "visibility": "list", "context_window": 750000},
                                              {"slug": "gpt-9-mini", "visibility": "list", "context_window": True}]})
    assert [row.get("context_window") for row in codex] == [750000, None]


def test_a_model_unknown_to_the_table_gets_the_size_its_provider_listed():
    antigravity = PROVIDERS["antigravity"]
    assert model_context(antigravity, "gemini-9-nova-high") is None                # nobody has listed it yet
    assert profiles.resolve_profile(antigravity, model="gemini-9-nova-high").window() == 32768
    model_picker._remember("antigravity", "shared", parse_models("gemini", GOOGLE))
    found = model_context(antigravity, "gemini-9-nova-high")
    assert found["value"] == 2097152 and found["kind"] == "catalog" and found["source"] == "Provider's model list"
    assert found["reference"].startswith("listed 20")
    assert profiles.resolve_profile(antigravity, model="gemini-9-nova-high").window() == 2097152
    assert model_context(PROVIDERS["gemini"], "gemini-9-nova-low")["value"] == 2097152     # the other name for it
    for unlisted in ("gemini-9-odd", "gemini-9-none", "gemini-9-nova", "gemini-10"):
        assert model_context(antigravity, unlisted) is None                              # never a size from a name
    assert model_context(PROVIDERS["codex"], "gemini-9-nova-high") is None                # nor another provider's list


def test_codex_reaches_the_providers_list_when_the_installed_cli_does_not_know_the_model(monkeypatch):
    from dream.core import model_catalog
    monkeypatch.setattr(model_catalog, '_cached_codex', lambda: [{'id': 'gpt-known', 'context_window': 400000}])
    codex = PROVIDERS['codex']
    assert model_context(codex, 'gpt-known')['value'] == 400000                  # the installed CLI's own cache first
    assert model_context(codex, 'gpt-9') is None
    model_picker._remember('codex', 'shared', parse_models('codex', {'models': [
        {'slug': 'gpt-9', 'visibility': 'list', 'context_window': 750000},
        {'slug': 'gpt-known', 'visibility': 'list', 'context_window': 999999}]}))
    found = model_context(codex, 'gpt-9')
    assert found['value'] == 750000 and found['kind'] == 'catalog' and found['source'] == "Provider's model list"
    assert model_context(codex, 'gpt-known')['value'] == 400000                  # still the CLI's cache
    assert model_context(PROVIDERS['antigravity'], 'gpt-9') is None              # one provider's list, not another's
    assert model_context(PROVIDERS['openai'], 'gpt-9') is None


def test_the_lists_file_is_read_once_until_it_changes(tmp_path, monkeypatch):
    import json
    model_picker._remember('antigravity', 'shared', parse_models('gemini', GOOGLE))
    reads, real = [], json.loads
    monkeypatch.setattr(json, 'loads', lambda text, *a, **kw: (reads.append(1), real(text, *a, **kw))[1])
    for _ in range(5):
        assert model_picker.listed_context('antigravity', 'gemini-9-nova-high')[0] == 2097152
    assert len(reads) <= 1
    mine = model_picker._read_seen()
    mine['made-up/shared'] = {}                                                # a caller's own copy, not the cache
    assert 'made-up/shared' not in model_picker._read_seen()
    rows = parse_models('gemini', {'models': {'gemini-9-nova-high': {'displayName': 'Nova', 'maxTokens': 1048576}}})
    model_picker._remember('antigravity', 'shared', rows)                      # the file changes: read again
    assert model_picker.listed_context('antigravity', 'gemini-9-nova-high')[0] == 1048576


def test_the_table_keeps_priority_and_nothing_account_specific_is_remembered(tmp_path):
    rows = parse_models("gemini", {"models": {"gemini-4-neon-high": {"displayName": "Neon", "maxTokens": 4096,
                                                                      "quotaInfo": {"user": "someone@example.test"}}}})
    model_picker._remember("antigravity", "shared", rows)
    found = model_context(PROVIDERS["antigravity"], "gemini-4-neon-high")
    assert found["value"] == 1048576 and found["kind"] == "documented"
    kept = (tmp_path / "data" / "model_lists_seen.json").read_text()
    assert "example.test" not in kept and "quotaInfo" not in kept and '"context_window": 4096' in kept
    assert model_context(PROVIDERS["machx"], "gemini-9-nova-high") is None                 # local models: loaded metadata only
