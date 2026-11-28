"""DREAM-751: a pid file can outlive its engine, and process numbers come round again. Unload and the cleanup at a
session's end must not signal whatever program has the old number now. The "other program" is a real child process."""
import json
import subprocess
import sys
from unittest.mock import Mock

import pytest

from dream.desktop import startup
from dream.local import machx


@pytest.fixture
def stranger():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield process
    process.terminate()
    process.wait(timeout=10)


@pytest.mark.parametrize("args, engine", [
    (["./build/src/ie", "serve", "/models/m", "--port", "11435"], True),
    (["/opt/ie", "supervise", "--config", "x"], True),
    (machx._stamped(machx._command(["./build/src/ie", "serve", "/models/m"])), True),
    (["bash", "-lc", "source scripts/env.sh && exec ./build/src/ie supervise --config x"], True),
    (["rg", "ie serve", "notes.txt"], False),
    (["python3", "ie", "serve"], False),
    (["bash", "-c", "echo ie serve"], False),
    (None, False),
])
def test_only_a_real_engine_command_counts(monkeypatch, args, engine):
    monkeypatch.setattr(machx, "_cmdline", lambda _pid: args)
    assert machx.is_engine(4242) is engine


def test_unload_leaves_a_program_that_got_the_old_number_alone(monkeypatch, tmp_path, stranger):
    path = tmp_path / "machx.pid"
    path.write_text(str(stranger.pid))
    monkeypatch.setattr(machx, "_pid_file", lambda: path)
    monkeypatch.setattr(machx, "served_model_id", lambda: "started-by-hand")
    stop = Mock()
    monkeypatch.setattr(machx, "stop", stop)
    result = startup._unload_unleased()
    stop.assert_not_called()
    assert result["stopped"] is False and "was not started by Dream" in result["message"] and stranger.poll() is None


def test_the_end_of_a_session_leaves_it_alone_too(monkeypatch, tmp_path, stranger):
    path = tmp_path / "machx.pid"
    path.write_text(str(stranger.pid))
    marker = tmp_path / startup.LOADED_MARKER
    marker.write_text(json.dumps({"pid": stranger.pid}))
    monkeypatch.setattr(machx, "_pid_file", lambda: path)
    stop = Mock()
    monkeypatch.setattr(machx, "stop", stop)
    startup._stop_loaded_unleased(tmp_path / "status.json")
    stop.assert_not_called()
    assert stranger.poll() is None and not marker.exists()
