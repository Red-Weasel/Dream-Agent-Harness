"""DREAM-143 S2 (settings design P3, sections 3.2, 3.4, 3.5): the Settings tab of Studio's Controls dialog and its
two actions, `settings_get` and `settings_save`, on the authenticated /api/control route beside `profile`.

DREAM-340 exposes editable preferences only; relocated roles and diagnostics remain in
core effective settings, while validation, persistence and secret masking stay covered.
No Engine, provider request, model or GPU: an App without a session and a real StudioServer on a free port.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright, expect
from starlette.testclient import TestClient

from chat_more import more
from dream import config
from dream.core import moe, settings
from dream.core.profiles import read_settings, settings_path
from dream.core.providers import PROVIDERS
from dream.environment import NUMERIC_SETTINGS
from dream.gui import settings_panel
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.local import machx
from dream.tui.app import App

ORIGINS = {"session", "env", "global", "default", "not-applied"}
EDITABLE = {"output.max_tokens", "behaviour.vitals", "roles.subagents.default", "roles.verifier", "roles.filer",
            "roles.critic", "roles.evaluator", "roles.reviewer",      # the last three: S4 (DREAM-145)
            "behaviour.context_overflow", "behaviour.subagent_overflow",  # context management (DREAM-175)
            "behaviour.context_trigger", "behaviour.context_warning",
            "behaviour.context_self_edit",
            "behaviour.context_manager", "behaviour.context_schedule", "behaviour.context_target",
            "behaviour.context_rewrite_at", "behaviour.context_rewrite_tokens", "behaviour.context_companion_model",
            "behaviour.response_style",                                   # response styles (DREAM-181)
            "nested.max_agents",                     # max agents (2026-10-01; the engine lanes are the load screen's)
            # owner 2026-10-13: every DREAM_* number and the profile's limits are saved from the tab too
            *settings.NUMERIC_KEYS, *(f"overrides.{field}" for field in (
                "context_limit", "output_tokens", "idle_timeout_s", "max_run_seconds", "max_run_tokens", "max_run_tools",
                "max_wall_seconds", "schema_fraction", "subagent_timeout_s", "wake_tokens", "auto_filer",
                "vision_helper"))}


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    for name in ("DREAM_PROFILE", "DREAM_MAX_TOKENS", "DREAM_CONTEXT_WINDOW", "DREAM_MAX_PARALLEL",
                 "DREAM_SUBAGENT_TIMEOUT_S", "DREAM_IDLE_TIMEOUT_S", "DREAM_RUN_TOKEN_BUDGET", "DREAM_RUN_TOOL_BUDGET",
                 "DREAM_RUN_SECONDS", "DREAM_WALL_SECONDS", "DREAM_VISION", "DREAM_VISION_HELPER", "DREAM_BLENDER",
                 "DREAM_AUTO_VERIFY", "DREAM_SINGLE_SLOT_VERIFIER", "OPENAI_API_KEY", "XAI_API_KEY",
                 "DREAM_DESKTOP_SESSION_FILE", "DREAM_EVALUATOR_PROVIDER", "DREAM_EVALUATOR_MODEL", *NUMERIC_SETTINGS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS_OVERRIDE", None, raising=False)
    # The tab reads the saved Council (DREAM-145): never the owner's var/moe.json from a test.
    monkeypatch.setattr(moe, "CONFIG_PATH", tmp_path / "var" / "moe.json")
    # The engine layout section reads the local endpoint (DREAM-144): never the owner's engine port from a test.
    monkeypatch.setattr(machx, "BASE_URL", "http://127.0.0.1:1/v1")


def _write(data):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _file_bytes():
    path = settings_path()
    return path.read_bytes() if path.exists() else None


@pytest.fixture
def studio(tmp_path):
    app = App(provider="machx", workspace=tmp_path)
    server = StudioServer(EventBus(), on_control=app._runtime_control)
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        headers = {"x-dream-token": server.token}

        def call(payload, status=200):
            if app.engine is not None and not hasattr(app.engine, "session_id"):
                app.engine.session_id = "settings-fixture-session"
            if payload.get("action") == "settings_save":
                current = client.post("/api/control", headers=headers, json={"action": "settings_get"})
                assert current.status_code == 200, current.text
                identity = current.json()["result"]
                payload = {"expected_workspace": identity["workspace"],
                           "expected_session_id": identity["session_id"], **payload}
            reply = client.post("/api/control", headers=headers, json=payload)
            assert reply.status_code == status, reply.text
            return reply.json()["result"] if status == 200 else reply.json()["error"]
        yield app, server, client, call


def _rows(view):
    return {row["key"]: row for section in view["sections"] for row in section["rows"]}


# --- auth, shape ------------------------------------------------------------------------------------------

def test_settings_actions_need_the_studio_token_and_this_origin(studio):
    app, server, client, call = studio
    for action in ("settings_get", "settings_save"):
        assert client.post("/api/control", json={"action": action}).status_code == 401
        assert client.post("/api/control", headers={"x-dream-token": "wrong"}, json={"action": action}).status_code == 401
        crossed = client.post("/api/control", headers={"x-dream-token": server.token, "origin": "https://unrelated.example"},
                              json={"action": "settings_save", "key": "behaviour.vitals", "value": False})
        assert crossed.status_code == 403
    assert _file_bytes() is None
    view = call({"action": "settings_get"})
    assert view["ok"] is True and view["provider"] == "machx" and view["file"] == str(settings_path())


def test_editable_preferences_appear_once_with_label_help_value_and_source(studio):
    _, _, _, call = studio
    view = call({'action': 'settings_get'})
    rows = _rows(view)
    assert sum(len(s['rows']) for s in view['sections']) == len(rows)
    titles = {s['title'] for s in view['sections']}
    assert {'Output & reasoning', 'Vitals'} <= titles
    assert not titles & {'Models & providers', 'Roles', 'Council', 'Local engine layout', 'Permissions & sandbox', 'Media'}
    for section in view['sections']:
        assert section['id'] and section['intro']
        for row in section['rows']:
            assert row['label'] and row['help'] and row['label'] != row['key']
            assert isinstance(row['display'], str) and row['display']
            assert row['origin'] in ORIGINS and row['source']
            assert isinstance(row['restart'], bool) and row['applies']
            assert row['edit'] is not None and not row['locked']
    assert rows['output.max_tokens']['origin'] == 'default'
    assert rows['output.max_tokens']['value'] == 131072
    assert rows['output.max_tokens']['restart'] is True
    assert rows['behaviour.vitals']['display'] == 'On' and rows['behaviour.vitals']['restart'] is False
    assert 'output.ceiling' not in rows and 'providers' not in view


def test_only_owned_editable_preferences_are_rendered(studio, monkeypatch):
    # DREAM-830: the Semantic search row is not offered when DREAM_SEMANTIC_MEMORY is set where Dream starts, and
    # GitHub's machines start the tests with it set. This test lists the page as a plain start shows it.
    monkeypatch.delenv('DREAM_SEMANTIC_MEMORY', raising=False)
    _, _, _, call = studio
    _write({'version': 1, 'roles': {'subagents': {'researcher': {'model': 'fixture-small'}}}})
    view = call({'action': 'settings_get'})
    rows = _rows(view)
    relocated = {'behaviour.response_style', 'nested.max_agents', 'overrides.context_limit',
                 'overrides.output_tokens', 'overrides.idle_timeout_s'}
    expected = {key for key in EDITABLE if not key.startswith('roles.') and key not in relocated}
    # DREAM-828: the Semantic search switch is a row of the page's own (it reports what is installed), not one of
    # core/settings' effective rows.
    assert set(rows) == expected | {'behaviour.semantic_search'}
    assert rows['behaviour.vitals']['edit'] == {'kind': 'switch'}
    assert rows['output.max_tokens']['edit']['kind'] == 'number'
    assert rows['output.max_tokens']['edit']['min'] == settings.MIN_MAX_TOKENS
    assert view['relocated']['nested.max_agents']['edit']['kind'] == 'number'
    assert settings.effective()['roles.subagents.researcher'].value == {'model': 'fixture-small'}
    assert 'agents' not in view


# --- round trip ---------------------------------------------------------------------------------------------

CHANGES = [
    ("output.max_tokens", 40000, lambda s: s["output"]["max_tokens"] == 40000, "40,000"),
    ("behaviour.vitals", False, lambda s: s["behaviour"]["vitals"] is False, "Off"),
    ("roles.subagents.default", {"model": "fixture-small"},
     lambda s: s["roles"]["subagents"]["default"] == {"model": "fixture-small"}, "fixture-small"),
    ("roles.subagents.researcher", {"model": "fixture-small", "provider": "machx"},
     lambda s: s["roles"]["subagents"]["researcher"] == {"model": "fixture-small", "provider": "machx"},
     "fixture-small"),
    ("roles.verifier", {"model": "fixture-check", "provider": ""},
     lambda s: s["roles"]["verifier"] == {"model": "fixture-check"}, "fixture-check"),
    ("roles.filer", {"model": "fixture-notes", "provider": "machx"},
     lambda s: s["roles"]["filer"] == {"model": "fixture-notes", "provider": "machx"}, "fixture-notes"),
]


def test_setting_and_compatibility_role_writers_round_trip_without_duplicate_ui(studio):
    _, _, _, call = studio
    _write({'version': 1, 'profile': 'lean', 'keep': {'unknown': 'section'}})
    for key, value, stored, shown in CHANGES:
        result = call({'action': 'settings_save', 'key': key, 'value': value})
        assert result['key'] == key and result['applies']
        assert stored(read_settings()), (key, read_settings())
        effective = settings.effective()[key]
        assert effective.source == 'global'
        if key.startswith('roles.'):
            assert key not in _rows(result['settings'])
            assert shown in str(effective.value)
        else:
            row = _rows(result['settings'])[key]
            assert row['origin'] == 'global' and shown in row['display']
            assert _rows(call({'action': 'settings_get'}))[key]['display'] == row['display']
    assert read_settings()['profile'] == 'lean' and read_settings()['keep'] == {'unknown': 'section'}
    call({'action': 'settings_save', 'key': 'roles.filer', 'value': {'model': 'fixture-notes', 'provider': ''}})
    assert read_settings()['roles']['filer'] == {'model': 'fixture-notes'}
    for key, *_ in CHANGES:
        result = call({'action': 'settings_save', 'key': key, 'value': None})
        effective = settings.effective()
        assert key not in effective or effective[key].source == 'default'
        if key.startswith('roles.'):
            assert key not in _rows(result['settings'])
    saved = read_settings()
    assert not {'output', 'behaviour', 'roles'} & set(saved) and saved['keep'] == {'unknown': 'section'}


def test_a_vitals_change_reaches_the_running_backend(studio):
    app, _, _, call = studio
    backend = SimpleNamespace(vitals=True)
    app.engine = SimpleNamespace(provider=SimpleNamespace(key="machx"), model="fixture-model", backend=backend)
    call({"action": "settings_save", "key": "behaviour.vitals", "value": False})
    assert backend.vitals is False
    view = call({"action": "settings_get"})
    assert view["model"] == "fixture-model"
    assert "roles.main" not in _rows(view)
    provider, model, session = app._settings_session()
    main = settings.effective(provider=provider, model=model, session=session)["roles.main"]
    assert main.source == "session" and main.value["model"] == "fixture-model"
    call({"action": "settings_save", "key": "behaviour.vitals", "value": None})
    assert backend.vitals is True


def test_context_self_edit_switch_reaches_the_live_backend_without_starting_a_model(studio):
    from test_cache_friendly_head import FakeEngine, backend as make_backend
    app, _, _, call = studio
    backend = make_backend(FakeEngine())
    app.engine = SimpleNamespace(provider=SimpleNamespace(key='machx'), model='fixture-model', backend=backend)
    view = call({'action': 'settings_get'})
    assert _rows(view)['behaviour.context_self_edit']['edit']['kind'] == 'switch'
    for enabled in (True, False):
        call({'action': 'settings_save', 'key': 'behaviour.context_self_edit', 'value': enabled})
        assert backend._context_policy['context_self_edit'] is enabled


def test_a_session_value_is_shown_as_the_session_s(studio, monkeypatch):
    _, _, _, call = studio
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS_OVERRIDE", 20000)
    row = _rows(call({"action": "settings_get"}))["output.max_tokens"]
    assert row["origin"] == "session" and row["value"] == 20000
    assert row["edit"] is not None and "restart dream" in row["applies"].lower()


# --- read-only rows, validation, masking ---------------------------------------------------------------------

def test_environment_locked_preferences_are_hidden_and_save_still_refused(studio, monkeypatch):
    _, _, _, call = studio
    monkeypatch.setenv('DREAM_MAX_TOKENS', '9000')
    monkeypatch.setenv('DREAM_SUBAGENT_ROUNDS', '40')
    _write({'version': 1, 'output': {'max_tokens': 50000}})
    before = _file_bytes()
    rows = _rows(call({'action': 'settings_get'}))
    effective = settings.effective()
    for key, name in [('output.max_tokens', 'DREAM_MAX_TOKENS'), ('numeric.subagent_rounds', 'DREAM_SUBAGENT_ROUNDS')]:
        assert key not in rows and name in effective[key].source
    error = call({'action': 'settings_save', 'key': 'output.max_tokens', 'value': 30000}, status=400)
    assert 'output.max_tokens' in error and 'DREAM_MAX_TOKENS' in error
    assert _file_bytes() == before


@pytest.mark.parametrize("key, value, named", [
    ("output.max_tokens", 12, "output.max_tokens"),
    ("output.max_tokens", "lots", "output.max_tokens"),
    ("output.max_tokens", 4096.5, "output.max_tokens"),
    ("output.max_tokens", True, "output.max_tokens"),
    ("behaviour.vitals", "maybe", "behaviour.vitals"),
    ("roles.verifier", {"model": ""}, "roles.verifier"),
    ("roles.verifier", {"model": " padded "}, "roles.verifier"),
    ("roles.verifier", {"model": "fixture-check", "provider": "anthropic"}, "roles.verifier.provider"),
    ("roles.filer", {"model": "fixture-notes", "provider": "nowhere"}, "roles.filer.provider"),
    ("roles.filer", {"model": "fixture-notes", "extra": 1}, "roles.filer"),
    ("roles.filer", "fixture-notes", "roles.filer"),
    ("roles.subagents.Bad Name", {"model": "fixture-small"}, "roles.subagents.Bad Name"),
    ("roles.critic", {"model": "fixture-small"}, "roles.critic"),
    ("profile", "lean", "profile"),
    ("numeric.subagent_rounds", "forty", "numeric.subagent_rounds"),   # editable since 2026-10-13: a non-number
    (None, 1, "key"),
])
def test_a_refused_value_names_its_key_and_writes_nothing(studio, key, value, named):
    _, _, _, call = studio
    _write({"version": 1, "roles": {"verifier": {"model": "fixture-check"}}, "output": {"max_tokens": 50000}})
    before = _file_bytes()
    error = call({"action": "settings_save", "key": key, "value": value}, status=400)
    assert named in error, error
    assert _file_bytes() == before


def test_an_unusable_file_is_reported_and_never_rewritten(studio):
    _, _, _, call = studio
    path = _write({"version": 1, "output": {"max_tokens": 3}})
    before = path.read_bytes()
    view = call({"action": "settings_get"})
    assert view["ok"] is False and "output.max_tokens" in view["error"] and view["sections"] == []
    error = call({"action": "settings_save", "key": "behaviour.vitals", "value": False}, status=400)
    assert "repair" in error
    assert path.read_bytes() == before


def test_secrets_never_reach_the_page(studio, monkeypatch):
    _, server, client, call = studio
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture-value-0001")
    monkeypatch.setattr(PROVIDERS["xai"], "base_url", "https://fixture-user:fixture-pass-0002@api.example/v1")
    _write({"version": 1, "roles": {"summarizer": {"model": "fixture-small", "api_key": "fixture-value-0003",
                                                     "token": "fixture-value-0004"}}})
    reply = client.post("/api/control", headers={"x-dream-token": server.token}, json={"action": "settings_get"})
    text = reply.text
    for secret in ("sk-fixture-value-0001", "fixture-pass-0002", "fixture-user", "fixture-value-0003",
                   "fixture-value-0004", server.token):
        assert secret not in text, secret
    view = reply.json()['result']
    assert 'providers' not in view
    assert not any(key.startswith('roles.') for key in _rows(view))
    assert 'roles.summarizer' in settings.effective()


def test_nonapplicable_role_resolution_remains_available_outside_settings_page(studio):
    app, _, _, call = studio
    app.provider = 'openai'
    _write({'version': 1, 'roles': {'verifier': {'model': 'fixture-check'}}})
    view = call({'action': 'settings_get'})
    row = settings.effective(provider='openai')['roles.verifier']
    assert 'machx only' in row.source and row.value == {'model': 'fixture-check'}
    assert 'roles.verifier' not in _rows(view)
    assert not any('roles.verifier' in warning for warning in view['warnings'])


# --- the tab in a browser -------------------------------------------------------------------------------------

@pytest.fixture
async def settings_page(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_SUBAGENT_ROUNDS", "40")
    _write({"version": 1, "output": {"max_tokens": 50000}})
    app = App(provider="machx", workspace=tmp_path)
    server = StudioServer(EventBus(), session={"workspace": str(tmp_path), "provider": "machx", "model": "fixture"},
                          on_control=app._runtime_control)
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 800, "height": 900}, reduced_motion="reduce")
            page.set_default_timeout(5000)
            await page.route("**/api/accounts", lambda r: r.fulfill(json={"accounts": [], "api_keys": []}))
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            yield page, url.replace("/#", "/?companion=1#"), errors
            await browser.close()
    finally:
        await server.stop()


async def _no_overflow(page):
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.locator(".dc-scroll").evaluate("e => e.scrollWidth <= e.clientWidth")


async def test_settings_tab_renders_sources_edits_round_trip_and_errors_are_inline(settings_page, tmp_path):
    page, url, errors = settings_page
    await page.goto(url)
    await expect(page.locator("#stat")).to_have_text("Ready")
    await more(page, "dream-controls-open")          # Chat shows no bars (DREAM-240/242): Controls is under More
    await page.get_by_role("tab", name="General", exact=True).click()
    panel = page.locator("#dc-settings")
    await expect(panel.get_by_role("heading", name="Output & reasoning")).to_be_visible()
    for title in ("Models & providers", "Roles", "Local engine layout", "Permissions & sandbox", "Media"):
        await expect(panel.get_by_role("heading", name=title, exact=True)).to_have_count(0)

    # Saved value, its source badge, and the restart badge.
    row = panel.locator('[data-key="output.max_tokens"]')
    await expect(row.locator(".dc-source")).to_have_text("Saved")
    await expect(row.locator(".dc-restart")).to_be_visible()
    await expect(row.get_by_label("Max output tokens")).to_have_value("50000")
    # Environment-owned values stay effective but do not create inactive editors.
    await expect(panel.locator('[data-key="numeric.subagent_rounds"]')).to_have_count(0)
    assert settings.effective()['numeric.subagent_rounds'].value == 40

    # Owner 2026-10-13: a DREAM_* number without its variable set is edited here, decimals included.
    penalty = panel.locator('[data-key="numeric.frequency_penalty"]')
    await expect(penalty.get_by_label("Frequency penalty")).to_have_attribute("step", "any")
    await penalty.get_by_label("Frequency penalty").fill("0")
    await penalty.get_by_role("button", name="Save").click()
    await expect(page.locator("#dc-feedback")).to_contain_text("numeric.frequency_penalty")
    assert read_settings()["numeric"]["frequency_penalty"] == "0.0"
    await expect(panel.locator('[data-key="numeric.frequency_penalty"] .dc-source')).to_have_text("Saved")

    # An edit round-trips through the file.
    await row.get_by_label("Max output tokens").fill("60000")
    await row.get_by_role("button", name="Save").click()
    await expect(page.locator("#dc-feedback")).to_contain_text("output.max_tokens")
    assert read_settings()["output"]["max_tokens"] == 60000
    row = panel.locator('[data-key="output.max_tokens"]')
    await expect(row.get_by_label("Max output tokens")).to_have_value("60000")

    # An invalid value: the error sits under the row, names the key, and nothing is written.
    await row.get_by_label("Max output tokens").fill("12")
    await row.get_by_role("button", name="Save").click()
    error = row.locator(".dc-row-error")
    await expect(error).to_contain_text("output.max_tokens")
    assert await error.get_attribute("role") == "alert"
    await expect(row.get_by_label("Max output tokens")).to_have_attribute("aria-invalid", "true")
    await expect(row.get_by_label("Max output tokens")).to_be_focused()
    assert read_settings()["output"]["max_tokens"] == 60000

    # The remaining vitals switch uses the validated writer.
    await panel.locator('[data-section="vitals"] > summary').click()
    vitals = panel.locator('[data-key="behaviour.vitals"]').get_by_role("switch")
    await expect(vitals).to_have_attribute("aria-checked", "true")
    await vitals.click()
    await expect(panel.locator('[data-key="behaviour.vitals"]').get_by_role("switch")).to_have_attribute("aria-checked", "false")
    assert read_settings()["behaviour"]["vitals"] is False
    await expect(panel.locator('[data-key^="roles."]')).to_have_count(0)
    assert 'roles' not in read_settings()

    await _no_overflow(page)
    await page.screenshot(path=str(tmp_path / "settings-tab-800.png"))
    await page.set_viewport_size({"width": 480, "height": 800})
    await _no_overflow(page)
    # Keyboard: End reaches Advanced; Home returns to General.
    await page.get_by_role("tab", name="Advanced", exact=True).focus()
    await page.keyboard.press("End")
    await expect(page.get_by_role("tab", name="Advanced", exact=True)).to_be_focused()
    await page.keyboard.press("Home")
    await expect(page.get_by_role("tab", name="General", exact=True)).to_be_focused()
    assert errors == []


# --- gate round 1 findings ---------------------------------------------------------------------------------------

def test_secrets_are_masked_by_key_and_urls_lose_their_query(studio, monkeypatch):
    _, server, client, call = studio
    monkeypatch.setattr(PROVIDERS["openai"], "base_url", "https://api.example/v1?api_key=fixture-value-0011#frag")
    _write({"version": 1, "roles": {"api_key": "fixture-value-0012",
                                     "summarizer": {"model": "fixture-small", "client_secret": "fixture-value-0013",
                                                    "endpoint": "https://svc.example/v1?sig=fixture-value-0014"}}})
    reply = client.post("/api/control", headers={"x-dream-token": server.token}, json={"action": "settings_get"})
    for secret in ("fixture-value-0011", "fixture-value-0012", "fixture-value-0013", "fixture-value-0014", "frag"):
        assert secret not in reply.text, secret
    view = reply.json()["result"]
    rows = _rows(view)
    assert 'roles.api_key' not in rows and 'providers' not in view
    assert settings_panel._mask('fixture-value-0012', 'roles.api_key') == 'hidden'
    assert settings_panel._mask('https://api.example/v1?api_key=fixture-value-0011#frag', 'endpoint') == 'https://api.example/v1'
    # A key that only looks like a secret word inside it is not masked.
    assert rows["output.max_tokens"]["display"] == "131,072"


def test_an_unusable_file_error_does_not_echo_its_values(studio):
    _, _, _, call = studio
    _write({"version": 1, "roles": {"verifier": {"model": "fixture-model", "provider": "fixture-value-0021"}}})
    view = call({"action": "settings_get"})
    assert view["ok"] is False and "roles.verifier" in view["error"]
    assert "fixture-value-0021" not in json.dumps(view)
    error = call({"action": "settings_save", "key": "behaviour.vitals", "value": False}, status=400)
    assert "fixture-value-0021" not in error and "repair" in error


@pytest.mark.parametrize("value", ["٤٠٠٠٠", "４００００", "40000١"])
def test_non_ascii_digits_are_refused(studio, value):
    _, _, _, call = studio
    error = call({"action": "settings_save", "key": "output.max_tokens", "value": value}, status=400)
    assert "output.max_tokens" in error and "'" not in error
    assert _file_bytes() is None


@pytest.mark.parametrize("key, value", [
    ("output.max_tokens", "lots"), ("roles.subagents.Bad Name", {"model": "x"}),
    ("roles.verifier", {"model": "fixture-check", "provider": "nowhere"}), ("roles.filer", {"model": 7}),
])
def test_inline_errors_are_plain_words(studio, key, value):
    _, _, _, call = studio
    error = call({"action": "settings_save", "key": key, "value": value}, status=400)
    assert key in error and "'" not in error and "Traceback" not in error, error


def test_saved_limit_restart_and_effective_ceiling_survive_hidden_diagnostics(studio, monkeypatch):
    app, _, _, call = studio
    monkeypatch.setattr(config, 'MAX_OUTPUT_TOKENS', 30000)
    _write({'version': 1, 'overrides': {'output_tokens': 200000}, 'output': {'max_tokens': 50000}})
    rows = _rows(call({'action': 'settings_get'}))
    assert rows['output.max_tokens']['restart_label'] == 'Restart Dream'
    assert rows['output.max_tokens']['applies'].startswith('When Dream starts')
    assert rows['output.max_tokens']['value'] == 50000 and 'output.ceiling' not in rows
    def effective():
        provider, model, session = app._settings_session()
        session.setdefault('output.max_tokens', config.MAX_OUTPUT_TOKENS)
        return settings.effective(provider=provider, model=model, session=session)
    assert effective()['output.ceiling'].value == 30000
    result = call({'action': 'settings_save', 'key': 'output.max_tokens', 'value': 60000})
    assert 'restart' in result['applies'].lower() and effective()['output.ceiling'].value == 30000
    monkeypatch.setattr(config, 'MAX_OUTPUT_TOKENS_OVERRIDE', 20000)
    assert effective()['output.ceiling'].value == 20000


def test_retired_role_warnings_do_not_duplicate_role_configuration_in_settings(studio):
    app, _, _, call = studio
    app.provider = 'openai'
    _write({'version': 1, 'roles': {'verifier': {'model': 'fixture-check'}, 'summarizer': {'model': 'fixture-small'}}})
    view = call({'action': 'settings_get'})
    assert not view['warnings']
    effective = settings.effective(provider='openai')
    assert 'not applied' in effective['roles.summarizer'].source
    assert 'machx only' in effective['roles.verifier'].source


def test_main_model_is_resolved_for_commands_and_hidden_from_preferences(studio):
    app, _, _, call = studio
    assert 'roles.main' not in _rows(call({'action': 'settings_get'}))
    provider, model, session = app._settings_session()
    row = settings.effective(provider=provider, model=model, session=session)['roles.main']
    assert row.source == 'session' and row.value == {'provider': 'machx', 'model': None}
