"""Routines, the data side (DREAM-300, A7): per-bot schedules in their own time zones, what is due and next,
claim-before-run under the bots' own lock, and the run records the Routines tab shows.

Time is frozen by passing now=; nothing sleeps, starts a process or a model, and the bots root is this test's tmp_path
(the _isolate_bots fixture)."""
import fcntl
import json
import os
import re
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import dream.config as config
from dream.bots import paths, routines
from dream.bots.routines import EVERY, INSTRUCTION_MAX, NAME_MAX, RUNS_KEPT, Routines, validate
from dream.bots.store import BotStore

CHI = ZoneInfo("America/Chicago")
UTC = timezone.utc


def chi(*args):
    return datetime(*args, tzinfo=CHI)


def daily(at="07:30", tz="America/Chicago", **extra):
    return {"name": "Morning brief", "instruction": "Say what changed.", "every": "day", "at": at, "tz": tz, **extra}


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def only(found, routine):
    return [(slot, missed) for r, slot, missed in found if r.id == routine.id]


@pytest.fixture
def home():
    return BotStore().create("Scout", "# Scout\n", "claude").home()


@pytest.fixture
def chicago_clock(monkeypatch):
    """The system's local zone, which run labels ("Today, 7:30 AM") are written in, pinned for the test."""
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_validate_triggers_and_tz():
    assert EVERY == ("day", "weekdays", "week", "month", "hours")
    assert validate(daily()) == {"name": "Morning brief", "instruction": "Say what changed.", "every": "day", "at": "07:30",
                                 "tz": "America/Chicago"}
    stripped = validate(daily(every="weekdays", name="  Brief  ", instruction=""))   # a new routine's instruction is empty
    assert stripped["name"] == "Brief" and stripped["instruction"] == "" and "days" not in stripped
    assert validate(daily(every="week", days=[4, 0, 4]))["days"] == [0, 4]
    assert validate(daily(every="month", day=31))["day"] == 31
    hours = validate(daily(every="hours", n=3), now=chi(2026, 10, 15, 23, 30))
    assert hours["n"] == 3 and hours["from_day"] == "2026-10-15"                  # today in the routine's own zone
    assert validate(daily(every="hours", n=3, tz="UTC"), now=chi(2026, 10, 15, 23, 30))["from_day"] == "2026-10-16"
    assert validate(daily(every="hours", n=3, from_day="2026-10-01"))["from_day"] == "2026-10-01"
    time_message = "Enter the time as HH:MM, such as 07:30"
    zone_message = "Choose a time zone such as America/Chicago"
    days_message = "Choose at least one day of the week (0 is Monday, 6 is Sunday)"
    for raw, message in [
        (daily(at="25:00"), time_message), (daily(at="7:30"), time_message), (daily(at="07:30\n"), time_message),
        (daily(at=None), time_message),
        (daily(tz="Mars/Olympus"), zone_message), (daily(tz="/etc/localtime"), zone_message), (daily(tz=""), zone_message),
        (daily(tz=None), zone_message), (daily(tz=".."), zone_message),
        (daily(every="week"), days_message), (daily(every="week", days=[]), days_message),
        (daily(every="week", days=[7]), days_message), (daily(every="week", days=[True]), days_message),
        (daily(every="month"), "Choose a day of the month from 1 to 31"),
        (daily(every="month", day=0), "Choose a day of the month from 1 to 31"),
        (daily(every="hours", n=25), "Choose how many hours between runs, from 1 to 24"),
        (daily(every="hours", n="3"), "Choose how many hours between runs, from 1 to 24"),
        (daily(every="hours", n=2, from_day="soon"), "The start day must be a date such as 2026-10-16"),
        (daily(every="yearly"), "Choose how often: day, weekdays, week, month or hours"),
        (daily(name=""), f"Give the routine a name of up to {NAME_MAX} characters"),
        (daily(name="x" * (NAME_MAX + 1)), f"Give the routine a name of up to {NAME_MAX} characters"),
        (daily(name="two\nlines"), f"Give the routine a name of up to {NAME_MAX} characters"),
        (daily(instruction="x" * (INSTRUCTION_MAX + 1)), f"The instruction can hold up to {INSTRUCTION_MAX:,} characters"),
        (daily(instruction=["no"]), f"The instruction can hold up to {INSTRUCTION_MAX:,} characters"),
        ("nope", "Expected a routine"),
    ]:
        with pytest.raises(ValueError) as caught:
            validate(raw)
        assert str(caught.value) == message, raw


