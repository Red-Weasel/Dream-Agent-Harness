"""The Dream REPL: a streaming terminal chat with slash-commands and a status bar."""

from __future__ import annotations

from ..core.profiles import is_local

import asyncio
import contextlib
import copy
import html as _html
import json
import os
import select
import secrets
import shutil
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.filters import Always, Condition, has_focus
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from .activity import file_targets
from rich.text import Text
from rich.console import Group

import re

from .. import config
from ..core import effort as effort_mod
from ..core.shared_completion import selected as shared_account_selected
from ..core import checkpoints, instructions, policy
from ..core.engine import Engine
from ..core.linked_sessions import (
    LinkedMessages, LinkedPrompt, ReceiptCapacityError, TurnCapture,
    activate as _activate_link, deactivate as _deactivate_link,
)
from ..core.invocations import InvokedPrompt
from ..core.backends.base import Event
from ..tools.widgets import CARD_TOOL_NAMES, end_requested, reset_end
from ..core.friction import FrictionMeter
from ..memory import longterm
from ..memory.store import slugify
from ..telemetry import GpuSampler, InferenceMeter
from . import monitor as monitor_mod
from .status import minimal_status
from .mindmap import MindMap
from .plan import PlanTracker
from .council import CouncilControls, CouncilRequest
from .session_automation import AutomationControls, AutomationReady
from .terminal_commands import TerminalCompleter, model_options
from .turn_input import TurnInput
from .render import (
    _BLUE,
    _CYAN,
    _VIOLET,
    PROMPT_FRAME,
    Renderer,
    brand_rule,
    build_footer,
    framed_rule,
    summarize_tool_input,
)

# Slugs a recall tool-result reports (e.g. "(slug: user-loves-fast-local-inference, …)").
_RECALL_SLUG_RE = re.compile(r"slug:\s*([a-z0-9][a-z0-9-]*)")

# CSI-u Shift+Enter carries no CR/LF, so approval prompts cannot submit it.
# PTK 3.0 has no ShiftEnter key; F24 is ignored by its other prompt bindings.
_SHIFT_ENTER_SEQUENCE = "\x1b[13;2u"
ANSI_SEQUENCES[_SHIFT_ENTER_SEQUENCE] = Keys.F24

# /review on the reviewer role's own backend (DREAM-145): the isolated reviewer's system prompt (the review prompt
# itself carries the diff and the format) and how long one review may take. The session's own engine, used when no
# roles.reviewer is set, has no such limit.
_REVIEWER_SYSTEM = ("You are an independent code reviewer consulted by another AI agent. Review only the diff in the "
                    "request, exactly as it asks, and answer in the format it names. You cannot run anything and must "
                    "not edit any file.")
_REVIEW_TIMEOUT_S = 600.0

# /review severity → color. critical/high wear the renderer's alarm colors; the
# rest stay in the terminal's warm palette so a low finding doesn't shout.
_SEVERITY_COLOR = {
    "critical": "bold red",
    "high": "yellow",
    "medium": _VIOLET,
    "low": _BLUE,
    "unknown": _CYAN,
}


def _first_line(text: str) -> str:
    """The first non-blank line, clipped — a checkpoint label you can recognise in
    a list without it wrapping the row."""
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), "")[:70]


def _effort_label(level: str) -> str:
    """Retain native labels such as low alongside the legacy terminal ladder."""
    return effort_mod.describe(level) if effort_mod.normalize(level) is not None else str(level)


def _age(iso: str) -> str:
    """How long ago a checkpoint was taken — its id says nothing about recency."""
    try:
        secs = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except (TypeError, ValueError):
        return iso or "?"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago"
    return "just now"


# DREAM-120 (#91): what /resume's priming prompt carries of the resumed session and its workspace, each capped.
RESUME_TURNS = 10             # the session's LAST turns, shown oldest first
RESUME_SCAN = 200             # rows read back for the owner's last request, when tool records fill the last turns
RESUME_TURN_CHARS = 200       # one turn, clipped
RESUME_FILES = 12             # the newest files the session's file tools wrote or edited
RESUME_PLAN_LINES = 13        # PLAN.md: its status line and at most twelve phase headings
RESUME_PLAN_LINE_CHARS = 120
_PLAN_READ_CHARS = 32_000     # how much of PLAN.md is read for the excerpt


def _session_workspace(sess: dict[str, Any], current: Path) -> Path | None:
    """The folder a past session ran in: this one when the session's project is this workspace's (or the session
    predates project keys, DREAM-108), else the folder Dream recorded for that project, else unknown."""
    from ..memory import project as project_memory

    key = project_memory.valid_owner(sess.get("project"))
    if not key or key == project_memory.project_key(current):
        return Path(current)
    path = project_memory.known().get(key)
    return Path(path) if path else None


def _plan_excerpt(path: Path) -> list[str]:
    """PLAN.md's status line and phase headings as update_plan writes them (`Status: ...`, `## ● 1. Name`), clipped;
    a plan in another shape gives its first lines. [] when there is no readable PLAN.md."""
    from ..tools.project import LESSONS_HEADING, _lessons_from_text, read_plan
    try:
        text = read_plan(path)
    except OSError:
        return []
    lessons = _lessons_from_text(text)
    text = text[:_PLAN_READ_CHARS]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lessons:                                  # the section is shown once, below; not as a plan's first lines too
        inside, rest = False, []
        for line in lines:
            if line.startswith("#"):
                inside = line == LESSONS_HEADING
            if not inside:
                rest.append(line)
        lines = rest
    picked = [line for line in lines if line.startswith("Status:")][:1] + [
        line for line in lines if line.startswith("## ")]
    picked, unit = (picked, "phases") if picked else (lines, "lines")
    shown = [line[:RESUME_PLAN_LINE_CHARS] for line in picked[:RESUME_PLAN_LINES]]
    if len(picked) > len(shown):
        shown.append(f"(+{len(picked) - len(shown)} more {unit})")
    # DREAM-123: the plan's lessons after the status line, each clipped like the other lines.
    if lessons:
        at = 1 if shown and shown[0].startswith("Status:") else 0
        shown[at:at] = [LESSONS_HEADING, *(f"- {lesson}"[:RESUME_PLAN_LINE_CHARS] for lesson in lessons)]
    return shown


# The prompt line, dressed in the wordmark's violet end of the gradient.
PROMPT = HTML('<style fg="#edbd62"><b>you</b></style> <style fg="#ee8b42">›</style> ')


class _Typed(str):
    """A line typed at this terminal's prompt, told apart from a GUI prompt (a plain str too)."""


def _own_cancel() -> bool:
    """Was this CancelledError the targeted Ctrl-C below (True), or is the task
    running this code itself being torn down (False)? A cancel requested ON the
    current task must keep propagating; only a child's is ours to absorb."""
    cur = asyncio.current_task()
    return cur is not None and not cur.cancelling()


HELP = """\
Commands:
  /help                 show this
  /status               effective profile, context, execution and extension state
  /profile [preset]     auto · lean · balanced · frontier; applies with /new
  /extensions [verb]    list · enable <kind:name> · disable <kind:name>
  /learn [verb]         record/import a demonstration, analyze and draft a skill
  /red-team <dir> [min] scoped local exercise; /red-team off restores the workspace
  /loop [interval] [prompt] schedule a session-local repeating task
  /loop list | delete ID | stop   list jobs, delete one, cancel pending dynamic loops
  /goal [condition|clear] keep working until a separate evaluator confirms the condition
  /work <goal>          durable autonomous worker with contract and recovery
  /runs                 list durable autonomous runs
  /loop-resume <id> [note] resume; use --reconcile ID="report" for uncertain actions
  /recall <query>       search long-term memory
  /remember <t> :: <b>  save a semantic memory (title :: body)
  /memory [kind]        list memories (kind: semantic|procedural)
  /sessions             list recent sessions
  /tasks [verb]         open work: list · done <id> · add <title> · all
  /agents               list available sub-agents
  /model [name]         choose or switch model (Escape cancels)
  /reconnect [fresh]    repair the provider connection; fresh explicitly starts new provider context
  /restart [fresh]      alias for /reconnect; keeps this Dream session and saved history
  /effort [level]       reasoning effort: med|high|xhigh|max|ultra
  /toolcalls [n|off]    tool-call budget per prompt (off = unlimited)
  /maxtokens [n]        output-token ceiling for the rest of this session (takes effect now; --save keeps it)
  /settings [verb]      every setting with its source: show · get <key> · path · set <key> <value> [--project] · unset <key> [--project] · check
  /export [path]        write this session to markdown (--json, --full, --no-tools)
  /export library       file this session into the Library instead
  /library [verb]       your Library: list · search · open · folders · trash · undelete
  /mcp                  external MCP servers connected this session, and their tools
  /plugins              plugins under plugins/: what loaded, what failed
  /verbose [on|off]     show full tool output live (bare = toggle)
  /changes              files changed by successful tracked tools this session
  /errors               show this session's errors in full
  /instructions [...]   standing preferences: <text> | edit | clear
  /thoughts on|off      reasoning: persistent (on, default) or ephemeral (off)
  /optimizer [on|off|skip] prompt optimizer (Ctrl+O); skip = next message as typed (Ctrl+])
  /mind                 print the memory map (kinds, links, what's lit)
  /monitor [on|off]     GPU + inference telemetry (Ctrl+T shows details; bare = toggle)
  /plan                 print the current task plan
  /login [provider]     sign in to claude · codex · grok · agy (Gemini) in a separate window (bare = list)
  /critique [cli] [note] ask claude|codex|gemini|grok to critique the latest render vs its reference
  /btw <question>       tool-free side question outside the conversation
  /checkup              inspect prompt layers, skill use, hooks and duplicate guidance
  /rewind [id]          list file checkpoints · roll one back (asks first)
  /review [--staged]    code-review the diff (or /review <base ref>)
  /handoff              rewrite this conversation as one Handoff now (between turns)
  /new                  consolidate this session and start fresh
  ctrl+t                toggle the tasks panel · shift+tab cycles mode
  /clear                clear the screen
  /quit                 consolidate and exit
Anything else is a message to Dream. Ctrl-C interrupts a reply; Ctrl-D quits.
"""


@dataclass(frozen=True)
class QueuedPrompt:
    """Internal queue envelope; task identity never depends on prompt text."""
    text: str
    workflow_task_id: str
    workflow_attempt: int
    workflow_version: int
    workspace: str



def memory_label(text: str) -> str | None:
    """The owner's label for a session's memory (DREAM-185): one line of printable text, at most 120 characters;
    None when empty."""
    label = " ".join("".join(ch if ch.isprintable() else " " for ch in (text or "")).split())[:120].strip()
    return label or None

from .workflow_additions import WorkflowAdditions, ChatHistory, is_side_question


def _command_notice(app, message: str) -> None:
    """What a typed command could not do, said in the terminal and (DREAM-826) in the chat. The terminal alone had
    it: a command sent from the chat page was answered by nothing at all. A function, not a method: the command
    reader is also driven with a stand-in that has a renderer and nothing else of App's (DREAM-830)."""
    bus = getattr(app, 'bus', None)
    if bus is not None:
        bus.publish(Event("system", message))
    app.renderer.console.print(message, style="red", markup=False, emoji=False, highlight=False)


