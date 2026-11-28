"""DREAM-784: fewer wasted steps in tool calls. Seen live on 2026-11-28, each refused once and sent again:
{"minutes": "10"}, {"gated": "true"}, {"run_ids": "[\\"a1b2...\\"]"}, request_id "plan-report-tool-1".

No engine, provider or model: the backend's own tool execution with scripted tools, and the agent tools with a
scripted agent host."""
import json
from types import SimpleNamespace

import pytest

from dream.core.backends.openai_compat import _typed_text
from dream.tools.context import ToolContext, bind_context
from test_description_discovery_http import _backend

SCHEMA = {'type': 'object', 'additionalProperties': False, 'properties': {
    'minutes': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 60},
    'count': {'type': 'integer', 'minimum': 0},
    'gated': {'type': 'boolean'},
    'run_ids': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 3},
    'options': {'type': 'object'},
    'either': {'type': ['integer', 'null']},
    'note': {'type': 'string'},
    'flexible': {'type': ['number', 'string']},
    'anything': {},
    'phases': {'type': 'array', 'items': {'type': 'object'}}}}


def _probe(calls, schema=SCHEMA, name='probe'):
    async def handler(args):
        calls.append(args)
        return {'content': [{'type': 'text', 'text': 'ran'}]}
    return SimpleNamespace(name=name, description='Probes how arguments arrive. ' + 'prose ' * 20,
                           input_schema=schema, handler=handler)


@pytest.mark.parametrize(('sent', 'arrives'), [
    ({'minutes': '10'}, {'minutes': 10}),
    ({'minutes': ' 0.5 '}, {'minutes': 0.5}),                              # plain spaces at the ends, no more
    ({'minutes': '+7'}, {'minutes': 7}),
    ({'count': '007'}, {'count': 7}),
    ({'gated': 'true'}, {'gated': True}),
    ({'gated': 'False'}, {'gated': False}),
    ({'run_ids': '["a1", "b2"]'}, {'run_ids': ['a1', 'b2']}),
    ({'run_ids': ' [] '}, {'run_ids': []}),
    ({'options': '{"deep": {"n": "1"}}'}, {'options': {'deep': {'n': '1'}}}),
    ({'either': '3'}, {'either': 3}),
    ({'minutes': '10', 'gated': 'true', 'note': '10'}, {'minutes': 10, 'gated': True, 'note': '10'}),
])
@pytest.mark.asyncio
async def test_text_that_spells_the_wanted_value_is_read_as_it(sent, arrives):
    calls = []
    out, failed = await _backend([_probe(calls)], mode='descriptions')._exec_tool('probe', dict(sent))
    assert not failed, out
    assert calls == [arrives] and [type(v) for v in calls[0].values()] == [type(v) for v in arrives.values()]


@pytest.mark.parametrize('sent', [
    {'note': '10'}, {'note': 'true'}, {'note': '["a"]'},                 # text is wanted: text it stays
    {'flexible': '10'}, {'anything': '10'}, {'anything': 'true'},         # text is acceptable, or nothing is said
    {'phases': [{'count': '1'}]},                                         # only the top level is read
])
@pytest.mark.asyncio
async def test_text_stays_text_where_text_is_acceptable_and_below_the_top_level(sent):
    calls = []
    out, failed = await _backend([_probe(calls)], mode='descriptions')._exec_tool('probe', json.loads(json.dumps(sent)))
    assert not failed and calls == [sent], out


