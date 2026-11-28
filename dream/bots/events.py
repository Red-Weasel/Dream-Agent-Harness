"""The page protocol's pure half (DREAM-300, B4): a bot process's child events become the page's messages, in the
shapes ``dream/bots/static/bots.js`` reads (``message()``), with the display strings the page shows as they are.

No I/O here. The host (host.py) assigns the ids, keeps the event log, answers the child and pushes snapshots; this
module only maps. One ``Mapper`` per bot process: it holds the turn's open bubble, the tool rows waiting for their
result, the approval cards still pending (keyed by the child's request id, so a replayed frame updates the card and
never makes a second one, M2) and the question forms waiting for their answers. Everything the bot produced passes
through ``redact()`` before it is returned, so the event log never holds the secret either; the owner's own words are
logged by the host, never here.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Callable

from ..core.backends.base import content_to_text
from ..core.worker_evidence import REDACTED, redact as _redact_credentials
from .store import _clock, _day

RESULT_CAP = 20_000       # characters of a tool's result (and of its input) kept in a row
NARRATION_CAP = 300       # text streamed before a tool call becomes a line of at most this length
ARG_CAP = 200             # a tool row's one-line argument
TEXT_CAP = 1_048_576      # transcript preview; the Engine owns the complete exchange
PENDING_CAP = 128         # unresolved cards/rows retained by this page mapper
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")      # the page's THINKING order (bots.js fitLevel)
CUT = "\n… (cut)"
FINISHED = "Finished without a reply."
_CHOICE_ACTIONS = (("y", "allow"), ("a", "always"), ("n", "deny"))
# A tool's name as the page shows it: the row's text (past tense) and the approval's verb (what the bot wants to do).
_TOOLS = {
    "run_bash": ("Ran a command", "Run a command"), "run_script": ("Ran a script", "Run a script"),
    "read_file": ("Read", "Read a file"), "write_file": ("Wrote", "Write a file"),
    "str_replace_edit": ("Edited", "Edit a file"), "delete_file": ("Deleted", "Delete a file"),
    "copy_files": ("Copied files", "Copy files"), "list_dir": ("Listed", "List a folder"),
    "grep": ("Searched files", "Search files"), "web_search": ("Searched the web", "Search the web"),
    "browse": ("Opened a page", "Open a page"), "view_image": ("Looked at an image", "Look at an image"),
    "image_search": ("Searched images", "Search images"),
}
_ARG_KEYS = ("command", "path", "file_path", "url", "query", "pattern", "repo", "name")
# scheme://user:pass@host/path?query#fragment -> scheme://host/path (userinfo, query and fragment dropped).
_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)(?:[^/\s@]*@)?([^\s?#]*)(?:[?#]\S*)?")
# A header-shaped secret: "Authorization: token abc…", "X-Api-Key: …"; the scheme word is kept, the secret is not.
_HEADER = re.compile(r"(?i)\b((?:proxy-)?authorization|x-api-key|x-auth-token|api-key)(\s*:\s*)"
                     r"(?:(bearer|basic|token|digest)\s+)?[^\s'\",;]+")


def display_time(ts: datetime) -> str:
    """"9:02 AM", in local time."""
    return _clock(ts.astimezone())


def day_label(ts: datetime, now: datetime) -> str:
    """"Today", "Yesterday", a weekday within the week, else "Oct 3" (with the year when it is another year); both
    moments taken in local time, so the day turns at local midnight."""
    return _day(ts.astimezone(), now.astimezone())


def redact(text: str) -> str:
    """`text` with secrets replaced: every URL cut to scheme://host/path, header-shaped secrets, then Dream's credential
    shapes (dream.core.worker_evidence.redact: password=, token:, api keys, long unbroken runs)."""
    if not text:
        return text
    text = _URL.sub(r"\1\2", text)
    text = _HEADER.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) + ' ' if m.group(3) else ''}{REDACTED}", text)
    return _redact_credentials(text)


def status_after(kind: str, open_cards: bool) -> str | None:
    """The bot's status after a child event, or None when the event says nothing about it."""
    if kind == "turn_start":
        return "working"
    if kind in ("turn_end", "result"):
        return "needs" if open_cards else "idle"
    if kind == "error":
        return "failed"
    return None


