"""DREAM-828: semantic search is a switch in Settings that says whether it is installed, and installs it.

The owner, 2026-12-01: the explainer video speaks of semantic search as something to turn on: [feedback]. It was on in name for everyone and installed for almost no one: a plain install carries neither the optional
packages nor the model, nothing on screen said so, and Dream quietly used keyword search."""
import json
import os
import sys
import types

import pytest

from dream import config
from dream.core import profiles, settings
from dream.gui import settings_panel
from dream.memory import semantic_setup


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path / 'runtime-settings.json')
    monkeypatch.setattr(config, 'EMBED_CACHE', str(tmp_path / 'embeddings'))
    monkeypatch.setattr(config, 'EMBED_MODEL', 'google/embeddinggemma-2')
    monkeypatch.setattr(config, 'EMBED_REVISION', None)
    monkeypatch.setattr(config, 'SEMANTIC_MEMORY', True)
    monkeypatch.delenv('DREAM_SEMANTIC_MEMORY', raising=False)
    monkeypatch.setattr(semantic_setup, 'packages_installed', lambda: False)
    return tmp_path


def put_weights(root):
    revision = semantic_setup.GEMMA_REVISIONS['google/embeddinggemma-2']
    snapshot = root / 'embeddings' / 'models--google--embeddinggemma-2' / 'snapshots' / revision
    snapshot.mkdir(parents=True)
    (snapshot / 'config.json').write_text('{}')
    (snapshot / 'model.safetensors').write_bytes(b'x')


def row():
    view = settings_panel.view(provider='machx', model=None, include_engine_layout=False)
    memory = next(s for s in view['sections'] if s['id'] == 'memory')
    return next(r for r in memory['rows'] if r['key'] == 'behaviour.semantic_search')


def test_what_is_on_disk_decides_installed_and_nothing_is_loaded(isolated, monkeypatch):
    before = set(sys.modules)
    assert semantic_setup.state() == {'installed': False, 'packages': False, 'weights': False, 'job': None,
                                      'enabled': True, 'env_off': False}
    put_weights(isolated)
    assert semantic_setup.weights_present() and not semantic_setup.state()['installed']     # packages still missing
    monkeypatch.setattr(semantic_setup, 'packages_installed', lambda: True)
    assert semantic_setup.state()['installed'] is True
    assert not {'torch', 'sentence_transformers'} & (set(sys.modules) - before)


def test_a_new_install_reads_off_and_says_why(isolated):
    shown = row()
    assert shown['value'] is False and shown['edit'] == {'kind': 'switch'} and shown['busy'] is False
    assert shown['label'] == 'Semantic search' and 'Not installed: Dream is using keyword search' in shown['help']
    assert shown['scopes'] == ['global']


def test_switching_it_on_installs_it_once(isolated, monkeypatch):
    started = []
    monkeypatch.setattr(semantic_setup, 'start', lambda: started.append(1))
    saved = settings_panel.save('behaviour.semantic_search', True)
    assert started == [1] and saved['key'] == 'behaviour.semantic_search' and 'restart Dream' in saved['applies']
    assert json.loads((isolated / 'runtime-settings.json').read_text())['behaviour']['semantic_search'] is True
    put_weights(isolated)
    monkeypatch.setattr(semantic_setup, 'packages_installed', lambda: True)
    settings_panel.save('behaviour.semantic_search', True)
    assert started == [1]                                   # installed: nothing to start
    assert row()['value'] is True and 'Installed and on.' in row()['help']


def test_switching_it_off_is_what_the_engine_reads(isolated, monkeypatch):
    put_weights(isolated)
    monkeypatch.setattr(semantic_setup, 'packages_installed', lambda: True)
    assert settings.semantic_search() is True
    settings_panel.save('behaviour.semantic_search', False)
    assert settings.semantic_search() is False
    shown = row()
    assert shown['value'] is False and 'Installed and switched off' in shown['help'] and shown['origin'] == 'global'
    settings_panel.save('behaviour.semantic_search', None)                # Reset: back to the default
    assert settings.semantic_search() is True and row()['value'] is True
    with pytest.raises(ValueError, match='choose on or off'):
        settings_panel.save('behaviour.semantic_search', 'yes')
    with pytest.raises(ValueError, match='global scope'):
        settings_panel.save('behaviour.semantic_search', True, scope='project')


