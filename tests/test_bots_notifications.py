"""Fake senders and Gio callbacks only: never display an actual OS notification."""
import builtins
import importlib
from types import SimpleNamespace

import pytest

from dream.desktop import bots_notifications as notifications


def notice(identifier, *, kind="finished", name="Example bot", bot_id="example", **extra):
    return {"id": identifier, "bot_id": bot_id, "name": name, "kind": kind, "title": "PRIVATE CHAT TITLE", **extra}


def test_initial_history_and_focused_notices_never_replay():
    sent = []
    tracker = notifications.NotificationTracker(lambda title, body: sent.append((title, body)))
    assert tracker.update([notice("history")], focused=False) == 0
    assert tracker.update([notice("history"), notice("during-focus", kind="needs")], focused=True) == 0
    assert tracker.update([notice("history"), notice("during-focus", kind="needs")], focused=False) == 0
    assert tracker.update([notice("new"), notice("new"), notice("attention", kind="needs")], focused=False) == 2
    assert sent == [("Example bot finished", "Open Bots to see the result."),
                    ("Example bot needs you", "Open Bots to respond.")]
    assert "PRIVATE CHAT TITLE" not in str(sent)
    assert tracker.update([notice("new"), notice("attention")], focused=False) == 0


def test_seen_storage_and_input_batch_are_bounded():
    sent = []
    tracker = notifications.NotificationTracker(lambda *args: sent.append(args), max_seen=3)
    tracker.update([], focused=False)
    for number in range(20):
        tracker.update([notice(str(number))], focused=False)
        assert tracker.seen_count <= 3
    assert len(sent) == 20
    huge = [notice(str(number)) for number in range(100)]
    assert tracker.update(huge, focused=False) == 3
    assert tracker.update(huge, focused=False) == 0
    assert tracker.seen_count == 3


def test_malformed_poll_does_not_initialize_or_expose_untrusted_text():
    sent = []
    tracker = notifications.NotificationTracker(lambda *args: sent.append(args))
    assert tracker.update(None, focused=False) == 0
    assert tracker.update({"notifications": []}, focused=False) == 0
    assert tracker.update([notice("old")], focused=False) == 0
    assert tracker.update([None, {}, notice("bad", kind="unknown"), notice("bad-kind", kind={}), notice("x" * 257),
                           notice("missing-bot", bot_id=None)], focused=False) == 0
    assert tracker.update([notice("disabled", notify=False)], focused=False) == 0
    assert tracker.update([notice("disabled", notify=True)], focused=False) == 0
    assert tracker.update([notice("unknown-focus")], focused=None) == 0
    assert tracker.update([notice("unknown-focus")], focused=False) == 0
    assert tracker.update([notice("fresh", name="  Example\nBot\x00 ")], focused=False) == 1
    assert sent == [("Example Bot finished", "Open Bots to see the result.")]


def test_bot_identity_is_part_of_notice_identity():
    sent = []
    tracker = notifications.NotificationTracker(lambda *args: sent.append(args))
    tracker.update([], focused=False)
    assert tracker.update([notice("same", bot_id="one"), notice("same", bot_id="two")], focused=False) == 2


def test_sender_failures_are_plain_consumed_and_do_not_block_later_notices(caplog):
    calls = []

    def sender(title, body):
        calls.append((title, body))
        if len(calls) == 1:
            raise RuntimeError("PRIVATE CONNECTION DETAIL")
        return len(calls) != 2

    tracker = notifications.NotificationTracker(sender)
    tracker.update([], focused=False)
    rows = [notice("one"), notice("two"), notice("three")]
    assert tracker.update(rows, focused=False) == 1
    assert tracker.update(rows, focused=False) == 0
    assert len(calls) == 3 and tracker.last_error == notifications.UNAVAILABLE
    assert "PRIVATE CONNECTION DETAIL" not in caplog.text


@pytest.mark.parametrize("limit", [0, -1, 4097, True, "3"])
def test_invalid_seen_limit_is_rejected(limit):
    with pytest.raises(ValueError):
        notifications.NotificationTracker(max_seen=limit)


def test_import_has_no_gtk_or_bus_dependency(monkeypatch):
    original = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name == "gi" or name.startswith("gi."):
            pytest.fail("module import must not require GTK or GI")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    importlib.reload(notifications)


class FakeBus:
    def __init__(self, fail=None):
        self.fail = fail
        self.calls = []
        self.pending = None
        self.Gio = SimpleNamespace(BusType=SimpleNamespace(SESSION="session"),
            DBusCallFlags=SimpleNamespace(NONE=0), bus_get=self.get, bus_get_finish=self.finish)
        self.GLib = SimpleNamespace(Variant=lambda signature, value: (signature, value))

    def get(self, kind, cancellable, callback, user_data):
        assert kind == "session" and cancellable is None and user_data is None
        if self.fail == "start":
            raise RuntimeError("PRIVATE BUS SECRET")
        self.pending = callback

    def finish(self, result):
        if self.fail == "connect":
            raise RuntimeError("PRIVATE BUS SECRET")
        return self

    def call(self, *args):
        if self.fail == "call":
            raise RuntimeError("PRIVATE BUS SECRET")
        self.calls.append(args)

    def call_finish(self, result):
        if self.fail == "finish":
            raise RuntimeError("PRIVATE BUS SECRET")
        return (1,)


def test_notify_uses_async_session_bus_and_escapes_markup(monkeypatch):
    bus = FakeBus()
    monkeypatch.setattr(notifications, "_bindings", lambda: (bus.Gio, bus.GLib))
    assert notifications.notify("<b>Bot & one</b>", "<script>body</script>") is True
    assert bus.calls == []  # bus acquisition and method completion are both asynchronous
    bus.pending(None, "connected", None)
    call = bus.calls[0]
    assert call[:4] == ("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                        "org.freedesktop.Notifications", "Notify")
    signature, value = call[4]
    assert signature == "(susssasa{sv}i)"
    assert value == ("Dream Bots", 0, "dialog-information", "&lt;b&gt;Bot &amp; one&lt;/b&gt;",
                     "&lt;script&gt;body&lt;/script&gt;", [], {}, 5000)
    assert call[5:9] == (None, 0, 3000, None)
    call[9](bus, "completed", None)


@pytest.mark.parametrize("failure", ["bindings", "start", "connect", "call", "finish"])
def test_native_errors_never_echo_bus_details(failure, monkeypatch, caplog):
    bus = FakeBus(failure)
    errors = []

    def bindings():
        if failure == "bindings":
            raise ImportError("PRIVATE BUS SECRET")
        return bus.Gio, bus.GLib

    monkeypatch.setattr(notifications, "_bindings", bindings)
    queued = notifications.notify("Bot", "Open Bots.", on_error=errors.append)
    if queued:
        bus.pending(None, "connected", None)
        if bus.calls:
            bus.calls[0][9](bus, "completed", None)
    assert errors == [notifications.UNAVAILABLE]
    assert "PRIVATE BUS SECRET" not in caplog.text
