"""scripts/live_agent_trial.py: the parts that can be checked without a model. The trial itself spends a
provider subscription and is run by hand (docs/agents-and-builds.md, "Checking it live")."""
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'live_agent_trial.py'


@pytest.fixture
def trial():
    spec = importlib.util.spec_from_file_location('live_agent_trial', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)                   # importing it starts nothing and imports no dream module
    return module


def test_a_run_is_summarized_without_judging_it(trial, tmp_path):
    rows = [{'t': 0.7, 'kind': 'started', 'provider': 'anthropic', 'model': 'm'},
            {'t': 3.0, 'kind': 'call', 'name': 'agent_start', 'input': '{}'},
            {'t': 3.1, 'kind': 'agent', 'name': 'Verifier', 'state': 'running', 'model': 'other-model'},
            {'t': 9.0, 'kind': 'result', 'error': True, 'content': 'Invalid arguments for agent_wait: expected array'},
            {'t': 9.5, 'kind': 'call', 'name': 'agent_wait', 'input': '{}'},
            {'t': 20.0, 'kind': 'handed', 'name': 'Verifier', 'run': 'abcd', 'status': 'pending', 'chars': 2600},
            {'t': 21.0, 'kind': 'result', 'error': False, 'content': '{"phase": "P1", "verdict": "FAIL", "note": "x"}'},
            {'t': 30.0, 'kind': 'reply', 'text': 'The gate failed once.'},
            {'t': 30.1, 'kind': 'ended', 'ended': 'finished', 'seconds': 30}]
    log = tmp_path / 'log.jsonl'
    log.write_text('\n'.join(json.dumps(row) for row in rows) + '\n')
    text = trial.summarize(log)
    for words in ("agent 'Verifier' running on other-model", 'refused or failed: Invalid arguments for agent_wait',
                  'gate: {"phase": "P1", "verdict": "FAIL"', "ALSO handed over as a note: 'Verifier'",
                  'tool calls: {"agent_start": 1, "agent_wait": 1}', 'last reply: The gate failed once.',
                  'ended: {"ended": "finished"'):
        assert words in text, words
    assert trial.main(['read', str(tmp_path)]) == 0
    # a missing folder, a line cut short and a row without a time are answered, not raised
    assert trial.main(['read', str(tmp_path / 'no-such-run')]) == 1
    log.write_text(log.read_text() + '{"kind": "reply", "text": "no time on this row"}\n{"t": 31, "kind": "repl')
    assert 'last reply: no time on this row' in trial.summarize(log)


def test_it_names_the_model_it_will_spend_on_and_never_runs_outside_its_own_root(trial, tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as refused:        # no model named: nothing is started
        trial.main(['build', 'a small tool'])
    assert refused.value.code == 2 and '--model is required' in capsys.readouterr().err
    # the part that would start a conversation refuses any DREAM_ROOT but the trial's own
    monkeypatch.setenv('DREAM_ROOT', str(tmp_path / 'somewhere-else'))
    args = trial.argparse.Namespace(run=str(tmp_path / 'run'), provider='anthropic', model='m', minutes=1,
                                    command='ask', request='x')
    for wrong in (str(tmp_path / 'somewhere-else'), '', str(tmp_path / 'run')):
        monkeypatch.setenv('DREAM_ROOT', wrong)
        with pytest.raises(SystemExit, match="not the trial's own DREAM_ROOT"):
            asyncio.run(trial.child(args))
    # a real check, not an assert: it holds with assertions switched off (python -O), where the first version did not
    import subprocess
    import sys
    probe = ('import asyncio, argparse, importlib.util, sys\n'
             f'spec = importlib.util.spec_from_file_location("t", {str(SCRIPT)!r})\n'
             'm = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n'
             f'a = argparse.Namespace(run={str(tmp_path / "run")!r}, provider="anthropic", model="m", minutes=1, command="ask", request="x")\n'
             'asyncio.run(m.child(a))\n')
    done = subprocess.run([sys.executable, '-O', '-c', probe], capture_output=True, text=True,
                          env={'DREAM_ROOT': str(tmp_path / 'somewhere-else'), 'PATH': '/usr/bin:/bin'})
    assert done.returncode != 0 and "not the trial's own DREAM_ROOT" in done.stderr and 'dream' not in done.stdout
    # the trial's root may not be a link to somewhere else
    (tmp_path / 'run').mkdir()
    (tmp_path / 'elsewhere').mkdir()
    (tmp_path / 'run' / 'root').symlink_to(tmp_path / 'elsewhere')
    monkeypatch.setenv('DREAM_ROOT', str(tmp_path / 'run' / 'root'))
    with pytest.raises(SystemExit, match="not the trial's own DREAM_ROOT"):
        asyncio.run(trial.child(args))
    # and what it switches off and never passes on is stated in one place
    assert trial.OFF['DREAM_GUI'] == '0' and 'DREAM_AGENTS_PATH' in trial.DROPPED and 'sandman.json' not in trial.COPIED
    for name in ('PYTHONOPTIMIZE', 'DREAM_EXTENSION_SETTINGS', 'DREAM_BOTS_ROOT'):
        assert name in trial.DROPPED, name