def test_due_in_the_routines_zone_and_dst(home):
    rs = Routines(home)
    started = chi(2026, 3, 7, 8, 0)                                   # the day before spring forward, CST
    chicago, utc = rs.create(daily(), now=started), rs.create(daily(tz="UTC"), now=started)
    now = chi(2026, 3, 8, 7, 31)                                      # the spring-forward morning, CDT
    found = {r.id: (slot, missed) for r, slot, missed in rs.due(now=now)}
    assert found[chicago.id] == (chi(2026, 3, 8, 7, 30), False)
    assert str(found[chicago.id][0].tzinfo) == "America/Chicago" and found[chicago.id][0].utcoffset() == timedelta(hours=-5)
    # The same wall time in UTC is another instant, five hours earlier (02:30 CDT), so by 07:31 CDT it was missed.
    assert found[utc.id] == (datetime(2026, 3, 8, 7, 30, tzinfo=UTC), True)
    assert found[chicago.id][0].astimezone(UTC) - found[utc.id][0].astimezone(UTC) == timedelta(hours=5)
    # 02:30 does not exist on 2026-03-08 in Chicago: the slot is 03:30 CDT, the same instant an hour later on the clock, once.
    skipped = rs.create(daily(at="02:30"), now=chi(2026, 3, 7, 3, 0))
    (slot, missed), = only(rs.due(now=chi(2026, 3, 8, 3, 31)), skipped)
    assert slot.astimezone(UTC) == datetime(2026, 3, 8, 8, 30, tzinfo=UTC) and (slot.hour, slot.minute) == (3, 30) and not missed
    assert rs.claim(skipped.id, slot, now=chi(2026, 3, 8, 3, 31)) is not None
    assert only(rs.due(now=chi(2026, 3, 8, 23, 0)), skipped) == []
    assert rs.next_run(rs.get(skipped.id), now=chi(2026, 3, 8, 23, 0))[0] == chi(2026, 3, 9, 2, 30)
    # 01:30 happens twice on 2026-11-01: the first (CDT) is the slot, and the second pass does not fire it again.
    fall = rs.create(daily(at="01:30"), now=chi(2026, 10, 31, 2, 0))
    second_pass = datetime(2026, 11, 1, 7, 45, tzinfo=UTC).astimezone(CHI)      # 01:45 CST
    (slot, missed), = only(rs.due(now=second_pass), fall)
    assert slot.astimezone(UTC) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC) and missed
    assert rs.claim(fall.id, slot, now=second_pass) is not None
    assert only(rs.due(now=second_pass), fall) == [] and only(rs.due(now=chi(2026, 11, 1, 2, 0)), fall) == []
    # A 25-hour day across the change still fires its 07:00 once.
    across = rs.create(daily(at="07:00"), now=chi(2026, 10, 31, 7, 30))
    (slot, missed), = only(rs.due(now=chi(2026, 11, 1, 7, 1)), across)
    assert slot.astimezone(UTC) == datetime(2026, 11, 1, 13, 0, tzinfo=UTC) and not missed
    # The next run, in the routine's zone: a day name within the week, the date from a week out, "Today" on the day.
    thursday = chi(2026, 10, 15, 12, 0)
    assert rs.next_run(rs.create(daily(every="weekdays"), now=thursday), now=thursday) == (chi(2026, 10, 16, 7, 30), "Fri 7:30 AM")
    assert rs.next_run(rs.create(daily(every="month", day=1, at="08:00"), now=thursday), now=thursday) == (chi(2026, 11, 1, 8, 0), "Nov 1, 8:00 AM")
    noon = rs.create(daily(at="12:00"), now=chi(2026, 10, 15, 11, 59))
    assert rs.next_run(noon, now=chi(2026, 10, 15, 11, 59)) == (chi(2026, 10, 15, 12, 0), "Today, 12:00 PM")
    assert rs.next_run(rs.create(daily(every="week", days=[3], at="07:00"), now=thursday), now=thursday)[1] == "Oct 22, 7:00 AM"
    assert rs.next_run(rs.create(daily(at="12:00", tz="UTC"), now=thursday), now=thursday)[1] == "Fri 12:00 PM"
    hourly = rs.create(daily(every="hours", n=5, at="07:00"), now=chi(2026, 10, 15, 7, 0))
    assert hourly.from_day == "2026-10-15" and rs.next_run(hourly, now=chi(2026, 10, 15, 23, 0))[1] == "Fri 3:00 AM"   # the series runs on


