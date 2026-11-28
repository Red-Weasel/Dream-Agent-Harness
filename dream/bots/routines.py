"""Routines, the data side (DREAM-300, A7): a bot's schedules in their own time zones, what is due and next,
claim-before-run under the bots' own lock, and the run records the Routines tab shows.

    <home>/routines.json                            {"version": 1, "routines": [<Routine>, ...]}
    <home>/.state/runs/<routine id>/<stamp>.json    one record per run; the newest RUNS_KEPT are kept
    <root>/.routines.lock                           paths.routines_lock() (flock): every change to a routines.json
                                                    and every claim happens under it, so two runners (one per window)
                                                    never run one slot twice, and a routine saved after a claim is
                                                    never run from the stale copy

The schedule is Sleepwalk's (dream/sleepwalk/schedule.py, unchanged): a trigger of the same shape evaluated at the
routine's own moment, datetime.now(ZoneInfo(routine.tz)), so its zone and DST rules apply. Only the newest unhandled
slot counts, and a missed one runs once (plan D11). A routine a bot creates arrives paused. Files are 0600, folders
0700, every write atomic; nothing outside <home> and the lock file is written, and nothing is recreated for a bot whose
folder is gone.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterator
from zoneinfo import ZoneInfo

from ..core.run_state import atomic_write
from ..sleepwalk import schedule
from . import paths
# A1's stamp format and display labels, shared (not copied) so a run's "Today, 7:30 AM" and its stamp can never drift
# from a version's; a rename in store.py fails here at import, not silently in the page.
from .store import STAMP_FORMAT, _MONTHS, _WEEKDAYS, _clock, _version_label as _label

EVERY = ("day", "weekdays", "week", "month", "hours")
BY = ("owner", "bot")
NAME_MAX = 60
INSTRUCTION_MAX = 4000
RUNS_KEPT = 20
LOCK_WAIT_S = 5                          # longer than any claim or save takes: the other process is stuck, not busy
_ID = re.compile(r"^[0-9a-f]{12}\Z")
_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]\Z")


@dataclass
class Routine:
    """One entry of routines.json. `days` (0 Monday to 6 Sunday) belongs to "week", `day` (1 to 31; 31 is the month's
    last day) to "month", `n` and `from_day` to "hours" (one series anchored at `at` on that day, running on across
    midnight). `last_slot` is the newest slot handled, or the moment the schedule started from."""
    id: str
    name: str
    instruction: str
    every: str
    at: str
    tz: str
    days: list[int] | None = None
    day: int | None = None
    n: int | None = None
    from_day: str | None = None
    on: bool = True
    created: str = ""                   # ISO seconds in the routine's zone
    last_slot: str | None = None
    by: str = "owner"                   # "bot": the bot made it, so it arrived paused


def _moment(zone: ZoneInfo, now: datetime | None) -> datetime:
    """`now` (None for the clock) in the routine's zone."""
    return (now or datetime.now(timezone.utc)).astimezone(zone)


def validate(raw: dict, *, now: datetime | None = None) -> dict:
    """The routine's own fields, checked by Sleepwalk's trigger rules plus a time zone; a ValueError says what to fix.
    `now` only matters for an hourly routine without a start day, whose series starts today in its zone."""
    if not isinstance(raw, dict):
        raise ValueError("Expected a routine")
    name = raw.get("name").strip() if isinstance(raw.get("name"), str) else ""
    if not name or len(name) > NAME_MAX or not name.isprintable():
        raise ValueError(f"Give the routine a name of up to {NAME_MAX} characters")
    instruction = raw.get("instruction") or ""                     # empty for a routine just made (routine-new)
    if not isinstance(instruction, str) or len(instruction) > INSTRUCTION_MAX:
        raise ValueError(f"The instruction can hold up to {INSTRUCTION_MAX:,} characters")
    if raw.get("every") not in EVERY:
        raise ValueError("Choose how often: day, weekdays, week, month or hours")
    if not isinstance(raw.get("at"), str) or not _TIME.match(raw["at"]):
        raise ValueError("Enter the time as HH:MM, such as 07:30")
    try:
        zone = ZoneInfo(raw.get("tz"))
    except (TypeError, ValueError, KeyError):                      # ZoneInfoNotFoundError is a KeyError
        raise ValueError("Choose a time zone such as America/Chicago") from None
    out = {"name": name, "instruction": instruction.strip(), "every": raw["every"], "at": raw["at"], "tz": raw["tz"]}
    if raw["every"] == "week":
        days = raw.get("days")
        if not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days):
            raise ValueError("Choose at least one day of the week (0 is Monday, 6 is Sunday)")
        out["days"] = sorted(set(days))
    if raw["every"] == "month":
        if type(raw.get("day")) is not int or not 1 <= raw["day"] <= 31:
            raise ValueError("Choose a day of the month from 1 to 31")
        out["day"] = raw["day"]
    if raw["every"] == "hours":
        if type(raw.get("n")) is not int or not 1 <= raw["n"] <= 24:
            raise ValueError("Choose how many hours between runs, from 1 to 24")
        out["n"] = raw["n"]
        try:
            out["from_day"] = date.fromisoformat(raw.get("from_day") or _moment(zone, now).date().isoformat()).isoformat()
        except (TypeError, ValueError):
            raise ValueError("The start day must be a date such as 2026-10-16") from None
    return out


