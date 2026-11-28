"""Bot-mode policy (DREAM-300, A3): what a bot may touch, decided before Dream's own policy (plan D9), and the
in-process cap on an approval wait (plan D8).

`refuse` only adds denies and asks on top of dream/core/policy.py, never an allow. Denied, not asked: a write, delete
or visible shell effect inside the bot's home but outside work/ (BOT.md, MEMORY.md, files/, its private root), into
another bot's home, or onto the deny list; and a read of the deny list. A read outside the home asks, another bot's
folder included. Everything else is left to Dream's policy, for which work/ is the workspace. The deny list is
BotMode.deny (DREAM_BOT_DENY, Dream's real memory/, and ~/.ssh ~/.config ~/.codex ~/.claude) plus any path with a
component that starts with one of DENY_NAMES, wherever it sits.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable

from ..core import policy

if TYPE_CHECKING:
    from .mode import BotMode

DENY_NAMES = (".env",)          # a path component starting with one of these is on the deny list wherever it sits
# The Agent SDK's own readers, by the SDK's names. A bot runs on Dream's loop today (A2), so these cost nothing; they
# keep the rule whole if a bot ever runs on the SDK. Dream's own path-taking readers are BotMode.asked_readers().
SDK_READERS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead"})
APPROVAL_CAP_S = 1800           # a bot's approval or question waits this long at most; then it is a Deny

OFF_LIMITS = "Bots keeps this path off limits for bots: {}"
OWN_FOLDER = "This file belongs to the bot's own folder; write only inside work/"
OTHER_BOT = "That folder belongs to another bot"
OUTSIDE = "outside this bot's folder: {}"


def preference_requirement(tool_name: str, tool_input: dict, preferences: dict) -> str | None:
    """Additional per-attempt confirmation for recognizable tool identities.

    This never grants permission. Names classify conservatively; neither remote
    descriptions nor readOnlyHint annotations can turn an unknown tool into a
    trusted reader. Shell text and arbitrary browser intent are not classified.
    """
    namespace, _, tail = tool_name.rpartition("__")
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", tail or tool_name).lower()
    name = re.sub(r"[^a-z0-9]+", "_", name).strip("_")
    mail = any(part in namespace.lower() for part in ("gmail", "outlook", "email", "mail"))
    if preferences.get("ask_before_external_email", True) and (
        name in {"send_email", "send_mail", "reply_email", "forward_email"}
        or mail and name in {"send", "send_message", "messages_send", "users_messages_send", "send_draft", "drafts_send"}
    ):
        return "Confirm this email send. The email preference requires approval for each recognized send tool."
    if preferences.get("ask_before_purchases", True) and name in {
        "checkout", "complete_purchase", "purchase", "submit_order", "create_order", "pay_invoice", "capture_payment"
    }:
        return "Confirm this purchase or payment. The purchase preference requires approval for each recognized tool."
    if preferences.get("flag_unexpected_actions", True) and policy.capability(tool_name) == policy.MUTATING:
        computer = {
            'computer_open': 'start or reconnect the computer',
            'computer_close': 'close or detach the computer target',
            'computer_action': 'send clicks, typing or other computer input',
            'computer_browser': 'use the browser to navigate, inspect or interact with a page',
            'computer_shell': 'run a command inside the computer',
            'computer_files': 'access files inside the computer',
        }.get(policy._short(tool_name))
        if computer:
            return (f'Confirm this attempt to {computer}. The Flag unexpected actions '
                    'setting requires a fresh confirmation for this computer tool, in addition to its normal permissions.')
        return "Unclassified tool: it may change external state. Confirm this attempt; its intent cannot be verified automatically."
    return None


def refuse(bot: "BotMode", tool_name: str, tool_input: dict, workspace: Path) -> tuple[str, str] | None:
    """("deny", why) | ("ask", why) for one tool call of a bot session, or None: Dream's policy alone decides."""
    cap = policy.capability(tool_name)
    if cap in (policy.WRITE, policy.DESTRUCTIVE, policy.MUTATING):
        return _write_verdict(classify_paths(bot, policy._paths(tool_input, workspace)))
    if cap == policy.SHELL:
        command = str(tool_input.get("command") or "")
        spelled = mentions_denied(bot, command)
        if spelled is not None:
            return "deny", OFF_LIMITS.format(spelled)
        return _write_verdict(classify_paths(bot, _shell_paths(command, workspace)))
    if cap == policy.READONLY and policy._short(tool_name) in bot.asked_readers() | SDK_READERS:
        classes = classify_paths(bot, _reader_paths(tool_input, workspace))
        if classes["denied"]:
            return "deny", OFF_LIMITS.format(classes["denied"][0])
        asked = classes["other_bot"] + classes["outside"]
        if asked:
            return "ask", OUTSIDE.format(asked[0])
    return None


