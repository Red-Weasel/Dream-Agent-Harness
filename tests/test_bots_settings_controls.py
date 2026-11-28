"""Runner preferences and ceilings: private fixtures, real persistence boundaries."""
import fcntl
import json
import multiprocessing
import os
import stat
import time

import pytest

from dream.bots import paths, settings
from dream.bots.engines import Engines


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_BOTS_ROOT', str(tmp_path / 'bots'))
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def test_legacy_file_loads_new_defaults_and_partial_preferences_survive_restart():
    path = paths.runner_settings()
    path.parent.mkdir(parents=True)
    legacy = {'version': 1, 'style': 'rings', 'engines': {'grok': {'model': 'grok-4.7', 'effort': 'high'}}}
    path.write_text(json.dumps(legacy))
    before = path.read_bytes()
    loaded = settings.read()
    assert loaded['preferences']['theme'] == 'dark'
    assert loaded['preferences']['ask_before_purchases'] is True
    assert loaded['engines']['grok']['context_window'] is None
    assert path.read_bytes() == before
    settings.save({'preferences': {'theme': 'light', 'show_tool_activity': False}})
    result = settings.save({'preferences': {'accent': 'black'}})
    assert settings.read() == result
    assert result['preferences']['theme'] == 'light'
    assert result['preferences']['show_tool_activity'] is False
    assert result['engines']['grok']['model'] == 'grok-4.7'
    assert result['style'] == 'rings'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize('patch', [
    {'preferences': {'theme': 'blue'}}, {'preferences': {'accent': 'purple'}},
    {'preferences': {'stream_replies': 1}}, {'preferences': {'show_tool_activity': None}},
    {'preferences': {'ask_before_external_email': 'true'}}, {'preferences': {'unknown': True}},
    *[{'engines': {'grok': {'context_window': x}}} for x in (True, 4095, 2_000_001, 8192.0, '8192', float('nan'))],
    *[{'engines': {'grok': {'max_output_tokens': x}}} for x in (False, 15, 128001, float('inf'), '2048')],
    {'engines': {'grok': {'context_window': 4096, 'max_output_tokens': 4096}}},
    {'engines': {'codex': {'max_output_tokens': 1000}}},
    {'engines': {'claude': {'model': 'claude-haiku-4-5', 'effort': 'high', 'max_output_tokens': 2048}}},
])
def test_invalid_patch_never_changes_existing_bytes(patch):
    settings.save({'preferences': {'theme': 'light'}})
    before = paths.runner_settings().read_bytes()
    with pytest.raises(ValueError):
        settings.save(patch)
    assert paths.runner_settings().read_bytes() == before


@pytest.mark.parametrize('raw', ['{bad', '{"version":2}', '{"version":true}',
    '{"version":1,"style":"rings","style":"clouds"}',
    '{"version":1,"preferences":{"stream_replies":NaN}}'])
def test_damaged_settings_refuse_partial_save_without_erasing_original(raw):
    path = paths.runner_settings()
    path.parent.mkdir(parents=True)
    path.write_text(raw)
    assert settings.read()['problems']
    with pytest.raises(ValueError, match='repair|restore'):
        settings.save({'style': 'rings'})
    assert path.read_text() == raw


def test_atomic_replace_failure_preserves_original(monkeypatch):
    settings.save({'style': 'rings'})
    before = paths.runner_settings().read_bytes()
    def fail(*args):
        raise OSError('fixture replace failure')
    monkeypatch.setattr(settings.os, 'replace', fail)
    with pytest.raises(OSError, match='replace failure'):
        settings.save({'preferences': {'theme': 'light'}})
    assert paths.runner_settings().read_bytes() == before
    assert not list(paths.runner_settings().parent.glob('.settings-*.json'))


def _save_process(root, patch, ready, start, results):
    os.environ['DREAM_BOTS_ROOT'] = root
    ready.put(True)
    start.wait(5)
    try:
        settings.save(patch)
        results.put(None)
    except Exception as exc:
        results.put(type(exc).__name__)


def test_concurrent_process_partial_saves_are_merged(tmp_path):
    settings.save({'style': 'rings'})
    context = multiprocessing.get_context('fork')
    ready, results, start = context.Queue(), context.Queue(), context.Event()
    patches = [{'preferences': {'theme': 'light'}}, {'preferences': {'accent': 'black'}},
               {'engines': {'grok': {'context_window': 8192}}},
               {'engines': {'gemini': {'max_output_tokens': 2048}}}]
    workers = [context.Process(target=_save_process, args=(str(paths.root()), p, ready, start, results)) for p in patches]
    for worker in workers:
        worker.start()
    try:
        for _ in workers:
            assert ready.get(timeout=5)
        start.set()
        assert [results.get(timeout=5) for _ in workers] == [None] * len(workers)
    finally:
        for worker in workers:
            worker.join(5)
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
    result = settings.read()
    assert result['preferences']['theme'] == 'light' and result['preferences']['accent'] == 'black'
    assert result['engines']['grok']['context_window'] == 8192
    assert result['engines']['gemini']['max_output_tokens'] == 2048
    assert result['style'] == 'rings'


def test_lock_timeout_is_bounded_and_has_no_delayed_write(monkeypatch):
    settings.save({'style': 'rings'})
    before = paths.runner_settings().read_bytes()
    monkeypatch.setattr(settings, 'LOCK_TIMEOUT', .05)
    with paths.runner_settings().with_name('.settings.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            settings.save({'style': 'clouds'})
        assert time.monotonic() - started < .5
    assert paths.runner_settings().read_bytes() == before


def test_limits_exposed_and_clearing_restores_defaults():
    saved = settings.save({'engines': {'grok': {'context_window': 8192, 'max_output_tokens': 2048}}})
    engines = Engines(serving=lambda: False, loaded=lambda: False, served=lambda: None)
    rows = engines.models(saved['engines'])
    assert rows['grok']['context_window'] == 8192 and rows['grok']['max_output_tokens'] == 2048
    assert rows['grok']['output_limit_supported'] is True
    assert rows['codex']['output_limit_supported'] is False
    assert rows['grok']['limits']['context_min'] == 4096
    saved = settings.save({'engines': {'grok': {'context_window': None, 'max_output_tokens': None}}})
    assert saved['engines']['grok']['context_window'] is None
    assert saved['engines']['grok']['max_output_tokens'] is None
