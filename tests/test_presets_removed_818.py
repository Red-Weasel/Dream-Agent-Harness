"""DREAM-818: skill presets are removed from Dream (the owner, 2026-12-01: [feedback]).

A preset narrowed the skills, tool groups, MCP servers and plugins a session started with. The owner's active preset
silently took the computer tools, and seventy others, out of every conversation, while the skill that uses them
stayed listed. What must hold now:

(a) a presets file an earlier Dream left on disk, naming a narrow active preset, changes nothing: the tools, the
    prompt, the skills and the MCP servers are those of a Dream with no such file, nothing is warned about, and the
    file is left as it was;
(b) the presets HTTP routes are gone;
(c) the terminal has no /preset command;
(d) the pages have no preset or profile picker for skills;
(e) the module and its built-in file are gone, and model presets (a different feature) are untouched.

No model, no network."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.util
import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette

import dream
from dream import config, extensions, plugins
from dream.core import system_prompt
from dream.core.backends.openai_compat import _tool_schema
from dream.memory.store import MemoryStore
from dream.skills import loader
from dream.tools import installed_skill_tools as ist, registry
from dream.tools.capability_tools import CAPABILITY_TOOLS
from dream.tools.context import bind_context
from dream.tools.demonstration_tools import DEMONSTRATION_TOOLS
from dream.tools.native import NATIVE_TOOLS

EXTRA = list(NATIVE_TOOLS) + DEMONSTRATION_TOOLS + CAPABILITY_TOOLS      # what the Engine adds
COMPUTER_TOOLS = {"computer_open", "computer_observe", "computer_action", "computer_close"}
# The shape of the owner's file: his active preset, with a few skills and tool groups and nothing else.
NARROW = json.dumps({"active": "Software Development", "presets": {"Software Development": {
    "skills": ["coding"], "tools": ["files"], "mcp": [], "plugins": []}}})
PACKAGE = Path(dream.__file__).parent
STATIC = PACKAGE / "gui" / "static"


def _saved_file() -> Path:
    return config.DATA_DIR / "config" / "presets.json"


def _write(content: str | None) -> None:
    path = _saved_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(content)


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


# ------------------------------------------------------------------------------- (a) a file on disk changes nothing

def _what_a_session_starts_with(tmp_path) -> dict:
    built = registry.build(extra_tools=EXTRA)
    store = MemoryStore(tmp_path / "fixed.db")
    try:
        prompt = str(system_prompt.build_system_prompt(store, "s", workspace=tmp_path))
    finally:
        store.close()
    return {"names": built["names"], "tools": _sha([_tool_schema(t) for t in built["tools"]]), "prompt": prompt,
            "warnings": built["warnings"], "skills": sorted(s.name for s in ist.installed(refresh=True))}


def test_the_tools_prompt_and_skills_are_the_same_whatever_a_presets_file_says(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "_load_custom_tools", lambda: ([], []))
    monkeypatch.setattr(ist, "_CACHE", None)
    runs = {}
    for label, content in (("no file", None), ("narrow active preset", NARROW), ("corrupt", "{not json"),
                           ("wrong shape", "[1, 2]"), ("unknown name", json.dumps({"active": "No such preset"}))):
        _write(content)
        runs[label] = _what_a_session_starts_with(tmp_path)
        if content is not None:
            assert _saved_file().read_text() == content, f"{label}: the file is never rewritten"
    plain = runs["no file"]
    assert all(run == plain for run in runs.values()), {k: v["names"] for k, v in runs.items() if v != plain}
    assert COMPUTER_TOOLS <= set(plain["names"])
    assert {"cron_create", "media_create", "web_search", "agent_start", "sandman_advise", "done"} <= set(plain["names"])
    assert not [w for w in plain["warnings"] if "preset" in w.lower()]
    assert "preset" not in plain["prompt"].lower()
    # the domain skills no narrow preset listed are found like any other
    assert {"coding", "contract-review", "financial-statements", "threat-model"} <= set(plain["skills"])


class _Stop(Exception):
    pass


async def _start_engine(tmp_path, monkeypatch):
    """A real Engine start with the real tool registry, stopped where it would connect to a model."""
    from dream import hooks
    from dream.core import engine as engines
    from dream.core.engine import Engine
    from dream.mcp_client import McpClients
    from dream.media import blender_live
    from dream.tools import context as tool_context

    workspace = tmp_path / "session-ws"
    workspace.mkdir()
    captured = {}

    async def no_hooks(*args, **kwargs):
        return SimpleNamespace(allowed=True, outcomes=[])

    async def no_connection(self, configs):
        captured["mcp"] = [c["name"] for c in configs]
        return [], []

    async def stop_here(self):
        raise _Stop()

    def no_memory(self, embedder=None, reranker=None):
        self.store, self.working, self.tasks = None, None, None

    monkeypatch.setattr(tool_context, "_CTX", tool_context._CTX)      # Engine.start sets it; put it back after
    monkeypatch.setattr(hooks, "run_hooks", no_hooks)
    monkeypatch.setattr(config, "SEMANTIC_MEMORY", False)
    monkeypatch.setattr(config, "MCP_CONFIG_PATH", tmp_path / "no-mcp.json")
    monkeypatch.setattr(config, "CUSTOM_TOOLS_DIR", tmp_path / "no-custom-tools")
    monkeypatch.setattr(engines, "get_browser", lambda: None)
    monkeypatch.setattr(plugins, "load", lambda: ([], []))
    monkeypatch.setattr(plugins, "mcp_servers", lambda: [])
    monkeypatch.setattr(plugins, "tool_dirs", lambda: [])
    monkeypatch.setattr(McpClients, "start", no_connection)
    monkeypatch.setattr(blender_live, "managed_servers",
                        lambda ws: ([{"name": "notes", "command": "never-run", "args": []}], []))
    monkeypatch.setattr(Engine, "_create_backend", stop_here)
    monkeypatch.setattr(Engine, "_open_memory", no_memory)
    monkeypatch.setattr(ist, "_CACHE", None)
    engine = Engine(provider="openai", workspace=workspace)
    with pytest.raises(_Stop):
        await engine.start()
    return engine, captured


async def test_a_session_started_beside_the_owners_file_has_the_computer_tools_and_every_skill(tmp_path, monkeypatch):
    _write(NARROW)
    engine, captured = await _start_engine(tmp_path, monkeypatch)
    names = set(engine.tool_names)
    assert COMPUTER_TOOLS <= names, COMPUTER_TOOLS - names
    assert {"cron_create", "media_create", "web_search", "agent_start", "sandman_advise", "done"} <= names
    assert len(names) > 100, "the whole tool set, not a preset's cut of it"
    # every enabled skill is active in the session, and is what the model's skill tools see
    inventory = ist.inventory()
    enabled = sorted(s.name for s in inventory if loader.enabled(s))
    assert engine.skill_selection.snapshot(inventory)["names"] == enabled
    assert {"coding", "contract-review", "financial-statements", "threat-model"} <= set(enabled)
    with bind_context(engine._tool_context):
        assert sorted(s.name for s in ist.installed()) == enabled
    # the MCP server the preset did not name is started, and nothing calls it excluded
    assert captured["mcp"] == ["notes"]
    status = engine.mcp_status()
    assert "preset" not in status and all("included" not in row and row["state"] != "excluded" for row in status["servers"])
    # nothing is said about the file, and it is left as it was
    assert not [w for w in engine.tool_warnings if "preset" in w.lower()], engine.tool_warnings
    assert not engine.skill_selection.warning
    assert not hasattr(engine, "preset")
    assert _saved_file().read_text() == NARROW
    assert sorted(p.name for p in _saved_file().parent.iterdir()) == ["presets.json"], "no lock or temporary file beside it"


def test_a_plugins_agents_do_not_depend_on_a_presets_file(tmp_path):
    from dream.core import subagents
    from test_plugins import _plugin

    _write(json.dumps({"active": "Mine", "presets": {"Mine": {"plugins": ["other"]}}}))
    _plugin(tmp_path / "plugins", "full", agent=True)
    plugins.load(tmp_path / "plugins")
    assert "greeter" in subagents.local_subagents()
    assert extensions.is_enabled(extensions.extension_id("plugin", "full"))


# --------------------------------------------------------------------------------------------- (b) the HTTP routes

async def test_the_presets_http_routes_are_gone():
    from dream.gui.skill_routes import routes

    class Server:
        def _authorized(self, request):
            return True

    table = routes(Server())
    assert not [route.path for route in table if "preset" in route.path]
    assert {route.path for route in table} == {"/api/skills", "/api/skills/{name}", "/api/skills/{name}/remove",
                                               "/api/skill-selection"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=table)),
                                 base_url="http://testserver") as client:
        assert (await client.get("/api/presets")).status_code == 404
        for body in ({"op": "use", "preset": "Legal"}, {"op": "create", "name": "Mine"},
                     {"op": "save_skills", "preset": "Mine", "names": []}):
            assert (await client.post("/api/presets", json=body)).status_code == 404
    assert not _saved_file().exists()


def test_no_source_file_of_dream_names_the_presets_route():
    hits = [str(path.relative_to(PACKAGE)) for path in PACKAGE.rglob("*")
            if path.suffix in {".py", ".js", ".html", ".css", ".json"} and "vendor" not in path.parts
            and "__pycache__" not in path.parts and "/api/presets" in path.read_text(encoding="utf-8", errors="replace")]
    assert hits == []


# ------------------------------------------------------------------------------------------------ (c) the terminal

def _run_command(command: str) -> str:
    from rich.console import Console
    from dream.tui.app import App

    output = StringIO()
    app = App.__new__(App)
    app.engine = SimpleNamespace(store=None)
    app.renderer = SimpleNamespace(console=Console(file=output, force_terminal=False, width=200),
                                   system=output.write, error=output.write)
    assert asyncio.run(app._command(command)) is False
    return output.getvalue()


def test_the_terminal_has_no_preset_command():
    from dream.tui import terminal_commands
    from dream.tui.app import HELP

    assert "preset" not in terminal_commands.COMMANDS
    assert "/preset" not in HELP and "skill preset" not in HELP.lower()
    assert "/profile [preset]" in HELP, "the context profile's own word stays"
    assert "/preset" not in _run_command("/help")
    for typed in ("/preset", "/preset Legal"):
        assert "unknown command: /preset" in _run_command(typed)
    assert not _saved_file().exists(), "typing it writes nothing"


# --------------------------------------------------------------------------------------------------- (d) the pages

GONE_FROM_THE_PAGES = {
    # the composer's Preset select and its cost line
    "index.html": ('id="preset-pick"', 'id="preset-select"', 'id="preset-cost"', "#preset-pick", "#preset-cost",
                   "Skill preset for new sessions", "loadPresets", "presetFetch", "Manage presets in Skills"),
    "companion.js": ('id="preset-pick"', 'id="preset-select"', 'id="preset-cost"', "Skill preset for new sessions"),
    # the Skills page's profile picker, Apply profile and Save as profile
    "library.js": ("Skill profile", "Choose a saved profile", "Apply profile", "Save as profile", "Save profile",
                   "Profile name", "skills-profile-toolbar", "skills-profile-state", "skills-profile-form",
                   "drawPreset", "presetData", "Use for next session", "saved a startup profile"),
    "library.css": ("skills-profile-toolbar", "skills-profile-state", "skills-profile-form", "library-preset-col",
                    "library-preset-head", "library-cost"),
    # the Factory board's "skill preset for new sessions"
    "deepsleep.js": ("Skill preset for new sessions", "ds-preset-cost", "presetSelect", "usePreset", "loadPresets",
                     "The preset also applies to new sessions"),
    "deepsleep.css": ("ds-preset-pick", "ds-preset-cost"),
    # Settings: the MCP row's preset line and its Include in <preset> button
    "controls.js": ("data-mcp-include", "Include in ", "savedMcpIncluded", "extensionPresets",
                    "Excluded by this session", "Saved preset unavailable", "Preset: "),
    "chat.css": ("#preset-pick",),
    "chat-nested.css": ("#preset-pick",),
    "home.css": ("#preset-pick",),
}


@pytest.mark.parametrize("name", sorted(GONE_FROM_THE_PAGES))
def test_the_pages_have_no_preset_or_profile_picker_for_skills(name):
    text = (STATIC / name).read_text(encoding="utf-8")
    left = [gone for gone in GONE_FROM_THE_PAGES[name] if gone in text]
    assert left == [], (name, left)
    assert "/api/presets" not in text and "dream:presets" not in text


def test_what_the_skills_page_and_the_composer_keep():
    library = (STATIC / "library.js").read_text(encoding="utf-8")
    assert "'All Skills'" in library and "'Active Skills'" in library and "/api/skill-selection" in library
    assert "New sessions start with every enabled skill active." in library
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="read-twice"' in page and 'id="fresh-start"' in page and 'id="perf"' in page


# ------------------------------------------------------------------------------------- (e) the module and its file

def test_the_presets_module_and_its_built_in_file_are_gone():
    assert importlib.util.find_spec("dream.presets") is None
    with pytest.raises(ImportError):
        importlib.import_module("dream.presets")
    assert not (PACKAGE / "presets.py").exists() and not (PACKAGE / "presets.json").exists()
    for module in (registry, ist, system_prompt, plugins):
        assert not hasattr(module, "presets"), module.__name__
    assert not hasattr(system_prompt, "_offers_done")


def test_model_presets_are_a_different_feature_and_are_untouched():
    model_presets = importlib.import_module("dream.local.model_presets")
    assert hasattr(model_presets, "Presets")
