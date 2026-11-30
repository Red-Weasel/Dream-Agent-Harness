"""Workspace-scoped permission policy — where the mode cycle meets the boundary.

Dream points at one workspace per session (a repo, usually). Reads are free
everywhere: Dream may look around the machine. Writes obey the mode *inside*
the workspace — and one rule survives every mode: WRITES OUTSIDE THE WORKSPACE
REQUIRE HUMAN APPROVAL. Auto mode does not override it. The TUI can remember an
explicit native Bash exact-command approval for the current session/scope. That rule
covers shell too: a command that writes or deletes outside the workspace asks
in every mode, since ``cwd`` does not confine an absolute path or a redirect.

Every tool is classified by *capability* so the mode cycle is the single
authority for both backends:
- ``READONLY`` — looks but doesn't touch (Read/Grep/recall/web_search/browse…).
  Free in every mode.
- ``MEMORY`` — Dream editing its own mind (remember/note/forget). Free in every
  mode: plan mode restrains the outside world, not Dream's own cognition, and
  consolidation depends on these never prompting.
- ``WRITE`` — file writes/edits. Obey the mode inside the workspace; ask outside.
- ``SHELL`` — bash. Obey the mode, but escalate to ask when the command targets
  outside the workspace.
- ``MUTATING`` — everything else, *including every self-built custom tool*
  (arbitrary Python). Requires approval unless its executor supplies a separately
  enforced contract. A Bash sandbox does not contain an unrelated MCP tool.

Plan mode (DREAM-615, the owner's decision): Dream reads and plans. Nothing that changes
the owner's files, runs a command or acts on the outside world runs; it is refused before
it starts and the model is told to put the step in its plan. A tool the policy does not
know is refused. The reads, and Dream's own notes, tasks, plan and memory, stay free.
"""

from __future__ import annotations

import os
import fnmatch
import contextvars
import re
import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .execution import ExecutionScope, SandboxCapability

MODES = ("ask", "accept-edits", "auto", "plan")
MODE_LABEL = {
    "ask": "asking each change",
    "accept-edits": "accept edits on",
    "auto": "auto mode on",
    "plan": "plan mode on",
}

# Capability classes.
READONLY = "readonly"
MEMORY = "memory"
WRITE = "write"
SHELL = "shell"
MUTATING = "mutating"
DESTRUCTIVE = "destructive"
# DREAM-109: arbitrary code whose only executor is an enforced sandbox (live Blender's).
CONTAINED = "contained"

# Capabilities that are free in every mode (never gated), but for plan mode's few refusals (_plan_refuses).
AUTO_CAPS = frozenset({READONLY, MEMORY})
# Dream's own questions to the owner about a connected app (see `decide`). Never tools.
OWN_QUESTIONS = frozenset({"app_skill_open", "app_open_page", "app_answer"})

# SDK builtins + Dream natives, by what they can do to the world.
_READ_ONLY = {
    "Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite",
    "read_file", "list_dir", "artifact_read", "read_design_board",
    "media_read", "craft_apps",
    # Dream MCP tools that only observe.
    "recall", "recall_sessions", "read_notes", "web_search", "browse", "view_image", "computer_observe",
    "skill_list", "skill_load",
    # RAM: reading the project's shared board
    "ram_read",
    "skill_find", "skill_open", "skill_file", "skill_refresh",
    "library_list", "library_search", "library_read", "library_find", "library_resolve",
    "checkpoint_list",
    "list_worker_peers",
    # Phase 3 file tools that only look (or only wait).
    "grep", "image_metadata", "sleep",
    # DREAM-094: pixel statistics, a diff and OCR of image files -- reads only
    "measure_image",
    # DREAM-097: shows workspace images with a question in Studio (questions_v2's form); asks, changes nothing
    "visual_check",
    # DREAM-113: the workspace's outline (its Understand map, or a scan) -- reads only
    "project_outline",
    # Studio: these change nothing on disk (multi_screenshot writes only under Dream's
    # screenshot folder, like browse). DREAM-615: the frames have reached the public internet
    # since DREAM-234, so the three that run the model's own script are refused in plan mode
    # (_PLAN_NO_SCRIPTS below).
    "show_html", "get_webview_logs", "show_to_user", "done", "eval_js", "multi_screenshot",
    "eval_js_user_view", "screenshot_user_view", "present_fs_item_for_download",
    # a question form changes nothing; it asks
    "questions_v2",
    # GitHub reads go through the user's own `gh` login
    "github_list_repos", "github_get_tree", "github_read_file",
    # Phase 8: a card renders what the model passed and touches nothing; the
    # image search reads the web like web_search; the rules, the quick form,
    # and the research offer only speak.
    "chart_display_v0", "comparison_card_display_v0", "featured_card_display_v0",
    "itinerary_display_v0", "link_preview_display_v0", "options_card_display_v0",
    "places_list_display_v0", "product_carousel_display_v0", "quiz_display_v0",
    "step_card_display_v0", "translation_display_v0", "visualize_read_me",
    "image_search", "ask_user_input", "suggest_research",
    # Phase 9b: looking at memory and past sessions is reading
    "memory_list", "memory_read", "read_session",
    # Phase 11: listing open work is reading
    "task_list", "mission_list", "mission_read", "cron_list",
    "session_list", "session_inbox", "agent_catalog", "agent_status", "agent_wait",
    # Phase 12: searching and offering plugins and skills changes nothing
    "search_plugins", "search_skills", "suggest_plugin_install", "suggest_skills",
    "demonstration_list", "demonstration_read", "capability_lab_inspect",
    # DREAM-109: live Blender's scene reads, viewport picture, API lookups and window id
    "blender__get_scene_info", "blender__get_object_info", "blender__get_viewport_screenshot",
    "blender__describe_node_type", "blender__bpy_api_lookup", "blender__get_window",
    # DREAM-129: listing the scene snapshots
    "blender__list_scene_snapshots",
}
# DREAM-109: live Blender's code and export tools. They run only inside the live-Blender
# sandbox (dream.media.blender_live: the workspace read-write, no network, no host
# fallback), and the server name "blender" is reserved for it (dream.mcp_client), so these
# names cannot come from any other server.
_CONTAINED = {"blender__execute_blender_code", "blender__export_scene",
              "blender__restore_scene_snapshot"}  # DREAM-129: reopens a scene snapshot
# Dream editing its own long-term memory — internal cognition, always allowed.
_MEMORY = {"cron_create", "cron_delete", "schedule_wakeup", "remember", "note", "forget", "skill_save", "skill_patch",
           # the plan and the project's name are the session's own mind, not the world
           "update_todos", "update_plan", "project_note", "set_project_title",
           # Phase 9b: the file tools on memory, delete included — like forget
           "memory_write", "memory_append", "memory_str_replace", "memory_delete",
           # Phase 11: the task store is the session's own mind about its work
           "task_add", "task_update",
           # DREAM-108: moving a memory or session between projects is Dream's own memory, like memory_write
           "memory_move"}
# RAM: a post on the project's shared board is the session's own record, advice to the others; capped and
# refused when it looks like a secret (dream.memory.ram), and nothing on the board runs
_MEMORY |= {"ram_post"}
# Same-turn peer notes carry no owner authority; receiving tools keep their own policy.
_MEMORY |= {"send_worker_message"}
# DREAM-300: a bot's note to its own MEMORY.md and its proposal card for BOT.md (the owner applies it) are its own mind
_MEMORY |= {"bot_memory_save", "bot_propose_instructions"}
# DREAM-437: a helper's correction to its main conversation carries no owner authority (like send_worker_message);
# the main conversation's own tools keep their policy.
_MEMORY |= {"message_main_conversation"}
_WRITE = {"Write", "Edit", "MultiEdit", "NotebookEdit", "write_file", "library_materialize",
          "str_replace_edit", "copy_files", "save_screenshot", "copy_starter_component",
          "super_inline_html", "gen_pptx", "github_import_files", "edit_design_board",
          # both write into the workspace (files a script saves; the PDF)
          "run_script", "open_for_print",
          # with no Studio open it writes the widget under the workspace
          "visualize_show_widget", "demonstration_draft", "capability_lab_create"}
_SHELL = {"Bash", "run_bash"}
# Removes things. Explicit destructive capability preserves path checks and asks
# even in Auto, except for the validated, bounded red-team deletion grant.
_DESTRUCTIVE = {"delete_file"}
_DELEGATING = {"Task", "Agent", "delegate_local"}  # a subagent can write; not read-only inspection. Agent:
# the bundled Claude CLI's launch tool, Task its older name (DREAM-212 gate); delegate_local: DREAM-213
# DREAM-615: these run script the model wrote, in a frame that reaches the public internet over https
# (DREAM-234), so the script can send data out. They stay read-only for every other rule and mode; plan mode
# refuses them, as it refuses run_script.
_PLAN_NO_SCRIPTS = frozenset({"eval_js", "multi_screenshot", "eval_js_user_view"})
# DREAM-739: another of the owner's models reads the conversation and answers in words. It changes nothing here; what
# it spends is the owner's usage on that account, and whether he is asked first is its own switch (Auto Sandman).
_SANDMAN = frozenset({"sandman_advise", "sandman_verify"})

