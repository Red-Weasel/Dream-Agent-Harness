"""Progress guard: notice a turn that only looks and never changes anything.

2026-09-21 22:09-23:04: ~27 model calls, three diagnostic scripts, nine frame views,
twenty file reads, no edit to the project, until the owner typed [feedback].
The guard counts consecutive read-only steps (read-only tools, and run_bash commands
with no consequential effect) since the last write or edit; at every `after` of them it
returns a short steering note the engine hands to the model. `after` = 0 disables it.

Fix list #89 (2026-09-25): PLAN.md went unwritten for 2.5 hours while the model built phase 3, so the
plan strip said "phase 1 of 6 · 0/15 steps"; the system prompt asks for a current PLAN.md and nothing
reminded the model. When the workspace has a PLAN.md, every PLAN_NUDGE_AFTER tool calls that leave it
unwritten (by its mtime, or the update_plan call itself) add one line to the guard's note asking for an
update -- on its own when no read-only note is due, so a productive build gets it too.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any

from . import policy

DEFAULT_AFTER = 12
ENV = "DREAM_PROGRESS_GUARD_AFTER"
# Tool calls since PLAN.md's last write before the note mentions it. DREAM-631 (owner): it was 12 and an order;
# one step of real work is many calls, so it is 40 and asks only if something finished. The owner sees no line.
PLAN_NUDGE_AFTER = 40
PLAN_FILE = "PLAN.md"
_READ_CAPS = frozenset({policy.READONLY, policy.MEMORY})
# Permission categories describe authority, not project progress. update_plan is
# a MEMORY tool for permission purposes but writes the workspace's PLAN.md.
# Private notebooks, skills, task stores and session titles are not project edits.
_PROJECT_WRITING_MEMORY_TOOLS = frozenset({"update_plan"})
# DREAM-532: steps that are neither looking nor changing. Waiting for a helper or a timer, asking the owner and
# showing the owner a result are part of doing the work. They are READONLY for permission, which is why each
# used to count as "a read-only step": a lead waiting on its helpers was told to stop reading and edit.
_NEUTRAL_TOOLS = frozenset({
    "sleep", "agent_status", "agent_wait", "plan_gate", "session_inbox", "list_worker_peers",   # waiting
    "questions_v2", "ask_user_input", "visual_check",                             # asking the owner
    "done", "show_to_user", "present_fs_item_for_download", "suggest_research",   # showing the owner
})
# DREAM-532: commands that CHECK the project and change nothing of it. Not provably read-only (they run the
# project's own code), so each counted as a change and reset the run -- and "look, run the tests, look again"
# was never nudged. Named runners only; anything else keeps counting as a possible change.
_CHECK_VERBS = frozenset({"pytest", "tox", "nox", "ctest", "ruff", "flake8", "mypy", "pyright", "pylint",
                          "eslint", "tsc", "jest", "vitest", "shellcheck"})
# (not compileall / py_compile: they write bytecode files into the project)
_CHECK_MODULES = frozenset({"pytest", "unittest", "mypy", "ruff", "flake8", "pylint"})
_CHECK_SUBCOMMANDS = {"cargo": {"test", "check", "clippy"}, "go": {"test", "vet"},
                      "npm": {"test"}, "yarn": {"test"}, "pnpm": {"test"}, "bun": {"test"},
                      "make": {"test", "check", "lint"}, "just": {"test", "check", "lint"}}
_RUN_WRAPPERS = frozenset({"uv", "poetry", "pipenv", "hatch", "pdm", "npx"})


def _check_part(words: list[str]) -> bool:
    """One command of a pipeline or list: a named test/lint/type-check run."""
    words = [str(word) for word in words]
    while words and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", words[0]):
        words = words[1:]                                   # FOO=bar pytest
    if words and words[0] in {"time", "nice"}:
        words = words[1:]
    if len(words) >= 2 and words[0] == "timeout":
        words = words[2:]                                   # timeout 600 pytest
    if len(words) >= 2 and Path(words[0]).name in _RUN_WRAPPERS:
        words = words[1:]
        if words and words[0] == "run":
            words = words[1:]
        while len(words) >= 2 and words[0] in {"--directory", "--project", "--extra", "--group", "--with"}:
            words = words[2:]
        while words and words[0].startswith("-"):
            words = words[1:]                               # uv run --locked pytest
    if not words:
        return False
    verb, rest = Path(words[0]).name, words[1:]
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", verb):
        while rest and rest[0] in {"-B", "-u", "-q", "-s", "-E", "-I", "-X", "-W"}:
            rest = rest[2:] if rest[0] in {"-X", "-W"} else rest[1:]      # python -B -m unittest
        return len(rest) >= 2 and rest[0] == "-m" and rest[1] in _CHECK_MODULES
    if verb in _CHECK_VERBS:
        # a fixer rewrites files: `ruff --fix`, `ruff format`, `eslint --fix`
        return not any(word in {"--fix", "--write", "format", "--fix-only", "-w"} for word in rest)
    first = next((word for word in rest if not word.startswith("-")), None)
    if verb in {"npm", "yarn", "pnpm", "bun"} and first == "run":
        named = [word for word in rest if not word.startswith("-")][1:2]
        return bool(named) and re.fullmatch(r"(?:test|lint|check|typecheck)(?::[\w-]+)?", named[0]) is not None
    return first in _CHECK_SUBCOMMANDS.get(verb, ())


def checks_only(command: str) -> bool:
    """Whether `command` only checks the project: at least one named test, lint or type-check run, and beside
    it nothing but `cd` and commands that only read (a `| tail -20`, a `&& echo done`). Redirecting stderr into
    the pipe is still only reading; any other redirection writes a file and is not this."""
    command = re.sub(r"(?<![\w>&])2>&1(?![\w>&])", " ", command or "")
    if not command.strip() or ">" in re.sub(r"'[^']*'|\"[^\"]*\"", "", command) or "$(" in command or "`" in command:
        return False
    try:
        parts = policy._shell_parts(command)
    except ValueError:
        return False
    found = False
    for part in parts:
        words = [str(word) for word in part]
        if _check_part(words):
            found = True
        elif words and words[0] == "cd" and len(words) == 2:
            continue
        elif not policy.shell_read_only(shlex.join(words)):
            return False
    return found


class ProgressGuard:
    def __init__(self, after: int = DEFAULT_AFTER, workspace: Path | str | None = None) -> None:
        self.after = max(0, int(after))
        self.workspace = Path(workspace or ".").resolve()
        self.session_id: str | None = None      # DREAM-605: set by the Engine; whose plan file is watched
        self.reads = 0          # consecutive read-only steps since the last write
        self.fired = 0          # how many notes this turn
        self._next = self.after  # the read count that fires the next note
        self.plan_calls = 0     # tool calls since PLAN.md was last written (or first seen)
        self._plan_mtime: int | None = None
        self._inflight: dict[str, str] = {}    # DREAM-496: tool_id -> its effect, set at tool_use, read at result

    @classmethod
    def from_env(cls, workspace: Path | str | None = None) -> "ProgressGuard":
        raw = os.environ.get(ENV, "")
        try:
            after = int(raw) if raw.strip() else DEFAULT_AFTER
        except ValueError:
            after = DEFAULT_AFTER
        return cls(after=after, workspace=workspace)

    def effect(self, tool_name: str, tool_input: dict[str, Any] | None) -> str:
        """What one step is, for this guard: "read" (looking), "write" (a possible change: it ends the run of
        looks once it succeeds) or "neutral" (waiting, asking, showing, checking: neither) -- DREAM-532."""
        short = policy._short(tool_name)
        if short in _NEUTRAL_TOOLS:
            return "neutral"
        cap = policy.capability(tool_name)
        if cap == policy.MEMORY and short in _PROJECT_WRITING_MEMORY_TOOLS:
            return "write"
        if cap in _READ_CAPS:
            return "read"
        if cap == policy.SHELL and tool_input is not None:
            command = str(tool_input.get("command") or "")
            if policy.shell_read_only(command):
                return "read"
            if checks_only(command):
                return "neutral"
        return "write"

    def is_read_only(self, tool_name: str, tool_input: dict[str, Any] | None) -> bool:
        return self.effect(tool_name, tool_input) == "read"

    def observe(self, tool_name: str, tool_input: dict[str, Any] | None, tool_id: str | None = None) -> str | None:
        """Count one tool call; return the steering note when the run of read-only
        steps reaches `after` (and again at every further `after`), or when PLAN.md
        has gone PLAN_NUDGE_AFTER calls unwritten (#89). A read-only step is counted here; a write is credited
        only by confirm() on a successful result (DREAM-496)."""
        if not self.after:
            return None
        if tool_id is not None:
            if len(self._inflight) > 512:          # a tool_use with no matching result is rare; bound the memo
                self._inflight.clear()
            self._inflight[tool_id] = self.effect(tool_name, tool_input)
        plan = self._plan_line(tool_name)
        note = self._read_only_note(tool_name, tool_input)
        # DREAM-579: which note this is, for the line the owner sees (a plan reminder is not a stalled run).
        self.last_note = "both" if note and plan else "plan" if plan else "reads" if note else None
        if plan:
            note = f"{note}\n{plan}" if note else f"[Dream progress guard] {plan}"
        if note:
            self.fired += 1
        return note

    def said(self) -> str:
        """What the last note asked of the model, for the owner's line (DREAM-579)."""
        kind = getattr(self, "last_note", "reads")
        stalled = (f"{self.reads} read-only steps without a project write — asked the model to act or say "
                   "what blocks it")
        planned = f"PLAN.md unchanged for {PLAN_NUDGE_AFTER} tool calls — reminded the model to update it"
        # DREAM-631: the plan reminder is the model's, not the owner's; with a stalled run only that is said.
        return planned if kind == "plan" else stalled

    def confirm(self, tool_name: str, is_error: bool, tool_id: str | None = None) -> None:
        """DREAM-496 (Astra #7): credit progress only on a CONFIRMED, non-error result. observe() already counted
        a read-only step (success or failure); a write is credited here, resetting the read-only run, only when
        its result is non-error. A failed edit or failed update_plan changes nothing, so a read -> failed-edit
        loop keeps accumulating and still gets the nudge. Per-id, so parallel/interleaved calls never clobber one
        another. Called from the engine at tool_result."""
        if not self.after:
            return
        effect = self._inflight.pop(tool_id, None)
        if is_error:
            return
        if effect is None:                          # no stashed judgment (backend gave no id): fall back to name
            effect = self.effect(tool_name, None)
        if effect == "write":                       # DREAM-532: a wait, a question or a check ends nothing
            self.reads = 0
            self._next = self.after
        if policy._short(tool_name) in _PROJECT_WRITING_MEMORY_TOOLS:   # update_plan actually succeeded
            self.plan_calls = 0

    def _read_only_note(self, tool_name: str, tool_input: dict[str, Any] | None) -> str | None:
        if not self.is_read_only(tool_name, tool_input):
            # DREAM-496 (Astra #7): a write at tool_use is only an attempt -- confirm() resets the run when it
            # succeeds, so a failed edit never quiets the guard. A failed READ still counted as a read above.
            return None
        self.reads += 1
        if self.reads < self._next:
            return None
        # The first note waits `after` reads; later ones come every after//2 (2026-09-22: the reads
        # resumed right after the first note, with the diagnosis already written).
        self._next = self.reads + max(3, self.after // 2)
        return (f"[Dream progress guard] {self.reads} consecutive read-only steps and no change to a "
                "project file this turn. If the task calls for changes, make the next step an edit "
                "(str_replace_edit / write_file) or a check that produces one; if something blocks you, "
                "say what it is instead of reading more.")

    def _plan_file(self) -> Path:
        """DREAM-605: the plan this conversation writes: its own file while another live conversation holds
        PLAN.md (plan_store), else PLAN.md. Watching PLAN.md always, a conversation with its own file was
        reminded, or not, by the other conversation's writes."""
        try:
            from . import plan_store
            held = plan_store.held_path(self.workspace, self.session_id)
        except Exception:
            held = None
        return Path(held) if held is not None else self.workspace / PLAN_FILE

    def _plan_line(self, tool_name: str) -> str | None:
        """One line asking for a PLAN.md update, every PLAN_NUDGE_AFTER calls that leave it unwritten."""
        try:
            mtime = self._plan_file().stat().st_mtime_ns
        except OSError:
            self.plan_calls, self._plan_mtime = 0, None      # no plan (yet): nothing to keep current
            return None
        written = self._plan_mtime is not None and mtime != self._plan_mtime
        self._plan_mtime = mtime
        if policy._short(tool_name) == "update_plan":         # the plan is being updated now
            # DREAM-496 (Astra #7): confirm() clears the reminder only when update_plan actually succeeds; an
            # external write to PLAN.md is still caught by its mtime below.
            return None
        self.plan_calls = 1 if written else self.plan_calls + 1   # the first call after a write counts 1
        if self.plan_calls < PLAN_NUDGE_AFTER:
            return None
        self.plan_calls = 0
        # The wording keeps the steps lists: #93 twice refused a steps-less update_plan call the same night.
        return (f"PLAN.md has not changed in the last {PLAN_NUDGE_AFTER} tool calls. If a step or a phase finished "
                "since then, update it with update_plan: mark finished steps done, keep each phase's steps list, "
                "give a done phase its summary. If nothing finished, ignore this and carry on.")
