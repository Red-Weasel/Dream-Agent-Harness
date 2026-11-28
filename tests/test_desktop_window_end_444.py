"""DREAM-444: the launcher says how the desktop window ended when it did not close normally."""
from dream import config
from dream.desktop import launcher


def test_killed_or_failed_window_leaves_one_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, 'LOG_DIR', tmp_path / 'window-logs')
    launcher._record_end(0)
    assert not (tmp_path / 'window-logs').exists() and capsys.readouterr().err == ''
    launcher._record_end(-9)
    launcher._record_end(3)
    lines = (tmp_path / 'window-logs' / 'desktop-window.log').read_text().splitlines()
    assert len(lines) == 2 and lines[0].endswith('window was killed by SIGKILL') and lines[1].endswith('window exited with code 3')
    assert 'window was killed by SIGKILL' in capsys.readouterr().err