@pytest.mark.parametrize('sent', [
    {'minutes': 'ten'}, {'minutes': '10 minutes'}, {'minutes': '1e3'}, {'minutes': '0x10'}, {'minutes': ''},
    {'minutes': 'NaN'}, {'minutes': 'true'}, {'minutes': '1_0'}, {'minutes': '１０'}, {'minutes': '1,5'},
    {'minutes': '9' * 19}, {'count': '5.0'}, {'count': '-1'},            # not a number as written, or out of range
    {'minutes': '999'}, {'minutes': '0'},                                 # read, then refused by the tool's own limits
    {'gated': 'yes'}, {'gated': '1'}, {'gated': 'TRUE'}, {'gated': ' maybe '},
    {'run_ids': 'a1,b2'}, {'run_ids': '{"a": 1}'}, {'run_ids': '["a"'}, {'run_ids': '[1, 2]'},
    {'run_ids': '["a", "b", "c", "d"]'}, {'options': '[1]'}, {'options': 'null'}, {'either': 'null'},
    # the gate's first round: exact means exact, and only real JSON is read
    {'minutes': '10\n'}, {'minutes': '\t10'}, {'minutes': '\x1f10'}, {'minutes': '10\x00'}, {'gated': 'true\n'},
    {'run_ids': '[NaN]'}, {'run_ids': '[Infinity]'}, {'run_ids': '[1e999]'}, {'options': '{"a": NaN}'},
    {'run_ids': '["a"]\n'}, {'run_ids': '\n["a"]'}, {'options': '{"a": 1}\t'}, {'run_ids': '["a"] x'},
    {'options': '{"a": -Infinity}'}, {'run_ids': '[' * 100_000}, {'options': '{"a":' * 50_000},
    {'run_ids': '[' * 9_000 + ']' * 9_000},
])
@pytest.mark.asyncio
async def test_anything_else_is_refused_exactly_as_before(sent):
    calls = []
    out, failed = await _backend([_probe(calls)], mode='descriptions')._exec_tool('probe', dict(sent))
    assert failed and 'Invalid arguments for probe' in out and calls == [], (sent, out)


@pytest.mark.asyncio
async def test_a_connected_servers_tool_is_given_exactly_what_was_sent():
    from dream.core.tool_validation import _EXTERNAL
    calls = []
    tool = _probe(calls, {'type': 'object', 'properties': {'minutes': {'type': 'number'}}}, 'ext__probe')
    tool._dream_external_schema = _EXTERNAL
    out, failed = await _backend([tool], mode='descriptions')._exec_tool('ext__probe', {'minutes': '10'})
    assert failed and calls == []                                         # its own schema refuses the text, as before


def test_reading_never_changes_what_it_was_given_and_tolerates_any_shape():
    sent = {'minutes': '10', 'note': 'x'}
    read = _typed_text(SCHEMA, sent)
    assert read == {'minutes': 10, 'note': 'x'} and sent == {'minutes': '10', 'note': 'x'} and read is not sent
    same = {'minutes': 10}
    assert _typed_text(SCHEMA, same) is same
    for schema in (None, True, {}, {'properties': None}, {'properties': {'minutes': None}}, {'properties': {'minutes': {'type': 5}}},
                   {'properties': {'minutes': {'type': ['number', 7]}}}):
        assert _typed_text(schema, {'minutes': '10'}) == {'minutes': '10'}
    for args in (None, 'text', ['10'], 7):
        assert _typed_text(SCHEMA, args) is args
    assert _typed_text(SCHEMA, {'options': '{' * 300_000}) == {'options': '{' * 300_000}     # too long to be a slip


# --- the id a request runs under ---------------------------------------------------------------------------------

@pytest.fixture
def lead(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'agents.json'))
    sent = []

    async def agents(payload):
        sent.append(payload)
        if payload['action'] == 'session_agent_status':
            return {'runs': []}
        return {'run_id': payload.get('run_id'), 'session_id': payload['session_id'], 'state': 'queued'}
    context = ToolContext(None, None, None, 'conversation-one', workspace=tmp_path, session_agents=agents)
    return SimpleNamespace(context=context, sent=sent)


async def _start(lead, **extra):
    from dream.tools.agent_tools import agent_start
    with bind_context(lead.context):
        result = await agent_start.handler({'agent': 'Researcher', 'prompt': 'Read the folder.', **extra})
    assert not result.get('is_error'), result
    return [p for p in lead.sent if p['action'] == 'session_agent_start'][-1]['run_id']