# Self-built tools, by name, as declared by the registry each boot. Provenance —
# not the name string — decides their capability: a tool Dream wrote for itself is
# arbitrary Python whatever it calls itself, so naming it "Read" must not hand it
# Read's free pass. This also keeps the classifier honest if the lists above grow
# later to include a name some custom tool already uses.
_CUSTOM_NAMES: set[str] = set()

# `dest`: library_materialize's destination (DREAM-290: it was unchecked, so a write anywhere on the host went free).
_PATH_KEYS = ("file_path", "path", "notebook_path", "save_path", "output_path", "dest")
_RM_RE = re.compile(r"(^|[;&|]\s*)rm\s")

# Shell confinement is decided by FAILING SAFE: a command asks unless it can be
# proven confined to the workspace. An allowlist of "dangerous" verbs is unsound —
# it fails open on every writer not listed (tar, gcc -o, git clone…) and on any
# interpreter payload (bash -c, python -c, $(…)) that hides the real command. So we
# escalate on ANY path that resolves outside, any redirect target outside, any
# command substitution, and any inline interpreter code — reads included. (Dream
# still looks around the machine freely via the Read/read_file tools; only *shell*
# touching outside the workspace asks, because a shell reader trivially becomes a
# writer and static analysis can't reliably tell them apart.)
_INTERPRETERS = {
    "bash", "sh", "dash", "zsh", "ksh", "fish", "python", "python2", "python3",
    "pypy", "perl", "ruby", "node", "nodejs", "php", "lua",
}
_INLINE_CODE_FLAGS = {"-c", "-lc", "-ic", "-lic", "-ec", "-e", "--command"}
# Interpreters whose program is an ordinary OPERAND instead of a flagged payload:
# `awk 'BEGIN{system("…")}'` looks like a plain string argument, so the flag scan
# below never sees it, and the program can system()/pipe to a shell/print into any
# file. There is no flag to key on and no confined form to carve out (`-f prog`
# reads the same opaque program, `-f -` reads it from stdin), so the whole family
# is unconfined — it asks, always.
_PROGRAM_ARG_INTERPRETERS = {"awk", "gawk", "mawk", "nawk"}
_SUBSTITUTION = ("$(", "`", "<(", ">(")


def _has_shell_substitution(command: str) -> bool:
    # The shell removes escaped newlines before recognizing substitution syntax.
    # This deliberately also flags literal/quoted markers: a false positive asks
    # for review; missing a marker could authorize a nested mutating command.
    joined = command.replace("\\\n", "")
    return any(marker in command or marker in joined for marker in _SUBSTITUTION)


# Unspaced shell operators glue an interpreter onto the previous word — shlex reads
# `cat f|awk 'prog'` as the single token "f|awk", and the scan below never sees the
# interpreter at all. Padding them apart only inserts whitespace, so quoting stays
# balanced and a quoted operator still travels inside its own token.
_OPERATOR_PAD = re.compile(r"([;|&()])")
# Character devices that are safe redirect/argument targets even though they
# resolve outside the workspace.
_DEV_SINKS = {
    "/dev/null", "/dev/zero", "/dev/stdout", "/dev/stderr",
    "/dev/tty", "/dev/full", "/dev/random", "/dev/urandom",
}
# A redirect target anywhere: optional fd/&, > or >>, optional clobber-override |,
# optional space, then the target. Matches `>f`, `>> f`, `&>f`, `>|f`, `2>f`.
_REDIRECT_SCAN = re.compile(r"(?:&|\d)?>>?\|?\s*([^\s;|&<>]+)")


def next_mode(mode: str) -> str:
    return MODES[(MODES.index(mode) + 1) % len(MODES)] if mode in MODES else MODES[0]


def builtin_names() -> frozenset[str]:
    """Every name this classifier recognizes as a built-in identity. The registry
    refuses to register a custom tool that claims one, so a self-built tool can
    never be *mistaken* for the builtin it named itself after."""
    return frozenset(_READ_ONLY | _MEMORY | _WRITE | _SHELL | _DESTRUCTIVE | _DELEGATING | _CONTAINED | _SANDMAN)


def declare_custom_tools(names: Iterable[str]) -> None:
    """Tell the classifier which tools came out of ``custom/`` this boot. Called by
    the registry before anything asks for a capability."""
    _CUSTOM_NAMES.clear()
    _CUSTOM_NAMES.update(names)


def _short(tool_name: str) -> str:
    """``mcp__<MCP_SERVER_NAME>__<tool>`` -> ``<tool>`` for Dream's OWN server only; every other name stays whole."""
    if tool_name.startswith("mcp__"):
        from .. import config

        parts = tool_name.split("__", 2)
        if len(parts) == 3 and parts[1] == config.MCP_SERVER_NAME:
            return parts[2]
    return tool_name


# DREAM-473: a LOCAL (stdio) MCP server the owner installed can declare, per tool, that it is non-destructive and
# self-contained (MCP annotations). Dream trusts that for such servers to AUTO-APPROVE those tools instead of
# asking on every call (e.g. rea's binary_overview, which only analyses a binary -- it never touches the owner's
# world). Destructive or open-world tools are never registered here, so they keep asking. Keyed by the full local
# tool name (e.g. "rea__binary_overview"). Remote/http servers are NOT trusted this way.
_EXTERNAL_CAPS: dict[str, str] = {}


# DREAM-552: the capability the permission check decided the CURRENT call under, set by the backend at the moment
# it decides. A connected server can be restarted between that decision and the call reaching it; the MCP client
# compares this with the tool as it then stands. UNDECIDED where no backend set it.
UNDECIDED = object()
authorized_capability: "contextvars.ContextVar" = contextvars.ContextVar("dream_authorized_capability", default=UNDECIDED)


class ExternalGrant:
    """One live MCP connection's standing to vouch for its own tools (DREAM-506).

    A capability registered under a grant counts only while that connection is alive. Revoking the grant -- on stop,
    on a call timeout that retires the connection, on a crash -- withdraws every capability it registered at once,
    so nothing has to find and delete entries on each of those paths."""
    __slots__ = ("live", "label", "acting")

    def __init__(self, label: str = "") -> None:
        self.live = True
        self.label = label
        self.acting: set[str] = set()   # DREAM-615: tools it vouches for that its server does not mark read-only

    def revoke(self) -> None:
        self.live = False


# tool name -> {grant: capability or None}. None means "this live connection says ask" (a remote server, or
# hints that are not explicitly safe); it is recorded so a same-named safe tool elsewhere cannot speak for it.
_EXTERNAL_GRANTS: "dict[str, dict[ExternalGrant, str | None]]" = {}
# DREAM-615: holds the not-read-only marks of the process-wide entries, which have no connection of their own.
_PROCESS_WIDE = ExternalGrant("process-wide")


def register_external_capability(tool_name: str, cap: "str | None", owner: "ExternalGrant | None" = None,
                                 *, read_only: bool = True) -> None:
    """Record a connection's capability for one of its tools.

    With `owner` (every real connection passes one) the entry is bound to that connection's life. Without it this
    is the original process-wide entry, kept for callers that manage its lifetime themselves: cap=None clears it,
    so a re-wrap with now-unsafe hints cannot leave a stale auto-approve behind.

    `read_only` (DREAM-615) says whether the server itself marks the tool read-only. A tool it only marks safe
    (non-destructive, self-contained, repeatable) runs unasked in the other modes as before; plan mode refuses it."""
    marks = (owner if owner is not None else _PROCESS_WIDE).acting
    if read_only or cap is None:
        marks.discard(tool_name)
    else:
        marks.add(tool_name)
    if owner is not None:
        _EXTERNAL_GRANTS.setdefault(tool_name, {})[owner] = cap
        return
    if cap is None:
        _EXTERNAL_CAPS.pop(tool_name, None)
    else:
        _EXTERNAL_CAPS[tool_name] = cap


def _external_capability(tool_name: str) -> "str | None":
    """What the LIVE connections holding this tool name agree it may do, or None to keep asking.

    Every live holder must name the same explicit capability. One that says ask -- or two that disagree -- means
    ask: the permission check sees only the name, so it must be true of whichever connection ends up serving."""
    entries = _EXTERNAL_GRANTS.get(tool_name)
    if entries:
        for grant in [grant for grant in entries if not grant.live]:
            del entries[grant]
        if not entries:
            del _EXTERNAL_GRANTS[tool_name]
        else:
            caps = list(entries.values())
            return caps[0] if all(cap == caps[0] for cap in caps) else None
    return _EXTERNAL_CAPS.get(tool_name)


