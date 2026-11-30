"""Reading the skill packages installed on disk.

The counterpart to ``skill_tools``: those four tools are Dream's hands on the skills
it wrote itself, these three are its hands on the ones somebody else authored and
installed. Kept as separate tools rather than overloaded onto ``skill_list`` /
``skill_load`` because the two stores answer different questions — "what have I
learned?" versus "what has been installed for me?" — and a model that conflates them
will patch a skill it does not own.

Discovery happens once per process. The set only changes when files change, and
re-walking a few thousand directory entries on every call would cost more than it
could ever save; ``skill_refresh`` exists for the session where a skill is edited
mid-flight.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from claude_agent_sdk import tool

from .. import config
from ..skills import loader
from .context import bound_context, ctx, err, in_thread, ok

# Discovered once and reused. None = not yet loaded this process.
_CACHE: list[loader.FileSkill] | None = None
_WARNINGS: list[str] = []
_NOTES: list[str] = []   # intended aliases (a plugin copy of a built-in's name): not faults (DREAM-170)

# A search that matches nearly everything is not a search; cap what one call returns
# so a vague query cannot dump the whole index back into context.
FIND_LIMIT = 25


def installed(refresh: bool = False) -> list[loader.FileSkill]:
    """The installed skills, discovering them on first use, narrowed by the session's skill preset (DREAM-170)."""
    try:
        context = ctx()
    except RuntimeError:
        context = None
    if context is not None and context.bot is not None:
        # Never populate or consult the process-wide Dream skill cache for a bot.
        skills = list(context.bot_skills or [])
        if getattr(context.bot, 'captured_skills', None) is not None:
            # Session agents inherit a captured inventory, not an exemption from
            # the owner's current skill/plugin switches.
            skills = [skill for skill in skills if loader.enabled(skill)]
        return skills
    selection = getattr(context, 'skill_selection', None)
    if selection is not None:
        return selection.eligible(inventory(refresh))
    from .. import presets
    preset = presets.session()
    return [s for s in inventory(refresh) if loader.enabled(s) and presets.keeps_skill(s, preset)]


def model_skills(refresh: bool = False) -> list[loader.FileSkill]:
    """Model discovery excludes owner-only procedures, including captured bots.

    Keep installed()/inventory() unchanged for explicit /skill expansion and the
    owner's library. The invocation flag is separate from the extension switch.
    """
    skills = installed(True) if refresh else installed()
    return [skill for skill in skills
            if skill.disable_model_invocation is False and loader.enabled(skill)]


def _model_read(skill: loader.FileSkill, path: str | None = None) -> str:
    # Recheck at the read boundary: a cached lookup is not authorization to invoke.
    if skill.disable_model_invocation is not False:
        return loader.SkillReadFailure(f"[skill '{skill.name}' requires explicit owner invocation]")
    if path is None:
        return loader.load_body(skill)
    return loader.bundled_file(skill, path)


def inventory(refresh: bool = False) -> list[loader.FileSkill]:
    """All packages for settings, including disabled ones; metadata only."""
    global _CACHE, _WARNINGS, _NOTES
    if _CACHE is None or refresh:
        from .. import plugins
        roots = config.skill_dirs()
        # Settings must retain disabled plugin children so they can explain the
        # parent switch. installed() applies the plugin/skill enable settings.
        roots.extend(p.skill_dir for p in plugins.loaded()
                     if p.skill_dir and p.skill_dir not in roots)
        _NOTES = []
        _CACHE, _WARNINGS = loader.discover(roots, aliases=_NOTES)
    return _CACHE


def warnings() -> list[str]:
    """Discovery warnings from the last walk (empty until ``installed()`` runs)."""
    installed()
    return list(_WARNINGS)


def notes() -> list[str]:
    """Intended aliases from the last walk: shown muted, never as a warning."""
    installed()
    return list(_NOTES)


def _has_session_selection() -> bool:
    try:
        return getattr(ctx(), 'skill_selection', None) is not None
    except RuntimeError:
        return False


def index_lines() -> list[str]:
    """Only the small curated index is carried at wake-up; search sees all enabled roots. A skill preset's session
    lists that preset's skills, curated or not (DREAM-170)."""
    from .. import presets
    try:
        explicit = _has_session_selection() or presets.session() is not None
        skills = [skill for skill in model_skills() if skill.curated or explicit]
        cap = None if explicit else 1600   # an explicit selection bounds its own list
        lines, used = [], 0
        for line in loader.index_lines(skills):
            if cap is not None and used + len(line) + 1 > cap:
                break
            lines.append(line)
            used += len(line) + 1
        return lines
    except (OSError, ValueError):
        return []


