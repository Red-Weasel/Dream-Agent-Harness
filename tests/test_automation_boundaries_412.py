"""Rust-audit automation regressions; fixture state only, no model requests."""
import json
from types import SimpleNamespace

import pytest

from dream import config
from dream.core.backends.base import Event
from dream.core.session_automation_state import AutomationState
from dream.core.session_goal import GoalController
from dream.core.session_schedule import parse_loop
from dream.tools import automation_tools
from dream.tools.context import bind_context
from test_council_handoff import engine
from test_session_automation_integration import app


@pytest.mark.parametrize('text', ['5ſ check', 'check every 2 ſeconds',
                                  'check every 2 mİnutes', 'check every 2 mınutes'])
def test_unicode_interval_units_are_actionable_refusals(text):
    with pytest.raises(ValueError, match='unit'):
        parse_loop(text)


@pytest.mark.parametrize('argument', ['delete', 'delete ', 'delete\t', ' delete\n '])
def test_delete_without_id_never_creates_a_loop(app, argument):
    runtime = app._automation()
    with pytest.raises(ValueError, match='delete.*ID'):
        runtime.command('loop', argument)
    assert runtime.scheduler.listing() == []


def test_delete_supports_whitespace_between_command_and_id(app):
    runtime = app._automation()
    job = runtime.command('loop', '5m check')
    result = runtime.command('loop', ' delete\t' + job['id'] + ' ')
    assert result['state'] == 'cancelled'
    assert len(runtime.scheduler.listing()) == 1


def test_checkpoint_directory_has_checkpoint_error():
    store = AutomationState('fixture')
    try:
        (config.DATA_DIR / 'session-automation' / 'fixture.json').mkdir()
        with pytest.raises(ValueError, match='Invalid or oversized automation checkpoint'):
            store.read()
    finally:
        store.close()


@pytest.mark.parametrize('number', ['1e400', '-1e400', '9' * 400 + '.0', 'NaN', 'Infinity', '-Infinity'])
def test_checkpoint_rejects_nonfinite_numbers_even_in_unused_fields(number):
    store = AutomationState('fixture')
    try:
        path = config.DATA_DIR / 'session-automation' / 'fixture.json'
        path.write_text('{"schema":1,"session_id":"fixture","unused":' + number + '}')
        with pytest.raises(ValueError, match='Nonfinite checkpoint'):
            store.read()
    finally:
        store.close()


@pytest.mark.parametrize('missing', ['scheduler', 'goal'])
async def test_cron_list_returns_error_for_incomplete_saved_checkpoint(app, missing):
    runtime = app._automation()
    saved = runtime.snapshot()
    runtime.close()
    app._session_automation = None
    del saved[missing]
    path = config.DATA_DIR / 'session-automation' / (app.engine.session_id + '.json')
    path.write_text(json.dumps(saved))
    with bind_context(app.engine._tool_context):
        result = await automation_tools.cron_list.handler({})
    assert result['is_error'] is True
    assert missing in result['content'][0]['text']


async def _evaluate(*args):
    return {'verdict': 'not_met', 'reason': 'The test still fails.'}


@pytest.mark.parametrize('event', ['pause', 'interrupted', 'transient', 'restore'])
async def test_operational_status_is_not_described_as_evaluation(event):
    goal = GoalController('fixture', '/tmp/workspace', evaluator=_evaluate, clock=lambda: 100)
    goal.set('Tests pass')
    goal.next_prompt()
    if event == 'pause':
        goal.pause('Owner requested a pause')
    elif event == 'restore':
        goal.restore({**goal.snapshot(), 'state': 'paused'})
    else:
        await goal.after_turn([], success=False, interrupted=event == 'interrupted',
                              failure='transient' if event == 'transient' else None)
    goal.owner_input()
    prompt = goal.next_prompt()
    assert 'Latest evaluation:' not in prompt


async def test_latest_actual_evaluation_survives_pause_but_not_replacement():
    goal = GoalController('fixture', '/tmp/workspace', evaluator=_evaluate)
    goal.set('Tests pass')
    goal.next_prompt()
    await goal.after_turn([], tool_calls=1)
    goal.pause('Owner requested a pause')
    goal.owner_input()
    prompt = goal.next_prompt()
    assert 'Latest evaluation: The test still fails.' in prompt
    assert 'Owner requested a pause' not in prompt
    goal.set('Different goal')
    assert 'Latest evaluation:' not in goal.next_prompt()