def fit_level(level: str | None, allowed: list[str]) -> str | None:
    """The page's fitLevel (bots.js): the level when the model takes it, else the nearest level below it, else the
    first the model takes, else None."""
    if level is None:
        return None
    ok = [l for l in LEVELS if l in allowed]
    if level in ok:
        return level
    rank = LEVELS.index(level) if level in LEVELS else 0
    below = [l for l in ok if LEVELS.index(l) < rank]
    return below[-1] if below else (ok[0] if ok else None)


def with_line(text: str, heading: str, line: str) -> str:
    """The page's withLine (bots.js): the text with "- <line>" added at the end of the section "## <heading>", or at
    the end of the file when the heading is not there."""
    lines = text.split("\n")
    at = next((i for i, l in enumerate(lines) if l.strip() == "## " + heading), -1)
    if at < 0:
        return re.sub(r"\n*$", "\n", text, count=1) + "- " + line + "\n"
    end = at + 1
    while end < len(lines) and not lines[end].startswith("## ") and lines[end].strip() != "":
        end += 1
    lines.insert(end, "- " + line)
    return "\n".join(lines)


def _plain(name: str) -> str:
    """A tool's own name: the mcp__<server>__ prefix of an app's tool dropped."""
    if name.startswith("mcp__"):
        rest = name[5:].split("__", 1)
        return rest[1] if len(rest) == 2 else rest[0]
    return name


def tool_text(name: str) -> str:
    """A tool row's text: "Read", "Searched the web", else "Used <name>"."""
    plain = _plain(str(name or ""))
    return _TOOLS[plain][0] if plain in _TOOLS else f"Used {plain.replace('_', ' ') or 'a tool'}"


def tool_verb(name: str) -> str:
    """An approval's tool phrase: the page says "<bot> wants to <verb>"."""
    plain = _plain(str(name or ""))
    return _TOOLS[plain][1] if plain in _TOOLS else f"Use {plain.replace('_', ' ') or 'a tool'}"


def tool_arg(arguments) -> str:
    """The one-line argument a tool row shows: the command, path, url or query, else the first text value."""
    if not isinstance(arguments, dict):
        return ""
    value = next((arguments[k] for k in _ARG_KEYS if isinstance(arguments.get(k), str)), None)
    if value is None:
        value = next((v for v in arguments.values() if isinstance(v, str)), "")
    return value.strip().split("\n", 1)[0][:ARG_CAP]


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - len(CUT)] + CUT


def _said(data) -> str:
    """The text of an error event: a string, or a dict's message/error."""
    if isinstance(data, dict):
        return str(data.get("message") or data.get("error") or data.get("detail") or "")
    return "" if data is None else str(data)