@pytest.mark.asyncio
async def test_a_request_needs_no_invented_id_and_a_label_is_still_a_retry_key(lead):
    """Live: agent_start with request_id "plan-report-tool-1" was refused (32 hexadecimal characters wanted)."""
    from dream.tools.agent_tools import _ID, agent_start
    none_a, none_b = await _start(lead), await _start(lead)
    assert _ID.fullmatch(none_a) and _ID.fullmatch(none_b) and none_a != none_b      # no label: a new run each time
    label_a = await _start(lead, request_id='plan-report-tool-1')
    assert _ID.fullmatch(label_a) and await _start(lead, request_id='plan-report-tool-1') == label_a   # a retry
    assert await _start(lead, request_id=' plan-report-tool-1 ') == label_a                              # spacing aside
    assert await _start(lead, request_id='plan-report-tool-2') != label_a
    assert await _start(lead, request_id='a' * 32) == 'a' * 32                         # a real id is used as it is
    other = SimpleNamespace(context=ToolContext(None, None, None, 'conversation-two', workspace=lead.context.workspace,
                                                session_agents=lead.context.session_agents), sent=lead.sent)
    assert await _start(other, request_id='plan-report-tool-1') != label_a             # another conversation's label
    schema = agent_start.input_schema
    assert schema['required'] == ['prompt'] and 'pattern' not in schema['properties']['request_id']
    with bind_context(lead.context):
        for bad in ('', '   ', 'x' * 121, 7, ['a']):
            refused = await agent_start.handler({'agent': 'Researcher', 'prompt': 'x', 'request_id': bad})
            assert refused.get('is_error') and 'request_id is optional text' in refused['content'][0]['text'], bad


@pytest.mark.asyncio
async def test_a_message_needs_no_invented_id_either(lead):
    from dream.tools.agent_tools import _ID, agent_message
    run, other_run = 'a' * 32, 'b' * 32

    async def message(**extra):
        with bind_context(lead.context):
            result = await agent_message.handler({'run_id': extra.pop('run', run), 'prompt': 'Fix finding 1.', **extra})
        assert not result.get('is_error'), result
        return [p for p in lead.sent if p['action'] == 'session_agent_message'][-1]['message_id']
    first, second = await message(), await message()
    assert _ID.fullmatch(first) and first != second
    labelled = await message(message_id='fix-1')
    assert _ID.fullmatch(labelled) and await message(message_id='fix-1') == labelled
    assert await message(message_id='fix-1', run=other_run) != labelled                # the same label, another agent
    assert await message(message_id='c' * 32) == 'c' * 32
    assert agent_message.input_schema['required'] == ['run_id', 'prompt']
    with bind_context(lead.context):                                                   # the run is still named exactly
        refused = await agent_message.handler({'run_id': 'my-builder', 'prompt': 'x'})
    assert refused.get('is_error') and '32 lowercase hexadecimal' in refused['content'][0]['text']


@pytest.mark.asyncio
async def test_a_start_says_how_the_result_comes_back(lead):
    """The owner's [feedback]: a model told only that the result "is handed to this conversation"
    ends its turn with "I will report when it is done", and nothing ever calls it back."""
    from dream.tools.agent_tools import STARTED_NOTE, agent_start
    with bind_context(lead.context):
        result = await agent_start.handler({'agent': 'Researcher', 'prompt': 'Read the folder.'})
    answer = json.loads(result['content'][0]['text'])
    assert answer['note'] == STARTED_NOTE and len(answer['run_id']) == 32
    for words in ('call agent_wait with this run_id', 'Nothing calls you back after your turn ends',
                  'only if that turn comes within two hours',
                  'while this conversation is open, agent_wait or agent_status reads it',
                  'wait for it before you finish'):
        assert words in STARTED_NOTE and words.split(' with this')[0] in STARTED_NOTE, words
    # the hand-over really is dropped after two hours (the gate ran it): the note must not promise more
    from dream.core import session_agents
    assert session_agents._HANDED_KEPT_S == 2 * 60 * 60 and 'at the start of your next turn' not in STARTED_NOTE
    described = ' '.join(agent_start.description.split())
    assert 'Nothing calls you back after your turn ends' in described and 'call agent_wait' in described
    assert 'within two hours' in described
    assert 'handed to this conversation when it finishes' not in described


