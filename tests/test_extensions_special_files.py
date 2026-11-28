"""Settings reads must refuse special files without waiting or leaking handles."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dream import extensions


@pytest.mark.parametrize('symlink', [False, True])
def test_fifo_settings_refuse_promptly_across_read_and_write_gates(tmp_path, symlink):
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo)
    path = tmp_path / 'settings.json' if symlink else fifo
    if symlink:
        path.symlink_to(fifo)
    # A process deadline makes a regression fail instead of wedging pytest.
    script = '''
import os, sys
from pathlib import Path
from dream import extensions
os.environ['DREAM_EXTENSION_SETTINGS'] = sys.argv[1]
before = len(list(Path('/proc/self/fd').iterdir()))
for _ in range(20):
    try:
        extensions.settings()
    except extensions.SettingsError:
        pass
    else:
        raise AssertionError('special file accepted')
assert len(list(Path('/proc/self/fd').iterdir())) == before
assert not extensions.is_enabled('tool:fixture')
assert extensions.usage('tool:fixture')['state'] == 'unavailable'
assert not extensions.record_usage('tool:fixture', 'attempted')
try:
    extensions.set_enabled('tool:fixture', True)
except extensions.SettingsError:
    pass
else:
    raise AssertionError('special file overwritten')
'''
    result = subprocess.run([sys.executable, '-B', '-c', script, str(path)],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert fifo.is_fifo()


@pytest.mark.parametrize('kind', ['directory', 'invalid', 'oversize', 'deep', 'regular'])
def test_settings_reads_close_handles_and_do_not_replace_input(tmp_path, monkeypatch, kind):
    path = tmp_path / 'settings.json'
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(path))
    monkeypatch.setattr(extensions, 'MAX_SETTINGS_BYTES', 4096)
    if kind == 'directory':
        path.mkdir()
    else:
        content = {'regular': '{"version":1}', 'invalid': '{',
                   'oversize': ' ' * 4097, 'deep': '[' * 1500 + '0' + ']' * 1500}[kind]
        path.write_text(content)
    before = len(list(Path('/proc/self/fd').iterdir()))
    for _ in range(20):
        if kind == 'regular':
            assert extensions.settings()['version'] == 1
        else:
            with pytest.raises(extensions.SettingsError):
                extensions.settings()
    assert len(list(Path('/proc/self/fd').iterdir())) == before
    if kind != 'directory':
        assert path.read_text() == content


def test_regular_settings_symlink_and_missing_defaults_remain_supported(tmp_path, monkeypatch):
    path = tmp_path / 'settings.json'
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(path))
    assert extensions.settings() == extensions._empty()
    target = tmp_path / 'target.json'
    target.write_text(json.dumps({'version': 1, 'overrides': {'tool:fixture': False}}))
    path.symlink_to(target)
    assert extensions.is_enabled('tool:fixture') is False


@pytest.mark.parametrize('event,allowed', [('session_start', True), ('session_end', True), ('before_tool', False)])
async def test_deep_settings_become_hook_settings_outcome(tmp_path, monkeypatch, event, allowed):
    from dream.hooks import run_hooks

    path = tmp_path / 'settings.json'
    depth = max(20_000, sys.getrecursionlimit() + 100)
    path.write_text('{"version":1,"extra":' + '[' * depth + '0' + ']' * depth + '}')
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(path))
    report = await run_hooks(event, {'session': 'fixture'})
    assert report.allowed is allowed
    assert len(report.outcomes) == 1
    assert report.outcomes[0].id == 'hooks:settings'
    assert report.outcomes[0].status != 'completed'


def test_opened_descriptor_is_closed_when_stat_fails(tmp_path, monkeypatch):
    path = tmp_path / 'settings.json'
    path.write_text('{"version":1}')
    monkeypatch.setenv('DREAM_EXTENSION_SETTINGS', str(path))
    before = len(list(Path('/proc/self/fd').iterdir()))

    def failed_stat(fd):
        raise OSError('synthetic descriptor failure')

    monkeypatch.setattr(extensions.os, 'fstat', failed_stat)
    with pytest.raises(extensions.SettingsError, match='unreadable'):
        extensions.settings()
    assert len(list(Path('/proc/self/fd').iterdir())) == before
