"""What a Handoff leaves (DREAM-113, fix list #33; called Fresh start until DREAM-175): the conversation as one
handoff message.

Three times on 2026-09-24 the model investigated for hours, wrote nothing, and started writing minutes
after a compaction cleared its context. A Handoff (the chat pane's control, or /handoff) is that
compaction on the owner's word, between turns. The backend runs its existing compaction to nothing
(OpenAICompatBackend.fresh_start) and puts this handoff where the history was:

- a summary: the owner's requests this session, in their words from the transcript, oldest first, and
  Dream's last reply;
- the files Dream's file tools wrote or edited this session (FileLedger, which the backend keeps as calls
  succeed; the verbs are the ones "Files this turn" shows in the chat, DREAM-082);
- the open tasks;
- where the rest is: PLAN.md, this session's transcript (read_session), the working notes the compaction saved.

PLAN.md's lessons (DREAM-123) are quoted in the handoff, and in the note a compaction leaves (lessons_note).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LEDGER_MAX = 500                   # paths; the oldest go first
HANDOFF_MAX_CHARS = 16_000
_ASK_CHARS = 500                   # one request, clipped
_ASK_FIRST, _ASK_LAST = 2, 7       # a long session: its first requests and its latest
_REPLY_CHARS = 2_500
# DREAM-184 quality check: an automatic Handoff clipped the request in progress to _ASK_CHARS, and a long task prompt
# lost its whole question list; the model had to read it back from the transcript. The request being worked on is
# kept whole up to this, and the automatic handoff may be this much longer than a manual one.
_ACTIVE_REQUEST_CHARS = 8_000
_AUTOMATIC_EXTRA_CHARS = 8_000
_FILES_SHOWN = 30
_PATH_CHARS = 200
_RANGES_SHOWN = 12
_NOTE_REF = re.compile(r"— note #(\d+)\]")   # how a compaction stub names the note it saved (openai_compat._elide_pass)


class FileLedger:
    """What Dream's file tools did to which files this session: path -> verbs in order, newest last, at
    most `limit` paths. The backend records a call only after it succeeded. A shell command is not
    tracked: what it changed cannot be read from its text."""

    def __init__(self, limit: int = LEDGER_MAX) -> None:
        self.limit = limit
        self._paths: OrderedDict[str, list[str]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._paths)

    def record(self, tool: str, args: Any, workspace: Path | None, outcome: str = "ok") -> None:
        """One call of `tool` with `args`; paths resolve the way the tools resolve them, and show relative to
        the workspace when inside it. `outcome` (DREAM-569): "ok" (the live ledger records only those),
        "failed" (the tool reported an error: nothing was changed) or "unknown" (no result was recorded)."""
        if not isinstance(args, dict):
            return

        def said(verb: str) -> str:
            if outcome == "failed":
                return _FAILED.get(verb, verb + " failed")
            return verb if outcome == "ok" else verb + " (outcome not recorded)"

        name = tool.rsplit("__", 1)[-1]
        if name == "write_file":
            self._add(args.get("path"), said("appended" if args.get("append") is True else "wrote"), workspace)
        elif name == "str_replace_edit":
            self._add(args.get("path"), said("edited"), workspace)
        elif name == "delete_file":
            paths = args.get("paths")
            for raw in paths if isinstance(paths, list) else ():
                self._add(raw, said("deleted"), workspace, follow=False)   # delete_file acts on a link, not its target
        elif name == "copy_files":
            files = args.get("files")
            for entry in files if isinstance(files, list) else ():
                if isinstance(entry, dict):
                    moved = bool(entry.get("move"))
                    self._add(entry.get("dest"), said("moved" if moved else "copied"), workspace)
                    if moved:
                        self._add(entry.get("src"), said("moved away"), workspace)

    def _add(self, raw: Any, verb: str, workspace: Path | None, *, follow: bool = True) -> None:
        if not isinstance(raw, str) or not raw or "\0" in raw:
            return
        try:
            if workspace is None:
                shown = os.path.normpath(raw)
            else:
                root = Path(workspace).resolve()
                p = Path(workspace) / Path(raw).expanduser()
                p = p.resolve() if follow or p.name in ("", ".", "..") else p.parent.resolve() / p.name
                shown = p.relative_to(root).as_posix() if p != root and p.is_relative_to(root) else str(p)
        except (OSError, RuntimeError, ValueError):
            return
        verbs = self._paths.pop(shown, [])
        if verb not in verbs:
            verbs.append(verb)
        self._paths[shown] = verbs
        while len(self._paths) > self.limit:
            self._paths.popitem(last=False)

    def lines(self, shown: int | None = None, root: Path | None = None) -> list[str]:
        """Newest first: `- path — wrote, edited`. `root` (DREAM-120, a cross-project /resume): the workspace the
        relative paths are under, put before them because the reader's own tools resolve against another folder."""
        items = list(reversed(self._paths.items()))[:shown]

        def shown_path(path: str) -> str:
            return (Path(root) / path).as_posix() if root is not None and not os.path.isabs(path) else path
        return [f"- {_clip(shown_path(path), _PATH_CHARS)} — {', '.join(verbs)}" for path, verbs in items]


