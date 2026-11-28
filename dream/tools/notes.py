"""Working-memory tools: quick scratch notes for the current task."""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import tool

from .. import config
from ..core import elided_archive
from ..memory import project as projects
from .context import ctx, err, in_thread, ok
from .memory_tools import ALL_PROJECTS_ARG, PROJECT_ARG, read_scope

_NOTE_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string", "description": "A short working note to jot down."}},
    "required": ["text"],
}


@tool(
    "note",
    "Jot a short-term working note for the current task — a running scratchpad. These "
    "are reviewed at session end and durable ones get promoted to long-term memory.",
    _NOTE_SCHEMA,
)
async def note(args: dict[str, Any]) -> dict[str, Any]:
    c = ctx()
    await in_thread(c.working.note, args["text"])
    return ok("noted.")


ELIDED_PREFIX = "[elided "
# DREAM-599: how much of a kept tool result one read_notes call returns, in characters.
_PAGE_CHARS = 12_000


def _whole_number(raw: Any) -> int:
    """`offset` as the model gave it; ValueError for anything that is not a whole number."""
    if isinstance(raw, bool):
        raise ValueError(raw)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str):
        return int(raw.strip())
    raise ValueError(raw)


async def _page_kept_result(c: Any, args: dict[str, Any], query: str) -> dict[str, Any]:
    """DREAM-599: one page of the whole tool result kept for an elided note of THIS session. The note is looked
    up in this session's notes first, as '#<id>' always was, so another session's result cannot be read."""
    if args.get("project") or args.get("all_projects"):
        return err("read_notes: offset reads only this session's kept results. Leave out project and all_projects.")
    if not (query.startswith("#") and query[1:].isdigit()):
        return err("read_notes: offset pages the whole of one removed tool result. Pass it with "
                   "query='#<id>', the note id the result's stub names.")
    try:
        offset = _whole_number(args.get("offset"))
    except (TypeError, ValueError):
        return err("read_notes: offset must be a whole number of characters; 0 is the start of the result.")
    note_id = int(query[1:])
    hits = [n for n in await in_thread(c.working.notes, False) if n["id"] == note_id]
    if not hits:
        return ok(f"No note matches {query!r}.")
    read = getattr(c.working, "read_elided", None)
    whole = await in_thread(read, note_id) if callable(read) else None
    if not whole:
        return ok(f"1 note(s) matching {query!r}:\n\n#{note_id} ({hits[0]['ts']})\n{hits[0]['note']}\n\n"
                  f"(Nothing more than this note is kept for #{note_id}. Whole tool results are kept for "
                  f"{elided_archive.ARCHIVE_KEEP_DAYS} days; if part of one is missing here, do not assume what "
                  "it said: look at the current state, and repeat the call only if it only reads.)")
    if not 0 <= offset < len(whole):
        return err(f"read_notes: offset {offset} is outside the result kept for note #{note_id}, which is "
                   f"{len(whole):,} characters long. Pass an offset from 0 to {len(whole) - 1}.")
    # Well under the result cap, so a page is never cut on its way to the model and no character is skipped.
    end = min(len(whole), offset + max(1_000, min(_PAGE_CHARS, config.TOOL_RESULT_CAP // 2)))
    then = f'Next: read_notes(query="#{note_id}", offset={end}).' if end < len(whole) else "This is the end."
    return ok(f"#{note_id} whole result: characters {offset:,}–{end - 1:,} of {len(whole):,}. {then}\n"
              + whole[offset:end])


@tool(
    "read_notes",
    "Read back this session's working notes. Content that compaction removed from your "
    "context was saved as notes too: pass `query` (words, or a note id like '#12') to "
    "search all notes, elided content included. With '#<id>', `offset` pages the whole "
    "of a removed tool result.",
    {"type": "object", "properties": {
        "query": {"type": "string", "description": "Words to match, or '#<id>' for one note."},
        "limit": {"type": "integer", "description": "Max matches (default 10)."},
        "offset": {"type": "integer",
                   "description": "With '#<id>': the character to read the whole result from (0 = start)."},
        "project": PROJECT_ARG, "all_projects": ALL_PROJECTS_ARG}, "required": []},
)
async def read_notes(args: dict[str, Any]) -> dict[str, Any]:
    c = ctx()
    query = str(args.get("query") or "").strip()
    if args.get("offset") is not None and args.get("offset") != "":
        return await _page_kept_result(c, args, query)
    if args.get("project") or args.get("all_projects"):
        # Other sessions' notes only on request, each with its session and project (DREAM-108).
        try:
            scope, current, _cross = read_scope(args)
            limit = max(1, min(50, int(args.get("limit") or 10)))
        except (TypeError, ValueError) as e:
            return err(f"read_notes: {e}.")
        hits = await in_thread(c.store.project_notes, query, scope, limit)
        if not hits:
            return ok(f"No note matches {query!r} there." if query else "No notes there.")
        lines = [f"{len(hits)} note(s)" + (f" matching {query!r}" if query else "") + ":"]
        for n in hits:
            owner = projects.tag(n.get("project") or "", current, cross=True)
            lines.append(f"\n#{n['id']} ({n['ts']}, session {n['session_id']}){owner}\n{n['note']}")
        return ok("\n".join(lines))
    if query:
        try:
            limit = max(1, min(50, int(args.get("limit") or 10)))
        except (TypeError, ValueError):
            return err("read_notes: limit must be a number.")
        if query.startswith("#") and query[1:].isdigit():
            hits = [n for n in await in_thread(c.working.notes, False) if n["id"] == int(query[1:])]
        else:
            hits = await in_thread(c.working.search, query, limit)
        if not hits:
            return ok(f"No note matches {query!r}.")
        lines = [f"{len(hits)} note(s) matching {query!r}:"]
        for n in hits:
            lines.append(f"\n#{n['id']} ({n['ts']})\n{n['note']}")
        return ok("\n".join(lines))
    notes = await in_thread(c.working.notes, False)
    # DREAM-588: which notes this read returned, for the consolidation that retires exactly those.
    try:
        c.working.last_full_read = [n["id"] for n in notes]
    except Exception:
        pass
    if not notes:
        return ok("No working notes this session.")
    plain = [n for n in notes if not n["note"].startswith(ELIDED_PREFIX)]
    elided = len(notes) - len(plain)
    lines = ["Working notes this session:"] if plain else ["No working notes of your own this session."]
    for n in plain:
        lines.append(f"• {n['note']}")
    if elided:
        lines.append(f"\n({elided} elided item(s) from compaction are saved too — context "
                     f"recovery, not facts to promote; read_notes(query=...) searches them.)")
    return ok("\n".join(lines))
