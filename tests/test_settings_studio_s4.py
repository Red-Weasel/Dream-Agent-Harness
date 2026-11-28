"""DREAM-340: hidden legacy roles and Council configuration keep validated persistence.
Read-only layout adapter masking remains tested directly; Settings no longer queries
or displays that adapter. All stores and browser fixtures are isolated.
"""
from __future__ import annotations

import json
import sys
import types
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from chat_more import more
from dream.core import council_config, moe, settings
from dream.core.profiles import read_settings, settings_path
from dream.core.providers import PROVIDERS
from dream.gui import settings_panel
from dream.local import machx
from test_settings_studio import _clean_env, _no_overflow, _rows, _write, settings_page, studio  # noqa: F401

CRITICS = {"anthropic", "codex", "gemini", "grok"}


@pytest.fixture(autouse=True)
def council_file(tmp_path, monkeypatch):
    """The Council file lives in this test's directory only; nothing here may touch var/moe.json."""
    path = tmp_path / "var" / "moe.json"
    monkeypatch.setattr(moe, "CONFIG_PATH", path)
    # The engine layout section reads the local endpoint (DREAM-144): never the owner's engine port from a test.
    monkeypatch.setattr(machx, "BASE_URL", "http://127.0.0.1:1/v1")
    return path


def _council(**changes):
    # Gemini in a Council is Antigravity (DREAM-251..285): a saved Council naming the retired Gemini CLI is refused.
    cfg = moe.MoeConfig("machx", ["codex", "antigravity"], advisor_models={"codex": "gpt-6-astra"},
                        advisor_efforts={"codex": "high"}, orchestrator_effort=None)
    cfg = moe.MoeConfig(**{**asdict(cfg), **changes})
    moe.save_config(cfg)
    return cfg


# --- roles ---------------------------------------------------------------------------------------------------------

def test_legacy_roles_resolve_without_duplicate_settings_editors(studio):
    _, _, _, call = studio
    view = call({'action': 'settings_get'})
    resolved = settings.effective()
    for key in ('roles.critic', 'roles.evaluator', 'roles.reviewer', 'roles.subagents.default', 'roles.verifier'):
        assert resolved[key].source == 'default'
        assert key not in _rows(view)
    assert all(section['id'] != 'roles' for section in view['sections'])


# (key, what the tab sends, what the file holds, text in the row, the row's origin on this machx session)
CHANGES = [
    ("roles.critic", {"model": "", "provider": "codex"}, {"critic": {"provider": "codex"}}, "codex", "global"),
    ("roles.critic", {"model": "critic-model", "provider": "gemini"},
     {"critic": {"provider": "gemini", "model": "critic-model"}}, "critic-model", "global"),
    ("roles.evaluator", {"model": "judge-model", "provider": ""}, {"evaluator": {"model": "judge-model"}}, "judge-model",
     "global"),
    ("roles.evaluator", {"model": "", "provider": "anthropic"}, {"evaluator": {"provider": "anthropic"}}, "anthropic",
     "global"),
    ("roles.reviewer", {"model": "review-model", "provider": "codex"},
     {"reviewer": {"provider": "codex", "model": "review-model"}}, "review-model", "global"),
    # A sub-agent role for the Claude SDK: saved, and on this MachX session marked not applied (the S1 rule).
    ("roles.subagents.default", {"model": "haiku", "provider": "anthropic"},
     {"subagents": {"default": {"model": "haiku", "provider": "anthropic"}}}, "haiku", "not-applied"),
]