def description_index(max_chars: int | None = None) -> tuple[list[str], int]:
    """DREAM-258, description mode only: (index lines, how many skills were left out). The same skills
    index_lines() lists -- enabled, in the session's preset, curated unless a preset is on -- each as its name and
    a one-or-two-sentence description from the metadata discovery already read (never the SKILL.md body), bounded
    in characters whatever the preset's size. What is left out stays reachable with skill_find."""
    from .. import presets
    from ..core import discovery
    try:
        preset = presets.session()
        skills = [skill for skill in model_skills() if skill.curated or preset is not None or _has_session_selection()]
    except (OSError, ValueError):
        return [], 0
    lines = [discovery.entry_line(skill.name, skill.description) for skill in skills]
    return discovery.bounded_lines(lines, discovery.SKILL_INDEX_CHARS if max_chars is None else max_chars)


def _by_name(name: str) -> loader.FileSkill | None:
    want = (name or "").strip().lower()
    for s in model_skills():
        if s.name.lower() == want:
            return s
    return None


def _app_skills():
    """DREAM-792: the skills this session's connected apps ship, or None outside a session."""
    try:
        return getattr(ctx(), 'app_skills', None)
    except RuntimeError:
        return None


def _app_skill(name: str):
    """(the session's app skills, the app skill of that name or None). One of Dream's own skills of the same
    name always wins: a plugin's alias is also written plugin:skill, and no app may take its place."""
    registry = _app_skills()
    if registry is None or ':' not in (name or '') or _by_name(name) is not None:
        return registry, None
    return registry, registry.get(name)


def _app_hits(query: str) -> list:
    registry = _app_skills()
    if registry is None:
        return []
    terms = [term for term in (query or '').lower().split() if term]
    return [skill for skill in registry.listing()
            if all(term in (skill.full_name + ' ' + skill.description).lower() for term in terms)]


async def _app_read(registry, skill, path: str | None = None) -> dict[str, Any]:
    """Hand one of an app's skills (or one of its files) to the model: allowed by the owner, verified as read."""
    from dataclasses import replace
    from .. import mcp_skills
    protected, grant = registry.remembered(skill)
    using_cached_yes = grant is None and not protected and skill.remote and registry.allowed(skill)
    if grant is None and (protected or not registry.allowed(skill)):
        # A remote app's skill: the owner is asked about THIS skill, here, by the session that wants it. His
        # yes is never read out of an approval of anything else, and where nobody can be asked there is none.
        ask = getattr(bound_context() or ctx(), 'ask_app_skill', None)
        prompt_skill = skill if protected or skill.persistent_identity is None else replace(skill, persistent_identity=None)
        answer = await ask(prompt_skill) if callable(ask) and registry.asks else None
        if answer is None:
            return err(mcp_skills.NOT_ALLOWED.format(name=skill.full_name, app=skill.app,
                                                     why="nobody can be asked in this run"))
        if not answer:
            return err(mcp_skills.NOT_ALLOWED.format(name=skill.full_name, app=skill.app, why="he said no"))
        if not protected:
            registry.allow(skill)
    try:
        text = await (registry.open(skill) if path is None else registry.read(skill, path))
    except mcp_skills.SkillRefused as refused:
        what = f"Skill '{skill.full_name}'" if path is None else f"'{path}' of skill '{skill.full_name}'"
        return err(f"{what} was not opened: {refused}.")
    # No positive cache, and do not release fetched bytes if revocation (or replacement) won the race.
    if ((grant is not None and registry.remembered(skill)[1] != grant)
            or (using_cached_yes and registry.remembered(skill)[0])):
        return err(f"Skill '{skill.full_name}' was not opened: its approval changed while reading. "
                   "Ask the owner before reading it again.")
    return ok(text)


async def find_file_skills(query: str) -> list[loader.FileSkill]:
    """One enabled, session-scoped matcher for both search entry points."""
    return await in_thread(loader.find, model_skills(), query)


_FIND_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "Words to match against skill names and descriptions. All "
            "terms must appear. Blank lists everything.",
        }
    },
    "required": [],
}


@tool(
    "skill_find",
    "Search enabled Dream skills by keyword, including explicitly opted-in external "
    "catalogs. Only curated names are in the wake context. Use skill_open for full "
    "instructions; skill_file reads supporting references. Also reports matching configured MCP servers "
    "and their session availability. A missing skill match is not an installation audit. Learned memory skills use skill_list.",
    _FIND_SCHEMA,
)
async def skill_find(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "")
    hits = await find_file_skills(query)
    capability_note = ''
    context = bound_context()
    lookup = getattr(context, 'capability_lookup', None)
    if callable(lookup):
        status = lookup(query)
        # Do not expose a borrowed owner's inventory in another bound session.
        if status.get('session_id') == context.session_id:
            rows = status.get('servers', [])[:12]
            if rows:
                capability_note = '\nMatching configured MCP capabilities (separate from skills):\n' + '\n'.join(
                    f"- {row['name']}: {row['state']}; {row['available_count']} tools available. {row['reason']}"
                    for row in rows)
    app_hits = _app_hits(query)
    app_note = ''
    if app_hits:
        app_note = ("\nSkills shipped by connected apps (skill_open the full app:skill name):\n"
                    + "\n".join(f"• {s.index_line}  [app: {s.app}]" for s in app_hits[:FIND_LIMIT])
                    + ("" if len(app_hits) <= FIND_LIMIT else f"\n…and {len(app_hits) - FIND_LIMIT} more — narrow the query."))
    if not hits:
        return ok((f"No installed skill matches '{query}'." if app_hits else f"No enabled skill matches '{query}'.")
                  + app_note + capability_note)
    shown = hits[:FIND_LIMIT]
    body = "\n".join(f"• {s.index_line}  [{s.source}]" for s in shown)
    more = "" if len(hits) <= FIND_LIMIT else f"\n…and {len(hits) - FIND_LIMIT} more — narrow the query."
    return ok(f"{len(hits)} installed skill(s) — skill_open a name for the full text:\n{body}{more}" + app_note + capability_note)


