"""DREAM-457: every Dream process keeps off the processor cores listed as faulty, and what it starts inherits that."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHOW = ("import os, subprocess, sys; import dream; mine = sorted(os.sched_getaffinity(0)); "
        "child = subprocess.run([sys.executable, '-c', 'import os; print(sorted(os.sched_getaffinity(0)))'], "
        "capture_output=True, text=True).stdout.strip(); print(mine); print(child)")


def run(tmp_path, env=None, cpus=None):
    (tmp_path / 'data').mkdir(exist_ok=True)
    if cpus is not None:
        (tmp_path / 'data' / 'avoid-cpus.json').write_text(json.dumps({'cpus': cpus, 'why': 'test'}))
    base = {k: v for k, v in os.environ.items() if k != 'DREAM_AVOID_CPUS'}
    result = subprocess.run([sys.executable, '-c', SHOW], cwd=ROOT, capture_output=True, text=True, timeout=120,
                            env={**base, 'DREAM_ROOT': str(tmp_path), 'PYTHONPATH': str(ROOT), **(env or {})})
    assert result.returncode == 0, result.stderr[-1500:]
    mine, child = (json.loads(line) for line in result.stdout.strip().splitlines()[-2:])
    return mine, child


def test_listed_cores_are_dropped_and_inherited_and_no_list_changes_nothing(tmp_path):
    have = sorted(os.sched_getaffinity(0))
    if len(have) < 3:
        pytest.skip('needs at least three CPUs')
    assert run(tmp_path) == (have, have)                                  # no list: untouched
    skip = have[-2:]
    mine, child = run(tmp_path, cpus=skip)
    assert mine == have[:-2] and child == mine                            # dropped here and in what it starts
    mine, _ = run(tmp_path, cpus=skip, env={'DREAM_AVOID_CPUS': str(have[0])})
    assert mine == have[1:]                                               # the environment names its own list
    mine, _ = run(tmp_path, cpus=skip, env={'DREAM_AVOID_CPUS': ''})
    assert mine == have                                                   # and an empty one means none
    mine, _ = run(tmp_path, cpus=have)
    assert mine == have                                                   # never left with no CPU
    (tmp_path / 'data' / 'avoid-cpus.json').write_text('not json')
    assert run(tmp_path)[0] == have                                       # a broken file changes nothing
