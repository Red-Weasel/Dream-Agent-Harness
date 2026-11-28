"""One initial WM request for a newly launched browser; never a resize watchdog.

Fresh processes use ancestry-owned WM windows. For an already running Chromium
profile, CDP creates and identifies exactly one new window, avoiding ambiguous
single-instance forwarding. Existing windows retain user-selected geometry.
"""
from pathlib import Path
import errno
import fcntl
import os
import re
import stat
import subprocess
import sys
import time


def lock_launch(fd, *, seconds=30):
    """Bound admission, not browser lifetime; the startup fitter releases it."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError('Browser launch is still pending') from None
            time.sleep(.1)


def serialize_launch(script, profile):
    """Safely open/admit, then exec: no coordinator survives browser startup."""
    path = Path.home() / '.dream-browser-launch.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError('Unsafe browser launch lock')
        lock_launch(fd)
        previous = os.read(fd, 129)
        if previous:
            fields = previous.decode('ascii').split()
            if len(fields) != 2 or len(previous) > 128:
                raise ValueError('Invalid browser launch marker')
            prior = process(int(fields[0]))
            if prior and prior[1] == fields[1] and profile_process(profile) is None:
                raise RuntimeError('Previous browser launch is still starting')
        identity = process(os.getpid())
        if identity is None:
            raise RuntimeError('Browser launcher identity is unavailable')
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f'{os.getpid()} {identity[1]}\n'.encode('ascii'))
        os.dup2(fd, 9, inheritable=True)
        if fd != 9:
            os.close(fd)
        fd = 9
        os.execv('/bin/bash', ['/bin/bash', script, '--serialized'])
    finally:
        os.close(fd)


def profile_process(profile):
    """Resolve Chromium's live singleton without trusting a stale PID alone."""
    try:
        pid = int((Path(profile) / 'SingletonLock').readlink().name.rsplit('-', 1)[1])
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        expected = ('--user-data-dir=' + str(profile)).encode()
        # Chromium rewrites Linux argv into one space-delimited process title.
        # Match complete option values in that form, never an arbitrary substring.
        # Ordinary NUL-delimited argv remains exact (including paths with spaces).
        args = [arg for arg in argv if arg]
        def has_option(option):
            if option in args:
                return True
            if len(args) != 1:
                return False
            key, _, expected_value = option.partition(b'=')
            prefix = b' ' + key + b'='
            title = b' ' + args[0]
            if title.count(prefix) != 1:
                return False
            # A space inside the profile is not an option boundary. Ambiguous
            # process titles fail closed rather than matching a path prefix.
            actual = title.split(prefix, 1)[1].split(b' --', 1)[0]
            return actual == expected_value
        if not has_option(expected) or not has_option(b'--remote-debugging-port=9222'):
            return None
        identity = process(pid)
        return (pid, identity) if identity else None
    except (OSError, ValueError, IndexError):
        return None


def open_existing(profile, landing):
    """Open and fit only our new window; never retry an uncertain create call."""
    if landing not in {'about:blank', 'brave://newtab/', 'chrome://newtab/'}:
        raise ValueError('Unsupported landing page')
    owner = profile_process(profile)
    if owner is None:
        return False
    # Imported only for this path; Firefox's ancestry-based fitter is independent.
    from page_browser import CdpClient, discover_ws_url
    client = CdpClient(discover_ws_url(9222))
    try:
        client.connect()
        browser_pids = {p.get('id') for p in client.call('SystemInfo.getProcessInfo', {}).get('processInfo', [])
                        if p.get('type') == 'browser'}
        if owner[0] not in browser_pids or process(owner[0]) != owner[1]:
            raise RuntimeError('Browser profile changed during launch')
        target = client.call('Target.createTarget', {'url': landing, 'newWindow': True})
        target_id = target.get('targetId')
        if not isinstance(target_id, str) or not target_id:
            raise RuntimeError('Browser did not identify its new window')
        window = client.call('Browser.getWindowForTarget', {'targetId': target_id})
        window_id = window.get('windowId')
        if type(window_id) is not int:
            raise RuntimeError('Browser did not identify its new window')
        client.call('Browser.setWindowBounds', {'windowId': window_id, 'bounds': {'windowState': 'maximized'}})
        return True
    finally:
        client.close()