class Mapper:
    """Turns one bot process's child events into the page's messages.

    ``feed(kind, data)`` returns the rows that are new or changed, in order. A new row has no ``"id"``: the host sets
    ``row["id"]`` on that very dict, and the mapper names it again (the same dict) when it changes, so an update
    carries the id. Rows are shared with the host: a state the host sets on a card (an answer) is what the mapper sees.
    """

    def __init__(self, bot_name: str, unattended: Callable[[], bool]):
        self.bot_name = bot_name
        self.unattended = unattended
        self.approvals: dict[str, dict] = {}        # child request id -> the approval card still pending
        self.forms: dict[str, dict] = {}            # form key -> {"title", "answers", "needed"}
        self.pending_freeform: tuple[str, str] | None = None   # (form key, question id) the owner's next message answers
        self._form_n = 0
        self._turn = False
        self._msg: dict | None = None               # the turn's open bot bubble
        self._text = ""
        self._done = False                          # the open bubble's text came from assistant_done (already final)
        self._tools: dict[str, dict] = {}           # child tool id -> the row waiting for its result
        self._pending_tools: dict[int, dict] = {}   # includes id-less calls; identity survives host-assigned row ids
        self._last_tool: dict | None = None
        self._had_tools = False
        self._failed = False
        self._stopped = False

    # -- what the host tells the mapper ------------------------------------------------------------------------------

    def stopped(self) -> None:
        """The owner stopped the turn: no "finished without a reply" line, and the forms waiting are gone."""
        self._stopped = True
        self.forms.clear()
        self.pending_freeform = None

    def close_approval(self, child_id: str) -> None:
        """The host answered (or closed) the card: the child's done frame must not overwrite its state."""
        self.approvals.pop(child_id, None)

    def answer(self, card: dict, option: str) -> dict | None:
        """Record one choice; the form's ``{"title", "answers"}`` once every question of it is answered, else None."""
        link = card.get("child_form") if isinstance(card.get("child_form"), dict) else {}
        return self._fill(link.get("form"), link.get("id"), option)

    def answer_text(self, text: str) -> dict | None:
        """The owner's message answers the pending freeform question (M3); the form when that completes it."""
        if self.pending_freeform is None:
            return None
        key, qid = self.pending_freeform
        self.pending_freeform = None
        return self._fill(key, qid, text)

    def _fill(self, key, qid, value) -> dict | None:
        form = self.forms.get(key)
        if form is None or qid not in form["needed"]:
            return None
        form["answers"][qid] = value
        form["needed"].remove(qid)
        if form["needed"]:
            return None
        del self.forms[key]
        return {"title": form["title"], "answers": form["answers"]}

    # -- the child's events ----------------------------------------------------------------------------------------

    def feed(self, kind: str, data) -> list[dict]:
        if kind == "turn_start":
            rows = self._settle_tools("unknown")
            self._turn, self._msg, self._text, self._done = True, None, "", False
            self._had_tools = self._failed = self._stopped = False
            self._tools.clear()
            self._last_tool = None
            return rows
        if kind == "text_delta":
            return self._text_delta(data)
        if kind == "assistant_done":
            return self._assistant_done(data)
        if kind == "tool_use":
            return self._tool_use(data)
        if kind == "tool_result":
            return self._tool_result(data)
        if kind == "permission":
            return self._permission(data)
        if kind == "permission_done":
            return self._permission_done(data)
        if kind == "studio":
            return self._studio(data)
        if kind == "error":
            return self._failed_card(_said(data))
        if kind == "result":
            rows = []
            if isinstance(data, dict) and data.get("is_error"):
                rows = self._failed_card(_failure_text(data))
            return rows + self._end_turn()
        if kind == "turn_end":
            if isinstance(data, dict) and data.get("interrupted"):
                self._stopped = True
            return self._end_turn()
        return []

    def _text_delta(self, data) -> list[dict]:
        if not isinstance(data, str) or not data:
            return []
        self._text = _cap(self._text + data[:TEXT_CAP + 1], TEXT_CAP)
        if self._msg is None:
            if not self._text.strip():
                return []
            self._msg = {"t": "msg", "who": "bot", "text": redact(self._text), "streaming": True}
        else:
            self._msg["text"] = redact(self._text)
        self._msg["streaming"] = True
        self._done = False
        return [self._msg]

    def _assistant_done(self, data) -> list[dict]:
        text = _cap(data, TEXT_CAP) if isinstance(data, str) else ""
        if not text.strip():
            return []              # a blank done text posts nothing; a streamed bubble stays as it is
        self._text, self._done = text, True
        if self._msg is None:
            self._msg = {"t": "msg", "who": "bot", "text": redact(text)}
        else:
            self._msg["text"] = redact(text)
        self._msg.pop("streaming", None)
        return [self._msg]

    def _tool_use(self, data) -> list[dict]:
        data = data if isinstance(data, dict) else {}
        rows = []
        if self._msg is not None:
            # Text before a tool call is narration, not the reply: the bubble becomes a line (same id, trimmed).
            bubble, self._msg, self._text = self._msg, None, ""
            bubble["t"] = "line"
            bubble["text"] = bubble["text"].strip()[:NARRATION_CAP]
            bubble.pop("who", None)
            bubble.pop("streaming", None)
            rows.append(bubble)
        arguments = data.get("input")
        row = {"t": "tool", "failed": False, "status": "running",
               "text": tool_text(data.get("name")), "arg": redact(tool_arg(arguments))[:ARG_CAP],
               "input": _cap(redact(json.dumps(arguments, ensure_ascii=False, default=str)), RESULT_CAP)}
        if isinstance(data.get("name"), str) and data["name"].strip():
            row["tool_name"] = redact(data["name"])[:256]
        identifier = data.get("id")
        if isinstance(identifier, str) and identifier in self._tools:
            previous = self._tools.pop(identifier)
            previous["status"] = "unknown"
            self._pending_tools.pop(id(previous), None)
            rows.append(previous)
        if len(self._pending_tools) >= PENDING_CAP:
            return rows + self._failed_card("Too many unresolved tool results to display.")
        if isinstance(identifier, str) and identifier:
            self._tools[identifier] = row
        self._pending_tools[id(row)] = row
        self._last_tool = row
        self._had_tools = True
        rows.append(row)
        return rows

    def _tool_result(self, data) -> list[dict]:
        data = data if isinstance(data, dict) else {}
        identifier = data.get("id")
        row = self._tools.pop(identifier, None) if isinstance(identifier, str) else None
        if row is None and identifier is None and self._last_tool is not None and "result" not in self._last_tool:
            row = self._last_tool
        if row is None:
            return []
        row["result"] = _cap(redact(content_to_text(data.get("content"))), RESULT_CAP)
        self._pending_tools.pop(id(row), None)
        for key, pending in list(self._tools.items()):
            if pending is row:
                del self._tools[key]
        row["status"] = "completed"
        if data.get("is_error") or data.get("isError"):
            row["failed"] = True
            row["status"] = "failed"
        if data.get("status") == "interrupted":
            row["status"] = "interrupted"
        return [row]

    def _permission(self, data) -> list[dict]:
        data = data if isinstance(data, dict) else {}
        if len(json.dumps(data, ensure_ascii=False, default=str)) > 65_536:
            return self._failed_card("The approval request is too large to display.")
        child_id = str(data.get("id") or "")
        if child_id not in self.approvals and len(self.approvals) >= PENDING_CAP:
            return self._failed_card("Too many pending approvals to display; answer existing requests first.")
        arguments = data.get("input") if isinstance(data.get("input"), dict) else {}
        choices = data.get("choices") if isinstance(data.get("choices"), dict) else {}
        unattended = bool(self.unattended())
        if unattended:
            actions = ["allow", "deny"]            # never Always allow on a routine's turn
        else:
            actions = [action for key, action in _CHOICE_ACTIONS if key in choices] or ["allow", "deny"]
        command = arguments.get("command") if isinstance(arguments.get("command"), str) else tool_arg(arguments)
        fields = {"t": "approval", "tool": tool_verb(data.get("tool")), "command": redact(command.strip()),
                  "detail": redact(str(data.get("reason") or "")), "actions": actions, "state": "pending",
                  "child_id": child_id}
        if unattended:
            fields["from"] = "routine"
        card = self.approvals.get(child_id)
        if card is None:
            card = self.approvals[child_id] = fields
            return [card]
        if all(card.get(k) == v for k, v in fields.items()):
            return []                              # the replay on reconnect (M2): the card as it is
        card.update(fields)
        return [card]

    def _permission_done(self, data) -> list[dict]:
        child_id = str((data or {}).get("id") or "") if isinstance(data, dict) else ""
        card = self.approvals.pop(child_id, None)
        if card is None or card.get("state") != "pending":
            return []
        card["state"] = "Closed"
        return [card]

    def _studio(self, data) -> list[dict]:
        data = data if isinstance(data, dict) else {}
        op = data.get("op")
        if op == "bot_memory":
            text = str(data.get("text") or "").strip()
            return [{"t": "memory", "text": redact(text)}] if text else []
        if op == "bot_proposal":
            return [{"t": "proposal", "heading": redact(str(data.get("heading") or "")),
                     "line": redact(str(data.get("line") or "")), "state": "pending"}]
        if op == "ask":
            return self._ask(data.get("form"))
        return []

    def _ask(self, form) -> list[dict]:
        form = form if isinstance(form, dict) else {}
        if len(json.dumps(form, ensure_ascii=False, default=str)) > 65_536:
            return self._failed_card("The question form is too large to display.")
        title = str(form.get("title") or "Quick questions")
        questions = [q for q in (form.get("questions") or []) if isinstance(q, dict)]
        if not questions:
            return []
        if (len(self.forms) >= PENDING_CAP or len(questions) > PENDING_CAP
                or any(len(q.get("options") or []) > PENDING_CAP for q in questions)):
            return self._failed_card("Too many pending questions to display; answer existing requests first.")
        self._form_n += 1
        key = f"f{self._form_n}"
        self.forms[key] = {"title": title, "answers": {}, "needed": []}
        rows = []
        for n, q in enumerate(questions, 1):
            qid = str(q.get("id") or f"q{n}")
            q_title = redact(str(q.get("title") or ""))
            options = [str(o) for o in q.get("options") or [] if isinstance(o, (str, int, float))]
            self.forms[key]["needed"].append(qid)
            if options:
                rows.append({"t": "choice", "q": q_title, "options": [redact(o) for o in options], "picked": None,
                             "child_form": {"title": title, "id": qid, "form": key}})
            else:
                subtitle = redact(str(q.get("subtitle") or "")).strip()
                text = f"{q_title}: answer in the message box" + (f" ({subtitle})" if subtitle else "")
                rows.append({"t": "line", "text": text})
                self.pending_freeform = (key, qid)      # the owner's next message answers it (M3)
        return rows

    def _failed_card(self, text: str) -> list[dict]:
        if self._failed:
            return []                      # the result that follows an error is the same failure
        self._failed = True
        rows = self._settle_tools("interrupted" if self._stopped else "unknown")
        if self._msg is not None and self._msg.pop("streaming", None):
            rows.append(self._msg)
        return rows + [{"t": "failed", "text": "Stopped: " + redact(text.strip() or "the bot's turn failed")}]

    def _settle_tools(self, status: str) -> list[dict]:
        """End display activity without inventing a tool result or successful execution."""
        rows = list(self._pending_tools.values())
        for row in rows:
            row["status"] = status
        self._pending_tools.clear()
        self._tools.clear()
        self._last_tool = None
        return rows

    def _end_turn(self) -> list[dict]:
        if not self._turn:
            return []
        self._turn = False
        rows = self._settle_tools("interrupted" if self._stopped else "unknown")
        if self._msg is not None and not self._done:
            self._msg.pop("streaming", None)
            rows.append(self._msg)         # streamed and never done (interrupted): the host keeps it as it is
        elif self._msg is None and self._had_tools and not self._stopped and not self._failed:
            rows.append({"t": "line", "text": FINISHED})
        self._msg, self._text, self._done = None, "", False
        self._tools.clear()
        self._last_tool = None
        return rows


def _failure_text(data: dict) -> str:
    failure = data.get("failure")
    if isinstance(failure, dict):
        said = _said(failure)
        if said:
            return said
    elif isinstance(failure, str) and failure.strip():
        return failure
    subtype = data.get("subtype")
    return str(subtype).replace("_", " ") if subtype else "the bot's turn failed"