def classify_paths(bot: "BotMode", paths: list[Path]) -> dict[str, list[Path]]:
    """Each path (resolved, symlinks followed) by where it lands: "denied" (the deny list, or a DENY_NAMES component),
    "inside" (work/), "self" (the bot's home outside work/), "other_bot" (the bots root outside this home), "outside"
    (anywhere else)."""
    home, work, root = _resolved(bot.home), _resolved(bot.work()), _resolved(bot.root)
    denied = [_resolved(d) for d in bot.deny]
    # Its own reference documents (files/) are "self" wherever the home is kept. A project agent's home lies under
    # Dream's agents root, which is on its deny list, so without this it could not read the documents it was given
    # (DREAM-780: the whole conversation). Reading "self" is allowed and writing it is denied, as for any bot. The
    # path is resolved first, so a link out of files/ is judged by where it leads; a DENY_NAMES name stays denied.
    # The folder is <the real home>/files BY NAME, not resolved: were files/ itself swapped for a link, resolving
    # it would make everything under the link's target "its own documents" (the gate read ~/.ssh that way).
    own_files = _resolved(bot.home) / "files"
    out: dict[str, list[Path]] = {"denied": [], "self": [], "other_bot": [], "outside": [], "inside": []}
    for raw in paths:
        p = _resolved(raw)
        if _named_denied(p):
            out["denied"].append(p)
        elif _under(p, own_files):
            # also when the project folder contains Dream's agents folder (a conversation working in the home
            # folder): its documents are still its documents, read-only
            out["self"].append(p)
        elif any(_under(p, d) for d in denied):
            out["denied"].append(p)
        elif _under(p, work):
            out["inside"].append(p)
        elif _under(p, home):
            out["self"].append(p)
        elif _under(p, root):
            out["other_bot"].append(p)
        else:
            out["outside"].append(p)
    return out


def mentions_denied(bot: "BotMode", command: str) -> str | None:
    """A deny-list path spelled in a shell command, as the command spells it (absolute, with ~ or $HOME, or relative
    to work/) or a DENY_NAMES name; None when none is."""
    try:
        tokens = list(policy._shell_lexer(command))
    except ValueError:                  # unbalanced quotes: the words as they stand
        tokens = command.split()
    denied = [_resolved(d) for d in bot.deny]
    for token in tokens:
        for raw in policy._path_candidates(token):
            p = _resolved(bot.work() / Path(os.path.expandvars(raw)).expanduser())
            if any(_under(p, d) for d in denied) or _named_denied(Path(raw)) or _named_denied(p):
                return raw
    return None


async def bounded(awaitable: Awaitable[str | None], cap: float | None = None, *,
                  expired: Callable[[], object] | None = None) -> str | None:
    """The answer to a bot's approval or question, or "n" when none came within `cap` seconds (APPROVAL_CAP_S, read
    at the call, by default): the wait is cancelled, so Studio withdraws the request, and `expired()` is called so the
    session can say so. The in-process backstop of plan D8: the runner answers an unattended approval after ten
    minutes; this holds when nothing does."""
    try:
        return await asyncio.wait_for(awaitable, APPROVAL_CAP_S if cap is None else cap)
    except asyncio.TimeoutError:
        if expired is not None:
            expired()
        return "n"


def _write_verdict(classes: dict[str, list[Path]]) -> tuple[str, str] | None:
    if classes["denied"]:
        return "deny", OFF_LIMITS.format(classes["denied"][0])
    if classes["self"]:
        return "deny", OWN_FOLDER
    if classes["other_bot"]:
        return "deny", OTHER_BOT
    return None


def _shell_paths(command: str, workspace: Path) -> list[Path]:
    """The paths a shell command visibly changes: what a literal rm removes (policy._shell_effect) and every redirect
    target (policy's own scan), resolved against the workspace. Other writers (cp, tee, sed -i) name paths outside
    work/ that Dream's policy asks about; this does not read shell semantics."""
    found = list(policy._shell_effect(command, workspace)[1])
    for target in policy._REDIRECT_SCAN.findall(command):
        target = target.strip('"').strip("'")
        if target and target not in policy._DEV_SINKS:
            found += policy._paths({"path": os.path.expandvars(target)}, workspace)
    return found


def _reader_paths(tool_input: dict, workspace: Path) -> list[Path]:
    """A reader's path operands: policy's keys (path, file_path, notebook_path, paths[]) and measure_image's
    compare_to, a second image it reads."""
    found = policy._paths(tool_input, workspace)
    compare = tool_input.get("compare_to")
    if isinstance(compare, str) and compare:
        found += policy._paths({"path": compare}, workspace)
    return found


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, ValueError, RuntimeError):      # a NUL byte or a symlink loop: the path as given, never inside
        return path


def _under(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _named_denied(path: Path) -> bool:
    return any(part.startswith(name) for part in path.parts for name in DENY_NAMES)