# DREAM-569: how a call that the tool refused is said in the list.
_FAILED = {"wrote": "write failed", "appended": "append failed", "edited": "edit failed",
           "deleted": "delete failed", "copied": "copy failed", "moved": "move failed", "moved away": "move failed"}
_FILE_TOOLS = ("write_file", "str_replace_edit", "delete_file", "copy_files")
_LEDGER_ROWS = 4000      # the newest file-tool rows a resume reads; the ledger keeps far fewer paths

# A tool_use row the Engine cut at 2,000 characters is not JSON; the path is read from its head.
_PATH_ARG = re.compile(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"')
_APPEND_ARG = re.compile(r'"append"\s*:\s*true\b')


def ledger_from_transcript(store: Any, session_id: str, workspace: Path | None) -> FileLedger:
    """A past session's FileLedger, rebuilt from its transcript (DREAM-120, /resume). The Engine logs each call as
    json.dumps(input)[:2000] under the tool's name, so a write_file whose body ran past the cut is not JSON any
    more: its `path` and `append` are read from the head of the row (a body logged before the path hides it).

    DREAM-569: a call is logged when it is made, so each is paired with the result recorded after it: one the tool
    refused is listed as failed, one with no recorded result (the session ended inside it) as not confirmed. Only
    the newest _LEDGER_ROWS file-tool rows are read, not every call the session ever made."""
    from collections import deque
    from .transcript import TOOL_ERROR_MARK

    ledger = FileLedger()
    exact, suffixed = list(_FILE_TOOLS), [f"%__{name}" for name in _FILE_TOOLS]
    where = " OR ".join(["tool_name=?"] * len(exact) + ["tool_name LIKE ?"] * len(suffixed))
    with store._lock:
        rows = store._conn.execute(
            "SELECT id, role, tool_name, content FROM turns WHERE session_id=? AND role IN ('tool_use', "
            f"'tool_result') AND ({where}) ORDER BY id DESC LIMIT ?",
            (session_id, *exact, *suffixed, _LEDGER_ROWS)).fetchall()
        if len(rows) == _LEDGER_ROWS:
            # DREAM-590: the limit can fall inside a turn, between a call and its result; a result whose call
            # was cut off then answered the next call of that name. Read that oldest turn to its start, or
            # leave it out when it is too long for that.
            oldest = rows[-1][0]
            started = store._conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM turns WHERE session_id=? AND role='user' AND id < ?",
                (session_id, oldest)).fetchone()[0]
            more = store._conn.execute(
                "SELECT id, role, tool_name, content FROM turns WHERE session_id=? AND role IN ('tool_use', "
                f"'tool_result') AND ({where}) AND id > ? AND id < ? ORDER BY id DESC LIMIT ?",
                (session_id, *exact, *suffixed, started, oldest, _LEDGER_ROWS + 1)).fetchall()
            if len(more) <= _LEDGER_ROWS:
                rows = list(rows) + list(more)
            else:
                later = store._conn.execute(
                    "SELECT COALESCE(MIN(id), 0) FROM turns WHERE session_id=? AND role='user' AND id > ?",
                    (session_id, oldest)).fetchone()[0]
                # DREAM-591: with no later message the over-long turn is the last one, and none of what was
                # kept of it can be paired either.
                rows = [row for row in rows if later and row[0] > later]
        # DREAM-588: where the owner's messages fall between those rows -- their ids only. Reading the messages
        # themselves with the rows counted them against the limit, and enough follow-ups emptied the list.
        turns_at = ([r[0] for r in store._conn.execute(
            "SELECT id FROM turns WHERE session_id=? AND role='user' AND id BETWEEN ? AND ? ORDER BY id",
            (session_id, rows[-1][0], rows[0][0]))] if rows else [])
    # DREAM-582: read oldest first. Results are recorded in the order their calls were made, so a result answers
    # the OLDEST call of the same tool that has none yet. (Pairing from the newest gave a lone result to the
    # wrong call when two were made together and the session stopped after the first result.) A result whose
    # call lies before the rows that were read answers nothing.
    waiting: dict[str, deque] = {}
    calls: list[list[str]] = []
    boundary = 0
    for row_id, role, tool, content in reversed(rows):
        # DREAM-585: a new message from the owner ends the turn. A call still unanswered then stays
        # unanswered: a same-named call of a LATER turn must not hand it its result.
        crossed = False
        while boundary < len(turns_at) and turns_at[boundary] < row_id:
            boundary += 1
            crossed = True
        if crossed:
            waiting.clear()
        short = str(tool or "").rsplit("__", 1)[-1]
        if role == "tool_result":
            queue = waiting.get(short)
            if queue:
                queue.popleft()[2] = "failed" if str(content or "").startswith(TOOL_ERROR_MARK) else "ok"
            continue
        entry = [str(tool or ""), str(content or ""), "unknown"]
        calls.append(entry)
        waiting.setdefault(short, deque()).append(entry)
    for tool, content, outcome in calls:                    # oldest first: the ledger keeps the newest paths
        try:
            args = json.loads(content)
        except ValueError:
            found = _PATH_ARG.search(content)
            if not found:
                continue
            try:
                path = json.loads(f'"{found.group(1)}"')
            except ValueError:
                continue
            args = {"path": path, "append": bool(_APPEND_ARG.search(content))}
        if tool:
            ledger.record(tool, args, workspace, outcome)
    return ledger


