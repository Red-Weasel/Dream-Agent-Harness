"""DREAM-780 (the owner, 2026-11-28: [feedback]): a saved agent is a
name, what it is for, instructions, a model (or the main conversation's), access, switched-off tool groups and skills.
The store keeps it, the runtime and the main model start it by name, and the host makes its tool and skill settings
bind. Scripted dispatch and fixture engines only: no provider is contacted and no model is loaded."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from dream.bots.engines import Engines
from dream.core.backends.base import Event
from dream.core.session_agents import SessionAgentHost
from dream.gui import dream_agents
from dream.gui.bus import EventBus
from dream.gui.dream_agents import (AgentRuntime, BUILTIN_ORDER, DEFAULTS, DefinitionStore, INSTRUCTIONS_MAX,
                                    denied_tools, find_agent, public_agent, validate_definition)
from dream.tools.context import ToolContext, bind_context

CUSTOM = dict(id='release-checker', name='Release checker', description='Checks a release branch before it ships.',
              provider='', model='', effort=None, instructions='Check the release branch against the checklist.',
              trigger='manual', mode='work', permission='plan', tools_off=['internet', 'apps'],
              skills=['gated-build'])


# --- the store -------------------------------------------------------------------------------------------

def test_ready_made_agents_are_the_pipeline_specialists_in_order():
    assert tuple(d['id'] for d in DEFAULTS) == BUILTIN_ORDER
    by_id = {d['id']: d for d in DEFAULTS}
    # the planner looks (versions, git status, what the tests collect) and never edits: like the verifier, the
    # conversation's access with file-editing tools off. As 'plan' it could run nothing, and said so in a live build.
    assert by_id['planner']['permission'] == '' and by_id['planner']['tools_off'] == ['edit']
    assert 'commands that only look' in by_id['planner']['instructions']
    # a verifier must RUN checks, which read-only access cannot do in Dream: it keeps the conversation's access
    # and has its file-editing tools switched off instead (DREAM-781)
    assert by_id['verifier']['permission'] == '' and by_id['verifier']['tools_off'] == ['edit']
    assert by_id['software-engineer']['permission'] == ''                                   # the conversation's own
    for agent in DEFAULTS:
        assert agent['provider'] == '' and agent['model'] == '' and agent['effort'] is None  # the main model's
        assert agent['description'] and agent['builtin'] and agent['skills'] == []
        assert agent['tools_off'] == (['edit'] if agent['id'] in ('verifier', 'planner') else [])
        assert validate_definition(agent) == agent


def test_a_saved_agent_keeps_every_setting_and_refuses_a_bad_one(tmp_path):
    store = DefinitionStore(tmp_path / 'agents.json')
    data = store.change({'action': 'save', 'revision': 0, 'definition': CUSTOM})
    saved = store.read()['definitions'][-1]
    assert saved == {**CUSTOM, 'builtin': False} and data['revision'] == 1
    assert public_agent(saved)['name'] == 'Release checker' and 'instructions' not in public_agent(saved)
    for bad in ({'tools_off': ['everything']}, {'tools_off': ['shell', 'shell']}, {'skills': ['../escape']},
                {'skills': [f's{i}' for i in range(13)]}, {'permission': 'root'}, {'description': 'x' * 201},
                {'model': 'some-model'}, {'effort': 'high'}, {'instructions': 'x' * (INSTRUCTIONS_MAX + 1)},
                {'unknown_field': 1}):
        with pytest.raises(ValueError):
            validate_definition({**CUSTOM, **bad})
    assert validate_definition({**CUSTOM, 'instructions': 'x' * INSTRUCTIONS_MAX})
    with pytest.raises(ValueError, match='already has this name'):          # a name is how an agent is started
        store.change({'action': 'save', 'revision': 1, 'definition': {**CUSTOM, 'id': 'other', 'name': 'release  CHECKER'}})


def test_an_older_file_gains_new_ready_made_agents_and_a_removed_one_stays_removed(tmp_path):
    path = tmp_path / 'agents.json'
    old = [{k: v for k, v in d.items() if k in ('id', 'name', 'instructions', 'trigger', 'mode', 'builtin')}
           | {'provider': 'anthropic', 'model': '', 'effort': None}
           for d in DEFAULTS if d['id'] in ('researcher', 'designer')]
    path.write_text(json.dumps({'version': 1, 'revision': 4, 'definitions': old}))     # written before DREAM-780
    store = DefinitionStore(path)
    read = store.read()
    assert [d['id'] for d in read['definitions']][:2] == ['researcher', 'designer']    # his own order is kept
    assert {d['id'] for d in read['definitions']} == set(BUILTIN_ORDER) and read['revision'] == 4
    assert read['definitions'][0]['provider'] == 'anthropic' and read['definitions'][0]['permission'] == ''
    store.change({'action': 'delete', 'revision': 4, 'id': 'designer'})
    assert 'designer' not in {d['id'] for d in store.read()['definitions']}            # not resurrected by the merge
    edited = {**next(d for d in DEFAULTS if d['id'] == 'verifier'), 'instructions': 'My own verifier rules.'}
    store.change({'action': 'save', 'revision': 5, 'definition': edited})
    store.change({'action': 'reset', 'revision': 6, 'id': 'verifier'})
    store.change({'action': 'reset', 'revision': 7, 'id': 'designer'})                 # reset brings one back too
    final = {d['id']: d for d in store.read()['definitions']}
    assert final['verifier']['instructions'].startswith('You are an independent verification agent')
    assert 'designer' in final
    with pytest.raises(ValueError, match='ready-made'):
        store.change({'action': 'reset', 'revision': 8, 'id': 'release-checker'})


def test_an_agent_is_found_by_id_or_by_name_whatever_its_case():
    rows = [*DEFAULTS, {**CUSTOM, 'builtin': False}]
    assert find_agent('verifier', rows)['id'] == 'verifier'
    assert find_agent('  release   CHECKER ', rows)['id'] == 'release-checker'
    with pytest.raises(ValueError, match='Saved agents: .*Planner.*Verifier'):
        find_agent('nobody', rows)


# --- the runtime (the panel's and the Agents page's launch) ------------------------------------------------

@pytest.fixture
def runtime(tmp_path):
    calls, session = [], {'session_id': 'session-a'}

    async def dispatch(payload):
        calls.append(payload)
        if payload['action'] == 'agent_status':
            return {'main_available': True, 'busy': False}
        if payload['action'] == 'session_agent_start':
            return {'run_id': payload['run_id'], 'session_id': payload['session_id'], 'state': 'running'}
        if payload['action'] == 'session_agent_status':
            return {'runs': [{'run_id': c['run_id'], 'session_id': c['session_id'], 'state': 'running'}
                             for c in calls if c['action'] == 'session_agent_start']}
    store = DefinitionStore(tmp_path / 'agents.json')
    store.change({'action': 'save', 'revision': 0, 'definition': CUSTOM})
    return AgentRuntime(EventBus(), session=lambda: session, dispatch=dispatch, store=store), calls


async def started(calls):
    async with asyncio.timeout(3):
        while not any(c['action'] == 'session_agent_start' for c in calls):
            await asyncio.sleep(.005)
    return next(c for c in calls if c['action'] == 'session_agent_start')


def launch(identifier, **extra):
    return {'action': 'launch_agent', 'id': identifier, 'session_id': 'session-a', 'request_id': uuid4().hex,
            'prompt': 'Check the branch.', **extra}


@pytest.mark.asyncio
async def test_launching_a_saved_agent_sends_its_own_instructions_access_tools_and_skills(runtime):
    agent, calls = runtime
    status = await agent.control(launch('release-checker'))
    assert [d['id'] for d in status['definitions']][-1] == 'release-checker'
    request = await started(calls)
    assert request['name'] == 'Release checker' and request['prompt'] == 'Check the branch.'
    assert request['instructions'] == CUSTOM['instructions']
    assert request['provider'] == '' and request['model'] == ''              # the main conversation's model
    assert request['permission'] == 'plan' and request['tools_off'] == ['internet', 'apps']
    assert request['skills'] == ['gated-build']
    await agent.close()


@pytest.mark.asyncio
async def test_the_panel_may_give_one_launch_its_own_model_and_bad_launches_are_refused(runtime, monkeypatch):
    agent, calls = runtime
    monkeypatch.setattr(dream_agents, 'provider_choices', lambda: [{'key': 'grok'}])
    await agent.control(launch('release-checker', provider='grok', model='grok-4.7', effort=None))
    request = await started(calls)
    assert (request['provider'], request['model'], request['permission']) == ('grok', 'grok-4.7', 'plan')
    await agent.control(launch('researcher', provider='grok', model='grok-4.7', effort=None))
    async with asyncio.timeout(3):
        while sum(c['action'] == 'session_agent_start' for c in calls) < 2:
            await asyncio.sleep(.005)
    request = [c for c in calls if c['action'] == 'session_agent_start'][1]
    assert 'tools_off' not in request and 'skills' not in request            # an unscoped agent's launch is unchanged
    for bad, why in ((launch('nobody'), 'no longer exists'), (launch('verifier', prompt='  '), 'Enter the task'),
                     ({**launch('verifier'), 'instructions': 'rewrite'}, 'Unknown or missing'),
                     (launch('verifier', permission='root'), 'permission')):
        with pytest.raises(ValueError, match=why):
            await agent.control(bad)
    await agent.close()


# --- the host: what the settings do to the running agent ---------------------------------------------------

class EngineFixture:
    def __init__(self, **kwargs):
        self.kwargs, self.model = kwargs, kwargs['model']
        self.session_id = 'agent-session-' + kwargs['bot'].home.name
        self.prompts, self.outputs = [], asyncio.Queue()

    async def start(self):
        pass

    async def ask(self, prompt):
        self.prompts.append(prompt)
        while (item := await self.outputs.get()) is not None:
            yield item

    async def stop(self, consolidate=False):
        pass

    def finish(self, text='Finished'):
        self.outputs.put_nowait(Event('assistant_done', text))
        self.outputs.put_nowait(None)


@pytest.fixture
async def host(tmp_path, monkeypatch):
    async def refresh(self, **kwargs):
        pass
    monkeypatch.setattr(Engines, 'refresh', refresh)
    monkeypatch.setattr(Engines, 'ready', lambda *a: (True, ''))
    monkeypatch.setattr(Engines, 'models', lambda *a: {'claude': {'model': 'claude-opus-5-5'},
                                                      'local': {'model': 'local-fixture'}})
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / '.git').mkdir()
    parent = SimpleNamespace(session_id='parent-one', workspace=workspace, provider=SimpleNamespace(key='machx'),
                             model='local-fixture', backend=SimpleNamespace(messages=[]),
                             _session_mcp_configs=({'name': 'calendar-app'},), _tool_context=None)
    engines = []

    def factory(**kwargs):
        engines.append(EngineFixture(**kwargs))
        return engines[-1]
    state = SimpleNamespace(parent=parent, engines=engines)
    state.host = SessionAgentHost(lambda: state.parent, lambda: 'auto', lambda event: None,
                                  root=tmp_path / 'private-agents', engine_factory=factory)
    yield state
    await asyncio.wait_for(state.host.close(), 3)


def start(run='a' * 32, **overrides):
    return {'action': 'session_agent_start', 'run_id': run, 'session_id': 'parent-one', 'provider': '',
            'name': 'Verifier', 'instructions': 'Verify the piece.', 'prompt': 'Check task 3.', **overrides}


async def first_prompt(state):
    async with asyncio.timeout(3):
        while not (state.engines and state.engines[0].prompts):
            await asyncio.sleep(.005)
    return state.engines[0]


async def test_an_agent_with_no_model_of_its_own_runs_on_the_main_conversations(host):
    row = await host.host.control(start())
    assert (row['provider'], row['model']) == ('machx', 'local-fixture')
    engine = await first_prompt(host)
    assert engine.model == 'local-fixture'
    engine.finish()
    host.parent.provider = SimpleNamespace(key='openai')         # an API endpoint the agent host cannot run on
    with pytest.raises(ValueError, match='Choose a model for the agent'):
        await host.host.control(start('b' * 32))
    host.parent.provider = SimpleNamespace(key='machx')
    for extra in ({'model': 'named-but-no-provider'}, {'effort': 'high'}):     # said for what it is, not as "cannot run"
        with pytest.raises(ValueError, match='needs its provider'):
            await host.host.control(start('c' * 32, **extra))
    assert 'c' * 32 not in host.host._bindings


async def test_switched_off_tool_groups_leave_the_tool_list_and_are_refused(host):
    row = await host.host.control(start(tools_off=['internet', 'shell', 'apps']))
    engine = await first_prompt(host)
    bot = engine.kwargs['bot']
    assert {'web_search', 'browse', 'run_bash'} <= bot.excluded_tools() == bot.denied_tools | type(bot).excluded_tools(
        SimpleNamespace(denied_tools=frozenset()))
    verdict, why = bot.refuse('mcp__dream__web_search', {'query': 'x'}, host.parent.workspace)
    assert verdict == 'deny' and 'switched this kind of tool off' in why
    assert bot.refuse('run_bash', {'command': 'ls'}, host.parent.workspace)[0] == 'deny'
    assert bot.captured_mcp_configs == ()                       # 'apps': none of the connected apps
    # the agent's own computer is the internet and the shell by another door: each switch closes that door too
    assert denied_tools(['internet']) == {'web_search', 'browse', 'computer_browser'}
    assert denied_tools(['shell']) == {'run_bash', 'Bash', 'computer_shell'} and denied_tools([]) == frozenset()
    assert {'computer_open', 'computer_observe', 'computer_action', 'computer_browser', 'computer_shell',
            'computer_files'} <= denied_tools(['computer'])
    assert {'media_read', 'view_image'} <= denied_tools(['media'])
    assert {'write_file', 'str_replace_edit', 'delete_file'} <= denied_tools(['edit'])
    assert not {'read_file', 'run_bash', 'grep', 'list_dir'} & denied_tools(['edit'])
    for name in ('computer_browser', 'computer_shell'):
        assert bot.refuse(name, {}, host.parent.workspace)[0] == 'deny'
    engine.finish()
    with pytest.raises(ValueError, match='tool groups or skills'):
        await host.host.control(start('b' * 32, tools_off=['everything']))
    assert row['state'] == 'queued'


async def test_an_unscoped_agent_keeps_the_apps_and_every_tool_it_had(host):
    await host.host.control(start())
    engine = await first_prompt(host)
    bot = engine.kwargs['bot']
    assert bot.denied_tools == frozenset() and len(bot.captured_mcp_configs) == 1
    assert 'web_search' not in bot.excluded_tools()
    assert engine.prompts[0].endswith('Check task 3.') and 'Your skills' not in engine.prompts[0]
    engine.finish()


async def test_its_skills_are_named_first_and_a_missing_one_is_said_to_be_missing(host, monkeypatch):
    from dream.tools import installed_skill_tools
    host.parent._tool_context = ToolContext(None, None, None, 'parent-one', workspace=host.parent.workspace)
    monkeypatch.setattr(installed_skill_tools, 'installed', lambda *a, **k: [SimpleNamespace(name='gated-build')])
    row = await host.host.control(start(skills=['gated-build', 'gone-skill']))
    engine = await first_prompt(host)
    prompt = engine.prompts[0]
    assert '[Your skills for this work: gated-build. Open each with skill_open' in prompt
    assert 'not installed now, so not available: gone-skill' in prompt
    assert prompt.index('Your skills') < prompt.index('Check task 3.')
    assert row['prompt'] == 'Check task 3.'                     # the card shows the task as it was given
    engine.finish()


class _Reply:
    status_code, headers = 200, {}

    async def aiter_lines(self):
        yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': 'ok'}}]})
        yield 'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
                                     'usage': {'prompt_tokens': 20, 'completion_tokens': 5}})
        yield 'data: [DONE]'

    async def aclose(self):
        pass


def _recording_transport():
    import httpx
    from contextlib import asynccontextmanager
    from dream.core.backends.transports.base import Transport

    class Recording(Transport):
        api = 'test-isolated'

        def __init__(self):
            self.requests, self.timeout = [], httpx.Timeout(30)

        @asynccontextmanager
        async def stream(self, payload):
            self.requests.append(json.loads(json.dumps(payload)))
            await asyncio.sleep(0)
            yield _Reply()
    return Recording()


@pytest.mark.parametrize(('groups', 'gone', 'kept'), [
    (['internet', 'shell'], {'web_search', 'browse', 'run_bash', 'computer_browser', 'computer_shell'},
     {'read_file', 'computer_observe', 'computer_files'}),
    (['computer'], {'computer_open', 'computer_observe', 'computer_action', 'computer_browser', 'computer_shell',
                    'computer_files'}, {'web_search', 'run_bash', 'read_file'}),
    (['edit'], {'write_file', 'str_replace_edit'}, {'read_file', 'run_bash', 'web_search'}),   # a verifier's set
    ([], set(), {'web_search', 'browse', 'run_bash', 'read_file', 'write_file', 'computer_shell'})])
async def test_the_real_tool_list_an_agent_is_given_leaves_out_what_was_switched_off(tmp_path, monkeypatch, groups,
                                                                                    gone, kept):
    """A real agent engine (dream/bots/engine.py builds its tools), a recording transport in place of a provider:
    a switched-off tool is in neither the engine's tool list nor the request the agent's model is sent."""
    from dream import config
    from dream.bots.mode import BotMode
    from dream.bots.store import BotStore
    from dream.core.engine import Engine
    record = BotStore(tmp_path / 'bots').create('One', 'PRIVATE', 'codex')
    mode = BotMode(record.home(), record.home().parent, record.name, True, (config.MEMORY_DIR,),
                   denied_tools=denied_tools(groups))
    transport = _recording_transport()
    engine = Engine(provider='codex', model='fixture', bot=mode, workspace=record.work(),
                    mode_getter=lambda: 'accept-edits')
    engine._bot_computer = (SimpleNamespace(), record.id)           # every bot engine has its private computer
    monkeypatch.setattr(engine, '_bot_transport', lambda: transport)
    try:
        await engine.start()
        listed = set(engine.tool_names)
        async for _ in engine.ask('hello'):
            pass
        sent = json.dumps(transport.requests[0].get('tools', transport.requests[0]))
    finally:
        await engine.stop(consolidate=False)
    assert not listed & gone, sorted(listed & gone)
    assert kept <= listed, sorted(kept - listed)
    assert not [name for name in gone if f'"{name}"' in sent]
    for name in gone:
        assert mode.refuse(name, {}, record.work())[0] == 'deny'    # and a call that reaches one is refused


def test_merging_ready_made_agents_never_breaks_the_file_or_doubles_a_name(tmp_path):
    path = tmp_path / 'agents.json'
    own = [{'id': f'mine-{i}', 'name': f'Mine {i}', 'provider': '', 'model': '', 'effort': None,
            'instructions': 'x', 'trigger': 'manual', 'mode': 'work'} for i in range(60)]
    own[0]['name'] = 'planner'                                # the owner's own agent with a ready-made name
    path.write_text(json.dumps({'version': 1, 'revision': 0, 'definitions': own}))
    store = DefinitionStore(path)
    read = store.read()['definitions']
    assert len(read) == 64 and [d['id'] for d in read[:60]] == [f'mine-{i}' for i in range(60)]
    assert sum(' '.join(d['name'].split()).casefold() == 'planner' for d in read) == 1     # his, not a second one
    assert find_agent('Planner', read)['id'] == 'mine-0'
    store.change({'action': 'save', 'revision': 0, 'definition': {**own[1], 'name': 'Mine one'}})
    assert len(store.read()['definitions']) == 64            # still readable after a save at the cap
    # reset obeys the same two rules as save: the ready-made Planner cannot come back beside his own "planner" ...
    with pytest.raises(ValueError, match='Another saved agent is named "Planner"'):
        store.change({'action': 'reset', 'revision': 1, 'id': 'planner'})
    # ... and one that is not in the file cannot be added as a 65th row
    absent = next(d['id'] for d in DEFAULTS if d['id'] not in {row['id'] for row in store.read()['definitions']}
                  and d['id'] != 'planner')
    with pytest.raises(ValueError, match='At most 64'):
        store.change({'action': 'reset', 'revision': 1, 'id': absent})
    assert len(store.read()['definitions']) == 64 and store.read()['revision'] == 1     # nothing was written
    # a ready-made agent that is in the file resets in place at the cap
    present = next(d['id'] for d in store.read()['definitions'] if d['builtin'])
    store.change({'action': 'reset', 'revision': 1, 'id': present})
    assert len(store.read()['definitions']) == 64


def test_reset_never_leaves_two_agents_with_one_name(tmp_path):
    store = DefinitionStore(tmp_path / 'agents.json')
    verifier = next(d for d in DEFAULTS if d['id'] == 'verifier')
    store.change({'action': 'save', 'revision': 0, 'definition': {**verifier, 'name': 'Checker'}})
    store.change({'action': 'save', 'revision': 1, 'definition': {**CUSTOM, 'id': 'mine', 'name': 'Verifier'}})
    with pytest.raises(ValueError, match='Another saved agent is named "Verifier"'):
        store.change({'action': 'reset', 'revision': 2, 'id': 'verifier'})
    names = [' '.join(d['name'].split()).casefold() for d in store.read()['definitions']]
    assert len(names) == len(set(names)) and find_agent('Verifier', store.read()['definitions'])['id'] == 'mine'
    store.change({'action': 'save', 'revision': 2, 'definition': {**CUSTOM, 'id': 'mine', 'name': 'My verifier'}})
    store.change({'action': 'reset', 'revision': 3, 'id': 'verifier'})                 # the name is free now
    assert find_agent('Verifier', store.read()['definitions'])['id'] == 'verifier'


@pytest.mark.asyncio
async def test_older_launches_keep_their_rules_and_a_long_name_still_starts(runtime, monkeypatch):
    agent, calls = runtime
    monkeypatch.setattr(dream_agents, 'provider_choices', lambda: [{'key': 'grok'}])
    template = {'action': 'launch_template', 'template_id': 'general-purpose', 'session_id': 'session-a',
                'request_id': uuid4().hex, 'provider': '', 'model': '', 'effort': None, 'prompt': 'Do it.'}
    with pytest.raises(ValueError, match='supported provider'):          # the old template launch needs a provider
        await agent.control(template)
    with pytest.raises(ValueError, match='provider, model and effort together'):
        await agent.control(launch('verifier', model='grok-4.7'))        # not silently dropped
    long_name = {**CUSTOM, 'id': 'long', 'name': 'A' * 80}
    await agent.control({'action': 'save', 'revision': 1, 'definition': long_name})
    await agent.control(launch('long'))
    request = await started(calls)
    assert request['name'] == 'A' * 60                                   # a run's name is at most 60
    await agent.control({'action': 'run', 'id': 'long', 'revision': 2, 'session_id': 'session-a',
                         'request_id': uuid4().hex})
    async with asyncio.timeout(3):
        while sum(c['action'] == 'session_agent_start' for c in calls) < 2:
            await asyncio.sleep(.005)
    assert [c for c in calls if c['action'] == 'session_agent_start'][1]['permission'] == 'plan'   # its saved access
    await agent.close()


# --- the main model's tools --------------------------------------------------------------------------------

def text_of(result):
    return result['content'][0]['text']


@pytest.fixture
def tools(tmp_path, monkeypatch):
    path = tmp_path / 'agents.json'
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(path))
    DefinitionStore().change({'action': 'save', 'revision': 0, 'definition': CUSTOM})
    received = []

    async def dispatch(payload):
        received.append(payload)
        return {'run_id': payload.get('run_id'), 'state': 'queued'}
    return ToolContext(None, None, None, 'owner', workspace=tmp_path, session_agents=dispatch), received


@pytest.mark.asyncio
async def test_the_main_model_starts_a_saved_agent_by_name_as_the_owner_saved_it(tools):
    from dream.tools.agent_tools import agent_start
    context, received = tools
    with bind_context(context):
        result = await agent_start.handler({'request_id': '1' * 32, 'agent': 'release checker',
                                            'prompt': 'Check branch release/2.'})
        assert not result.get('is_error'), result
        sent = received[0]
        assert sent['action'] == 'session_agent_start' and sent['name'] == 'Release checker'
        assert sent['instructions'] == CUSTOM['instructions'] and sent['provider'] == '' and sent['model'] == ''
        assert sent['permission'] == 'plan' and sent['tools_off'] == ['internet', 'apps']
        assert sent['skills'] == ['gated-build'] and 'effort' not in sent
        verifier = await agent_start.handler({'request_id': '2' * 32, 'agent': 'Verifier', 'prompt': 'Check task 3.'})
        assert not verifier.get('is_error') and received[1]['tools_off'] == ['edit'] and 'permission' not in received[1]
        assert received[1]['instructions'].startswith('You are an independent verification agent')
        planner = await agent_start.handler({'request_id': '6' * 32, 'agent': 'planner', 'prompt': 'Plan it.'})
        assert not planner.get('is_error') and received[2]['tools_off'] == ['edit'] and 'permission' not in received[2]


@pytest.mark.asyncio
async def test_a_saved_agent_cannot_be_rewritten_by_the_call_and_a_wrong_name_lists_the_real_ones(tools, monkeypatch):
    from dream.tools.agent_tools import agent_start
    monkeypatch.setattr(dream_agents, 'provider_choices', lambda: [{'key': 'grok'}])
    context, received = tools
    base = {'request_id': '3' * 32, 'agent': 'Planner', 'prompt': 'Plan task 3.'}
    with bind_context(context):
        for extra, why in (({'instructions': 'Do something else.'}, 'exactly one of agent'),
                           ({'template_id': 'researcher'}, 'exactly one of agent'),
                           ({'provider': 'grok'}, 'provider and model together'),
                           ({'effort': 'high'}, 'main conversation'),
                           ({'agent': 'Nobody'}, 'Saved agents:')):
            result = await agent_start.handler({**base, **extra})
            assert result.get('is_error') and why in text_of(result), (extra, text_of(result))
        assert received == []
        # a run may be given less access than the owner saved, never more (the Release checker is saved read-only)
        for more in ('ask', 'accept-edits', 'auto'):
            raised = await agent_start.handler({**base, 'agent': 'Release checker', 'permission': more})
            assert raised.get('is_error') and 'less, never more' in text_of(raised), more
        assert (await agent_start.handler({**base, 'permission': 'root'})).get('is_error')
        assert received == []
        other = await agent_start.handler({**base, 'provider': 'grok', 'model': 'grok-4.7', 'permission': 'plan'})
        assert not other.get('is_error'), text_of(other)
        assert (received[0]['provider'], received[0]['model']) == ('grok', 'grok-4.7')
        # an agent saved with the conversation's own access ('') may be tightened to any level for one run
        tight = await agent_start.handler({'request_id': '5' * 32, 'agent': 'Software engineer', 'prompt': 'x',
                                           'permission': 'ask'})
        assert not tight.get('is_error') and received[1]['permission'] == 'ask'
        # the two older ways still need an explicit provider and exact model
        loose = await agent_start.handler({'request_id': '4' * 32, 'prompt': 'x', 'template_id': 'researcher'})
        assert loose.get('is_error') and 'provider, model' in text_of(loose)


@pytest.mark.asyncio
async def test_the_catalog_lists_saved_agents_and_shows_one_whole(tmp_path, monkeypatch):
    from dream.core import bench_calls
    from dream.tools.agent_tools import agent_catalog
    from dream.tui.app import App
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'agents.json'))
    DefinitionStore().change({'action': 'save', 'revision': 0, 'definition': CUSTOM})
    monkeypatch.setattr(bench_calls, 'agent_choices', lambda **kwargs: [])
    context = ToolContext(None, None, None, 'owner', workspace=tmp_path)
    app = App.__new__(App)
    app.mode = 'auto'
    app.engine = SimpleNamespace(session_id='owner', workspace=tmp_path, _tool_context=context,
                                 provider=SimpleNamespace(kind='openai'))
    app._bind_session_agents()
    with bind_context(context):
        catalog = json.loads(text_of(await agent_catalog.handler({})))
        names = [row['name'] for row in catalog['agents']]
        assert names[:3] == ['Planner', 'Software engineer', 'Verifier'] and names[-1] == 'Release checker'
        assert all('instructions' not in row and row['description'] for row in catalog['agents'])
        assert 'agent_start(agent=' in catalog['agents_note']
        one = json.loads(text_of(await agent_catalog.handler({'agent': 'release checker'})))
        assert one['agents'][0]['instructions'] == CUSTOM['instructions'] and one['templates'] == []
        both = await agent_catalog.handler({'agent': 'Verifier', 'template_id': 'researcher'})
        assert both.get('is_error')


# --- the follow-up gate, second round ---------------------------------------------------------------------------

def test_gate5_round_two_an_untouched_planner_saved_read_only_follows_the_default_and_a_changed_one_is_kept(tmp_path):
    """A definitions file written while the Planner was still Read only keeps every ready-made agent as it was
    then. One the owner never changed follows the current default; one he changed in any way is kept exactly."""
    import hashlib
    now = next(d for d in DEFAULTS if d['id'] == 'planner')
    old_text = now['instructions'].replace(
        'You may run commands that only look (versions, listings, git status and diff, what\n'
        'the tests collect) to ground the plan; run nothing that changes the project. If you\n'
        'cannot run commands at all, plan from the files and say what you could not confirm.\n', '')
    assert hashlib.sha256(old_text.encode()).hexdigest() == dream_agents._SUPERSEDED['planner'][0]['instructions']
    old = {**now, 'permission': 'plan', 'tools_off': [], 'instructions': old_text}
    path = tmp_path / 'agents.json'

    def saved(planner):
        rows = [planner if d['id'] == 'planner' else d for d in DEFAULTS]
        path.write_text(json.dumps({'version': 1, 'revision': 3, 'definitions': rows, 'removed': []}))
        before = path.read_bytes()
        read = next(d for d in DefinitionStore(path).read()['definitions'] if d['id'] == 'planner')
        assert path.read_bytes() == before                        # reading never rewrites the file
        return read

    assert saved(old) == now                                      # never changed: the current default
    for change in ({'permission': 'ask'}, {'tools_off': ['internet']}, {'instructions': old_text + ' Be brief.'},
                   {'name': 'My planner'}, {'description': 'Mine.'}, {'skills': ['gated-build']},
                   {'provider': 'grok', 'model': 'grok-4.7'}):
        mine = {**old, **change}
        assert saved(mine) == validate_definition(mine, check_capabilities=False), change      # his: kept exactly
    assert saved({**now, 'permission': 'plan'}) == {**now, 'permission': 'plan'}      # Read only chosen on the new one
