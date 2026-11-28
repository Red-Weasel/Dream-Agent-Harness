"""DREAM-086: a session that dies from a fatal signal (a segfault in native code) leaves a traceback of every thread.

The desktop window names a file in DREAM_CRASH_LOG for each session it starts; the session enables faulthandler on it
and removes it again on a clean exit, so a file that stays behind is the record of a crash.
"""
import faulthandler
import os
import signal
import sys

ENV = 'DREAM_CRASH_LOG'
ALIVE_ENV = 'DREAM_WINDOW_ALIVE'


def arm_window():
    """The desktop window's own evidence. 2026-09-24 20:13:34 the window process exited mid-turn without a word on its
    stderr (the desktop menu connects it to the journal). Now a fatal signal leaves every thread's stack there under
    "Fatal Python error", and SIGTERM or SIGHUP leaves every thread's stack there (no "Fatal" line) before its default
    action runs. Both handlers are faulthandler's, in C: they fire at once even while the main thread is stuck in a C
    call, where a Python-level handler would wait and a hung window would not die. A stop that leaves nothing at all
    was a SIGKILL or a hard exit."""
    if sys.stderr is None:   # started with fd 2 closed: nothing to write to, and the window must still start
        return
    faulthandler.enable(all_threads=True)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        faulthandler.register(sig, all_threads=True, chain=True)   # chain: then the previous (default) action


def demote_realtime_threads(tasks: str = '/proc/self/task', sched=os, refused: list | None = None) -> int:
    """Return every thread of this process that runs in a real-time class to the ordinary one; how many were.
    A process may lower its own threads, but it may not take the reset-on-fork mark off one (RealtimeKit sets it on
    every thread it makes real-time): the mark is kept, or the request is refused (DREAM-726: for a day it was, and
    nothing was ever lowered). A refusal is added to `refused` when a list is given. Never raises."""
    demoted = 0
    try:
        names = os.listdir(tasks)
        realtime = (sched.SCHED_FIFO, sched.SCHED_RR)
        reset_on_fork = getattr(sched, 'SCHED_RESET_ON_FORK', 0x40000000)
    except (OSError, AttributeError):
        return 0
    for name in names:
        try:
            tid = int(name)
            current = sched.sched_getscheduler(tid)
            if current & ~reset_on_fork in realtime:
                sched.sched_setscheduler(tid, sched.SCHED_OTHER | (current & reset_on_fork), sched.sched_param(0))
                demoted += 1
        except ProcessLookupError:
            continue        # a thread that ended meanwhile
        except (OSError, ValueError, TypeError) as error:
            if refused is not None and isinstance(error, OSError):
                refused.append(f'{type(error).__name__}: {error}')
            continue        # one that may not be changed: said by the watcher, never raised
    return demoted


def keep_out_of_realtime(interval: float = 0.2):
    """DREAM-660: the embedded browser engine makes its message threads real-time through RealtimeKit, which puts
    RLIMIT_RTTIME (200 ms) on the window. A real-time thread that uses that much processor without pausing gets
    the whole process SIGKILLed by the kernel: unlogged, and while the main loop is healthy ("window was killed
    by SIGKILL; it was answering until then", 17 times in five days). A watcher thread returns any real-time
    thread of the window to the ordinary class; with none left the limit has nothing to count. It does not
    depend on the main loop, and no failure here may stop the window from starting. It looks five times a second:
    the limit is 0.2 s of running without a pause. Nothing in Dream sends that SIGKILL; when the guard cannot lower
    a thread it says so once in the log (DREAM-726)."""
    try:
        import threading
        import time

        def watch():
            said = complained = False
            while True:
                try:
                    refused = []
                    found = demote_realtime_threads(refused=refused)
                    if refused and not complained:
                        # DREAM-726: a guard that cannot do its job says so; it used to fail without a word.
                        complained = True
                        print(f"[dream desktop {time.strftime('%Y-%m-%d %H:%M:%S')}] could not return {len(refused)} "
                              f'real-time browser threads to ordinary scheduling ({refused[0]}); the kernel may kill '
                              'this window if one of them runs for 0.2 s without a pause', file=sys.stderr, flush=True)
                    if found and not said:
                        said = True
                        print(f"[dream desktop {time.strftime('%Y-%m-%d %H:%M:%S')}] returned {found} real-time "
                              'browser threads to ordinary scheduling (the kernel kills a window whose real-time '
                              'thread overruns)', file=sys.stderr, flush=True)
                except Exception:
                    pass
                time.sleep(interval)

        threading.Thread(target=watch, name='dream-no-realtime', daemon=True).start()
    except Exception:
        pass


