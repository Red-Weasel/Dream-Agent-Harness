"""DREAM-687, end to end: the real Dream terminal session in a real pseudo-terminal, started the way the desktop
window starts one (its private discovery file in the environment), closed the way the window now closes one when
Studio is not there: the owner's answer in the private file, then the signal. A scripted model; nothing is loaded."""
from __future__ import annotations

import fcntl
import os
import struct
import subprocess
import sys
import termios
import time

import pty

from dream.desktop import close_intent
from test_pty_e2e import DRIVER, _drain, _wait_for

QUESTION = b"commit this session"


def session(tmp_path):
    private = tmp_path / "window"
    private.mkdir(mode=0o700)
    session_file = private / "session.json"
    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 130, 0, 0))
    env = {**os.environ, "DREAM_ROOT": str(tmp_path), "DREAM_MONITOR": "1", "TERM": "xterm-256color", "DREAM_GUI": "0",
           "DREAM_SEMANTIC_MEMORY": "0", "DREAM_RERANK": "0", "DREAM_DB": str(tmp_path / "data" / "dream.db"),
           "DREAM_LIBRARY_DB": str(tmp_path / "data" / "library" / "library.db"),
           "DREAM_EXTENSION_SETTINGS": str(tmp_path / "extensions.json"), "DREAM_MCP_CONFIG": str(tmp_path / "mcp.json"),
           "DREAM_PLUGINS_DIR": str(tmp_path / "plugins"), close_intent.SESSION_FILE_ENV: str(session_file)}
    env.pop("DREAM_CONSOLIDATE", None)
    proc = subprocess.Popen([sys.executable, str(DRIVER)], stdin=slave, stdout=slave, stderr=slave, env=env,
                            close_fds=True)
    os.close(slave)
    return proc, master, session_file


def ready(proc, master, buf, state, session_file):
    assert _wait_for(master, buf, b"Dream", 45, state), "TUI never booted"
    assert _wait_for(master, buf, b"you", 15, state), "prompt never appeared"
    end = time.time() + 15
    while close_intent.ready_pid(session_file) != proc.pid and time.time() < end:
        _drain(master, buf, 0.1, state)
    assert close_intent.ready_pid(session_file) == proc.pid, "the session never said it was ready for the window's close"


def finish(proc, master):
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)
    os.close(master)


def test_closing_at_the_prompt_leaves_at_once_with_text_typed_and_asks_nothing(tmp_path):
    proc, master, session_file = session(tmp_path)
    buf, state = bytearray(), {"cpr_seen_at": 0}
    try:
        ready(proc, master, buf, state, session_file)
        os.write(master, b"half a thought, not sent")                 # Ctrl-D would only have deleted a character
        _drain(master, buf, 0.5, state)
        started = time.time()
        assert close_intent.deliver(session_file, proc.pid, False) is True
        while proc.poll() is None and time.time() - started < 20:
            _drain(master, buf, 0.2, state)
        assert proc.poll() == 0, bytes(buf[-600:])
        assert QUESTION not in buf                                     # the owner already answered, in the window
        assert close_intent.ready_pid(session_file) is None
    finally:
        finish(proc, master)


def test_closing_during_a_turn_lets_the_turn_finish_and_then_leaves(tmp_path):
    proc, master, session_file = session(tmp_path)
    buf, state = bytearray(), {"cpr_seen_at": 0}
    try:
        ready(proc, master, buf, state, session_file)
        os.write(master, b"hello\n")
        assert _wait_for(master, buf, b"t/s live", 20, state), "the turn never streamed"
        assert close_intent.deliver(session_file, proc.pid, False) is True
        _drain(master, buf, 0.5, state)
        assert proc.poll() is None                                     # not cut off: the turn is still running
        started = time.time()
        while proc.poll() is None and time.time() - started < 30:
            _drain(master, buf, 0.2, state)
        assert proc.poll() == 0, bytes(buf[-600:])
        assert b"gen 30.0 t/s" in buf                                  # the turn ran to its end
        assert QUESTION not in buf
    finally:
        finish(proc, master)
