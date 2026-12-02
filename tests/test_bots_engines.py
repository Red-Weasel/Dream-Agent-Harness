"""Bots (DREAM-300, B3): the engines, their readiness and sign-in, the model choices, Dream's apps and the runner's own
settings. Nothing here starts a coding CLI, a model or an MCP server: the local engine is a recording loopback server that
answers /v1/models (and /health), sign-in comes through the injectable seam, and every file lives under tmp_path (the bots
root through the _isolate_bots fixture; mcp.json, plugins/, custom tools, skills and the Codex cache through the fixture
below)."""
from __future__ import annotations

import json
import os
import re
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import dream.config as config
from dream import extensions
from dream.bots import engines as bots_engines
from dream.bots import paths
from dream.bots import settings as bots_settings
from dream.bots import store as bots_store
from dream.bots.engines import CONFIRM, ENGINE_IDS, LABEL, PERMISSIONS, PROVIDER, Engines, apps, sign_in_state
from dream.core.model_catalog import model_efforts
from dream.core.backends.direct import direct_model_choices as model_choices
from dream.extensions import extension_id
from dream.local import machx

SAMPLE = Path(__file__).resolve().parent.parent / "dream" / "bots" / "static" / "bots-sample.js"
NO_LOCAL = dict(serving=lambda: False, loaded=lambda: False, served=lambda: None)
DEFAULTS = bots_settings.DEFAULT["engines"]
EMPTY_LIMITS = {"context_window": None, "max_output_tokens": None}