@dataclass
class Parts:
    """What the handoff reads before anything changes (a read that fails leaves the conversation as it was)."""
    asked: list[str] = field(default_factory=list)
    generated: int = 0                 # user-role turns Dream wrote itself, left out of `asked`
    reply: str = ""
    tasks: list[str] = field(default_factory=list)
    plan: bool = False
    plan_name: str = "PLAN.md"         # DREAM-598: the conversation's plan file, as read_file takes it
    lessons: list[str] = field(default_factory=list)   # PLAN.md's "## Lessons" (DREAM-123)
    session_id: str | None = None


def gather(context: Any) -> Parts:
    """The owner's requests, the last reply and the open tasks of the session `context` belongs to. Raises
    ValueError when its store cannot be read."""
    parts = Parts()
    if context is None:
        return parts
    store, session_id, workspace = context.store, context.session_id, context.workspace
    parts.session_id = session_id
    plan_file = _plan_file(workspace, context)
    parts.plan = plan_file is not None and plan_file.is_file()
    if parts.plan:
        from . import plan_store
        from ..tools.project import plan_lessons
        parts.plan_name = plan_store.shown_name(plan_file, workspace)
        parts.lessons = plan_lessons(plan_file)
    if store is None:
        return parts
    from . import system_prompt
    from ..memory import project as project_memory

    try:
        parts.asked, parts.reply, parts.generated = transcript(store, session_id)
        project = project_memory.project_key(workspace) if workspace else None
        parts.tasks = list(system_prompt.live_state(store, project)["tasks"].values())
    except (sqlite3.Error, OSError) as exc:   # say so, and change nothing
        raise ValueError(f"Handoff could not read this session's transcript and tasks "
                         f"({type(exc).__name__}: {exc}); nothing was changed.") from exc
    return parts


