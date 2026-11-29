"""Explicit per-Engine bot services for the shared Bots host.

Ordinary Dream startup imports global memory, plugins and standing instructions.
Bots deliberately assemble only their own storage, files, tools and approved apps.
No process environment or global configuration is changed here.
"""
from __future__ import annotations

import json
from dataclasses import replace

from ..memory.store import MemoryStore
from ..memory.tasks import TaskStore
from ..memory.working import WorkingMemory
from ..tools.context import ToolContext, bind_context
from ..web.browser import Browser
from .action_receipts import wrap_action_receipt


def bot_skills(bot):
    """Read only this bot's enabled Markdown packages, without global caches."""
    from ..skills.loader import discover
    if bot.captured_skills is not None:
        from ..skills.loader import enabled
        return [skill for skill in bot.captured_skills if enabled(skill)], []
    root = bot.home / "skills"
    if root.is_symlink():
        return [], ["The bot's skills folder must not be a symbolic link."]
    metadata = bot.home / ".state" / "skills.json"
    try:
        rows = json.loads(metadata.read_text())
    except FileNotFoundError:
        rows = None
    except (OSError, ValueError):
        return [], ["The bot's skill settings could not be read; no skills were loaded."]
    configured = {row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)} if isinstance(rows, list) else None
    roots = [entry for entry in root.iterdir() if entry.is_dir() and not entry.is_symlink()
             and not (entry / "SKILL.md").is_symlink()
             and (configured is None or configured.get(entry.name, {}).get("on", False))] if root.is_dir() else []
    skills, warnings = discover(roots)
    selected = []
    for skill in skills:
        if not skill.root.resolve().is_relative_to(root.resolve()):
            continue
        row = configured.get(skill.root.name, {}) if configured is not None else {}
        selected.append(replace(skill, name=row.get("name") or skill.name))
    return selected, warnings


def selected_mcp_configs(record, bot_mode=None):
    """A bot's allow-list intersects global server and owning-plugin switches."""
    if not record.apps:
        return [], []
    from .. import config, extensions, plugins
    if bot_mode is not None and bot_mode.captured_mcp_configs is not None:
        if bot_mode.session_valid is not None and not bot_mode.session_valid():
            return [], ["Parent session changed; captured apps are unavailable."]
        return extensions.filter_mcp_configs([
            cfg for cfg in bot_mode.captured_mcp_configs if cfg['name'] in record.apps]), []
    from ..mcp_client import load_config
    configs, warnings = load_config(config.MCP_CONFIG_PATH)
    plugins.load()
    configs = extensions.filter_mcp_configs([*configs, *plugins.mcp_servers()])
    selected, seen = [], set()
    for row in configs:
        if row["name"] not in record.apps:
            continue
        if row["name"] in seen:
            warnings.append(f"Duplicate app name {row['name']}; only the first configured server was selected.")
            continue
        seen.add(row["name"])
        selected.append(row)
    return selected, warnings


def mcp_tool_allowed(bot, name):
    """Disabled or revoked app tools cannot run from a cached model tool list."""
    if "__" not in name:
        return True
    from .store import BotStore
    record = BotStore(bot.root).get(bot.home.name)
    configs, _ = selected_mcp_configs(record, bot)
    return name.split("__", 1)[0] in {row["name"] for row in configs}


def open_bot_memory(engine) -> None:
    state = engine.bot.home / ".state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine.store = MemoryStore(state / "runtime.db")
    engine.store.project = engine.project
    engine.store.start_session(engine.session_id)
    engine.tasks = TaskStore(engine.store)
    engine.working = WorkingMemory(engine.store, engine.session_id, log_dir=state / "sessions")
    engine.working.sweep_elided()      # DREAM-614: kept tool results past their keep time go, in the background


