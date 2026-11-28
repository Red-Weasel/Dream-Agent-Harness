"""DREAM-456: the desktop cannot end Dream's window on a keystroke.

GNOME asks a window "are you there?" (`_NET_WM_PING`) and, after five silent seconds, puts up "Dream is not
responding" with **Force Quit as the default button**: the next Enter or Space the owner types into Dream kills the
window outright (SIGKILL). Five windows ended that way in three days ("dream crashed for no reason"). A window that
does not list `_NET_WM_PING` in `WM_PROTOCOLS` is never asked and never gets that box; Dream watches its own window
instead (`crash_log.watch_alive`) and reopens it if it really is stuck.

Run as its own short process (`python -m dream.desktop.x11_ping XID`): Xlib ends the process on an X error, which
must never be the window itself. X11 only; on anything else there is nothing to do.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import sys

PING = b'_NET_WM_PING'


def _xlib():
    name = ctypes.util.find_library('X11')
    if not name:
        return None
    x = ctypes.CDLL(name)
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XInternAtom.restype = ctypes.c_ulong
    x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x.XGetAtomName.restype = ctypes.c_void_p
    x.XGetAtomName.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x.XGetWMProtocols.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                                  ctypes.POINTER(ctypes.c_int)]
    x.XSetWMProtocols.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_int]
    x.XFree.argtypes = [ctypes.c_void_p]
    x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    return x


def _read(x, display, xid: int) -> list[int] | None:
    atoms, count = ctypes.POINTER(ctypes.c_ulong)(), ctypes.c_int(0)
    if not x.XGetWMProtocols(display, xid, ctypes.byref(atoms), ctypes.byref(count)):
        return None
    found = [atoms[i] for i in range(count.value)]
    if atoms:
        x.XFree(atoms)
    return found


def protocols(xid: int) -> list[str] | None:
    """The names in the window's WM_PROTOCOLS, or None when they cannot be read."""
    x = _xlib()
    display = x.XOpenDisplay(None) if x else None
    if not display:
        return None
    try:
        found = _read(x, display, xid)
        if found is None:
            return None
        names = []
        for atom in found:
            raw = x.XGetAtomName(display, atom)
            names.append(ctypes.string_at(raw).decode('ascii', 'replace') if raw else str(atom))
            if raw:
                x.XFree(raw)
        return names
    finally:
        x.XCloseDisplay(display)


def opt_out(xid: int) -> bool:
    """Take `_NET_WM_PING` out of the window's WM_PROTOCOLS, keeping the rest. True when it is not listed after."""
    x = _xlib()
    display = x.XOpenDisplay(None) if x else None
    if not display:
        return False
    try:
        found = _read(x, display, xid)
        if found is None:
            return False
        ping = x.XInternAtom(display, PING, False)
        kept = [atom for atom in found if atom != ping]
        if len(kept) != len(found):
            x.XSetWMProtocols(display, xid, (ctypes.c_ulong * len(kept))(*kept), len(kept))
            x.XSync(display, False)
        return True
    finally:
        x.XCloseDisplay(display)


if __name__ == '__main__':
    raise SystemExit(0 if len(sys.argv) == 2 and sys.argv[1].isdigit() and opt_out(int(sys.argv[1])) else 1)
