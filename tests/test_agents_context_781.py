"""DREAM-781. What a started agent is given of the conversation that started it:

- A model brought in can see the WHOLE conversation (the owner's standing rule): a started agent still opens with
  the last few messages, and the whole conversation -- tool calls and results included -- is a reference file it
  can read.
- A phase's verifier checks the work, not the builder's account of it: it is started with no conversation at all.

Fixture engines only: no provider is contacted and no model is loaded."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream.bots.engines import Engines
from dream.core.backends.base import Event
from dream.core.session_agents import SessionAgentHost, _CONVERSATION_FILE

MESSAGES = [
    {'role': 'system', 'content': 'PRIVATE SYSTEM PROMPT'},
    {'role': 'user', 'content': 'Build a CSV report tool. FIRST-REQUEST-MARKER'},
    {'role': 'assistant', 'content': 'I will read the sample first.', 'reasoning_content': 'HIDDEN REASONING',
     'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'read_file',
                                                                 'arguments': '{"path": "sample.csv"}'}}]},
    {'role': 'tool', 'tool_call_id': 'c1', 'content': 'region,amount\nNorth,10 TOOL-RESULT-MARKER'},
    *[{'role': 'assistant' if i % 2 else 'user', 'content': f'middle message {i}'} for i in range(12)],
    {'role': 'user', 'content': 'Now add the totals row. LAST-REQUEST-MARKER'},
]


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

    def finish(self):
        self.outputs.put_nowait(Event('assistant_done', 'done'))
        self.outputs.put_nowait(None)


@pytest.fixture
async def host(tmp_path, monkeypatch):
    async def refresh(self, **kwargs):
        pass
    monkeypatch.setattr(Engines, 'refresh', refresh)
    monkeypatch.setattr(Engines, 'ready', lambda *a: (True, ''))
    monkeypatch.setattr(Engines, 'models', lambda *a: {'local': {'model': 'local-fixture'}})
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (workspace / '.git').mkdir()
    parent = SimpleNamespace(session_id='parent-one', workspace=workspace, provider=SimpleNamespace(key='machx'),
                             model='local-fixture', backend=SimpleNamespace(messages=list(MESSAGES)),
                             _session_mcp_configs=(), _tool_context=None)
    engines = []
    state = SimpleNamespace(parent=parent, engines=engines)
    state.host = SessionAgentHost(lambda: state.parent, lambda: 'auto', lambda event: None,
                                  root=tmp_path / 'private-agents',
                                  engine_factory=lambda **kw: engines.append(EngineFixture(**kw)) or engines[-1])
    yield state
    await asyncio.wait_for(state.host.close(), 3)


def start(run='a' * 32, **extra):
    return {'action': 'session_agent_start', 'run_id': run, 'session_id': 'parent-one', 'provider': 'machx',
            'name': 'Builder', 'instructions': 'Build the task.', 'prompt': 'Write the totals row.', **extra}


async def started(state, count=1):
    async with asyncio.timeout(3):
        while not (len(state.engines) >= count and state.engines[count - 1].prompts):
            await asyncio.sleep(.005)
    return state.engines[count - 1]


async def test_an_agent_opens_with_the_last_messages_and_can_read_the_whole_conversation(host):
    await host.host.control(start())
    engine = await started(host)
    prompt = engine.prompts[0]
    assert 'LAST-REQUEST-MARKER' in prompt and prompt.endswith('Write the totals row.')
    assert 'FIRST-REQUEST-MARKER' not in prompt and 'TOOL-RESULT-MARKER' not in prompt      # the excerpt is the last few
    bot = engine.kwargs['bot']
    # the file's full path: this agent works in the project folder, where a relative "files/..." names nothing
    kept = bot.home / 'files' / _CONVERSATION_FILE
    assert f'reference file {kept} (read_file with that exact path)' in prompt and kept.is_file()
    assert 'reference file files/' not in prompt
    assert not (Path(bot.work()) / 'files' / _CONVERSATION_FILE).exists()
    work = Path(bot.work())
    for reader in ('read_file', 'grep', 'list_dir'):               # read without asking: it was DENIED outright
        assert bot.refuse(reader, {'path': str(kept if reader != 'list_dir' else kept.parent)}, work) is None, reader
    # and that is all that opened. It cannot write there; the rest of its private folder, another agent's
    # documents and Dream's data stay off limits; so does a deny-listed name inside files/.
    for tool_, args in (('write_file', {'path': str(kept), 'content': 'x'}),
                        ('edit_file', {'path': str(kept), 'old': 'a', 'new': 'b'}),
                        ('read_file', {'path': str(bot.home / 'settings.json')}),
                        ('read_file', {'path': str(bot.home / 'BOT.md')}),
                        ('read_file', {'path': str(bot.home.parent / ('agent-' + 'b' * 32) / 'files' / _CONVERSATION_FILE)}),
                        ('read_file', {'path': str(kept.parent / '.env')}),
                        ('read_file', {'path': str(kept.parent / '..' / 'settings.json')}),
                        ('list_dir', {'path': str(bot.home)}),
                        ('list_dir', {'path': str(bot.home.parent)})):
        verdict = bot.refuse(tool_, args, work)
        assert verdict is not None and verdict[0] == 'deny', (tool_, args, verdict)
    # files/ swapped for a link: nothing under the link's target becomes "its own documents" (the gate read
    # Dream's data and ~/.ssh this way). The folder is restored afterwards.
    import os
    files, aside = kept.parent, kept.parent.with_name('files-aside')
    secret = bot.home.parent.parent / 'secret-data.txt'
    secret.write_text('not for an agent')
    os.rename(files, aside)
    try:
        os.symlink(secret.parent, files)
        for path in (files / secret.name, files / 'runs.json', Path(str(files)) / '..' / secret.name):
            verdict = bot.refuse('read_file', {'path': str(path)}, work)
            assert verdict is not None and verdict[0] == 'deny', (path, verdict)
    finally:
        os.unlink(files)
        os.rename(aside, files)
    assert bot.refuse('read_file', {'path': str(kept)}, work) is None
    assert f"Reference documents are in {bot.home / 'files'}/" in bot.prompt_tier()
    whole = (bot.home / 'files' / _CONVERSATION_FILE).read_text()
    for needed in ('FIRST-REQUEST-MARKER', 'MAIN MODEL CALLED read_file', '{"path": "sample.csv"}',
                   'RESULT OF read_file', 'TOOL-RESULT-MARKER', 'middle message 5', 'LAST-REQUEST-MARKER'):
        assert needed in whole, needed
    assert 'PRIVATE SYSTEM PROMPT' not in whole and 'HIDDEN REASONING' not in whole
    assert whole.index('FIRST-REQUEST-MARKER') < whole.index('TOOL-RESULT-MARKER') < whole.index('LAST-REQUEST-MARKER')
    assert _CONVERSATION_FILE in bot.prompt_tier()               # named among its reference documents
    engine.finish()


async def test_a_verifier_started_without_the_conversation_gets_only_its_task(host):
    await host.host.control(start(name='Verifier', prompt='Check the totals row.', context='none'))
    engine = await started(host)
    assert engine.prompts[0] == 'Check the totals row.'
    files = engine.kwargs['bot'].home / 'files'
    assert not (files / _CONVERSATION_FILE).exists()
    engine.finish()
    with pytest.raises(ValueError, match='Invalid agent context'):
        await host.host.control(start('b' * 32, context='everything'))


async def test_a_conversation_with_nothing_to_show_points_at_no_file(host):
    host.parent.backend = SimpleNamespace(messages=[])
    await host.host.control(start())
    engine = await started(host)
    assert engine.prompts[0] == 'Write the totals row.'
    assert not (engine.kwargs['bot'].home / 'files' / _CONVERSATION_FILE).exists()
    engine.finish()


@pytest.mark.asyncio
async def test_the_gate_starts_its_verifier_without_the_builders_conversation(tmp_path, monkeypatch):
    from dream import config
    from dream.tools.agent_tools import plan_gate
    from dream.tools.context import ToolContext, bind_context
    from dream.tools.project import _LAST_PLAN, update_plan
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'dream-data')
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'dream-data' / 'agents.json'))
    _LAST_PLAN.clear()
    starts = []

    async def agents(payload):
        action = payload['action']
        if action == 'session_agent_start':
            starts.append(payload)
            return {'run_id': payload['run_id'], 'session_id': 'owner', 'state': 'completed'}
        if action == 'session_agent_status':
            return {'runs': [{'run_id': s['run_id'], 'session_id': 'owner', 'name': s['name'], 'state': 'completed',
                              'result': '', 'error': '', 'events': []} for s in starts]}
        if action == 'session_agent_result':
            return {'run_id': payload['run_id'], 'state': 'completed', 'result': 'VERDICT: PASS'}
        if action == 'lead_model':
            return {'provider': 'anthropic', 'model': 'claude-fable-5-2'}
        return {'waiting': False, 'seen': 1, 'ok': True, 'why': ''}
    workspace = tmp_path / 'project'
    workspace.mkdir()
    shown = []
    with bind_context(ToolContext(None, None, None, 'owner', workspace=workspace, session_agents=agents,
                                  emit=lambda event: shown.append(event))):
        await update_plan.handler({'gated': True, 'phases': [
            {'name': 'Totals', 'status': 'in_progress', 'acceptance': ['the last row sums each column']}]})
        answer = json.loads((await plan_gate.handler({'phase': 'Totals', 'evidence': 'report.py', 'files': []}))['content'][0]['text'])
    assert answer['verdict'] == 'PASS' and starts[0]['context'] == 'none'
    assert starts[0]['tools_off'] == ['edit'] and 'permission' not in starts[0]


# --- an agent's result reaches the lead once (found in the desktop app's own wiring, after the hand-over) --------

def _awaiting_host(tmp_path):
    """A host with the app's kind of steer, which records what the lead was handed (as DREAM-534's tests do)."""
    from dream.core.session_agents import SessionAgentHost
    handed = []

    async def steer(session, name, run_id, text):
        handed.append((name, run_id, text))
        return {'status': 'delivered'}
    host = SessionAgentHost(lambda: None, lambda: 'auto', lambda event: None, root=tmp_path, steer=steer)
    host._valid = lambda row: True
    return host, handed


def _ends(host, run, result='the whole report'):
    row = {'run_id': run, 'session_id': 'lead-session', 'name': 'Verifier', '_scope': 'scope'}
    host._note_finished(row, {'state': 'running'})
    host._note_finished(row, {'state': 'completed', 'result': result})
    return row


@pytest.mark.asyncio
async def test_a_result_the_lead_is_waiting_for_is_not_also_handed_to_it_as_a_note(tmp_path):
    import time as clock
    from dream.core import session_agents
    host, handed = _awaiting_host(tmp_path)
    waited, other = 'a' * 32, 'b' * 32
    _ends(host, waited)
    _ends(host, other)
    host._awaited[waited] = clock.monotonic()                    # the lead's wait said so a moment ago
    await host._deliver_finished()
    assert [run for _, run, _ in handed] == [other]              # the run nobody is waiting for: handed as before
    # the lead read it from its wait and marked it seen: the note is dropped for good
    host._finished = [item for item in host._finished if item['row']['run_id'] != waited]
    host._awaited.clear()
    await host._deliver_finished()
    assert [run for _, run, _ in handed] == [other]
    # a lead that stops waiting without reading it (the wait ran out, the turn was interrupted) is still told
    late = 'c' * 32
    _ends(host, late)
    host._awaited[late] = clock.monotonic() - session_agents._AWAITED_S - 0.5
    await host._deliver_finished()
    assert [run for _, run, _ in handed] == [other, late]


@pytest.mark.asyncio
async def test_agent_wait_and_plan_gate_say_which_runs_they_wait_for(tmp_path, monkeypatch):
    from dream import config
    from dream.tools.agent_tools import agent_wait, plan_gate
    from dream.tools.context import ToolContext, bind_context
    from dream.tools.project import _LAST_PLAN, update_plan
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'dream-data')
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'dream-data' / 'agents.json'))
    _LAST_PLAN.clear()
    asked, starts, working = [], [], []

    async def agents(payload):
        action = payload['action']
        if action == 'session_agent_status':
            asked.append(payload.get('waiting_for'))
            state = working.pop(0) if working else 'completed'
            return {'runs': [{'run_id': s['run_id'], 'session_id': 'owner', 'name': s['name'], 'state': state,
                              'result': 'VERDICT: PASS', 'error': '', 'events': []} for s in starts]}
        if action == 'session_agent_start':
            starts.append(payload)
            return {'run_id': payload['run_id'], 'session_id': 'owner', 'state': 'running'}
        if action == 'session_agent_result':
            return {'run_id': payload['run_id'], 'state': 'completed', 'result': 'VERDICT: PASS'}
        if action == 'lead_model':
            return {'provider': 'anthropic', 'model': 'claude-fable-5-2', 'mode': 'auto'}
        return {'waiting': False, 'seen': 1, 'ok': True, 'why': ''}
    workspace = tmp_path / 'project'
    workspace.mkdir()
    with bind_context(ToolContext(None, None, None, 'owner', workspace=workspace, session_agents=agents)):
        await update_plan.handler({'gated': True, 'phases': [
            {'name': 'Parser', 'status': 'in_progress', 'acceptance': ['it parses']}]})
        gate = await plan_gate.handler({'phase': 'Parser', 'files': [], 'minutes': 0.01})
        assert not gate.get('is_error'), gate
        run = starts[0]['run_id']
        assert [run] in asked                                    # the gate waits for its verifier, by id
        asked.clear()
        working[:] = ['running', 'running']                      # no run named: it waits for the ones working now
        await agent_wait.handler({'minutes': 0.05})
        assert asked[0] is None and asked[1:] and all(a == [run] for a in asked[1:]), asked
        asked.clear()
        await agent_wait.handler({'run_ids': [run], 'minutes': 0.01})
        assert asked[-1] == [run]


@pytest.mark.asyncio
async def test_an_ending_read_before_it_was_published_is_never_queued(tmp_path):
    """The follow-up gate: the lead's poll landed between a run ending and the host publishing it, read the result
    and marked it seen; the note was queued afterwards and handed over three seconds later."""
    host, handed = _awaiting_host(tmp_path)
    run = 'd' * 32
    row = {'run_id': run, 'session_id': 'lead-session', 'name': 'Verifier', '_scope': 'scope'}
    host._rows[run] = row
    host._note_finished(row, {'state': 'running'})
    host._read.add(run)                                          # what session_agent_seen records for its own runs
    host._note_finished(row, {'state': 'completed', 'result': 'VERDICT: PASS'})        # published after the read
    assert host._finished == []
    await host._deliver_finished()
    assert handed == []
    # the same run sent more work ends again: that is news, and nobody has read it
    host._note_finished(row, {'state': 'running'})
    assert run not in host._read
    host._note_finished(row, {'state': 'completed', 'result': 'a second result'})
    await host._deliver_finished()
    assert [r for _, r, _ in handed] == [run] and 'a second result' in handed[0][2]


# --- the follow-up gate, second round ---------------------------------------------------------------------------

def test_gate5_round_two_the_file_is_readable_when_the_project_contains_the_agents_folder(tmp_path):
    """A conversation working in the home folder: Dream's agents folder is inside the project. The documents are
    still the agent's own, read-only, and nothing else of the agents folder opens."""
    from dataclasses import replace
    from dream.bots.mode import BotMode
    project = tmp_path / 'home'
    root = project / '.local' / 'share' / 'dream' / 'session-agents' / 'scope' / 'bots'
    home = root / ('agent-' + 'a' * 32)
    (home / 'files').mkdir(parents=True)
    (home / 'work').mkdir()
    kept = home / 'files' / _CONVERSATION_FILE
    kept.write_text('the conversation')
    (home / 'BOT.md').write_text('instructions')
    mode = replace(BotMode.from_home(home, {'DREAM_BOTS_ROOT': str(root), 'DREAM_BOT_NAME': 'Planner',
                                            'DREAM_BOT_DENY': str(root.parent.parent)}),
                   workspace_override=project)
    assert mode.refuse('read_file', {'path': str(kept)}, project) is None
    for tool_, path in (('write_file', kept), ('read_file', home / 'BOT.md'), ('read_file', root.parent / 'runs.json'),
                        ('read_file', root / ('agent-' + 'b' * 32) / 'files' / _CONVERSATION_FILE)):
        verdict = mode.refuse(tool_, {'path': str(path), 'content': 'x'}, project)
        assert verdict is not None and verdict[0] == 'deny', (tool_, path, verdict)


@pytest.mark.asyncio
async def test_gate5_round_two_seen_for_a_run_still_at_work_does_not_silence_its_ending(tmp_path):
    host, handed = _awaiting_host(tmp_path)
    run = 'e' * 32
    row = {'run_id': run, 'session_id': 'lead-session', 'name': 'Builder', '_scope': 'scope'}
    host._rows[run] = row
    host._row = lambda r: {'run_id': r['run_id'], 'state': state['now']}
    state = {'now': 'running'}
    host._note_finished(row, {'state': 'running'})
    here = {run}
    host._read.update(r for r in [run] if r in here and host._row(host._rows[r]).get('state') not in ('queued', 'running'))
    assert host._read == set()                                    # still at work: nothing to have read
    state['now'] = 'completed'
    host._note_finished(row, {'state': 'completed', 'result': 'done'})
    await host._deliver_finished()
    assert [r for _, r, _ in handed] == [run]
