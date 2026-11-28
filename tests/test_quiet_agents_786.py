"""DREAM-786: the lead is told how long a working agent has shown nothing. A fact for the model to judge by;
nothing is stopped for being quiet."""
import asyncio
import json

from dream.core.backends.base import Event
from dream.tools.agent_tools import _QUIET_SAID_S, agent_status, agent_wait
from dream.tools.context import bind_context
from test_build_pipeline_781 import gate, lead, plan, said  # noqa: F401  (lead is a fixture)
from test_session_agents import eventually, setup, start_payload  # noqa: F401  (setup is a fixture)


def status(setup):
    return setup.host.control({'action': 'session_agent_status', 'session_id': 'parent-one'})


async def test_a_running_agent_says_how_long_it_has_shown_nothing_and_any_event_resets_it(setup):
    now = [1000.0]
    setup.host._clock = lambda: now[0]
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    engine = setup.engines[0]
    engine.outputs.put_nowait(Event('tool_use', {'name': 'run_bash', 'input': {}, 'id': 't1'}))
    await eventually(lambda: setup.host._rows['a' * 32]['tool_count'] == 1)
    row = (await status(setup))['runs'][0]
    assert row['state'] == 'running' and row['quiet_s'] == 0
    now[0] += 432.7                                    # the request went silent: no event of any kind
    row = (await status(setup))['runs'][0]
    assert row['state'] == 'running' and row['quiet_s'] == 432 and row['tool_count'] == 1
    heard = setup.host._heard['a' * 32]
    engine.outputs.put_nowait(Event('text_delta', 'still here'))           # anything it shows counts
    await eventually(lambda: setup.host._heard['a' * 32] != heard)
    assert (await status(setup))['runs'][0]['quiet_s'] == 0


async def test_quiet_is_never_a_limit_and_is_said_only_of_an_agent_at_work(setup):
    now = [50.0]
    setup.host._clock = lambda: now[0]
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    now[0] += 6 * 3600                                 # six hours of nothing
    row = (await status(setup))['runs'][0]
    assert row['state'] == 'running' and row['quiet_s'] == 6 * 3600      # still running: nothing ended it
    assert not setup.engines[0].closed
    stopped = await setup.host.control({'action': 'session_agent_stop', 'session_id': 'parent-one', 'run_id': 'a' * 32})
    assert stopped['state'] == 'stopped'               # the lead's own stop ends an agent that shows nothing
    row = (await status(setup))['runs'][0]
    assert row['state'] == 'stopped' and 'quiet_s' not in row
    await setup.host.control(start_payload(run='b' * 32, name='Second'))
    await eventually(lambda: len(setup.engines) > 1 and setup.engines[1].prompts)
    setup.engines[1].finish('Done')
    async with asyncio.timeout(3):
        while True:
            rows = {r['run_id']: r for r in (await status(setup))['runs']}
            if rows['b' * 32]['state'] == 'completed':
                break
            await asyncio.sleep(.01)
    assert 'quiet_s' not in rows['b' * 32]             # an agent that has ended is not "quiet"
    await setup.host.control(start_payload(run='c' * 32, name='Third'))
    await eventually(lambda: len(setup.engines) > 2 and setup.engines[2].prompts)
    setup.host._heard.clear()                          # as after a restart: nothing is known, so nothing is said
    rows = {r['run_id']: r for r in (await status(setup))['runs']}
    assert rows['c' * 32]['state'] == 'running' and 'quiet_s' not in rows['c' * 32]


async def test_agent_wait_and_agent_status_pass_it_on_and_say_it_in_words_after_five_minutes(lead):
    agents = lead.agents
    agents.reports = [None]
    await agents({'action': 'session_agent_start', 'run_id': 'a' * 32, 'name': 'Builder', 'prompt': 'x',
                  'instructions': 'x'})
    with bind_context(lead.context):
        plain = json.loads(said(await agent_wait.handler({'minutes': 0.001})))
        assert 'quiet_s' not in plain['still_working'][0] and 'agent_stop' not in plain['note']
        agents.runs['a' * 32]['quiet_s'] = _QUIET_SAID_S - 1
        short = json.loads(said(await agent_wait.handler({'minutes': 0.001})))
        assert short['still_working'][0]['quiet_s'] == _QUIET_SAID_S - 1          # the number is always passed on
        assert 'agent_stop' not in short['note'] and 'Quiet now' not in short['note']
        agents.runs['a' * 32]['quiet_s'] = 725
        quiet = json.loads(said(await agent_wait.handler({'minutes': 0.001})))
        assert quiet['still_working'][0]['quiet_s'] == 725
        note = quiet['note']
        assert note.startswith('Still working. Call agent_wait again')
        assert '"Builder" for 12 min' in note and 'agent_stop' in note and 'agent_start' in note
        assert 'Dream stops no agent for being quiet' in note
        assert 'no request_id or a new one' in note            # the old label gives back the stopped run (below)
        assert 'checking one of your phases' not in note
        shown = json.loads(said(await agent_status.handler({'run_id': 'a' * 32})))
        assert shown['status']['quiet_s'] == 725
        agents.owner = True                            # the owner's message comes first: nothing else is said
        waiting = json.loads(said(await agent_wait.handler({'minutes': 0.001})))
        assert waiting['note'] == 'The owner has sent a message: read and answer it before waiting again.'
        agents.owner = False
        agents.runs['a' * 32]['quiet_s'] = True        # a value that is not a whole number is never put in words
        odd = json.loads(said(await agent_wait.handler({'minutes': 0.001})))
        assert 'Quiet now' not in odd['note']