def test_missed_slot_fires_once(home):
    rs = Routines(home)
    r = rs.create(daily(), now=chi(2026, 10, 12, 8, 0))
    now = chi(2026, 10, 15, 12, 0)
    assert rs.due(now=now) == [(r, chi(2026, 10, 15, 7, 30), True)]      # three slots unhandled: the newest, once
    claimed = rs.claim(r.id, chi(2026, 10, 15, 7, 30), now=now)
    assert claimed.last_slot == "2026-10-15T07:30:00-05:00" and rs.get(r.id) == claimed
    assert rs.due(now=now) == [] and rs.due(now=chi(2026, 10, 15, 23, 59)) == []
    assert rs.due(now=chi(2026, 10, 16, 7, 31)) == [(claimed, chi(2026, 10, 16, 7, 30), False)]
    assert rs.due(now=chi(2026, 10, 16, 7, 29)) == []


def test_claim_is_idempotent_and_respects_off_and_edits(home):
    rs = Routines(home)
    created = chi(2026, 10, 14, 8, 0)
    now = chi(2026, 10, 15, 7, 35)
    r = rs.create(daily(), now=created)
    (slot, _), = only(rs.due(now=now), r)
    assert rs.claim(r.id, slot, now=now).last_slot == slot.isoformat()
    assert rs.claim(r.id, slot, now=now) is None                                # a second tick or window: nothing
    assert rs.claim(r.id, chi(2026, 10, 14, 7, 30), now=now) is None            # a slot that is not the due one
    # Turned off between due and claim; turning on starts the schedule from now.
    second = rs.create(daily(name="Second"), now=created)
    (slot, _), = only(rs.due(now=now), second)
    assert rs.set_on(second.id, False).on is False
    assert rs.claim(second.id, slot, now=now) is None and rs.due(now=now) == []
    on = rs.set_on(second.id, True, now=now)
    assert on.on is True and on.last_slot == now.isoformat() and rs.due(now=now) == []
    # Saved between due and claim: the saved routine keeps its id, created and on, and its schedule starts from now.
    third = rs.create(daily(name="Third"), now=created)
    (slot, _), = only(rs.due(now=now), third)
    saved = rs.save(third.id, daily(name="Third, renamed", every="week", days=[4], at="16:00"), now=now)
    assert (saved.id, saved.created, saved.on, saved.by) == (third.id, third.created, True, "owner")
    assert (saved.name, saved.every, saved.days, saved.at, saved.last_slot) == ("Third, renamed", "week", [4], "16:00", now.isoformat())
    assert rs.claim(third.id, slot, now=now) is None
    assert rs.get(third.id) == saved and [x.id for x in rs.list()] == [r.id, second.id, third.id]
    hourly = rs.save(third.id, daily(name="Third", every="hours", n=3), now=now)
    assert (hourly.from_day, hourly.days, hourly.day) == ("2026-10-15", None, None)
    with pytest.raises(ValueError, match="Enter the time"):
        rs.save(third.id, daily(at="25:00"))
    for call in (lambda: rs.get("nope"), lambda: rs.save("nope", daily()), lambda: rs.set_on("nope", True),
                 lambda: rs.delete("nope")):
        with pytest.raises(KeyError):
            call()
    rs.delete(third.id)
    assert [x.id for x in rs.list()] == [r.id, second.id]
    with pytest.raises(KeyError):
        rs.delete(third.id)