async def start_bot_engine(engine) -> None:
    from ..core.execution import probe_sandbox
    from ..mcp_client import McpClients
    from ..tools import bot_tools, installed_skill_tools, media_tools, notes, vision, web, widgets
    from ..tools.native import NATIVE_TOOLS
    from .store import BotStore
    from .computer_policy import engine_policy

    engine._bot_computer_policy = engine_policy(engine)
    protected = engine._bot_computer_policy['mode'] == 'protected'
    if protected and (engine.provider.kind != 'openai' or getattr(engine, '_bot_computer', None) is None):
        raise ValueError('Protected browser requires the shared Bots host and a direct provider transport.')
    limits = configure_bot_limits(engine)
    engine.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    open_bot_memory(engine)
    engine.browser = Browser()
    skills, warnings = ([], []) if protected else bot_skills(engine.bot)
    engine._tool_context = ToolContext(
        engine.store, engine.working, engine.browser, engine.session_id,
        workspace=engine.workspace, multimodal=engine.provider.multimodal,
        emit=engine.emit, tasks=engine.tasks, mode_getter=engine._mode_getter,
        bot=engine.bot, bot_send=engine._bot_send, bot_question=engine._bot_question, bot_skills=skills,
        bot_computer=getattr(engine, "_bot_computer", None),
    )
    if not protected:
        engine.execution_capability = await probe_sandbox(engine.execution_scope)
    # DREAM-792: a Bot uses the skills its apps ship, but is never the one to ask the owner about a remote app's
    # skill; one he has not allowed yet is refused there with the way to allow it.
    engine._mcp = McpClients()
    if getattr(engine._mcp, "skills", None) is not None:
        engine._mcp.skills.asks = False
    engine._tool_context.program_executor = engine._execute_tool_program
    # Apps are selected by exact server id. Reading the shared catalog is allowed;
    # importing global Python plugins or starting unselected servers is not.
    if protected:
        from .computer_tools import computer_open, computer_browser
        config_warnings, mcp_warnings = [], []
        tools = [computer_open, computer_browser, widgets.ask_user_input]
        warnings.append('Protected browser: limited page controls only. Host software and other full-access bots remain trusted.')
    else:
        from ..tools.program_tools import PROGRAM_TOOLS
        record = BotStore(engine.bot.root).get(engine.bot.home.name)
        configs, config_warnings = selected_mcp_configs(record, engine.bot)
        mcp_tools, mcp_warnings = await engine._mcp.start(configs)
        engine._tool_context.app_skills = getattr(engine._mcp, "skills", None)
        if getattr(engine._mcp, "servers", None) and hasattr(engine._mcp, "helper_tools"):
            mcp_tools = [*mcp_tools, *engine._mcp.helper_tools()]     # DREAM-793: answer an app, follow its task
        tools = [*NATIVE_TOOLS, *bot_tools.BOT_TOOLS, *PROGRAM_TOOLS, notes.note, notes.read_notes,
             web.web_search, web.browse, widgets.ask_user_input,
             installed_skill_tools.skill_find, installed_skill_tools.skill_open,
             installed_skill_tools.skill_file,
             *[tool for tool in media_tools.MEDIA_TOOLS if tool.name == "media_read"], *mcp_tools]
    if engine.provider.multimodal and not protected:
        tools.append(vision.view_image)
    if engine._tool_context.bot_computer is not None and not protected:
        from .computer_tools import COMPUTER_TOOLS
        tools.extend(COMPUTER_TOOLS)
    # DREAM-780: tools the owner switched off for this saved agent are not offered to it at all (BotMode.refuse
    # still refuses a call that reaches one another way).
    denied = getattr(engine.bot, 'denied_tools', frozenset())
    if denied:
        tools = [tool for tool in tools if tool.name not in denied]
    # Scoped native tools do not run the global custom-tool/preset loader. Wrapping
    # still binds Engine authorization, execution and ToolContext for every call.
    engine._built_tools = {"tools": [engine._wrap_tool(wrap_action_receipt(engine, tool)) for tool in tools],
                           "server": None, "exempt_tool_ids": [], "custom_names": [],
                           "warnings": warnings + config_warnings + mcp_warnings}
    engine.tool_names = [tool.name for tool in tools]
    engine.tool_warnings = list(engine._built_tools["warnings"])
    engine._session_tools = {tool.name: tool for tool in engine._built_tools["tools"]}
    with bind_context(engine._tool_context):
        engine.backend = await engine._create_backend()
        if any(value is not None for value in limits.values()):
            engine.backend.set_request_limits(**limits)
        await engine.backend.connect()
    # Only complete text exchanges cross provider boundaries. Tool actions are
    # never replayed merely because the host restarted or the model changed.
    engine.backend.messages.extend(
        {"role": row["role"], "content": row["content"]}
        for row in engine._bot_history
        if row.get("role") in {"user", "assistant"} and isinstance(row.get("content"), str)
    )
    engine._adopt_server_vision()
    engine._started = engine._backend_available = True


def configure_bot_limits(engine) -> dict:
    """Host-selected limits belong to this engine, never the global profile/settings."""
    from .engines import PROVIDER
    from .settings import _limits
    saved = getattr(engine, "_bot_limits", {})
    limits = {key: saved.get(key) for key in ("context_window", "max_output_tokens")}
    provider = next((key for key, value in PROVIDER.items() if value == engine.provider.key), None)
    if provider is None:
        raise ValueError("Unknown bot provider for request limits.")
    if provider == 'copilot':
        from ..core.copilot_catalog import catalog
        card = catalog.card(engine.model)
        if engine.effort is not None and engine.effort not in card['efforts']:
            raise ValueError('The selected Copilot model does not support that thinking level.')
        engine.profile = replace(engine.profile,
            context_limit=min(engine.profile.context_limit or card['context_window'], card['context_window']),
            output_tokens=min(engine.profile.output_tokens, card['max_output']))
    _limits(provider, {**limits, "model": engine.model, "effort": engine.effort})
    overrides = {target: limits[key] for key, target in
                 (("context_window", "context_limit"), ("max_output_tokens", "output_tokens"))
                 if limits[key] is not None}
    if overrides:
        engine.profile = replace(engine.profile, **overrides)
    return limits