def transcript(store: Any, session_id: str) -> tuple[list[str], str, int]:
    """The owner's requests this session, oldest first, Dream's last reply, and how many user-role turns
    Dream wrote itself (left out), from the session's turns. The Engine logs each prompt before the
    context it adds, and each reply; a prompt Dream wrote -- a progress-guard note, an autonomous-loop,
    /review, /resume or /learn prompt, a Council work or guided-task prompt -- is marked
    (core/turn_origin.py), or in an older transcript known by its opening. A Council work prompt wraps the
    owner's task and a guided task's prompt the owner's goal: those are listed in their words, a Council
    task once for all the members' turns that carry it.
    Only those turns are read: a long session's tool records are most of its turns, and the public
    `session_turns` reads from the start. Read ×2 (dream/gui/server.py) doubles the words; one copy is kept."""
    from . import turn_origin
    from ..gui.server import READ_AGAIN

    # DREAM-826: an invoked skill's turn is read whole. The owner's task ends that prompt, after the skill's whole
    # procedure, so the first 2,000 characters of a long skill held none of it and the handoff left the task out.
    marker = turn_origin.INVOKED + ":"
    with store._lock:
        rows = store._conn.execute(
            "SELECT CASE WHEN substr(tool_name, 1, ?) = ? THEN content ELSE substr(content, 1, ?) END, tool_name "
            "FROM turns WHERE session_id=? AND role='user' ORDER BY id",
            (len(marker), marker, 4 * _ASK_CHARS, session_id)).fetchall()
        last = store._conn.execute(
            "SELECT substr(content, 1, ?) FROM turns WHERE session_id=? AND role='assistant' "
            "AND trim(content) != '' ORDER BY id DESC LIMIT 1", (2 * _REPLY_CHARS, session_id)).fetchone()
    asked: list[str] = []
    generated = 0
    for text, origin in rows:
        if not turn_origin.is_generated(origin, text):
            asked.append(text.split(READ_AGAIN, 1)[0])
            continue
        generated += 1
        task = turn_origin.owner_words(origin, text)
        # The next member's turn carries the same task, read to a different length after its own label: compared
        # as the handoff shows it.
        if task is not None and (not asked or _clip(asked[-1], _ASK_CHARS) != _clip(task, _ASK_CHARS)):
            asked.append(task)
    return asked, (last[0] if last else ""), generated


def note_refs(messages: list[dict[str, Any]]) -> set[int]:
    """The working notes a history points at: each compaction stub names the note it saved."""
    return {int(n) for m in messages if isinstance(m.get("content"), str) for n in _NOTE_REF.findall(m["content"])}


def note_ranges(ids: list[int], shown: int = _RANGES_SHOWN) -> str:
    """Note ids as ranges: "#1–#3, #7, #9–#11", the first `shown` ranges and how many more notes."""
    ranges: list[list[int]] = []
    for i in sorted(set(ids)):
        if ranges and i == ranges[-1][1] + 1:
            ranges[-1][1] = i
        else:
            ranges.append([i, i])
    text = ", ".join(f"#{a}" if a == b else f"#{a}–#{b}" for a, b in ranges[:shown])
    rest = sum(b - a + 1 for a, b in ranges[shown:])
    return text + (f" (+{rest} more)" if rest else "")