def test_the_environment_still_decides_and_then_the_row_is_not_offered(isolated, monkeypatch):
    monkeypatch.setattr(config, 'SEMANTIC_MEMORY', False)
    assert settings.semantic_search() is False
    monkeypatch.setenv('DREAM_SEMANTIC_MEMORY', '0')
    view = settings_panel.view(provider='machx', model=None, include_engine_layout=False)
    assert not any(r['key'] == 'behaviour.semantic_search' for s in view['sections'] for r in s['rows'])


def test_the_row_follows_a_running_a_failed_and_a_finished_install(isolated, monkeypatch):
    settings_panel.save('behaviour.semantic_search', False)       # no install is started by these saves
    settings.set_value('behaviour.semantic_search', 'on')
    semantic_setup._write(state='running', step='download', pid=os.getpid(), started=1.0)
    shown = row()
    assert shown['busy'] is True and shown['value'] is True and 'Installing now: downloading the model' in shown['help']
    semantic_setup._write(state='running', step='download', pid=2 ** 22 + 12345, started=1.0)      # no such process
    shown = row()
    assert shown['busy'] is False and shown['value'] is False
    assert 'did not finish: the install stopped before it finished' in shown['help']
    put_weights(isolated)
    monkeypatch.setattr(semantic_setup, 'packages_installed', lambda: True)
    semantic_setup._write(state='done', step='probe', started=1.0, finished=settings_panel._STARTED + 5)
    assert 'Installed. Restart Dream to start using it.' in row()['help']
    semantic_setup._write(state='done', step='probe', started=1.0, finished=settings_panel._STARTED - 5)
    assert 'Installed and on.' in row()['help']


def test_the_packages_come_from_the_lock_file_and_nothing_installed_is_removed(isolated, monkeypatch):
    monkeypatch.setattr(semantic_setup.shutil, 'which', lambda name: '/usr/bin/uv')
    command, env, folder = semantic_setup.install_command()
    assert command == ['/usr/bin/uv', 'sync', '--locked', '--inexact', '--extra', 'gemma']
    assert env == {'UV_PROJECT_ENVIRONMENT': sys.prefix} and folder == str(config.PKG_DIR.parent)
    monkeypatch.setattr(config, 'PKG_DIR', isolated / 'site-packages' / 'dream')          # no lock file beside it
    command, env, _ = semantic_setup.install_command()
    assert command[:5] == ['/usr/bin/uv', 'pip', 'install', '--python', sys.executable]
    assert semantic_setup.CPU_INDEX in command and any(c.startswith('torch') for c in command) and env == {}
    monkeypatch.setattr(semantic_setup.shutil, 'which', lambda name: None)
    command, _, _ = semantic_setup.install_command()
    assert command[:4] == [sys.executable, '-m', 'pip', 'install'] and semantic_setup.CPU_INDEX in command


def test_the_install_runs_each_step_and_records_how_it_ended(isolated, monkeypatch):
    ran, installed = [], []
    monkeypatch.setattr(semantic_setup, 'packages_installed', lambda: bool(installed))

    def run(command, env, cwd, what):
        ran.append(what)
        installed.append(1)
    monkeypatch.setattr(semantic_setup, '_run', run)
    hub = types.ModuleType('huggingface_hub')
    hub.snapshot_download = lambda *a, **k: (ran.append(('download', k['revision'], k['cache_dir'])), put_weights(isolated))
    monkeypatch.setitem(sys.modules, 'huggingface_hub', hub)
    assert semantic_setup.run_install() == 0
    assert ran == ['installing the packages',
                   ('download', semantic_setup.GEMMA_REVISIONS['google/embeddinggemma-2'], config.EMBED_CACHE),
                   'checking that it works']
    assert semantic_setup.job()['state'] == 'done' and semantic_setup.state()['installed'] is True

    def refused(*a, **k):
        raise RuntimeError('checking that it works failed (exit 1); the details are in the log')
    monkeypatch.setattr(semantic_setup, '_run', refused)
    assert semantic_setup.run_install() == 1
    failed = semantic_setup.job()
    assert failed['state'] == 'failed' and failed['step'] == 'probe' and 'checking that it works failed' in failed['message']


def test_a_second_start_while_one_runs_starts_nothing(isolated, monkeypatch):
    semantic_setup._write(state='running', step='packages', pid=os.getpid(), started=1.0)
    monkeypatch.setattr(semantic_setup.subprocess, 'Popen', lambda *a, **k: pytest.fail('a second install was started'))
    assert semantic_setup.start()['job']['state'] == 'running'


def test_the_engine_asks_the_switch_not_only_the_environment():
    import inspect
    from dream.core import engine
    source = inspect.getsource(engine)
    assert 'if semantic_search():' in source and 'if config.SEMANTIC_MEMORY' not in source