async def test_quiet_is_counted_from_the_hand_over_of_work_not_from_an_earlier_turn(setup):
    """Gate 7: an agent given a message an hour after it ended read "quiet for 3600 s"."""
    now = [1000.0]
    setup.host._clock = lambda: now[0]
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    now[0] += 40                                       # a first step that shows nothing is counted from the start
    assert (await status(setup))['runs'][0]['quiet_s'] == 40
    setup.engines[0].finish('First answer')
    async with asyncio.timeout(3):
        while (await status(setup))['runs'][0]['state'] != 'completed':
            await asyncio.sleep(.01)
    now[0] += 3600                                     # an hour later the lead sends it more work
    row = await setup.host.control({'action': 'session_agent_message', 'session_id': 'parent-one', 'run_id': 'a' * 32,
                                    'message_id': 'd' * 32, 'prompt': 'One more thing.'})
    assert row['state'] == 'running'
    assert (await status(setup))['runs'][0].get('quiet_s', 0) == 0
    await eventually(lambda: len(setup.engines[0].prompts) == 2)
    now[0] += 7
    row = (await status(setup))['runs'][0]
    assert row['state'] == 'running' and row['quiet_s'] == 7


async def test_starting_again_under_the_old_label_gives_back_the_stopped_run_as_the_note_says(setup):
    """Gate 7: why the note says "no request_id or a new one"."""
    await setup.host.control(start_payload())
    await eventually(lambda: setup.engines and setup.engines[0].prompts)
    await setup.host.control({'action': 'session_agent_stop', 'session_id': 'parent-one', 'run_id': 'a' * 32})
    again = await setup.host.control(start_payload())
    assert again['run_id'] == 'a' * 32 and again['state'] == 'stopped' and len(setup.engines) == 1
    fresh = await setup.host.control(start_payload(run='e' * 32))
    assert fresh['run_id'] == 'e' * 32 and fresh['state'] in ('queued', 'running')
    await eventually(lambda: len(setup.engines) == 2 and setup.engines[1].prompts)


async def test_a_quiet_verifier_is_said_as_one_and_is_not_called_the_leads_to_stop(lead):
    await plan(lead, gated=True)
    lead.agents.reports = [None]                                 # the verifier keeps working
    _, answer = await gate(lead, minutes=0.001)
    run = answer['verifier_run_id']
    assert answer['verdict'] is None and 'quiet_s' not in answer and 'shown nothing' not in answer['note']
    lead.agents.runs[run]['quiet_s'] = 20
    _, short = await gate(lead, minutes=0.001)
    assert short['quiet_s'] == 20 and 'shown nothing' not in short['note']
    lead.agents.runs[run]['quiet_s'] = 905
    _, quiet = await gate(lead, minutes=0.001)
    assert quiet['quiet_s'] == 905 and quiet['verdict'] is None and quiet['verifier_run_id'] == run
    assert 'still checking' in quiet['note'] and 'shown nothing at all for 15 min' in quiet['note']
    # DREAM-787: fifteen minutes is past the ten after which the lead may stop it; before that it may not (below)
    assert 'agent_stop it (verifier_run_id)' in quiet['note'] and 'nothing is counted' in quiet['note']
    assert 'A FAIL it had already written still counts' in quiet['note']
    lead.agents.runs[run]['quiet_s'] = 420
    _, seven = await gate(lead, minutes=0.001)
    assert 'yours to stop only after 10 minutes' in seven['note'] and 'agent_stop it' not in seven['note']
    lead.agents.runs[run]['quiet_s'] = 905
    with bind_context(lead.context):
        waited = json.loads(said(await agent_wait.handler({'run_ids': [run], 'minutes': 0.001})))
        note = waited['note']
        assert 'checking one of your phases' in note and 'for 15 min' in note
        assert 'yours to stop only after it has shown nothing for 10 minutes' in note and 'You decide' not in note
        lead.agents.reports = [None]
        await lead.agents({'action': 'session_agent_start', 'run_id': 'f' * 32, 'name': 'Builder', 'prompt': 'x',
                           'instructions': 'x'})
        lead.agents.runs['f' * 32]['quiet_s'] = 400
        both = json.loads(said(await agent_wait.handler({'minutes': 0.001})))['note']
        assert 'Quiet now: "Builder" for 6 min' in both and 'agent_stop it' in both
        assert 'checking one of your phases' in both and both.count('Dream stops no agent for being quiet') == 1
        lead.agents.owner = True
        _, owner_first = await gate(lead, minutes=0.001)
        assert 'shown nothing' not in owner_first['note'] and owner_first['owner_message_waiting'] is True