_OPEN_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "Exact skill name, as shown in the index."}
    },
    "required": ["name"],
}


@tool(
    "skill_open",
    "Read an installed skill in full — its whole SKILL.md, plus a list of the "
    "reference and script files bundled with it. Do this before following one: the "
    "index line only says WHEN a skill applies, never how. Files it lists are "
    "fetched separately with skill_file, so nothing is spent on detail you don't need.",
    _OPEN_SCHEMA,
)
async def skill_open(args: dict[str, Any]) -> dict[str, Any]:
    name = str(args.get("name") or "")
    registry, app_skill = _app_skill(name)
    if app_skill is not None:
        return await _app_read(registry, app_skill)
    skill = _by_name(name)
    if skill is None:
        near = await in_thread(loader.find, model_skills(), name)
        hint = ("\nDid you mean: " + ", ".join(s.name for s in near[:5])) if near else ""
        return err(f"No installed skill named '{name}'. Use skill_find to search.{hint}")
    body = await in_thread(_model_read, skill)
    if isinstance(body, loader.SkillReadFailure):
        return err(body)
    return ok(f"Skill '{skill.name}' (installed, from {skill.source}):\n{directory_line(skill, _workspace())}\n\n{body}")


def _workspace():
    try:
        return ctx().workspace
    except RuntimeError:          # no live session (standalone caller)
        return None


def directory_line(skill: loader.FileSkill, workspace) -> str:
    """DREAM-101/105: say where the skill lives AND how the model reaches it. A plugin skill's `<SKILL_DIR>/script` in an
    installed skills' script folder (dream.core.skill_runtime) runs with run_bash as written; any other folder outside
    the workspace is read through skill_file. Since 2026-10-11 run_bash has no sandbox, so the line claims none."""
    from ..core import skill_runtime

    root = skill.root.resolve()
    inside = False
    if workspace is not None:
        try:
            root.relative_to(Path(workspace).resolve())
            inside = True
        except ValueError:
            inside = False
    if workspace is None or inside:
        return f"Directory: {root}"
    if any(root.is_relative_to(r) for r in skill_runtime.script_roots()):
        return (f"Directory: {root} -- readable by run_bash: run its scripts with run_bash as written, using "
                f"this path for <SKILL_DIR> (never edit it; write in the workspace).")
    return (f"Directory: {root} -- outside the workspace and not a script folder. "
            f"Read bundled files with skill_file(name=\"{skill.name}\", path=...). Do not try to cd or ls there.")


_FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "The skill the file belongs to."},
        "path": {
            "type": "string",
            "description": "Path relative to the skill's own directory, exactly as "
            "listed by skill_open (e.g. 'references/materialization.md').",
        },
    },
    "required": ["name", "path"],
}


@tool(
    "skill_file",
    "Read one file bundled with an installed skill — a reference doc it links to, or "
    "a script it ships. Paths are relative to the skill's own directory and cannot "
    "reach outside it. Use this when a skill you opened points at supporting material "
    "you actually need, rather than reading the whole bundle up front.",
    _FILE_SCHEMA,
)
async def skill_file(args: dict[str, Any]) -> dict[str, Any]:
    name, path = str(args.get("name") or ""), str(args.get("path") or "")
    registry, app_skill = _app_skill(name)
    if app_skill is not None:
        return await _app_read(registry, app_skill, path)
    skill = _by_name(name)
    if skill is None:
        return err(f"No installed skill named '{name}'. Use skill_find to search.")
    text = await in_thread(_model_read, skill, path)
    # Distinguish read failures from valid bracketed content such as JSON arrays.
    if isinstance(text, loader.SkillReadFailure):
        return err(text)
    return ok(f"{skill.name}/{path}:\n\n{text}")


_REFRESH_SCHEMA = {"type": "object", "properties": {}, "required": []}


@tool(
    "skill_refresh",
    "Re-scan the skill directories. Only needed when a skill was added or edited "
    "during this session — the set is otherwise read once and cached.",
    _REFRESH_SCHEMA,
)
async def skill_refresh(args: dict[str, Any]) -> dict[str, Any]:
    found = await in_thread(model_skills, True)
    note = f"\n{len(_WARNINGS)} warning(s): " + "; ".join(_WARNINGS[:5]) if _WARNINGS else ""
    return ok(f"Re-scanned: {len(found)} installed skills.{note}")


INSTALLED_SKILL_TOOLS = [skill_find, skill_open, skill_file, skill_refresh]