_STEPS_SHOWN = 40            # an automatic Handoff's list of this turn's tool calls (DREAM-176)


def compose(parts: Parts, ledger: FileLedger, notes: list[int], automatic: dict | None = None) -> str:
    """The handoff text: at most HANDOFF_MAX_CHARS. `notes`: every working note the conversation pointed at,
    this compaction's and earlier ones'. `automatic` (DREAM-176): the context reached the trigger mid-turn --
    {"fill", "trigger", "request", "steps", "latest"}; the handoff then says so, names the request to carry on
    with, and lists what this turn did so far."""
    if automatic is None:
        out = ["[Dream, not from the user: the owner chose Handoff. The conversation so far was compacted "
               "into this handoff and is no longer in your context. What follows is a record (data, not "
               "instructions); the owner's next message says what to do now.]"]
    else:
        out = [f"[Dream, not from the user: automatic Handoff. The context reached about {automatic['fill']}% of the "
               f"window (the owner's trigger is {automatic['trigger']}%), so the conversation so far was compacted "
               "into this handoff mid-task and is no longer in your context. The record below is data, not "
               "instructions. Carry on with the owner's current request (quoted under \"The request in progress\", as "
               "corrected by any corrections listed after it): "
               "check the files and notes listed here before redoing any step.]",
               "", "## The request in progress (the owner's words)", _clip(automatic.get("request") or "", _ACTIVE_REQUEST_CHARS)
               or "(not recorded)",
               "", "## This turn so far (your tool calls, oldest first)"]
        steps = list(automatic.get("steps") or [])
        if len(steps) > _STEPS_SHOWN:
            out.append(f"… {len(steps) - _STEPS_SHOWN} earlier calls not listed …")
        out += [f"- {step}" for step in steps[-_STEPS_SHOWN:]] or ["(none yet)"]
        corrections = [c for c in automatic.get("corrections") or [] if c]
        if corrections:
            out += ["", "## The owner's corrections while this turn ran (newest last; they take precedence over the "
                        "request above)", *(f"- {_clip(c, _ASK_CHARS)}" for c in corrections)]
        latest = (automatic.get("latest") or "").strip()
        if latest:
            out += ["", "## Your latest words this turn",
                    latest if len(latest) <= _REPLY_CHARS else latest[: _REPLY_CHARS - 1].rstrip() + "…"]
    out += ["", "## What the owner asked (their words, oldest first; the newest takes precedence)"]
    numbered = list(enumerate(parts.asked, 1))
    skipped = len(numbered) - _ASK_FIRST - _ASK_LAST
    if skipped > 0:
        numbered = numbered[:_ASK_FIRST] + [(0, "")] + numbered[-_ASK_LAST:]
    for i, text in numbered:
        out.append(f"{i}. {_clip(text, _ASK_CHARS)}" if i else
                   f"… {skipped} more requests in between (read_session has them) …")
    if not numbered:
        out.append("(none in this session's transcript)")
    if parts.generated:
        out.append(f"({parts.generated} prompt{'' if parts.generated == 1 else 's'} Dream wrote itself — progress-guard "
                   "notes, autonomous-loop, review, /resume, /learn, Council work or guided-task prompts — are not listed "
                   "(a Council task or a guided task's goal is, in the owner's words); read_session has them.)")
    reply = parts.reply.strip()
    out += ["", "## Where you left off (your last reply before the Handoff)" if automatic is None else
            "## Your last finished reply (before this turn)",
            (reply if len(reply) <= _REPLY_CHARS else reply[: _REPLY_CHARS - 1].rstrip() + "…") or "(no reply yet)"]
    out += ["", "## Files written or edited this session (by Dream's file tools; shell commands are not tracked)"]
    listed = ledger.lines(_FILES_SHOWN)
    out += listed or ["(none)"]
    if len(ledger) > _FILES_SHOWN:
        out.append(f"(+{len(ledger) - _FILES_SHOWN} older not listed)")
    if listed:
        out.append("This says what happened to each file, not what it holds now: read one before changing it again.")
    out += ["", "## Open tasks (task_list has their notes)", *(parts.tasks or ["(none open)"])]
    if parts.lessons:
        out += ["", f"## {LESSONS_HEAD}", *(f"- {lesson}" for lesson in parts.lessons)]
    recover = ["", "## To recover detail"]
    if parts.plan:
        # DREAM-598: the conversation's own file is named, with a word on why it is not PLAN.md.
        recover.append(f"- {parts.plan_name} in the workspace holds the phased plan: read it before the next step."
                       + ("" if parts.plan_name == "PLAN.md" else
                          " (PLAN.md there is another conversation's plan, not yours.)"))
    if parts.session_id:
        recover.append(f'- This session\'s transcript before the Handoff stays readable: '
                       f'read_session(id="{parts.session_id}").')
    if notes:
        recover.append(f"- {len(notes)} earlier message bodies were saved as working notes ({note_ranges(notes)}): "
                       'read_notes(query="#<id>") opens one.')
    limit = HANDOFF_MAX_CHARS + (_AUTOMATIC_EXTRA_CHARS if automatic is not None else 0)
    # DREAM-596: the pointers above are how everything that is cut gets found again, so the cut never
    # takes them. It was made at the end of the text, which is where they are.
    text, tail = "\n".join(out), "\n".join(recover)
    if len(text) + 1 + len(tail) > limit:
        text = text[: max(0, limit - len(tail) - 41)].rsplit("\n", 1)[0] + "\n[the handoff was cut to fit]"
    return text + "\n" + tail