async def test_real_engine_transcript_supplies_calls_and_results_to_evaluator(app, engine, monkeypatch):
    from dream.core import engine as engine_module
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)
    monkeypatch.setattr(engine_module, 'in_thread', inline)
    monkeypatch.setattr(engine, '_runtime_context_note', lambda: '')
    class Backend:
        async def ask(self, prompt):
            yield Event('thinking', 'private thinking must not become evidence')
            yield Event('tool_use', {'name': 'run_bash', 'input': {'command': 'fixture-check'}})
            yield Event('tool_result', {'name': 'run_bash', 'content': 'fixture-check: exit 0'})
            yield Event('assistant_done', 'Checks complete.')
    engine.backend = Backend()
    async for _ in engine._ask('Run fixture checks'):
        pass
    # A second session's transcript must not be read as goal evidence.
    engine.store.start_session('unrelated')
    engine.store.add_turn('unrelated', 'assistant', 'private unrelated session')
    app.engine = engine
    runtime = app._automation()
    seen = []
    async def evaluator(condition, evidence):
        seen.extend(evidence)
        return {'verdict': 'met', 'reason': 'The requested check returned exit 0.'}
    runtime.goal.evaluator = evaluator
    runtime.goal.set('Checks pass')
    await runtime.after_turn(True)
    assert [row['role'] for row in seen] == ['user', 'tool_use', 'tool_result', 'assistant']
    assert seen[1] == {'role': 'tool_use', 'tool': 'run_bash', 'content': '{"command": "fixture-check"}'}
    assert seen[2] == {'role': 'tool_result', 'tool': 'run_bash', 'content': 'fixture-check: exit 0'}
    assert 'private' not in json.dumps(seen)


@pytest.mark.parametrize('long_role', ['tool_use', 'tool_result'])
@pytest.mark.parametrize('character', ['x', '界'])
async def test_engine_excerpt_is_disclosed_to_goal_evaluation(app, engine, monkeypatch, long_role, character):
    from dream.core import engine as engine_module
    from dream.core.session_goal import bounded_evidence
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)
    monkeypatch.setattr(engine_module, 'in_thread', inline)
    monkeypatch.setattr(engine, '_runtime_context_note', lambda: '')
    omitted = 'OMITTED_PRIVATE_TAIL'
    from dream.core.transcript import TOOL_EXCERPT_CHARS
    # the part past the bound: the middle of the record since DREAM-551 (its start and its end are both kept)
    large = character * TOOL_EXCERPT_CHARS + omitted + character * TOOL_EXCERPT_CHARS
    class Backend:
        async def ask(self, prompt):
            yield Event('tool_use', {'name': 'fixture', 'input': {
                'query': large if long_role == 'tool_use' else 'check'}})
            yield Event('tool_result', {'name': 'fixture', 'content':
                large if long_role == 'tool_result' else 'exit 0'})
            yield Event('assistant_done', 'Done.')
    engine.backend = Backend()
    async for _ in engine._ask('Check the result'):
        pass
    app.engine = engine
    runtime = app._automation()
    captured = []
    async def evaluator(condition, evidence):
        captured.append(bounded_evidence(evidence))
        return {'verdict': 'not_met', 'reason': 'A tool record is truncated.'}
    runtime.goal.evaluator = evaluator
    runtime.goal.set('Check fully passed')
    await runtime.after_turn(True)
    payload = captured[0]
    row = next(row for row in payload['messages'] if row['role'] == long_role)
    assert row['truncated'] is True
    assert payload['truncated'] is True
    stored = next(row for row in engine.store.session_turns(engine.session_id) if row['role'] == long_role)
    assert len(stored['content']) <= TOOL_EXCERPT_CHARS
    assert 'Dream transcript truncated' in stored['content']
    assert omitted not in json.dumps(payload)
    assert omitted not in engine.working.log_path.read_text()


@pytest.mark.parametrize('role', ['tool_use', 'tool_result', 'error'])
def test_old_cutoff_records_are_not_misrepresented_as_complete(role):
    from dream.core.session_goal import bounded_evidence
    result = bounded_evidence([{'role': role, 'content': 'x' * 2000}])
    assert result['truncated'] is True
    assert result['messages'][0]['truncated'] is True


def test_short_complete_tool_records_remain_complete():
    from dream.core.session_goal import bounded_evidence
    result = bounded_evidence([{'role': 'tool_result', 'content': 'exit 0'}])
    assert result['truncated'] is False
    assert 'truncated' not in result['messages'][0]