def exempt_from_oomd():
    """DREAM-488: systemd-oomd here kills on 50% memory pressure and SIGKILLs the desktop window while it is still
    answering -- the window's embedded WebKit views pile up memory and make the window the victim, though conversations
    run in the background service and survive, so it looks like Dream "crashes" and reopens. The owner approved opting
    Dream out (2026-11-18): tag the window's own cgroup with user.oomd_omit so oomd never selects it. Best-effort; on a
    system where this cannot be set (not cgroup v2, or no permission) the previous behaviour is unchanged."""
    try:
        with open('/proc/self/cgroup', encoding='ascii') as handle:
            rel = next((line[3:].strip() for line in handle if line.startswith('0::')), None)
    except OSError:
        return
    if not rel or rel == '/':
        return
    try:
        os.setxattr('/sys/fs/cgroup' + rel, 'user.oomd_omit', b'1')
    except OSError:
        pass


def enable(default=None):
    """Start recording; returns the function that stops recording and removes the (empty) file on a clean exit.
    `default` is the file to use when the window named none."""
    path = os.environ.pop(ENV, None) or default   # not inherited: a Dream child must not truncate or remove this file
    if not path:
        return lambda: None
    try:
        handle = open(path, 'w', encoding='utf-8')
    except OSError as exc:
        print(f'Crash traceback will not be recorded: {exc}', file=sys.stderr, flush=True)
        return lambda: None
    faulthandler.enable(file=handle, all_threads=True)

    def stop():
        faulthandler.disable()
        handle.close()
        if os.path.getsize(path) == 0:
            os.unlink(path)
    return stop


EXIT_FROZEN = 86   # the window ended itself because its main loop was stuck: the launcher opens it again


_window_helpers = {}


def register_window_helper(name, process, signum=signal.SIGTERM):
    """Track one exact window-owned process per helper role for hard exit."""
    _window_helpers[name] = (process, signum)
    return process


def unregister_window_helper(name, process):
    if _window_helpers.get(name, (None,))[0] is process:
        del _window_helpers[name]


def _end_helpers() -> None:
    for process, signum in _window_helpers.copy().values():
        try:
            process.send_signal(signum)
        except OSError:
            pass


def watch_alive(interval: float = 2.0, frozen_after: float = 3.0, give_up_after: float = 120.0, exit=os._exit):
    """DREAM-454, DREAM-456. The window's main loop notes the time twice a second and writes it every `interval`
    into the file named in DREAM_WINDOW_ALIVE, so the launcher can say how long the window had been silent when it
    ended. A thread watches that time:

    - silent for `frozen_after` (3 s; the desktop calls a window "not responding" at 5 s): every thread's stack is
      appended to desktop-window-hang.log beside the file, once per freeze, and how long the freeze lasted when it
      ends. That names the call the main loop was stuck in.
    - silent for `give_up_after` (two minutes): the window is truly stuck. It is recorded, the registered window
      helpers are asked to stop, and the process ends with EXIT_FROZEN so the launcher opens a new window. Conversations run
      in the background service and are not touched.

    A dialog's own loop keeps the time fresh, so a window waiting on a question is not frozen. The monotonic clock
    does not count a suspended machine."""
    path = os.environ.pop(ALIVE_ENV, None)   # not inherited by anything the window starts
    if not path:
        return
    import threading
    import time
    from gi.repository import GLib
    state = {'beat': time.monotonic(), 'count': 0}
    period = min(0.5, interval / 2)             # how often the main loop notes the time
    every = max(1, round(interval / period))    # and every how many notes it writes the file
    hang = os.path.join(os.path.dirname(path), 'desktop-window-hang.log')

    def beat():
        state['beat'] = time.monotonic()
        state['count'] += 1
        if (state['count'] - 1) % every == 0:
            try:
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write(str(time.time()))
            except OSError:
                pass
        return True

    def note(text, stacks=False):
        try:
            mode = 'w' if os.path.exists(hang) and os.path.getsize(hang) > 1_000_000 else 'a'
            with open(hang, mode, encoding='utf-8') as handle:
                handle.write(f"[dream desktop {time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
                handle.flush()
                if stacks:
                    faulthandler.dump_traceback(handle, all_threads=True)
                    handle.write('\n')
        except OSError:
            pass

    def guard():
        recorded = None   # the beat this freeze started from, once its stacks are written
        while True:
            time.sleep(period)
            last = state['beat']
            silent = time.monotonic() - last
            if recorded is not None and last != recorded[0]:
                note(f"window answered again after about {recorded[1]:.0f} s")
                recorded = None
            if silent >= frozen_after:
                if recorded is None:
                    note(f"window has not answered for {silent:.0f} s; every thread:", stacks=True)
                recorded = (last, silent)
            if silent >= give_up_after:
                note(f"window stuck for {silent:.0f} s: ending it so it can be opened again; conversations keep running")
                _end_helpers()
                exit(EXIT_FROZEN)
                return

    beat()
    GLib.timeout_add(max(1, int(period * 1000)), beat)
    threading.Thread(target=guard, name='dream-window-alive', daemon=True).start()