def test_legacy_role_writers_round_trip_without_reintroducing_settings_controls(studio):
    _, _, _, call = studio
    _write({'version': 1, 'keep': {'unknown': 'section'}})
    for key, value, stored, shown, origin in CHANGES:
        result = call({'action': 'settings_save', 'key': key, 'value': value})
        assert result['key'] == key and result['applies']
        saved = read_settings()
        for name, entry in stored.items():
            assert saved['roles'][name] == entry
        resolved = settings.effective()[key]
        assert shown in str(resolved.value)
        assert resolved.source == origin if origin == 'global' else resolved.source.startswith('not applied')
        assert key not in _rows(result['settings'])
    assert read_settings()['keep'] == {'unknown': 'section'}
    for key in ('roles.critic', 'roles.evaluator', 'roles.reviewer', 'roles.subagents.default'):
        result = call({'action': 'settings_save', 'key': key, 'value': None})
        assert settings.effective()[key].source == 'default'
        assert key not in _rows(result['settings'])
    assert 'roles' not in read_settings()


@pytest.mark.parametrize("key, value, named", [
    ("roles.critic", {"model": "critic-model", "provider": ""}, "roles.critic.provider"),
    ("roles.critic", {"model": "", "provider": "machx"}, "roles.critic.provider"),
    ("roles.critic", {"model": "", "provider": "openai"}, "roles.critic.provider"),
    ("roles.evaluator", {"model": "", "provider": ""}, "roles.evaluator"),
    ("roles.reviewer", {"model": " padded ", "provider": ""}, "roles.reviewer.model"),
    ("roles.reviewer", {"model": "", "provider": "nowhere"}, "roles.reviewer.provider"),
    ("roles.verifier", {"model": "checker", "provider": "anthropic"}, "roles.verifier.provider"),
    ("roles.filer", {"model": "notes", "provider": "codex"}, "roles.filer.provider"),
    ("roles.critic", {"provider": "codex", "effort": "high"}, "roles.critic"),
])
def test_a_refused_role_value_names_its_key_and_writes_nothing(studio, key, value, named):
    _, _, _, call = studio
    path = _write({"version": 1, "roles": {"critic": {"provider": "grok"}}})
    before = path.read_bytes()
    error = call({"action": "settings_save", "key": key, "value": value}, status=400)
    assert named in error and "'" not in error and "Traceback" not in error, error
    assert path.read_bytes() == before


def test_empty_legacy_critic_save_still_refuses_and_writes_nothing(studio):
    _, _, _, call = studio
    assert 'roles.critic' not in _rows(call({'action': 'settings_get'}))
    error = call({'action': 'settings_save', 'key': 'roles.critic', 'value': {'model': '', 'provider': ''}}, status=400)
    assert 'roles.critic.provider' in error and 'First available' in error and "'" not in error
    assert not settings_path().exists()
    assert settings.effective()['roles.critic'].source == 'default'


def test_environment_evaluator_remains_locked_and_hidden(studio, monkeypatch):
    _, _, _, call = studio
    _write({'version': 1, 'roles': {'evaluator': {'model': 'judge-model'}}})
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'openai')
    resolved = settings.effective()['roles.evaluator']
    assert 'DREAM_EVALUATOR_PROVIDER' in resolved.source
    # the saved model belonged to the worker's provider: an environment provider does not inherit it
    assert resolved.value == {'provider': 'openai'}
    assert 'roles.evaluator' not in _rows(call({'action': 'settings_get'}))
    error = call({'action': 'settings_save', 'key': 'roles.evaluator', 'value': {'model': 'other', 'provider': ''}}, status=400)
    assert 'DREAM_EVALUATOR_PROVIDER' in error
    assert read_settings()['roles']['evaluator'] == {'model': 'judge-model'}


def test_settings_does_not_probe_hidden_role_providers(studio, monkeypatch):
    _, _, _, call = studio
    def forbidden(**kw):
        pytest.fail('Opening preferences must not discover legacy role providers')
    monkeypatch.setattr(council_config, 'provider_choices', forbidden)
    _write({'version': 1, 'roles': {'critic': {'provider': 'codex'}}})
    before = settings_path().read_bytes()
    view = call({'action': 'settings_get'})
    assert not any('roles.critic' in warning for warning in view['warnings'])
    assert settings.effective()['roles.critic'].value == {'provider': 'codex'}
    assert settings_path().read_bytes() == before