def wait_ready(profile, owner, identity, *, seconds=10):
    """Only reads while the profile's browser becomes available to waiters."""
    from page_browser import CdpClient, discover_ws_url
    if identity is None:
        return False
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process(owner) != identity:
            return False
        active = profile_process(profile)
        client = None
        try:
            if active and owned(active[0], owner, identity[1]):
                client = CdpClient(discover_ws_url(9222))
                client.connect()
                info = client.call('SystemInfo.getProcessInfo', {}, timeout_s=1)
                if (any(p.get('type') == 'browser' and p.get('id') == active[0]
                        for p in info.get('processInfo', [])) and process(active[0]) == active[1]):
                    return True
        except (OSError, RuntimeError, ValueError):
            pass
        finally:
            if client:
                client.close()
        time.sleep(.1)
    return False


def run(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=1)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def process(pid):
    try:
        # comm may contain spaces or parentheses; fields after its final ')' are
        # state, ppid, ... starttime. Identity survives the launcher's exec().
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return int(fields[1]), fields[19]
    except (OSError, ValueError, IndexError):
        return None


def owned(pid, owner, identity):
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        current = process(pid)
        if current is None:
            return False
        if pid == owner:
            return current[1] == identity
        pid = current[0]
    return False


def maximize(owner, browser_class, existing, *, seconds=10):
    initial = process(owner)
    if initial is None:
        return False
    deadline = time.monotonic() + seconds
    completed = set()
    while time.monotonic() < deadline:
        current = process(owner)
        if current is None or current[1] != initial[1]:
            return False
        # WM-managed windows only, not transient dialogs or unmapped widgets.
        managed = {int(value, 16) for value in re.findall(
            r'0x[0-9a-fA-F]+', run('xprop', '-root', '_NET_CLIENT_LIST') or '')}
        candidates = (run('xdotool', 'search', '--onlyvisible', '--class', browser_class) or '').splitlines()
        failed = False
        for wid in candidates:
            if time.monotonic() >= deadline:
                return False
            if not wid.isdigit() or wid in existing or wid in completed or int(wid) not in managed:
                continue
            pid = run('xdotool', 'getwindowpid', wid) or ''
            if not pid.isdigit() or not owned(int(pid), owner, initial[1]):
                continue
            kind = run('xprop', '-id', wid, '_NET_WM_WINDOW_TYPE', 'WM_WINDOW_ROLE') or ''
            # A restored pop-up is also a NORMAL window of this process; only an
            # ordinary browser window (role "browser") is fitted to the screen.
            if '_NET_WM_WINDOW_TYPE_NORMAL' not in kind or 'WM_WINDOW_ROLE(STRING) = "browser"' not in kind:
                continue
            # Standard EWMH add request preserves workspace/decorations and
            # other user app rules. It never toggles an already maximized window.
            if run('wmctrl', '-ir', wid, '-b', 'add,maximized_vert,maximized_horz') is not None:
                completed.add(wid)
            else:
                failed = True
        if completed and not failed:
            return True
        time.sleep(.1)
    return False


if __name__ == '__main__':
    if sys.argv[1] == '--serialize':
        try:
            serialize_launch(sys.argv[2], sys.argv[3])
        except (OSError, ValueError, RuntimeError):
            print('Browser launch is unavailable or still pending; no automatic retry.', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if sys.argv[1] == '--existing':
        try:
            sys.exit(0 if open_existing(sys.argv[2], sys.argv[3]) else 3)
        except Exception as exc:
            # Do not fall through to another launcher: creation may have succeeded
            # even if its reply was lost. Do not expose profile paths or CDP data.
            print(f'Browser launch failed ({type(exc).__name__}); no automatic retry.', file=sys.stderr)
            sys.exit(1)
    owner = int(sys.argv[1])
    identity = process(owner)
    lock_fd = int(sys.argv[5]) if len(sys.argv) == 6 else None
    ready = False
    try:
        fitted = maximize(owner, sys.argv[2], set(sys.argv[3].splitlines()))
        ready = fitted and lock_fd is not None and wait_ready(sys.argv[4], owner, identity)
        if lock_fd is not None and not ready:
            print('Initial browser window did not become ready; launch lock released.', file=sys.stderr)
    finally:
        if lock_fd is not None:
            if ready:
                os.ftruncate(lock_fd, 0)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
