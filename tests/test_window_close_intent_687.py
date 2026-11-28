"""DREAM-687: the window's close reaches the session when Studio cannot take it, with the owner's answer."""
import asyncio
import os
import signal
from types import SimpleNamespace

import pytest

from dream.desktop import close_intent


@pytest.fixture
def session_file(tmp_path, monkeypatch):
    private = tmp_path / "window"
    private.mkdir(mode=0o700)
    path = private / "session.json"
    monkeypatch.setenv(close_intent.SESSION_FILE_ENV, str(path))
    before = signal.getsignal(close_intent.SIGNAL)
    yield path
    signal.signal(close_intent.SIGNAL, before)


class Prompt:
    def __init__(self, running=True):
        self.is_running, self.exits = running, []

    def exit(self, exception=None):
        self.exits.append(exception)


def app_at_prompt(prompt=None, accepting=True):
    return SimpleNamespace(_accepting_input=accepting, session=SimpleNamespace(app=prompt or Prompt()),
                           _exit_consolidate=None, _exit_label=None)


def label(text):
    return " ".join(text.split()) or None


def test_the_answer_is_written_whole_and_read_back_strictly(session_file):
    close_intent.write(session_file, True, "  09.28.26   rocket animation  ")
    assert close_intent.read(session_file) == {"save": True, "label": "09.28.26 rocket animation"}
    assert oct(close_intent.intent_path(session_file).stat().st_mode & 0o777) == "0o600"
    close_intent.write(session_file, False, "x" * 500)
    assert close_intent.read(session_file) == {"save": False, "label": "x" * 120}
    for bad in ('{"save": 1}', '{"save": "yes"}', '["save"]', "not json", '{"save": true, "label": 5}', "x" * 5000):
        close_intent.intent_path(session_file).write_text(bad)
        assert close_intent.read(session_file) is None, bad
    close_intent.intent_path(session_file).unlink()
    assert close_intent.read(session_file) is None
    elsewhere = session_file.with_name("elsewhere.json")
    elsewhere.write_text('{"save": true}')
    close_intent.intent_path(session_file).symlink_to(elsewhere)
    assert close_intent.read(session_file) is None                     # never through a link
    close_intent.clear(session_file)
    assert not close_intent.intent_path(session_file).is_symlink() and elsewhere.exists()


def test_only_a_private_folder_of_this_users_gives_a_close_channel(session_file, monkeypatch):
    assert close_intent.from_environment() == session_file
    session_file.parent.chmod(0o750)
    assert close_intent.from_environment() is None
    session_file.parent.chmod(0o700)
    monkeypatch.setenv(close_intent.SESSION_FILE_ENV, str(session_file.parent / "gone" / "session.json"))
    assert close_intent.from_environment() is None
    monkeypatch.delenv(close_intent.SESSION_FILE_ENV)
    assert close_intent.from_environment() is None


def test_the_window_signals_only_its_own_ready_child(session_file):
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))

    assert close_intent.deliver(session_file, 4242, True, "day 2", kill=kill) is False     # no session is ready
    assert sent == [] and close_intent.read(session_file) == {"save": True, "label": "day 2"}   # the answer waits
    close_intent.mark_ready(session_file, 999)
    assert close_intent.deliver(session_file, 4242, False, kill=kill) is False and sent == []    # not this window's child
    assert close_intent.deliver(session_file, None, False, kill=kill) is False and sent == []
    close_intent.mark_ready(session_file, 4242)
    assert close_intent.deliver(session_file, 4242, False, kill=kill) is True
    assert sent == [(4242, close_intent.SIGNAL)] and close_intent.read(session_file)["save"] is False

    def gone(pid, sig):
        raise ProcessLookupError

    assert close_intent.deliver(session_file, 4242, False, kill=gone) is False
    for junk in ("", "abc", "1", "-5"):
        close_intent.ready_path(session_file).write_text(junk)
        assert close_intent.ready_pid(session_file) is None
    close_intent.clear(session_file)
    assert close_intent.ready_pid(session_file) is None and close_intent.read(session_file) is None


def run(scenario):
    return asyncio.run(scenario())