# --- the Council in the tab -----------------------------------------------------------------------------------------

def test_absent_legacy_council_stays_absent_and_compatibility_save_refuses(studio, council_file):
    _, _, _, call = studio
    view = call({'action': 'settings_get'})
    assert all(section['id'] != 'council' for section in view['sections'])
    error = call({'action': 'settings_save', 'key': 'council.advisor.codex', 'value': {'model': 'm', 'effort': ''}}, status=400)
    assert 'council.advisor.codex' in error
    assert not council_file.exists()


@pytest.mark.parametrize("key, value, named", [
    ("council.advisor.codex", {"model": "m", "effort": "invented"}, "council.advisor.codex"),
    ("council.advisor.codex", {"model": "bad\nmodel", "effort": ""}, "council.advisor.codex"),
    ("council.advisor.codex", {"model": "x" * 300, "effort": ""}, "council.advisor.codex"),
    ("council.advisor.codex", "m", "council.advisor.codex"),
    ("council.advisor.codex", {"model": "m", "timeout": 5}, "council.advisor.codex"),
    ("council.advisor.grok", {"model": "m", "effort": ""}, "council.advisor.grok"),        # not a member
    ("council.advisor.nowhere", {"model": "m", "effort": ""}, "council.advisor.nowhere"),
    ("council.main", {"provider": "codex"}, "council.main"),
    ("council.advisors", ["codex"], "council.advisors"),
])
def test_a_refused_council_value_names_its_key_and_writes_nothing(studio, council_file, key, value, named):
    _, _, _, call = studio
    _council()
    before = council_file.read_bytes()
    error = call({"action": "settings_save", "key": key, "value": value}, status=400)
    assert named in error and "'" not in error and "Traceback" not in error, error
    assert council_file.read_bytes() == before


# --- the engine layout adapter ----------------------------------------------------------------------------------------

def test_missing_layout_adapter_is_safe_and_absent_from_preferences(studio, monkeypatch):
    _, _, _, call = studio
    monkeypatch.setitem(sys.modules, 'dream.core.engine_layout', None)
    assert all(s['id'] != 'engine' for s in call({'action': 'settings_get'})['sections'])
    rows, note = settings_panel.engine_layout()
    assert rows == [] and 'not available' in note


def test_the_layout_section_renders_layout_view_read_only_and_masked(studio, monkeypatch):
    _, _, _, call = studio
    fake = types.ModuleType("dream.core.engine_layout")
    fake.layout_view = lambda: {"cards": [{"card": 0, "model": "mimo-v2.6-flash", "port": 11440},
                                          {"card": 1, "model": "small-model", "port": 11441}],
                                "main": "mimo-v2.6-flash", "api_key": "fixture-value-0031",
                                "endpoint": "http://user:fixture-value-0032@localhost:11440/v1?k=fixture-value-0033"}
    monkeypatch.setitem(sys.modules, "dream.core.engine_layout", fake)
    _, server, client, _ = studio
    reply = client.post("/api/control", headers={"x-dream-token": server.token}, json={"action": "settings_get"})
    assert reply.status_code == 200
    for secret in ("fixture-value-0031", "fixture-value-0032", "fixture-value-0033"):
        assert secret not in reply.text
    assert all(s['id'] != 'engine' for s in reply.json()['result']['sections'])
    adapter_rows, note = settings_panel.engine_layout()
    assert 'not available' not in note and 'restart' in note.lower()
    rows = {row['key']: row for row in adapter_rows}
    assert set(rows) == {'engine.cards', 'engine.main', 'engine.api_key', 'engine.endpoint'}
    for row in rows.values():
        assert row["edit"] is None and row["locked"] and row["origin"] == "global" and row["display"]
    assert rows["engine.api_key"]["display"] == "hidden"
    assert rows["engine.endpoint"]["display"] == "http://localhost:11440/v1"
    assert "mimo-v2.6-flash" in rows["engine.cards"]["display"] and "small-model" in rows["engine.cards"]["display"]
    assert settings_panel.engine_layout()[0]