def _load(raw) -> Routine:
    """A routines.json entry as a Routine; ValueError for a damaged one."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not _ID.match(raw["id"]):
        raise ValueError("id")
    fields = validate(raw)
    on, by, created, last_slot = raw.get("on"), raw.get("by"), raw.get("created"), raw.get("last_slot")
    if type(on) is not bool or by not in BY or not isinstance(created, str) or not (last_slot is None or isinstance(last_slot, str)):
        raise ValueError("fields")
    return Routine(id=raw["id"], **fields, on=on, created=created, last_slot=last_slot, by=by)


def _trigger(r: Routine) -> dict:
    """The routine as a Sleepwalk trigger."""
    extra = {"week": {"days": r.days}, "month": {"day": r.day}, "hours": {"n": r.n, "from": r.from_day}}.get(r.every, {})
    return {"every": r.every, "at": r.at, **extra}


def _due(r: Routine, now: datetime | None) -> tuple[datetime, dict, bool] | None:
    automation = {"triggers": [_trigger(r)], "last_slot": r.last_slot, "created": r.created}
    return schedule.due(automation, _moment(ZoneInfo(r.tz), now), schedule.GRACE)


def _took(record: dict) -> str | None:
    """"12 s", "2 min 5 s", "1 h 3 min"; None without both stamps."""
    try:
        seconds = round((datetime.fromisoformat(record["finished"]) - datetime.fromisoformat(record["started"])).total_seconds())
    except (KeyError, TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    minutes, s = divmod(seconds, 60)
    hours, m = divmod(minutes, 60)
    if hours:
        return f"{hours} h" + (f" {m} min" if m else "")
    if minutes:
        return f"{minutes} min" + (f" {s} s" if s else "")
    return f"{seconds} s"


def _record(path: Path) -> tuple[dict, datetime] | None:
    """A run record and its start; None for a damaged file."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        usable = (isinstance(record, dict) and all(isinstance(record.get(k), str) for k in ("run", "routine", "status", "started"))
                  and type(record.get("ok")) is bool)
        return (record, datetime.fromisoformat(record["started"])) if usable else None
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """paths.routines_lock() held (flock, released with the descriptor, so also when a process dies). A wait longer
    than LOCK_WAIT_S is reported rather than hanging the runner's tick."""
    lock = paths.routines_lock()
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Routines are locked by another Dream process; try again in a moment") from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


