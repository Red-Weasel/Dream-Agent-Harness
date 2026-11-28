"""Provider failure diagnostics survive the real host boundary without replay."""
import json

import pytest

from dream.core.backends.base import Event
from dream.core.session_agents import SessionAgentHost
from dream.gui.dream_agents import AgentRuntime
from test_session_agents import setup as _setup, eventually, start_payload

setup = _setup


def test_sidebar_projects_failure_kind_and_rejects_stale_updates():
    row = {'run_id': 'a' * 32, 'session_id': 'parent-one'}
    update = {**row, 'revision': 2, 'state': 'interrupted', 'error': 'Provider refused.', 'failure_kind': 'refusal'}
    AgentRuntime._agent_update(row, update)
    assert row['error'] == 'Provider refused.' and row['failure_kind'] == 'refusal'
    AgentRuntime._agent_update(row, {**update, 'revision': 1, 'error': '', 'failure_kind': 'unknown'})
    assert row['error'] == 'Provider refused.' and row['failure_kind'] == 'refusal'


async def failed_run(setup, events):
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    for event in events:
        engine.outputs.put_nowait(event)
    engine.outputs.put_nowait(None)
    host = next(iter(setup.host._scopes.values()))
    bot_id = setup.host._rows['a' * 32]['_bot_id']
    await eventually(lambda: not host.procs[bot_id].turn_active)
    row = (await setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
    # Settle the fixture runtime before assertions, including an expected red test.
    await setup.host.control({'action': 'session_agent_stop', 'session_id': 'parent-one', 'run_id': row['run_id']})
    return row, host, bot_id, engine


async def test_refusal_reason_survives_result_and_direct_stop(setup):
    reason = 'Provider refused or filtered this response (refusal). Trigger not identified; no tools ran.'
    row, host, bot_id, engine = await failed_run(setup, [Event('error', reason),
        Event('result', {'is_error': True, 'subtype': 'content_filter', 'provider_stop_reason': 'refusal'})])
    assert row['error'] == reason
    assert row['failure_kind'] == 'refusal'
    assert row['tool_count'] == 0 and len(engine.prompts) == 1
    assert host._recovery_pending(bot_id)
    stopped = await setup.host.control({'action': 'session_agent_stop', 'session_id': 'parent-one', 'run_id': row['run_id']})
    assert stopped['state'] == 'stopped' and stopped['error'] == reason
    assert host._recovery_pending(bot_id) and len(engine.prompts) == 1


@pytest.mark.parametrize('failure,expected_kind', [
    ({'code': 'authentication_error', 'message': 'Sign-in expired. Authorization: Bearer secret123'}, 'authentication'),
    ({'code': 'transport_error', 'message': 'Connection interrupted. token=secret123'}, 'transport'),
    ({'code': 'request_failed', 'message': 'Request failed; reason unknown.'}, 'unknown'),
])
async def test_result_only_failure_is_safe_and_actionable(setup, failure, expected_kind):
    row, host, bot_id, engine = await failed_run(setup, [
        Event('result', {'is_error': True, 'subtype': 'request_failed', 'failure': failure})])
    assert row['failure_kind'] == expected_kind
    assert failure['message'].split('.')[0] in row['error']
    assert 'secret123' not in row['error']
    assert host._recovery_pending(bot_id) and len(engine.prompts) == 1


async def test_malformed_failure_does_not_dump_arbitrary_metadata(setup):
    row, _, _, engine = await failed_run(setup, [Event('error', {'unexpected': 'secret123'}),
        Event('result', {'is_error': True, 'subtype': {'password': 'secret123'}, 'failure': ['secret123']})])
    assert row['error'] == "The bot's turn failed."
    assert row['failure_kind'] == 'unknown'
    assert len(engine.prompts) == 1


async def test_legacy_saved_failure_reopens_with_detail_without_replay(setup):
    reason = 'Provider refused or filtered this response (refusal). Trigger not identified.'
    row, _, _, engine = await failed_run(setup, [Event('error', reason),
        Event('result', {'is_error': True, 'subtype': 'content_filter'})])
    await setup.host.close()
    path = next(setup.host.root.glob('*/runs.json'))
    saved = json.loads(path.read_text())
    saved[0].pop('failure_kind', None)
    saved[0]['error'] = "The bot's turn failed."
    path.write_text(json.dumps(saved))
    reopened = SessionAgentHost(lambda: setup.parent, lambda: setup.mode, setup.events.append,
                               root=setup.host.root, engine_factory=lambda **kw: pytest.fail('Unexpected replay'))
    try:
        restored = (await reopened.control({'action': 'session_agent_status', 'session_id': 'parent-one'}))['runs'][0]
        assert restored['run_id'] == row['run_id']
        assert restored['error'] == reason and restored['failure_kind'] == 'unknown'
        assert any(frame['t'] == 'recovery' for frame in restored['events'])
        assert len(engine.prompts) == 1
    finally:
        await reopened.close()