def test_bot_created_routines_arrive_paused(home):
    rs = Routines(home)
    now = chi(2026, 10, 15, 12, 0)
    bot, owner = rs.create(daily(), by="bot", now=now), rs.create(daily(name="Owner's"), now=now)
    assert (bot.on, bot.by, owner.on, owner.by) == (False, "bot", True, "owner")
    assert {r.id: r.on for r in rs.list()} == {bot.id: False, owner.id: True}
    assert all(re.fullmatch(r"[0-9a-f]{12}", r.id) for r in (bot, owner)) and bot.id != owner.id
    assert bot.created == bot.last_slot == "2026-10-15T12:00:00-05:00"
    assert rs.due(now=chi(2026, 10, 16, 7, 31)) == [(owner, chi(2026, 10, 16, 7, 30), False)]   # a paused one never fires
    with pytest.raises(ValueError):
        rs.create(daily(), by="runner")
    data = json.loads((home / "routines.json").read_text(encoding="utf-8"))
    assert [(e["by"], e["on"]) for e in data["routines"]] == [("bot", False), ("owner", True)]


def test_runs_kept_and_display(home, chicago_clock):
    rs = Routines(home)
    now = chi(2026, 10, 15, 12, 0)                                   # a Thursday
    r = rs.create(daily(), now=now)

    def add(started, **extra):
        fields = {"status": "Done", "ok": True, "label": "Scheduled", "finished": started + timedelta(seconds=12), **extra}
        return rs.add_run(r.id, started=started, **fields)

    record = add(chi(2026, 10, 3, 7, 30))
    assert set(record) == {"run", "routine", "label", "status", "ok", "started", "finished", "note", "message"}
    assert (record["routine"], record["started"], record["note"], record["message"]) == (r.id, "2026-10-03T07:30:00-05:00", "", None)
    add(chi(2026, 10, 12, 7, 30), status="Stopped, it needed you", ok=False, note="An approval expired")
    add(chi(2026, 10, 14, 7, 30), status="Stopped, no model loaded", ok=False)
    folder = home / ".state" / "runs" / r.id
    assert mode(folder) == 0o700 and all(mode(p) == 0o600 for p in folder.iterdir()) and mode(home / "routines.json") == 0o600
    rows = rs.runs(r.id, now=now)
    assert [(x["at"], x["status"], x["ok"]) for x in rows] == [
        ("Yesterday, 7:30 AM", "Stopped, no model loaded", False), ("Monday, 7:30 AM", "Stopped, it needed you", False),
        ("Oct 3, 7:30 AM", "Done", True)]
    assert rows[1]["note"] == "An approval expired" and rows[0]["label"] == "Scheduled"
    assert rs.runs(r.id, now=chi(2027, 1, 2, 9, 0))[-1]["at"] == "Oct 3, 2026, 7:30 AM"
    # Two runs started at the same instant are two files.
    add(chi(2026, 10, 14, 7, 30))
    assert len(list(folder.glob("*.json"))) == 4
    # Only the newest RUNS_KEPT records stay on disk.
    for minutes in range(25):
        add(now - timedelta(minutes=24 - minutes))
    rows = rs.runs(r.id, now=now)
    assert len(rows) == RUNS_KEPT == len(list(folder.glob("*.json"))) == 20
    assert rows[0]["at"] == "Today, 12:00 PM" and rows[1]["at"] == "Today, 11:59 AM" and rows[-1]["at"] == "Today, 11:41 AM"
    assert rs.runs(r.id, now=now + timedelta(days=1))[0]["at"] == "Yesterday, 12:00 PM"
    assert rs.runs("0123456789ab", now=now) == []
    with pytest.raises(KeyError):
        rs.runs("../x", now=now)
    # A damaged record is skipped; the others still show.
    (folder / "zzz.json").write_text("{not json", encoding="utf-8")
    (folder / "zzy.json").write_text(json.dumps({"run": "zzy", "status": "Done"}), encoding="utf-8")
    assert len(rs.runs(r.id, now=now)) == 20
    page = rs.to_page(r, now=now)
    assert set(page) == {"id", "name", "every", "days", "day", "n", "at", "tz", "on", "next", "instruction", "runs"}
    assert (page["id"], page["name"], page["every"], page["days"], page["day"], page["n"]) == (r.id, "Morning brief", "day", [], None, None)
    assert (page["at"], page["tz"], page["on"], page["next"], page["instruction"]) == ("07:30", "America/Chicago", True, "Fri 7:30 AM", "Say what changed.")
    assert page["runs"] == rows and set(page["runs"][0]) >= {"at", "status", "ok", "took", "message"}
    weekly = rs.create(daily(every="week", days=[4, 0], at="16:00"), by="bot", now=now)
    assert rs.to_page(weekly, now=now) == {"id": weekly.id, "name": "Morning brief", "every": "week", "days": [0, 4], "day": None,
                                           "n": None, "at": "16:00", "tz": "America/Chicago", "on": False, "next": "Fri 4:00 PM",
                                           "instruction": "Say what changed.", "runs": []}


