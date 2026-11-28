import json
import pytest

from dream.context_eval import main, summarize


def test_comparison_retains_unknown_timings_and_does_not_invent_fact_scores():
    result = summarize([{'event': 'context_request', 'prompt_tokens': 100}], finished=False, response='BLUE')
    assert result['prefill_seconds'] is None and result['reread_tokens'] is None
    assert result['facts_lost'] is None and result['facts_invented'] is None
    assert result['model_finished'] is False


def test_comparison_uses_reported_cache_cost_and_configured_fact_evidence():
    rows = [{'event': 'context_request', 'prompt_tokens': 100, 'reread_tokens': 25, 'prefill_ms': 250},
            {'event': 'context_edit'}, {'event': 'context_edit_backstop'}]
    result = summarize(rows, finished=True, response='BLUE invented: RED',
                       fact_checks={'required': ['BLUE', 'GREEN'], 'forbidden': ['RED']})
    assert result['facts_lost'] == ['GREEN'] and result['facts_invented'] == ['RED']
    assert result['prefill_seconds'] == .25 and result['reread_tokens'] == 25
    assert result['edits'] == result['backstops'] == 1


def test_default_evaluation_prints_plan_without_creating_files_or_running_models(tmp_path, capsys):
    task = tmp_path / 'task.txt'; task.write_text('Build and verify the fixture')
    output = tmp_path / 'results'
    main(['--task-file', str(task), '--output', str(output), '--model', 'already-running-model'])
    plan = json.loads(capsys.readouterr().out)
    assert plan['run_live'] is False and len(plan['modes']) == 3
    assert not output.exists()


@pytest.mark.parametrize('extra', [[], ['--run-live'], ['--run-live', '--max-seconds', '0']])
def test_hidden_case_cannot_bypass_live_gates_or_isolated_root(tmp_path, monkeypatch, extra):
    from dream import context_eval
    async def forbidden(_): pytest.fail('a refused trial must not start inference')
    monkeypatch.setattr(context_eval, '_case', forbidden)
    monkeypatch.setenv('DREAM_ROOT', str(tmp_path / 'owner-data'))
    task = tmp_path / 'task.txt'; task.write_text('Task')
    with pytest.raises(SystemExit):
        main(['--case', 'self-edit', '--task-file', str(task), '--output', str(tmp_path / 'out'),
              '--model', 'fixture', *extra])
    assert not (tmp_path / 'owner-data').exists()


def test_live_children_clear_parent_database_overrides_and_require_live_flag(tmp_path, monkeypatch):
    from dream import context_eval
    task = tmp_path / 'task.txt'; task.write_text('Task')
    output = tmp_path / 'out'
    monkeypatch.setenv('DREAM_LIBRARY_DB', '/private/owner/library.db')
    monkeypatch.setenv('DREAM_DB', '/private/owner/memory.db')
    monkeypatch.setenv('DREAM_MACHX_URL', 'http://127.0.0.1:11435/v1')
    seen = []
    def child(command, *, env, **kwargs):
        assert '--run-live' in command
        assert 'DREAM_DB' not in env and 'DREAM_LIBRARY_DB' not in env
        mode = command[command.index('--case') + 1]
        assert env['DREAM_ROOT'] == str(output / mode / 'home')
        (output / mode / 'result.json').write_text(json.dumps({'mode': mode, 'model_finished': False}))
        seen.append(mode)
    monkeypatch.setattr(context_eval.subprocess, 'run', child)
    main(['--task-file', str(task), '--output', str(output), '--model', 'fixture', '--run-live'])
    assert seen == ['compact', 'handoff', 'self-edit']


def test_remote_endpoint_never_dispatches_live_case(tmp_path, monkeypatch):
    from dream import context_eval
    async def forbidden(_): pytest.fail('remote trial started')
    monkeypatch.setattr(context_eval, '_case', forbidden)
    monkeypatch.setenv('DREAM_MACHX_URL', 'https://remote.test/v1')
    task = tmp_path / 'task.txt'; task.write_text('Task')
    with pytest.raises(SystemExit):
        main(['--case', 'compact', '--task-file', str(task), '--output', str(tmp_path / 'out'),
              '--model', 'fixture', '--run-live'])