def test_a_layout_module_that_fails_to_import_is_a_note_not_a_broken_tab(studio, monkeypatch):
    """Gate finding 2: an error while the S3 module loads (not an ImportError) must not break the Settings view,
    and is named as a failure to load, not as "not available"."""
    real = settings_panel.importlib.import_module

    def failing(name, *args, **kwargs):
        if name == "dream.core.engine_layout":
            raise RuntimeError("fixture-value-0042 at import time")
        return real(name, *args, **kwargs)
    monkeypatch.setattr(settings_panel.importlib, "import_module", failing)
    _, _, _, call = studio
    view = call({"action": "settings_get"})
    assert view["ok"] is True
    assert all(s['id'] != 'engine' for s in view['sections'])
    assert 'fixture-value-0042' not in json.dumps(view)
    rows, note = settings_panel.engine_layout()
    assert rows == [] and note.startswith("The layout view failed to load")


def test_a_failing_layout_view_is_a_note_not_a_broken_tab(studio, monkeypatch):
    _, _, _, call = studio
    fake = types.ModuleType("dream.core.engine_layout")

    def boom():
        raise RuntimeError("fixture-value-0041 must not be shown")
    fake.layout_view = boom
    monkeypatch.setitem(sys.modules, "dream.core.engine_layout", fake)
    view = call({"action": "settings_get"})
    assert view["ok"] is True
    assert all(s['id'] != 'engine' for s in view['sections'])
    rows, note = settings_panel.engine_layout()
    assert rows == [] and 'could not be read' in note
    assert 'fixture-value-0041' not in json.dumps(view) + note


# --- secrets, with the new sections present ---------------------------------------------------------------------------

def test_secrets_still_never_reach_the_page(studio, monkeypatch):
    _, server, client, call = studio
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture-value-0051")
    _council(advisor_models={"codex": "gpt-6-astra", "antigravity": "gemini-3.1-pro-high"})
    _write({"version": 1, "roles": {"critic": {"provider": "codex"}, "reviewer": {"model": "review-model"},
                                     "summarizer": {"model": "x", "token": "fixture-value-0052"}}})
    reply = client.post("/api/control", headers={"x-dream-token": server.token}, json={"action": "settings_get"})
    assert reply.status_code == 200 and reply.json()["result"]["ok"] is True
    for secret in ("sk-fixture-value-0051", "fixture-value-0052", server.token):
        assert secret not in reply.text, secret
    rows = _rows(reply.json()["result"])
    assert not any(key.startswith("roles.") for key in rows)
    effective = settings.effective()
    assert effective["roles.critic"].source == "global"
    assert "not applied" in effective["roles.summarizer"].source


# --- the tab in a browser -------------------------------------------------------------------------------------------------

async def test_settings_tab_hides_roles_council_layout_without_mutating_stores(settings_page, council_file, tmp_path):
    _council()
    path = _write({'version': 1, 'roles': {'critic': {'provider': 'codex'}}})
    before = (council_file.read_bytes(), path.read_bytes())
    page, url, errors = settings_page
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    await page.locator('#dream-nav-settings').click()
    panel = page.locator('#dc-settings')
    await expect(panel.get_by_role('heading', name='Output & reasoning')).to_be_visible()
    for title in ('Roles', 'Council', 'Local engine layout'):
        await expect(panel.get_by_role('heading', name=title, exact=True)).to_have_count(0)
    await expect(panel.locator('[data-key^="roles."], [data-key^="council."], [data-key^="engine."]')).to_have_count(0)
    assert (council_file.read_bytes(), path.read_bytes()) == before
    await _no_overflow(page)
    await page.set_viewport_size({'width': 480, 'height': 800})
    await _no_overflow(page)
    assert not errors
