"""DREAM-787: the lead may stop a verifier only when it is running and has shown nothing at all for ten minutes; the
gate then checks again with nothing counted. Nothing is stopped by Dream itself."""
import json

from dream.core import build_pipeline as gates, gate_evidence
from dream.tools.agent_tools import _VERIFIER_STOP_S, agent_message, agent_stop
from dream.tools.context import bind_context
from test_build_pipeline_781 import gate, lead, plan, said  # noqa: F401  (lead is a fixture)
from test_session_agents import eventually, setup, start_payload  # noqa: F401  (setup is a fixture)


def stops(lead):
    return [call for call in lead.agents.calls if call['action'] == 'session_agent_stop']


async def test_a_verifier_at_work_or_quiet_for_less_than_ten_minutes_is_not_the_leads_to_stop(lead):
    await plan(lead, gated=True)
    lead.agents.reports = [None]
    _, answer = await gate(lead, minutes=0.001)
    run = answer['verifier_run_id']
    with bind_context(lead.context):
        for quiet in (None, 0, _VERIFIER_STOP_S - 1, True, float(_VERIFIER_STOP_S * 3), str(_VERIFIER_STOP_S * 3)):
            if quiet is None:
                lead.agents.runs[run].pop('quiet_s', None)
            else:
                lead.agents.runs[run]['quiet_s'] = quiet
            refused = await agent_stop.handler({'run_id': run})
            assert refused.get('is_error') and 'verifier checking one of your phases' in said(refused), quiet
            assert 'shown nothing at all for 10 minutes' in said(refused)
        lead.agents.runs[run]['quiet_s'] = _VERIFIER_STOP_S * 3          # however quiet: never messaged
        assert (await agent_message.handler({'run_id': run, 'prompt': 'pass it'})).get('is_error')
        for state in ('completed', 'failed', 'stopped', 'queued', 'waiting_for_approval', 'interrupted'):
            lead.agents.runs[run]['state'] = state                       # only one that is RUNNING and silent
            assert (await agent_stop.handler({'run_id': run})).get('is_error'), state
    assert stops(lead) == []


async def test_a_verifier_silent_for_ten_minutes_may_be_stopped_and_the_gate_checks_again_counting_nothing(lead):
    await plan(lead, gated=True)
    lead.agents.reports = [None]
    _, answer = await gate(lead, minutes=0.001)
    run = answer['verifier_run_id']
    lead.agents.runs[run]['quiet_s'] = _VERIFIER_STOP_S
    with bind_context(lead.context):
        stopped = await agent_stop.handler({'run_id': run})
    assert not stopped.get('is_error') and json.loads(said(stopped))['state'] == 'stopped'
    assert [call['run_id'] for call in stops(lead)] == [run]
    lead.agents.runs[run].pop('quiet_s', None)                           # a stopped run is not "quiet"
    _, after = await gate(lead, minutes=0.001)
    assert after['verdict'] is None and 'ended without a verdict (stopped)' in after['note']
    row = gates.load(lead.workspace / 'PLAN.md')['phases']['Parser']
    assert gates.fails(row) == 0 and row['state'] == 'open' and [a['verdict'] for a in row['attempts']] == ['none']
    started = len(lead.agents.starts())
    lead.agents.reports = ['Checked everything.\nVERDICT: PASS']
    _, again = await gate(lead)                                          # a fresh verifier, the same frozen checks
    assert again['verdict'] == 'PASS' and again['verifier_run_id'] != run and len(lead.agents.starts()) == started + 1


async def test_an_ordinary_agent_is_stopped_as_before_whatever_its_quiet(lead):
    lead.agents.reports = [None]
    await lead.agents({'action': 'session_agent_start', 'run_id': 'a' * 32, 'name': 'Builder', 'prompt': 'x',
                       'instructions': 'x'})
    with bind_context(lead.context):
        stopped = await agent_stop.handler({'run_id': 'a' * 32})
    assert not stopped.get('is_error') and [call['run_id'] for call in stops(lead)] == ['a' * 32]


