"""Project tools: the plan, the title, the template, and the design-system assets.

- `update_todos` is the local path's plan tool: a full-replace checklist the plan
  panel renders (the Claude path's TodoWrite feeds the same panel).
- `set_project_title` names the session, for `/export library` and Studio.
- `save_as_template` files the workspace into the Library's templates folder.
- `register_assets` / `unregister_assets` keep the design-system manifest: which
  files are versions of which named asset, with a review status and a group.
  Each registered file is also filed in the Library under /design-system/<Group>/,
  so a version survives the workspace; the manifest itself is a Library file
  (/design-system/manifest.json) that Studio's Design System tab reads.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import stat
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool

from ..core import plan_store
from .context import ctx, err, in_thread, ok
from .library_tools import library

STATUSES = ("needs-review", "approved", "changes-requested")
GROUPS = ("Type", "Colors", "Spacing", "Components", "Brand")
MANIFEST_FOLDER = "/design-system"
MANIFEST_NAME = "manifest.json"
TEMPLATE_FOLDER = "/templates"
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}
_TEMPLATE_MAX_BYTES = 50 * 1024 * 1024

def project_title() -> str:
    """The current tool session's title; each Engine owns its ToolContext."""
    return ctx().project_title


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "untitled"


# --- update_todos ---------------------------------------------------------------------


@tool(
    "update_todos",
    "Track your task list. Use this whenever you have more than one discrete task, or a "
    "long-running or multi-step task. Call it early to lay out your plan, then again as "
    "you complete, add, or remove tasks. Each call sends the COMPLETE current list — it "
    "fully replaces the previous state. Shown in the plan panel; call your next tool "
    "right after it, it never blocks.",
    {
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string", "description": "Task description"},
                                   "completed": {"type": "boolean"}},
                    "required": ["name", "completed"],
                },
            },
        },
        "required": ["todos"],
    },
)
async def update_todos(args: dict[str, Any]) -> dict[str, Any]:
    todos = args.get("todos")
    if not isinstance(todos, list):
        return err("update_todos needs a 'todos' list of {name, completed}.")
    names: list[tuple[str, bool]] = []
    for i, t in enumerate(todos):
        if not isinstance(t, dict) or not str(t.get("name") or "").strip():
            return err(f"todos[{i}] needs a non-empty 'name'.")
        names.append((str(t["name"]).strip(), bool(t.get("completed"))))
    if not names:
        return ok("Plan cleared.")
    done = sum(1 for _, c in names if c)
    lines = [f"{'✓' if c else '·'} {n}" for n, c in names]
    return ok(f"Plan: {len(names)} task(s), {done} done.\n" + "\n".join(lines))


# --- update_plan -------------------------------------------------------------------------
# The project's phased plan (owner design, DREAM-083): a visible PLAN.md in the workspace
# and a panel beside the chat, with ● done / ◐ in progress / ○ not started. A phase that
# turns done carries a summary, and the backend compacts the conversation at that
# boundary so the next phase starts lean -- PLAN.md is what carries over.

PHASE_DONE = "Phase complete:"
_STATUSES = ("pending", "in_progress", "done")
_MARK = {"done": "●", "in_progress": "◐", "pending": "○"}
_LAST_PLAN: dict[str, dict[str, str]] = {}   # workspace -> phase name -> status last written
_LAST_PLAN_EVENT: dict[str, dict] = {}       # plan file -> the plan event last shown (a gate's verdict re-shows it)
# DREAM-123: facts learned the hard way (an environment limit, a tool quirk, a convention) kept in PLAN.md's
# "## Lessons" section, which a compaction, a Fresh start and /resume carry to the model verbatim.
LESSONS_HEADING = "## Lessons"
LESSONS_MAX = 12        # lessons kept; the newest (last) win
LESSON_CHARS = 200      # one lesson, clipped
_PLAN_MAX_BYTES = 1024 * 1024


