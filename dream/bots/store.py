"""The bot store (DREAM-300, A1): a bot's folder, its two texts with versions, its settings, the Keep / Revert check,
its read-only files/, and its private in-process runtime state.

A bot's folder (plan D2), under dream.bots.paths.root():

    <id>/BOT.md MEMORY.md files/ skills/ work/ settings.json
    <id>/.versions/BOT.md.<stamp> MEMORY.md.<stamp>   the last VERSIONS_KEPT earlier texts of each
    <id>/.state/saved.json                           what Bots last wrote, with its sha256: a file whose bytes differ
                                                     was changed outside Bots (Keep / Revert, plan D9)
    <id>/.state/lock                                 the bot's lock (flock): the runner and the bot's own session take
                                                     turns at the texts, their versions and the record
    <id>/.state/runtime.db                           per-bot Engine database in the shared host

This is the only code that writes inside a bot's folder on the owner's behalf. Every write is atomic (a temporary file,
fsync, rename), folders are 0700 and files 0600, except files/: 0o444 inside a 0o555 folder, read-only to the bot on
disk, opened to 0o755 only around the store's own writes. Nothing outside root() is written, apart from the explicit
reads of Dream's runtime-settings.json, and nothing is deleted: delete() moves a bot to <root>/.trash/.
"""
from __future__ import annotations

import contextlib
import difflib
import fcntl
import hashlib
import itertools
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Literal, Mapping

from ..core.run_state import atomic_write
from . import paths

ENGINES = ("local", "claude", "codex", "grok", "gemini", "copilot")
# What each engine may do without asking; the first entry is a new bot's level (never Dream's default 'auto').
PERMISSIONS = {engine: ("accept-edits", "auto", "plan") for engine in ENGINES}
PICTURES = ("spark", "echo", "nova", "wisp", "dream", "gronk", "ember", "sage", "frost", "tempest", "aurora", "dusk")
# Engine -> Dream provider (dream/core/providers.py).
PROVIDER = {"local": "machx", "claude": "anthropic", "codex": "codex", "grok": "grok", "gemini": "gemini", "copilot": "copilot"}
BOT_MD_MAX = 16_000
MEMORY_MD_MAX = 8_000
VERSIONS_KEPT = 20
NAME_MAX = 60
MEMORY_LINE_MAX = 300
FILE_MAX = 50 * 1024 * 1024
FILE_NAME_MAX = 100
DIFF_LINES = 200
LOCK_WAIT_S = 2.0
STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"      # a version's id: its UTC time, sortable as text

TextFile = Literal["instructions", "memory"]
_FILES = {"instructions": "BOT.md", "memory": "MEMORY.md"}
_LIMITS = {"instructions": BOT_MD_MAX, "memory": MEMORY_MD_MAX}
_LABELS = {"instructions": "Instructions", "memory": "Memory"}
_STAMP = re.compile(r"\d{8}T\d{6}\.\d{6}Z(?:-\d+)?")
_APP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_SETTINGS_KEYS = ("id", "name", "label", "engine", "model", "effort", "permission", "picture", "canSave", "notify",
                  "apps", "created", "resume")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class StoreError(ValueError):
    """Something the store refused; the message says what went wrong and how to fix it."""


@dataclass
class Bot:
    """A bot's settings.json, validated. `root` is the bots root it was read from (None: paths.root() at each call);
    it is not part of the file."""
    id: str
    name: str
    label: str = ""
    engine: str = "claude"
    model: str | None = None
    effort: str | None = None
    permission: str = "accept-edits"
    picture: str = "spark"
    can_save: bool = False
    notify: bool = True
    apps: list[str] = field(default_factory=list)
    created: str = ""                                     # ISO seconds, UTC
    resume: dict[str, str] = field(default_factory=dict)  # legacy settings field retained for file compatibility
    root: Path | None = field(default=None, repr=False, compare=False)

    def home(self) -> Path:
        return (self.root if self.root is not None else paths.root()) / self.id

    def work(self) -> Path:
        return self.home() / "work"

    def private_root(self) -> Path:
        return self.home() / "dream-root"


# --- time, labels and small helpers ----------------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().strftime(STAMP_FORMAT)


def _stamp_time(stamp: str) -> datetime:
    return datetime.strptime(stamp.split("-")[0], STAMP_FORMAT).replace(tzinfo=timezone.utc)