@pytest.fixture(autouse=True)
def _no_real_files(tmp_path, monkeypatch):
    """model_choices("codex") reads $CODEX_HOME/models_cache.json (dream/core/model_catalog.py:64-66): a tmp home, never
    ~/.codex. Dream's mcp.json, plugins/, custom tools and skill roots move to tmp folders too (plan §7, I10)."""
    from dream.core.signin import store as signin_store
    monkeypatch.setattr(signin_store, "default_store", lambda: signin_store.MemoryStore())
    for key in ("ANTHROPIC_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setattr(config, "MCP_CONFIG_PATH", tmp_path / "mcp.json")
    monkeypatch.setattr(config, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(config, "CUSTOM_TOOLS_DIR", tmp_path / "custom-tools")
    monkeypatch.setenv("DREAM_SKILL_DIRS", str(tmp_path / "skills"))


class Recorder:
    """A loopback 'engine' answering GET /v1/models (and /health) with what the test sets; every requested path is kept."""

    def __init__(self, models: list[dict]):
        self.models, self.health, self.paths = models, {}, []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                recorder.paths.append(self.path)
                body = {"data": recorder.models} if self.path == "/v1/models" else recorder.health if self.path == "/health" else None
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def local_row(engines: Engines) -> dict:
    return next(row for row in engines.engines() if row["id"] == "local")


async def test_local_readiness_uses_only_v1_models(monkeypatch):
    web = Recorder([{"id": "qwen", "status": "ready"}])
    monkeypatch.setattr(machx, "BASE_URL", web.base_url)
    engines = Engines()                                   # the real machx readers, pointed at the recorder
    assert engines.ready("local") == (False, "Local: not checked yet")
    try:
        await engines.refresh()
        assert local_row(engines) == {"id": "local", "label": "Local", "mark": None, "ready": True}
        assert engines.ready("local") == (True, "")
        assert engines.models(DEFAULTS)["local"] == {"signed": True, "choices": [], "model": "qwen", "effort": None,
            **EMPTY_LIMITS, "output_limit_supported": True, "limits": {"context_min": 4096, "context_max": 2_000_000,
                                                                     "output_min": 16, "output_max": 128000}}
        assert set(web.paths) == {"/v1/models"}

        # A supervised layout lists every server; the supervisor's default comes from GET /health (passive, M8).
        web.models, web.health = [{"id": "a", "status": "ready"}, {"id": "b", "status": "ready"}], {"default": "b"}
        await engines.refresh()
        assert engines.models(DEFAULTS)["local"]["model"] == "b"
        assert "/health" in web.paths and set(web.paths) <= {"/v1/models", "/health"}

        web.models, web.health = [{"id": "qwen", "status": "loading"}], {}
        await engines.refresh()
        assert engines.ready("local") == (False, "Local: no model loaded")
        assert local_row(engines) == {"id": "local", "label": "Local", "mark": None, "ready": False, "reason": "Local: no model loaded"}
        assert engines.models(DEFAULTS)["local"]["model"] is None
    finally:
        web.stop()
    await engines.refresh()
    assert engines.ready("local") == (False, "Local: the engine is not running")
    assert set(web.paths) <= {"/v1/models", "/health"}     # never a load endpoint


async def test_cloud_engines_report_sign_in_through_the_seam():
    engines = Engines(**NO_LOCAL)
    for engine in ("claude", "codex", "grok", "gemini"):
        assert engines.ready(engine) == (False, f"{LABEL[engine]}: sign-in not checked")
    await engines.refresh()
    assert [row["id"] for row in engines.engines()] == list(ENGINE_IDS)
    rows = {row["id"]: row for row in engines.engines()}
    assert rows["claude"] == {"id": "claude", "label": "Claude", "mark": "claude", "ready": False,
                              "reason": sign_in_state("claude")["reason"]}
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    assert rows["gemini"]["reason"] == "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."
    assert engines.ready("codex") == (False, "Sign in to ChatGPT in Bots Settings > Models.")
    models = engines.models(DEFAULTS)
    assert models["codex"]["signed"] is False and models["codex"]["account"] == "Not signed in"
    assert not sign_in_state("grok")["signed"] and "Sign in to Grok" in sign_in_state("grok")["reason"]

    # The provider workstream fills the seam in: a signed-in engine is ready and shows its account; a failing check
    # never takes the runner down.
    def seam(engine):
        if engine == "claude":
            return {"signed": True, "account": "Signed in as sam", "reason": ""}
        if engine == "codex":
            return {"signed": False, "account": "Not signed in", "reason": ""}
        if engine == "grok":
            raise RuntimeError("no network")
        return sign_in_state(engine)

    engines = Engines(sign_in=seam, **NO_LOCAL)
    await engines.refresh()
    rows = {row["id"]: row for row in engines.engines()}
    assert rows["claude"] == {"id": "claude", "label": "Claude", "mark": "claude", "ready": True}
    assert engines.ready("claude") == (True, "")
    assert engines.ready("codex") == (False, "Codex: not signed in")
    assert engines.ready("grok") == (False, "Grok: the sign-in check failed (no network)")
    models = engines.models(DEFAULTS)
    assert models["claude"]["signed"] is True and models["claude"]["account"] == "Signed in as sam"
    assert models["grok"]["signed"] is False and models["grok"]["account"] == "Sign-in check failed"
    with pytest.raises(ValueError, match="does not know the engine 'cursor'"):
        engines.ready("cursor")
    # Dream only: no coding CLI is found or run and no CLI login or credential file is read (owner, 2026-10-16).
    source = Path(bots_engines.__file__).read_text(encoding="utf-8")
    assert not re.search(r"cli_discovery|provider_accounts|find_cli|inspect_accounts|subprocess", source)


def test_models_from_the_catalog_and_defaults():
    engines = Engines(**NO_LOCAL)
    models = engines.models(DEFAULTS)
    assert set(models) == set(ENGINE_IDS)
    assert list(models["claude"]) == ["signed", "account", "effort", "model", "choices", "catalog_metadata",
                                       "context_window", "max_output_tokens", "output_limit_supported", "limits"]
    expected = [[c["id"], c["label"], c["efforts"]] for c in model_choices("anthropic")]
    assert models["claude"]["choices"] == expected
    assert models["claude"]["model"] == expected[0][0] and models["claude"]["effort"] is None
    assert models["gemini"]["choices"] == [[c["id"], c["label"], c["efforts"]] for c in model_choices("gemini")]
    assert models["codex"]["choices"] == [[c["id"], c["label"], c["efforts"]] for c in model_choices("codex")]
    assert models["grok"]["choices"][0] == ["grok-4.7", "Grok 4.7", ["low", "medium", "high", "xhigh"]]
    assert models["grok"]["choices"] == [[c["id"], c["label"], c["efforts"]] for c in model_choices("grok")]
    saved = {**DEFAULTS, "claude": {"model": "claude-haiku-4-5-20251001", "effort": "low"}}
    models = engines.models(saved)
    assert models["claude"]["model"] == "claude-haiku-4-5-20251001" and models["claude"]["effort"] == "low"
    assert models["codex"]["model"] == model_choices("codex")[0]["id"]
    assert PROVIDER == bots_store.PROVIDER


async def test_sign_in_cached_ten_seconds():
    clock, checks, probes = [100.0], [], []

    def seam(engine):
        checks.append(engine)
        return sign_in_state(engine)

    def serving():
        probes.append("serving")
        return False

    engines = Engines(sign_in=seam, serving=serving, loaded=lambda: False, served=lambda: None, now=lambda: clock[0])
    await engines.refresh()
    await engines.refresh()
    assert checks == list(bots_engines.CLOUD)      # once across two refreshes within 10 s
    assert probes == ["serving", "serving"]                       # the local probe runs every call
    clock[0] += 9.9
    await engines.refresh()
    assert len(checks) == len(bots_engines.CLOUD)
    clock[0] += 0.2
    await engines.refresh()
    assert len(checks) == 2 * len(bots_engines.CLOUD)
    clock[0] += 3.0
    await engines.refresh(max_age=2.0)
    assert len(checks) == 3 * len(bots_engines.CLOUD) and len(probes) == 5


def test_apps_lists_mcp_servers_plugins_and_skills(tmp_path):
    config.MCP_CONFIG_PATH.write_text(json.dumps({"servers": [
        {"name": "browser", "command": "/opt/tools/browser-mcp", "args": ["--headless"]},
        {"name": "github", "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github", "--read-only", "--org", "x"]}]}))
    notes = config.PLUGINS_DIR / "notes"
    notes.mkdir(parents=True)
    (notes / "plugin.yaml").write_text("name: notes\ndescription: Keeps one note per day\n")
    (notes / "mcp.json").write_text('{"servers": [{"name": "calc", "command": "python", "args": ["-m", "calc"]}]}')
    capture = config.PLUGINS_DIR / "capture"
    (capture / "tools").mkdir(parents=True)
    (capture / "plugin.yaml").write_text("name: capture\ndescription: " + "x" * 200 + "\n")
    (capture / "tools" / "grab.py").write_text("print('hi')\n")
    for name in ("one", "two"):
        skill = tmp_path / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Skill {name}\n---\nDo {name}.\n")
    extensions.set_enabled(extension_id("mcp", "github"), False)

    listing = apps()
    assert [(s["id"], s["about"], s["state"], s["parent"]) for s in listing["servers"]] == [
        ("browser", "browser-mcp", "on", None), ("github", "npx", "off", None), ("calc", "python", "on", "notes")]
    assert all(s["connection"] == "not-tested" for s in listing["servers"])
    assert [s["setting_id"] for s in listing["servers"]] == ["mcp:browser", "mcp:github", "mcp:calc"]
    assert [(p["id"], p["about"], p["review"], p["on"]) for p in listing["plugins"]] == [
        ("capture", "x" * 120, "needs", True), ("notes", "Keeps one note per day", "reviewed", True)]
    assert listing["skills"] == 2

    # Disabled parent servers stay visible so their independent switches remain reachable.
    review = extensions.review_module("tool:plugin/capture/grab")
    extensions.trust_module("tool:plugin/capture/grab", review["sha256"])
    extensions.set_enabled(extension_id("plugin", "notes"), False)
    listing = apps()
    assert [(p["id"], p["review"], p["on"]) for p in listing["plugins"]] == [("capture", "reviewed", True), ("notes", "reviewed", False)]
    assert [s["id"] for s in listing["servers"]] == ["browser", "github", "calc"]
    assert listing["servers"][-1]["state"] == "off" and listing["servers"][-1]["configured"]
    assert listing["servers"][-1]["reason"] == "Enable the parent plugin first."
    assert listing["skills"] == 2
    assert not any(root.is_relative_to(Path.home()) and not root.is_relative_to(tmp_path) for root in config.skill_dirs())


def test_settings_read_save_validate():
    file = paths.runner_settings()
    assert bots_settings.read() == bots_settings.DEFAULT and not file.exists()
    assert bots_settings.DEFAULT == {"version": 1, "style": "clouds", "preferences": bots_settings.PREFERENCES, "engines": {e: {**EMPTY_LIMITS, "model": None, "effort": None} for e in ENGINE_IDS}}

    saved = bots_settings.save({"engines": {"codex": {"model": "gpt-6-astra", "effort": "xhigh"}}, "style": "rings"})
    assert saved["style"] == "rings" and saved["engines"]["codex"] == {**EMPTY_LIMITS, "model": "gpt-6-astra", "effort": "xhigh"}
    assert saved["engines"]["claude"] == {**EMPTY_LIMITS, "model": None, "effort": None}
    assert bots_settings.read() == saved and "problems" not in saved
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert sorted(p.name for p in file.parent.iterdir()) == [".settings.lock", "settings.json"]       # the temp file is gone
    assert bots_settings.save({"engines": {"codex": {"effort": "low"}}})["engines"]["codex"] == {**EMPTY_LIMITS, "model": "gpt-6-astra", "effort": "low"}

    with pytest.raises(ValueError, match="Codex does not take the thinking level 'ultra'"):
        bots_settings.save({"engines": {"codex": {"effort": "ultra"}}})
    with pytest.raises(ValueError, match="Grok does not take the thinking level 'max'"):
        bots_settings.save({"engines": {"grok": {"model": "grok-4.7", "effort": "max"}}})
    with pytest.raises(ValueError, match="Claude does not take the thinking level 'turbo'"):   # an unknown model: the five levels
        bots_settings.save({"engines": {"claude": {"model": "claude-custom", "effort": "turbo"}}})
    with pytest.raises(ValueError, match="clouds or rings"):
        bots_settings.save({"style": "stars"})
    with pytest.raises(ValueError, match="does not know the engine 'cursor'"):
        bots_settings.save({"engines": {"cursor": {"model": "x"}}})
    with pytest.raises(ValueError, match="Claude: the model id"):
        bots_settings.save({"engines": {"claude": {"model": "x" * 257}}})
    with pytest.raises(ValueError, match="Claude: the model id"):
        bots_settings.save({"engines": {"claude": {"model": "bad\x07name"}}})
    with pytest.raises(ValueError, match="'model' and 'effort'"):
        bots_settings.save({"engines": {"claude": {"temperature": 1}}})
    with pytest.raises(ValueError, match="'style' and 'engines'"):
        bots_settings.save({"theme": "dark"})
    assert bots_settings.read()["engines"]["codex"] == {**EMPTY_LIMITS, "model": "gpt-6-astra", "effort": "low"}   # a refused patch changes nothing
    saved = bots_settings.save({"engines": {"local": {"model": "qwen-custom", "effort": "high"}}})      # unknown to the catalog
    assert saved["engines"]["local"] == {**EMPTY_LIMITS, "model": "qwen-custom", "effort": "high"}

    # A damaged file (bad JSON, another version, a bad style, a level that is not text) is reported, not rewritten; the
    # next save refuses to erase it with defaults plus the patch. (A level the catalog no longer takes is not damage: see
    # test_stale_level_is_refit_and_reported_not_a_reset.)
    for damaged in ("{not json", json.dumps({"version": 2, "style": "clouds", "engines": {}}),
                    json.dumps({"version": 1, "style": "stars", "engines": {}}),
                    json.dumps({"version": 1, "style": "clouds", "engines": {"codex": {"effort": 5}}})):
        file.write_text(damaged)
        data = bots_settings.read()
        assert data["problems"] and str(file) in data["problems"][0], damaged
        assert {k: v for k, v in data.items() if k != "problems"} == bots_settings.DEFAULT
        assert file.read_text() == damaged
    assert "Codex: the thinking level 5 is not text" in data["problems"][0]
    with pytest.raises(ValueError, match="repair or restore"):
        bots_settings.save({"style": "rings"})
    assert file.read_text() == damaged


def test_default_model_change_refits_the_effort(tmp_path):
    # The Codex cache narrows a model's levels (model_catalog.py:64-95): three cache entries give models with fewer
    # levels than the five, one with none; a cache-only model carries 'ultra', a level outside the five.
    home = Path(os.environ["CODEX_HOME"])
    home.mkdir()
    levels = lambda *names: [{"effort": n} for n in names]
    (home / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-6-sol", "display_name": "GPT-6-Sol", "visibility": "list", "supported_reasoning_levels": levels("low", "medium", "high")},
        {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna", "visibility": "list", "supported_reasoning_levels": levels("medium", "high")},
        {"slug": "gpt-5.6-terra", "display_name": "GPT-5.6-Terra", "visibility": "list", "supported_reasoning_levels": []},
        {"slug": "gpt-7-nova", "display_name": "GPT-7-Nova", "visibility": "list", "supported_reasoning_levels": levels("high", "xhigh", "max", "ultra")}]}))
    assert model_efforts("codex", "gpt-6-sol") == ["low", "medium", "high"]
    assert model_efforts("codex", "gpt-5.6-terra") == []
    assert model_efforts("codex", "gpt-7-nova") == ["high", "xhigh", "max", "ultra"]

    def codex():
        return bots_settings.read()["engines"]["codex"]

    bots_settings.save({"engines": {"codex": {"model": "gpt-6-astra", "effort": "xhigh"}}})
    bots_settings.save({"engines": {"codex": {"model": "gpt-6-sol"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-6-sol", "effort": "high"}            # xhigh -> the nearest level at or below
    bots_settings.save({"engines": {"codex": {"model": "gpt-6-astra"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-6-astra", "effort": "high"}          # a model that takes the stored level keeps it
    bots_settings.save({"engines": {"codex": {"model": "gpt-custom"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-custom", "effort": "high"}           # an unknown model keeps it, no error
    bots_settings.save({"engines": {"codex": {"model": "gpt-6-astra", "effort": "low"}}})
    bots_settings.save({"engines": {"codex": {"model": "gpt-6-luna"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-6-luna", "effort": "medium"}        # nothing at or below: the model's first level
    bots_settings.save({"engines": {"codex": {"model": "gpt-5.6-terra"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-5.6-terra", "effort": None}         # no levels at all: none
    bots_settings.save({"engines": {"codex": {"model": "gpt-6-sol"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-6-sol", "effort": None}             # None stays None
    with pytest.raises(ValueError, match="Codex does not take the thinking level 'xhigh'"):   # both given: validated as before
        bots_settings.save({"engines": {"codex": {"model": "gpt-6-sol", "effort": "xhigh"}}})
    # A cache-only model's 'ultra' lies outside the five; a switch to a model the catalog does not know fits it to the
    # five ('max'), so the file never holds a level save() itself would refuse for that model.
    bots_settings.save({"engines": {"codex": {"model": "gpt-7-nova", "effort": "ultra"}}})
    bots_settings.save({"engines": {"codex": {"model": "gpt-custom"}}})
    assert codex() == {**EMPTY_LIMITS, "model": "gpt-custom", "effort": "max"}


def test_stale_level_is_refit_and_reported_not_a_reset():
    """A saved thinking level the catalog no longer takes is not damage (review Important 1): `read()` re-fits that one
    level, says so in `problems` and keeps every other setting; the file is untouched until the next save, which keeps
    the rest. The catalog drifts outside Bots' control: the Codex CLI's cache narrows a model's levels, a cache-only
    model's 'ultra' goes away with the cache, a model loses its levels altogether."""
    file = paths.runner_settings()
    home = Path(os.environ["CODEX_HOME"])
    home.mkdir()
    cache = home / "models_cache.json"
    entry = lambda slug, *names: {"slug": slug, "display_name": slug, "visibility": "list",
                                  "supported_reasoning_levels": [{"effort": n} for n in names]}
    saved = bots_settings.save({"style": "rings", "engines": {"codex": {"model": "gpt-6-sol", "effort": "xhigh"},
                                                              "claude": {"model": "claude-haiku-4-5-20251001", "effort": "low"}}})
    before = file.read_bytes()

    # (a) The Codex CLI rewrites its cache on its own schedule: gpt-6-sol now takes low, medium and high only.
    cache.write_text(json.dumps({"models": [entry("gpt-6-sol", "low", "medium", "high")]}))
    assert model_efforts("codex", "gpt-6-sol") == ["low", "medium", "high"]
    data = bots_settings.read()
    assert data == {**saved, "engines": {**saved["engines"], "codex": {**EMPTY_LIMITS, "model": "gpt-6-sol", "effort": "high"}},
                    "problems": ["Codex does not take the thinking level 'xhigh' with gpt-6-sol. "
                                 "Bots uses the level 'high' instead; the next change in Settings saves it."]}
    assert file.read_bytes() == before                                   # read() never writes
    assert bots_settings.read() == data                                  # reported again until something is saved
    saved = bots_settings.save({"engines": {"grok": {"model": "grok-4.7", "effort": "xhigh"}}})   # a change elsewhere
    assert saved == {"version": 1, "style": "rings", "preferences": bots_settings.PREFERENCES, "engines": {
        **DEFAULTS, "codex": {**EMPTY_LIMITS, "model": "gpt-6-sol", "effort": "high"}, "claude": {**EMPTY_LIMITS, "model": "claude-haiku-4-5-20251001", "effort": "low"},
        "grok": {**EMPTY_LIMITS, "model": "grok-4.7", "effort": "xhigh"}}}
    assert bots_settings.read() == saved                                 # the re-fit is on disk; nothing to report

    # (b) A cache-only model saved with 'ultra' loses its cache (no Codex CLI under Dream only): the catalog no longer
    # knows the model, so the five levels apply and 'ultra' fits to 'max'.
    cache.write_text(json.dumps({"models": [entry("gpt-7-nova", "high", "xhigh", "max", "ultra")]}))
    bots_settings.save({"engines": {"codex": {"model": "gpt-7-nova", "effort": "ultra"}}})
    cache.unlink()
    data = bots_settings.read()
    assert data["engines"]["codex"] == {**EMPTY_LIMITS, "model": "gpt-7-nova", "effort": "max"}
    assert data["style"] == "rings" and data["engines"]["grok"] == {**EMPTY_LIMITS, "model": "grok-4.7", "effort": "xhigh"}
    assert data["problems"] == ["Codex does not take the thinking level 'ultra' with gpt-7-nova. "
                                "Bots uses the level 'max' instead; the next change in Settings saves it."]

    # (c) The model is back in the cache with no levels at all: none.
    cache.write_text(json.dumps({"models": [entry("gpt-7-nova")]}))
    data = bots_settings.read()
    assert data["engines"]["codex"] == {**EMPTY_LIMITS, "model": "gpt-7-nova", "effort": None}
    assert data["problems"] == ["Codex does not take the thinking level 'ultra' with gpt-7-nova. "
                                "Bots uses no thinking level instead; the next change in Settings saves it."]

    # The review's own case: a level with no model (the five apply) re-fits too, naming the default model.
    file.write_text(json.dumps({"version": 1, "style": "clouds", "engines": {"codex": {"effort": "ultra"}}}))
    data = bots_settings.read()
    assert data["engines"]["codex"] == {**EMPTY_LIMITS, "model": None, "effort": "max"} and data["style"] == "clouds"
    assert data["problems"] == ["Codex does not take the thinking level 'ultra' with its default model. "
                                "Bots uses the level 'max' instead; the next change in Settings saves it."]


def test_permissions_table_matches_the_sample():
    text = SAMPLE.read_text(encoding="utf-8")
    block = re.search(r"^  const PERMISSIONS = \{\n(.*?)\n  \};$", text, re.M | re.S).group(1)
    parsed = {}
    for line in block.splitlines():
        row = re.fullmatch(r"\s*(\w+): \[(.*)\],", line)
        assert row, line
        triples = re.findall(r"\[('[^']*'|\"[^\"]*\"), ('[^']*'|\"[^\"]*\"), ('[^']*'|\"[^\"]*\")\]", row.group(2))
        parsed[row.group(1)] = [[part[1:-1] for part in triple] for triple in triples]
    assert parsed == PERMISSIONS and list(parsed) == list(PERMISSIONS)
    assert all(parsed[engine] for engine in ENGINE_IDS)
    assert {e: [value for value, _, _ in PERMISSIONS[e]] for e in ENGINE_IDS} == {e: list(bots_store.PERMISSIONS[e]) for e in ENGINE_IDS}
    assert CONFIRM == {(engine, "auto") for engine in ENGINE_IDS}


def test_models_preserve_catalog_provenance_without_changing_choice_tuples(monkeypatch):
    rows = [dict(id="fixture", label="Fixture", efforts=["high"],
                 catalog_source="installed_codex_cache", catalog_freshness="stale",
                 catalog_fetched_at="2026-01-01T00:00:00+00:00", availability_checked=False,
                 catalog_note="Installed Codex CLI cache (stale); not a live account check.",
                 capability_note="Provider defaults; capability metadata unavailable.",
                 private_path="must not be forwarded")]
    monkeypatch.setattr(bots_engines, "model_choices", lambda provider: rows)
    engines = Engines(**NO_LOCAL)
    # Sign-in is not proof of individual model access.
    engines._cloud["codex"].update(signed=True, account="Signed in")
    row = engines.models({"codex": {"model": "fixture"}})["codex"]
    assert row["choices"] == [["fixture", "Fixture", ["high"]]]
    assert row["catalog_metadata"]["fixture"] == {
        key: value for key, value in rows[0].items()
        if key not in {"id", "label", "efforts", "private_path"}}
    assert row["catalog_metadata"]["fixture"]["availability_checked"] is False
    # Unknown configured IDs do not acquire the first suggestion's provenance.
    row = engines.models({"codex": {"model": "custom-model"}})["codex"]
    assert row["model"] == "custom-model"
    assert "custom-model" not in row["catalog_metadata"]