@contextmanager
def _plan_directory(path: Path):
    """Pin every directory component without following links, including parents.

    ToolContext supplies a path, not a boot-time inode: this establishes identity
    at transaction entry, not at session creation. Subsequent renames cannot
    redirect descriptor-relative reads or replacement to another directory.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parts = Path(os.path.abspath(path)).parts
    fd = os.open(parts[0], flags)
    try:
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _plan_signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink, info.st_mode, info.st_uid, info.st_gid)


def _plan_stat(directory: int, name: str):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("Plan must be a regular file with no symbolic or hard links")
    return info


def _read_plan_at(directory: int, name: str):
    before = _plan_stat(directory, name)
    if before is None:
        return "", None
    if before.st_size > _PLAN_MAX_BYTES:
        raise OSError("Plan exceeds the 1 MiB limit")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    try:
        if _plan_signature(os.fstat(fd)) != _plan_signature(before):
            raise OSError("Plan changed while opening; retry the update")
        chunks, total = [], 0
        while total <= _PLAN_MAX_BYTES:
            chunk = os.read(fd, min(65536, _PLAN_MAX_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _PLAN_MAX_BYTES:
            raise OSError("Plan exceeds the 1 MiB limit")
        if _plan_signature(os.fstat(fd)) != _plan_signature(before):
            raise OSError("Plan changed while reading; retry the update")
        return b"".join(chunks).decode("utf-8", errors="replace"), before
    finally:
        os.close(fd)


def read_plan(path: Path) -> str:
    """Bounded plan snapshot; unsafe paths raise OSError, missing plans are empty."""
    with _plan_directory(path.parent) as directory:
        return _read_plan_at(directory, path.name)[0]


def plan_lessons(path: Path) -> list[str]:
    """The lessons in PLAN.md's "## Lessons" section (its "- " lines, up to the next heading), clipped and capped;
    [] when the file or the section is missing."""
    try:
        text = read_plan(path)
    except OSError:
        return []
    return _lessons_from_text(text)


def _lessons_from_text(text: str) -> list[str]:
    lessons: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("#"):
            inside = line.strip() == LESSONS_HEADING
        elif inside and line.startswith("- ") and line[2:].strip():
            lessons.append(_clip_lesson(line[2:]))
    return lessons[-LESSONS_MAX:]


def _save_plan(path: Path, title: str, phases: list, lessons: list | None, gates: dict | None = None):
    import fcntl

    with _plan_directory(path.parent) as directory:
        # Directory locks survive atomic file replacement. Contending Dream
        # writers fail promptly and can retry; never wait indefinitely on a lock.
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        text, before = _read_plan_at(directory, path.name)
        if lessons is None:
            lessons = _lessons_from_text(text)
        key = str(path.parent)
        prev = _LAST_PLAN.get(key, {})
        newly_done = [p["name"] for p in phases if p["status"] == "done" and prev
                      and prev.get(p["name"]) != "done"]
        missing = [p["name"] for p in phases if p["name"] in newly_done and not p["summary"]]
        if missing:
            raise ValueError(f"Give phase {missing[0]!r} a summary before marking it done; "
                             "the summary is what carries over. Call update_plan again with it.")
        content = _plan_markdown(title, phases, lessons, gates).encode("utf-8")
        if len(content) > _PLAN_MAX_BYTES:
            raise OSError("Plan exceeds the 1 MiB limit")
        temporary = f".PLAN-{secrets.token_hex(16)}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                if before is not None:
                    os.fchown(stream.fileno(), before.st_uid, before.st_gid)
                    os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode) & 0o777)
                os.fsync(stream.fileno())
            # Detect uncoordinated edits up to this check. POSIX rename is not
            # compare-and-swap: external writers that ignore flock can still
            # race the final replacement, which never follows their target.
            current = _plan_stat(directory, path.name)
            if (None if current is None else _plan_signature(current)) != (
                    None if before is None else _plan_signature(before)):
                raise OSError("Plan changed before saving; retry the update")
            # Check the displayed workspace still names our pinned directory.
            with _plan_directory(path.parent) as current_directory:
                pinned, current_root = os.fstat(directory), os.fstat(current_directory)
                if (current_root.st_dev, current_root.st_ino) != (pinned.st_dev, pinned.st_ino):
                    raise OSError("Workspace changed before saving; retry the update")
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            _LAST_PLAN[key] = {p["name"]: p["status"] for p in phases}
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
        return lessons, newly_done


def _clip_lesson(text: str) -> str:
    one = " ".join(text.split())
    return one if len(one) <= LESSON_CHARS else one[: LESSON_CHARS - 1].rstrip() + "…"


def _plan_markdown(title: str, phases: list[dict[str, Any]], lessons: list[str] = (),
                   gates: dict | None = None) -> str:
    """`gates`: a gated plan's rows by phase name (core/build_pipeline); each phase then shows its acceptance
    checks and where its gate stands. None or {} leaves the file exactly as an ungated plan's."""
    from datetime import datetime
    lines = [f"# Plan{': ' + title if title else ''}", "",
             f"Status: ● done · ◐ in progress · ○ not started — updated {datetime.now():%Y-%m-%d %H:%M} by Dream", ""]
    if gates:
        lines += ["Gated build: a phase is done only after a verifier passes its acceptance checks.", ""]
    if lessons:
        lines += [LESSONS_HEADING, *(f"- {lesson}" for lesson in lessons), ""]
    for i, phase in enumerate(phases, 1):
        lines.append(f"## {_MARK[phase['status']]} {i}. {phase['name']}")
        lines.extend(f"- {_MARK[s['status']]} {s['name']}" for s in phase["steps"])
        if gates:
            from ..core import build_pipeline
            lines.extend(build_pipeline.gate_lines(gates.get(phase["name"])))
        if phase.get("summary"):
            lines.append(f"\n> **Summary:** {phase['summary']}")
        lines.append("")
    return "\n".join(lines)


