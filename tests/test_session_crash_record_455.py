"""DREAM-455: a conversation process started by the background service leaves a record when a fatal signal ends it.

One died of SIGSEGV well into a turn and left only a kernel line."""
import subprocess
import sys
from pathlib import Path

from dream import config
from dream.desktop import crash_log, startup

ROOT = Path(__file__).resolve().parents[1]


def test_a_run_names_its_own_record_and_other_actions_do_not(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'LOG_DIR', tmp_path / 'logs-455')
    monkeypatch.setattr(sys, 'argv', ['startup', 'run', 'request.json', 'status.json'])
    path = startup._crash_record()
    assert path and Path(path).parent == tmp_path / 'logs-455' and Path(path).name.startswith('session-crash-')
    monkeypatch.setattr(sys, 'argv', ['startup', 'catalog'])
    assert startup._crash_record() is None


def test_the_record_is_removed_on_a_clean_exit_and_kept_after_a_fatal_signal(tmp_path, monkeypatch):
    monkeypatch.delenv(crash_log.ENV, raising=False)
    clean = tmp_path / 'clean.log'
    stop = crash_log.enable(str(clean))
    assert clean.exists()
    stop()
    assert not clean.exists()
    crashed = tmp_path / 'crashed.log'
    code = ("import sys, ctypes; from dream.desktop.crash_log import enable; enable(sys.argv[1]);\n"
            "def where_it_was(): ctypes.string_at(0)\n"
            "where_it_was()")
    result = subprocess.run([sys.executable, '-c', code, str(crashed)], cwd=ROOT, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode < 0, result
    record = crashed.read_text()
    assert 'Segmentation fault' in record and 'where_it_was' in record, record