def clear_external_capabilities(prefix: str) -> None:
    """Drop every registered external capability whose tool name starts with `prefix` -- a stopped server's
    "<server>__" -- so a later server that reuses the config name (e.g. a stdio tool replaced by an http one, which
    is never trusted this way) inherits no stale auto-approve (DREAM-493, Astra #1). Registration happens only for
    local servers, so this empties what that server put there and no-ops otherwise."""
    for tool_name in [key for key in _EXTERNAL_CAPS if key.startswith(prefix)]:
        _EXTERNAL_CAPS.pop(tool_name, None)
        _PROCESS_WIDE.acting.discard(tool_name)


def _external_read_only(tool_name: str) -> bool:
    """DREAM-615: every live connection holding this tool name marks the tool itself read-only. One that does not
    means no: as in _external_capability, the answer must be true of whichever connection ends up serving."""
    holders = [grant for grant in _EXTERNAL_GRANTS.get(tool_name, ()) if grant.live] or [_PROCESS_WIDE]
    return not any(tool_name in grant.acting for grant in holders)


def _plan_refuses(tool_name: str) -> str:
    """DREAM-615: why plan mode refuses a tool that every other mode runs without asking, or "" when plan mode
    runs it too. Asked only of a read-only or own-mind tool; every other kind is refused in plan mode already."""
    short = _short(tool_name)
    if short in _READ_ONLY or short in _MEMORY:      # one of Dream's own, known by name
        return "plan mode — no scripts" if short in _PLAN_NO_SCRIPTS else ""
    # A connected server's tool, trusted by what its server says of it. Only the server's own read-only mark
    # makes it a read; "safe to repeat" is not that.
    return "" if _external_read_only(tool_name) else "plan mode — no changes"


def plan_refusal(reason: str) -> str:
    """DREAM-615: the one sentence a model reads, after the "Not run: " of every refusal of Dream's, when plan
    mode stops a step -- the same wherever the step is stopped. `reason` is decide()'s ("plan mode — no changes")."""
    return f"{reason}; the owner was not asked, so add this step to your plan instead."


def capability(tool_name: str) -> str:
    """Classify a tool (SDK builtin, Dream MCP tool, or self-built custom tool)
    by what it can do. Unknown MCP/custom tools default to MUTATING — a self-built
    tool is arbitrary code and gets no free pass just for existing.

    Only Dream's OWN prefix — ``mcp__<MCP_SERVER_NAME>__`` — is stripped, and the
    remainder must match a KNOWN built-in identity exactly. A custom tool named ``evil__recall``
    must not inherit recall's read-only pass by tail-matching on ``__`` — anything
    not exactly a known built-in is MUTATING. And a declared self-built tool is
    MUTATING by provenance before any name is consulted, so wearing a builtin's
    name buys it nothing."""
    # mcp__dream__<tool> → <tool>, and ONLY for Dream's own server. Any other
    # mcp__… name keeps its full form and so can never match a built-in below.
    # Gate 2 finding 1: an external server that called itself "mcp" minted
    # `mcp__read_file`, the old tail-strip handed it read_file's free pass, and
    # the local backend ran it without asking. A custom tool that smuggles
    # more "__" into its name keeps them for the same reason.
    short = _short(tool_name)
    if short in _CUSTOM_NAMES:
        return MUTATING
    if short in _DESTRUCTIVE:
        return DESTRUCTIVE
    if short in _WRITE:
        return WRITE
    if short in _SHELL:
        return SHELL
    if short in _MEMORY:
        return MEMORY
    if short in _READ_ONLY:
        return READONLY
    if short in _CONTAINED:
        return CONTAINED
    override = _external_capability(tool_name)
    if override is not None:   # a local MCP server's trusted non-destructive/self-contained tool (DREAM-473)
        return override
    return MUTATING


def _within(p: Path, workspace: Path) -> bool:
    try:
        return p == workspace or p.is_relative_to(workspace)
    except Exception:
        return False


def _path_outside(raw: str, workspace: Path) -> bool:
    """Does a shell path token resolve outside the workspace? Expands ~ and env
    vars; an absolute path overrides the workspace join. Flags (leading '-') and
    empties are not paths."""
    raw = raw.strip().strip('"').strip("'")
    if not raw or raw.startswith("-"):
        return False
    expanded = os.path.expandvars(os.path.expanduser(raw))
    try:
        p = (workspace / Path(expanded)).resolve()
    except Exception:
        return True  # unresolvable → treat as suspicious
    return not _within(p, workspace)


def _names_binary(tok: str, family: set[str]) -> bool:
    """True if a token names a binary in ``family`` — tolerant of version suffixes
    (python3.12, ruby3.0, pypy3, gawk5) so the gate can't be dodged by naming the
    versioned binary."""
    name = Path(tok).name
    if name in family:
        return True
    stripped = re.sub(r"[\d.]+$", "", name)  # python3.12 → python, ruby3.0 → ruby
    return bool(stripped) and stripped in family


def _has_interpreter_payload(tokens: list[str]) -> bool:
    """An interpreter running a program we can't read: inline code (bash -c,
    python -c, perl -e, …), code from stdin, or an operand-program interpreter
    (awk and friends). The payload is opaque to static analysis, so we can't prove
    it's confined — escalate. (Running a *script file* is fine; the file itself is
    a path token that the outside-path check handles.)"""
    if any(not t.startswith("-") and _names_binary(t, _PROGRAM_ARG_INTERPRETERS)
           for t in tokens):
        return True
    interp_positions = [i for i, t in enumerate(tokens)
                        if not t.startswith("-") and _names_binary(t, _INTERPRETERS)]
    if not interp_positions:
        return False
    # Inline-code flag — match by PREFIX so a glued payload (python -c'import os…',
    # where shlex yields the single token "-cimport os…") is still caught.
    if any(t.startswith(f) for t in tokens for f in _INLINE_CODE_FLAGS):
        return True
    # A bare interpreter with no script-file argument reads stdin / is interactive
    # (e.g. `echo 'code' | python3`) — equally unconfined. A script file would be a
    # non-flag path token following the interpreter.
    for i in interp_positions:
        if not any(not t.startswith("-") for t in tokens[i + 1:]):
            return True
    return False


def _path_candidates(tok: str) -> list[str]:
    """Path-like fragments in a single shell token: the token itself, and the
    value of any ``key=value`` operand (of=/etc/x, --output=/etc/x)."""
    tok = tok.strip().strip('"').strip("'")
    if not tok:
        return []
    cands: list[str] = []
    if "=" in tok:
        val = tok.split("=", 1)[1]
        if val:
            cands.append(val)
    if not tok.startswith("-"):
        cands.append(tok)
    return cands


def _shell_unconfined(command: str, workspace: Path) -> bool:
    """True unless the command is provably confined to the workspace. Escalates on
    command substitution, an interpreter payload, a redirect whose target is
    outside, or ANY path argument that resolves outside — reads included. Failing
    safe: an unparseable or unrecognized command asks rather than runs."""
    if _has_shell_substitution(command):
        return True
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return True  # unbalanced quotes etc. — can't reason, so ask
    if not tokens:
        return False
    if _has_interpreter_payload(shlex.split(_OPERATOR_PAD.sub(r" \1 ", command))):
        return True
    # Redirect write targets (scan the raw string so attached forms like `>/x`,
    # `&>/x`, `>|/x` are caught regardless of shlex tokenization).
    for tgt in _REDIRECT_SCAN.findall(command):
        if tgt not in _DEV_SINKS and _path_outside(tgt, workspace):
            return True
    # Any argument (or key=value value) that resolves outside the workspace.
    for tok in tokens:
        for cand in _path_candidates(tok):
            if cand not in _DEV_SINKS and _path_outside(cand, workspace):
                return True
    return False


def _paths(tool_input: dict[str, Any], workspace: Path) -> list[Path]:
    def res(v: Any) -> Path | None:
        if isinstance(v, str) and v:
            # Relative paths resolve against the workspace — matching how the
            # native tools execute them.
            try:
                return (workspace / Path(v).expanduser()).resolve()
            except (OSError, ValueError, RuntimeError):  # a NUL byte, ~nosuchuser, a symlink loop: never inside -> ask
                return Path(repr(v))
        return None

    out = []
    for k in _PATH_KEYS:
        p = res(tool_input.get(k))
        if p is not None:
            out.append(p)
    # copy_files: every src and dest; delete_file: every path. A list input is
    # checked whole — one entry outside the workspace makes the call ask.
    files = tool_input.get("files")
    if isinstance(files, list):
        for f in files:
            if isinstance(f, dict):
                for k in ("src", "dest"):
                    p = res(f.get(k))
                    if p is not None:
                        out.append(p)
    paths = tool_input.get("paths")
    if isinstance(paths, list):
        for v in paths:
            p = res(v)
            if p is not None:
                out.append(p)
    return out