# DREAM-467: a local model often names a plan phase with a near-miss status ("todo", "complete") or gives a
# phase as a plain string. update_plan normalizes these instead of failing the whole call; the schema is kept
# permissive so the normalizing handler -- not JSON-schema validation -- decides.
_STATUS_ALIASES = {
    "": "pending", "todo": "pending", "to-do": "pending", "to do": "pending", "not started": "pending",
    "not_started": "pending", "notstarted": "pending", "new": "pending", "open": "pending", "backlog": "pending",
    "queued": "pending", "planned": "pending", "pending": "pending",
    "in_progress": "in_progress", "in progress": "in_progress", "in-progress": "in_progress",
    "inprogress": "in_progress", "doing": "in_progress", "active": "in_progress", "started": "in_progress",
    "working": "in_progress", "wip": "in_progress", "current": "in_progress", "ongoing": "in_progress",
    "done": "done", "complete": "done", "completed": "done", "finished": "done", "closed": "done",
    "resolved": "done",
}


def _norm_status(value: Any) -> str:
    key = str(value or "").strip().lower()
    return _STATUS_ALIASES.get(key, key if key in _STATUSES else "pending")


@tool(
    "update_plan",
    "Keep the project's phased plan in PLAN.md (workspace) and the plan panel. Call it first for any "
    "multi-step build, then whenever a step changes; each call sends the COMPLETE plan. Status: "
    "pending | in_progress | done. A phase marked done needs a `summary` (what exists, what the next "
    "phase needs). In managed autonomous work, only an independently checked task boundary authorizes "
    "a reset; marking a plan phase done does not. Ordinary chat may compact at a phase boundary. "
    "`steps` is optional: a phase described by its summary may omit it or send []. `lessons`: facts learned the "
    "hard way that the next step must not re-learn (environment limits, tool quirks, conventions), one line "
    f"each, at most {LESSONS_MAX} (the newest win); PLAN.md keeps them and every compaction hands them back. Omit "
    "`lessons` to keep the current ones; send the complete list to change them, [] to clear them. "
    "`gated: true` makes it a gated build (for building software or any work that must be verified): every phase "
    "then needs `acceptance`, the checks a verifier will run or observe, written before the work; a phase is "
    "marked done only after plan_gate records a verifier's PASS for it; checks cannot change once the phase has "
    "started; only the owner turns gating off. A phase may name its `verifier` (one of the owner's saved "
    "agents); left out, the Verifier checks it.",
    {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "gated": {"type": "boolean"},
            "phases": {
                "type": "array",
                "items": {
                    "type": ["object", "string"],
                    "properties": {
                        "name": {"type": "string"},
                        "status": {"type": "string",
                                   "description": "pending | in_progress | done (aliases like todo/complete are normalized)"},
                        "summary": {"type": "string"},
                        "acceptance": {"type": "array", "items": {"type": "string"},
                                       "description": "gated plans: the checks that prove this phase, written before the work; one line each, "
                                                      "at most 1,000 characters, at most 20"},
                        "verifier": {"type": "string", "maxLength": 120,
                                     "description": "gated plans, optional: the saved agent that checks this phase "
                                                    "(default: the Verifier). Settled before the work, like the checks."},
                        "steps": {"type": "array", "items": {"type": ["object", "string"], "properties": {
                            "name": {"type": "string"}, "status": {"type": "string"}}}},
                    },
                },
            },
            "lessons": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["phases"],
    },
)
async def update_plan(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("phases")
    if not isinstance(raw, list) or not raw:
        return err("update_plan needs a non-empty 'phases' list of {name, status, summary?, steps?} (steps optional).")
    phases: list[dict[str, Any]] = []
    for i, p in enumerate(raw):
        if isinstance(p, str):                       # DREAM-467: a phase given as a plain name
            p = {"name": p, "status": "pending"}
        if not isinstance(p, dict) or not str(p.get("name") or "").strip():
            return err(f"phases[{i}] needs a name (status defaults to pending; use {', '.join(_STATUSES)}).")
        raw_steps = p.get("steps")
        if raw_steps is not None and not isinstance(raw_steps, list):
            return err(f"phases[{i}].steps must be a list (omit it or send [] for no steps).")
        steps = []
        for j, st in enumerate(raw_steps or []):
            if isinstance(st, str):
                st = {"name": st, "status": "pending"}
            if not isinstance(st, dict) or not str(st.get("name") or "").strip():
                return err(f"phases[{i}].steps[{j}] needs a name (status defaults to pending).")
            steps.append({"name": str(st["name"]).strip(), "status": _norm_status(st.get("status"))})
        phases.append({"name": str(p["name"]).strip(), "status": _norm_status(p.get("status")), "steps": steps,
                       "summary": str(p.get("summary") or "").strip(), "acceptance": p.get("acceptance"),
                       "verifier": p.get("verifier")})
    gated = args.get("gated")
    if gated is not None and type(gated) is not bool:
        return err("update_plan's 'gated' is true or false.")
    title = str(args.get("title") or "").strip()
    context = ctx()
    path = context.workspace / plan_store.PLAN_NAME
    raw_lessons = args.get("lessons")
    if raw_lessons is None:                  # kept: a plan update never drops them silently
        given, lessons = [], None
    elif isinstance(raw_lessons, list):
        given = [str(x) for x in raw_lessons if str(x).strip()]
        lessons = [_clip_lesson(x) for x in given][-LESSONS_MAX:]
    else:
        return err("update_plan's 'lessons' is a list of short strings (omit it to keep the current ones).")
    try:
        # DREAM-598: this conversation's plan file. It is PLAN.md, or the conversation's own file while another
        # live conversation in this folder holds PLAN.md: neither may replace the other's phases or lessons.
        path = await in_thread(plan_store.plan_path, context.workspace, getattr(context, "session_id", None),
                               create=True) or path
        # DREAM-781: a gated plan's rules are checked first, and a call that would weaken a gate saves nothing.
        from ..core import build_pipeline
        session = getattr(context, "session_id", None)
        if session and await in_thread(build_pipeline.continues_here, context.workspace, path):
            # This folder's PLAN.md is a gated build nobody is working on, and this conversation's own plan file
            # is one the plan tool never saved: the build is this conversation's to continue, gates and all.
            if os.path.lexists(path):
                return err(f"This folder's PLAN.md is a gated build that no conversation is working on, so this "
                           f"conversation continues it. The separate plan file at "
                           f"{plan_store.shown_name(path, context.workspace)} was not written by this tool and "
                           "cannot take that build's place. Delete that file and call update_plan again: the "
                           "build's phases and gates are in PLAN.md. Nothing was saved. Only the owner ends a "
                           "gated build (/build off).")
            await in_thread(plan_store.release, session)
            path = await in_thread(plan_store.plan_path, context.workspace, session, create=True) or path
        before = await in_thread(build_pipeline.load, path)
        was_gated = before["gated"]         # the record is the plan file's: a resumed conversation keeps its gates
        if gated or was_gated:
            # acceptance checks are read only for a gated plan: a plan that is not gated ignores the field entirely
            for i, phase in enumerate(phases):
                try:
                    phase["acceptance"] = build_pipeline.clean_checks(phase["acceptance"])
                except ValueError as e:
                    return err(f"phases[{i}]: {e}.")
                named = phase.get("verifier")
                if named is not None and (not isinstance(named, str) or len(named) > 120):
                    return err(f"phases[{i}]: `verifier` is the name of one of the owner's saved agents "
                               "(leave it out for the Verifier).")
                # left out: kept as it is (None). Empty text: nobody named, the Verifier ('').
                phase["verifier"] = named.strip() if isinstance(named, str) else None
            if any(phase["verifier"] for phase in phases):
                # DREAM-785: the name is checked now, and kept as the owner wrote it
                from ..gui.dream_agents import DefinitionStore, find_agent
                saved = (await in_thread(DefinitionStore().read))["definitions"]
                for i, phase in enumerate(phases):
                    if phase["verifier"]:
                        try:
                            phase["verifier"] = find_agent(phase["verifier"], saved)["name"]
                        except ValueError as e:
                            return err(f"phases[{i}]: `verifier` names no saved agent. {e}. Nothing was saved.")
        else:
            for phase in phases:
                phase["acceptance"] = []
                phase["verifier"] = None
        if gated and not was_gated:
            # A gated build needs agents this conversation's model can start (plan_gate starts the verifier).
            # Where it cannot, gating would leave every phase unable to close: say so instead of turning it on.
            ask = getattr(context, "session_agents", None)
            able = {"ok": False, "why": "This conversation cannot start agents."}
            if ask is not None:
                try:
                    able = await ask({"action": "can_delegate", "session_id": context.session_id})
                except (ValueError, TypeError, KeyError) as e:
                    able = {"ok": False, "why": str(e)}
            if not isinstance(able, dict) or able.get("ok") is not True:
                why = able.get("why") if isinstance(able, dict) else ""
                return err("A gated build cannot run in this conversation: " + (why or "it cannot start agents.")
                           + " Nothing was saved. Tell the owner; they can start agents from Workspace tools, or "
                           "run the build in a conversation on a direct provider.")
        try:
            record, gate_notes = await in_thread(
                lambda: build_pipeline.apply_plan(path, phases, gated, commit=False, workspace=context.workspace))
        except ValueError as e:
            return err(str(e))
        gates = record["phases"] if record["gated"] else None
        for phase in phases:
            if gates:
                phase["gate"] = gates[phase["name"]]["state"]
                phase["acceptance"] = list(gates[phase["name"]]["acceptance"])
                phase["verifier"] = gates[phase["name"]].get("verifier", "")
                if not phase["verifier"]:
                    phase.pop("verifier")
            else:
                phase.pop("acceptance", None)      # an ungated plan is exactly what it was before
                phase.pop("verifier", None)
        lessons, newly_done = await in_thread(_save_plan, path, title, phases, lessons, gates)
        # the gate record follows the plan file: a refused or failed save has recorded nothing
        await in_thread(build_pipeline.commit_plan, path, record)
        if Path(os.path.abspath(path)) != Path(os.path.abspath(context.workspace)) / plan_store.PLAN_NAME:
            await in_thread(build_pipeline.note_saved, path)      # its own file: this tool wrote it
    except (OSError, ValueError) as e:
        return err(f"Could not write {path}: {type(e).__name__}: {e}")
    emit = context.emit
    if emit is not None:
        import time
        from ..core.backends.base import Event
        # updated_at: the strip shows the plan's age and turns stale after 30 minutes (#89); the retained
        # event carries it through a reload.
        shown_plan = {"title": title, "phases": phases, "path": str(path), "updated_at": time.time(),
                      **({"gated": True} if gates else {})}
        _LAST_PLAN_EVENT[str(path)] = shown_plan
        emit(Event("plan", shown_plan))
    steps = [s for p in phases for s in p["steps"]]
    shown = plan_store.shown_name(path, context.workspace)      # "PLAN.md" unless the file is this conversation's own
    note = (f"{shown} updated: {len(phases)} phase(s), {sum(s['status'] == 'done' for s in steps)}"
            f"/{len(steps)} steps done.")
    if lessons:
        dropped = len(given) - len(lessons)
        clipped = sum(len(" ".join(x.split())) > LESSON_CHARS for x in given[-LESSONS_MAX:])
        note += (f" {len(lessons)} lesson(s) kept"
                 + (f"; {dropped} older dropped (at most {LESSONS_MAX})" if dropped > 0 else "")
                 + (f"; {clipped} clipped to {LESSON_CHARS} characters" if clipped else "") + ".")
    elif raw_lessons is not None:
        note += f" Lessons cleared ({shown} has none now)."
    if shown != plan_store.PLAN_NAME:
        # DREAM-598: the tool's description and the prompt say PLAN.md; the model is told where its plan really is.
        note += (" Another conversation in this folder is using PLAN.md, so this conversation's plan is kept in "
                 f"{shown}: read that file, not PLAN.md.")
    if gates and not was_gated:
        note += "\n" + build_pipeline.started_note()
    for line in gate_notes:
        note += "\n" + line
    if newly_done:
        note = (f"{PHASE_DONE} {', '.join(newly_done)}. Plan progress is saved. Dream evaluates context "
                "maintenance before subsequent requests under the active policy; this message does not "
                f"confirm a rewrite or compaction. {shown}, phase summaries and notes remain available.\n" + note)
    return ok(note)


def show_gates(context, path) -> None:
    """DREAM-782: after a gate's verdict (or its start), show the plan again with each phase's gate as it now
    stands, so the plan strip follows the build without waiting for the model's next update_plan. Also after the
    owner's /build off: a plan whose gating was switched off is shown without gates. Display only: nothing is
    written, with no plan shown yet in this process nothing is sent, and a record that cannot be read changes
    nothing on the strip (nothing new is known, so nothing is claimed)."""
    emit, shown = getattr(context, "emit", None), _LAST_PLAN_EVENT.get(str(path))
    if emit is None or shown is None:
        return
    import time
    from ..core import build_pipeline
    from ..core.backends.base import Event
    record = build_pipeline.load(path)
    if record.get("broken"):
        return
    rows = record["phases"] if record["gated"] else {}
    phases = []
    for phase in shown["phases"]:
        phase = {key: value for key, value in phase.items() if key != "gate"}
        if phase.get("name") in rows:
            phase["gate"] = rows[phase["name"]]["state"]
        phases.append(phase)
    shown = {**{key: value for key, value in shown.items() if key != "gated"}, "phases": phases,
             "updated_at": time.time(), **({"gated": True} if record["gated"] else {})}
    _LAST_PLAN_EVENT[str(path)] = shown
    emit(Event("plan", shown))


# --- project_note --------------------------------------------------------------------------


@tool(
    "project_note",
    "Add to this project's memory notebook (kept in Dream's memory folder, loaded at every session "
    "in this project): what exists, conventions, decisions, what is left. `replace: true` rewrites "
    "the whole notebook (to consolidate it); otherwise the text is appended as a dated line.",
    {"type": "object", "properties": {"text": {"type": "string"}, "replace": {"type": "boolean"}},
     "required": ["text"]},
)
async def project_note(args: dict[str, Any]) -> dict[str, Any]:
    from ..memory import project as project_memory
    text = str(args.get("text") or "").strip()
    if not text:
        return err("project_note needs 'text'.")
    workspace = ctx().workspace
    if not project_memory.is_project(workspace):
        return err("This session has no project folder (it runs in your home or Dream's own folder); "
                   "use remember() for global memory.")
    try:
        path = await in_thread(project_memory.add_note, workspace, text, replace=args.get("replace") is True)
    except OSError as e:
        return err(f"Could not write project memory: {type(e).__name__}: {e}")
    return ok(f"Project memory updated: {path}")


# --- set_project_title -------------------------------------------------------------------


@tool(
    "set_project_title",
    "Name the current session/project. Use it once you have identified a brand or "
    "product name, so the session is findable in the Library instead of sitting under "
    "a generic placeholder. Used as the title of `/export library` and shown in Studio.",
    {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
)
async def set_project_title(args: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or "").strip()
    if not title:
        return err("set_project_title needs a non-empty 'title'.")
    if len(title) > 120:
        return err("Keep the title under 120 characters.")
    ctx().project_title = title
    return ok(f"Project title: {title}")


# --- save_as_template ----------------------------------------------------------------------


def _zip_workspace(root: Path, meta: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("template.json", json.dumps(meta, indent=2))
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if any(part in _SKIP_DIRS for part in rel.parts) or p.is_symlink() or not p.is_file():
                continue
            total += p.stat().st_size
            if total > _TEMPLATE_MAX_BYTES:
                raise ValueError(f"the workspace exceeds {_TEMPLATE_MAX_BYTES // (1024 * 1024)} MB; "
                                 f"move large assets out before saving a template")
            z.write(p, str(rel))
    return buf.getvalue()


@tool(
    "save_as_template",
    "Save the current workspace as a reusable template in the Library's /templates "
    "folder: a zip of the project (without .git, node_modules, .venv) plus a "
    "template.json with the title, description, and the composer intro shown to whoever "
    "starts from it. Returns the Library id.",
    {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Display name for the template."},
            "description": {"type": "string", "description": "Short description shown in the template picker."},
            "intro_text": {"type": "string",
                           "description": "What to ask someone starting from this template to provide."},
        },
        "required": ["title"],
    },
)
async def save_as_template(args: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or "").strip()
    if not title:
        return err("save_as_template needs a non-empty 'title'.")
    meta = {"title": title, "description": str(args.get("description") or ""),
            "intro_text": str(args.get("intro_text") or ""), "source": str(ctx().workspace)}
    name = f"{_slug(title)}.zip"
    try:
        data = await in_thread(_zip_workspace, ctx().workspace, meta)
        lib = library()
        prior = await in_thread(lib.by_name, name, folder=TEMPLATE_FOLDER)
        if prior:
            f = await in_thread(lib.replace, prior[0].id, data, note=f"template updated: {meta['description']}")
            verb = f"updated to v{f.version}"
        else:
            f = await in_thread(lib.create, data, name=name, folder=TEMPLATE_FOLDER,
                                mime="application/zip", note=f"template: {meta['description']}")
            verb = "saved"
    except Exception as e:
        return err(f"Could not save the template: {type(e).__name__}: {e}")
    return ok(f"Template {verb}: {f.path}  (id {f.id}, {f.size_bytes:,} bytes). "
              f"Tell the user the id; a new project can start from it with library_materialize.")


# --- register_assets / unregister_assets --------------------------------------------------


def _load_manifest(lib: Any) -> tuple[list[dict[str, Any]], str | None]:
    hits = lib.by_name(MANIFEST_NAME, folder=MANIFEST_FOLDER)
    if not hits:
        return [], None
    text, _ = lib.read(hits[0].id)
    try:
        items = json.loads(text)
    except ValueError:
        items = []
    return (items if isinstance(items, list) else []), hits[0].id


def _save_manifest(lib: Any, items: list[dict[str, Any]], file_id: str | None) -> str:
    data = json.dumps(items, indent=2).encode("utf-8")
    if file_id:
        return lib.replace(file_id, data, note=f"{len(items)} asset version(s)").id
    return lib.create(data, name=MANIFEST_NAME, folder=MANIFEST_FOLDER, mime="application/json",
                      note="design-system manifest").id


def _register(items: list[dict[str, Any]], workspace: Path) -> str:
    lib = library()
    manifest, mid = _load_manifest(lib)
    lines = []
    for it in items:
        rel, asset = it["path"], it["asset"]
        src = (workspace / rel).resolve()
        group = it.get("group") or "Brand"
        status = it.get("status") or "needs-review"
        folder = f"{MANIFEST_FOLDER}/{group}"
        prior = lib.by_name(asset, folder=folder)
        if prior:
            f = lib.replace(prior[0].id, src, note=f"{status} · {rel} · {it.get('subtitle', '')}")
        else:
            f = lib.create(src, name=asset, folder=folder, note=f"{status} · {rel} · {it.get('subtitle', '')}")
        entry = {"asset": asset, "path": rel, "group": group, "status": status,
                 "subtitle": it.get("subtitle", ""), "viewport": it.get("viewport"),
                 "library_file_id": f.id, "version": f.version, "updated": f.updated}
        manifest = [m for m in manifest if not (m.get("asset") == asset and m.get("path") == rel)]
        manifest.append(entry)
        lines.append(f"{group}/{asset} ← {rel}  [{status}]  (Library {f.id} v{f.version})")
    _save_manifest(lib, manifest, mid)
    return "Registered:\n" + "\n".join(lines) + f"\nManifest: {len(manifest)} version(s) across " \
           f"{len({m['asset'] for m in manifest})} asset(s)."


@tool(
    "register_assets",
    "Register one or more files in the design-system review manifest. Each file becomes "
    "a version of the named asset, with a review status (needs-review, approved, "
    "changes-requested; default needs-review) and a group for the Design System tab "
    "(Type, Colors, Spacing, Components, Brand — Title-cased). Re-registering an "
    "existing (asset, path) pair resets its review status. Each file is also filed in "
    "the Library under /design-system/<Group>/<asset>, so the version outlives the "
    "workspace. Omit for support files like CSS or research notes.",
    {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path relative to the workspace."},
                        "asset": {"type": "string", "description": "Asset name to register this file under."},
                        "group": {"type": "string", "enum": list(GROUPS)},
                        "status": {"type": "string", "enum": list(STATUSES)},
                        "subtitle": {"type": "string", "description": "Short description of this version."},
                        "viewport": {"type": "object", "properties": {"width": {"type": "number"},
                                                                       "height": {"type": "number"}}},
                    },
                    "required": ["path", "asset"],
                },
            },
        },
        "required": ["items"],
    },
)
async def register_assets(args: dict[str, Any]) -> dict[str, Any]:
    items = args.get("items")
    if not isinstance(items, list) or not items:
        return err("register_assets needs a non-empty 'items' list of {path, asset, group?, status?}.")
    clean: list[dict[str, Any]] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not it.get("path") or not it.get("asset"):
            return err(f"items[{i}] needs path and asset. Nothing was registered.")
        rel = str(it["path"]).strip()
        src = (ctx().workspace / rel).resolve()
        if not src.is_relative_to(ctx().workspace.resolve()):
            return err(f"items[{i}]: {rel} is outside the workspace. Nothing was registered.")
        if not src.is_file():
            return err(f"items[{i}]: no file at {rel}. Nothing was registered.")
        group = str(it.get("group") or "Brand").strip().title()
        if group not in GROUPS:
            return err(f"items[{i}]: group must be one of {', '.join(GROUPS)}. Nothing was registered.")
        status = str(it.get("status") or "needs-review").strip().lower()
        if status not in STATUSES:
            return err(f"items[{i}]: status must be one of {', '.join(STATUSES)}. Nothing was registered.")
        clean.append({"path": rel, "asset": str(it["asset"]).strip(), "group": group, "status": status,
                      "subtitle": str(it.get("subtitle") or ""), "viewport": it.get("viewport")})
    try:
        return ok(await in_thread(_register, clean, ctx().workspace))
    except Exception as e:
        return err(f"Could not register: {type(e).__name__}: {e}")