# --- the gate's first round ----------------------------------------------------------------------------------------

@pytest.mark.parametrize('sent', [
    {'run_ids': '[NaN]'}, {'run_ids': '[Infinity]'}, {'run_ids': '[1e999]'}, {'run_ids': '[' * 100_000},
    {'minutes': '10\n'}, {'minutes': 'ten'}, {'gated': 'yes'},
])
@pytest.mark.asyncio
async def test_the_same_refusal_as_before_word_for_word(sent):
    """Text that is not read is refused by the tool's own schema, in the words it always was: "expected array",
    "expected number". Reading must never be the reason a refusal changes or a call raises."""
    calls = []
    out, failed = await _backend([_probe(calls)], mode='descriptions')._exec_tool('probe', dict(sent))
    wanted = {'run_ids': 'expected array', 'minutes': 'expected number', 'gated': 'expected boolean'}[next(iter(sent))]
    assert failed and calls == [] and f'at {next(iter(sent))}: {wanted}' in out, out[:200]
    assert 'finite JSON' not in out and 'Error' not in out.split('Invalid arguments')[0]


@pytest.mark.parametrize('kind', [{'a': 1}, ['number', {'a': 1}], ['number', ['x']], [['number']], 5, None, True,
                                  ['number', None], []])
@pytest.mark.asyncio
async def test_a_schema_with_an_odd_type_never_makes_reading_raise(kind):
    assert _typed_text({'properties': {'n': {'type': kind}}}, {'n': '10'}) == {'n': '10'}
    calls = []
    tool = _probe(calls, {'type': 'object', 'properties': {'n': {'type': kind}}}, 'odd')
    out, failed = await _backend([tool], mode='descriptions')._exec_tool('odd', {'n': '10'})   # refused or run: never raised
    assert isinstance(out, str) and (failed or calls == [{'n': '10'}])


def test_reading_is_quick_and_leaves_long_text_alone():
    import time as clock
    started = clock.perf_counter()
    for text in ('[' * 100_000, '{"a":' * 50_000, '[' + '1,' * 9_000 + '1]', ' ' * 19_000 + '10', '9' * 20_000):
        _typed_text(SCHEMA, {'run_ids': text, 'minutes': text, 'options': text})
    assert clock.perf_counter() - started < 1.0
    big = '[' + ','.join('"x"' for _ in range(6_000)) + ']'                # over the length a slip can have
    assert len(big) > 20_000 and _typed_text(SCHEMA, {'run_ids': big}) == {'run_ids': big}
    small = '[' + ','.join('"x"' for _ in range(3)) + ']'
    assert _typed_text(SCHEMA, {'run_ids': small}) == {'run_ids': ['x', 'x', 'x']}


def test_an_agent_the_owner_names_is_agent_start_not_task():
    """Live: "have the Researcher look at the files" went to task's built-in researcher, twice out of two; the
    owner's own Researcher from the Agents page was never started."""
    from test_description_discovery_http import _tool
    backend = _backend([_tool('test_write', [], required=('path',))], mode='descriptions')
    backend._subagents = {'researcher': SimpleNamespace(description='Researches. More.'),
                          'verifier': SimpleNamespace(description='Verifies. More.')}
    described = backend._task_schema()['function']['description']
    for words in ('When the owner names one of their saved agents', 'that is agent_start, not task',
                  'agent_catalog lists them and agent_wait gets the result', '- researcher: Researches.'):
        assert words in described, words
    assert 'is handed to you when it finishes' not in described          # no longer how a result is said to arrive
    from dream.core.tool_one_liners import ONE_LINERS
    assert 'the owner named' in ONE_LINERS['agent_start'] and 'agent_wait' in ONE_LINERS['agent_start']