def _clock(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment:%M} {'AM' if moment.hour < 12 else 'PM'}"


def _day(moment: datetime, now: datetime) -> str:
    """Today, Yesterday, a weekday within the week, else "Oct 3" (with the year when it is another year)."""
    days = (now.date() - moment.date()).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if 1 < days < 7:
        return _WEEKDAYS[moment.weekday()]
    date = f"{_MONTHS[moment.month - 1]} {moment.day}"
    return date if moment.year == now.year else f"{date}, {moment.year}"


def _version_label(at: datetime, now: datetime) -> str:
    """A version's display label in local time: "Today, 9:20 AM", "Yesterday, 4:02 PM", "Monday, 9:12 AM", "Oct 3, 9:12 AM"."""
    at, now = at.astimezone(), now.astimezone()
    return f"{_day(at, now)}, {_clock(at)}"


def _saved_label(at: datetime, now: datetime) -> str:
    """"Saved just now", "Saved 2 min ago", "Saved 3 hours ago", "Saved yesterday", "Saved Monday", "Saved Oct 3"."""
    at, now = at.astimezone(), now.astimezone()
    seconds = (now - at).total_seconds()
    if seconds < 60:
        return "Saved just now"
    if seconds < 3600:
        return f"Saved {int(seconds // 60)} min ago"
    if at.date() == now.date():
        hours = int(seconds // 3600)
        return f"Saved {hours} hour{'s' if hours > 1 else ''} ago"
    day = _day(at, now)
    return "Saved yesterday" if day == "Yesterday" else f"Saved {day}"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{max(1, round(count / 1024))} KB"
    return f"{count / (1024 * 1024):.1f} MB"


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].rstrip("-")
    return slug or "bot"


def _folder(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def _atomic_bytes(path: Path, data: bytes, mode: int) -> None:
    """Write `data` to `path` through a sibling temporary file, fsynced, then renamed over it; the file gets `mode`."""
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), mode)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_text(path: Path) -> str:
    """The file's bytes as text, exactly as on disk (no newline translation); "" when it is missing."""
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""


# --- validation --------------------------------------------------------------------------------------------------------

def _text_file(file: str) -> str:
    try:
        return _FILES[file]
    except KeyError:
        raise StoreError(f"'{file}' is not one of the bot's texts; use 'instructions' or 'memory'.") from None


def _gone() -> StoreError:
    return StoreError("That version is not on disk any more. Reload the page.")


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        raise StoreError("Give the bot a name.")
    name = name.strip()
    if len(name) > NAME_MAX:
        raise StoreError(f"A name can be up to {NAME_MAX} characters; this one has {len(name)}. Shorten it.")
    if not name.isprintable():
        raise StoreError("A name is one line of plain text, without line breaks or control characters.")
    return name


def _check_file_name(name: object) -> str:
    if not isinstance(name, str) or not name or len(name) > FILE_NAME_MAX:
        raise StoreError(f"A file name is 1 to {FILE_NAME_MAX} characters.")
    if name.startswith(".") or "/" in name or "\\" in name or not name.isprintable():
        raise StoreError(f"'{name}' cannot be a file name here: plain characters only, no slashes, no leading dot.")
    return name


def _check_text(value: object, what: str, *, optional: bool = False) -> str | None:
    if optional and (value is None or value == ""):
        return None
    if not isinstance(value, str) or len(value) > 256 or not value.isprintable():
        raise StoreError(f"the {what} must be one line of up to 256 plain characters.")
    return value


