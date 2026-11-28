"""Launch the optional Linux desktop without putting GTK in the harness venv."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

PROBE = """import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Vte', '2.91')
gi.require_version('WebKit2', '4.1')
from gi.repository import Gtk, Vte, WebKit2
"""


def gtk_python() -> str | None:
    """Choose an installed interpreter with all three native typelibs."""
    candidates = [sys.executable, '/usr/bin/python3', shutil.which('python3')]
    for exe in dict.fromkeys(p for p in candidates if p):
        try:
            if subprocess.run([exe, '-c', PROBE], capture_output=True, timeout=10).returncode == 0:
                return exe
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def _silent_for(alive) -> float | None:
    """Seconds since the window's main loop last wrote the time (DREAM-454); None when that is not known."""
    import time
    try:
        return max(0.0, time.time() - float(Path(alive).read_text(encoding='utf-8')))
    except (OSError, ValueError, TypeError):
        return None


def _reopen_after(code: int) -> bool:
    """Whether the window is opened again after ending this way (DREAM-456)."""
    import signal
    from .crash_log import EXIT_FROZEN
    crashed = {-int(s) for s in (signal.SIGSEGV, signal.SIGBUS, signal.SIGABRT, signal.SIGILL, signal.SIGFPE)}
    return code == EXIT_FROZEN or code in crashed


def _note_reopen() -> None:
    import time
    line = f"[dream desktop {time.strftime('%Y-%m-%d %H:%M:%S')}] opening the window again"
    try:
        print(line, file=sys.stderr, flush=True)
    except OSError:
        pass
    try:
        from .. import config
        with open(config.LOG_DIR / 'desktop-window.log', 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except Exception:
        pass


def _record_end(code: int, alive=None) -> None:
    """DREAM-444: say how the window ended when it did not close normally. A window that is killed cannot log its
    own end (twice by 2026-11-14 15:23 it vanished leaving neither its "main loop ended" line nor a crash trace in
    the journal); the launcher always sees the exit status. One dated line on stderr (the journal, from the desktop
    menu) and in var/logs/desktop-window.log."""
    if code == 0:
        return
    import signal
    import time
    if code < 0:
        try:
            how = f'was killed by {signal.Signals(-code).name}'
        except ValueError:
            how = f'was killed by signal {-code}'
    else:
        how = f'exited with code {code}'
    silent = _silent_for(alive) if alive is not None else None
    if silent is not None:
        # DREAM-454: a frozen window is what the desktop offers to "Force Quit"; one that was answering was ended
        # from outside while healthy.
        how += (f'; it had not answered for {silent:.0f} s (frozen: desktop-window-hang.log has where)'
                if silent > 5 else '; it was answering until then')
    line = f"[dream desktop {time.strftime('%Y-%m-%d %H:%M:%S')}] window {how}"
    try:
        print(line, file=sys.stderr, flush=True)
    except OSError:
        pass
    try:
        from .. import config
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(config.LOG_DIR / 'desktop-window.log', 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except Exception:   # evidence only: never the reason a launch reports failure
        pass


def launch(args: list[str] | None = None) -> int:
    args = list(args or [])
    if args == ['--help']:
        print('Usage: dream desktop [Dream CLI arguments]\n\n'
              'Opens graphical agent/model selection, Chat, Terminal and Browser in one window.\n'
              'Examples: dream desktop\n'
              '          dream desktop --provider codex --workspace /path/to/project\n'
              '          dream desktop local --keep-hot\n\n'
              'dream desktop --check verifies desktop dependencies. Bare dream remains the CLI.')
        return 0
    interpreter = gtk_python()
    if not interpreter:
        print('Dream Desktop needs GTK 3, VTE and WebKitGTK 4.1.\n'
              'On Ubuntu/Debian: sudo apt install python3-gi gir1.2-gtk-3.0 '
              'gir1.2-vte-2.91 gir1.2-webkit2-4.1\n'
              'Your terminal is still available with: dream', file=sys.stderr)
        return 1
    if args == ['--check']:
        print(f'Dream Desktop ready: GTK 3 / VTE / WebKitGTK 4.1\nDesktop Python: {interpreter}\nHarness Python: {sys.executable}')
        return 0
    if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        print('Dream Desktop needs a graphical session. Run dream for the terminal.', file=sys.stderr)
        return 1
    root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(filter(None, [root, env.get('PYTHONPATH')]))
    command = [interpreter, '-m', 'dream.desktop.window', '--python', sys.executable,
               '--cwd', os.getcwd(), '--', *args]
    alive = None
    try:   # DREAM-454: where the window's main loop writes the time; evidence only, never a reason not to start
        from .. import config
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        alive = config.LOG_DIR / f'desktop-window-{os.getpid()}.alive'
        env['DREAM_WINDOW_ALIVE'] = str(alive)
    except Exception:
        alive = None
    try:
        import time
        reopened = []
        while True:
            # Ctrl+C in the launching terminal must not tear down a live PTY and
            # bypass Dream's save/unload lifecycle. The GUI owns its own lifetime.
            process = subprocess.Popen(command, env=env, start_new_session=True)
            code = process.wait()
            _record_end(code, alive)
            if alive is not None:
                try:
                    alive.unlink()
                except OSError:
                    pass
            # DREAM-456: a window that ended itself because it was stuck, or that a fault in native code ended, is
            # opened again: its conversations are still running in the background service. Not after a kill or a
            # normal close, and at most three times in ten minutes.
            reopened = [at for at in reopened if time.monotonic() - at < 600]
            if not _reopen_after(code) or len(reopened) >= 3:
                return code
            reopened.append(time.monotonic())
            _note_reopen()
    except KeyboardInterrupt:
        print('Dream Desktop is still open. Close its window to finish the session cleanly.', file=sys.stderr)
        return 130
    except OSError as exc:
        print(f'Dream Desktop could not launch: {exc}', file=sys.stderr)
        return 1