def _unregister(items: list[dict[str, Any]]) -> str:
    lib = library()
    manifest, mid = _load_manifest(lib)
    before = len(manifest)
    for it in items:
        a, p = it.get("asset"), it.get("path")
        manifest = [m for m in manifest
                    if not ((a is None or m.get("asset") == a) and (p is None or m.get("path") == p))]
    if len(manifest) != before:
        _save_manifest(lib, manifest, mid)
    return f"Removed {before - len(manifest)} manifest entr{'y' if before - len(manifest) == 1 else 'ies'}; " \
           f"{len(manifest)} remain. Library files are kept (versioned); nothing on disk changed."


@tool(
    "unregister_assets",
    "Remove entries from the design-system review manifest. asset-only removes all "
    "versions of that asset; path-only removes the version wherever it is registered; "
    "asset+path removes one specific version. Files in the Library and on disk are kept.",
    {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": {"type": "object", "properties": {
                "asset": {"type": "string"}, "path": {"type": "string"}}}},
        },
        "required": ["items"],
    },
)
async def unregister_assets(args: dict[str, Any]) -> dict[str, Any]:
    items = args.get("items")
    if not isinstance(items, list) or not items:
        return err("unregister_assets needs a non-empty 'items' list; each needs asset and/or path.")
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not (it.get("asset") or it.get("path")):
            return err(f"items[{i}] needs at least one of asset or path.")
    try:
        return ok(await in_thread(_unregister, items))
    except Exception as e:
        return err(f"Could not unregister: {type(e).__name__}: {e}")


def manifest() -> list[dict[str, Any]]:
    """The design-system manifest, for Studio. Empty when none has been filed."""
    try:
        items, _ = _load_manifest(library())
        return items
    except Exception:
        return []


def manifest_with_content() -> list[dict[str, Any]]:
    """The manifest plus each renderable version's current text, so the Design
    System tab can open an asset in the artifact panel without another round trip.
    Binary or unreadable versions carry no content and get no open button."""
    lib = library()
    out = []
    for item in manifest():
        row = dict(item)
        if str(row.get("path", "")).lower().endswith((".html", ".htm", ".svg")):
            try:
                row["content"], _ = lib.read(row["library_file_id"])
            except Exception:
                row["content"] = None
        else:
            row["content"] = None
        out.append(row)
    return out


PROJECT_TOOLS = [update_todos, update_plan, project_note, set_project_title, save_as_template, register_assets, unregister_assets]