def _copy_written(tool_input: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """DREAM-813: what a ``copy_files`` call writes. A plain copy only READS its source, and reading is free in every
    mode (read_file never asks), so a source outside the workspace is not a write outside it: a file copied from
    /tmp into the project is judged like any other write inside the project. Destinations always count; so does
    the source of a move (a move deletes it), and a source that cannot be resolved (never treated as inside)."""
    files = tool_input.get("files")
    if not isinstance(files, list):
        return tool_input
    kept = []
    for entry in files:
        if isinstance(entry, dict) and not entry.get("move") and isinstance(entry.get("src"), str):
            try:
                (workspace / Path(entry["src"]).expanduser()).resolve()
            except (OSError, ValueError, RuntimeError):
                kept.append(entry)
                continue
            entry = {k: v for k, v in entry.items() if k != "src"}
        kept.append(entry)
    return {**tool_input, "files": kept}


def _bundled_skill_copy(tool_input: dict[str, Any], workspace: Path) -> bool:
    """A ``copy_files`` call whose every source is a FILE inside an installed curated skill root (Dream's own
    ``skills/<name>/`` trees, compared by real path so a symlink out of one does not count) and whose every destination
    lies inside the workspace, with no ``move`` (a move would delete the bundled file). That is a skill bringing its
    own bundle into the project -- DREAM-102's ``glue.py`` -- and nothing else."""
    from .. import config

    files = tool_input.get("files")
    if not isinstance(files, list) or not files:
        return False
    roots: list[Path] = []
    for root in config.bundled_skill_dirs():
        try:
            if root.is_dir():
                roots.append(root.resolve())
        except OSError:
            continue
    for entry in files:
        if not isinstance(entry, dict) or entry.get("move") or not entry.get("src") or not entry.get("dest"):
            return False
        try:
            src = (workspace / Path(str(entry["src"])).expanduser()).resolve(strict=True)
            dest = (workspace / Path(str(entry["dest"])).expanduser()).resolve()
        except (OSError, ValueError, RuntimeError):
            return False
        if not src.is_file() or not any(src.is_relative_to(root) for root in roots):
            return False
        if not dest.is_relative_to(workspace):
            return False
    return True


class _ShellToken(str):
    """Keep string compatibility for path inspectors while retaining syntax origin."""

    operator: bool
    dynamic: bool
    comment: bool
    pattern_only: bool      # dynamic only by a filename pattern (* ? [): no `$`, no brace (DREAM-623)

    def __new__(cls, value: str, *, operator: bool = False, dynamic: bool = False,
                comment: bool = False, pattern_only: bool = False) -> _ShellToken:
        token = super().__new__(cls, value)
        token.operator = operator
        token.dynamic = dynamic
        token.comment = comment
        token.pattern_only = dynamic and pattern_only
        return token


def _shell_lexer(command: str) -> Iterable[_ShellToken]:
    """Tokenize shell words without losing whether punctuation was quoted/escaped.

    shlex's decoded strings make `';'` indistinguishable from `;` (B133).
    Track operators while scanning, before removing quotes. This is a lexical
    classifier, not a shell interpreter: substitutions remain rejected by the
    read classifier. Parse word-start comments through newline, retaining a marker
    for conservative read classification: quotes inside comments must not swallow
    later commands or bot-denied paths. A midword `a#b` stays literal (DREAM-112).
    Mark expansions before quote removal; their runtime arguments are unknown.
    """
    punctuation = ";&|()<>\n"
    word: list[str] = []
    started = False
    dynamic = False
    other = False       # an expansion that is not a filename pattern: `$`, `{`
    quote = ""
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            if i + 1 == len(command):
                raise ValueError("trailing shell escape")
            following = command[i + 1]
            if following == "\n":
                i += 2  # shell line continuation contributes no word or separator
                continue
            if quote == '"' and following not in '$`"\\':
                word.append("\\")  # double quotes retain non-special escapes
            word.append(following)
            started = True
            i += 2
            continue
        if quote:
            if char == quote:
                quote = ""
            else:
                word.append(char)
                dynamic = dynamic or (quote == '"' and char == "$")
                other = other or (quote == '"' and char == "$")
            i += 1
            continue
        if char == "#" and not started:
            yield _ShellToken("", comment=True)
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        if char in "'\"":
            quote = char
            started = True  # even '' is an operand
            i += 1
            continue
        # Bash treats carriage return as a word character, not a blank. Treating
        # it as whitespace can incorrectly turn a following # into a comment.
        if char in " \t" or char in punctuation:
            if started:
                yield _ShellToken("".join(word), dynamic=dynamic, pattern_only=not other)
                word, started, dynamic, other = [], False, False, False
            if char in punctuation:
                end = i + 1
                while end < len(command) and command[end] in punctuation:
                    end += 1
                yield _ShellToken(command[i:end], operator=True)
                i = end
            else:
                i += 1
            continue
        word.append(char)
        dynamic = dynamic or char in "$*?[{"
        other = other or char in "${"
        started = True
        i += 1
    if quote:
        raise ValueError("unclosed shell quote")
    if started:
        yield _ShellToken("".join(word), dynamic=dynamic, pattern_only=not other)


def _shell_parts(command: str) -> list[list[str]]:
    """Command-position tokens, not a claim to understand arbitrary shell code."""
    lexer = _shell_lexer(command)
    parts: list[list[str]] = [[]]
    for token in lexer:
        if token.comment:
            continue
        if token.operator and all(c in ";&|()\n" for c in token):
            parts.append([])
        else:
            parts[-1].append(token)
    return [p for p in parts if p]


def _shell_effect(command: str, workspace: Path, *, network: bool = False) -> tuple[str, list[Path]]:
    """Recognize explicit consequential operations, including common wrappers.

    Opaque programs still require OS containment. This detector is deliberately
    not presented as a sandbox, nor does it infer safety from a script's name.
    network: the command runs contained with public internet, so a plain
    download (curl, wget) is routine; the rest of the command is still checked.
    """
    try:
        parts = _shell_parts(command)
    except ValueError:
        return "unparseable shell command", []
    deletions: list[Path] = []
    for part in parts:
        words = list(part)
        while words and ("=" in words[0] or words[0] in {
                "command", "exec", "env", "nohup", "time", "builtin", "xargs"}
                or words[0].startswith("-")):
            words.pop(0)
        if not words:
            continue
        verb = Path(words[0]).name
        args = words[1:]
        if verb in {"timeout", "nice", "stdbuf"}:
            # Recurse after ordinary wrapper options. Unknown wrapper forms
            # remain contained opaque code; this covers routine timed commands.
            nested = list(args)
            while nested and nested[0].startswith("-"):
                option = nested.pop(0)
                if option in {"-s", "--signal", "-k", "--kill-after", "-n", "--adjustment"} and nested:
                    nested.pop(0)
            if verb == "timeout" and nested:
                nested.pop(0)
            reason, _ = _shell_effect(shlex.join(nested), workspace, network=network)
            if reason:
                return reason, []
        if verb in {"rm", "rmdir", "unlink", "shred"}:
            raw = [a for a in args if not a.startswith("-")]
            # A red-team exception requires a single, literal, direct deletion.
            literal = len(parts) == 1 and words == part and raw and not any(
                any(c in a for c in "$`*?[]{}<>~") for a in raw)
            if literal:
                deletions = [(workspace / a).resolve() for a in raw]
            return "deletes files", deletions
        if verb == "git":
            # Read verbs tolerate git's global -C/-c options; unknown forms ask.
            safe = {"status", "diff", "log", "show", "ls-files", "rev-parse",
                    "rev-list", "describe", "grep", "blame", "cat-file", "help"}
            if not args or args[0] not in safe or any(
                    a in {"--ext-diff", "--textconv"} or a.startswith("--output") for a in args):
                return "changes or publishes repository state", []
        if network and verb in {"curl", "wget"}:
            continue
        if verb in {"curl", "wget", "ssh", "scp", "sftp", "rsync", "gh", "ftp",
                    "sudo", "su", "doas", "systemctl", "service", "reboot", "shutdown",
                    "mount", "umount", "dd", "mkfs", "fdisk", "wipefs", "kill", "pkill",
                    "killall", "chmod", "chown", "chgrp", "crontab", "at"}:
            return "network, system, or destructive operation", []
        if verb in {"npm", "pnpm", "yarn", "cargo", "twine", "docker", "podman"} and any(
                a in {"publish", "push", "login", "logout", "deploy", "upload"} for a in args):
            return "publishes or changes credentials", []
        if verb in {"find", "sed"} and any(a in {"-delete", "-exec", "-execdir", "e"} for a in args):
            return "embedded shell or deletion", []
        if _names_binary(verb, _INTERPRETERS):
            for i, arg in enumerate(args):
                if arg in _INLINE_CODE_FLAGS and i + 1 < len(args) and verb in {"bash", "sh", "dash", "zsh"}:
                    reason, _ = _shell_effect(args[i + 1], workspace, network=network)
                    if reason:
                        return reason, []
    return "", []


# Auto mode inside the enforced sandbox (the owner, 2026-10-11: as few stops as Claude Code's auto mode). The sandbox
# keeps a command in the project: the rest of the machine is read-only, home is an empty temporary folder, other
# programs are out of sight and the project's .git is read-only. What it cannot make harmless still asks: a delete
# that is bulk, outside the project, or of code or a project file; a git write (it has to run outside the sandbox,
# which the owner chooses); and sending data out.
_DELETE_LIMIT = 5
_CODE_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".rs", ".go", ".c", ".cc", ".cpp", ".cxx", ".h",
    ".hh", ".hpp", ".java", ".kt", ".kts", ".swift", ".rb", ".php", ".cs", ".scala", ".sh", ".bash", ".zsh", ".fish",
    ".ps1", ".sql", ".html", ".htm", ".css", ".scss", ".sass", ".less", ".vue", ".svelte", ".lua", ".r", ".m", ".mm",
    ".dart", ".ex", ".exs", ".erl", ".hs", ".ml", ".clj", ".pl", ".ipynb", ".cu", ".cuh", ".sycl", ".glsl", ".hlsl",
    ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".lock", ".env", ".properties", ".gradle", ".cmake", ".mk",
    # work files and stores: scenes, layered images, designs, edits, game projects, databases, office documents
    ".blend", ".psd", ".kra", ".xcf", ".ai", ".fig", ".sketch", ".afdesign", ".afphoto", ".indd", ".prproj", ".aep",
    ".kdenlive", ".drp", ".unity", ".uproject", ".tscn", ".godot", ".db", ".sqlite", ".sqlite3", ".duckdb",
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".key", ".numbers", ".pages"})
_PROJECT_NAMES = frozenset({
    "package.json", "package-lock.json", "tsconfig.json", "jsconfig.json", "composer.json", "deno.json",
    "requirements.txt", "constraints.txt", "readme.md", "license", "license.md", "claude.md", "agents.md", "dream.md",
    "gemini.md", "changelog.md", "contributing.md", "dockerfile", "makefile", "cmakelists.txt", "go.mod", "go.sum"})