class Routines:
    """A bot's routines, <home>/routines.json, and their run records. Every change is a read, edit and atomic write of
    the whole file under the bots' lock; damaged entries are skipped, reported in `problems` and left as they are."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self.file = self.home / "routines.json"
        self.problems: list[str] = []

    # --- the file ---------------------------------------------------------------------------------------------------

    def _read(self) -> tuple[dict | None, list[str]]:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "routines": []}, []
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("routines"), list):
            return None, [f"{self.file} is not a routines file Dream can read; it was left as it is"]
        return data, []

    def _write(self, data: dict) -> None:
        if not self.home.is_dir():
            raise KeyError(self.home.name)
        atomic_write(self.file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")   # mkstemp: created 0600

    def _change(self, edit: Callable[[list], None]) -> None:
        with _locked():
            data, found = self._read()
            if data is None:
                raise ValueError(found[0])
            edit(data["routines"])
            self._write(data)

    @staticmethod
    def _find(entries: list, rid: str) -> tuple[int, Routine]:
        """The entry's index and the Routine it holds; KeyError when it is missing or damaged."""
        for index, raw in enumerate(entries):
            if isinstance(raw, dict) and raw.get("id") == rid:
                try:
                    return index, _load(raw)
                except ValueError:
                    break
        raise KeyError(rid)

    # --- routines ---------------------------------------------------------------------------------------------------

    def list(self) -> list[Routine]:
        data, self.problems = self._read()
        if data is None:
            return []
        out, bad = [], 0
        for raw in data["routines"]:
            try:
                out.append(_load(raw))
            except ValueError:
                bad += 1
        if bad:
            self.problems.append(f"{bad} damaged routine(s) in {self.file} were skipped and left as they are")
        return out

    def get(self, rid: str) -> Routine:
        found = next((r for r in self.list() if r.id == rid), None)
        if found is None:
            raise KeyError(rid)
        return found

    def create(self, raw: dict, *, by: str = "owner", now: datetime | None = None,
               proposal_id: str | None = None) -> Routine:
        """A new routine with a 12-hex id. Its schedule starts now, so no past slot fires; one a bot creates arrives
        paused (the spec's rule, kept here so no caller can skip it)."""
        if by not in BY:
            raise ValueError("A routine is created by the owner or by the bot")
        if proposal_id is not None and (by != "bot" or not isinstance(proposal_id, str) or not _ID.fullmatch(proposal_id)):
            raise ValueError("A generated routine proposal needs a stable id.")
        fields = validate(raw, now=now)
        start = _moment(ZoneInfo(fields["tz"]), now).isoformat(timespec="seconds")
        routine = None

        def edit(entries):
            nonlocal routine
            taken = {e.get("id") for e in entries if isinstance(e, dict)}
            if proposal_id in taken:
                existing = next(e for e in entries if e.get("id") == proposal_id)
                if existing.get("by") != "bot":
                    raise ValueError("That routine id is already in use.")
                routine = _load(existing)
                return
            rid = proposal_id or secrets.token_hex(6)
            while rid in taken:
                rid = secrets.token_hex(6)
            routine = Routine(id=rid, **fields, on=by == "owner", created=start, last_slot=start, by=by)
            entries.append(asdict(routine))
        self._change(edit)
        return routine

    def save(self, rid: str, raw: dict, *, now: datetime | None = None) -> Routine:
        """Replaces the routine's own fields; id, created, by and on stay. An edit starts the schedule from now: no
        earlier slot fires, and a claim made against the old copy comes back None."""
        fields = validate(raw, now=now)
        start = _moment(ZoneInfo(fields["tz"]), now).isoformat(timespec="seconds")
        routine = None

        def edit(entries):
            nonlocal routine
            index, old = self._find(entries, rid)
            routine = Routine(id=rid, **fields, on=old.on, created=old.created, last_slot=start, by=old.by)
            entries[index] = asdict(routine)
        self._change(edit)
        return routine

    def set_on(self, rid: str, on: bool, *, now: datetime | None = None) -> Routine:
        """Turning a routine on starts its schedule from now."""
        routine = None

        def edit(entries):
            nonlocal routine
            index, old = self._find(entries, rid)
            last = _moment(ZoneInfo(old.tz), now).isoformat(timespec="seconds") if on else old.last_slot
            routine = replace(old, on=bool(on), last_slot=last)
            entries[index] = asdict(routine)
        self._change(edit)
        return routine

    def delete(self, rid: str) -> None:
        """Removes the routine; its run records stay under .state/runs/ (nothing is deleted, as the store's rule)."""
        def edit(entries):
            kept = [e for e in entries if not (isinstance(e, dict) and e.get("id") == rid)]
            if len(kept) == len(entries):
                raise KeyError(rid)
            entries[:] = kept
        self._change(edit)

    # --- the schedule -----------------------------------------------------------------------------------------------

    def next_run(self, r: Routine, now: datetime | None = None) -> tuple[datetime | None, str]:
        """The next slot in the routine's zone and its label: "Today, 12:00 PM", a day name within the week
        ("Fri 7:30 AM"), else the date ("Nov 1, 8:00 AM")."""
        moment = _moment(ZoneInfo(r.tz), now)
        slot = schedule.next_slot(_trigger(r), moment)
        if slot is None:
            return None, ""
        ahead = (slot.date() - moment.date()).days
        label = (f"Today, {_clock(slot)}" if ahead == 0 else f"{_WEEKDAYS[slot.weekday()][:3]} {_clock(slot)}" if ahead < 7
                 else f"{_MONTHS[slot.month - 1]} {slot.day}, {_clock(slot)}")
        return slot, label

    def due(self, now: datetime | None = None) -> list[tuple[Routine, datetime, bool]]:
        """(routine, slot, missed) for every routine that is on and has a slot not yet handled. Only the newest slot
        counts, so a long absence gives one catch-up, flagged missed (older than the 10-minute grace), which runs once."""
        out = []
        for r in self.list():
            found = _due(r, now) if r.on else None
            if found is not None:
                out.append((r, found[0], found[2]))
        return out

    def claim(self, rid: str, slot: datetime, *, now: datetime | None = None) -> Routine | None:
        """Marks `slot` handled, once, under the bots' lock, and returns the routine as it is now: None when another
        tick or process claimed it, or when it was turned off or saved since (both move last_slot), so a stale copy
        is never run."""
        claimed = None

        def edit(entries):
            nonlocal claimed
            try:
                index, r = self._find(entries, rid)
            except KeyError:
                return
            found = _due(r, now) if r.on else None
            if found is not None and found[0].astimezone(timezone.utc) == slot.astimezone(timezone.utc):
                claimed = replace(r, last_slot=slot.isoformat())
                entries[index] = asdict(claimed)
        self._change(edit)
        return claimed

    # --- run records ------------------------------------------------------------------------------------------------

    def _runs_folder(self, rid: str) -> Path:
        if not _ID.match(rid or ""):
            raise KeyError(rid)
        if not self.home.is_dir():
            raise KeyError(self.home.name)
        return self.home / ".state" / "runs" / rid

    def add_run(self, rid: str, *, status: str, ok: bool, started: datetime, finished: datetime | None, label: str,
                note: str = "", message_id: str | None = None) -> dict:
        """Writes .state/runs/<rid>/<stamp>.json and keeps the newest RUNS_KEPT records (the oldest files are removed).
        `message_id` is the chat line the run posted, for the page's "View in chat"."""
        folder = self._runs_folder(rid)
        record = {"run": "", "routine": rid, "label": label, "status": status, "ok": bool(ok), "started": started.isoformat(),
                  "finished": finished.isoformat() if finished else None, "note": note, "message": message_id}
        with _locked():
            for level in (self.home / ".state", self.home / ".state" / "runs", folder):
                level.mkdir(mode=0o700, exist_ok=True)
            stamp = base = started.astimezone(timezone.utc).strftime(STAMP_FORMAT)
            n = 1
            while (folder / f"{stamp}.json").exists():            # two runs in one microsecond: -2, -3, ...
                n += 1
                stamp = f"{base}-{n}"
            record["run"] = stamp
            atomic_write(folder / f"{stamp}.json", json.dumps(record, indent=2, ensure_ascii=False) + "\n")
            for old in sorted(folder.glob("*.json"), key=lambda p: p.stem)[:-RUNS_KEPT]:
                old.unlink(missing_ok=True)
        return record

    def runs(self, rid: str, now: datetime | None = None) -> list[dict]:
        """The routine's run rows, newest first: at (the page's "Today, 7:30 AM"), status, ok, label, note, took and
        message. A damaged record is skipped."""
        folder = self._runs_folder(rid)
        moment = now or datetime.now(timezone.utc)
        rows = []
        for path in sorted(folder.glob("*.json"), key=lambda p: p.stem, reverse=True):
            found = _record(path)
            if found is not None:
                record, started = found
                rows.append({"run": record["run"], "at": _label(started, moment), "status": record["status"], "ok": record["ok"],
                             "label": record.get("label", ""), "note": record.get("note", ""), "took": _took(record),
                             "message": record.get("message")})
        return rows

    def to_page(self, r: Routine, now: datetime | None = None) -> dict:
        """The page's routine shape (dream/bots/static/bots-sample.js)."""
        return {"id": r.id, "name": r.name, "every": r.every, "days": list(r.days or []), "day": r.day, "n": r.n, "at": r.at,
                "tz": r.tz, "on": r.on, "next": self.next_run(r, now)[1] or None, "instruction": r.instruction,
                "runs": self.runs(r.id, now)}
