"""Small desktop notification boundary for generic Bots activity.

Importing this module needs neither GTK nor a session bus. Gio is loaded only
when an unfocused window has a new notice; all bus operations are asynchronous.
"""
from __future__ import annotations

from collections import OrderedDict
import html
import logging

_LOG = logging.getLogger(__name__)
UNAVAILABLE = "Desktop notifications are unavailable. Check the Bots page for updates."
MAX_SEEN = 512
MAX_BATCH = 128
_MESSAGES = {
    "finished": ("finished", "Open Bots to see the result."),
    "needs": ("needs you", "Open Bots to respond."),
}


def _plain(value, limit):
    if not isinstance(value, str):
        return ""
    value = value[:limit * 4].encode("utf-8", errors="replace").decode("utf-8")
    return " ".join("".join(char if ord(char) >= 32 and ord(char) != 127 else " " for char in value).split())[:limit]


def _bindings():
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    return Gio, GLib


def notify(title, body, *, on_error=None):
    """Schedule a native notice; True means queued, not proof of desktop delivery.

    An optional on_error callback receives a plain, fixed message even when a
    D-Bus exception contains private details. No process or external account is used.
    """
    def failed():
        _LOG.warning(UNAVAILABLE)
        if on_error is not None:
            try:
                on_error(UNAVAILABLE)
            except Exception:
                pass  # A reporting callback must not break the desktop's Gio loop.

    try:
        Gio, GLib = _bindings()
        parameters = GLib.Variant("(susssasa{sv}i)", (
            "Dream Bots", 0, "dialog-information", html.escape(_plain(title, 120)),
            html.escape(_plain(body, 240)), [], {}, 5000))

        def delivered(connection, result, *_):
            try:
                connection.call_finish(result)
            except Exception:
                failed()

        def connected(_source, result, *_):
            try:
                connection = Gio.bus_get_finish(result)
                connection.call("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                                "org.freedesktop.Notifications", "Notify", parameters, None,
                                Gio.DBusCallFlags.NONE, 3000, None, delivered, None)
            except Exception:
                failed()

        Gio.bus_get(Gio.BusType.SESSION, None, connected, None)
        return True
    except Exception:
        failed()
        return False


class NotificationTracker:
    """Consume bounded host notices once, suppressing history and focused activity.

    Call update on the GTK/main thread after each successful brief poll. Both
    historical and focused notices enter the seen set, so changing focus cannot
    replay them. Failed sends are also consumed rather than retried every poll.
    """
    def __init__(self, sender=None, *, max_seen=MAX_SEEN):
        if type(max_seen) is not int or not 1 <= max_seen <= 4096:
            raise ValueError("Notification history must hold between 1 and 4096 notices.")
        self._limit = max_seen
        self._seen = OrderedDict()
        self._initialized = False
        self.last_error = None
        self._sender = sender or (lambda title, body: notify(title, body, on_error=self._failed))

    @property
    def seen_count(self):
        return len(self._seen)

    def _failed(self, _message=None):
        self.last_error = UNAVAILABLE

    def update(self, notifications, focused):
        """Return the number of notification requests accepted by the sender."""
        if not isinstance(notifications, (list, tuple)):
            return 0  # A malformed/failed poll must not consume the initial baseline.
        baseline = not self._initialized
        self._initialized = True
        accepted = 0
        for row in notifications[-min(MAX_BATCH, self._limit):]:
            if not isinstance(row, dict) or not isinstance(row.get("kind"), str) or row["kind"] not in _MESSAGES:
                continue
            identifier, bot_id = row.get("id"), row.get("bot_id")
            if (not isinstance(identifier, str) or not identifier or len(identifier) > 256
                    or not isinstance(bot_id, str) or not bot_id or len(bot_id) > 128):
                continue
            key = (bot_id, identifier)
            seen = key in self._seen
            self._seen[key] = None
            self._seen.move_to_end(key)
            while len(self._seen) > self._limit:
                self._seen.popitem(last=False)
            if baseline or seen or focused is not False or row.get("notify") is False:
                continue
            # Derive the text from the event kind. Never render a prompt, reply,
            # raw tool question, or an arbitrary host title in a desktop notice.
            suffix, body = _MESSAGES[row["kind"]]
            title = f"{_plain(row.get('name'), 80) or 'Bot'} {suffix}"
            try:
                result = self._sender(title, body)
                if result is False:
                    self._failed()
                else:
                    accepted += 1
            except Exception:
                self._failed()
                _LOG.warning(UNAVAILABLE)
        return accepted