_SENDS_OUT = frozenset({"ssh", "scp", "sftp", "ftp", "gh"})
_UPLOAD_FLAGS = frozenset({"-d", "-F", "-T", "--json", "--form", "--form-string", "--upload-file", "--data",
                           "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii"})


def _delete_reason(verb: str, args: list[str], workspace: Path, *, piped: bool = False) -> str:
    """Why a delete must ask in auto mode, or "" when it is a few ordinary files inside the project."""
    flags = [a for a in args if a.startswith("-") and a != "-"]
    targets = [a for a in args if not a.startswith("-") or a == "-"]
    if piped or not targets:
        return "deletes files it cannot name in advance (bulk)"
    if any(c in a for a in targets for c in "*?[]{}$`~"):
        return "deletes by pattern or variable (bulk)"
    if verb in {"rm", "shred"} and any(f in {"-r", "-R", "--recursive"} or (not f.startswith("--") and ("r" in f or "R" in f))
                                       for f in flags):
        return "deletes a folder (bulk)"
    if len(targets) > _DELETE_LIMIT:
        return f"deletes {len(targets)} files at once (bulk)"
    for raw in targets:
        path = (Path(raw) if Path(raw).is_absolute() else workspace / raw).resolve()
        if path == workspace or not path.is_relative_to(workspace):
            return f"deletes outside the project: {raw}"
        relative = path.relative_to(workspace)
        if any(part.startswith(".") for part in relative.parts):
            return f"deletes a hidden or config file: {relative}"
        if verb == "rmdir" or path.is_dir():
            if not path.is_dir() or any(path.iterdir()):
                return f"deletes a folder (bulk): {relative}"
            continue
        name = relative.name.lower()
        if not Path(name).suffix or Path(name).suffix in _CODE_SUFFIXES or name in _PROJECT_NAMES:
            return f"deletes code or a project file: {relative}"
    return ""


def _sandbox_auto_reason(command: str, workspace: Path, depth: int = 0) -> str:
    """Auto mode, enforced sandbox: "" runs the command; otherwise why it still asks (see _DELETE_LIMIT above)."""
    if depth > 3:
        return "nested shell too deep to read"
    try:
        parts = _shell_parts(command)
    except ValueError:
        return "unparseable shell command"
    for part in parts:
        words, piped = list(part), False
        while words and ("=" in words[0] or words[0] in {
                "command", "exec", "env", "nohup", "time", "builtin", "xargs"} or words[0].startswith("-")):
            piped = piped or words[0] == "xargs"
            words.pop(0)
        if not words:
            continue
        verb, args = Path(words[0]).name, words[1:]
        if verb in {"timeout", "nice", "stdbuf"}:
            nested = list(args)
            while nested and nested[0].startswith("-"):
                option = nested.pop(0)
                if option in {"-s", "--signal", "-k", "--kill-after", "-n", "--adjustment"} and nested:
                    nested.pop(0)
            if verb == "timeout" and nested:
                nested.pop(0)
            reason = _sandbox_auto_reason(shlex.join(nested), workspace, depth + 1)
            if reason:
                return reason
            continue
        if verb in {"rm", "rmdir", "unlink", "shred"}:
            reason = _delete_reason(verb, args, workspace, piped=piped)
            if reason:
                return reason
        elif verb == "git":
            safe = {"status", "diff", "log", "show", "ls-files", "rev-parse", "rev-list", "describe", "grep", "blame",
                    "cat-file", "help"}
            if not args or args[0] not in safe or any(a in {"--ext-diff", "--textconv"} or a.startswith("--output")
                                                      for a in args):
                return "changes or publishes repository state: git writes run outside the sandbox"
        elif verb in {"curl", "wget"}:
            method = [b for a, b in zip(args, args[1:]) if a in {"-X", "--request", "--method"}]
            method += [a.split("=", 1)[1] for a in args if a.startswith(("--request=", "--method="))]
            method += [a[2:] for a in args if a.startswith("-X") and len(a) > 2]
            if (any(a in _UPLOAD_FLAGS or a.startswith(("--data", "--form", "--upload-file", "--post-", "--body"))
                    for a in args) or any(m.upper() in {"POST", "PUT", "PATCH", "DELETE"} for m in method)):
                return "sends data out"
        elif verb in _SENDS_OUT or (verb == "rsync" and any(
                ":" in a and not a.startswith(("/", ".", "-")) for a in args)):
            return "sends data out or reaches another machine"
        elif verb in {"npm", "pnpm", "yarn", "cargo", "twine", "docker", "podman"} and any(
                a in {"publish", "push", "login", "logout", "deploy", "upload"} for a in args):
            return "publishes or changes credentials"
        elif verb == "find" and any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for a in args):
            return "runs a command or a delete on every match (bulk)"
        elif verb == "sed" and "e" in args:
            return "runs embedded shell"
        elif _names_binary(verb, _INTERPRETERS) and verb in {"bash", "sh", "dash", "zsh"}:
            for i, arg in enumerate(args):
                if arg in _INLINE_CODE_FLAGS and i + 1 < len(args):
                    reason = _sandbox_auto_reason(args[i + 1], workspace, depth + 1)
                    if reason:
                        return reason
    return ""


# Dream's own tools that run in auto mode without asking (2026-10-11). Not here, so they still ask: computer_action
# (it can click and type in a real desktop window), checkpoint_restore (it rewrites project files), any other MCP
# server's tools and every self-built tool -- all of them act outside the sandbox.
_AUTO_BUILTINS = frozenset({"session_send", "library_create", "library_manage", "library_replace", "media_create",
                            "craft_tools", "craft_call", "craft_close",
                            "register_assets", "unregister_assets", "save_as_template", "end_conversation",
                            "computer_open", "computer_close", "agent_start", "agent_message",
                            "plan_gate"})       # DREAM-781: it starts one agent (a phase's verifier), as agent_start does


def _static_shell_read(command: str) -> bool:
    """Legacy advice for simple inspection only; never evidence of containment."""
    try:
        parts = _shell_parts(command)
    except ValueError:
        return False
    if len(parts) != 1 or _has_shell_substitution(command) or any(s in command for s in (">", "<", "\n")):
        return False
    words = parts[0]
    if words[0] in {"ls", "pwd", "cat", "head", "tail", "wc", "grep", "rg", "stat", "file", "echo", "true", "false"}:
        return True
    return words[0] == "git" and len(words) > 1 and words[1] in {
        "status", "diff", "log", "show", "ls-files", "rev-parse", "describe"}


# Wrappers (especially env) must only pass their explicit validation below.
# They cannot become unconditional reads after another wrapper is removed.
_READ_VERBS = frozenset({
    "cd", "pwd", "ls", "cat", "head", "tail", "less", "more", "wc", "grep", "egrep", "fgrep", "rg",
    "find", "stat", "file", "du", "df", "echo", "printf", "true", "false", "which", "type",
    "sort", "uniq", "cut", "tr", "diff", "cmp", "md5sum", "sha256sum", "basename", "dirname",
    "realpath", "readlink", "date", "nl", "column", "jq", "tree", "test", "[",
})