@pytest.mark.asyncio
async def test_an_agent_the_owner_built_wins_over_a_built_in_helper_of_the_same_name(tmp_path, monkeypatch):
    """Live, after the description was changed: "have the Researcher look at the files" still called task's built-in
    researcher. Where the owner has built his own, his is the one to start."""
    from copy import deepcopy
    from dream.gui.dream_agents import DEFAULTS, DefinitionStore
    from test_description_discovery_http import _tool
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'agents.json'))
    ran, able = [], {'ok': True, 'why': ''}

    async def agents(payload):
        return dict(able) if payload['action'] == 'can_delegate' else {}
    context = ToolContext(None, None, None, 'conversation-one', workspace=tmp_path, session_agents=agents)

    def backend(with_agent_tools=True):
        tools = [_tool('test_write', [], required=('path',))] + ([_tool('agent_start', [])] if with_agent_tools else [])
        made = _backend(tools, mode='descriptions')
        made._subagents = {'researcher': SimpleNamespace(description='Researches. More.'),
                           'coder': SimpleNamespace(description='Codes. More.')}

        async def run_subagent(kind, prompt, **kwargs):
            ran.append(kind)
            return 'the built-in helper ran', False
        made._run_subagent = run_subagent
        return made

    async def task(made, kind='researcher'):
        with bind_context(context):
            return await made._exec_tool('task', {'subagent_type': kind, 'prompt': 'Read the folder.'})
    # no saved agents at all, and a ready-made Researcher he never changed: the built-in helper, as before
    assert await task(backend()) == ('the built-in helper ran', False)
    store = DefinitionStore()
    store.change({'action': 'save', 'revision': 0, 'definition': {
        'name': 'Release notes writer', 'description': 'x', 'instructions': 'Write notes.', 'provider': '', 'model': '',
        'effort': None, 'trigger': 'manual', 'mode': 'work', 'permission': '', 'tools_off': [], 'skills': []}})
    assert await task(backend()) == ('the built-in helper ran', False) and ran == ['researcher', 'researcher']
    # he changes his Researcher: his takes the built-in one's place
    mine = deepcopy(next(d for d in DEFAULTS if d['id'] == 'researcher'))
    mine['tools_off'] = ['shell']
    store.change({'action': 'save', 'revision': store.read()['revision'], 'definition': mine})
    out, failed = await task(backend())
    assert not failed and ran == ['researcher', 'researcher']                      # the built-in one did not run
    for words in ('The owner has their own "Researcher" agent (saved on the Agents page',
                  'built-in researcher helper was not started', 'agent_start(agent="Researcher", prompt=<this same task in full>)',
                  'then agent_wait'):
        assert words in out, words
    assert 'cannot see' not in out and 'at any time' not in out      # it is given the whole conversation as a file
    # agent_start switched off in settings: the model is not sent to a tool that would refuse it
    from dream import extensions
    monkeypatch.setattr(extensions, 'tool_enabled', lambda tool: getattr(tool, 'name', '') != 'agent_start')
    assert await task(backend()) == ('the built-in helper ran', False)
    monkeypatch.undo()
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'agents.json'))
    ran.pop()
    assert (await task(backend(), 'coder'))[0] == 'the built-in helper ran'        # a helper he has no agent for
    # an agent he made himself under a helper's name counts the same
    store.change({'action': 'save', 'revision': store.read()['revision'], 'definition': {
        'name': 'Coder', 'description': 'x', 'instructions': 'Code my way.', 'provider': '', 'model': '',
        'effort': None, 'trigger': 'manual', 'mode': 'work', 'permission': '', 'tools_off': [], 'skills': []}})
    assert 'The owner has their own "Coder" agent' in (await task(backend(), 'coder'))[0]
    # where this conversation cannot start agents, or has no agent tools, the built-in helper runs as before
    able.update(ok=False)
    assert await task(backend()) == ('the built-in helper ran', False)
    able.update(ok=True)
    assert await task(backend(with_agent_tools=False)) == ('the built-in helper ran', False)
    # reset to the ready-made Researcher: nothing of his to prefer
    store.change({'action': 'reset', 'revision': store.read()['revision'], 'id': 'researcher'})
    assert await task(backend()) == ('the built-in helper ran', False)
    # trouble reading his agents is never a reason to fail a task call
    (tmp_path / 'agents.json').write_text('{not json')
    assert await task(backend()) == ('the built-in helper ran', False)