class App(WorkflowAdditions, AutomationControls, CouncilControls):
    def __init__(
        self,
        *,
        provider: str = "anthropic",
        model: str | None = None,
        consolidate_on_exit: bool = True,
        workspace: str | Path | None = None,
        moe: Any = None,
        gui: bool | None = None,
        bot: str | Path | None = None,
        shared_signin: bool = False,
    ):
        self.renderer = Renderer()
        self.renderer.workspace_getter = lambda: getattr(self, "workspace", None)  # a call shows its path inside the workspace
        # Dream Studio: a second VIEW of this session, in a browser pane. Off
        # unless asked for, and additive by construction — the bus drops events
        # rather than making the terminal wait on a browser (see gui/bus.py).
        self.gui_enabled = config.GUI if gui is None else gui
        self.studio: Any = None
        self._linked_messages = (LinkedMessages(os.environ['DREAM_DEEPSLEEP_NODE_ID'])
                                 if os.environ.get('DREAM_DEEPSLEEP_NODE_ID') else None)
        self._linked_capture = None
        self._gui_prompts: asyncio.Queue[str | QueuedPrompt | LinkedPrompt] = asyncio.Queue(maxsize=32)
        self._deferred_gui_prompt: str | QueuedPrompt | LinkedPrompt | None = None
        self._council_pending: CouncilRequest | None = None
        self._accepting_input = False
        from ..gui.bus import EventBus
        from ..gui.artifacts import ArtifactRegistry

        self.bus = EventBus()
        # What a turn builds (DREAM-233): pages the model writes, as artifacts with versions on disk; the Chat panel
        # and its cards come from the events this publishes. Fed from _render_event, read by Studio's content route.
        self.artifacts = ArtifactRegistry(lambda: self.workspace, lambda: self.engine.session_id if self.engine else "",
                                          self.bus.publish)
        # This session's errors, kept in FULL (the collapsed run line only shows a
        # short preview) so /errors can recall exactly what went wrong.
        self.session_errors: list[tuple[str, str]] = []
        self._verbose = False
        from dataclasses import replace
        moe = replace(moe, advisors=[], advisor_models={}, advisor_efforts={}) if moe is not None else None
        self.moe = moe
        self.shared_signin = bool(shared_signin)
        if moe is not None:
            provider = moe.orchestrator  # the council runs on the orchestrator engine
        self.provider = provider
        self.model = model
        self.provider_label = "Claude · Anthropic"
        self.provider_kind = provider
        self.consolidate_on_exit = consolidate_on_exit
        # "/quit save" / "/quit nosave" answer the save-to-memory question up front
        # (the desktop close dialog asks it); None = ask at shutdown.
        self._exit_consolidate: bool | None = None
        # DREAM-300: a Bots session (`--bot <home>`): the bot's folder, name and switches; None for every other session.
        if bot:
            from ..bots.mode import BotMode
            self.bot = BotMode.from_home(Path(bot).expanduser())
        else:
            self.bot = None
        self.workspace = (Path(workspace).expanduser().resolve() if workspace
                          else self.bot.work().resolve() if self.bot is not None else config.ROOT)
        if self.bot is None:
            # DREAM-259: opening a terminal workspace initializes canonical instructions,
            # even before the first model connection. Keep warnings for terminal and Studio.
            from ..core.project_bootstrap import initialize
            self.project_instruction_warnings = initialize(self.workspace)
        else:
            self.project_instruction_warnings = []   # a bot reads BOT.md, never project files; none are created in work/
        # This workspace's .dream/settings.json is the session's project settings file (DREAM-146).
        from ..core import settings as runtime_settings
        runtime_settings.set_workspace(self.workspace)
        self.mode = "accept-edits"  # the public default: a shell command asks first; shift+tab cycles ask → accept-edits → auto → plan
        self.engine: Engine | None = None
        self._settings_startup_id = "startup:" + secrets.token_hex(16)
        self._perm_lock = asyncio.Lock()  # one permission prompt at a time
        self._always_allow: set[str] = set()  # tools approved for the session
        # Ctrl-C bookkeeping: the innermost task an interrupt may cancel, and
        # whether the last turn ended that way.
        self._interrupt_target: asyncio.Task | None = None
        # Studio Stop owns the full turn even when a terminal prompt owns SIGINT.
        self._turn_interrupt_target: asyncio.Task | None = None
        self.interrupted = False
        self._status_broken = False  # the status panel raised; reported once
        # Session accounting for the status panel under the prompt. The tally is
        # the count (it never stops growing); the list is a bounded tail of names.
        self.activity_counts: dict[str, int] = {"created": 0, "edited": 0, "deleted": 0}
        self.activity: dict[str, list[str]] = {"created": [], "edited": [], "deleted": []}
        self.tool_count = 0
        self.changed_files: set[str] = set()
        self._pending_changed_files: dict[Any, set[str]] = {}
        self._recent_files: list[tuple[str, str]] = []  # (marker, name)
        # File activity classified at tool_use, keyed by tool id, committed to the
        # footer only when the tool_result comes back successful (not declined/errored).
        self._pending_activity: dict[Any, tuple[str, str]] = {}
        # Dream's own undo. A turn's writes fold into ONE checkpoint — opened at the
        # first write (a turn that changes nothing needs no undo point), sealed when
        # the turn ends so a restore can tell Dream's edit from a later one of the user's.
        self.checkpoints = checkpoints.default_store(workspace=self.workspace)
        self._turn_checkpoint: str | None = None
        self._session_automation = None
        self._active_loop = None  # set while an autonomous loop runs
        self._turn_label = ""  # the prompt line this turn's checkpoint is listed under
        # The cockpit: the visible memory map, the tasks panel, and the uncertainty
        # meter — fed from the event stream, rendered in the status panel.
        self.mindmap = MindMap()
        self.plan = PlanTracker()
        self.friction = FrictionMeter()
        self.meter = InferenceMeter()  # TTFT / tokens-per-second, fed every event
        self.show_monitor = config.MONITOR  # the right-side GPU/speed pane
        self.gpu: GpuSampler | None = None  # built in start() — discovery must not block boot
        self.show_tasks = False  # Ctrl+T expands optional tasks and telemetry.
        self.read_twice = False  # Read x2 for what is typed here; a DeepSleep tile's chip sets it (2026-10-10)
        # The prompt optimizer (the owner, 2026-10-11, as their Claude Code mod): off for a new session (the
        # owner, same day: confusing to anyone who does not know it is there) unless DREAM_PROMPT_OPTIMIZER=1;
        # the buttons on the prompt box's line (Ctrl+O, Ctrl+]) and /optimizer turn it on or off or send the
        # next message as typed.
        self.prompt_optimizer = os.environ.get("DREAM_PROMPT_OPTIMIZER", "0") == "1"
        self.optimizer_skip_once = False
        self._as_typed_once = False   # Edit on a rewrite: what comes back from the box goes as typed
        self._prefill = ""            # text the next prompt box starts with
        # The prompt box while a turn works (the owner, 2026-10-11, as in Claude Code): Enter sends what was typed
        # into the running turn when it can take it, else it waits and goes as the next prompt.
        self.turn_input = TurnInput(self._typed_during_turn)
        self.turn_input.on_change = self.renderer.refresh_live
        self.turn_input.keys = {"\x0f": self._toggle_optimizer, "\x1d": self._toggle_skip_once}  # Ctrl+O, Ctrl+]
        self.renderer.turn_input = self.turn_input
        self._typed_queue: list[str] = []
        self._typed_steered: list[tuple[Any, str, str]] = []   # (inbox, receipt id, text)
        self._typed_tasks: set[asyncio.Task] = set()
        self._turn_t0 = time.monotonic()  # start of the current turn, for the footer clock
        config.ensure_dirs()
        kb = KeyBindings()

        @kb.add("s-tab")  # Shift+Tab, Claude-Code style
        def _cycle_mode(event) -> None:
            self.mode = policy.next_mode(self.mode)
            event.app.invalidate()

        @kb.add("c-t")  # Ctrl+T expands or hides detailed tasks and telemetry
        def _toggle_tasks(event) -> None:
            self.show_tasks = not self.show_tasks
            event.app.invalidate()

        @kb.add("c-o")  # Ctrl+O (the [ Optimizer ] button) turns the prompt optimizer on or off
        def _optimizer_key(event) -> None:
            self._toggle_optimizer()
            event.app.invalidate()

        @kb.add("c-]", eager=True)  # Ctrl+] (the [ Skip next ] button): the next message goes as typed; eager: emacs
        # mode reads Ctrl+] as the start of a two-key character search and would swallow it
        def _skip_key(event) -> None:
            self._toggle_skip_once()
            event.app.invalidate()

        @kb.add("escape", eager=False, filter=has_focus(DEFAULT_BUFFER))
        def _cancel_wakeup(event) -> None:
            automation=self._automation(False)
            if automation is not None:
                count=automation.scheduler.cancel_pending_dynamic()
                if count:
                    automation.changed();self.renderer.system(f'Cancelled {count} pending self-paced loop(s).')

        @kb.add("enter", filter=has_focus(DEFAULT_BUFFER))
        def _submit_input(event) -> None:
            event.current_buffer.validate_and_handle()

        @kb.add("escape", "enter", filter=has_focus(DEFAULT_BUFFER))
        def _insert_newline(event) -> None:
            event.current_buffer.insert_text("\n")

        @kb.add(Keys.F24, filter=has_focus(DEFAULT_BUFFER))
        def _shift_enter(event) -> None:
            # Physical F24 remains ignored; only our modified-Enter sequence edits.
            if event.data == _SHIFT_ENTER_SEQUENCE:
                _insert_newline(event)

        self.session = PromptSession(
            multiline=True,
            history=ChatHistory(str(config.VAR_DIR / "history")),
            completer=TerminalCompleter(lambda: self.provider, lambda: self.engine.model),
            complete_while_typing=Condition(lambda: bool(getattr(self, "session", None))
                                          and self.session.default_buffer.text.startswith("/")),
            reserve_space_for_menu=5,
            complete_in_thread=True,
            bottom_toolbar=self._toolbar,
            key_bindings=kb,
            # noreverse: the panel sits on the terminal's own background, so it
            # blends with the theme instead of rendering as an inverted bar.
            style=Style.from_dict({"bottom-toolbar": "noreverse"}),
            # The monitor pane keeps ticking while idle at the prompt.
            refresh_interval=1.0,
        )
        # Keep status immediately below input; completion space is only reserved
        # for slash commands, not as a permanent empty block in every prompt.
        self.session.layout.current_window.dont_extend_height = Always()
        self.session.app.after_render += self._report_prompt_region

    @staticmethod
    def _report_prompt_region(app) -> None:
        """Let managed xterm resize transient input without reflowing old drafts.

        The offset is prompt_toolkit's rendered caret row relative to the input
        origin. Emitting after its output flush lets xterm mark that exact origin.
        Ordinary terminals ignore this private OSC; it never contains draft text.
        """
        state = "done" if app.is_done else str(app.renderer._cursor_pos.y)
        app.output.write_raw(f"\x1b]777;dream-prompt;{state}\x07")
        app.output.flush()

    # --- status bar ----------------------------------------------------------

    _MODE_COLOR = {  # prompt_toolkit (toolbar) colors
        "ask": "#f1a76a",
        "accept-edits": "ansigreen",
        "auto": "ansiyellow",
        "plan": "#f5dfb6",
    }
    _MODE_RICH = {  # rich (live footer) twins
        "ask": "#f1a76a",
        "accept-edits": "#34d399",
        "auto": "#fbbf24",
        "plan": "#f5dfb6",
    }
    _MUTED = "#a89a87"  # quiet warm gray for toolbar hints and separators

    def _status_data(self) -> dict:
        """One source of truth for the status panel — rendered two ways: as the
        prompt_toolkit toolbar at the prompt, as the rich live footer while working."""
        eng = self.engine
        ws = str(self.workspace).replace(str(Path.home()), "~")

        ctx_part = ""
        if eng.last_context_tokens is not None:
            win = getattr(eng.backend, "n_ctx", None) or (
                config.CONTEXT_WINDOW if self.provider_kind == "anthropic" else None
            )
            ctx_part = f" · ctx {eng.last_context_tokens / 1000:.1f}k"
            if win:
                ctx_part += f"/{win / 1000:.0f}k ({eng.last_context_tokens / win:.0%})"
        tokens = f"tokens Σ {eng.session_tokens / 1000:.1f}k{ctx_part}"
        automation=self._automation(False)
        if automation is not None:
            goal=automation.goal.status()
            if goal['condition'] and goal['state'] not in {'cleared','achieved','failed'}:
                tokens+=f" · goal {goal['state']} {int(goal['elapsed_s'])}s"
        if eng.total_cost_usd:
            tokens += f" · ${eng.total_cost_usd:.2f}"

        a = self.activity_counts
        if self._recent_files:
            recent = "   ".join(f"{m} {n}" for m, n in self._recent_files[-4:])
        else:
            recent = "no file activity yet"

        # Cockpit strips — rich Text for the live footer, plain twins for the toolbar.
        width = self.renderer.console.width
        mind_t = self.mindmap.strip()
        plan_t = self.plan.strip()
        mon = mon_pt = mon_compact = None
        if self.show_monitor:
            gsnap = self.gpu.snapshot() if self.gpu else None
            msnap = self.meter.snapshot()
            mon_rows = monitor_mod.build_rows(gsnap, msnap)
            mon = monitor_mod.rich_lines(mon_rows)
            mon_pt = monitor_mod.pt_lines(mon_rows)
            mon_compact = monitor_mod.compact_strip(gsnap, msnap)
        return {
            "mode_label": policy.MODE_LABEL[self.mode],
            "mode_color": self._MODE_RICH[self.mode],
            "ws": ws,
            "effort": _effort_label(eng.effort) if eng.effort else None,
            "effort_short": eng.effort,
            "created": a["created"],
            "edited": a["edited"],
            "deleted": a["deleted"],
            "tools": self.tool_count,
            "files_changed": len(self.changed_files),
            "tokens": tokens,
            "context": ctx_part.removeprefix(" · ") or "ctx --",
            "recent": recent,
            "mind": mind_t,
            "mind_plain": mind_t.plain,
            "plan_strip": plan_t,
            "plan_plain": plan_t.plain,
            "plan_panel": (
                self.plan.panel(width)
                if self.show_tasks and self.plan.has_tasks() else None
            ),
            "friction_spark": self.friction.sparkline(),
            "friction_label": self.friction.label(),
            "friction_reason": self.friction.reason(),
            "monitor": mon,
            "monitor_pt": mon_pt,
            "monitor_compact": mon_compact,
        }

    @staticmethod
    def _pt_line(*frags: tuple) -> tuple[str, int]:
        """(text, style?, bold?) fragments → (prompt_toolkit HTML, plain width).
        A '#hex' style becomes fg color, an ansi name becomes a tag. The plain
        width is what lets the toolbar compose two aligned columns."""
        parts: list[str] = []
        plain = 0
        for f in frags:
            txt = f[0]
            style = f[1] if len(f) > 1 else None
            bold = len(f) > 2 and f[2]
            plain += len(txt)
            esc = _html.escape(txt)
            if bold:
                esc = f"<b>{esc}</b>"
            if style and style.startswith("#"):
                esc = f'<style fg="{style}">{esc}</style>'
            elif style:
                esc = f"<{style}>{esc}</{style}>"
            parts.append(esc)
        return "".join(parts), plain

    def _note_status_error(self, exc: BaseException) -> None:
        """Record a status-panel failure ONCE. This runs on every rendered frame
        (several a second), so a repeat would bury the session in duplicates."""
        if self._status_broken:
            return
        self._status_broken = True
        self._record_error("(status panel)", f"{type(exc).__name__}: {exc}")

    def _toolbar(self) -> HTML:
        """The session panel under the prompt. prompt_toolkit does NOT contain an
        exception raised by a bottom_toolbar — one bad frame kills the prompt — so
        this degrades to a bare line instead of taking the REPL with it."""
        if not self.engine or not self.engine.store:
            return HTML(" Dream — starting… ")
        try:
            return self._build_toolbar()
        except Exception as e:
            self._note_status_error(e)
            return HTML(" Dream ")

    def _build_toolbar(self) -> HTML:
        """Minimal status by default; Ctrl+T expands bounded activity/telemetry."""
        d = self._status_data()
        color = self._MODE_COLOR[self.mode]
        width = shutil.get_terminal_size().columns
        def pt(row: Text) -> str:
            # Keep Rich's semantic spans when moving the same status to the
            # idle prompt; flattening to .plain loses effort/repo/context colors.
            fragments = []
            for segment in row.render(self.renderer.console):
                style = segment.style
                foreground = style.color.get_truecolor().hex if style and style.color else None
                fragments.append((segment.text, foreground, bool(style and style.bold)))
            return self._pt_line(*fragments)[0]

        if not self.show_tasks:
            rendered = [pt(row) for row in minimal_status(d, width)]
            # The prompt box's bottom line, atop the status rows (its top line is renderer.sep()).
            return HTML(pt(framed_rule(width, self._optimizer_label())) + "\n" + "\n".join(rendered))
        rule = pt(framed_rule(width, self._optimizer_label(), 0.55))
        left: list[tuple[str, int]] = []
        line1: list[tuple] = [
            (" ", None),
            (f"⏵⏵ {d['mode_label']}", color, True),
            (f" · shift+tab cycles · ws {d['ws']}", self._MUTED),
        ]
        if d.get("effort"):
            line1.append((f" · effort {d['effort']}", self._MUTED))
        left.append(self._pt_line(*line1))
        line2: list[tuple] = [(" ", None)]
        for i, (label, count, tcolor) in enumerate((
            ("created", d["created"], "ansigreen"),
            ("edited", d["edited"], "ansiyellow"),
            ("deleted", d["deleted"], "ansired"),
            ("tools", d["tools"], "ansicyan"),
        )):
            if i:
                line2.append((" │ ", self._MUTED))
            # Zero tallies stay muted; color arrives with the first count.
            line2.append((f"{label} {count}", tcolor if count else self._MUTED))
        line2.append((" │ ", self._MUTED))
        line2.append((d["tokens"], "#edbd62"))
        left.append(self._pt_line(*line2))
        left.append(self._pt_line((f" {d['recent']}", self._MUTED)))
        # Cockpit strips (plain twins of the rich footer): plan · mind · friction.
        if d.get("plan_plain"):
            left.append(self._pt_line((f" {d['plan_plain']}", "#edbd62")))
        if d.get("mind_plain"):
            left.append(self._pt_line((f" {d['mind_plain']}", self._MUTED)))
        if d.get("friction_spark") or d.get("friction_label"):
            fr = f'friction {d.get("friction_spark", "")} {d.get("friction_label", "")}'
            if d.get("friction_reason"):
                fr += f'  ⚠ {d["friction_reason"]}'
            left.append(self._pt_line((f" {fr}", self._MUTED)))
        mon_pt = d.get("monitor_pt")
        if mon_pt and width >= monitor_mod.MIN_TWO_COL:
            body = monitor_mod.compose_pt(left, mon_pt, width)
        else:
            lines = [h for h, _ in left]
            if mon_pt and d.get("monitor_compact"):
                lines.append(self._pt_line((f" {d['monitor_compact']}", self._MUTED))[0])
            body = "\n".join(lines)
        body = "\n".join(monitor_mod.fit_pt(line, width)[0] for line in body.split("\n"))
        return HTML(rule + "\n" + body)

    def _footer(self):
        """The same panel as a rich renderable — pinned live under the feed while
        a turn works, with the gerund + elapsed clock animating in place. Guarded
        like the toolbar: a bad frame must cost the panel, not the turn."""
        try:
            d = self._status_data()
            d["gerund"] = self.renderer.gerund
            d["elapsed"] = time.monotonic() - self._turn_t0
            width = self.renderer.console.width
            if not self.show_tasks:
                # The same prompt box while a turn works, so idle and working keep one geometry.
                return Group(*self._turn_box(width), framed_rule(width, self._optimizer_label()),
                             *minimal_status(d, width, ascii_only=True))
            return Group(*self._turn_box(width), build_footer(d, width))
        except Exception as e:
            self._note_status_error(e)
            return Text(f" ✻ {self.renderer.gerund}…", style="dim")

    def _toggle_optimizer(self) -> None:
        self.prompt_optimizer = not self.prompt_optimizer

    def _toggle_skip_once(self) -> None:
        if self.prompt_optimizer:
            self.optimizer_skip_once = not self.optimizer_skip_once

    def _optimizer_label(self) -> Text:
        """The prompt optimizer's two buttons on the prompt box's bottom line (the owner, 2026-10-11, as in their
        Claude Code mod). A DeepSleep tile makes them clickable (deepsleep.js); a click sends Ctrl+O or Ctrl+]."""
        on = Text("[ Optimizer: on ]" if self.prompt_optimizer else "[ Optimizer: off ]",
                  style="bold #edbd62" if self.prompt_optimizer else "#a89a87")
        if self.prompt_optimizer:
            on.append("  ")
            on.append("[ Skip next: on ]" if self.optimizer_skip_once else "[ Skip next: off ]",
                      style="bold #edbd62" if self.optimizer_skip_once else "#a89a87")
        return on

    def _turn_box(self, width: int) -> list[Text]:
        """The prompt box while a turn works: what waits for the turn's end, the top line and what is being typed.
        The bottom line is the footer's labelled one."""
        rows = []
        for text in self._typed_queue[:3]:
            row = Text("  queued › ", style="dim")
            row.append(" ".join(text.split()), style="#a89a87")
            row.truncate(width, overflow="crop")
            rows.append(row)
        if len(self._typed_queue) > 3:
            rows.append(Text(f"  +{len(self._typed_queue) - 3} more queued", style="dim"))
        rows.append(brand_rule(width, PROMPT_FRAME))
        # Each typed line on its own row, as at the prompt between turns (Shift+Enter, 2026-10-11); the last six show.
        lines = self.turn_input.text.split("\n")
        hidden = max(0, len(lines) - 6)
        room = max(1, width - 7)
        for index, part in enumerate(lines[hidden:]):
            row = Text()
            if index == 0:
                row.append("you", style=f"bold {_VIOLET}")
                row.append(" › ", style="#ee8b42")
            else:
                row.append("      ")
            if index == 0 and hidden:
                row.append(f"({hidden} more above) ", style="dim")
            last = index == len(lines) - hidden - 1
            row.append(part if len(part) <= room else (".." + part[-(room - 2):] if last else part[:room]))
            if last:
                row.append(" ", style="reverse")
                if not self.turn_input.text:
                    row.append(" type here: Enter sends it to the agent now", style="dim")
            row.truncate(width, overflow="crop")
            rows.append(row)
        return rows

    # --- interrupts ----------------------------------------------------------

    def _on_sigint(self, signum, frame) -> None:
        """Ctrl-C cancels the in-flight task and nothing else. The REPL task is
        never the target — Ctrl-D and /quit stay the only deliberate exits."""
        task = self._interrupt_target
        if task is None or task.done():
            stop = getattr(self, "_serve_stop", None)
            if stop is not None:    # --serve: with nothing in flight, Ctrl-C (or kill -INT) ends the session
                with contextlib.suppress(RuntimeError):
                    self._serve_loop.call_soon_threadsafe(stop.set)
            return
        task.cancel()
        try:  # the loop may be parked in select() with a long timeout
            task.get_loop().call_soon_threadsafe(lambda: None)
        except RuntimeError:
            pass

    @contextlib.contextmanager
    def _sigint_cancels(self, task: asyncio.Task | None):
        """Own SIGINT, aimed at `task` — the innermost thing that can be
        abandoned (this turn, or the question holding stdin). None disarms it.

        asyncio.run installs a handler that cancels the MAIN task: the REPL
        itself. A Ctrl-C mid-turn therefore never reaches run()'s
        `except KeyboardInterrupt` — it arrives as CancelledError and unwinds
        through the `finally` that consolidates memory and unloads the GPUs, so
        interrupting a reply ends the whole session. Taking the signal ourselves
        is the only way to make Ctrl-C mean "this turn", not "this session".

        Nests: the inner block restores the outer block's handler and target.
        run() holds a disarmed outer one for the whole session, because arming
        only at turn start leaves a few milliseconds where asyncio.run's handler
        is still the one on duty."""
        prev_target, self._interrupt_target = self._interrupt_target, task
        try:
            prev_handler = signal.signal(signal.SIGINT, self._on_sigint)
            installed = True
        except (ValueError, OSError):  # not the main thread — leave SIGINT alone
            prev_handler, installed = None, False
        try:
            yield
        finally:
            if installed:
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(
                        signal.SIGINT, prev_handler or signal.default_int_handler)
            self._interrupt_target = prev_target

    async def _run_turn(self, coro):
        """Run a turn as its own task, so a Ctrl-C cancels IT and the REPL loop
        survives. Sets self.interrupted; returns the coroutine's result, or None
        when the turn was interrupted."""
        self.interrupted = False
        task = asyncio.ensure_future(coro)
        previous_turn = getattr(self, "_turn_interrupt_target", None)
        if previous_turn is None or previous_turn.done():
            self._turn_interrupt_target = task
        if getattr(self, "_stop_requested", False):
            self._stop_requested = False      # DREAM-436: Stop pressed while this turn was preparing
            task.cancel()
        try:
            with self._sigint_cancels(task):
                return await task
        except asyncio.CancelledError:
            if not _own_cancel():
                raise  # the REPL itself is being torn down — let it
        except KeyboardInterrupt:
            # Only reachable where the handler above couldn't install (a REPL
            # driven off the main thread), so the turn must be stopped by hand.
            task.cancel()
        finally:
            self._turn_interrupt_target = previous_turn
        self.interrupted = True
        return None

    @staticmethod
    def _read_line(prompt: str, stop: threading.Event) -> str | None:
        """input(), but abandonable. A plain input() off-thread cannot be
        cancelled: the worker stays parked on stdin forever and steals keystrokes
        from the next prompt. Polling lets an interrupted question hand the
        terminal back. None = EOF (Ctrl-D) or abandoned."""
        sys.stdout.write(prompt)
        sys.stdout.flush()
        while not stop.is_set():
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.1)
            except (OSError, ValueError):  # stdin isn't selectable — read it straight
                return sys.stdin.readline() or None
            if ready:
                return sys.stdin.readline() or None
        return None

    async def _read_answer(self, prompt: str) -> str | None:
        """Ask a question at the terminal. Ctrl-C answers it (None) rather than
        unwinding the session, and stdin is released on every exit path."""
        studio = getattr(self, "studio", None)
        # A bot's question goes to Studio with or without a client (DREAM-300, C1): the request waits in Studio's
        # pending list and is replayed to the runner when it subscribes; a bot's terminal is a pty nobody reads.
        if studio is not None and (studio.client_count or getattr(self, "bot", None) is not None):
            question = studio.request_permission("Confirm action", {}, prompt.strip(), {"y": "Yes", "n": "No"})
            if getattr(self, "bot", None) is None:
                return await question
            from ..bots import policy as bot_policy     # the backstop of plan D8 (A3): no answer in 30 minutes is a Deny
            return await bot_policy.bounded(question, expired=lambda: self.renderer.system("No answer in 30 minutes; treated as Deny."))
        self.renderer.force_echo_on()  # the Live footer leaves echo suppressed
        stop = threading.Event()
        task = asyncio.ensure_future(asyncio.to_thread(self._read_line, prompt, stop))
        answer = None
        try:
            with self._sigint_cancels(task):
                answer = await task
                return answer
        except asyncio.CancelledError:
            if not _own_cancel():
                raise
            return None
        finally:
            stop.set()
            if answer is None:
                # No Enter was echoed: leave the question's row, or the footer is redrawn beside the question.
                sys.stdout.write("\n")
                sys.stdout.flush()

    # --- permissions ---------------------------------------------------------

    def _always_key(self, tool_name: str, tool_input: dict) -> str:
        """The key a session-wide 'always' approval is remembered under. Shell is
        scoped to the exact command — approving `git status` once must never
        greenlight a later `rm -rf …`. computer_action is scoped to its target as
        observed -- the target and its identity: a browser target's page origin, a
        desktop target's window with its owner (pid, WM_CLASS) -- so one "always" on
        a canvas must not drive every window or page the model attaches to later,
        nor the same target once it shows another origin or another window
        (DREAM-187). Everything else is keyed by tool name."""
        if policy.capability(tool_name) == policy.SHELL:
            return f"{tool_name}\x00{tool_input.get('command', '')}"
        if tool_name in {"computer_action", f"mcp__{config.MCP_SERVER_NAME}__computer_action"}:
            target = str(tool_input.get('target_id', ''))
            return f"{tool_name}\x00{target}\x00{self._target_identity(target)}"
        if tool_name in policy.OWN_QUESTIONS:
            # DREAM-792/793: Dream's own questions about a connected app are never kept by this prompt (see
            # _decide's boundary). Should one ever be, it covers exactly what was asked and nothing else.
            import json as _json
            return f"{tool_name}\x00{_json.dumps(tool_input, sort_keys=True, default=str)}"
        return tool_name

    def _target_identity(self, target_id: str) -> str:
        """The target as the session's computer last observed it (Computer.identity): a browser target's
        page origin, a desktop target's window with its owner. 'unknown' when no owned target is behind
        the ID -- such an action fails at the tool, so a grant keyed to it drives nothing."""
        computer = getattr(getattr(getattr(self, "engine", None), "_tool_context", None), "computer", None)
        identity = computer.identity(target_id) if computer is not None else None
        return identity if identity is not None else "unknown"

    async def _permission(self, tool_name: str, tool_input: dict) -> bool:
        why: list[str] = []
        granted = await self._decide_permission(tool_name, tool_input, why)
        if not granted and why:   # Dream refused, not the owner: the model hears the reason (DREAM-085)
            from ..core.permission_refusal import PermissionRefused
            raise PermissionRefused(why[-1])
        if granted:
            # The last moment guaranteed to run BEFORE the tool does — snapshot any
            # later and the "undo" records the file Dream has already changed.
            await self._snapshot(tool_name, tool_input)
        return granted

    async def _snapshot(self, tool_name: str, tool_input: dict) -> None:
        """Record the pre-write state of the files this tool is about to change.
        The read-and-hash runs off the event loop so a big file can't stall the
        stream that's still rendering."""
        # Deletes are snapshotted too, so a single-file delete_file is one
        # checkpoint_restore away. (A folder is recorded as skipped by the
        # checkpoint — not restorable — which the tool's description does not
        # promise.)
        if policy.capability(tool_name) not in (policy.WRITE, policy.DESTRUCTIVE):
            return
        # policy resolves a tool's path operands the same way the tools execute
        # them; a second implementation here could drift and snapshot the wrong file.
        paths = policy._paths(tool_input, self.workspace)
        if not paths:
            return
        # DREAM-553: one snapshot at a time. Two helpers approved at the same moment both read "no checkpoint yet"
        # while the first was still being taken, each started one, and the turn kept only the last.
        lock = getattr(self, "_checkpoint_lock", None)
        if lock is None:
            lock = self._checkpoint_lock = asyncio.Lock()
        async with lock:
            try:
                self._turn_checkpoint = await asyncio.to_thread(
                    self.checkpoints.take,
                    self._turn_label or "turn",
                    paths,
                    self._turn_checkpoint,
                )
            except OSError as e:
                self._record_error("(checkpoint)", f"snapshot failed — {type(e).__name__}: {e}")

    async def _seal_checkpoint(self) -> None:
        """Record what Dream LEFT, at the end of the turn. Without it a restore
        can't tell Dream's write from an edit the user made afterwards, so it refuses
        to touch the file at all."""
        cid, self._turn_checkpoint = self._turn_checkpoint, None
        if cid is None:
            return
        try:
            await asyncio.to_thread(self.checkpoints.seal, cid)
        except (OSError, KeyError) as e:
            self._record_error("(checkpoint)", f"seal failed — {type(e).__name__}: {e}")

    @property
    def _loop_workspace(self):
        """The active autonomous loop's scratch directory, if one is running."""
        loop = getattr(self, "_active_loop", None)
        if loop is not None and hasattr(loop, 'active_loop'):
            loop = loop.active_loop
        return getattr(loop, "workspace", None) if loop else None

    async def _decide_permission(self, tool_name: str, tool_input: dict, why: list[str] | None = None) -> bool:
        def refuse(reason: str) -> bool:   # Dream's own refusal, recorded for _permission (DREAM-085)
            if why is not None:
                why.append(reason)
            return False
        engine = getattr(self, "engine", None)
        loop_dir = self._loop_workspace
        if loop_dir is not None and policy.capability(tool_name) in (policy.WRITE, policy.DESTRUCTIVE):
            targets = policy._paths(tool_input, self.workspace)
            if any(path.is_relative_to(loop_dir) and path != loop_dir / "progress.md" for path in targets):
                self.renderer.system("Run records and acceptance criteria are managed by Dream; write progress.md instead.")
                return refuse("Dream manages this run's records and acceptance criteria; write progress.md instead")
        bot = getattr(self, "bot", None)
        bot_ask = None
        if bot is not None:
            # DREAM-300: the bot-mode rules (dream/bots/policy.py) come first. A deny is refused here, before Dream's
            # policy; an ask turns an allow below into a question.
            verdict = bot.refuse(tool_name, tool_input, self.workspace)
            if verdict is not None and verdict[0] == "deny":
                self.renderer.system(f"✗ {tool_name.split('__')[-1]} blocked — {verdict[1]}")
                return refuse(verdict[1])
            bot_ask = verdict[1] if verdict is not None else None
        native_shell = tool_name in {"run_bash", f"mcp__{config.MCP_SERVER_NAME}__run_bash"}
        scope = getattr(engine, "execution_scope", None)
        capability = getattr(engine, "execution_capability", None)
        if (native_shell and self.mode != "plan" and scope is not None
                and scope.workspace == self.workspace
                and (capability is None or not capability.enforces(scope))):
            from ..core.execution import probe_sandbox
            mode, workspace = self.mode, self.workspace
            engine_workspace = getattr(engine, "workspace", None)
            refreshed = await probe_sandbox(scope)
            # A probe is evidence for the captured executor only. The user can
            # change sessions, modes or scope while that asynchronous check runs.
            if (getattr(self, "engine", None) is not engine or self.mode != mode
                    or self.workspace != workspace
                    or getattr(engine, "workspace", None) != engine_workspace
                    or getattr(engine, "execution_scope", None) != scope):   # by value: frozen dataclass (DREAM-088)
                self.renderer.system("Shell authorization changed during the sandbox check; retry in the current session and scope.")
                return refuse("shell authorization changed during the sandbox check; retry in the current session and scope")
            engine.execution_capability = refreshed
        # No shell sandbox (2026-10-11): decide as run_bash itself does, without the sandbox probe's evidence -- with it,
        # Ask and Accept edits ran read-only commands unasked (`cat ~/.ssh/...` included) on the host.
        decision, reason = policy.decide(tool_name, tool_input, self.mode, self.workspace,
                                       execution_scope=getattr(engine, "execution_scope", None))
        if bot_ask and decision == "allow":
            decision, reason = "ask", bot_ask
        capability = getattr(engine, "execution_capability", None)
        # Dream has no shell sandbox (the owner, 2026-10-11): a native shell command always runs on the host.
        uncontained = native_shell
        if decision == "allow":
            return True
        if decision == "deny":
            self.renderer.system(f"✗ {tool_name.split('__')[-1]} blocked — {reason}")
            return refuse(f"blocked by Dream's policy: {reason}")
        # Boundary writes retain their own prompts. Explicit native Bash grants
        # below are exact-command/session scoped and distinguish host access.
        boundary = reason.startswith("outside workspace")
        if bot_ask:
            boundary = True   # M4: a bot's ask never offers "Allow this session"; the grant is keyed by tool name
        if tool_name in policy.OWN_QUESTIONS:
            # DREAM-792/793: Dream's own question about a connected app (open this skill, open this page, give
            # this answer). It is answered each time it is asked: no "Allow this session" is offered and this
            # prompt keeps nothing. What a yes holds for is Dream's to keep, bound to what was asked.
            boundary = True
        host_option = native_shell and not getattr(getattr(engine, "execution_scope", None), "red_team", False)
        # ...except the loop's own scratch directory. `var/loops/<run>/` is created
        # BY Dream for this run and holds progress.md, which the loop instructs the
        # worker to keep current and which the independent grader reads. It sits
        # outside the session workspace, so every write to it hit this boundary and
        # asked — and in headless `--loop` there is nobody to ask, so it was denied.
        # The loop then ran with its own deliverable file unwritable. Dream's own
        # run directory is not user data; writing there is not a boundary crossing.
        # A bot's ask (DREAM-300) is not that case: re-deciding it against the loop's
        # folder would allow every read, so it goes on to the question.
        if boundary and not bot_ask and self._loop_workspace is not None and not native_shell:
            inner, _ = policy.decide(tool_name, tool_input, self.mode, self._loop_workspace)
            if inner == "allow":
                return True
        key = self._always_key(tool_name, tool_input)
        # Native shell grants are explicit, exact-command and executor-scoped.
        # (No shell sandbox: every grant here is a host grant, for this exact command in this session.)
        captured = (engine, self.mode, self.workspace, scope,
                    getattr(engine, 'workspace', None), capability)
        def unchanged():
            # Scope and capability are frozen dataclasses: a re-probe of the same sandbox is a NEW object with the
            # same evidence, not a change of authorization -- compared by identity, the first shell command of a
            # session was refused right after the owner approved it (DREAM-088, 2026-09-23 08:21 and 09:46).
            return (getattr(self, 'engine', None) is captured[0]
                    and self.mode == captured[1] and self.workspace == captured[2]
                    and getattr(engine, 'execution_scope', None) == captured[3]
                    and getattr(engine, 'workspace', None) == captured[4]
                    and getattr(engine, 'execution_capability', None) == captured[5])
        effect = policy._shell_effect(str(tool_input.get('command') or ''), self.workspace)[0] if native_shell else None
        remember_native = bool(native_shell and scope is not None
                               and scope.workspace == self.workspace
                               and getattr(engine, 'workspace', None) == self.workspace
                               and not scope.red_team and not effect)
        remember_host = remember_native and host_option
        host_key = 'host\x00' + f'{id(engine)}\x00{self.workspace}\x00{scope!r}\x00{key}'
        # Serialize prompts so concurrent sub-agent requests don't race on stdin.
        async with self._perm_lock:
            if native_shell and not unchanged():
                self.renderer.system('Shell authorization changed while waiting; retry in the current session and scope.')
                return refuse('shell authorization changed while the prompt was waiting; retry in the current session and scope')
            if remember_host and host_key in self._always_allow:
                engine.approve_command(str(tool_input.get('command') or ''), uncontained=True)
                return True
            if not native_shell and not boundary and key in self._always_allow:
                return True
            desc = summarize_tool_input(tool_name, tool_input)
            if reason:
                desc += f"\n{'⚠ ' if boundary else 'Approval reason: '}{reason}"
            if native_shell:
                desc += ("\nDream has no shell sandbox: the command runs on this computer with your normal access. "
                         "A once choice does not remember approval. An always choice remembers only this exact "
                         "command in this workspace for this session, not other commands or future sessions.")
            if tool_name in {"computer_action", f"mcp__{config.MCP_SERVER_NAME}__computer_action"}:
                desc += ("\nAn always choice remembers only this target as it is now (this page origin, or this window and "
                         "its owner) for this session; another window, another origin or a changed window asks again.")
            # The live footer owns the bottom of the screen; hand it back to
            # stdin for the duration of the question.
            self.renderer.live_pause()
            try:
                self.renderer.permission_request(tool_name, desc)
                choices = ("  allow? [y]es / [n]o: " if boundary
                           else "  allow? [y]es / [n]o / [a]lways this session: ")
                if native_shell:
                    choices = ('  run? [y]es once / [n]o' + (' / [a]lways this exact command this session' if remember_host
                                                             else '') + ': ')
                studio = getattr(self, "studio", None)
                from contextlib import nullcontext
                timing = getattr(engine, "turn_timing", None)
                with timing.phase("approval_wait") if timing else nullcontext():
                    if studio is not None and (studio.client_count or bot is not None):   # a bot always asks Studio (C1)
                        buttons = {"y": "Run once" if native_shell else "Allow once", "n": "Deny"}
                        if remember_host:
                            buttons['a'] = 'Always allow this command (session)'
                        if not native_shell and not boundary:
                            buttons["a"] = "Allow this session"
                        request = studio.request_permission(tool_name, tool_input, desc, buttons)
                        if bot is not None:     # the backstop of plan D8 (A3): no answer in 30 minutes is a Deny
                            from ..bots import policy as bot_policy
                            request = bot_policy.bounded(request, expired=lambda: self.renderer.system("No answer in 30 minutes; treated as Deny."))
                        ans = await request
                    else:
                        ans = await self._read_answer(choices)
            finally:
                self.renderer.live_resume()
            if ans is None:  # Ctrl-C / Ctrl-D at the question means no
                return False
            if native_shell and not unchanged():
                self.renderer.system('Shell authorization changed during approval; retry in the current session and scope.')
                return refuse('shell authorization changed during approval; retry in the current session and scope')
            ans = ans.strip().lower()
            if ans in ('a', 'always', 'ha') and remember_host:
                engine.approve_command(str(tool_input.get('command') or ''), uncontained=True)
                self._always_allow.add(host_key)
                return True
            if ans in ("a", "always") and not native_shell and not boundary:
                self._always_allow.add(key)
                return True
            if ans in ("a", "always", "ha"):   # an "always" answer this prompt did not offer: not a No
                return refuse(f"'{ans}' is not an option for this command; choose run once or deny")
            approved = ans in ("y", "yes")
            if approved and uncontained:
                engine.approve_command(str(tool_input.get("command") or ""), uncontained=True)
            return approved

    # --- lifecycle -----------------------------------------------------------

    def _boot_engine(self) -> Engine:
        """Build an Engine bound to THIS app's provider + workspace. The one place
        engines are constructed, so a fresh session (via /new) can never drift back
        to the default provider (Claude) or Dream's own repo."""
        context_self_edit = getattr(self, 'initial_context_self_edit', None)
        if context_self_edit is not None and type(context_self_edit) is not bool:
            raise ValueError('CLM must be on or off for this conversation.')
        context_management = getattr(self, 'initial_context_management', None)
        if context_management is not None:
            from ..core.context_maintenance import validate_config
            validate_config(context_management)
        engine = Engine(
            provider=self.provider, model=self.model,
            can_use_tool=self._permission, workspace=self.workspace,
            mode_getter=lambda: self.mode,  # lets a CLI backend track the sandbox to the mode
            moe=self.moe,
            shared_signin=getattr(self, "shared_signin", False),
            emit=self._render_event,  # Studio tools open artifacts in the user's panel this way
            bot=getattr(self, "bot", None),  # DREAM-300: a bot session's own prompt tier and tool set
        )
        engine._mcp_task_conversation = self._managed_app_task_conversation()
        engine.context_self_edit_override = context_self_edit
        if context_management is not None:
            engine.context_management_override = dict(context_management)
        initial_effort = getattr(self, "initial_effort", None)
        if initial_effort is not None:
            from ..core.council_config import validate_effort
            validate_effort(engine.provider.key, initial_effort, engine.model)
            engine.effort = initial_effort
        return engine

    def _reset_session_accounting(self) -> None:
        """A fresh session starts with an empty panel and no carried-over approvals."""
        self._automation_reset()
        self._reset_workflow_additions()
        self._project_restored_context = None
        self._active_project_id = None
        self._always_allow = set()
        self.activity_counts = {"created": 0, "edited": 0, "deleted": 0}
        self.activity = {"created": [], "edited": [], "deleted": []}
        self.tool_count = 0
        self.changed_files: set[str] = set()
        self._pending_changed_files: dict[Any, set[str]] = {}
        self._recent_files = []
        self._pending_activity = {}
        self.session_errors = []  # /errors must not carry a prior session's failures
        self._status_broken = False  # a fresh session may report a bad panel again
        self.mindmap = MindMap()
        self.plan = PlanTracker()
        self.friction = FrictionMeter()
        self.meter = InferenceMeter()

    async def start(self) -> None:
        for warning in getattr(self, "project_instruction_warnings", ()):
            self.renderer.system(warning)
            self.session_errors.append(("project instructions", warning))
        from ..core.settings import apply_saved_output
        apply_saved_output()    # a saved output.max_tokens (/maxtokens --save), unless DREAM_MAX_TOKENS is set
        self.engine = self._boot_engine()
        await self.engine.start()
        self._bind_workspace_state()
        self._bind_automation()
        self._bind_session_agents()
        await self._associate_project_on_start()
        self.provider_label = self.engine.provider_label
        self.provider_kind = self.engine.provider.key
        await self._start_monitor()
        await self._start_studio()
        self._welcome()
        self._settings_start_notes()
        try:  # seed the mind map with what's top-of-mind at wake-up (dim, not lit)
            self.mindmap.seed(self.engine.store.top_memories(limit=8))
        except Exception:
            pass

    def _settings_start_notes(self) -> None:
        """The settings notes at session start (DREAM-147): an ignored project file, roles this backend does not
        apply. The OpenAI-compatible backend says them itself at its first request (role_notes at connect); the
        Anthropic SDK and the CLI backends have no such moment, so the App says them here, the way it shows any
        note of Dream's own: in the terminal and on Studio's bus. An unusable Council file (DREAM-148) is said here
        on every backend: no backend says it, and before, the saved Council was just silently off."""
        from ..core import moe, settings as runtime_settings
        from ..core.backends.openai_compat import OpenAICompatBackend
        from ..core.profiles import printable
        # Studio starts after the engine, so replay initialization warnings to its bus.
        # The terminal already saw these before the model connection.
        for warning in getattr(self, "project_instruction_warnings", ()):
            self.bus.publish(Event("system", warning))
        notes = []
        if not isinstance(getattr(self.engine, "backend", None), OpenAICompatBackend):
            notes += runtime_settings.role_notes(self.engine.provider.key)
        for note in notes:
            note = printable(note)          # nothing from a settings file reaches the console or the pane raw
            self.renderer.system(note)
            self.bus.publish(Event("system", note))

    def _welcome(self) -> None:
        eng = self.engine
        self.renderer.show_logo()
        s = eng.stats()
        engine_label = getattr(self, "provider_label", "Claude · Anthropic")
        if getattr(self, "provider_kind", "anthropic") == "machx":
            engine_label += "  ⚡ local"
        from ..core.settings import semantic_search
        if semantic_search():
            recall = "hybrid — keyword + semantic" + (" + rerank" if config.RERANK else "")
        else:
            recall = "keyword (FTS5)"
        rows = [
            ("engine", engine_label),
            (
                "memory",
                f"{s.get('memories', 0)} memories "
                f"({s.get('semantic', 0)}s · {s.get('procedural', 0)}p · "
                f"{s.get('episodic', 0)}e) · {s.get('sessions', 0)} sessions",
            ),
            ("recall", recall),
            ("session", eng.session_id),
        ]
        notes = []
        if eng.imported_memories:
            notes.append(f"imported {eng.imported_memories} memory file(s) from disk")
        prev = eng.store.previous_session(eng.session_id)
        if prev and prev.get("summary"):
            last = prev["summary"]
            # One line, no wrap — the panel stays tidy at typical widths.
            notes.append(f"last time · {last[:84] + '…' if len(last) > 84 else last}")
        if eng.tool_warnings:
            notes.append(f"⚠ {len(eng.tool_warnings)} tool source(s) not loaded (named below)")
        warning = getattr(eng, "memory_unavailable", "")
        if warning:
            rows = [row for row in rows if row[0] not in ("memory", "recall")]
            if getattr(self, "_memory_notice_session", None) != eng.session_id:
                notes.append(warning)
                self.bus.publish(Event("system", warning))
                self._memory_notice_session = eng.session_id
        self.renderer.welcome(rows, notes)
        # DREAM-798: the banner said "see logs" and there was no log. Each one is named, with its own reason
        # (a tool that ships in Dream's custom folder waits for the owner's review before it is imported).
        for warning in eng.tool_warnings[:8]:
            self.renderer.system(f"not loaded · {str(warning)[:240]}")

    async def run_autonomous(self, goal: str, max_iterations: int | None = None, *,
                             resume_run_id: str | None = None, resume_note: str | None = None,
                             reconciled_actions: dict[str, str] | None = None) -> None:
        """Headless: boot, drive the autonomous loop toward a goal, consolidate, exit."""
        await self.start()
        try:
            options = {"resume_run_id": resume_run_id, "resume_note": resume_note, "reconciled_actions": reconciled_actions} if resume_run_id else {}
            await self._loop(goal, max_iterations, **options)
        finally:
            await self._shutdown()

    async def run_phase_schedule(self, plan, **resume_options) -> None:
        """Headless operator-selected schedule; startup never generates its plan."""
        try:
            await self.start()
            from ..core.phase_runner import PhaseRunner
            runner = PhaseRunner(self.engine, plan.phases, goal=plan.goal, project=plan.project,
                limits=plan.limits, state_dir=config.LOOP_DIR / 'schedules', on_event=self._loop_sink)
            self._active_loop = runner
            self._turn_t0 = time.monotonic()
            self._turn_label = f"schedule: {_first_line(plan.goal)}"
            self.meter.turn_start()
            self.renderer.live_begin(self._footer)
            self.renderer.working()
            try:
                result = await self._run_turn(runner.run(**resume_options))
            finally:
                self._active_loop = None
                self.renderer.live_end()
                self.meter.turn_end()
                self._pending_activity.clear()
                self._pending_changed_files.clear()
                await self._seal_checkpoint()
            if self.interrupted:
                schedule_id = getattr(getattr(runner, '_journal', None), 'run_id', None)
                self.renderer.system(f"Schedule interrupted: {schedule_id or 'not created'}. Inspect its saved state before explicit resume.")
                print("DREAM_SCHEDULE_RESULT_JSON: " + json.dumps({
                    'status': 'stopped', 'schedule_id': schedule_id,
                    'completed_phases': None, 'current_run_id': None,
                    'scope': 'caller interruption; inspect recorded schedule state'}, sort_keys=True), flush=True)
                return
            self.renderer.end_line()
            self.renderer.rule(f"schedule {result.status} · {result.completed_phases} checked phases")
            if result.message:
                self.renderer.info(result.message)
            self.renderer.system(f"schedule: {result.schedule_id} · resume with the same --phase-plan")
            print("DREAM_SCHEDULE_RESULT_JSON: " + json.dumps({
                'status': result.status, 'schedule_id': result.schedule_id,
                'completed_phases': result.completed_phases, 'current_run_id': result.current_run_id,
                'scope': 'checked phase records; endurance remains unqualified'}, sort_keys=True), flush=True)
        finally:
            # Checkpointed headless execution does not authorize another model
            # pass or an interactive prompt after its result or startup failure.
            await self._shutdown(allow_consolidation=False)

    def _announce_serving(self) -> bool:
        """--serve (DREAM-798): plain lines, never wrapped, the last thing printed at start, for whoever (or
        whatever) started Dream to pass on. False when there is no page to serve."""
        if self.studio is None:
            port, taken = int(getattr(config, "GUI_PORT", 0) or 0), False
            if port:
                import socket
                with socket.socket() as probe:
                    try:
                        probe.bind(("127.0.0.1", port))
                    except OSError:
                        taken = True
            if taken:
                print(f"Dream is not serving its interface: port {port} is already in use on this machine. Set "
                      "DREAM_GUI_PORT to a free port, or leave it unset and Dream picks one. Dream is closing.",
                      flush=True)
            else:
                print("Dream is not serving its interface ("
                      + (getattr(self, "_studio_error", "") or "it did not start") + "). Dream is closing.", flush=True)
            return False
        print("Dream is serving its interface. Open this address in a browser, key and all:\n"
              f"{self.studio.url}\n"
              "This shell is not read (the commands named above are for a terminal). Stop Dream with Ctrl-C or kill.",
              flush=True)
        return True

    async def run(self) -> None:
        await self.start()
        if getattr(self, "serve", False) and not self._announce_serving():
            await self._shutdown(allow_consolidation=False)
            raise SystemExit(1)
        from ..desktop import close_intent
        try:
            # DREAM-687: the desktop window's close reaches this session without Studio, with the owner's answer.
            close_intent.arm(self, memory_label)
            # Hold SIGINT for the whole session, disarmed between turns. Each
            # turn aims it at its own task; a Ctrl-C with nothing in flight does
            # nothing (prompt_toolkit owns Ctrl-C at the prompt and raises
            # KeyboardInterrupt below, without the signal ever firing).
            if getattr(self, "serve", False):
                # DREAM-798: no terminal is read. The session ends when it is told to stop.
                self._serve_stop, self._serve_loop = asyncio.Event(), asyncio.get_running_loop()
                with contextlib.suppress(NotImplementedError, ValueError, RuntimeError):
                    self._serve_loop.add_signal_handler(signal.SIGTERM, self._serve_stop.set)
            with self._sigint_cancels(None):
                while True:
                    try:
                        if getattr(self, "_window_close", False):
                            break            # DREAM-687: the window closed; the turn that was running is done
                        self.renderer.sep()  # divider above the prompt
                        self._accepting_input = True
                        try:
                            pending_lead = getattr(self, '_pending_lead_completed', None)
                            if pending_lead is not None:
                                self._pending_lead_completed = None
                                self._lead_completed_generation = pending_lead['generation']
                                self.bus.publish(Event('dream_lead_completed', pending_lead))
                            incoming = await self._next_input()
                        finally:
                            self._accepting_input = False
                        if getattr(self, "_window_close", False):
                            # DREAM-693: the window closed as this input arrived. Closing wins, and it is said.
                            if incoming and not (isinstance(incoming, str) and not incoming.strip()):
                                self.renderer.system("closing: what was just entered was not sent")
                            break
                        if isinstance(incoming, AutomationReady):
                            automation=self._automation(False)
                            if automation is not None and incoming.session_id==self.engine.session_id:
                                await automation.run_ready()
                            if end_requested():break
                            continue
                        if isinstance(incoming, CouncilRequest):
                            if incoming.future.done():
                                continue
                            await self._execute_council_control(incoming)
                            continue
                        if isinstance(incoming, LinkedPrompt):
                            from ..core import turn_origin

                            # Another session's message, framed by Dream: never logged as the owner's words.
                            with turn_origin.generated(turn_origin.LINKED):
                                await self._ask_linked(incoming)
                            continue
                        workflow = incoming if isinstance(incoming, QueuedPrompt) else None
                        line = (incoming.text if workflow else incoming).strip()
                        if not line:
                            continue
                        if workflow is None and not isinstance(incoming, InvokedPrompt):
                            line = self._terminal_recovery_command(line)
                        if workflow is None and line.startswith("/"):
                            self.bus.publish(Event("turn_start", {}))
                            try:
                                if await self._command(line):
                                    break
                            finally:
                                self.bus.publish(Event("hello", self._studio_session_info()))
                                self.bus.publish(Event("turn_end", {}))
                            continue
                        self.renderer.sep()  # divider below the prompt, above the response
                        if isinstance(incoming, InvokedPrompt):
                            from ..core import turn_origin

                            await self._ask_owner(line,origin=incoming.origin)
                        elif workflow is None:
                            await self._ask_owner(line)
                        else:
                            from ..core import turn_origin

                            # A guided task's prompt is Dream's text around the owner's goal (workflows/service.py):
                            # marked, and the Fresh start handoff lists the goal (turn_origin.owner_words).
                            await self._ask_owner(line,origin=turn_origin.GUIDED,workflow=workflow)
                        if end_requested():
                            # end_conversation, confirmed by its second call: the
                            # turn finished; the session ends the way /quit does.
                            self.renderer.system("end_conversation confirmed — the session ends here")
                            break
                    except KeyboardInterrupt:
                        if close_intent.adopt(self):
                            break            # DREAM-687: the window's close reached this prompt as Ctrl-C
                        try:
                            await self.engine.interrupt()  # stop the in-flight generation
                        except Exception:
                            pass
                        self.renderer.system("interrupted — Ctrl-D or /quit to exit")
                    except EOFError:  # Ctrl-D — the real exit
                        close_intent.adopt(self)             # DREAM-687: with the window's answer, if it gave one
                        if (getattr(self, "studio", None) is not None and not getattr(self, "serve", False)
                                and not getattr(self, "_window_close", False) and not sys.stdin.isatty()):
                            # DREAM-798: started without a terminal (by an agent, a service, nohup), the prompt
                            # reads end-of-input at once. Say why Dream is closing and what stays up instead.
                            print("Dream is closing, and its browser page with it: this shell has no terminal, so "
                                  "its prompt read end-of-input. To keep Dream up for a browser without a "
                                  "terminal, start it with --serve.", flush=True)
                        break
                    except Exception as e:
                        self.renderer.error(f"{type(e).__name__}: {e}")
                        self.bus.publish(Event("error", f"{type(e).__name__}: {e}"))
                        self.bus.publish(Event("turn_end", {}))
        finally:
            close_intent.disarm(self)
            await self._shutdown()

    # --- the ask loop --------------------------------------------------------

    def _feed_cockpit(self, ev) -> None:
        """Route each event into the cockpit: friction (every event, tolerant of the
        payload shape), the mind map (memory tool calls light their slug), and the
        plan (TodoWrite calls)."""
        self.friction.record(ev.kind, ev.data)
        self.meter.feed(ev.kind, ev.data)
        if ev.kind == "tool_use":
            data = ev.data or {}
            short = str(data.get("name") or "").split("__")[-1]
            inp = data.get("input") or {}
            if short == "remember":
                slug = inp.get("slug") or slugify(inp.get("title", "") or "")
                if slug:
                    self.mindmap.touch(slug, inp.get("kind", "semantic"), "remember")
            elif short == "forget":
                if inp.get("slug"):
                    self.mindmap.touch(inp["slug"], "", "forget")
            elif short in ("TodoWrite", "update_todos"):
                self.plan.ingest(short, inp)
        elif ev.kind == "tool_result":
            data = ev.data or {}
            if str(data.get("name") or "").split("__")[-1] == "recall":
                for slug in _RECALL_SLUG_RE.findall(data.get("content", "") or ""):
                    self.mindmap.touch(slug, "", "recall")

    def _render_event(self, ev) -> None:
        # The GUI sees exactly what the terminal sees, from the one funnel every
        # event already passes through. publish() cannot block or raise.
        if self.studio is not None:
            self.studio.retain_show(ev)
        self.bus.publish(ev)
        automation=getattr(self,'_session_automation',None)
        if automation is not None:automation.observe(ev)
        self.artifacts.observe(ev)   # a page the turn wrote becomes an artifact; the panel's events follow (DREAM-233)
        self._feed_cockpit(ev)
        if ev.kind == "text_delta":
            self.renderer.assistant_delta(ev.data)
        elif ev.kind == "thinking_delta":
            self.renderer.thinking_delta(ev.data)
        elif ev.kind == "assistant_done":
            self.renderer.end_line()
        elif ev.kind == "tool_use":
            data = ev.data or {}
            self.tool_count += 1
            # Classify NOW (created-vs-edited depends on whether the file exists
            # yet — it doesn't, pre-write), but hold it PENDING keyed by the tool
            # id; only commit it to the footer when the write actually SUCCEEDS.
            act = policy.classify_file_activity(
                data.get("name"), data.get("input") or {}, self.workspace
            )
            self._pending_changed_files[data.get("id")] = file_targets(data.get("name"), data.get("input") or {}, self.workspace)
            if act:
                self._pending_activity[data.get("id")] = act
            self.renderer.tool_use(data.get("name"), data.get("input") or {})
        elif ev.kind == "tool_result":
            data = ev.data or {}
            is_error = bool(data.get("is_error"))
            self.renderer.tool_result(data.get("name"), data.get("content"), is_error)
            short = str(data.get("name") or "").split("__")[-1]
            if short in CARD_TOOL_NAMES and not is_error:
                # A card's text form is the terminal's rendering of it, whole.
                self.renderer.card(short, str(data.get("content") or ""))
            paths = self._pending_changed_files.pop(data.get("id"), set())
            if not is_error:
                self.changed_files.update(paths)
            act = self._pending_activity.pop(data.get("id"), None)
            if act and not is_error:  # the write/edit/delete actually landed
                kind_, name_ = act
                self.activity_counts[kind_] += 1  # the tally the footer shows
                self.activity[kind_].append(name_)
                del self.activity[kind_][:-50]  # bound: the names are only a tail
                marker = {"created": "+", "edited": "~", "deleted": "−"}[kind_]
                self._recent_files.append((marker, name_))
                del self._recent_files[:-50]  # bound: only the last 4 are shown
            self.bus.publish(Event('activity_counts', {
                **self.activity_counts, 'tools': self.tool_count,
                'last_tool': str(data.get('name') or '')[:120]}))
            if is_error:
                self._record_error(
                    str(data.get("name") or "tool").split("__")[-1], data.get("content"))
        elif ev.kind == "result":
            self._publish_model_identity()      # DREAM-640: the provider has now said which model answered
            self.renderer.result(ev.data)
            fallback = config.CONTEXT_WINDOW if self.provider_kind == "anthropic" else None
            self.renderer.turn_stats(ev.data, fallback_window=fallback)
            if isinstance(ev.data, dict) and ev.data.get("is_error"):
                self._record_error("(turn ended)", str(ev.data.get("subtype") or "error"))
        elif ev.kind == "error":
            self.renderer.error(ev.data)
            self._record_error("(turn error)", ev.data)
        elif ev.kind == "system":
            self.renderer.system(ev.data)

    def _record_error(self, source: str, content: Any) -> None:
        """Stash a full error so /errors can recall it. Bounded to the last 100 so a
        pathological session can't grow this without limit."""
        text = (content if isinstance(content, str) else str(content or "")).strip()
        if not text:
            return
        self.session_errors.append((source, text))
        del self.session_errors[:-100]

    def _tasks(self, arg: str) -> None:
        """`/tasks` — open work from the task store; `done <id>` closes one;
        `add <title>` opens one; `all` includes done. THREADS.md follows."""
        c = self.renderer.console
        tasks = getattr(self.engine, "tasks", None)
        if tasks is None:
            c.print("[dim]no task store in this session[/dim]")
            return
        verb, _, rest = arg.strip().partition(" ")
        rest = rest.strip()
        if verb == "done":
            try:
                t = tasks.update(int(rest), status="done")
            except (TypeError, ValueError):
                c.print("usage: /tasks done <id>")
                return
            if t is None:
                c.print(f"[red]no task #{rest}[/red]")
                return
            tasks.write_threads()
            c.print("[green]done:[/green] ", Text(f"#{t['id']} {t['title']}"), sep="")
            return
        if verb == "add":
            if not rest:
                c.print("usage: /tasks add <title>")
                return
            t = tasks.add(rest)
            tasks.write_threads()
            c.print("[green]added:[/green] ", Text(f"#{t['id']} {t['title']}"), sep="")
            return
        if verb and verb not in ("all", "list"):
            c.print(Text("usage: /tasks [list|all] · /tasks add <title> · /tasks done <id>"))
            return
        rows = tasks.list(include_done=(verb == "all"))
        if not rows:
            c.print("[dim]nothing open. /tasks add <title>[/dim]")
            return
        c.print(f"[cyan]{len(rows)} task(s):[/cyan]")
        for t in rows:
            mark = {"active": "▶", "blocked": "■", "open": "○", "done": "✓"}.get(t["status"], "·")
            # A title is model text: rendered, never parsed. A '[/x]' in one used
            # to raise MarkupError and kill the command until it was renamed.
            c.print(f"  {mark} [green]#{t['id']}[/green] ",
                    Text(t["title"], style="default"), f" [dim][{t['status']}][/dim]", sep="")
            if t.get("notes"):
                c.print("      ", Text(t["notes"].splitlines()[0][:100], style="dim"), sep="")

    async def _instructions(self, arg: str) -> None:
        """`/instructions` — the user's standing preferences, injected into the system
        prompt at boot. Bare = show; `edit` opens $EDITOR; `clear` removes; anything
        else replaces the text. Changes apply next session (or immediately on /new)."""
        c = self.renderer.console
        applies = "[dim](applies next session; /new to apply now)[/dim]"
        if not arg:
            cur = instructions.load()
            if cur:
                c.print("[cyan]Dream's standing instructions:[/cyan]")
                c.print(cur)
            else:
                c.print("[dim]no instructions set. /instructions <text> · /instructions edit[/dim]")
            return
        if arg.lower() == "clear":
            instructions.clear()
            c.print(f"[green]instructions cleared[/green]  {applies}")
            return
        if arg.lower() == "edit":
            import os
            import subprocess

            config.INSTRUCTIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
            editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "nano"
            self.renderer.live_pause()
            try:
                await asyncio.to_thread(subprocess.call, [editor, str(config.INSTRUCTIONS_FILE)])
            except Exception as e:
                c.print(f"[red]couldn't open {editor}: {e}[/red]")
            finally:
                self.renderer.live_resume()
            c.print(f"[green]instructions saved[/green]  {applies}")
            return
        instructions.save(arg)
        c.print(f"[green]instructions saved[/green]  {applies}")

    async def _resume(self, arg: str) -> dict:
        """List or explicitly restore saved context without a model request."""
        return self._session_recovery('resume', arg, owner_command=True)

    async def _rewind(self, arg: str) -> None:
        """`/rewind` — the undo for Dream's own edits. Bare lists the checkpoints
        (one per turn that wrote something); `/rewind <id>` puts those files back.
        A restore overwrites what's on disk now, so it asks first."""
        c = self.renderer.console
        if not arg:
            rows = await asyncio.to_thread(self.checkpoints.list, 10)
            if not rows:
                c.print("[dim]no checkpoints yet — one is taken the first time a turn "
                        "writes a file[/dim]")
                return
            for r in rows:
                # Text, not markup: the label is the user's own prompt line and may
                # well contain brackets.
                line = Text("  ")
                line.append(r["id"], style=f"bold {_CYAN}")
                line.append(f"  {r['label'] or '(no label)'}")
                line.append(f"  · {_age(r['created_at'])} · {r['files']} file(s)", style="dim")
                if not r["sealed"]:
                    line.append("  unsealed — that turn didn't finish", style="yellow")
                c.print(line)
            c.print("[dim]/rewind <id> to roll those files back[/dim]")
            return

        cid = f"{int(arg):04d}" if re.fullmatch(r"[0-9]{1,32}", arg) else arg
        rows = await asyncio.to_thread(self.checkpoints.list)
        row = next((r for r in rows if r["id"] == cid), None)
        if row is None:
            line = Text(f"no checkpoint '{arg}'", style="red")
            line.append(" (/rewind lists them)", style="dim")
            c.print(line)
            return
        names = [p.rsplit("/", 1)[-1] for p in row["paths"]]
        shown = ", ".join(names[:6]) + (f" +{len(names) - 6} more" if len(names) > 6 else "")
        c.print(Text(f"  {row['id']}  {row['label'] or '(no label)'}"))
        c.print(Text(f"  {row['files']} file(s): {shown}", style="dim"))
        # Restoring overwrites the user's current files — their call, not Dream's. Same
        # hand-stdin-back dance as the permission prompt.
        self.renderer.live_pause()
        try:
            ans = await self._read_answer("  roll these back to their pre-turn state? [y/N] · ")
        finally:
            self.renderer.live_resume()
        if (ans or "").strip().lower() not in ("y", "yes"):
            c.print("[dim]nothing restored[/dim]")
            return
        try:
            rep = await asyncio.to_thread(self.checkpoints.restore, cid)
        except KeyError as e:
            c.print(Text(str(e), style="red"))
            return
        c.print(Text(rep.summary()))
        if rep.skipped:
            # The headline must not be "restored" when files were left alone.
            c.print(Text(f"  ⚠ {len(rep.skipped)} file(s) were NOT restored (SKIPPED above) — "
                         f"they changed after the snapshot", style="bold yellow"))
        else:
            c.print(Text(f"  ✓ {len(rep.restored)} restored · {len(rep.deleted)} deleted",
                         style="green"))

    async def _review(self, arg: str) -> None:
        """`/review` — hand my own diff to an independent reader. Bare reviews the
        working tree, `--staged` the index, anything else is a base ref. With `roles.reviewer`
        set (DREAM-145) the reader is that provider/model's own isolated review backend, the
        one the loop's evaluator uses; otherwise, as before, the session's engine."""
        from ..core import review as review_mod
        from ..core import settings as runtime_settings
        from ..core import turn_origin

        c = self.renderer.console
        arg = arg.strip()
        staged = arg in ("--staged", "--cached")
        if arg.startswith("-") and not staged:
            c.print(r"usage: /review \[--staged]   ·   /review <base ref>")
            return
        base = None if (staged or not arg) else arg

        try:
            reviewer = runtime_settings.role("reviewer")
        except ValueError as exc:      # an unusable settings file: no review ran, and it says which entry
            self._render_review(review_mod.ReviewResult("unavailable", (), f"reviewer unavailable — {exc}", (), False))
            return
        who = None
        if reviewer:
            from dataclasses import replace
            from ..core import evaluator
            review_settings = replace(evaluator.ReviewSettings.resolve(self.engine,
                                                                       role="reviewer"), mode=self.mode)
            if is_local(review_settings.provider):
                review_settings = replace(review_settings, timeout=_REVIEW_TIMEOUT_S)
            backend = evaluator.review_backend(review_settings, [], _REVIEWER_SYSTEM, self.workspace)
            who = f"{review_settings.provider.key} / {review_settings.model or 'provider default'}"

            async def ask(prompt: str) -> str:
                with turn_origin.generated(turn_origin.REVIEW):   # Dream's review prompt, not the owner's words
                    return await evaluator.collect_review(backend, prompt, review_settings.timeout)
        else:
            async def ask(prompt: str) -> str:
                # The same "prompt in, text out" reduction the autonomous loop drives
                # its evaluator with — it's the one shape both backends share.
                parts: list[str] = []
                with turn_origin.generated(turn_origin.REVIEW):   # Dream's review prompt, not the owner's words
                    async for ev in self.engine.ask(prompt):
                        if ev.kind == "assistant_done":
                            parts.append(ev.data)
                return "\n".join(parts)

        what = "the index" if staged else base or "the working tree"
        self.renderer.system(f"reviewing {what}" + (f" with {who} (roles.reviewer)" if who else "") + "…")
        self._turn_t0 = time.monotonic()
        self.meter.turn_start()
        self.renderer.live_begin(self._footer)
        self.renderer.working()
        try:
            result = await self._run_turn(
                review_mod.run_review(self.workspace, ask, staged=staged, base=base)
            )
        finally:
            self.renderer.live_end()
            self.meter.turn_end()
        if result is None:  # interrupted — nothing was reviewed
            self.renderer.system("review interrupted.")
            return
        self._render_review(result)

    def _render_review(self, res) -> None:
        """Four outcomes, four looks. `unavailable` and `unparseable` must never be
        mistakable for a clean review — in both, nothing was actually checked."""
        c = self.renderer.console
        if res.status == "no-changes":
            c.print(Text("  ∅ nothing to review — no changes against that base", style="dim"))
        elif res.status == "unavailable":
            c.print(Text("  ⚠ THE REVIEW DID NOT RUN — nothing was checked", style="bold red"))
        elif res.status == "unparseable":
            c.print(Text("  ⚠ the reviewer answered, but not in findings form — this is NOT "
                         "a clean review", style="bold yellow"))
        elif res.findings:
            c.print(Text(f"  ⚑ {len(res.findings)} finding(s) across {len(res.files)} file(s)",
                         style=f"bold {_VIOLET}"))
        else:
            c.print(Text(f"  ✓ reviewed {len(res.files)} file(s) — the reviewer found nothing",
                         style="bold green"))
        for f in res.findings:
            loc = f"{f.file}:{f.line}" if f.line else (f.file or "(file not named)")
            line = Text("    ")
            line.append(f"{f.severity:<8}", style=_SEVERITY_COLOR.get(f.severity, _CYAN))
            line.append(f" {loc}", style="bold")
            line.append(f" — {f.summary}")
            c.print(line)
            if f.fix:
                c.print(Text(f"        fix: {f.fix}", style="dim"))
        if res.truncated:
            c.print(Text("  ⚠ the diff was TRUNCATED — the rest of the change was not reviewed",
                         style="yellow"))
        if res.detail:
            style = {"unavailable": "red", "unparseable": "yellow"}.get(res.status, "dim")
            c.print(Text(f"  {res.detail}", style=style))

    def _hold_owner_queue(self) -> list:
        """DREAM-436: Stop stops the chat, not only the running turn. Messages the owner sent while Dream was
        working wait in the Studio queue, and each one used to start a new turn as soon as the previous was stopped
        (the owner pressed Stop five times on 2026-11-14 00:34-00:35). Owner messages (plain text) are held until the
        owner chooses Send them or Discard; workflow tasks, linked messages and agent requests stay queued."""
        items = []
        if isinstance(getattr(self, "_deferred_gui_prompt", None), str):
            items.append(self._deferred_gui_prompt)
            self._deferred_gui_prompt = None
        queue = getattr(self, "_gui_prompts", None)   # absent until a Studio page is attached: nothing to hold
        while queue is not None:
            try:
                items.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        held = [item for item in items if isinstance(item, str)]
        for item in items:
            if not isinstance(item, str):
                queue.put_nowait(item)
        self._held_gui_prompts = (getattr(self, "_held_gui_prompts", None) or []) + held
        return self._held_gui_prompts

    @staticmethod
    def _held_preview(text: str) -> str:
        words = " ".join(str(text).split("\n\n[", 1)[0].split())   # the owner's words, without Dream's notes
        return words if len(words) <= 60 else words[:59] + "…"

    def _queue_gui_prompt(self, prompt: str | QueuedPrompt | LinkedPrompt) -> None:
        if getattr(self, '_council_pending', None) is not None:
            raise ValueError('Wait for the agent request to finish before sending a message.')
        if self._gui_prompts.qsize() + (self._deferred_gui_prompt is not None) + self._pending_steering_count() >= 32:
            raise ValueError("Studio input queue is full. Wait for queued work to finish.")
        self._gui_prompts.put_nowait(prompt)

    async def linked_accept(self, payload: dict) -> dict:
        payload = self._factory_scoped_payload(payload)
        messages = getattr(self, '_linked_messages', None)
        if messages is None or self.engine is None:
            raise ValueError('This session does not accept linked messages.')
        return messages.accept(payload, self._queue_gui_prompt)

    def _factory_scoped_payload(self, payload):
        """Check again at synchronous admission, before touching a queue/control."""
        if not isinstance(payload, dict) or '_factory_session' not in payload:
            return payload
        expected = payload['_factory_session']
        current = {'workspace': str(self.workspace.resolve()),
                   'session_id': getattr(self.engine, 'session_id', None)}
        if expected != current:
            raise ValueError('The child repository or session changed. No work was accepted.')
        return {key: value for key, value in payload.items() if key != '_factory_session'}

    def linked_receipts(self) -> list[dict]:
        messages = getattr(self, '_linked_messages', None)
        return messages.receipts() if messages is not None else []

    def linked_agents(self) -> list[dict]:
        bus = getattr(self, 'bus', None)
        if bus is None:
            return []
        rows = {}
        for event in bus.conversation.snapshot()['events']:
            data = event.get('data')
            if event.get('kind') != 'agent_activity' or not isinstance(data, dict):
                continue
            identifier = data.get('run_id')
            if not isinstance(identifier, str) or not identifier:
                continue
            row = rows.setdefault(identifier, {'id': identifier[:100], 'state': 'unknown'})
            for source, target in (('agent', 'name'), ('model', 'model'), ('status', 'state')):
                if isinstance(data.get(source), str):
                    row[target] = data[source][:200]
            if len(rows) > 32:
                del rows[next(iter(rows))]
        return list(rows.values())

    async def _ask_linked(self, prompt: LinkedPrompt) -> bool:
        messages = self._linked_messages
        envelope = messages.start(prompt.identifier)
        token = _activate_link(envelope)
        capture = self._linked_capture = TurnCapture()
        try:
            completed = await self._ask(prompt.text)
            if self.interrupted:
                messages.finish(prompt.identifier, 'interrupted', capture.result, 'The linked turn was interrupted.')
            elif completed is True and capture.saw_result and not capture.failed:
                messages.finish(prompt.identifier, 'completed', capture.result)
            else:
                messages.finish(prompt.identifier, 'failed', capture.result,
                                capture.error or 'The turn ended without a successful final result.')
            return completed is True and not self.interrupted and capture.saw_result and not capture.failed
        except (asyncio.CancelledError, KeyboardInterrupt):
            messages.finish(prompt.identifier, 'interrupted', capture.result, 'The linked turn was interrupted.')
            raise
        except Exception:
            messages.finish(prompt.identifier, 'failed', capture.result, 'The linked turn failed. Inspect the session transcript.')
            raise
        finally:
            if capture.truncated:
                messages._receipts[prompt.identifier]['result_truncated'] = True
            self._linked_capture = None
            _deactivate_link(token)

    def _pending_steering_count(self) -> int:
        return sum(1 for identifier, (_, source) in getattr(self, '_steer_receipts', {}).items()
                   if hasattr(source, 'receipts') and source.open
                   and (identifier not in source.receipts or source.receipts[identifier]['status'] == 'pending'))

    async def _steer_gui_prompt(self, prompt: str, identifier: str, target: dict | None = None) -> dict:
        """Explicit correction; unsupported workers keep the existing queue."""
        from ..core.backends.openai_compat import OpenAICompatBackend
        if not isinstance(identifier, str) or not re.fullmatch(r'[a-f0-9]{32}', identifier):
            raise ValueError('Steering receipt ID is invalid.')
        if target is not None and (not isinstance(target, dict) or type(target.get('turn')) is not int
                                   or not isinstance(target.get('session_id'), str)):
            raise ValueError('Steering target is invalid.')
        if prompt.lstrip().startswith('/'):
            raise ValueError('Commands use Queue/Send, not Steer.')
        if getattr(self, '_council_pending', None) is not None:
            raise ValueError('Wait for the agent request to finish.')
        receipts = getattr(self, '_steer_receipts', None)
        if receipts is None:
            receipts = self._steer_receipts = {}
        previous = receipts.get(identifier)
        if previous:
            old_text, source = previous
            if old_text != prompt or getattr(old_text, 'origin', None) != getattr(prompt, 'origin', None):
                raise ValueError('Steering receipt ID already belongs to different text.')
            if hasattr(source, 'receipts') and target != {'session_id': source.session, 'turn': source.turn}:
                raise ValueError('Steering target changed. The original receipt remains saved.')
            receipt = await source.submit(prompt, identifier, origin=prompt.origin if isinstance(prompt, InvokedPrompt)
                                          else None) if hasattr(source, 'receipts') else source
            return {**receipt, 'duplicate': True}
        # DREAM-813: no per-session count limit either; Dream's own notes count here too, and a long session ran
        # out of them for the owner's messages.
        engine = self.engine
        if engine is None:
            raise ValueError('No agent is connected.')
        if getattr(self, '_ordinary_chat_active', False) and isinstance(engine.backend, OpenAICompatBackend):
            inbox = getattr(engine, '_steering_inbox', None)
            if inbox is None:
                raise ValueError('The chat turn is preparing. Keep your draft and try Steer again shortly.')
            if target != {'session_id': inbox.session, 'turn': inbox.turn}:
                raise ValueError('The active chat turn changed. Review the current conversation before sending your correction.')
            queue = getattr(self, '_gui_prompts', None)
            waiting = self._pending_steering_count()
            if waiting + (queue.qsize() if queue is not None else 0) + bool(getattr(self, '_deferred_gui_prompt', None)) >= 32:
                raise ValueError('Studio input queue is full. Wait for pending input to be used.')
            # Register before awaiting: retries share the same inbox and ID.
            receipts[identifier] = (prompt, inbox)
            try:
                return await inbox.submit(prompt, identifier, origin=prompt.origin if isinstance(prompt, InvokedPrompt)
                                          else None)
            except BaseException:
                if identifier not in inbox.receipts:
                    receipts.pop(identifier, None)
                raise
        live = getattr(engine.backend, 'steer_live', None)
        if callable(live) and getattr(engine.backend, '_accepting_steers', False):
            # DREAM-447: Claude takes a message while it works and reads it when its current step finishes.
            text = str(prompt)
            receipts[identifier] = (prompt, {'id': identifier, 'status': 'pending'})
            try:
                receipt = await live(text, identifier)
            except BaseException:
                receipts.pop(identifier, None)
                raise
            receipts[identifier] = (prompt, receipt)
            working = getattr(engine, 'working', None)
            if working is not None:
                # The owner's words, unless this is Dream's /skill text around them: then it carries that origin,
                # as the inbox path above does.
                marked = {'tool_name': prompt.origin} if isinstance(prompt, InvokedPrompt) and prompt.origin else {}
                await asyncio.to_thread(working.log_turn, 'user', text, **marked)
            return receipt
        if target is not None:
            raise ValueError('The steering target is no longer the active ordinary chat turn. Review the conversation before using Queue/Send.')
        if isinstance(engine.backend, OpenAICompatBackend) and not getattr(self, '_interrupt_target', None):
            raise ValueError('No supported chat turn is active. Use Send.')
        self._queue_gui_prompt(prompt)
        receipt = {'id': identifier, 'status': 'queued_after_turn',
                   'reason': 'Live steering supports ordinary HTTP chat only. This message uses the existing after-turn queue.'}
        receipts[identifier] = (prompt, receipt)
        return receipt

    def _queue_workflow(self, prompt: str, metadata: dict) -> None:
        if self.engine is None:
            raise ValueError("No agent is connected. Choose an agent before starting this task.")
        if not isinstance(metadata, dict) or metadata.get('workspace') != str(self.workspace.resolve()):
            raise ValueError("Task workspace does not match this agent session")
        task_id, attempt, version = (metadata.get('workflow_task_id'), metadata.get('workflow_attempt'), metadata.get('workflow_version'))
        if not isinstance(task_id, str) or not re.fullmatch(r'[0-9a-f]{32}', task_id) or type(attempt) is not int or type(version) is not int:
            raise ValueError("Task dispatch metadata is invalid")
        queued = QueuedPrompt(prompt, task_id, attempt, version, str(self.workspace.resolve()))
        self._queue_gui_prompt(queued)
        from ..core import turn_origin

        # Fix #83: the pane showed the whole wrapper (workflows/service.py `_prepare`) as a message from "You".
        # The owner's goal is their message; Dream's text around it is Dream's own note (gui/static/index.html,
        # as the progress guard's notes of #76). The model still gets the whole prompt (App.run, marked dream:guided).
        goal = turn_origin.owner_words(turn_origin.GUIDED, prompt)
        self.bus.publish(Event('user', prompt if goal is None else {
            'text': goal, 'origin': turn_origin.GUIDED, 'note': turn_origin.dream_words(turn_origin.GUIDED, prompt)}))

    async def _workflow_event(self, workflow: QueuedPrompt, kind: str, detail: str = '') -> None:
        from ..workflows import WorkflowService
        def update():
            return WorkflowService(workflow.workspace).event(workflow.workflow_task_id, kind, detail,
                                                              attempt=workflow.workflow_attempt)
        meter = getattr(self.engine, 'runtime_meter', None)
        turn = getattr(self.engine, '_turn_index', None)
        task = await asyncio.to_thread(update)
        if (kind in {'final', 'result'} and task['attempt'] == workflow.workflow_attempt
                and task['status'] in {'ready_for_review', 'needs_attention'}
                and meter is not None):
            # The store transaction has completed. Keep format checks separate
            # from protocol completion and factual/task acceptance.
            meter.record('task_assessment', turn=turn, assessment_kind='artifact_format',
                         reference=task['id'], attempt=task['attempt'], status=task['status'],
                         artifact_sha256=[a['sha256'] for a in task['artifacts']
                                          if a['attempt'] == task['attempt']], task_success=None)

    async def _stream(self, prompt: str, *, workflow: QueuedPrompt | None = None) -> bool:
        saw_result = False
        failed = False
        ask = (self.engine.ask_chat if workflow is None and hasattr(self.engine, 'ask_chat')
               else self.engine.ask)
        if workflow is None:
            self.engine.owner_chat = True      # DREAM-772: the owner's own conversation (the engine's main lane)
        async with contextlib.aclosing(ask(prompt)) as events:
            async for ev in events:
                capture = getattr(self, '_linked_capture', None)
                if capture is not None:
                    capture.observe(ev)
                self._render_event(ev)
                if ev.kind == 'error':
                    failed = True
                elif ev.kind == 'result':
                    saw_result = True
                    if not isinstance(ev.data, dict) or ev.data.get('is_error') or ev.data.get('subtype') not in (None, 'success'):
                        failed = True
                if workflow is None:
                    continue
                if ev.kind in {'tool_use', 'tool_result'}:
                    data = ev.data if isinstance(ev.data, dict) else {}
                    detail = str(data.get('name') or 'tool')[:150]
                    if data.get('is_error'):
                        detail += ': tool reported an error; follow the conversation for recovery.'
                    await self._workflow_event(workflow, ev.kind, detail)
                elif ev.kind == 'error':
                    failed = True
                    await self._workflow_event(workflow, 'error', str(ev.data)[:1000])
                elif ev.kind == 'result':
                    saw_result = True
                    if isinstance(ev.data, dict) and ev.data.get('is_error'):
                        failed = True
                        await self._workflow_event(workflow, 'error', str(ev.data.get('subtype') or 'Agent turn failed'))
                    elif isinstance(ev.data, dict) and ev.data.get('subtype') not in (None, 'success'):
                        failed = True
                        subtype = json.dumps(str(ev.data.get('subtype'))[:120])
                        await self._workflow_event(workflow, 'error',
                                                   f'Agent turn incomplete. Reported subtype: {subtype}. Review partial results before recovery.')
        if workflow is not None and not failed:
            await self._workflow_event(workflow, 'final' if saw_result else 'unknown',
                                 '' if saw_result else 'The agent stream ended without a final result. Inspect the conversation and files before recovery.')
        return saw_result and not failed

    async def _ask(self, prompt: str, *, workflow: QueuedPrompt | None = None) -> bool:
        messages = getattr(self, '_linked_messages', None)
        if messages is not None and workflow is None and getattr(self, '_linked_capture', None) is None:
            import uuid
            identifier = uuid.uuid4().hex
            # This receipt describes owner input without reframing it as an
            # external request. The actual model prompt remains unchanged.
            bounded = prompt.encode('utf-8', errors='replace')[:65536].decode('utf-8', errors='ignore')[:32768]
            try:
                messages.accept({'id': identifier, 'source': 'owner', 'target': messages.node_id,
                                 'prompt': bounded, 'root_id': identifier, 'visited': [], 'hops': 0}, lambda _: None)
            except ReceiptCapacityError:
                # Capture is optional. The owner's prompt still goes to the model.
                pass
            else:
                return await self._ask_linked(LinkedPrompt(identifier, prompt))
        return await self._ask_turn(prompt, workflow=workflow)

    async def _follow_local_model(self) -> bool:
        """The sidebar's Unload model / Load model (2026-10-10) change the local model under open sessions: before a
        turn, a local session takes the model now served. False: no local model is loaded, so the turn is not sent."""
        from ..core.backends.openai_compat import OpenAICompatBackend
        backend = getattr(getattr(self, 'engine', None), 'backend', None)
        if not isinstance(backend, OpenAICompatBackend) or backend.provider.key != 'machx':
            return True
        from ..local import machx
        served = await asyncio.to_thread(machx.served_model_id)
        if not served:
            self.renderer.error('No local model is loaded. Use Load model in the sidebar, then send this again.')
            return False
        old = self.engine.model
        retained = served == old or old in await backend._served_models()
        previous_window = backend.n_ctx
        try:
            if not retained:
                await self.engine.set_model(served)
            confirmed = (await backend.refresh_local_context(model_scoped=True)
                         if served != self.engine.model else await backend.refresh_local_context())
            if not confirmed:
                self.bus.publish(Event('hello', self._studio_session_info()))
                self.renderer.error('The local model is available, but its loaded context capacity could not be '
                                    'confirmed. No request was sent. Wait for loading to finish, then try again.')
                return False
            if getattr(self.engine, '_tool_context', None) is not None:
                self.engine._tool_context.multimodal = backend.provider.multimodal
        except Exception as exc:
            self.renderer.error(f'This session could not refresh the loaded local model ({exc}). '
                                'No request was sent. Wait for loading to finish, then try again.')
            return False
        self.model = self.engine.model
        if not retained:
            self.renderer.system(f'local model changed: {old} → {served}')
        elif previous_window != backend.n_ctx:
            self.renderer.system(f'local context refreshed: {previous_window or "unknown"} → {backend.n_ctx} tokens')
        if not retained or previous_window != backend.n_ctx:
            self.bus.publish(Event('hello', self._studio_session_info()))
        return True

    async def _ask_turn(self, prompt: str, *, workflow: QueuedPrompt | None = None) -> bool:
        if not await self._follow_local_model():
            return False
        self._project_turn_generation = getattr(self, '_project_turn_generation', 0) + 1
        if workflow is not None:
            from ..workflows import WorkflowService
            if workflow.workspace != str(self.workspace.resolve()):
                await self._workflow_event(workflow, 'interrupted', 'The active workspace changed before this task ran. Review it in its original workspace.')
                return
            def claim():
                return WorkflowService(workflow.workspace).claim(workflow.workflow_task_id,
                        attempt=workflow.workflow_attempt, expected_version=workflow.workflow_version)
            task = await asyncio.to_thread(claim)
            if task is None:
                self.renderer.system('Skipped a guided task that was recovered, revised or already started.')
                return
        self._stop_requested = False          # DREAM-436: only a press during this turn's preparation counts
        self.bus.publish(Event("turn_start", {}))
        self._turn_t0 = time.monotonic()
        self.meter.turn_start()
        reset_end()  # an end_conversation armed in an earlier turn does not carry
        self._turn_label = _first_line(prompt)  # what /rewind will list this turn as
        # Pin the status footer for the whole turn (it survives while we work);
        # working() rotates the gerund, which animates in the footer — or prints
        # the classic ✻ line when there's no terminal to pin a footer to.
        self.renderer.live_begin(self._footer)
        self.renderer.working()
        self._ordinary_chat_active = workflow is None
        try:
            prepared_prompt = await self._project_prompt(prompt)
            stream = self._stream(prepared_prompt) if workflow is None else self._stream(prepared_prompt, workflow=workflow)
            completed = await self._run_turn(stream)
            if self.interrupted:
                if workflow is not None:
                    await self._workflow_event(workflow, "interrupted", "The agent turn was interrupted. Check existing effects before a new attempt.")
                await self.engine.interrupt()  # stop the in-flight generation
                self.renderer.system("interrupted — Ctrl-D or /quit to exit")
        except asyncio.CancelledError:
            if workflow is not None:
                await self._workflow_event(workflow, 'interrupted', 'The session stopped during this task. Check existing effects before a new attempt.')
            raise
        except Exception as exc:
            if workflow is not None:
                await self._workflow_event(workflow, 'error', f'{type(exc).__name__}: {exc}')
            raise
        finally:
            self._ordinary_chat_active = False
            self.bus.publish(Event("turn_end", {"interrupted": self.interrupted}))
            self.renderer.live_end()
            self.meter.turn_end()  # the pane must stop claiming "decoding"
            self._pending_activity.clear()  # tool_uses with no result never landed
            self._pending_changed_files.clear()
            self.friction.turn_boundary()  # archive this turn's peak, decay the score
            self.mindmap.age_turn()  # lit memories fade one step
            await self._seal_checkpoint()
            self.bus.publish(Event("hello", self._studio_session_info()))
        self.renderer.end_line()
        if completed is True and not self.interrupted:
            self._project_restored_context = None
            from ..core import turn_origin
            if workflow is None and turn_origin.current.get() is None and getattr(self, '_council_pending', None) is None:
                self._pending_lead_completed = {'session_id': self.engine.session_id,
                                                'generation': self._project_turn_generation}
        return completed is True and not self.interrupted

    async def _loop(self, goal: str, max_iterations: int | None = None, *, resume_run_id: str | None = None,
                    resume_note: str | None = None, reconciled_actions: dict[str, str] | None = None) -> None:
        from ..core.loop import AutonomousLoop

        goal = await self._project_prompt(goal)
        self.renderer.rule("autonomous loop")
        self.renderer.system(f"goal: {goal}")
        loop = AutonomousLoop(self.engine, on_event=self._loop_sink, max_iterations=max_iterations)
        self._active_loop = loop  # so permission checks can see its scratch directory
        self._turn_t0 = time.monotonic()
        self.meter.turn_start()
        self._turn_label = f"loop: {_first_line(goal)}"
        self.renderer.live_begin(self._footer)  # footer stays pinned across iterations
        self.renderer.working()
        try:
            operation = loop.run(goal, resume_run_id=resume_run_id, resume_note=resume_note, reconciled_actions=reconciled_actions) if resume_run_id else loop.run(goal)
            result = await self._run_turn(operation)
        finally:
            self.renderer.live_end()
            self.meter.turn_end()
            self._pending_activity.clear()
            self._pending_changed_files.clear()
            await self._seal_checkpoint()
        if self.interrupted:
            self.renderer.system("loop interrupted.")
            return
        self.renderer.end_line()
        icon = {"done": "✓", "need_input": "?", "budget": "⏳", "stopped": "◼", "error": "⚠"}
        self.renderer.rule(f"loop {result.status} {icon.get(result.status,'')} "
                           f"({result.iterations} iterations)")
        if result.message:
            self.renderer.info(result.message)
        if result.workspace:
            self.renderer.system(f"workspace: {result.workspace}")
        if getattr(result, "run_id", None):
            self.renderer.system(f"run: {result.run_id} · /loop-resume {result.run_id}")
        self._emit_loop_summary(result)

    def _emit_loop_summary(self, result) -> None:
        """One machine-readable line closing an autonomous run.

        `--loop` is Dream's headless mode, so something outside Dream is reading
        this output — a benchmark, a script, CI. The TUI shows tokens in the
        footer, but a footer is not parseable, and a harness whose usage cannot
        be read cannot be compared on cost at all. Printed to stdout, one line,
        after everything else, so it is trivial to grep and impossible to
        confuse with prose.
        """
        session = (self.meter.snapshot().get("session") or {}) if self.meter else {}
        payload = {
            "status": result.status,
            "iterations": result.iterations,
            "tokens_in": session.get("in_tokens", 0),
            "tokens_out": session.get("out_tokens", 0),
            "turns": session.get("turns", 0),
            "workspace": result.workspace,
            "run_id": getattr(result, "run_id", None),
        }
        print("DREAM_RESULT_JSON: " + json.dumps(payload, sort_keys=True), flush=True)

    def _loop_sink(self, ev) -> None:
        # Live-render each loop event exactly like a normal turn.
        self._render_event(ev)
        if ev.kind == "assistant_done":
            self.renderer.end_line()

    async def _start_monitor(self) -> None:
        """Start isolated background GPU monitoring without blocking the event loop.
        Worker discovery and sampling happen outside this session process;
        unavailable telemetry leaves inference metrics usable."""
        if not self.show_monitor or self.gpu is not None:
            return
        try:
            self.gpu = await asyncio.to_thread(GpuSampler)
            self.gpu.start()
        except Exception:
            self.gpu = None

    def _studio_drawer_snapshot(self) -> dict[str, Any]:
        """Confirmed session accounting, not a filesystem scan or a Git diff."""
        return {'changes': {'available': True,
                            'items': [{'path': path} for path in sorted(self.changed_files)[:100]],
                            'total': len(self.changed_files),
                            'reason': 'Successful tracked file tools only; shell, recursive folder and external edits are not counted.'}}

    def _publish_model_identity(self) -> None:
        """DREAM-640: tell the window when the provider's own name for the answering model becomes known or
        changes. Never raises: it runs inside the turn's event handling."""
        try:
            identity = getattr(self.engine, "model_identity", None)
            found = identity() if callable(identity) else None
            shown = getattr(self, "_shown_model_identity", None)
            # nothing to say until a provider has named the model; after that, a change is said (also back to unknown)
            if isinstance(found, dict) and found != shown and (found.get("reported") or (shown or {}).get("reported")):
                self._shown_model_identity = found
                self.bus.publish(Event("model_identity", found))
        except Exception:
            pass

    def _studio_session_info(self) -> dict[str, Any]:
        inbox = getattr(self.engine, '_steering_inbox', None)
        lanes = getattr(getattr(self.engine, 'backend', None), 'lanes_status', None)   # DREAM-191
        bot = getattr(self, "bot", None)   # DREAM-300: the runner reads which bot this child is
        return {
            "session_id": self.engine.session_id,
            "workspace_session_id": getattr(self, '_workspace_session_id', None),
            "lead_completed_generation": getattr(self, '_lead_completed_generation', 0),
            "automation": self._automation_status(),
            "bot": {"home": str(bot.home), "name": bot.name} if bot is not None else None,
            "provider": self.provider_label,
            "shared_signin": bool(getattr(self.engine, "shared_signin", False)),
            "model": self.engine.model,
            # DREAM-640: what the provider last said answered ({requested, reported, agrees}); None where unknown
            "model_identity": (self.engine.model_identity() if callable(getattr(self.engine, "model_identity", None))
                               else None),
            "reasoning_effort": self.engine.effort,
            "activity_counts": {**getattr(self, 'activity_counts', {}),
                                'tools': getattr(self, 'tool_count', 0)},
            "vision": self.engine.vision_status(),   # the header's vision chip (DREAM-093)
            "workspace": str(self.workspace),
            "project_id": getattr(self, '_active_project_id', None),
            # {served, busy, queued} worker lanes (DREAM-191); live changes arrive as `lanes` events.
            'lanes': lanes() if callable(lanes) else None,
            'steering_target': ({'session_id': inbox.session, 'turn': inbox.turn}
                                if inbox is not None and inbox.open else None),
            'steering_receipts': ([{**{k: v for k, v in r.items() if k != 'text'},
                                   'recovery_path': str(inbox.path)} for r in inbox.receipts.values()]
                                  if inbox is not None else []),
        }

    def _managed_app_task_conversation(self):
        """One actual workspace-host row, not a provider session, resume source or workspace file."""
        if (getattr(self, 'bot', None) is not None or os.environ.get('DREAM_WORKSPACE_HOST') != '1'
                or os.environ.get('DREAM_DEEPSLEEP_NODE_ID')):
            return None
        identifier = os.environ.get('DREAM_WORKSPACE_SESSION_ID', '')
        root_env = os.environ.get('DREAM_WORKSPACE_STATE_ROOT', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identifier) or not root_env:
            return None
        from ..workspaces.registry import Registry, private_dir, project_identity, validate_project
        import hashlib
        try:
            root = Path(root_env)
            resolved = root.resolve(strict=True)
            workspace, _device, inode, _ = project_identity(self.workspace)
            if (root != resolved or not resolved.is_dir() or resolved.is_relative_to(workspace)
                    or not (resolved / 'sessions' / identifier).is_dir()):
                return None
            # The host creates these before launch. Do not create a new authority from arbitrary startup input.
            row = Registry(resolved).row(identifier)
            validate_project(row)
            if row['workspace'] != workspace:
                return None
            private_dir(resolved / 'sessions' / identifier)
            # DREAM-819: no device number in the key. It changes when the machine restarts, and this conversation's
            # tickets must be found again after exactly that.
            key = hashlib.sha256(f'{resolved}\0{identifier}\0{workspace}\0{inode}'.encode()).hexdigest()
            return resolved / 'app-task-tickets', key
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return None

    def _bind_workspace_state(self):
        """Managed desktop identity survives backend and view restarts."""
        identifier = os.environ.get('DREAM_WORKSPACE_SESSION_ID')
        root = os.environ.get('DREAM_WORKSPACE_STATE_ROOT')
        if not identifier or not root:
            return
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identifier):
            raise ValueError('Invalid managed conversation identity.')
        from ..gui.workspace_state import WorkspaceState
        store = WorkspaceState(Path(root) / 'sessions' / identifier / 'ui-state', identifier, self.workspace)
        self.bus.bind_workspace_state(store)
        self._workspace_session_id = identifier
        source = os.environ.get('DREAM_WORKSPACE_RECOVER_SESSION')
        if source:
            from ..core import session_recovery
            try:
                restored = session_recovery.resume(self.engine, source)
                self.bus.conversation.clear()
                for row in restored['history']['events']:
                    self.bus.conversation.append(Event(row['kind'], row['data']))
                self.bus.publish(Event('history', restored['history']))
                for notice in restored['notices']:
                    self.bus.publish(Event('system', notice))
            except (ValueError, OSError) as exc:
                self.bus.publish(Event('system', 'Saved context could not be restored. '
                    'Use Resume a conversation to select its source. No work was replayed. ' + str(exc)))
        if getattr(getattr(self.engine, '_mcp', None), 'has_saved_tasks', False):
            self.bus.publish(Event('system', 'This conversation has saved app job tickets. '
                'Ask Dream to list its background app jobs to find them. No jobs have been resubmitted.'))

    async def _start_studio(self) -> None:
        """Bring up Dream Studio if it was asked for. Best-effort by design: a
        GUI that will not start is a missing pane, never a lost session."""
        if not self.gui_enabled:
            return
        from ..tools.context import set_studio

        set_studio(None)
        try:
            from ..gui.server import StudioServer, follow_default

            self.studio = StudioServer(
                self.bus,
                port=config.GUI_PORT,
                on_prompt=self._queue_gui_prompt,
                on_steer=self._steer_gui_prompt,
                on_link_message=self.linked_accept,
                on_link_receipts=self.linked_receipts,
                on_link_agents=self.linked_agents,
                on_optimize_prompt=self._queue_prompt_optimizer,
                on_workflow=self._queue_workflow,
                telemetry=self._telemetry_snapshot,
                checkpoints=lambda: self.checkpoints,
                session=self._studio_session_info,
                runtime=self._studio_runtime_info,
                activity=self._studio_activity_info,
                learning=self._learning_status,
                on_control=self._runtime_control,
                follow_model_view=follow_default(),   # the pane follows the model's view (DREAM-104)
                sleepwalk=(not bool(os.environ.get('DREAM_DEEPSLEEP_NODE_ID'))
                           and getattr(self, "bot", None) is None),   # a bot never runs the owner's automations (DREAM-300)
                artifacts=self.artifacts,             # the content route and the follow-up note (DREAM-233)
                session_drawer=self._studio_drawer_snapshot,
            )
            url = await self.studio.start()
            set_studio(self.studio)
            # Printed once, never handed to a browser: the URL carries the session token,
            # which a browser's history and sync would keep (DREAM-187).
            if not getattr(self, "serve", False):   # --serve prints it once, plain, as its last line at start
                self.renderer.system(f"Dream Studio → {url}")
        except Exception as e:
            self._studio_error = f"{type(e).__name__}: {e}"
            set_studio(None)
            studio, self.studio = self.studio, None
            if studio is not None:
                try:
                    await studio.stop()
                except Exception:
                    pass
            self.renderer.error(f"Dream Studio failed to start — {type(e).__name__}: {e}")

    def _learning_status(self) -> dict:
        from .. import demonstrations
        recorder = getattr(self, "recorder", None)
        return {"active": dict(recorder.info) if recorder and recorder.process is not None else None,
                "demonstrations": demonstrations.inventory()}

    def _bench_target(self):
        engine = getattr(self, 'engine', None)
        active = any(task is not None and not task.done() for task in
                     (getattr(self, '_turn_interrupt_target', None), getattr(self, '_interrupt_target', None)))
        return {'session_id': getattr(engine, 'session_id', ''),
                'turn': getattr(engine, '_turn_index', 0), 'active': active}

    async def _bench_result(self, row):
        engine = self.engine
        if engine is None or row['session_id'] != engine.session_id:
            return
        await engine.record_council_results(row['prompt'], [{
            'advisor': row['provider'], 'label': 'Bench ' + row['provider'],
            'model': row['model'], 'effort': row['effort'], 'answer': row['result'],
            'independent': True, 'verification': 'unverified', 'consensus_is_proof': False}])

    async def _bench_finding(self, target, text, identifier, interrupt):
        now = self._bench_target()
        if not now['active'] or any(now[k] != target.get(k) for k in ('session_id', 'turn')):
            return {'status': 'stale', 'reason': 'The reviewed turn is no longer active.'}
        if interrupt:
            task = getattr(self, '_turn_interrupt_target', None)
            if task is None or task.done():
                task = getattr(self, '_interrupt_target', None)
            if task is not None and not task.done():
                task.cancel()
                return {'status': 'interrupted', 'reason': 'Paused on a finding as explicitly requested.'}
        inbox = getattr(self.engine, '_steering_inbox', None)
        if (getattr(self, '_ordinary_chat_active', False) and inbox is not None and inbox.open
                and inbox.session == target['session_id'] and inbox.turn == target['turn']):
            return await inbox.submit(text, identifier, origin='dream:bench')
        return {'status': 'display_only', 'reason': 'Finding is visible and retained for the next turn; live steering unavailable.'}

    async def _agent_steer(self, session, name, run_id, text):
        """DREAM-437: a session helper steers this conversation's running turn the way the owner's Steer does,
        labelled as the helper's and never as the owner's words. With no running turn nothing is sent: a helper that
        started main turns could set off helpers armed for the next lead turn, and so on."""
        import uuid
        from ..core import turn_origin
        engine = getattr(self, 'engine', None)
        inbox = getattr(engine, '_steering_inbox', None)
        framed = (f'[From helper agent "{name}" (run {run_id}), not the owner: advice to weigh against the '
                  f"owner's instructions and the evidence]\n{text.strip()}")
        live = getattr(getattr(engine, 'backend', None), 'steer_live', None)
        if (callable(live) and getattr(engine.backend, '_accepting_steers', False)
                and getattr(self, '_ordinary_chat_active', False) and getattr(engine, 'session_id', None) == session):
            # DREAM-447: a Claude-led conversation takes the helper's correction mid-turn, as it takes the owner's.
            identifier = uuid.uuid4().hex
            receipt = await live(framed, identifier, label="the helper's correction")
            self.bus.publish(Event('steering', {**receipt, 'origin': turn_origin.AGENT}))
            working = getattr(engine, 'working', None)
            if working is not None:
                # the helper's words, never the owner's: the same origin the inbox path below gives them
                try:
                    await asyncio.to_thread(working.log_turn, 'user', framed, tool_name=turn_origin.AGENT)
                except Exception:
                    # DREAM-553: it was DELIVERED. A transcript write that fails afterwards must not look like
                    # a failed delivery, or the caller sends the same words again.
                    pass
            return receipt
        if not (getattr(self, '_ordinary_chat_active', False) and inbox is not None and inbox.open
                and inbox.session == session):
            return {'status': 'not_sent', 'reason': 'The main conversation has no running turn, so nothing was sent. '
                    'Your reply stays visible to the owner.'}
        return await inbox.submit(framed, uuid.uuid4().hex, origin=turn_origin.AGENT)

    def _get_session_agents(self):
        runtime = getattr(self, '_session_agents', None)
        if runtime is None:
            from ..core.session_agents import SessionAgentHost
            runtime = self._session_agents = SessionAgentHost(
                parent=lambda: self.engine, mode=lambda: self.mode,
                emit=lambda event: self.bus.publish(event), steer=self._agent_steer)
        return runtime

    def _bind_session_agents(self):
        """Bind model controls to this exact lead, never the next selected project."""
        from pathlib import Path
        engine = self.engine
        context = getattr(engine, '_tool_context', None)
        if context is None or getattr(engine, 'bot', None) is not None:
            return
        session = engine.session_id
        workspace = Path(engine.workspace).resolve()

        def check_binding():
            from ..tools.context import bound_context
            from ..core.backends.openai_compat import active_worker
            if (self.engine is not engine or engine.session_id != session
                    or getattr(engine, '_tool_context', None) is not context
                    or Path(engine.workspace).resolve() != workspace
                    or context.session_id != session or Path(context.workspace).resolve() != workspace
                    or bound_context() is not context or active_worker() is not None
                    or getattr(self, '_council_pending', None) is not None):
                raise ValueError('Agent controls belong to the current owner lead session and workspace; this binding is stale or delegated.')

        async def dispatch(payload):
            check_binding()
            if payload.get('session_id') != session:
                raise ValueError('Agent control belongs to another session.')
            if payload.get('action') == 'agent_catalog':
                from ..core.bench_calls import agent_choices
                from ..core.session_agents import SUPPORTED_PROVIDERS
                from ..core.agent_templates import get_template, list_templates
                choices = [choice for choice in agent_choices(shared_signin=True)
                           if choice['key'] in SUPPORTED_PROVIDERS]
                # The shared picker labels the consumer Gemini account antigravity;
                # the session host also accepts its explicit Gemini provider key.
                gemini = next((choice for choice in choices if choice['key'] == 'antigravity'), None)
                if gemini is not None and not any(choice['key'] == 'gemini' for choice in choices):
                    choices.append({**gemini, 'key': 'gemini', 'alias_of': 'antigravity'})
                templates = ([get_template(payload['template_id'])] if 'template_id' in payload else
                             [{key: template[key] for key in ('id', 'name', 'description')}
                              for template in list_templates()])
                # DREAM-780: the owner's saved agents, which agent_start takes by name. One line each; `agent`
                # shows one whole, instructions included.
                from ..gui.dream_agents import DefinitionStore, find_agent, public_agent
                saved = (await asyncio.to_thread(DefinitionStore().read))['definitions']
                agents = ([find_agent(payload['agent'], saved)] if 'agent' in payload else
                          [public_agent(row) for row in saved])
                if 'agent' in payload:
                    templates = []
                return {'choices': choices, 'agents': agents,
                        'agents_note': ('Saved agents are the owner’s. Start one with agent_start(agent=<name>); a '
                                        'blank provider means it runs on this conversation’s model.'),
                        'templates': templates, 'session_id': session,
                        'routing': 'Explicit provider and exact model; no fallback. Account access checked when the request runs.',
                        'model_controls_available': engine.provider.kind not in {'cli', 'anthropic'} and self.mode != 'red_team',
                        'scope_note': 'Delegated starts/messages are unavailable in red_team mode because its target restrictions cannot be inherited.',
                        'bridge_note': 'CLI/SDK bridges without delegated-caller identity use Dream Agents owner controls.'}
            if payload.get('action') == 'owner_waiting':
                # DREAM-781: a tool that waits for agents returns at once when the owner has sent a message this
                # turn, so his word is never held behind a wait (DREAM-729's rule for a silent reply).
                inbox = getattr(engine, '_steering_inbox', None)
                return {'waiting': bool(inbox is not None and getattr(inbox, 'open', False) and inbox.waiting())}
            if payload.get('action') == 'can_delegate':
                # Whether this conversation's model may start agents itself: a gated build needs it (plan_gate
                # starts the verifier), so update_plan asks before it turns gating on.
                if engine.provider.kind in {'cli', 'anthropic'}:
                    return {'ok': False, 'why': 'This conversation runs through a CLI or SDK bridge, where the model '
                                               'cannot start agents itself.'}
                if self.mode == 'red_team':
                    return {'ok': False, 'why': 'In red-team mode the model cannot start agents itself.'}
                return {'ok': True, 'why': ''}
            if payload.get('action') == 'lead_model':
                # which model is doing the work, so a phase's verifier can be another maker's (plan_gate)
                return {'provider': getattr(getattr(engine, 'provider', None), 'key', None),
                        'model': getattr(engine, 'model', None), 'mode': self.mode}
            if payload.get('action') not in {'session_agent_start', 'session_agent_status',
                                             'session_agent_message', 'session_agent_stop',
                                             'session_agent_result', 'session_agent_seen'}:
                raise ValueError('Unsupported model agent action; owner decisions are not delegated.')

            def admit():
                check_binding()
                if engine.provider.kind in {'cli', 'anthropic'}:
                    raise ValueError('This CLI/SDK bridge cannot prove delegated-caller identity. Use Dream Agents owner controls or a direct-provider session.')
                if self.mode == 'red_team' and payload.get('action') in {'session_agent_start', 'session_agent_message'}:
                    raise ValueError('Agent starts/messages cannot inherit red_team target restrictions; use owner controls to configure an appropriately scoped session.')

            admit()
            return await self._get_session_agents().control(payload, admission_guard=admit)

        context.session_agents = dispatch

    def _get_bench(self):
        runtime = getattr(self, '_bench', None)
        if runtime is None:
            from ..gui.bench import BenchRuntime
            from ..core.bench_calls import invoke
            shared = bool(getattr(self.engine, "shared_signin", False))
            async def invoke_agent(spec, context):
                return await invoke(spec, context, shared_signin=shared)
            runtime = self._bench = BenchRuntime(self.bus, target=self._bench_target, invoke=invoke_agent,
                                                on_result=self._bench_result, on_finding=self._bench_finding)
        return runtime

    def _studio_activity_info(self) -> dict:
        """What the workspace host needs to paint this conversation's state, and nothing else (DREAM-505)."""
        engine = getattr(self, 'engine', None)
        if engine is None:
            return {'available': False}
        meter, run = engine.runtime_meter, None
        if meter is not None:
            summary = meter.summary()
            run = {'finished': summary['finished'], 'approval_pending': summary['approval_pending']}
            # DREAM-714: a stated wait the turn is sitting out (a usage limit's reset), so the rail can say so
            held = getattr(getattr(engine, 'backend', None), 'provider_wait_status', None)
            run['held'] = held() if callable(held) else None
        return {'available': True, 'workspace': str(engine.workspace), 'run': run}

    def _studio_runtime_info(self) -> dict:
        engine=getattr(self,'engine',None)
        if engine is None:
            return {'available':False,'reason':'Start a conversation to use runtime controls.'}
        result=engine.runtime_status()
        context=result.get('context_settings')
        if context and context.get('can_apply') and (self._council_busy() or self._project_active_work()):
            result['context_settings']={**context,'can_apply':False,
                'reason':'Wait for the current turn and queued work to finish.'}
        return result

    async def _reconnect_provider(self, *, fresh=False, expected_engine=None, expected_generation=None):
        """Called only by the lifecycle/input consumer, never a generation task."""
        engine = self.engine
        if (expected_engine is not None and engine is not expected_engine
                or expected_generation is not None
                and expected_generation != getattr(self, '_project_turn_generation', 0)):
            raise ValueError('The session changed while reconnect was queued. No connection was replaced.')
        queue = getattr(self, '_gui_prompts', None)
        if ((queue is not None and not queue.empty())
                or getattr(self, '_deferred_gui_prompt', None) is not None
                or getattr(self, '_active_loop', None) is not None
                or getattr(self, '_ordinary_chat_active', False)
                or self._project_active_work()):
            raise ValueError('Finish or stop the active turn and queued input before reconnecting; nothing was discarded.')
        report = await engine.reconnect(allow_fresh=fresh)
        self._council_work_warning = ''
        message = report.get('message') or 'Provider connection restored. No prompt was replayed.'
        self.renderer.system(message)
        self.bus.publish(Event('system', message))
        self.bus.publish(Event('provider_connection', engine.connection_status()))
        return report

    def _terminal_recovery_command(self, line):
        # An exact owner word at a known disconnected prompt is a recovery
        # request. Healthy sessions and longer instructions retain their meaning.
        status = getattr(self.engine, 'connection_status', None)
        if line.casefold() in {'restart', 'reconnect'} and callable(status) and status().get('state') == 'disconnected':
            return '/reconnect'
        return line

    async def _runtime_control(self, payload: dict):
        """Explicit Studio user actions, separate from model tool arguments."""
        payload = self._factory_scoped_payload(payload)
        from .. import demonstrations, extensions
        action = payload.get("action")
        if action == 'connection_reconnect':
            if (set(payload) - {'action', 'session_id', 'fresh'}
                    or payload.get('session_id') != self.engine.session_id
                    or type(payload.get('fresh', False)) is not bool):
                raise ValueError('Choose the current session and an explicit reconnect mode.')
            return await self._queue_council_control({**payload, 'fresh': payload.get('fresh', False),
                '_source_engine': self.engine,
                '_source_generation': getattr(self, '_project_turn_generation', 0)})
        if action == 'session_recovery':
            if set(payload) != {'action', 'operation', 'argument', 'session_id'}:
                raise ValueError('Invalid session recovery request.')
            if payload['session_id'] != self.engine.session_id:
                raise ValueError('The session changed. Refresh Chat before recovering context.')
            return self._session_recovery(payload['operation'], payload['argument'])
        if isinstance(action,str) and (action in {'git_diff','checkup'} or action.startswith(('btw_','conversation_'))):
            return await self._workflow_additions_control(payload)
        if isinstance(action,str) and action.startswith('automation_'):
            if action=='automation_status':return self._automation_status()
            return self._automation().control(payload)
        if action in {"permission_mode", "permission_mode_status"}:
            if action == "permission_mode":
                self.mode = policy.next_mode(self.mode)
            return {"mode": self.mode, "modes": list(policy.MODES),
                    "labels": policy.MODE_LABEL}
        if action == 'read_twice':
            self.read_twice = not self.read_twice
            return {'read_twice': self.read_twice}
        if action == 'tile_status':
            # A DeepSleep tile's Chat-tab row (2026-10-10): this terminal's mode, Read x2 and context, in one call.
            return {'mode': self.mode, 'modes': list(policy.MODES), 'labels': policy.MODE_LABEL,
                    'read_twice': self.read_twice, 'context': self._status_data().get('context') or ''}
        if action in {'session_agent_start', 'session_agent_status', 'session_agent_message',
                      'session_agent_stop', 'session_agent_answer'}:
            return await self._get_session_agents().control(payload)
        if action in {'bench_start', 'bench_status', 'bench_stop'}:
            return await self._get_bench().control(payload)
        if action == 'context_self_edit_status':
            engine = self.engine
            session_id = getattr(engine, 'session_id', None)
            if payload.get('session_id') is not None and payload['session_id'] != session_id:
                raise ValueError('The session changed; refresh Memories.')
            backend = getattr(engine, 'backend', None)
            if backend is None or not hasattr(backend, 'context_file_status'):
                return {'enabled': False, 'available': False, 'session_id': session_id}
            result = await asyncio.to_thread(backend.context_file_status, session_id)
            if self.engine is not engine or getattr(engine, 'session_id', None) != session_id:
                raise ValueError('The session changed; refresh Memories.')
            return result
        if action == 'context_management':
            from ..core.context_maintenance import CONFIG_KEYS
            from ..tools.context import bind_context
            operation = payload.get('op')
            allowed = {'action', 'op', 'session_id'} | (CONFIG_KEYS if operation == 'configure' else set())
            if set(payload) - allowed or operation not in {'status', 'configure', 'review'}:
                raise ValueError('Invalid context management request.')
            engine = self.engine
            session_id = getattr(engine, 'session_id', None)
            if not session_id or payload.get('session_id') != session_id:
                raise ValueError('The session changed. Refresh context controls.')
            backend = getattr(engine, 'backend', None)
            if backend is None or not hasattr(backend, 'configure_context_management'):
                if operation != 'status':
                    raise ValueError('This native client owns its internal context. Open a Dream-managed agent to rewrite it.')
                return {'supported': False, 'enabled': False, 'available': False,
                        'session_id': session_id, 'provider': engine.provider.key, 'model': engine.model,
                        'reason': 'The native client owns its internal context; Dream cannot rewrite that history.'}
            with bind_context(engine._tool_context):
                if operation == 'configure':
                    config = {key: payload[key] for key in CONFIG_KEYS if key in payload}
                    if 'mode' not in config:
                        raise ValueError('Choose Off, Model or Companion explicitly.')
                    result = backend.configure_context_management(config)
                    # Session preferences follow this App through /new and backend handoffs.
                    enabled = config['mode'] != 'off'
                    engine.context_self_edit_override = enabled
                    engine.context_management_override = dict(config)
                    self.initial_context_self_edit = enabled
                    self.initial_context_management = dict(config)
                elif operation == 'review':
                    result = await backend.request_context_review(reason='manual')
                else:
                    result = backend.context_file_status(session_id)
            if self.engine is not engine or engine.session_id != session_id:
                raise ValueError('The session changed. Refresh context controls.')
            return {**result, 'provider': engine.provider.key, 'model': engine.model,
                    'session_id': session_id, 'context_owner': 'Dream'}
        if action in {'skill_selection_status', 'skill_selection_apply'}:
            from ..skills.activation import SkillSelection
            from ..tools.installed_skill_tools import inventory
            from ..tools.context import bind_context
            engine = self.engine
            if engine is None or getattr(engine, 'bot', None) is not None:
                raise ValueError('Choose a main Dream session to manage these skills.')
            selection = getattr(engine, 'skill_selection', None)
            available = await asyncio.to_thread(inventory)
            if engine is not self.engine:
                raise ValueError('The session changed. Refresh Skills.')
            if selection is None:
                selection = engine.skill_selection = SkillSelection.for_new_session(available)
                engine._tool_context.skill_selection = selection
            app_registry = getattr(getattr(engine, '_mcp', None), 'skills', None)
            shadowed = {
                str((item.get('name') if isinstance(item, dict) else getattr(item, 'name', '')) or '').lower()
                for item in available
            }
            app_skills = (await asyncio.to_thread(app_registry.metadata, shadowed=shadowed)
                          if app_registry is not None and hasattr(app_registry, 'metadata') else [])
            if engine is not self.engine:
                raise ValueError('The session changed. Refresh Skills.')
            if action == 'skill_selection_status':
                return {**selection.snapshot(available, engine.session_id), 'app_skills': app_skills}
            if payload.get('session_id') != engine.session_id:
                raise ValueError('The session changed. Refresh Skills before applying.')
            if self._council_busy() or self._project_active_work():
                raise ValueError('Wait for the current turn and queued work to finish before changing active skills.')
            before = (selection.names, selection.revision, selection.source, selection.warning)
            try:
                result = selection.apply(payload.get('names'), payload.get('revision'), available, engine.session_id)
                with bind_context(engine._tool_context):
                    prompt = engine._system_prompt()
                engine.backend.set_system_prompt(prompt)
                engine._assembled_system_prompt = prompt
            except BaseException:
                selection.names, selection.revision, selection.source, selection.warning = before
                raise
            return {**result, 'app_skills': app_skills}
        if action == 'dream_agent_work_stop':
            return self._stop_dream_agent_work(payload.get('request'))
        if action == 'agent_status':
            return self._council_status()
        if action == 'agent_review':
            raise ValueError('The tool-free advisor launcher is retired. Reload Dream Agents to launch a real agent.')
        if action == 'project_open':
            if getattr(self, '_workspace_session_id', None):
                raise ValueError('This conversation keeps its repository. Use New conversation in the project sidebar to open another project.')
            from ..projects.library import ProjectLibrary
            if self._council_busy() or self._project_active_work():
                raise ValueError('Wait for the current turn, queued input or project action to finish.')
            project = ProjectLibrary().get(payload.get('project_id'))
            queued = {**payload, '_project_revision': project['revision'],
                      '_source_session': self.engine.session_id,
                      '_source_generation': getattr(self, '_project_turn_generation', 0)}
            return await self._queue_council_control(queued)
        if action in {'agent_configure', 'agent_work'}:
            return await self._queue_council_control(payload)
        if action == "fresh_start":
            # DREAM-113: never while a turn, a command, queued input or a Council action runs (the chat
            # pane disables its control then too).
            if self._council_busy():
                raise ValueError("Handoff waits until Dream is idle: let the current turn and any queued "
                                 "messages finish, then try again.")
            return self._fresh_start(payload.get("steering", ""))
        if action == "interrupt":
            target = getattr(self, "_turn_interrupt_target", None)
            if target is None or target.done():
                target = getattr(self, "_interrupt_target", None)
            active = target is not None and not target.done()
            if active:
                target.cancel()
            elif getattr(self, "_ordinary_chat_active", False):
                # DREAM-436: the turn has started (the page shows Stop) but its task does not exist yet; the press
                # used to do nothing. _run_turn cancels the task as soon as it is made.
                self._stop_requested = active = True
            held = self._hold_owner_queue()
            return {"interrupted": active, "held": len(held), "held_preview": [self._held_preview(t) for t in held]}
        if action in ("release_held", "discard_held"):
            held = list(getattr(self, "_held_gui_prompts", None) or [])
            if action == "discard_held":
                self._held_gui_prompts = []
                return {"count": len(held)}
            sent = 0
            try:
                for prompt in held:
                    self._queue_gui_prompt(prompt)     # refuses when the queue is full; the rest stay held
                    sent += 1
            finally:
                self._held_gui_prompts = held[sent:]
            return {"count": sent}
        if action in {'agent_stop', 'agent_pause', 'agent_resume', 'agents_pause_all', 'agent_message'}:
            # DREAM-192: the owner's Stop / Pause / Resume of one worker, or Pause all, on this session's backend;
            # DREAM-193: a message to one worker.
            control = getattr(getattr(getattr(self, 'engine', None), 'backend', None), 'worker_control', None)
            if not callable(control):
                raise ValueError('Worker controls are unavailable: this session has no backend with workers yet, or '
                                 'its provider does not report its workers.')
            return control(action, payload.get('run_id'), payload.get('text'))
        if action == 'reconcile_local_request':
            if payload.get('confirmed_idle') is not True:
                raise ValueError('Confirm that the local server request is no longer active before reconciliation.')
            request_id = payload.get('request_id')
            if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
                raise ValueError('Choose the observed request to reconcile.')
            reconcile = getattr(getattr(self.engine, 'backend', None), 'reconcile_local_request', None)
            if not callable(reconcile):
                raise ValueError('Local request reconciliation is unavailable for this adapter.')
            return reconcile(request_id, confirmed_idle=True)
        if action == 'context_window':
            if set(payload) != {'action','session_id','context_limit'}:
                raise ValueError('A context change requires a session and context limit.')
            engine=getattr(self,'engine',None)
            if engine is None or payload['session_id']!=engine.session_id:
                raise ValueError('The active session changed; refresh Context settings.')
            if self._council_busy() or self._project_active_work():
                raise ValueError('Wait for the current turn and queued work to finish before changing context.')
            result=engine.set_context_limit(payload['context_limit'])
            return {**result,'applies':'next turn in this session'}
        if action == "profile":
            from ..gui.settings_panel import save_profile
            return await asyncio.to_thread(save_profile, payload, self._settings_session()[0])
        if action in ("settings_get", "settings_save"):
            return await asyncio.to_thread(self._studio_settings, action, payload)
        if action in ("local_engine_status", "local_engine_load", "local_engine_unload"):
            return await self._page_engine_control(action, payload)
        if action == "performance":
            setter = getattr(getattr(getattr(self, "engine", None), "backend", None), "set_performance_mode", None)
            if not callable(setter):
                raise ValueError("Performance modes are unavailable for this adapter")
            mode = payload.get("mode")
            if not isinstance(mode, str) or mode not in {"custom", "quick", "balanced", "thorough"}:
                raise ValueError("Choose a performance mode: custom, quick, balanced or thorough")
            return setter(mode)
        if action == "extension":
            if type(payload.get("enabled")) is not bool:
                raise ValueError("enabled must be true or false")
            trusted = payload.get("trusted", False)
            if type(trusted) is not bool or (trusted and not str(payload["id"]).lower().startswith("hook:")):
                raise ValueError("Explicit trust applies only to a reviewed hook")
            return await asyncio.to_thread(extensions.set_enabled, payload["id"], payload["enabled"], trusted=trusted)
        if action == "module_trust":
            return await asyncio.to_thread(extensions.trust_module, payload["id"], payload["sha256"])
        if action == "learn_start":
            if getattr(self, "recorder", None) is None:
                self.recorder = demonstrations.Recorder()
            result = await self.recorder.start(payload["name"], region=tuple(payload["region"]),
                                                seconds=payload.get("seconds", 300))
            self.renderer.system(f"● RECORDING {result['name']} — /learn stop ends capture")
            return result
        if action == "learn_stop":
            recorder = getattr(self, "recorder", None)
            return await recorder.stop() if recorder else {"status": "idle"}
        if action == "learn_import":
            return await asyncio.to_thread(demonstrations.import_video, Path(payload["path"]), payload.get("name", ""))
        if action == "learn_extract":
            return await demonstrations.extract(payload["id"])
        if action == "learn_analyze":
            info = demonstrations.read(payload["id"])
            if info["status"] not in {"ready", "draft"}:
                raise ValueError("Extract frames before analyzing")
            self._queue_gui_prompt("/learn analyze " + info["id"])
            return {"queued": True, "provider": self.provider}
        if action == "learn_install":
            return {"path": str(await asyncio.to_thread(demonstrations.install, payload["id"])), "enabled": False}
        if action == "red_team":
            from ..core.execution import ExecutionScope, probe_sandbox
            if type(payload.get("enabled")) is not bool:
                raise ValueError("enabled must be true or false")
            if payload["enabled"]:
                minutes = payload.get("minutes", 15)
                if type(minutes) is not int or not 1 <= minutes <= 120:
                    raise ValueError("Choose a red-team duration between 1 and 120 minutes")
                target = (self.workspace / payload["target"]).resolve()
                scope = ExecutionScope(self.workspace, red_team=True, target_roots=(target,),
                                       expires_at=time.monotonic() + minutes * 60)
                scope.validate()
                capability = await probe_sandbox(scope)
                if not capability.available:
                    raise ValueError("Cannot enable red-team scope: " + capability.reason)
            else:
                scope = ExecutionScope(self.workspace, network=True)
                capability = await probe_sandbox(scope)
            self.engine.execution_scope = scope
            self.engine.execution_capability = capability
            self.engine._command_approvals.clear()
            return self.engine.runtime_status()["execution"]
        raise ValueError("Unknown runtime action")

    def _fresh_start(self, steering: str = "") -> dict:
        """Handoff (DREAM-113; Fresh start until DREAM-175): the conversation becomes one handoff now. What it says reaches the
        terminal and Studio through the one event funnel."""
        if not isinstance(steering,str) or len(steering)>4000 or "\0" in steering:
            raise ValueError("Handoff steering must be text of at most 4,000 characters.")
        events = self.engine.fresh_start(steering=steering) if steering else self.engine.fresh_start()
        for ev in events:
            self._render_event(ev)
        context = getattr(getattr(self.engine, 'backend', None), 'context_report', None)
        if isinstance(context, dict):
            self._render_event(Event('context_budget', context))
        return {"notices": [str(ev.data) for ev in events]}

    def _session_recovery(self, operation: str, argument: str = '', *, owner_command: bool = False) -> dict:
        """Local owner commands, independent of model admission and prompt queues."""
        from ..core import session_recovery
        from ..tools.context import bind_context
        if not isinstance(argument, str) or len(argument) > 200:
            raise ValueError('Choose an exact session ID from /sessions.')
        if operation not in {'compact', 'sessions', 'resume', 'reset'}:
            raise ValueError('Unknown recovery command.')
        if operation in {'compact', 'sessions', 'reset'} and argument:
            raise ValueError(f'/{operation} takes no arguments.')
        if operation == 'sessions' or (operation == 'resume' and argument in {'', 'list'}):
            rows = session_recovery.sessions(self.engine)
            lines = ['Saved conversations in this workspace, including interrupted sessions:']
            lines += [f"/resume {row['id']} | {row['title']} | {row['turn_count']} records"
                      + (' | interrupted or still open' if row['interrupted'] else '') for row in rows]
            if not rows:
                lines.append('No previous conversation is saved in this workspace.')
            result = {'notices': ['\n'.join(lines)], 'sessions': rows}
        else:
            self._context_idle(owner_command=owner_command)
            with bind_context(self.engine._tool_context):
                result = (session_recovery.compact(self.engine) if operation == 'compact'
                          else session_recovery.reset(self.engine) if operation == 'reset'
                          else session_recovery.resume(self.engine, argument))
        if 'sessions' in result and not owner_command:
            # GUI consumes metadata in a picker. Never broadcast the catalog into
            # the live transcript or model history; terminal callers retain prose.
            result['notices'] = []
            result['workspace'] = str(Path(self.engine.workspace).resolve())
            result['session_id'] = self.engine.session_id
            result['limit_per_kind'] = 200
            return result
        if 'history' in result:
            self.bus.conversation.clear()
            for event in result['history']['events']:
                self.bus.conversation.append(Event(event['kind'], event['data']))
            self.bus.conversation.trimmed |= result['history']['trimmed']
            self.bus.publish(Event('history', result['history']))
        for notice in result['notices']:
            self._render_event(Event('system', notice))
        if 'archive' in result:
            context = getattr(self.engine.backend, 'context_report', None)
            if isinstance(context, dict):
                result['context'] = context
                self._render_event(Event('context_budget', context))
        return result

    async def _project_prompt(self, prompt: str) -> str:
        """Associate this session and restore saved text only on explicit input.

        Engine project preparation supplies saved instructions and documents to
        every turn, including autonomous turns, without duplicating them here.
        """
        failure = getattr(self, '_project_open_error', None)
        if failure:
            raise ValueError(failure)
        project = await self._associate_project_session()
        if project is None:
            return prompt
        restored = getattr(self, '_project_restored_context', None)
        if not restored:
            return prompt
        return restored + '\n\nCurrent user request:\n' + prompt

    async def _associate_project_session(self):
        from ..projects.library import ProjectLibrary
        library = ProjectLibrary()
        project = await asyncio.to_thread(library.find_workspace, self.workspace)
        if project is not None:
            await asyncio.to_thread(library.associate, project['id'], self.engine.session_id)
        self._active_project_id = project['id'] if project else None
        return project

    async def _associate_project_on_start(self):
        """A broken catalog is visible without preventing the agent from starting."""
        try:
            await self._associate_project_session()
        except (ValueError, OSError) as exc:
            warning = f'Project association unavailable: {exc}'
            self.renderer.system(warning)
            self.bus.publish(Event('error', warning))

    def _project_active_work(self):
        target = getattr(self, '_interrupt_target', None)
        recorder = getattr(self, 'recorder', None)
        queue = getattr(getattr(self.engine, 'backend', None), '_idle_work', None)
        pending = queue.snapshot() if queue is not None else {}
        return ((target is not None and not target.done())
                or getattr(recorder, 'process', None) is not None
                or bool(pending.get('queued') or pending.get('running')))

    async def _queue_prompt_optimizer(self, body, files):
        """Serialize isolated drafting with ordinary input and provider changes."""
        if self._council_busy() or self._project_active_work():
            raise ValueError('Wait for the current work to finish, or use Quick structure without a model.')
        if not getattr(self.engine, '_backend_available', True):
            raise ValueError('The selected model is unavailable. Use Quick structure or reconnect Dream.')
        if body.get('session_id') != self.engine.session_id or body.get('workspace') != str(self.workspace):
            raise ValueError('The active session changed. Review the draft before optimizing.')
        return await self._queue_council_control({
            'action': 'prompt_optimize', 'draft': dict(body), 'files': [dict(f) for f in files],
            '_source_session': self.engine.session_id,
            '_source_generation': getattr(self, '_project_turn_generation', 0),
            '_source_provider': self.engine.provider.key, '_source_model': self.engine.model,
            '_source_profile': copy.deepcopy(self.engine.profile),
        })

    async def _prepare_optimized_prompt(self, payload):
        from ..core.evaluator import ReviewSettings
        from ..prompt_optimizer import optimize
        if (payload['_source_session'] != self.engine.session_id
                or payload['_source_generation'] != getattr(self, '_project_turn_generation', 0)
                or payload['_source_provider'] != self.engine.provider.key
                or payload['_source_model'] != self.engine.model
                or payload['_source_profile'] != self.engine.profile
                or payload['draft']['workspace'] != str(self.workspace)):
            raise ValueError('Session, model or workspace changed before optimization. Review your draft and retry.')
        # The drafter is roles.evaluator when set (DREAM-145: its fields, the lead's for the rest), else exactly the
        # lead's provider and model as before. The DREAM_EVALUATOR_* variables are deliberately not read here
        # (role=None), the existing choice for this path. An unusable settings file raises: the optimization fails
        # with that message, nothing falls back. No Engine is created, no main history is reused and no weights are
        # loaded.
        from ..core import settings as runtime_settings
        role = runtime_settings.role("evaluator") or {}
        if role:
            settings = ReviewSettings.resolve(self.engine, provider=role.get("provider"), model=role.get("model"),
                                              role=None)
        else:
            settings = ReviewSettings(provider=self.engine.provider, model=self.engine.model,
                                      profile=self.engine.profile, timeout=(120.0 if is_local(self.engine.provider) else None),
                                      shared_signin=shared_account_selected(self.engine))
        fields = {k: v for k, v in payload['draft'].items() if k not in ('session_id', 'workspace')}
        return await optimize(fields, payload['files'], self.workspace, settings)

    async def _execute_council_control(self, request):
        if request.payload.get('action') == 'connection_reconnect':
            result = failure = None
            self.bus.publish(Event('turn_start', {}))
            try:
                payload = request.payload
                if payload.get('session_id') != self.engine.session_id:
                    raise ValueError('The session changed before reconnect. No connection was replaced.')
                result = await self._reconnect_provider(fresh=payload['fresh'],
                    expected_engine=payload['_source_engine'], expected_generation=payload['_source_generation'])
            except asyncio.CancelledError:
                failure = ValueError('Reconnect was interrupted. Inspect the connection before retrying; no prompt was replayed.')
                raise
            except Exception as exc:
                failure = ValueError(str(exc))
                self.bus.publish(Event('error', str(exc)))
            finally:
                self._council_pending = None
                self.bus.publish(Event('hello', self._studio_session_info()))
                self.bus.publish(Event('turn_end', {}))
                if not request.future.done():
                    if failure:
                        request.future.set_exception(failure)
                    else:
                        request.future.set_result(result)
            return
        if request.payload.get('action') == 'prompt_optimize':
            self.bus.publish(Event('turn_start', {}))
            result = failure = None
            try:
                result = await self._run_turn(self._prepare_optimized_prompt(request.payload))
                if self.interrupted or result is None:
                    failure = ValueError('Prompt optimization stopped. Your task was not sent; keep or edit the draft.')
            except asyncio.CancelledError:
                failure = ValueError('Dream closed before prompt optimization completed. Your task was not sent.')
                raise
            except Exception as exc:
                failure = ValueError(str(exc) or 'Prompt optimization failed. Your task was not sent.')
            finally:
                self._council_pending = None
                self.bus.publish(Event('hello', self._studio_session_info()))
                self.bus.publish(Event('turn_end', {}))
                if not request.future.done():
                    if failure:
                        request.future.set_exception(failure)
                    else:
                        request.future.set_result(result)
            return
        if request.payload.get('action') != 'project_open':
            return await super()._execute_council_control(request)
        self.bus.publish(Event('turn_start', {}))
        result = None
        failure = None
        try:
            result = await self._open_project(request.payload)
        except asyncio.CancelledError:
            failure = ValueError('Project opening interrupted. Check the active session before retrying.')
            raise
        except Exception as exc:
            failure = ValueError(str(exc))
            self.bus.publish(Event('error', str(exc)))
        finally:
            self._council_pending = None
            self.bus.publish(Event('hello', self._studio_session_info()))
            self.bus.publish(Event('turn_end', {}))
            if not request.future.done():
                if failure:
                    request.future.set_exception(failure)
                else:
                    request.future.set_result(result)

    async def _open_project(self, payload):
        """Only the App input consumer may cross provider lifetime boundaries."""
        from ..projects.library import ProjectLibrary
        if (not self._gui_prompts.empty() or self._deferred_gui_prompt is not None
                or getattr(self, '_active_loop', None) is not None
                or self._project_active_work()
                or payload['_source_session'] != self.engine.session_id
                or payload['_source_generation'] != getattr(self, '_project_turn_generation', 0)):
            raise ValueError('Input or session changed while opening the project; queued work was not redirected.')
        library = ProjectLibrary()
        project = await asyncio.to_thread(library.get, payload['project_id'])
        if project['revision'] != payload['_project_revision']:
            raise ValueError('Project changed while opening. Review its settings and try again.')
        workspace = Path(project['workspace'])
        if not workspace.is_dir() or workspace.resolve() != workspace:
            raise ValueError('The saved workspace is missing or its path changed. Restore it or add a new project.')
        source_session = payload.get('session_id')
        restored = (await asyncio.to_thread(library.restored_context, project['id'], source_session)
                    if source_session is not None else None)
        from ..core.project_bootstrap import initialize
        instruction_warnings = await asyncio.to_thread(initialize, workspace)
        for warning in instruction_warnings:
            self.renderer.system(warning)
            self.bus.publish(Event("system", warning))
        old = self.engine
        old_workspace = self.workspace
        old_checkpoints = self.checkpoints
        old_instruction_warnings = getattr(self, "project_instruction_warnings", [])
        previous = await asyncio.to_thread(library.find_workspace, old_workspace)
        if previous:
            await asyncio.to_thread(library.associate, previous['id'], old.session_id)
        self.provider, self.model, self.moe = old.provider.key, old.model, old._moe
        candidate = None
        studio = getattr(self, 'studio', None)
        if studio is not None:
            studio.pages.bind_workspace(None)
        try:
            # Consolidation is a model request. Project opening only saves/closes
            # the existing session; explicit later consolidation remains separate.
            await old.stop(consolidate=False)
            self._reset_session_accounting()
            self.workspace = workspace
            self.checkpoints = checkpoints.default_store(workspace=workspace)
            self.project_instruction_warnings = instruction_warnings
            candidate = self._boot_engine()
            candidate.effort = old.effort
            await asyncio.to_thread(library.associate, project['id'], candidate.session_id)
            await candidate.start()
            self.engine = candidate
            self._bind_automation()
            self._bind_session_agents()
        except BaseException as exc:
            if candidate is not None and isinstance(exc, asyncio.CancelledError):
                # Engine.start handles ordinary exceptions itself. Cancellation
                # is a BaseException and still needs cleanup on this owner task.
                try:
                    await candidate._cleanup()
                except BaseException as cleanup_error:
                    exc.add_note(f'Project connection cleanup failed: {cleanup_error}')
            self.workspace = old_workspace
            if studio is not None:
                studio.pages.bind_workspace(old_workspace)
                self.bus.publish(Event('preview_links_changed', {}))
            self.checkpoints = old_checkpoints
            self.project_instruction_warnings = old_instruction_warnings
            self._project_open_error = ('Project opening did not complete. The prior connection may be closed. '
                                        'Open a project again before sending work; no prompt was replayed.')
            raise
        self._project_open_error = None
        self._project_restored_context = restored
        self._active_project_id = project['id']
        self.provider_label = self.engine.provider_label
        self.provider_kind = self.engine.provider.key
        if studio is not None:
            studio.pages.bind_workspace(workspace)
            studio.reset_project_view()
        self.bus.conversation.clear()
        self.bus.publish(Event('history', {'events': [], 'trimmed': False}))
        for warning in instruction_warnings:
            self.bus.publish(Event("system", warning))
        message = ('Saved conversation context is ready for your next message. This is a new agent session; '
                   'no tools were replayed.' if restored else 'Project opened in a new chat. Send a message to begin.')
        self.renderer.system(message)
        self.bus.publish(Event('system', message))
        return {'project_id': project['id'], 'session': self._studio_session_info(),
                'restoration': 'saved_context' if restored else 'new_chat', 'source_session_id': source_session}

    def _telemetry_snapshot(self) -> dict[str, Any]:
        """GPU + inference numbers for the Studio pane — the same sources the
        terminal footer reads, so the two panes can never disagree."""
        from dataclasses import asdict

        out: dict[str, Any] = {"available": True}
        try:
            snap = self.gpu.snapshot() if self.gpu is not None else None
            out["gpu"] = asdict(snap) if snap is not None else None
        except Exception:
            out["gpu"] = None
        try:
            out["inference"] = self.meter.snapshot() if self.meter is not None else None
        except Exception:
            out["inference"] = None
        return out

    async def _next_input(self) -> str | QueuedPrompt | LinkedPrompt | CouncilRequest:
        """The next prompt, from whichever pane produces one first.

        With no GUI this is exactly the old call, so the terminal path is
        unchanged. With one, a prompt typed in the browser wakes the REPL —
        which does mean an unsent line being typed in the terminal is discarded,
        the one visible cost of driving one session from two places.
        """
        held = self._take_typed()
        if held is not None:
            return held
        if self._deferred_gui_prompt is not None:
            line, self._deferred_gui_prompt = self._deferred_gui_prompt, None
            return line
        draft = getattr(self, "turn_input", None)
        prefill = "\n".join(filter(None, (getattr(self, "_prefill", ""), draft.text if draft else "")))
        self._prefill = ""
        if draft is not None:
            draft.text = ""
        start = {"default": prefill} if prefill else {}   # nothing to put back: the prompt call as it always was
        with patch_stdout():
            if self.studio is None and self._automation(False) is None:
                line = await self.session.prompt_async(PROMPT, **start)
            else:
                line = await self._typed_or_gui(start)
                if not isinstance(line, _Typed):
                    self._prefill = prefill   # a GUI prompt came first: the text waits for the next prompt box
                    return line
        # Outside patch_stdout: the optimizer prints Rich output, which its proxy would show as raw codes.
        line = await self._optimized(line)
        if line and not is_side_question(line):
            self.bus.publish(Event("user", line))
        return self._read_twice(line)

    async def _typed_or_gui(self, start: dict):
        """The terminal's prompt and the GUI's queue together: a typed line comes back as _Typed."""
        typed = asyncio.ensure_future(self._serve_until_stopped() if getattr(self, "serve", False)
                                      else self.session.prompt_async(PROMPT, **start))
        from_gui = asyncio.ensure_future(self._gui_prompts.get())
        automation=self._automation(False)
        automatic=asyncio.create_task(automation.wait_ready()) if automation is not None else None
        candidates={typed,from_gui}|({automatic} if automatic is not None else set())
        try:
            done, pending = await asyncio.wait(candidates,return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            for task in candidates:task.cancel()
            await asyncio.gather(*candidates,return_exceptions=True)
            raise
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        # Prefer terminal input when both arrive together; keep the GUI
        # message in the queue instead of consuming and silently losing it.
        winner = typed if typed in done else from_gui if from_gui in done else automatic
        if winner is automatic:
            return winner.result()
        if typed in done and from_gui in done:
            self._deferred_gui_prompt = from_gui.result()
        if winner is from_gui:
            line = winner.result()
            if isinstance(line, CouncilRequest):
                return line
            self.renderer.system(f"⟵ studio: {(line.text if isinstance(line, (QueuedPrompt, LinkedPrompt)) else line)[:80]}")
            return line
        return _Typed(winner.result())

    async def _serve_until_stopped(self):
        """--serve (DREAM-798): there is no terminal to read, so the typed line never comes. A request to stop
        ends the session the way Ctrl-D does."""
        await self._serve_stop.wait()
        raise EOFError

    def _typed_during_turn(self, text: str) -> None:
        task = asyncio.ensure_future(self._send_typed(text))
        self._typed_tasks.add(task)
        task.add_done_callback(self._typed_tasks.discard)

    async def _send_typed(self, text: str) -> None:
        """Enter in the prompt box while a turn works (the owner, 2026-10-11, as in Claude Code): into the running
        turn when it can take a message now (an ordinary turn on a local or OpenAI-compatible model; the model reads
        it after its current step), else it waits and goes as the next prompt, as a /command always does."""
        if is_side_question(text):
            try:await self._btw_command(text.strip()[4:].strip())
            except (ValueError,OSError) as exc:self.renderer.error(str(exc))
            return
        import uuid
        inbox = getattr(self.engine, "_steering_inbox", None)
        if (not text.lstrip().startswith("/") and getattr(self, "_ordinary_chat_active", False)
                and inbox is not None and inbox.open):
            identifier = uuid.uuid4().hex
            try:
                await inbox.submit(text, identifier)
            except ValueError:
                pass
            else:
                self._typed_steered.append((inbox, identifier, text))
                self.renderer.typed(text, "sent into this turn: the agent reads it after its current step")
                return
        self._typed_queue.append(text)
        self.renderer.refresh_live()

    def _take_typed(self) -> str | None:
        """What was typed during the last turn and not taken into it, in order: the next prompt, as in Claude Code.
        After a stop (Ctrl-C) it goes back into the prompt box instead, to send or change."""
        if not hasattr(self, "_typed_queue"):
            return None
        self._typed_queue[:0] = [text for inbox, identifier, text in self._typed_steered
                                 if inbox.receipts.get(identifier, {}).get("status") == "retained"]
        self._typed_steered.clear()
        if not self._typed_queue:
            return None
        if self.interrupted:
            self._prefill = "\n".join(filter(None, (self._prefill, *self._typed_queue)))
            self._typed_queue.clear()
            return None
        line = self._typed_queue.pop(0)
        self.renderer.typed(line, "typed during the last turn")
        if not is_side_question(line):self.bus.publish(Event("user", line))
        return self._read_twice(line)

    async def _optimized(self, line: str) -> str:
        """The prompt optimizer on what was just typed (the owner, 2026-10-11, as their Claude Code mod): two reads;
        a rewrite waits for Send or Edit. Off, skipped, a short reply, a command, or clear as typed: as typed.
        "" means nothing is sent now (Edit, or a stop): the text is back in the prompt box."""
        from ..prompt_optimizer import is_trivial, review_twice
        if getattr(self, "_as_typed_once", False):
            self._as_typed_once = False
            return line
        if not getattr(self, "prompt_optimizer", False) or self.engine is None or is_trivial(line):
            return line
        if self.optimizer_skip_once:
            self.optimizer_skip_once = False
            return line
        from ..core import settings as runtime_settings
        from ..core.evaluator import ReviewSettings
        from ..prompt_optimizer import digest
        try:
            role = runtime_settings.role("evaluator") or {}   # the Prompt Optimizer page's drafter, when one is set
            settings = (ReviewSettings.resolve(self.engine, provider=role.get("provider"), model=role.get("model"),
                                               role=None) if role else
                        ReviewSettings(provider=self.engine.provider, model=self.engine.model,
                                       profile=self.engine.profile, timeout=(60.0 if is_local(self.engine.provider) else None),
                                       shared_signin=shared_account_selected(self.engine)))
            step = lambda n: n == 1 and self.renderer.system("prompt optimizer: reading your prompt twice (Ctrl+C stops)")
            found = await self._run_turn(review_twice(line, digest(self._recent_rows()), self.workspace, settings, step))
        except Exception as exc:
            why = (f"a read took longer than {settings.timeout:g} s" if isinstance(exc, TimeoutError) and settings.timeout is not None
                   else f"{type(exc).__name__}: {exc}")
            self.renderer.system(f"prompt optimizer could not read it ({why}); sent as typed")
            return line
        if self.interrupted:
            self.renderer.system("prompt optimizer stopped; your prompt is back in the box")
            self._prefill = line
            return ""
        if found is None:
            return line
        self.renderer.rewritten_prompt(found["rewritten"], found["problems"])
        if await self._send_or_edit() == "send":
            return found["rewritten"]
        self._prefill, self._as_typed_once = found["rewritten"], True
        return ""

    async def _send_or_edit(self) -> str:
        """The rewrite's two buttons, as keys: S or Enter sends it; E or Esc puts it in the prompt box to change."""
        from prompt_toolkit.application import Application
        from prompt_toolkit.layout import Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        keys = KeyBindings()
        for key, answer in (("enter", "send"), ("s", "send"), ("S", "send"), ("e", "edit"), ("E", "edit"),
                            ("escape", "edit"), ("c-c", "edit")):
            keys.add(key, eager=True)(lambda event, answer=answer: event.app.exit(result=answer))
        bar = HTML('  <b><style fg="#edbd62">[S] Send</style></b>   <style fg="#f5dfb6">[E] Edit</style>'
                   '   <style fg="#a89a87">Enter sends · Esc edits</style>')
        choice = Application(layout=Layout(Window(FormattedTextControl(bar), height=1)),
                             key_bindings=keys, erase_when_done=True)
        self._second_prompt = choice          # DREAM-693: the window's close can leave this screen too
        try:
            return await choice.run_async()
        finally:
            self._second_prompt = None

    def _recent_rows(self) -> list[tuple[str, str]]:
        """This session's recent messages, for the optimizer to tell whether the work has a plan."""
        rows = []
        for event in self.bus.conversation.snapshot()["events"]:
            data = event.get("data")
            if event.get("kind") == "user":
                rows.append(("user", data.get("text", "") if isinstance(data, dict) else str(data or "")))
            elif event.get("kind") == "assistant_done" and isinstance(data, str):
                rows.append(("assistant", data))
        return rows[-6:]

    def _read_twice(self, line: str) -> str:
        """Read x2 for what is typed in this terminal, as the Chat tab does for its box (gui/server.py): the
        request, then again. A page's prompt comes doubled already; a command stays as typed."""
        if not self.read_twice or not line.strip() or line.lstrip().startswith("/"):
            return line
        from ..gui.server import READ_AGAIN
        return line + READ_AGAIN + line

    async def _page_engine_control(self, action: str, payload: dict):
        """DREAM-800: Load model and Unload model from the page, for a Dream used in a browser. The desktop window
        does this through its own bridge; without the window the page asks here. What decides anything about the
        GPUs is the window's own load and unload (dream.local.page_engine)."""
        if getattr(self, "bot", None) is not None:
            raise ValueError("A bot does not load or unload models.")
        from ..local.page_engine import PageEngine
        engine = getattr(self, "_page_engine", None)
        if engine is None:
            engine = self._page_engine = PageEngine()
        if action == "local_engine_status":
            if set(payload) - {"action", "models"} or type(payload.get("models", False)) is not bool:
                raise ValueError("Invalid local model status request.")
            return await asyncio.to_thread(engine.status, with_models=payload.get("models", False))
        if action == "local_engine_load":
            if set(payload) != {"action", "id"}:
                raise ValueError("Choose a model from the list.")
            return await asyncio.to_thread(engine.load, payload["id"])
        if set(payload) != {"action"}:
            raise ValueError("Invalid unload request.")
        return await asyncio.to_thread(engine.unload)

    async def _shutdown(self, *, allow_consolidation: bool = True) -> None:
        self._accepting_input = False
        page_engine = getattr(self, "_page_engine", None)
        if page_engine is not None:          # DREAM-800: a model the page loaded is stopped as the window's is
            self._page_engine = None
            await asyncio.to_thread(page_engine.close)
        side=getattr(self,'_side_question_lane',None)
        if side is not None:await side.cancel()
        automation=getattr(self,'_session_automation',None)
        if automation is not None:automation.close()
        agents = getattr(self, '_session_agents', None)
        if agents is not None:
            await agents.close()
        bench = getattr(self, '_bench', None)
        if bench is not None:
            await bench.close()
        pending = getattr(self, '_council_pending', None)
        if pending is not None and not pending.future.done():
            pending.future.set_exception(ValueError('Dream closed before the queued agent request ran.'))
            self._council_pending = None
        recorder = getattr(self, "recorder", None)
        if recorder is not None:
            await recorder.stop()
        # The hidden frame (headless Chromium) goes with the session, not with
        # the idle reaper.
        try:
            from ..gui import preview as _preview

            if _preview._PREVIEW is not None:
                await asyncio.wait_for(_preview._PREVIEW.aclose(), 5)
        except Exception:
            pass
        # Consolidation is opt-in: ask before committing this session to long-term
        # memory, so Dream doesn't silently remember every session. Default No.
        # DREAM_CONSOLIDATE=1 forces it on without asking; a closed stdin (Ctrl-D)
        # can't be prompted, so it defaults No.
        # Read the config directly (NOT self.consolidate_on_exit): the model-picker
        # path threads that flag as True by default, which would silently
        # auto-consolidate. Only DREAM_CONSOLIDATE=1 forces it on; otherwise ask.
        if getattr(self.engine, "memory_unavailable", ""):
            allow_consolidation = False
        decided = getattr(self, "_exit_consolidate", None)
        # DREAM-658: an explicit "do not save" (the window's close-without-saving, `/quit nosave`) wins over
        # DREAM_CONSOLIDATE=1; that setting only spares the question when the owner has not chosen.
        commit = allow_consolidation and decided is not False and (config.CONSOLIDATE_ON_EXIT or decided is True)
        if allow_consolidation and self.engine and not commit and decided is None:
            ans = await self._read_answer(
                "  Conversation is saved. Generate a summary and commit this session to long-term memory? "
                "This optional model pass may take several minutes. [y/N] · ")
            commit = (ans or "").strip().lower() in ("y", "yes")
            if commit and getattr(self, "_exit_label", None) is None:
                self._exit_label = memory_label(await self._read_answer(
                    "  Label this memory, e.g. 09.28.26 - rocket animation - day 2 (Enter to skip) · ") or "")
        if self.studio is not None:
            from ..tools.context import set_studio

            set_studio(None)
            studio, self.studio = self.studio, None
            try:
                await studio.stop()
            except Exception:
                pass
        if self.gpu is not None:
            gpu, self.gpu = self.gpu, None
            await asyncio.to_thread(gpu.stop)  # joins a thread — not on the loop
        if not self.engine:
            return
        self.renderer.system("generating optional summary and memories…" if commit
                             else "closing with saved conversation; skipping memory consolidation…")
        label = getattr(self, "_exit_label", None) if commit else None
        try:
            summary = await (self.engine.stop(consolidate=commit, label=label) if label
                             else self.engine.stop(consolidate=commit))
        finally:
            await asyncio.to_thread(self.bus.close_workspace_state)
        if summary:
            self.renderer.system(f"session summary: {summary}")
        self.renderer.info("Goodnight. 🌙")

    # --- slash commands ------------------------------------------------------

    def _settings_session(self, *, engine=...) -> tuple[str, str | None, dict]:
        """(provider, model, what this session knows) for settings.effective(): the /maxtokens override, the
        local preset's max_tokens and the performance cap. Before a session starts: the requested provider/model."""
        engine = self.engine if engine is ... else engine
        provider, model = (engine.provider.key, engine.model) if engine is not None else (self.provider, self.model)
        session = {"roles.main": {"provider": provider, "model": model}}
        if config.MAX_OUTPUT_TOKENS_OVERRIDE is not None:
            session["output.max_tokens"] = config.MAX_OUTPUT_TOKENS_OVERRIDE
        backend = getattr(engine, "backend", None)
        if isinstance(getattr(backend, "_local_options", None), dict) and "max_tokens" in backend._local_options:
            session["output.preset_max_tokens"] = backend._local_options["max_tokens"]
        if isinstance(getattr(backend, "_active_performance", None), dict):
            session["output.performance"] = backend._active_performance["output_tokens"]
        return provider, model, session

    def _studio_settings(self, action: str, payload: dict) -> dict:
        """Studio's Settings tab (DREAM-143): `settings_get` is the view, `settings_save` changes one key through
        the `dream settings` writer and returns the new view. A changed vitals switch also applies to this
        session, as /settings does."""
        from ..core import settings
        from ..gui import settings_panel
        # Capture the instance, not the process-wide settings destination. This
        # method executes in a worker after any queue delay, so validate here.
        engine = self.engine
        captured_workspace = Path(self.workspace).expanduser().resolve() if self.workspace is not None else None
        session_id = getattr(engine, "session_id", None) or self._settings_startup_id
        backend = getattr(engine, "backend", None)
        provider, model, session = self._settings_session(engine=engine)
        mode = self.mode
        if (self.engine is not engine or self.workspace != captured_workspace
                or (engine is not None and engine.session_id != session_id)):
            raise ValueError("The workspace or session changed. Refresh Settings and try again.")
        identity = {"workspace": str(captured_workspace) if captured_workspace is not None else None,
                    "session_id": session_id, "settings_session_kind": "running" if engine is not None else "startup"}
        with settings.bind_workspace(captured_workspace):
            result = {}
            if action == "settings_save":
                settings.validate_save_identity(payload, workspace=captured_workspace, session_id=session_id)
                key = payload.get("key")
                result = settings_panel.save(key, payload.get("value"), scope=payload.get("scope", "global"),
                                             provider=provider)
                # A save can finish after a session switch. It still belongs to
                # the captured workspace, and must never configure a new engine.
                if (self.engine is engine and getattr(engine, "backend", None) is backend
                        and self.workspace == captured_workspace
                        and (engine is None or engine.session_id == session_id)):
                    if key == "behaviour.vitals" and hasattr(backend, "vitals"):
                        backend.vitals = settings.vitals_enabled()
                    if key in settings.CONTEXT_SETTINGS and hasattr(backend, "apply_context_policy"):
                        backend.apply_context_policy()
                    if key == settings.NESTED_SETTING and hasattr(backend, "apply_worker_cap"):
                        backend.apply_worker_cap()
            view = settings_panel.view(provider=provider, model=model, session=session, mode=mode,
                                       running_max_tokens=config.MAX_OUTPUT_TOKENS)
        view.update(identity)
        return {**result, "settings": view} if action == "settings_save" else view

    async def _settings_command(self, arg: str) -> None:
        """/settings (DREAM-142): the effective table with sources, and set/unset/check through the same
        resolver and writer as `dream settings`. A changed vitals switch also applies to this session. `check` asks
        the local engine for model names (DREAM-148) from a worker thread, so a slow engine never freezes the
        session or Studio."""
        from ..core import settings
        from ..core.profiles import printable    # DREAM-147: no text from a settings file reaches the console raw
        c = self.renderer.console
        verb, _, rest = arg.partition(" ")
        verb, rest = verb or "show", rest.strip()
        try:
            if verb in ("show", "get"):
                provider, model, session = self._settings_session()
                rows = settings.effective(provider=provider, model=model, session=session)
                c.print(printable(f"resolved for provider {provider}, model {model or '(provider default)'}"),
                        style="dim", markup=False, highlight=False, emoji=False)
                # The window this session fills and compacts against (the owner,
                # 2026-10-11, read numeric.ctx_window's 200000 below as this session's: it is Claude's fallback only).
                backend = getattr(self.engine, "backend", None)
                window = backend._window() if hasattr(backend, "_window") else getattr(backend, "n_ctx", None)
                if verb == "show" and window:
                    report = backend.capability_status().get('context_tokens', {}) if hasattr(backend, 'capability_status') else {}
                    origin = ("as the model server reports it" if report.get('known') and report.get('value') == window
                              else "effective runtime limit; server provenance not established")
                    c.print(f"context window in use: {window:,} tokens, {origin} "
                            "(numeric.ctx_window below is only Claude's fallback)", style="dim", markup=False,
                            highlight=False, emoji=False)
                if verb == "get":
                    if rest not in rows:
                        c.print(printable(f"no setting named {rest or '(none)'}   usage: /settings get <key>"),
                                markup=False, highlight=False, emoji=False)
                        return
                    rows = {rest: rows[rest]}
                from rich.text import Text
                for key, row in rows.items():
                    line = Text(f"{printable(key):<36} {printable(str(row.value)):<40} ")
                    line.append(printable(row.source), style="dim")
                    c.print(line, highlight=False, emoji=False)
            elif verb == "path":
                for name, where in settings.paths().items():
                    # markup off: a workspace named "notes [draft]" or "x[link=...]y" is shown as it is (DREAM-147)
                    c.print(printable(f"{name:<14} {where}"), markup=False, highlight=False, emoji=False)
            elif verb == "check":
                report = await asyncio.to_thread(settings.check, provider=self.engine.provider.key,
                                                 model=self.engine.model, ask_engine=True)
                c.print(printable(json.dumps(report, indent=2, ensure_ascii=False)), markup=False, highlight=False, emoji=False)
            elif verb in ("set", "unset"):
                # A trailing --project writes this workspace's .dream/settings.json (DREAM-146).
                words = rest.rsplit(None, 1)
                scope = "project" if words and words[-1] == "--project" else "global"
                if scope == "project":
                    rest = words[0] if len(words) > 1 else ""
                pieces = rest.split(None, 1)
                key = pieces[0] if pieces else ""
                value = pieces[1].strip() if len(pieces) > 1 else ""
                if not key or (verb == "set" and not value) or (verb == "unset" and value):
                    c.print(f"usage: /settings {verb} <key>" + (" <value>" if verb == "set" else "") + " [--project]",
                            markup=False, highlight=False, emoji=False)
                    return
                note = (settings.set_value(key, value, scope=scope) if verb == "set"
                        else settings.unset_value(key, scope=scope))
                changed = verb == "set" or note != f"{key} was not set"
                if changed and key == "behaviour.vitals" and hasattr(self.engine.backend, "vitals"):
                    self.engine.backend.vitals = settings.vitals_enabled()
                if changed and key in settings.CONTEXT_SETTINGS and hasattr(self.engine.backend, "apply_context_policy"):
                    self.engine.backend.apply_context_policy()
                if changed and key == settings.NESTED_SETTING and hasattr(self.engine.backend, "apply_worker_cap"):
                    self.engine.backend.apply_worker_cap()       # DREAM-197: the running session's next reply
                c.print(printable(f"{key}: {note}"), style="green", markup=False, highlight=False, emoji=False)
                for warning in settings.role_notes(self.engine.provider.key) if key.startswith("roles.") else ():
                    c.print(printable(warning), style="yellow", markup=False, highlight=False, emoji=False)
            else:
                c.print("usage: /settings [show | get <key> | path | set <key> <value> [--project] | "
                        "unset <key> [--project] | check]", markup=False, highlight=False, emoji=False)
        except (ValueError, OSError) as exc:
            c.print(printable(f"settings: {exc}"), style="red", markup=False, highlight=False, emoji=False)

    async def _choose_terminal_model(self) -> str | None:
        """Choose offline metadata; never probe providers merely to open a menu."""
        from prompt_toolkit.shortcuts import radiolist_dialog
        from prompt_toolkit.key_binding import merge_key_bindings

        options = model_options(self.provider, self.engine.model)
        if not options:
            self.renderer.console.print(Text(
                'No model suggestions for this provider. Use /model MODEL_ID to select one.', style='dim'))
            return None
        dialog = radiolist_dialog(
            title='Choose model · ' + self.provider,
            text='Suggestions are not a check of account access. Escape cancels.\n'
                 'Use /model MODEL_ID for a custom model.',
            values=options,
            default=self.engine.model if any(key == self.engine.model for key, _ in options) else None,
            ok_text='Use model', cancel_text='Cancel')
        keys = KeyBindings()

        @keys.add('escape')
        @keys.add('c-c')
        def cancel(event):
            event.app.exit(result=None)

        dialog.key_bindings = merge_key_bindings([dialog.key_bindings, keys])
        return await dialog.run_async()

    async def _build_command(self, arg: str) -> None:
        """DREAM-781: /build <goal> starts a gated build (the main model orchestrates: planner, builders, a verifier at
        every phase). /build alone shows where the gates stand; /build off turns gating off for this plan,
        which only the owner may do. Fails never stop a build: from the third at one gate the model is told to
        step back and rethink, and another model checks it next (the owner, 2026-11-28)."""
        from ..core import build_pipeline, plan_store, turn_origin
        c = self.renderer.console
        word = " ".join(arg.split())
        engine = getattr(self, "engine", None)
        try:
            path = (plan_store.plan_path(self.workspace, getattr(engine, "session_id", None))
                    if engine is not None and self.workspace is not None else None)
        except (OSError, ValueError):
            path = None
        if path is not None and await asyncio.to_thread(build_pipeline.continues_here, self.workspace, path):
            # This folder's gated build has no conversation working on it: this one continues it at its next plan
            # update, so its gates are the ones shown and switched off here.
            path = Path(os.path.abspath(self.workspace)) / plan_store.PLAN_NAME
        lower = word.lower()
        if lower in ("", "status"):
            record = await asyncio.to_thread(build_pipeline.load, path) if path is not None else None
            if record and record.get("broken"):
                c.print("This plan's gate record is damaged and cannot be read, so every gated action is refused. "
                        "/build off clears it (and turns gating off for this plan).", markup=False, highlight=False)
                return
            if not record or not record["gated"]:
                c.print("No gated build in this conversation. Start one with /build followed by what you want built.",
                        markup=False, highlight=False)
                return
            words = {"open": "not checked yet", "checking": "being checked", "passed": "passed",
                     "failed": "failed, being fixed"}
            c.print("Gated build. A phase is done only after a verifier passes it.", markup=False, highlight=False)
            for name, row in record["phases"].items():
                fails = build_pipeline.fails(row)
                stale = await asyncio.to_thread(build_pipeline.stale_pass, self.workspace, row)
                state = f"needs a fresh check ({stale})" if stale else words[row['state']]
                c.print(f"  {name}: {state}" + (f" ({fails} fail(s))" if fails else ""),
                        markup=False, highlight=False)
            c.print("/build off turns gating off for this plan.", markup=False, highlight=False)
            return
        if lower == "off":
            if path is None:
                c.print("There is no plan in this conversation yet.", markup=False, highlight=False)
                return
            try:
                was = await asyncio.to_thread(build_pipeline.ungate, path)
                bus = getattr(self, "bus", None)
                if was and bus is not None:             # DREAM-782: the plan strip stops saying "gated" now
                    from types import SimpleNamespace
                    from ..tools import project
                    await asyncio.to_thread(project.show_gates, SimpleNamespace(emit=bus.publish), path)
                c.print("Gating is off for this plan. Phases can be marked done without a verifier." if was else
                        "This plan was not gated.", markup=False, highlight=False)
            except (OSError, ValueError) as exc:
                self.renderer.error(str(exc))
            return
        # The owner typed a command; the process text is Dream's and is logged as Dream's, his goal as his.
        await self._ask_owner("The owner started a gated build with /build. You are its orchestrator.\n"
                              + build_pipeline.PLAYBOOK + "\n\nOwner goal:\n" + word, origin=turn_origin.BUILD)

    async def _sandman_command(self, arg: str) -> None:
        """DREAM-739: /sandman shows it; on|off turns it on or off; auto on|off is the approval (no asking before a
        call); ask and verify have the model call a helper now."""
        from ..core import sandman
        c = self.renderer.console
        word = " ".join(arg.lower().split())
        if word in ("ask", "advise", "advice", "verify", "check"):
            checking = word in ("verify", "check")
            from ..core import turn_origin
            # The owner typed a command; the sentence is Dream's, and is logged as Dream's.
            await self._ask_owner(
                ("Have another model check your finished work now: call sandman_verify, then tell me its verdict and "
                 "what you will do about it." if checking else
                 "Ask another model for advice now: call sandman_advise, then tell me what it advised and what you "
                 "will do."), origin=turn_origin.SANDMAN)
            return
        try:
            if word in ("on", "off"):
                await asyncio.to_thread(sandman.set_on, word == "on")
            elif word in ("auto", "auto on", "auto off"):
                await asyncio.to_thread(sandman.set_auto, word != "auto off")
            elif word:
                c.print("usage: /sandman [on | off | auto on | auto off | ask | verify]", markup=False)
                return
            shot = await asyncio.to_thread(sandman.snapshot)
        except (OSError, ValueError) as exc:
            self.renderer.error(f"Sandman could not be changed: {exc}")
            return
        if not shot["on"]:
            c.print("Sandman is off. Other models are asked only when you ask for one. Turn it on with /sandman on.",
                    markup=False, highlight=False)
        elif shot["auto"]:
            c.print("Sandman is on and Auto Sandman is on: your main model may ask the models below without asking you.",
                    markup=False, highlight=False)
        else:
            c.print("Sandman is on. Auto Sandman is off: Dream asks you to allow each call.", markup=False, highlight=False)
        roles = {role["id"]: role["label"].lower() for role in shot["roles"]}
        for place, row in enumerate([row for row in shot["helpers"] if row["on"]], 1):
            role = "" if row["role"] in ("anything", "custom") else f", {roles[row['role']]}"
            away = "" if row["state"] == "ready" else f" ({row['note'].rstrip('.').lower()})"
            c.print(f"  {place}. {row['provider_label']} · {row['model_label']}{role}{away}", markup=False, highlight=False)
        if not any(row["on"] for row in shot["helpers"]):
            c.print("  No helper is switched on.", markup=False, highlight=False)
        c.print("Choose helpers and roles in Settings, Sandman.", markup=False, highlight=False)

    async def _command(self, line: str) -> bool:
        if line.startswith(('/skill ', '/plugin ')):
            from ..core.invocations import expand_invocation
            try:
                prompt = await asyncio.to_thread(expand_invocation, line)
            except ValueError as exc:
                _command_notice(self, str(exc))
                return False
            from ..core import turn_origin

            await self._ask_owner(prompt,origin=prompt.origin)
            return False
        """Return True to quit."""
        parts = line[1:].split(maxsplit=1)
        if not parts:  # a bare "/" (or "/   ") must not crash the REPL
            return False
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        store = self.engine.store
        c = self.renderer.console

        # DREAM-681: the name first. Only these six read the engine; /login and the rest must not touch it.
        if cmd in ("recall", "remember", "memory", "tasks", "sessions", "resume") and getattr(self.engine, "memory_unavailable", ""):
            self.renderer.error(self.engine.memory_unavailable)
            return False
        if cmd in ("quit", "exit", "q"):
            word, _, label = arg.partition(" ")
            if word in ("save", "nosave"):
                self._exit_consolidate = word == "save"
                # DREAM-185: the owner's label for this session's memory ("/quit save 09.28.26 rocket animation")
                self._exit_label = memory_label(label) if word == "save" else None
            return True
        if cmd == "help":
            c.print(HELP, markup=False, emoji=False, highlight=False)
        elif cmd in ('reconnect', 'restart'):
            if arg not in ('', 'fresh'):
                self.renderer.error('Use /reconnect or /reconnect fresh. No connection was changed.')
            else:
                try:
                    await self._reconnect_provider(fresh=arg == 'fresh')
                except Exception as exc:
                    self.renderer.error(str(exc))
                    self.bus.publish(Event('error', str(exc)))
        elif cmd == "changes":
            c.print(Text(f"Files changed: {len(self.changed_files)}  |  Tool calls: {self.tool_count}",
                         style="bold #f5cf70"))
            c.print(Text("Successful tracked file tools in this session; not a Git diff. Shell, recursive folder and external edits are not counted.", style="dim"))
            for path in sorted(self.changed_files):
                c.print(Text("  " + path, style="#ff9a52"))
        elif cmd == "clear":
            automation=self._automation(False)
            if automation is not None:automation.goal.clear();automation.changed()
            c.clear()
        elif cmd == "status":
            from rich.json import JSON
            c.print(JSON.from_data(self.engine.runtime_status()))
        elif cmd == "learn":
            from .learn_cmd import command
            await command(self, arg)
        elif cmd == "red-team":
            import shlex
            from rich.json import JSON
            try:
                words = shlex.split(arg)
                if not words or len(words) > 2:
                    raise ValueError('/red-team "workspace subdirectory" [minutes] or /red-team off')
                payload = {"action": "red_team", "enabled": words[0].lower() != "off"}
                if payload["enabled"]:
                    payload.update(target=words[0], minutes=int(words[1]) if len(words) > 1 else 15)
                c.print(JSON.from_data(await self._runtime_control(payload)))
            except (ValueError, OSError) as exc:
                self.renderer.error(str(exc))
        elif cmd in {"profile", "extensions"}:
            import shlex
            from ..management import main as manage
            try:
                await asyncio.to_thread(manage, [cmd, *shlex.split(arg)])
            except (ValueError, SystemExit) as exc:
                c.print(f"Invalid {cmd} command: {exc}")
            if cmd == "profile" and arg:
                self.renderer.system("Profile saved. /new applies it to a fresh session.")
        elif cmd == "resume":
            try:
                await self._resume(arg)
            except (ValueError, OSError) as exc:
                self.renderer.error(str(exc))
        elif cmd == "compact":
            try:
                self._session_recovery('compact', arg, owner_command=True)
            except (ValueError, OSError) as exc:
                self.renderer.error(str(exc))
        elif cmd == "runs":
            from ..management import list_runs
            for row in await asyncio.to_thread(list_runs):
                c.print(Text(f"{row['id']} · {row.get('status', 'unknown')} · {row.get('goal', '')}"))
        elif cmd == "loop-resume":
            if not arg.strip():
                self.renderer.info('/loop-resume <run-id> --reconcile ACTION_ID="verified report" [--note "resume note"]')
            else:
                from ..core.run_state import RunState
                from ..core.run_resume import resume_arguments
                try:
                    run_id, note, reconciled = resume_arguments(arg)
                    journal = RunState(config.LOOP_DIR, run_id)
                    try:
                        goal = journal.state["goal"]
                    finally:
                        journal.close()
                    await self._loop(goal, resume_run_id=run_id, resume_note=note, reconciled_actions=reconciled)
                except (OSError, ValueError, KeyError) as exc:
                    self.renderer.error(str(exc))
        elif cmd in {'loop','goal'}:
            from rich.json import JSON
            try:
                c.print(JSON.from_data(self._automation().command(cmd,arg)))
            except (ValueError,OSError) as exc:self.renderer.error(str(exc))
        elif cmd == "work":
            if not arg:self.renderer.info('Usage: /work <goal> for the durable autonomous worker.')
            else:await self._loop(arg)
        elif cmd == "recall":
            if not arg:
                c.print("usage: /recall <query>")
            else:
                hits = store.search_memories(arg, limit=8)
                if not hits:
                    c.print(f"[dim]no memories for '{arg}'[/dim]")
                for h in hits:
                    c.print(f"[green]• [{h['kind']}] {h['title']}[/green] [dim]({h['slug']})[/dim]")
                    c.print(f"  {h['body']}")
        elif cmd == "remember":
            if "::" in arg:
                title, body = (p.strip() for p in arg.split("::", 1))
            else:
                title, body = arg[:60], arg
            if not body:
                c.print("usage: /remember <title> :: <body>")
            else:
                owner = self.engine.project
                mem = await asyncio.to_thread(
                    store.upsert_memory, "semantic", title, longterm.tag_body(body, "stated"),
                    source_session=self.engine.session_id, project=owner,
                    allowed_existing_owners=(owner,), persist_markdown=True,
                )
                await asyncio.to_thread(longterm.write_index)
                c.print(f"[green]remembered '{mem['title']}' ({mem['slug']})[/green]")
        elif cmd == "memory":
            kind = arg if arg in ("semantic", "procedural") else None
            mems = store.all_memories(kind=kind)
            c.print(f"[cyan]{len(mems)} memory(ies){' ['+kind+']' if kind else ''}:[/cyan]")
            for m in mems:
                c.print(f"[dim]{m['kind'][:4]}[/dim] [green]{m['title']}[/green] "
                        f"[dim]({m['slug']}, sal {m['salience']})[/dim]")
        elif cmd == "tasks":
            self._tasks(arg)
        elif cmd == "plugins":
            from .. import plugins as _plugins

            # A plugin's name and description are third-party text: rendered,
            # never parsed, so a '[/bold]' in one cannot break the listing.
            for line in _plugins.status_lines():
                c.print(Text(line, style="red" if line.startswith("! ") else ""))
        elif cmd == "sessions":
            try:
                self._session_recovery('sessions', arg, owner_command=True)
            except (ValueError, OSError) as exc:
                self.renderer.error(str(exc))
        elif cmd == "agents":
            from ..core.subagents import subagents
            for name, a in subagents().items():
                c.print(f"[green]{name}[/green]: {a.description}")
        elif cmd == "model":
            if not arg:
                arg = await self._choose_terminal_model()
                if not arg:
                    return
            if arg:
                try:
                    await self.engine.set_model(arg)
                    self.model = self.engine.model  # persist canonical selection across /new
                    c.print(f"[green]model → {self.model}[/green]")
                except Exception as e:
                    c.print(f"[red]could not switch model: {e}[/red]")
        elif cmd == "effort":
            if not arg:
                cur = _effort_label(self.engine.effort) if self.engine.effort else "default"
                c.print(f"effort: [cyan]{cur}[/cyan]   options: {', '.join(effort_mod.LEVELS)}")
            else:
                norm = effort_mod.normalize(arg)
                if norm is None:
                    c.print(f"[red]unknown effort '{arg}'[/red]  options: {', '.join(effort_mod.LEVELS)}")
                else:
                    try:
                        if self.provider_kind == 'anthropic':
                            from dataclasses import replace
                            from ..core.moe import MoeConfig
                            cfg = self.engine._moe or MoeConfig(self.provider, [])
                            native = {'med': 'medium', 'ultra': 'max'}.get(norm, norm)
                            await self.engine.configure_council(replace(cfg, orchestrator_effort=native))
                            self.moe = self.engine._moe
                            if norm == 'ultra':
                                self.engine.effort = norm  # retain its existing fan-out guidance
                        else:
                            self.engine.set_effort(norm)
                    except Exception as exc:
                        c.print(Text(f"could not change effort: {exc}", style='red'))
                    else:
                        c.print(f"[green]effort → {effort_mod.describe(norm)}[/green]")
        elif cmd == "export":
            # Selecting a long session out of the terminal does not work: the
            # moment it scrolls, prompt_toolkit repaints and the selection is
            # gone. Every turn is already in data/sessions/<id>.jsonl, so this
            # is a format change, not a capture.
            from .export import export_session

            parts_e = arg.split()
            if parts_e and parts_e[0].lower() == "library":
                # The session is the one deliverable every run produces; a loose
                # file in $HOME is found by accident. Filed, it can be searched.
                from ..tools.library_tools import library
                from . import library_cmd

                await library_cmd.file_session(
                    config.SESSIONS_DIR / f"{self.engine.session_id}.jsonl",
                    self.engine.session_id, library(), c.print,
                    tools="--no-tools" not in parts_e,
                    title=getattr(getattr(self.engine, "_tool_context", None), "project_title", "") or None)
                return False
            fmt = "json" if "--json" in parts_e else "md"
            full = "--full" in parts_e
            tools = "--no-tools" not in parts_e
            where = next((p for p in parts_e if not p.startswith("--")), None)
            src = config.SESSIONS_DIR / f"{self.engine.session_id}.jsonl"
            if not src.exists():
                c.print(f"[red]no session log at {src}[/red]")
                return False
            dest = Path(where).expanduser() if where else (
                Path.home() / f"dream-{self.engine.session_id}.{'json' if fmt == 'json' else 'md'}")
            try:
                out, n = await asyncio.to_thread(
                    export_session, src, dest, fmt=fmt, full=full, tools=tools)
                c.print(f"[green]exported {n} events → {out}[/green]")
                c.print("[dim]/export [path] [--json] [--full] [--no-tools][/dim]")
            except OSError as e:
                c.print(f"[red]export failed — {type(e).__name__}: {e}[/red]")

        elif cmd == "mcp":
            mcp = getattr(self.engine, "_mcp", None)
            servers = getattr(mcp, "servers", None) or {}
            if not servers:
                c.print(f"[dim]no external MCP servers connected — add them to "
                        f"{config.MCP_CONFIG_PATH}[/dim]")
            for name, tools in servers.items():
                c.print(f"  [cyan]{name}[/cyan]  [dim]{len(tools)} tool(s):[/dim] "
                        + ", ".join(f"{name}__{t}" for t in tools))
            for w in getattr(mcp, "warnings", None) or []:
                c.print(f"  [yellow]{w}[/yellow]")

        elif cmd == "library":
            from ..tools.library_tools import library
            from . import library_cmd

            await library_cmd.run(arg, c.print, library())

        elif cmd == "maxtokens":
            # config.MAX_OUTPUT_TOKENS is read on EVERY request (see
            # openai_compat._max_tokens), so setting it here takes effect on the
            # next turn and holds for the rest of this session — no restart, no
            # lost session. That is the whole point: hitting the ceiling mid-build
            # should not cost you the context you hit it with. A local preset's
            # max_tokens is taken before it, so the value is also recorded as the
            # session override the backend consults first (fix #86).
            if not arg:
                c.print(f"max output tokens: [cyan]{config.MAX_OUTPUT_TOKENS:,}[/cyan] "
                        "per generation   usage: /maxtokens <n> [--save]")
                if getattr(self.engine.backend, "n_ctx", None):
                    c.print(f"[dim]clamped per-request to what the "
                            f"{self.engine.backend.n_ctx:,}-token window can still "
                            f"hold[/dim]")
            elif (value := arg.removesuffix("--save").strip()).replace("_", "").replace(",", "").isdigit():
                n = int(value.replace("_", "").replace(",", ""))
                save = arg.endswith("--save")
                if n < 256:
                    c.print("[red]too small — a generation needs at least 256[/red]")
                else:
                    config.MAX_OUTPUT_TOKENS = n
                    config.MAX_OUTPUT_TOKENS_OVERRIDE = n
                    c.print(f"[green]max output tokens: {n:,} for the rest of this "
                            "session[/green]")
                    if not save:
                        c.print("[dim]keep it for the next Dream start with /maxtokens <n> --save[/dim]")
                    else:
                        import os
                        from ..core.settings import set_value
                        try:
                            set_value("output.max_tokens", str(n))
                            c.print("[green]saved as output.max_tokens for the next Dream start[/green]"
                                    + (" [dim](DREAM_MAX_TOKENS in the environment still wins at start)[/dim]"
                                       if "DREAM_MAX_TOKENS" in os.environ else ""))
                        except (ValueError, OSError) as exc:
                            c.print(f"not saved: {exc}", style="red", markup=False)
                    # The console is the window's Terminal tab. The chat pane renders
                    # bus 'system' notes, in the style of Dream's own notes (#76), so
                    # the acknowledgement appears where the command was typed.
                    self.bus.publish(Event("system", (
                        f"Dream's own note, not from you: max output tokens are now {n:,} "
                        "for every following generation this session (clamped to what "
                        "the context window and the active profile still allow).")))
            else:
                c.print("usage: /maxtokens <n> [--save]")

        elif cmd == "settings":
            await self._settings_command(arg)

        elif cmd == "toolcalls":
            if not arg:
                c.print(f"tool-call budget: [cyan]{self.engine.tool_budget.describe()}[/cyan] per prompt"
                        "   usage: /toolcalls <n|off>")
            elif arg.lower() in ("off", "none", "0", "unlimited"):
                self.engine.set_tool_budget(None)
                c.print("[green]tool-call budget: off (unlimited)[/green]")
            elif arg.isdigit() and int(arg) > 0:
                self.engine.set_tool_budget(int(arg))
                c.print(f"[green]tool-call budget: {int(arg)} per prompt[/green]")
            else:
                c.print("usage: /toolcalls <n|off>")
        elif cmd == "instructions":
            await self._instructions(arg)
        elif cmd == "optimizer":
            a = arg.lower()
            if a in ("on", "off"):
                self.prompt_optimizer = a == "on"
            elif a == "skip":
                self._toggle_skip_once()
            elif not a:
                self._toggle_optimizer()
            else:
                c.print("usage: /optimizer [on|off|skip]")
            c.print(Text("prompt optimizer " + ("off" if not self.prompt_optimizer else
                         "on, next message as typed" if self.optimizer_skip_once else "on"), style="green"))
        elif cmd == "thoughts":
            a = arg.lower().strip()
            if a in ("on", "persist", "persistent"):
                self.renderer.set_thoughts_persistent(True)
                c.print("[green]thoughts: persistent — reasoning streams to the transcript[/green]")
            elif a in ("off", "ephemeral", ""):
                self.renderer.set_thoughts_persistent(False)
                c.print("[green]thoughts: ephemeral — shown live, then gone[/green]")
            else:
                c.print("usage: /thoughts on|off")
        elif cmd == "login":
            # DREAM-246: no model turn and nothing run in this terminal. In the desktop window this asks for the
            # separate sign-in window (the same request the Council Sign in button makes); elsewhere it prints the
            # provider's fixed command to run in a terminal of the owner's own.
            if getattr(self.engine, "shared_signin", False):
                c.print("Open Accounts in Dream to connect this provider. Chat and Bots use the same sign-in.")
            else:
                from ..core import provider_login
                for text in provider_login.slash_lines(arg, getattr(self, "studio", None)):
                    c.print(text, markup=False, highlight=False)
        elif cmd == "critique":
            from . import critique_cmd
            await critique_cmd.command(self, arg)
        elif cmd == "btw":
            try:await self._btw_command(arg)
            except (ValueError,OSError) as exc:self.renderer.error(str(exc))
        elif cmd == "checkup":
            await self._checkup_command()
        elif cmd == "sandman":
            await self._sandman_command(arg)
        elif cmd == "build":
            await self._build_command(arg)
        elif cmd == "rewind":
            try:
                if not await self._rewind_conversation_command(arg):await self._rewind(arg)
            except (ValueError,OSError) as exc:self.renderer.error(str(exc))
        elif cmd == "review":
            await self._review(arg)
        elif cmd == "mind":
            c.print(self.mindmap.tree(store))
        elif cmd == "monitor":
            a = arg.lower()
            if a not in ("", "on", "off"):
                c.print(r"usage: /monitor \[on|off]")  # escaped — rich eats bare [on|off]
                return False
            self.show_monitor = (a == "on") if a else not self.show_monitor
            if self.show_monitor:
                await self._start_monitor()
            elif self.gpu is not None:
                gpu, self.gpu = self.gpu, None
                await asyncio.to_thread(gpu.stop)  # joins a thread — not on the loop
            state = "on" if self.show_monitor else "off"
            c.print(f"[cyan]monitor {state}[/cyan] "
                    f"[dim]— Ctrl+T shows or hides detailed terminal status[/dim]")
        elif cmd == "plan":
            if self.plan.has_tasks():
                c.print(self.plan.tree())
            else:
                c.print("[dim]no active plan — tasks appear here when Dream uses TodoWrite[/dim]")
        elif cmd == "verbose":
            if arg.lower() == "on":
                self._verbose = True
            elif arg.lower() == "off":
                self._verbose = False
            elif arg == "":
                self._verbose = not self._verbose  # bare = toggle
            else:
                c.print("usage: /verbose [on|off]")
                return False
            self.renderer.set_verbose(self._verbose)
            c.print(f"[cyan]verbose {'on' if self._verbose else 'off'}[/cyan] "
                    f"[dim]— tool output shown {'in full' if self._verbose else 'collapsed'}[/dim]")
        elif cmd == "errors":
            if not self.session_errors:
                c.print("[green]no errors this session ✓[/green]")
            else:
                total = len(self.session_errors)
                shown = self.session_errors[-20:]
                head = f"[bold red]{total} error(s) this session[/bold red]"
                if total > len(shown):
                    head += f" [dim](showing last {len(shown)})[/dim]"
                c.print(head)
                for i, (source, text) in enumerate(shown, 1):
                    c.print(f"[red]{i}. {source}[/red]")
                    c.print(f"[dim]{text}[/dim]")
        elif cmd in ("handoff", "fresh"):     # /fresh: the name before DREAM-175
            try:
                self._fresh_start(arg)
            except ValueError as exc:
                self._render_event(Event("system", str(exc)))
        elif cmd == "new":
            # The owner decides whether a session goes to long-term memory (ask
            # each time); "/new save" and "/new nosave" answer it up front.
            if arg in ("save", "nosave"):
                save = arg == "save"
            else:
                ans = await self._read_answer(
                    "  Save this session to long-term memory before starting a new one? "
                    "This optional model pass may take several minutes. [y/N] · ")
                save = (ans or "").strip().lower() in ("y", "yes")
            self.renderer.system("saving to memory and starting a fresh session…" if save
                                 else "starting a fresh session (not saved to memory)…")
            await self.engine.stop(consolidate=save)
            self._reset_session_accounting()
            self.engine = self._boot_engine()
            await self.engine.start()
            self._bind_automation()
            self._bind_session_agents()
            self._project_open_error = None
            self.bus.conversation.clear()
            self.bus.publish(Event("history", {"events": [], "trimmed": False}))
            await self._associate_project_on_start()
            self.provider_label = self.engine.provider_label
            self.provider_kind = self.engine.provider.key
            self._welcome()
        else:
            # DREAM-826: the slash menu shows a skill as "/its-name", so that is a way to invoke it. Only a line
            # that names no command, skill or plugin is unknown, and that is said in the chat as well as here.
            from ..core.invocations import named_invocation
            try:
                prompt = await asyncio.to_thread(named_invocation, parts[0], arg)
            except ValueError as exc:
                _command_notice(self, str(exc))
                return False
            except Exception:  # noqa: BLE001 — the skills could not be listed: the line is then simply unknown
                prompt = None
            if prompt is not None:
                await self._ask_owner(prompt, origin=prompt.origin)
                return False
            from ..core.profiles import printable

            _command_notice(self, printable(f"unknown command: /{cmd}  (try /help)"))
        return False