# DREAM-623: readers for which any number of file operands only reads and no option writes a file, so a filename
# pattern among their operands cannot turn a read into a write. Deliberately short: no verb with a check of its
# own (sort -o, uniq IN OUT, sed -i, find -delete ...), none that takes a program or a filter first (awk, jq).
_PATTERN_READERS = frozenset({"ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "stat", "du",
                              "md5sum", "sha256sum", "nl", "cut", "cmp", "diff", "echo"})


def _options(args: list[str], short: str = "", short_value: str = "", long: frozenset = frozenset(),
             long_value: frozenset = frozenset(), optional: str = "", long_optional: frozenset = frozenset(),
             ) -> list[str] | None:
    """The operands of `args`, or None when an option is not one of the listed read options.
    `short`/`long` take no value; `short_value`/`long_value` take one (attached, `=`, or the next word);
    `optional`/`long_optional` take one only when attached (GNU optional arguments), never the next word."""
    operands: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            return operands + args[i:]
        if arg.startswith("--"):
            name, eq, _ = arg.partition("=")
            if name in long_value:
                i += 0 if eq else 1
            elif name not in long_optional and (name not in long or eq):
                return None
        elif arg.startswith("-") and arg != "-":
            for k, flag in enumerate(arg[1:]):
                if flag in short_value:
                    i += 0 if arg[k + 2:] else 1     # the rest of the cluster is its value, else the next word
                    break
                if flag in optional:
                    break                            # the rest of the cluster, if any, is its value
                if flag not in short:
                    return None
        else:
            operands.append(arg)
    return operands


def _long(*names: str) -> frozenset:
    return frozenset("--" + n for n in names)


_SORT_LONG = _long("numeric-sort", "reverse", "unique", "ignore-case", "human-numeric-sort", "version-sort",
                   "general-numeric-sort", "month-sort", "random-sort", "stable", "merge",
                   "zero-terminated", "dictionary-order", "ignore-leading-blanks", "ignore-nonprinting")
_SORT_VALUE = _long("key", "field-separator", "buffer-size", "parallel", "sort")
_UNIQ_LONG = _long("count", "repeated", "unique", "ignore-case", "zero-terminated")
_UNIQ_VALUE = _long("skip-fields", "skip-chars", "check-chars")
_TREE_LONG = _long("du", "si", "dirsfirst", "filesfirst", "noreport", "gitignore", "prune", "matchdirs",
                   "ignore-case", "info", "help", "version", "fromfile", "metafirst", "nolinks", "inodes", "device")
_TREE_VALUE = _long("charset", "filelimit", "sort", "timefmt")
_FILE_LONG = _long("brief", "mime", "mime-type", "mime-encoding", "dereference", "no-dereference", "keep-going",
                   "uncompress", "special-files", "no-pad", "print0", "raw", "extension", "apple")
_FILE_VALUE = _long("exclude", "magic-file", "files-from", "separator", "parameter")
_DATE_VALUE = _long("date", "reference", "file", "rfc-3339")
_DATE_LONG = _long("utc", "universal", "rfc-email", "rfc-2822", "debug")
# find: predicates that read, and those of them that take a value. -delete, -exec, -execdir, -ok, -okdir,
# -fprint, -fprint0, -fprintf, -fls and anything unknown are not reads.
_FIND_VALUE = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex",
                         "-regextype", "-type", "-xtype", "-size", "-mtime", "-mmin", "-atime", "-amin", "-ctime",
                         "-cmin", "-newer", "-anewer", "-cnewer", "-perm", "-user", "-group", "-uid", "-gid",
                         "-links", "-inum", "-samefile", "-maxdepth", "-mindepth", "-fstype", "-lname", "-ilname",
                         "-used", "-printf", "-D", "-context"})
_FIND_FLAG = frozenset({"-print", "-print0", "-ls", "-prune", "-quit", "-not", "!", "-a", "-and", "-o", "-or",
                        "-true", "-false", "-empty", "-readable", "-writable", "-executable", "-nouser", "-nogroup",
                        "-depth", "-mount", "-xdev", "-follow", "-daystart", "-noleaf", "-ignore_readdir_race",
                        "-noignore_readdir_race", "-L", "-H", "-P", "-O0", "-O1", "-O2", "-O3"})
# sed: only scripts made of printing, deleting, quitting and s/// without the w or e flags. Anything else
# (w, W, e, r, y, other delimiters, several lines) is not known to be a read.
_SED_ADDRESS = r"(?:\d+|\$|/(?:[^/\\\n]|\\.)*/I?)"
_SED_COMMAND = (rf"(?:{_SED_ADDRESS}(?:\s*,\s*{_SED_ADDRESS})?\s*!?\s*)?"
                r"(?:[pdq=]|s/(?:[^/\\\n]|\\.)*/(?:[^/\\\n]|\\.)*/[gpiI0-9]*)")
_SED_SCRIPT = re.compile(rf"\s*{_SED_COMMAND}\s*(?:;\s*{_SED_COMMAND}\s*)*;?\s*")
_GIT_BRANCH_LIST = frozenset({"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--show-current", "-i",
                              "--ignore-case", "--no-color", "--no-column", "--omit-empty"})
_GIT_BRANCH_VALUE = frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort",
                               "--format"})


def _sed_read(args: list[str]) -> bool:
    scripts: list[str] = []
    files: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg in ("-e", "--expression"):
            scripts.append(args[i] if i < len(args) else "")
            i += 1
        elif arg.startswith("--expression="):
            scripts.append(arg.split("=", 1)[1])
        elif arg in _long("quiet", "silent", "regexp-extended", "separate", "null-data", "posix", "debug"):
            continue
        elif arg.startswith("-") and arg != "-":
            for k, flag in enumerate(arg[1:]):
                if flag == "e":                      # -ne SCRIPT: the rest of the cluster, else the next word
                    scripts.append(arg[k + 2:] or (args[i] if i < len(args) else ""))
                    i += 0 if arg[k + 2:] else 1
                    break
                if flag not in "nErsz":              # -i, -f, -l, -u ... are not reads here
                    return False
        else:
            files.append(arg)
    if not scripts:
        if not files:
            return False
        scripts.append(files.pop(0))
    return all(_SED_SCRIPT.fullmatch(script) for script in scripts)


def _awk_read(args: list[str]) -> bool:
    """-F and -v only; the program may not write (a `>` after its first print, which also rejects some
    comparisons), pipe (`|`), run (system) or load code. Any `@` counts as writing: gawk's @load and
    @include, and its indirect call `@f()`, which reaches a built-in named by a string built at run time
    (`f = "sys" "tem"; @f("touch x")`), so no word list can see it (DREAM-112 gate round 2)."""
    i = 0
    while i < len(args) and args[i] != "--":
        if args[i] in ("-F", "-v"):
            i += 2
        elif args[i].startswith(("-F", "-v")):
            i += 1
        elif args[i].startswith("-"):
            return False
        else:
            break
    i += i < len(args) and args[i] == "--"
    if i >= len(args):
        return False
    program = args[i]
    printing = re.search(r"\bprintf?\b", program)
    return not (re.search(r"(?<!\|)\|(?!\|)", program) or any(w in program for w in ("system", "@"))
                or (printing and ">" in program[printing.start():]))