def test_run_labels_and_stamps_are_the_stores_own(home, chicago_clock):
    """Run rows are labelled and stamped by A1's own helpers (dream/bots/store.py), not copies of them, so a change
    there (the "Yesterday" wording, the year, the stamp format) cannot leave run rows and version labels apart."""
    from dream.bots import store
    for name in ("STAMP_FORMAT", "_WEEKDAYS", "_MONTHS", "_clock"):
        assert getattr(routines, name) is getattr(store, name), name
    assert routines._label is store._version_label
    rs = Routines(home)
    r = rs.create(daily())
    started, now = chi(2026, 10, 3, 7, 30), chi(2026, 10, 15, 12, 0)
    record = rs.add_run(r.id, status="Done", ok=True, started=started, finished=None, label="Scheduled")
    assert record["run"] == started.astimezone(UTC).strftime(store.STAMP_FORMAT) == "20261003T123000.000000Z"
    assert rs.runs(r.id, now=now)[0]["at"] == store._version_label(started, now) == "Oct 3, 7:30 AM"


def test_runs_carry_took_and_message(home):
    rs = Routines(home)
    r = rs.create(daily())
    t0 = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    rs.add_run(r.id, status="Done", ok=True, started=t0, finished=t0 + timedelta(seconds=12), label="Scheduled", message_id="e12")
    rs.add_run(r.id, status="Done", ok=True, started=t0 + timedelta(minutes=1), finished=t0 + timedelta(minutes=1, seconds=125), label="Scheduled")
    rs.add_run(r.id, status="Done", ok=True, started=t0 + timedelta(minutes=2), finished=t0 + timedelta(minutes=2, seconds=3780), label="Scheduled")
    rs.add_run(r.id, status="Done", ok=True, started=t0 + timedelta(minutes=3), finished=t0 + timedelta(minutes=3, seconds=120), label="Scheduled")
    rs.add_run(r.id, status="Stopped, it needed you", ok=False, started=t0 + timedelta(minutes=4), finished=None, label="Test run")
    rows = rs.runs(r.id, now=t0 + timedelta(minutes=5))
    assert [(x["took"], x["message"]) for x in rows] == [(None, None), ("2 min", None), ("1 h 3 min", None), ("2 min 5 s", None), ("12 s", "e12")]
    assert [x["label"] for x in rows] == ["Test run", "Scheduled", "Scheduled", "Scheduled", "Scheduled"]
    # An older record without the finished key at all.
    folder = home / ".state" / "runs" / r.id
    path = sorted(folder.glob("*.json"))[0]
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["finished"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert rs.runs(r.id, now=t0)[-1]["took"] is None
    page = rs.to_page(r, now=t0 + timedelta(minutes=5))
    assert (page["runs"][0]["took"], page["runs"][0]["message"], page["runs"][-1]["message"]) == (None, None, "e12")


def test_lock_is_the_bots_own(home):
    rs = Routines(home)
    r = rs.create(daily(), now=chi(2026, 10, 14, 8, 0))
    now = chi(2026, 10, 15, 7, 31)
    (slot, _), = only(rs.due(now=now), r)
    lock = paths.routines_lock()
    assert lock == home.parent / ".routines.lock"
    seen = []

    def probe():
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append("free")
        except BlockingIOError:
            seen.append("held")
        finally:
            os.close(fd)

    real = routines.atomic_write

    def writing(path, text):                 # the claim's write happens under the lock: another process must wait
        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(5)
        real(path, text)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(routines, "atomic_write", writing)
        assert rs.claim(r.id, slot, now=now) is not None
    assert seen == ["held"] and mode(lock) == 0o600
    probe()
    assert seen == ["held", "free"]           # released with the claim
    sleepwalk = config.DATA_DIR / "sleepwalk"
    assert not (sleepwalk / ".scheduler.lock").exists() and not (sleepwalk / ".store.lock").exists() and not sleepwalk.exists()
    # A lock another process keeps is reported, not waited on forever.
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(routines, "LOCK_WAIT_S", 0.1)
            with pytest.raises(TimeoutError, match="another Dream process"):
                rs.set_on(r.id, False)
    finally:
        os.close(fd)
    assert rs.get(r.id).on is True


def test_damaged_entries_are_skipped_and_the_file_is_left_alone(home, tmp_path):
    rs = Routines(home)
    good = rs.create(daily(), now=chi(2026, 10, 15, 12, 0))
    file = home / "routines.json"
    data = json.loads(file.read_text(encoding="utf-8"))
    data["routines"] += [{"id": "x", "name": "Bad"}, "junk", {**data["routines"][0], "id": "abcdefabcdef", "tz": "Nowhere/Here"},
                         {**data["routines"][0], "id": "abcdefabcde0", "on": "yes"}]
    file.write_text(json.dumps(data), encoding="utf-8")
    assert rs.list() == [good] and rs.problems == [f"4 damaged routine(s) in {file} were skipped and left as they are"]
    assert rs.due(now=chi(2026, 10, 16, 7, 31)) == [(good, chi(2026, 10, 16, 7, 30), False)]
    with pytest.raises(KeyError):
        rs.set_on("abcdefabcdef", True)
    assert rs.claim("abcdefabcdef", chi(2026, 10, 16, 7, 30), now=chi(2026, 10, 16, 7, 31)) is None
    rs.create(daily(name="Another"), now=chi(2026, 10, 15, 12, 0))
    after = json.loads(file.read_text(encoding="utf-8"))
    assert len(after["routines"]) == 6 and after["routines"][1:5] == data["routines"][1:5]
    assert len(rs.list()) == 2 and len(rs.problems) == 1              # problems is what the last list() found
    file.write_text("{not json", encoding="utf-8")
    assert rs.list() == [] and rs.problems == [f"{file} is not a routines file Dream can read; it was left as it is"]
    with pytest.raises(ValueError, match="not a routines file"):
        rs.create(daily())
    with pytest.raises(KeyError):
        rs.get(good.id)
    assert file.read_text(encoding="utf-8") == "{not json"
    # A bot whose folder is gone gets nothing recreated.
    home.rename(tmp_path / "gone")
    with pytest.raises(KeyError):
        rs.create(daily())
    with pytest.raises(KeyError):
        rs.add_run(good.id, status="Done", ok=True, started=chi(2026, 10, 15, 12, 0), finished=None, label="Scheduled")
    assert not home.exists()