def _check_bool(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise StoreError(f"'{what}' must be true or false.")
    return value


def _validate(raw: Mapping[str, object]) -> tuple[Bot, list[str]]:
    """A Bot from a settings dict, or StoreError. The notes name what was dropped (unknown keys, bad resume entries)."""
    notes = [f"unknown setting '{key}' dropped" for key in raw if key not in _SETTINGS_KEYS]
    bot_id = raw.get("id")
    if not isinstance(bot_id, str) or not paths.BOT_ID.fullmatch(bot_id):
        raise StoreError("the id is not a bot id (a-z, 0-9 and dashes, up to 40 characters).")
    engine = raw.get("engine")
    if engine not in ENGINES:
        raise StoreError(f"the engine '{engine}' is not one of {', '.join(ENGINES)}.")
    permission = raw.get("permission", PERMISSIONS[engine][0])
    if permission not in PERMISSIONS[engine]:
        raise StoreError(f"the permission level '{permission}' is not one of {', '.join(PERMISSIONS[engine])} for {engine}.")
    picture = raw.get("picture", "spark")
    if picture not in PICTURES:
        raise StoreError(f"the picture '{picture}' is not one of {', '.join(PICTURES)}.")
    apps = raw.get("apps", [])
    if (not isinstance(apps, list) or len(apps) > 32
            or not all(isinstance(app, str) and _APP_ID.fullmatch(app) for app in apps)):
        raise StoreError("'apps' must be a list of up to 32 app ids.")
    created = raw.get("created")
    try:
        datetime.fromisoformat(created)
    except (TypeError, ValueError):
        raise StoreError("'created' must be an ISO date and time.") from None
    resume_raw = raw.get("resume", {})
    if not isinstance(resume_raw, dict):
        raise StoreError("'resume' must be an object of engine -> resume id.")
    resume = {}
    for key, value in resume_raw.items():
        if key in ENGINES and isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable():
            resume[key] = value
        else:
            notes.append(f"resume entry '{key}' dropped")
    bot = Bot(id=bot_id, name=_check_name(raw.get("name")), label=_check_text(raw.get("label", ""), "label"),
              engine=engine, model=_check_text(raw.get("model"), "model", optional=True),
              effort=_check_text(raw.get("effort"), "effort", optional=True), permission=permission, picture=picture,
              can_save=_check_bool(raw.get("canSave", False), "canSave"), notify=_check_bool(raw.get("notify", True), "notify"),
              apps=list(apps), created=created, resume=resume)
    return bot, notes


def _settings_json(bot: Bot) -> dict:
    return {"id": bot.id, "name": bot.name, "label": bot.label, "engine": bot.engine, "model": bot.model,
            "effort": bot.effort, "permission": bot.permission, "picture": bot.picture, "canSave": bot.can_save,
            "notify": bot.notify, "apps": bot.apps, "created": bot.created, "resume": bot.resume}


# --- the store ---------------------------------------------------------------------------------------------------------

class BotStore:
    """Bots under one root: `root` fixed, or None for paths.root() read at each use. `problems` lists what list()
    skipped and what get() dropped, as plain lines "<id>: <what>"."""

    def __init__(self, root: Path | None = None):
        self._root = Path(root) if root is not None else None
        self.problems: list[str] = []

    def root(self) -> Path:
        return self._root if self._root is not None else paths.root()

    def _home(self, bot_id: str) -> Path:
        if not isinstance(bot_id, str) or not paths.BOT_ID.fullmatch(bot_id):
            raise KeyError(bot_id)
        return self.root() / bot_id

    # -- bots ---------------------------------------------------------------------------------------------------------

    def list(self) -> list[Bot]:
        """Every bot, oldest first. A damaged folder is skipped and noted in `problems`, never raised."""
        self.problems = []
        root = self.root()
        bots: list[Bot] = []
        if not root.is_dir():
            return bots
        with os.scandir(root) as entries:
            folders = sorted((e.name for e in entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")))
        for name in folders:
            if not paths.BOT_ID.fullmatch(name):
                self.problems.append(f"{name}: not a bot id, skipped.")
                continue
            try:
                bots.append(self._load(name))
            except StoreError as error:
                self.problems.append(f"{name}: {error}")
        bots.sort(key=lambda bot: (bot.created, bot.id))
        return bots

    def get(self, bot_id: str) -> Bot:
        """The bot; KeyError when there is no such bot, StoreError when its settings.json is damaged."""
        home = self._home(bot_id)
        if not (home / "settings.json").is_file():
            raise KeyError(bot_id)
        return self._load(bot_id)

    def _load(self, bot_id: str) -> Bot:
        path = self.root() / bot_id / "settings.json"
        try:
            raw = json.loads(path.read_bytes().decode("utf-8"))
        except FileNotFoundError:
            raise StoreError("settings.json is missing; this folder is not a bot.") from None
        except (OSError, ValueError) as error:
            raise StoreError(f"settings.json cannot be read ({error}). Fix or remove the file.") from None
        if not isinstance(raw, dict):
            raise StoreError("settings.json is not an object. Fix or remove the file.")
        bot, notes = _validate(raw)
        if bot.id != bot_id:
            raise StoreError(f"settings.json names the bot '{bot.id}' but the folder is '{bot_id}'.")
        self.problems.extend(f"{bot_id}: {note}" for note in notes)
        bot.root = self._root
        return bot

    def create(self, name: str, instructions: str, engine: str, *,
               model: str | None = None, effort: str | None = None) -> Bot:
        """A new bot: its folder (the slug of the name, "-2", "-3"... on a collision), BOT.md word for word (even
        empty), an empty MEMORY.md, and the engine's default settings (its first permission level, memories off).
        An explicit model/effort is validated before creating the folder and included in the first settings write."""
        name = _check_name(name)
        if engine not in ENGINES:
            raise StoreError(f"The engine '{engine}' is not one of {', '.join(ENGINES)}.")
        if not isinstance(instructions, str):
            raise StoreError("The instructions must be text.")
        self._check_size("instructions", instructions)
        model = _check_text(model, "model", optional=True)
        effort = _check_text(effort, "effort", optional=True)
        root = self.root()
        _folder(root)
        base = _slug(name)
        bot_id, home = base, root / base
        for n in itertools.count(2):
            try:
                home.mkdir(mode=0o700)
                break
            except FileExistsError:
                suffix = f"-{n}"
                bot_id = base[:40 - len(suffix)].rstrip("-") + suffix
                home = root / bot_id
        for sub in ("work", "skills", ".versions", ".state"):
            (home / sub).mkdir(mode=0o700)
        (home / "files").mkdir(mode=0o700)
        os.chmod(home / "files", 0o555)
        with self._locked(home):
            self._write_text(home, "BOT.md", instructions)
            self._write_text(home, "MEMORY.md", "")
        bot = Bot(id=bot_id, name=name, engine=engine, model=model, effort=effort, permission=PERMISSIONS[engine][0],
                  created=_now().isoformat(timespec="seconds"), root=self._root)
        return self.save_settings(bot)

    def save_settings(self, bot: Bot) -> Bot:
        """Validate and write settings.json atomically; the validated bot comes back. KeyError without a folder."""
        data = _settings_json(bot)
        if not data["created"]:
            data["created"] = _now().isoformat(timespec="seconds")
        clean, _ = _validate(data)
        home = self._home(clean.id)
        if not home.is_dir():
            raise KeyError(clean.id)
        clean.root = self._root
        atomic_write(home / "settings.json", json.dumps(_settings_json(clean), indent=2, ensure_ascii=False) + "\n")
        return clean

    def delete(self, bot_id: str) -> None:
        """Move the bot's folder to <root>/.trash/<id>-<stamp>. Nothing is removed."""
        home = self._home(bot_id)
        if not home.is_dir():
            raise KeyError(bot_id)
        trash = self.root() / ".trash"
        _folder(trash)
        os.rename(home, trash / f"{bot_id}-{_stamp()}")

    def duplicate(self, bot_id: str, name: str) -> Bot:
        """A new bot with this one's BOT.md, MEMORY.md, files/, skills/ and settings; not its work/, .state/ or the
        CLI resume ids, which belong to the original's sessions. As every new bot, the copy starts at the engine's
        first permission level with memories off (the spec's rules for new bots), whatever the original has."""
        source = self.get(bot_id)
        src = self._home(source.id)
        copy = self.create(name, self.read(source, "instructions"), source.engine)
        dst = self._home(copy.id)
        with self._locked(dst):
            self._write_text(dst, "MEMORY.md", self.read(source, "memory"))
        with self._writable(dst / "files"):
            for entry in self._regular_files(src / "files"):
                _atomic_bytes(dst / "files" / entry.name, Path(entry.path).read_bytes(), 0o444)
        _copy_tree(src / "skills", dst / "skills")
        copy.label, copy.model, copy.effort = source.label, source.model, source.effort
        copy.picture, copy.notify, copy.apps = source.picture, source.notify, list(source.apps)
        return self.save_settings(copy)

    # -- the two texts ------------------------------------------------------------------------------------------------

    def read(self, bot: Bot, file: TextFile) -> str:
        return _read_text(self._home(bot.id) / _text_file(file))

    def save(self, bot: Bot, file: TextFile, text: str) -> None:
        """Write the text: the text on disk before it becomes a version first (when it differs), then the atomic write,
        the hash record, and the trim to VERSIONS_KEPT. Over the size cap: StoreError, nothing written."""
        _text_file(file)
        if not isinstance(text, str):
            raise StoreError(f"{_LABELS[file]} must be text.")
        home = self._home(bot.id)
        with self._locked(home):
            self._save(home, file, text)

    def versions(self, bot: Bot, file: TextFile) -> list[dict]:
        """[{"at": "Today, 9:20 AM", "stamp": "<id>", "text": ...}], newest first."""
        name = _text_file(file)
        home = self._home(bot.id)
        with self._locked(home):
            return self._versions(home, name)

    def restore(self, bot: Bot, file: TextFile, stamp: str) -> None:
        """Save that version's text as the current one; the current text becomes a version."""
        _text_file(file)
        if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
            raise _gone()
        home = self._home(bot.id)
        with self._locked(home):
            self._restore(home, file, stamp)

    def undo(self, bot: Bot, file: TextFile) -> None:
        """Restore the newest version."""
        name = _text_file(file)
        home = self._home(bot.id)
        with self._locked(home):
            versions = self._versions(home, name)
            if not versions:
                raise StoreError(f"There is no earlier version of {_LABELS[file].lower()} to go back to.")
            self._restore(home, file, versions[0]["stamp"])

    def saved_label(self, bot: Bot, file: TextFile) -> str:
        """"Saved just now", "Saved 2 min ago", "Saved yesterday"...; "Empty" when the text is blank."""
        name = _text_file(file)
        home = self._home(bot.id)
        if not _read_text(home / name).strip():
            return "Empty"
        record = self._records(home).get(name)
        try:
            at = datetime.fromisoformat(record["at"])
        except (TypeError, KeyError, ValueError):
            at = datetime.fromtimestamp((home / name).stat().st_mtime, timezone.utc)   # an older folder: the file's own time
        return _saved_label(at, _now())

    def append_memory_line(self, bot: Bot, line: str) -> str:
        """Append one "- <line>" to MEMORY.md (a version is kept); the line as written comes back."""
        if not isinstance(line, str) or "\n" in line or "\r" in line:
            raise StoreError("A memory line is one line of text.")
        line = line.strip()
        if not line:
            raise StoreError("A memory line needs some text.")
        if len(line) > MEMORY_LINE_MAX:
            raise StoreError(f"A memory line can hold up to {MEMORY_LINE_MAX} characters; this one has {len(line)}. Shorten it.")
        written = f"- {line}"
        home = self._home(bot.id)
        with self._locked(home):
            self._memory_settled(home)
            current = _read_text(home / "MEMORY.md")
            glue = "" if not current or current.endswith("\n") else "\n"
            self._save(home, "memory", f"{current}{glue}{written}\n")
        return written

    def remove_memory_line(self, bot: Bot, line: str) -> bool:
        """Remove the first line that is exactly "- <line>" (a version is kept). False when there is none."""
        home = self._home(bot.id)
        target = f"- {line}"
        with self._locked(home):
            self._memory_settled(home)
            lines = _read_text(home / "MEMORY.md").split("\n")
            if target not in lines:
                return False
            del lines[lines.index(target)]
            self._save(home, "memory", "\n".join(lines))
        return True

    # -- Keep / Revert (plan D9: a BOT.md changed any other way stops the bot) -----------------------------------------

    def changed_outside(self, bot: Bot, file: TextFile) -> dict | None:
        """None when the file's bytes hash to what the store last wrote (or no record exists yet: an older folder,
        recorded at its next save); else the change: {"file", "diff" (unified, DIFF_LINES at most), "current", "saved"}."""
        name = _text_file(file)
        home = self._home(bot.id)
        with self._locked(home):
            found = self._outside(home, name)
        if found is None:
            return None
        current, saved = found[0].decode("utf-8", "replace"), found[1]
        diff = difflib.unified_diff(saved.splitlines(), current.splitlines(), fromfile=f"{name} (saved in Bots)",
                                    tofile=f"{name} (on disk now)", lineterm="")
        return {"file": name, "diff": "\n".join(itertools.islice(diff, DIFF_LINES)), "current": current, "saved": saved}

    def keep_outside(self, bot: Bot, file: TextFile) -> None:
        """Adopt the outside change: the text the store knew becomes a version, the record takes the file as it is."""
        name = _text_file(file)
        home = self._home(bot.id)
        with self._locked(home):
            found = self._outside(home, name)
            if found is None:
                return
            data, saved = found
            self._version(home, name, saved)
            self._record(home, name, data.decode("utf-8", "replace"), data)
            self._trim(home, name)

    def revert_outside(self, bot: Bot, file: TextFile) -> None:
        """Write the text the store knew back; the outside text is kept as a version first."""
        name = _text_file(file)
        home = self._home(bot.id)
        with self._locked(home):
            found = self._outside(home, name)
            if found is None:
                return
            data, saved = found
            self._version(home, name, data.decode("utf-8", "replace"))
            self._write_text(home, name, saved)
            self._trim(home, name)

    def _memory_settled(self, home: Path) -> None:
        """StoreError while MEMORY.md has a pending outside change: a memory line must not overwrite the only copy of
        the text Bots last saved, which Revert needs. The lock is held."""
        if self._outside(home, "MEMORY.md") is not None:
            raise StoreError("Memory was changed outside Bots. Choose Keep or Revert on the Bots page first.")

    def _outside(self, home: Path, name: str) -> tuple[bytes, str] | None:
        """(the bytes on disk, the text the store last wrote) when they differ by hash; None otherwise."""
        record = self._records(home).get(name)
        if not isinstance(record, dict) or not isinstance(record.get("sha256"), str):
            return None
        try:
            data = (home / name).read_bytes()
        except FileNotFoundError:
            data = b""
        if _sha(data) == record["sha256"]:
            return None
        saved = record.get("text")
        return (data, saved if isinstance(saved, str) else "")

    # -- files/ (read-only to the bot on disk) ---------------------------------------------------------------------------

    def files(self, bot: Bot) -> list[dict]:
        """[{"name", "size": "18 KB"}] by name; regular files only, a symlink is neither listed nor followed."""
        folder = self._home(bot.id) / "files"
        return sorted(({"name": entry.name, "size": _size(entry.stat(follow_symlinks=False).st_size)}
                       for entry in self._regular_files(folder)), key=lambda item: item["name"])

    def add_file(self, bot: Bot, name: str, data: bytes) -> dict:
        """Write (or replace) files/<name>, 0o444, in a folder that is 0o555 again afterwards."""
        name = _check_file_name(name)
        if not isinstance(data, (bytes, bytearray)):
            raise StoreError("The file's content must be bytes.")
        if len(data) > FILE_MAX:
            raise StoreError(f"A file can be up to 50 MiB; this one is {len(data) / (1024 * 1024):.1f} MiB.")
        folder = self._home(bot.id) / "files"
        _folder(folder)
        with self._writable(folder):
            _atomic_bytes(folder / name, bytes(data), 0o444)
        return {"name": name, "size": _size(len(data))}

    def remove_file(self, bot: Bot, name: str) -> None:
        name = _check_file_name(name)
        folder = self._home(bot.id) / "files"
        path = folder / name
        if not path.is_symlink() and not path.is_file():
            raise StoreError(f"There is no file named '{name}' in files/.")
        with self._writable(folder):
            os.unlink(path)

    @staticmethod
    @contextlib.contextmanager
    def _writable(folder: Path) -> Iterator[None]:
        """files/ opened to 0o755 for the store's own write, and 0o555 again whatever happens."""
        os.chmod(folder, 0o755)
        try:
            yield
        finally:
            os.chmod(folder, 0o555)

    @staticmethod
    def _regular_files(folder: Path) -> list[os.DirEntry]:
        if not folder.is_dir():
            return []
        with os.scandir(folder) as entries:
            return [e for e in entries if e.is_file(follow_symlinks=False) and not e.name.startswith(".")]

    # -- the private root and the child's environment (plan section 5) --------------------------------------------------

    # -- inside the folder (the bot's lock is held in everything below that touches a text, a version or the record) ---

    @staticmethod
    @contextlib.contextmanager
    def _locked(home: Path) -> Iterator[None]:
        """The bot's lock, <home>/.state/lock (flock, released with the descriptor, so also when a process dies): the
        runner and the bot's own session (A4's memory save) take turns, so a check never lands between a text's replace
        and its record, and no line or record is lost. KeyError for a folder that is gone: nothing is recreated."""
        if not home.is_dir():
            raise KeyError(home.name)
        (home / ".state").mkdir(mode=0o700, exist_ok=True)
        fd = os.open(home / ".state" / "lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("This bot's files are locked by another process; try again in a moment.") from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _check_size(file: str, text: str) -> None:
        limit = _LIMITS[file]
        if len(text) > limit:
            raise StoreError(f"{_LABELS[file]} can hold up to {limit:,} characters; this text has {len(text):,}. "
                             "Shorten it and save again.")

    def _save(self, home: Path, file: TextFile, text: str) -> None:
        """save() under the lock. Over the size cap: StoreError, nothing written. A pending outside change first keeps
        the text Bots last saved as a version (it exists only in the record, and Revert would need it), then the text
        on disk becomes a version when it differs, then the atomic write, its record and the trim."""
        name = _FILES[file]
        self._check_size(file, text)
        pending = self._outside(home, name)
        if pending is not None:
            self._version(home, name, pending[1])
        old = _read_text(home / name)
        if old != text:
            self._version(home, name, old)
        self._write_text(home, name, text)
        self._trim(home, name)

    def _versions(self, home: Path, name: str) -> list[dict]:
        now = _now()
        out = []
        for entry in self._regular_files(home / ".versions"):
            stamp = entry.name[len(name) + 1:]
            if entry.name.startswith(name + ".") and _STAMP.fullmatch(stamp):
                out.append({"at": _version_label(_stamp_time(stamp), now), "stamp": stamp,
                            "text": _read_text(Path(entry.path))})
        out.sort(key=lambda version: version["stamp"], reverse=True)
        return out

    def _restore(self, home: Path, file: TextFile, stamp: str) -> None:
        try:
            text = (home / ".versions" / f"{_FILES[file]}.{stamp}").read_bytes().decode("utf-8", "replace")
        except FileNotFoundError:
            raise _gone() from None
        self._save(home, file, text)

    def _write_text(self, home: Path, name: str, text: str) -> None:
        """The atomic write of BOT.md or MEMORY.md, then its record."""
        atomic_write(home / name, text)
        self._record(home, name, text)

    @staticmethod
    def _records(home: Path) -> dict:
        try:
            records = json.loads((home / ".state" / "saved.json").read_bytes().decode("utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise StoreError("saved.json cannot be read; restore the bot's save record before editing its files.") from exc
        if not isinstance(records, dict):
            raise StoreError("saved.json is damaged; restore the bot's save record before editing its files.")
        return records

    def _record(self, home: Path, name: str, text: str, data: bytes | None = None) -> None:
        """Note what the store wrote (its sha256, the time and the text itself, which Revert needs)."""
        records = self._records(home)
        records[name] = {"sha256": _sha(text.encode("utf-8") if data is None else data),
                         "at": _now().isoformat(timespec="seconds"), "text": text}
        _folder(home / ".state")
        atomic_write(home / ".state" / "saved.json", json.dumps(records, ensure_ascii=False) + "\n")

    @staticmethod
    def _version(home: Path, name: str, text: str) -> None:
        folder = home / ".versions"
        _folder(folder)
        stamp = _stamp()
        path = folder / f"{name}.{stamp}"
        for n in itertools.count(2):          # the same microsecond twice (a coarse clock): a suffix, never a lost version
            if not path.exists():
                break
            path = folder / f"{name}.{stamp}-{n}"
        atomic_write(path, text)

    def _trim(self, home: Path, name: str) -> None:
        stamps = sorted(entry.name for entry in self._regular_files(home / ".versions")
                        if entry.name.startswith(name + ".") and _STAMP.fullmatch(entry.name[len(name) + 1:]))
        for old in stamps[:-VERSIONS_KEPT]:   # empty whenever VERSIONS_KEPT or fewer exist
            os.unlink(home / ".versions" / old)


def _copy_tree(src: Path, dst: Path) -> None:
    """Regular files and folders of `src` into `dst` (0600 / 0700); symlinks are skipped, never followed."""
    if not src.is_dir():
        return
    _folder(dst)
    with os.scandir(src) as entries:
        for entry in list(entries):
            if entry.is_dir(follow_symlinks=False):
                _copy_tree(Path(entry.path), dst / entry.name)
            elif entry.is_file(follow_symlinks=False):
                _atomic_bytes(dst / entry.name, Path(entry.path).read_bytes(), 0o600)