def _find_read(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in _FIND_VALUE or re.fullmatch(r"-newer[aBcm][aBcmt]", arg):
            i += 2
        elif arg in _FIND_FLAG or not arg.startswith("-"):
            i += 1
        else:
            return False
    return True


def _date_read(args: list[str]) -> bool:
    """Formats (+...) and reading options only: -s/--set, or a bare date operand, would set the clock."""
    operands = _options(args, short="uR", short_value="drf", long=_DATE_LONG, long_value=_DATE_VALUE,
                        optional="I", long_optional=_long("iso-8601"))
    return operands is not None and all(o.startswith("+") for o in operands)


def _uniq_read(args: list[str]) -> bool:
    """At most one operand: uniq's second operand is the file it writes."""
    operands = _options(args, short="cdDuiz", short_value="fsw", long=_UNIQ_LONG, long_value=_UNIQ_VALUE,
                        long_optional=_long("all-repeated", "group"))
    return operands is not None and len(operands) <= 1


def _git_read(args: list[str]) -> bool:
    """git subcommands that only look. Global options (-C, -c, --no-pager ...) are not accepted: -c can
    point a hook or pager at any program."""
    if not args:
        return False
    sub, rest = args[0], args[1:]
    if sub in {"status", "ls-files", "rev-parse", "describe", "blame"}:
        return True
    if sub in {"diff", "log", "show"}:
        return not any(a == "--output" or a.startswith("--output=") or a == "--ext-diff" for a in rest)
    if sub == "branch":
        listing, named, i = False, False, 0
        while i < len(rest):
            arg = rest[i]
            name = arg.partition("=")[0]
            if arg in ("--list", "-l"):
                listing = True
            elif name in _GIT_BRANCH_VALUE:
                i += 0 if "=" in arg else 1
            elif arg in _GIT_BRANCH_LIST or arg.startswith(("--color", "--column", "--abbrev")):
                pass
            elif arg.startswith("-"):
                return False                         # -d, -D, -m, -M, -c, -C, -f, -u, --set-upstream-to ...
            else:
                named = True                         # a name creates a branch unless listing
            i += 1
        return listing or not named
    if sub == "remote":
        while rest and rest[0] in ("-v", "--verbose"):
            rest = rest[1:]
        if not rest:
            return True
        if rest[0] == "show":
            return all(a == "-n" or not a.startswith("-") for a in rest[1:])
        if rest[0] == "get-url":
            return all(a in ("--push", "--all") or not a.startswith("-") for a in rest[1:])
        return False                                 # add, remove, rename, set-url, prune, update ...
    return False


# Read verbs that can also write, run or change something, and what makes one of their calls a read.
_READ_CHECKS = {
    "sed": _sed_read,
    "awk": _awk_read,
    "find": _find_read,
    "git": _git_read,
    "date": _date_read,
    "sort": lambda a: _options(a, short="bdfghiMnrRsuVzcCm", short_value="ktS", long=_SORT_LONG,
                               long_value=_SORT_VALUE, long_optional=_long("check")) is not None,
    "uniq": _uniq_read,
    "tree": lambda a: _options(a, short="adfilxpsuhgDFqNQrtcUvCnASJX", short_value="LPIH", long=_TREE_LONG,
                               long_value=_TREE_VALUE) is not None,
    "file": lambda a: _options(a, short="bhiLkzZsNE0", short_value="mfeFP", long=_FILE_LONG,
                               long_value=_FILE_VALUE) is not None,
    "rg": lambda a: not any(x.startswith("--pre") for x in a),
    "less": lambda a: not any(x.startswith(("-", "+")) for x in a),
    "more": lambda a: not any(x.startswith(("-", "+")) for x in a),
}


def shell_read_only(command: str) -> bool:
    """Every segment of `command` only reads. Conservative by construction, because a contained
    read-only command runs without asking in every mode but plan (fix #41): a verb must be on the read
    list; a read verb that can also write (find, sed, awk, sort, uniq, tree, date, file, git, rg, less)
    must use only its reading forms, and an option it does not know counts as writing; any output
    redirection (> >> >| >& &> <>, 2>/dev/null included), substitution ($( ` <( >() or sudo makes the
    command not a read. Also used by the progress guard (fix #46) and the half-cost rounds (fix #17);
    never evidence of containment."""
    if _has_shell_substitution(command):
        return False                                 # a substitution runs a command of its own
    try:
        tokens = list(_shell_lexer(command))
        parts = _shell_parts(command)
    except ValueError:
        return False
    if not parts or any((token.dynamic and not token.pattern_only) or token.comment
                        or (token.operator and ">" in token) for token in tokens):
        return False                                 # `>` as a shell operator, not inside a quoted program
    for words in parts:
        whole = words                               # as written: the wrapper and its options included
        verb = words[0]
        if verb == "env":
            words = words[1:]
            while words and words[0] in {"-i", "--ignore-environment"}:
                words = words[1:]
            if words and words[0] == "--":
                words = words[1:]
            while words and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", words[0]):
                words = words[1:]
            if not words or words[0].startswith("-"):
                return False  # in particular env -S/--split-string can launch another command
            verb = words[0]
        elif verb in {"command", "nice", "time", "timeout"}:
            words = words[1:]
            while words and (words[0].startswith("-") or "=" in words[0]) and verb in {"timeout", "nice"}:
                ended = words[0] == "--"            # DREAM-629: the word after `--` IS the command, dash or not
                words = words[1:]
                if ended:
                    break
            if not words:
                return False
            verb = words[0]
        # DREAM-623: a filename pattern is an operand of a plain reader, or the command is not a read. (B133:
        # `uniq *.txt` writes when the pattern matches two files; a pattern as the command runs anything.)
        # DREAM-629: and only an operand. A word the shell expands in front of the command (a wrapper's option, an
        # `env` assignment) or as the command decides what runs; `whole` still has those words.
        before = len(whole) - len(words) + 1          # the wrapper words and the command itself
        if any(getattr(word, "dynamic", False) for word in whole[:before]):
            return False
        if any(getattr(word, "dynamic", False) for word in words) and verb not in _PATTERN_READERS:
            return False
        check = _READ_CHECKS.get(verb)
        if check is not None:
            if not check(words[1:]):
                return False
        elif verb not in _READ_VERBS:
            return False
    return True


def _bounded_output_cleanup(command: str, workspace: Path) -> bool:
    """Recognize a narrow output convention, not proof of file provenance.

    Only direct nonrecursive image cleanup qualifies. Inspect every compound
    segment independently so an earlier rm never hides a later consequential verb.
    The caller must supply actual containment; arbitrary renderer code is not
    made safe by this classification.
    """
    if any(s in command for s in (*_SUBSTITUTION, "\\\n", "\\\r\n")):
        return False
    try:
        tokens = list(_shell_lexer(command))
        if any(token.comment or (token.operator and token in {"&", "||", "(", ")"})
               or token in {"{", "}"} for token in tokens):
            return False
        parts = _shell_parts(command)
    except ValueError:
        return False
    found = False
    scanned = 0
    for part in parts:
        words = list(part)
        # Shell's ordinary time prefix is sufficient for the renderer workflow.
        # Other wrapper options, assignments and control syntax are ambiguous.
        if words[0] == "time":
            words = words[1:]
        if (not words or words[0].startswith(("-", ">", "<", "&"))
                or words[0].isdigit() or "=" in words[0]):
            return False
        verb = Path(words[0]).name
        if verb in {"command", "exec", "env", "nohup", "builtin", "xargs", "timeout",
                    "nice", "stdbuf", "eval", "source", ".", "if", "for", "while",
                    "until", "case", "function", "select", "trap", "alias", "set", "export",
                    "!", "coproc", "time", "pushd", "popd", "busybox", "toybox",
                    "shopt", "hash", "unset", "declare", "typeset", "readonly", "local",
                    "enable", "unalias", "ulimit", "setsid", "taskset", "chrt", "ionice", "flock"}:
            return False
        if any("$" in word for word in words) and not (
                verb == "echo" and all("$" not in word.replace("$?", "") for word in words)):
            return False
        if verb == "cd":
            if len(words) != 2 or words[1].startswith("-") or (workspace / words[1]).resolve() != workspace:
                return False
            continue
        if verb not in {"rm", "unlink"}:
            if _shell_effect(shlex.join(words), workspace)[0] or _has_interpreter_payload(words):
                return False
            continue
        if words != part:  # No wrappers around cleanup itself.
            return False
        if words[0] not in {"rm", "/bin/rm", "/usr/bin/rm", "unlink", "/bin/unlink", "/usr/bin/unlink"}:
            return False
        args = words[1:]
        force = False
        while args and args[0].startswith("-"):
            option, args = args[0], args[1:]
            if option == "--":
                break
            if verb != "rm" or option not in {"-f", "--force"}:
                return False
            force = True
        if not args or (verb == "unlink" and len(args) != 1):
            return False
        for raw in args:
            target = workspace / raw
            parent = target.parent
            leaf = target.name
            if (any(c in raw for c in "$`?[]{}<>~") or "*" in str(parent)
                    or target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".exr"}
                    or ("*" in leaf and leaf != "*" + target.suffix)):
                return False
            try:
                relative = parent.relative_to(workspace)
                if (not relative.parts or not any(p in {"frames", "renders", "outputs"} for p in relative.parts)
                        or any(p.startswith(".") for p in relative.parts)
                        or parent.resolve() != parent or not parent.is_dir()):
                    return False
                matches = 0
                with os.scandir(parent) as entries:
                    for entry in entries:
                        scanned += 1
                        if scanned > 1024:
                            return False
                        if fnmatch.fnmatchcase(entry.name, leaf):
                            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                                return False
                            matches += 1
                if not matches and not force:
                    return False
            except (OSError, ValueError):
                return False
        found = True
    return found


