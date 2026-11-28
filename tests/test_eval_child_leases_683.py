"""DREAM-683: a test run's evaluation child keeps its inference leases inside its own run folder, never in this
computer's real lease folder; outside a test run the shared folder still reaches it."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dream import local_harness_eval as local
from dream.core import inference_coordination as leases

CHILD = "import json; from dream.core.inference_coordination import lease_root; print(json.dumps(str(lease_root())))"


def config():
    return local.LocalEvalConfig('http://127.0.0.1:9/v1', 'synthetic-fixture', max_wall_seconds=5)


def test_under_a_test_run_the_child_resolves_its_own_folder_not_the_real_one(tmp_path):
    assert os.environ.get('PYTEST_CURRENT_TEST') or os.environ.get('PYTEST_VERSION')
    run = tmp_path / 'run'
    env = local.child_environment(run, config())
    assert env['DREAM_INFERENCE_LEASE_DIR'] == str(run.resolve() / 'leases')
    assert 'PYTEST_CURRENT_TEST' not in env and 'PYTEST_VERSION' not in env
    for name in ('home', 'config', 'cache', 'data-home', 'runtime'):
        (run / name).mkdir(mode=0o700, parents=True)
    seen = subprocess.run([sys.executable, '-I', '-c', 'import sys; sys.path.insert(0, %r); %s' % (env['PYTHONPATH'], CHILD)],
                          env=env, cwd=run, capture_output=True, text=True, timeout=60)
    assert seen.returncode == 0, seen.stderr
    resolved = Path(json.loads(seen.stdout))
    real = Path('/tmp') / f'dream-inference-{os.getuid()}'
    assert resolved == run.resolve() / 'leases' and resolved != real and real not in resolved.parents


def test_two_runs_have_two_folders_and_a_real_run_keeps_the_shared_one(tmp_path, monkeypatch):
    first = local.child_environment(tmp_path / 'one', config())['DREAM_INFERENCE_LEASE_DIR']
    second = local.child_environment(tmp_path / 'two', config())['DREAM_INFERENCE_LEASE_DIR']
    assert first != second
    for key in ('PYTEST_CURRENT_TEST', 'PYTEST_VERSION'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv('DREAM_INFERENCE_LEASE_DIR', raising=False)
    plain = local.child_environment(tmp_path / 'three', config())
    assert 'DREAM_INFERENCE_LEASE_DIR' not in plain                 # a real run: the computer's shared folder, as before
    monkeypatch.setenv('DREAM_INFERENCE_LEASE_DIR', str(tmp_path / 'shared'))
    assert local.child_environment(tmp_path / 'four', config())['DREAM_INFERENCE_LEASE_DIR'] == str(tmp_path / 'shared')
    assert leases.LEASE_DIR_ENV == 'DREAM_INFERENCE_LEASE_DIR'