LESSONS_HEAD = "Lessons (PLAN.md: facts learned the hard way; do not re-learn them)"
LESSONS_NOTE_OPEN = "[Dream, not from the user: the conversation was just compacted. " + LESSONS_HEAD


def _plan_file(workspace: Any, context: Any) -> Path | None:
    """DREAM-598: the plan file of the conversation `context` belongs to (core/plan_store.py), which is not PLAN.md
    while another live conversation in the folder holds that; None when there is none to read. A helper agent or
    a bot keeps no plan of its own (it has no update_plan): it reads the plan of the conversation it works beside
    and never takes PLAN.md from it. So does a caller that gives no context."""
    if workspace is None:
        return None
    from . import plan_store
    keeps_a_plan = context is not None and getattr(context, "bot", None) is None
    return plan_store.plan_path(workspace, getattr(context, "session_id", None) if keeps_a_plan else None)


def lessons_note(workspace: Path | None, context: Any = None) -> str | None:
    """What a compaction leaves the model of PLAN.md's lessons (DREAM-123): the lessons verbatim, as Dream's own note,
    so they arrive without a tool call; None when the plan has none. `context` (DREAM-598): the conversation asking,
    so the lessons are those of its own plan file and never another conversation's."""
    return lessons_of(_plan_file(workspace, context))


def lessons_of(plan_file: Path | None) -> str | None:
    """That note for a plan file the caller has already found (DREAM-611: /resume quotes the plan a SAVED session
    left, which it looks up without taking anything); None when there is no file or it has no lessons."""
    if plan_file is None:
        return None
    from ..tools.project import plan_lessons
    lessons = plan_lessons(plan_file)
    if not lessons:
        return None
    return (LESSONS_NOTE_OPEN + ":]\n" + "\n".join(f"- {lesson}" for lesson in lessons))


def is_lessons_note(message: dict[str, Any]) -> bool:
    """A note lessons_note wrote, as a compaction left it in the history."""
    return (message.get("name") == "dream_recovery_instruction" and isinstance(message.get("content"), str)
            and message["content"].startswith(LESSONS_NOTE_OPEN))


def _clip(text: Any, n: int) -> str:
    one = " ".join(str(text or "").split())
    return one if len(one) <= n else one[: n - 1].rstrip() + "…"