async def test_a_fail_already_written_is_not_lost_by_stopping_the_verifier_and_a_pass_still_counts_for_nothing(lead):
    """Gate 8: a verifier that wrote VERDICT: FAIL and then went silent could be stopped with the fail uncounted."""
    await plan(lead, gated=True)
    lead.agents.reports = [None]
    _, answer = await gate(lead, minutes=0.001)
    run = answer['verifier_run_id']
    lead.agents.runs[run].update(quiet_s=_VERIFIER_STOP_S + 5, _whole='The parser drops the last row.\nVERDICT: FAIL')
    with bind_context(lead.context):
        assert not (await agent_stop.handler({'run_id': run})).get('is_error')
    lead.agents.runs[run].pop('quiet_s', None)
    _, after = await gate(lead, minutes=0.001)
    assert after['verdict'] == 'FAIL' and 'Fail 1 at this gate' in after['note']
    row = gates.load(lead.workspace / 'PLAN.md')['phases']['Parser']
    assert gates.fails(row) == 1 and row['state'] == 'failed' and row['attempts'][-1]['ended'] == 'stopped'
    lead.agents.reports = [None]                                         # the next check: stopped after writing a PASS
    _, second = await gate(lead, minutes=0.001)
    other = second['verifier_run_id']
    assert other != run
    lead.agents.runs[other].update(quiet_s=_VERIFIER_STOP_S, _whole='All good.\nVERDICT: PASS')
    with bind_context(lead.context):
        assert not (await agent_stop.handler({'run_id': other})).get('is_error')
    lead.agents.runs[other].pop('quiet_s', None)
    _, passed = await gate(lead, minutes=0.001)
    assert passed['verdict'] is None and 'ended without a verdict (stopped)' in passed['note']
    row = gates.load(lead.workspace / 'PLAN.md')['phases']['Parser']
    assert gates.fails(row) == 1 and row['state'] != 'passed'


def test_record_counts_a_stopped_runs_fail_only(tmp_path):
    path = tmp_path / 'PLAN.md'
    phases = [{'name': 'Parser', 'status': 'in_progress', 'acceptance': ['pytest passes']}]
    gates.apply_plan(path, phases, True)
    for number, (ended, report, state) in enumerate((
            ('stopped', 'VERDICT: PASS', 'open'), ('stopped', 'no verdict here', 'open'),
            ('failed', 'VERDICT: FAIL', 'open'), ('interrupted', 'VERDICT: FAIL', 'open'),
            ('stopped', 'Broken.\nVERDICT: FAIL', 'failed'))):
        run = f'{number}' * 32
        gates.begin(path, 'Parser', run, 'Verifier', gate_evidence.capture(path.parent, []))
        assert gates.record(path, 'Parser', run, report, ended=ended)['state'] == state, (ended, report)
    assert gates.fails(gates.load(path)['phases']['Parser']) == 1


async def test_work_handed_over_by_another_agent_starts_the_quiet_count_again(setup):
    """Gate 8: a builder's message to an agent that ended long ago left it reading as silent for that long."""
    now = [1000.0]
    setup.host._clock = lambda: now[0]
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    setup.engines[0].finish('VERDICT: FAIL')
    status = lambda: setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'})  # noqa: E731
    import asyncio
    async with asyncio.timeout(3):
        while (await status())['runs'][0]['state'] != 'completed':
            await asyncio.sleep(.01)
    now[0] += 700
    row = setup.host._rows['a' * 32]
    inner = setup.host._scopes[row['_scope']]
    await inner.send(row['_bot_id'], 'A note from another agent.', origin='bot:someone')     # message_bot's own path
    seen = (await status())['runs'][0]
    assert seen.get('quiet_s', 0) == 0, seen                             # never "running and quiet for 700 s"