def test_at_the_prompt_the_session_takes_the_answer_and_leaves_at_once(session_file):
    async def scenario():
        prompt = Prompt()
        app = app_at_prompt(prompt)
        close_intent.arm(app, label)
        assert close_intent.ready_pid(session_file) == os.getpid() and app._window_close is False
        os.kill(os.getpid(), close_intent.SIGNAL)                      # a signal with no answer on disk: nothing
        await asyncio.sleep(0.05)
        assert app._window_close is False and prompt.exits == []
        assert close_intent.deliver(session_file, os.getpid(), True, " 09.28.26  day 2 ") is True     # the real signal
        await asyncio.sleep(0.05)
        assert (app._window_close, app._exit_consolidate, app._exit_label) == (True, True, "09.28.26 day 2")
        assert prompt.exits == [EOFError]
        close_intent.disarm(app)
        assert close_intent.ready_pid(session_file) is None
        assert signal.getsignal(close_intent.SIGNAL) is signal.SIG_IGN     # a late signal can no longer kill the cleanup
        os.kill(os.getpid(), close_intent.SIGNAL)
        await asyncio.sleep(0.02)
    run(scenario)


def test_during_a_turn_nothing_is_interrupted_and_close_without_saving_drops_the_label(session_file):
    async def scenario():
        prompt = Prompt()
        app = app_at_prompt(prompt, accepting=False)                   # a turn is running
        close_intent.arm(app, label)
        close_intent.deliver(session_file, os.getpid(), False, "ignored label")
        await asyncio.sleep(0.15)
        assert (app._window_close, app._exit_consolidate, app._exit_label) == (True, False, None)
        assert prompt.exits == []                                      # the loop ends after the turn, by its own check
        close_intent.disarm(app)
    run(scenario)


def test_a_prompt_box_still_being_put_up_is_left_as_soon_as_it_is_there(session_file):
    async def scenario():
        prompt = Prompt(running=False)
        app = app_at_prompt(prompt)
        close_intent.arm(app, label)
        close_intent.deliver(session_file, os.getpid(), False)
        await asyncio.sleep(0.12)
        assert app._window_close is True and prompt.exits == []
        prompt.is_running = True
        await asyncio.sleep(0.15)
        assert prompt.exits == [EOFError]
        close_intent.disarm(app)
    run(scenario)


def test_an_answer_given_while_the_session_was_starting_is_taken_when_it_is_ready(session_file):
    async def scenario():
        assert close_intent.deliver(session_file, 4242, True, "label", kill=lambda *a: None) is False    # not ready yet
        app = app_at_prompt()
        close_intent.arm(app, label)
        assert (app._window_close, app._exit_consolidate, app._exit_label) == (True, True, "label")
        close_intent.disarm(app)
    run(scenario)


def test_without_a_window_nothing_is_armed(tmp_path, monkeypatch):
    monkeypatch.delenv(close_intent.SESSION_FILE_ENV, raising=False)
    before = signal.getsignal(close_intent.SIGNAL)

    async def scenario():
        app = app_at_prompt()
        close_intent.arm(app, label)
        assert app._window_close is False and close_intent.adopt(app) is False
        close_intent.disarm(app)
    run(scenario)
    assert signal.getsignal(close_intent.SIGNAL) is before             # the terminal-only session is untouched


def test_the_window_and_the_session_use_this_one_channel():
    """Source contract: the window writes and signals through `deliver`, and no longer gives up on a silent Studio
    without trying it; the session arms it in its run loop and disarms before its shutdown."""
    from pathlib import Path
    import dream
    root = Path(dream.__file__).parent
    window = (root / "desktop" / "window.py").read_text()
    assert window.count("close_intent.deliver(self.discovery, self.child_pid, save, memory_label)") == 1
    assert "close_intent.deliver(self.discovery, launched, save, label)" in window     # the unanswered-Studio fallback
    assert "close_intent.clear(self.discovery)" in window
    assert "GLib.idle_add(self._close_failed, save, memory_label, launched)" in window
    app = (root / "tui" / "app.py").read_text()
    assert app.index("close_intent.arm(self, memory_label)") < app.index("close_intent.disarm(self)") < app.index(
        "    # --- the ask loop")
    assert app.count("close_intent.adopt(self)") == 2


# --- DREAM-693 ---------------------------------------------------------------------------------------------------