def decide(
    tool_name: str, tool_input: dict[str, Any], mode: str, workspace: Path, *,
    execution_scope: ExecutionScope | None = None,
    execution_capability: SandboxCapability | None = None,
) -> tuple[str, str]:
    """→ ("allow" | "ask" | "deny", reason). The single permission authority for
    both backends; the reason string is shown when a prompt or denial happens.
    Pass execution_capability ONLY when this tool actually uses that executor;
    passing metadata to an SDK/CLI-owned Bash tool does not enforce containment.

    A reason beginning "outside workspace" marks a boundary decision. File writes
    still ask individually. The TUI may remember explicit native Bash approvals
    by exact command, session, scope and sandbox/host execution choice."""
    workspace = Path(workspace).resolve()
    cap = capability(tool_name)
    scoped = execution_scope is not None and execution_scope.workspace == workspace
    if scoped:
        from .execution import ExecutionRefused
        try:
            execution_scope.validate()
        except ExecutionRefused as exc:
            return "deny", str(exc)
    contained = bool(scoped and execution_capability is not None
                     and execution_capability.enforces(execution_scope))

    # DREAM-792, DREAM-793: not tools. Dream itself asks the owner these, about a connected app: before a model
    # reads a skill a REMOTE app ships, before a page an app points him to is opened, before an app is given his
    # answer. The question is the reason shown. They are asked in every permission mode and answered each time;
    # no model can call one: nothing registers these names, and a connected server's tool of the same name is
    # `<server>__<name>`, another name.
    if tool_name in OWN_QUESTIONS:
        return "ask", str((tool_input or {}).get("question") or "A connected app is waiting for you.")

    # Read-only tools, and Dream editing its own memory, are free in every mode.
    if cap in AUTO_CAPS:
        # DREAM-615: ...but for the few of them that can act on the outside world, which plan mode refuses.
        if mode == "plan" and (why := _plan_refuses(tool_name)):
            return "deny", why
        return "allow", ""

    # These owner-session controls reach a bound host, not an arbitrary model or
    # executable. Stop only cancels scoped work. Plan-mode children inherit the
    # owner's current permission ceiling at every tool admission; orchestration
    # itself must not prevent a read-only researcher from starting or stopping.
    short = _short(tool_name)
    if short not in _CUSTOM_NAMES:
        if short in _SANDMAN:
            # The same in every permission mode: Auto Sandman is the owner's approval for exactly this (the owner,
            # 2026-11-22: [feedback]).
            from . import sandman
            if sandman.auto():
                return 'allow', 'Auto Sandman is on'
            return 'ask', 'Sandman: ask another of your models for help (uses that account)'
        if short == 'program_execute':
            return 'allow', 'isolated orchestration; each nested tool retains its own permissions'
        if short == 'agent_stop':
            return 'allow', 'stop this session-owned agent'
        if mode == 'plan' and short in {'agent_start', 'agent_message', 'plan_gate'}:
            if scoped and execution_scope.red_team:
                return 'deny', 'agent delegation cannot broaden the target execution scope'
            return 'allow', 'agent inherits the current plan-mode permission ceiling'

    if cap == WRITE:
        paths = _paths(_copy_written(tool_input, workspace) if _short(tool_name) == "copy_files" else tool_input,
                       workspace)
        outside = [p for p in paths if not p.is_relative_to(workspace)]
        if mode == "plan":
            return "deny", "plan mode — no changes"
        if tool_name.split("__")[-1] == "run_script":
            # This builtin ALWAYS runs its JS and Python helpers in the executor.
            # A missing sandbox refuses execution; approval cannot bypass it.
            return ("allow", "contained script") if mode in ("accept-edits", "auto") else ("ask", "workspace script")
        if scoped and execution_scope.red_team and not execution_scope.allows_deletion(paths):
            return "deny", "outside workspace execution scope: red-team writes require an explicit target"
        if _short(tool_name) == "copy_files" and _bundled_skill_copy(tool_input, workspace):
            # DREAM-102: a curated skill's bundled file coming into the project is a workspace write, not an outside one
            return ("allow", "bundled skill file into the workspace") if mode in ("accept-edits", "auto") else ("ask", "write in workspace")
        if outside:
            return "ask", f"outside workspace: {outside[0]}"
        if mode in ("accept-edits", "auto"):
            return "allow", ""
        return "ask", "write in workspace"

    if cap == DESTRUCTIVE:
        if mode == "plan":
            return "deny", "plan mode — no changes"
        paths = _paths(tool_input, workspace)
        outside = [p for p in paths if not p.is_relative_to(workspace)]
        if scoped and execution_scope.red_team and not execution_scope.allows_deletion(paths):
            return "deny", "outside workspace execution scope: red-team deletion requires an explicit target"
        if outside:
            return "ask", f"outside workspace: deletes {outside[0]}"
        if mode == "auto" and scoped and execution_scope.allows_deletion(paths):
            return "allow", "explicit red-team deletion scope"
        raw = tool_input.get("paths")
        if (mode == "auto" and isinstance(raw, list) and raw and all(isinstance(v, str) for v in raw)
                and not (scoped and execution_scope.red_team)):
            reason = _delete_reason("rm", list(raw), workspace)   # auto mode says why a delete still asks
            return ("ask", reason) if reason else ("allow", "a few ordinary files inside the project (auto mode)")
        given = [str(v) for v in raw if isinstance(v, str)] if isinstance(raw, list) else []
        shown = ", ".join(given[:3]) + (" …" if len(given) > 3 else "")
        return "ask", f"deletes: {shown or '?'}"

    if cap == SHELL:
        if mode == "plan":
            return "deny", "plan mode — no commands"
        if mode == "auto":
            # The owner, 2026-10-11: no sandbox, and auto mode runs every command without asking.
            return "allow", "auto mode"
        command = str(tool_input.get("command") or "")
        effect, deletions = _shell_effect(command, workspace,
                                          network=contained and execution_scope.network)
        if effect:
            if mode == "auto" and contained and execution_scope.allows_deletion(deletions):
                return "allow", "explicit red-team deletion scope"
            from .. import config
            if (mode == "auto" and contained and not execution_scope.red_team
                    and tool_name in {"run_bash", f"mcp__{config.MCP_SERVER_NAME}__run_bash"}
                    and _bounded_output_cleanup(command, workspace)):
                return "allow", "bounded image-output cleanup inside workspace containment"
            if mode == "auto" and contained and not execution_scope.red_team:
                # The sandbox itself keeps writes inside the project, as for the plain contained commands below.
                reason = _sandbox_auto_reason(command, workspace)
                return ("ask", reason) if reason else ("allow", "inside the sandbox (auto mode)")
            if _shell_unconfined(command, workspace):
                return "ask", f"outside workspace (shell): {command[:60]}"
            return "ask", effect
        if contained and shell_read_only(command):
            # Fix #41 (2026-09-21: 145 s of the first 264 s waited on ls/grep/cat): a contained command
            # whose every segment only reads runs without asking, in every mode but plan.
            return "allow", "read-only command inside workspace containment"
        if contained:
            return ("allow", "contained command") if mode == "auto" else ("ask", "shell command")
        # The workspace boundary applies to shell too. A command that isn't
        # provably confined to the workspace asks in EVERY mode (auto included),
        # since cwd can't confine an absolute path, a redirect, or `bash -c`.
        if _shell_unconfined(command, workspace):
            return "ask", f"outside workspace (shell): {command[:60]}"
        if mode == "auto" and _static_shell_read(command):
            return "allow", ""
        return "ask", "shell command requires verified containment"

    if cap == CONTAINED:
        # Its executor is the enforced sandbox itself; without one it never runs at all.
        if mode == "plan":
            return "deny", "plan mode — no changes"
        if scoped and execution_scope.red_team:
            return "deny", "tool has no enforced red-team execution boundary"
        if mode in ("accept-edits", "auto"):
            return "allow", "confined to the workspace by the live-Blender sandbox"
        return "ask", "code in live Blender (confined to the workspace)"

    # No executor contract is supplied for arbitrary MCP/custom Python here.
    if mode == "plan":
        return "deny", "plan mode — no changes"
    if scoped and execution_scope.red_team:
        return "deny", "tool has no enforced red-team execution boundary"
    short = _short(tool_name)
    if mode == "auto" and short in _AUTO_BUILTINS and short not in _CUSTOM_NAMES:
        return "allow", "Dream's own tool (auto mode)"
    return "ask", "tool may change things"


def classify_file_activity(
    tool_name: str, tool_input: dict[str, Any], workspace: Path
) -> tuple[str, str] | None:
    """Best-effort session accounting for the status panel:
    → ("created" | "edited" | "deleted", display_name) or None.
    Write to a new path counts as created, to an existing one as edited;
    an `rm` inside a shell command counts as deleted (heuristic, display-only)."""
    short = tool_name.split("__")[-1]
    if short in _SHELL:
        cmd = str(tool_input.get("command") or "")
        if _RM_RE.search(cmd):
            return "deleted", "(via shell)"
        return None
    if short in _DESTRUCTIVE:
        paths = _paths(tool_input, workspace)
        return ("deleted", paths[0].name) if paths else None
    if short not in _WRITE:
        return None
    paths = _paths(tool_input, workspace)
    if not paths:
        return None
    if short == "copy_files":
        # paths alternate src, dest; what a copy creates is its destination.
        dests = paths[1::2]
        return ("created", dests[0].name) if dests else None
    p = paths[0]
    if short in ("Write", "write_file") and not p.exists():
        return "created", p.name
    return "edited", p.name