def test_a_process_that_does_not_catch_the_signal_is_never_sent_it(session_file):
    """A ready marker is only a file. Forged or stale, it must not get a starting session killed: the signal's
    default action ends a process that has no handler for it."""
    import subprocess
    import sys
    import time
    child = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "up\n"
        close_intent.mark_ready(session_file, child.pid)               # as a forged marker would say
        assert close_intent.catches_signal(child.pid) is False
        assert close_intent.deliver(session_file, child.pid, False) is False
        time.sleep(0.3)
        assert child.poll() is None                                    # alive: nothing was sent
        assert close_intent.read(session_file) == {"save": False, "label": ""}     # the answer waits on disk
    finally:
        child.kill()
        child.wait(10)
    assert close_intent.catches_signal(child.pid) is None              # no such process: unknown, not "yes"
    assert close_intent.catches_signal("not a pid") is None


def test_the_kernel_agrees_the_armed_session_catches_it_and_the_finished_one_does_not(session_file):
    async def scenario():
        app = app_at_prompt()
        assert close_intent.catches_signal(os.getpid()) is False
        close_intent.arm(app, label)
        assert close_intent.catches_signal(os.getpid()) is True
        close_intent.disarm(app)
        assert close_intent.catches_signal(os.getpid()) is False       # ignored from here on, and never sent again
        close_intent.mark_ready(session_file, os.getpid())             # a stale marker
        assert close_intent.deliver(session_file, os.getpid(), True) is False
    signal.signal(close_intent.SIGNAL, signal.SIG_DFL)
    run(scenario)


class Choice:
    """The prompt optimizer's Send/Edit screen, as far as the close needs it."""
    is_running = True

    def __init__(self):
        self.left = []

    def exit(self, **how):
        self.left.append(how)


def test_the_send_or_edit_screen_is_left_as_edit_so_nothing_is_sent(session_file):
    async def scenario():
        prompt, choice = Prompt(running=False), Choice()
        app = app_at_prompt(prompt)
        app._second_prompt = choice
        close_intent.arm(app, label)
        close_intent.deliver(session_file, os.getpid(), False)
        await asyncio.sleep(0.1)
        assert choice.left == [{"result": "edit"}] and prompt.exits == [] and app._window_close is True
        close_intent.disarm(app)
    run(scenario)


def test_a_session_off_the_main_thread_still_takes_the_answer_when_a_key_reaches_it(session_file):
    """`signal.signal` works only on the main thread. Such a session never says it is ready, so the window uses the
    terminal's own keys; the answer on disk is still read when Ctrl-D or Ctrl-C arrives."""
    import threading
    box = {}

    def worker():
        async def scenario():
            app = app_at_prompt()
            close_intent.arm(app, label)
            box["ready"] = close_intent.ready_pid(session_file)
            close_intent.write(session_file, True, "kept")
            box["adopted"] = close_intent.adopt(app)                   # what the loop does at Ctrl-D and Ctrl-C
            box["state"] = (app._window_close, app._exit_consolidate, app._exit_label)
            close_intent.disarm(app)
        asyncio.run(scenario())

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(15)
    assert box == {"ready": None, "adopted": True, "state": (True, True, "kept")}


def test_closing_wins_over_input_that_arrives_with_it_and_reaches_both_screens():
    """Source contract for the session's loop, which the pseudo-terminal tests run for real."""
    from pathlib import Path
    import dream
    app = (Path(dream.__file__).parent / "tui" / "app.py").read_text()
    arrived = app.index("incoming = await self._next_input()")
    checked = app.index('if getattr(self, "_window_close", False):', arrived)
    dispatched = app.index("if isinstance(incoming, AutomationReady):", arrived)
    assert arrived < checked < dispatched                              # checked before anything is dispatched
    assert "closing: what was just entered was not sent" in app[checked:dispatched]
    assert "self._second_prompt = choice" in app and "self._second_prompt = None" in app
    window = (Path(dream.__file__).parent / "desktop" / "window.py").read_text()
    assert "launched = self.child_pid" in window and "launched == self.child_pid" in window
    closing = window.index("        response = dialog.run()")
    assert window.index("            if not self.running:", closing) < window.index("            self.closing = True", closing)
