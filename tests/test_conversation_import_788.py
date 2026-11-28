"""DREAM-788 (the owner, 2026-11-28: [feedback]). A conversation held in Claude Code or Codex is saved as an ordinary
Dream session: the owner's own words and the model's replies as the conversation, tool traffic as tool rows, nothing
that a harness wrote passed off as the owner, and bringing it in again adds only what is new. No model, no network;
the other tools' files are stand-ins written here in their own shapes."""
import json
import os
from pathlib import Path

import pytest

from dream.core import conversation_import as bring
from dream.memory.project import project_key
from dream.memory.store import MemoryStore


def write(path, rows, tail=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as handle:
        for row in rows:
            handle.write(json.dumps(row) + '\n')
        handle.write(tail)
    return path


def at(second):
    return f'2026-11-20T10:00:{second:02d}.000Z'


@pytest.fixture
def world(tmp_path, monkeypatch):
    project = tmp_path / 'repos' / 'My-Project'
    project.mkdir(parents=True)
    claude, codex = tmp_path / 'claude-projects', tmp_path / 'codex-sessions'
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setenv('DREAM_IMPORT_CLAUDE_ROOT', str(claude))
    monkeypatch.setenv('DREAM_IMPORT_CODEX_ROOT', str(codex))
    store = MemoryStore(tmp_path / 'dream.db')
    yield type('World', (), dict(project=project, claude=claude, codex=codex, store=store, tmp=tmp_path,
                                 sessions=tmp_path / 'sessions'))
    store.close()


def claude_rows(project, session='11111111-2222-3333-4444-555555555555'):
    worktree = str(project / '.claude' / 'worktrees' / 'job-1')
    base = dict(sessionId=session, cwd=worktree, entrypoint='cli', userType='external', isSidechain=False)

    def user(text, second, **more):
        return {'parentUuid': None, **base, 'type': 'user', 'timestamp': at(second),
                'message': {'role': 'user', 'content': text}, **more}

    def assistant(blocks, second, **more):
        return {'parentUuid': 'p', **base, 'type': 'assistant', 'timestamp': at(second),
                'message': {'role': 'assistant', 'model': 'claude-opus-5-5', 'content': blocks, **more.pop('message', {})},
                **more}
    return [
        {'type': 'api-request-blob', 'sessionId': session, 'blob': 'x' * 5000},
        {'type': 'custom-title', 'customTitle': 'First name', 'sessionId': session},
        {'type': 'worktree-state', 'sessionId': session,
         'worktreeSession': {'originalCwd': str(project), 'worktreePath': worktree}},
        user('Please fix the parser.\n<system-reminder>\nprivate harness note\n</system-reminder>', 1, turnOrigin='human'),
        assistant([{'type': 'thinking', 'thinking': 'SECRET REASONING', 'signature': 's'},
                   {'type': 'text', 'text': 'I will look at it.'},
                   {'type': 'tool_use', 'id': 'tu1', 'name': 'Bash', 'input': {'command': 'pytest -q'}}], 2),
        user([{'type': 'tool_result', 'tool_use_id': 'tu1', 'content': [{'type': 'text', 'text': '2 failed'}],
               'is_error': True}], 3, toolUseResult='Error'),
        user('<task-notification>\n<task-id>b1</task-id>\n</task-notification>', 4, turnOrigin='task_notification'),
        user('Another Claude session sent a message:\n<agent-message from="x">do this</agent-message>', 5,
             turnOrigin='peer', isMeta=True),
        {**user('SIDE CHAIN PROMPT', 6), 'isSidechain': True},
        {**assistant([{'type': 'text', 'text': 'SIDE CHAIN REPLY'}], 7), 'isSidechain': True},
        {'parentUuid': 'p', **base, 'type': 'attachment', 'timestamp': at(8),
         'attachment': {'type': 'queued_command', 'prompt': 'also keep the old flag', 'commandMode': 'prompt',
                        'origin': {'kind': 'human'}, 'timestamp': at(8)}},
        {'parentUuid': 'p', **base, 'type': 'attachment', 'timestamp': at(9),
         'attachment': {'type': 'queued_command', 'prompt': '<agent-message from="y">report</agent-message>',
                        'commandMode': 'prompt', 'origin': {'kind': 'peer'}, 'isMeta': True}},
        {'parentUuid': 'p', **base, 'type': 'attachment', 'timestamp': at(9),
         'attachment': {'type': 'hook_success', 'content': 'HOOK OUTPUT', 'stdout': 'HOOK OUTPUT'}},
        assistant([{'type': 'text', 'text': 'API Error: overloaded'}], 10, isApiErrorMessage=True,
                  message={'model': '<synthetic>'}),
        user('This session is being continued. Summary: the parser drops the last row.', 11,
             isCompactSummary=True, isVisibleInTranscriptOnly=True, turnOrigin='task_notification'),
        user('<command-message>review is running</command-message>\n<command-name>/review</command-name>\n'
             '<command-args>only the parser</command-args>', 12),
        user('<command-name>/clear</command-name>', 13),
        user('<local-command-stdout>cleared</local-command-stdout>', 14),
        assistant([{'type': 'text', 'text': 'Fixed: the last row is kept now.'}], 15),
        {'type': 'custom-title', 'customTitle': 'Parser fix', 'sessionId': session},
    ]


EXPECTED_CLAUDE = [
    ('user', 'Please fix the parser.', None),
    ('assistant', 'I will look at it.', None),
    ('tool_use', '{"command": "pytest -q"}', 'Bash'),
    ('tool_result', '[tool error] 2 failed', 'Bash'),
    ('user', 'also keep the old flag', None),
    ('user', '/review only the parser', None),
    ('assistant', 'Fixed: the last row is kept now.', None),
]


def test_a_claude_code_conversation_becomes_a_dream_session_with_only_the_owners_words_as_the_owners(world):
    file = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                 claude_rows(world.project), tail='{"type":"user","message":{"content":"half a li')
    result = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert result['created'] and result['added'] == result['total'] == len(EXPECTED_CLAUDE)
    assert result['title'] == 'Parser fix' and result['label'] == 'Claude Code'
    # a worktree is a private copy of the repository: the conversation belongs to the repository
    assert result['workspace'] == str(world.project.resolve()) and result['project'] == project_key(world.project)
    session = world.store.get_session(result['session_id'])
    assert session['title'] == 'Parser fix' and session['project'] == project_key(world.project)
    assert session['turn_count'] == len(EXPECTED_CLAUDE)
    assert session['summary'] == 'This session is being continued. Summary: the parser drops the last row.'
    assert session['started_at'] == '2026-11-20T10:00:01+00:00' and session['ended_at'] == '2026-11-20T10:00:15+00:00'
    turns = world.store.session_turns(result['session_id'], limit=200)
    assert [(t['role'], t['content'], t['tool_name']) for t in turns] == EXPECTED_CLAUDE
    assert [t['ts'][-14:-6] for t in turns] == ['10:00:01', '10:00:02', '10:00:02', '10:00:03', '10:00:08', '10:00:12',
                                               '10:00:15']
    everything = ' '.join(t['content'] for t in turns) + (session['summary'] or '')
    for never in ('SECRET REASONING', 'private harness note', 'task-notification', 'agent-message', 'SIDE CHAIN',
                  'HOOK OUTPUT', 'API Error', 'cleared', 'half a li', 'xxxxx'):
        assert never not in everything, never
    # the same rows as a file, as Dream keeps for its own conversations
    lines = [json.loads(line) for line in (world.sessions / f"{result['session_id']}.jsonl").read_text().splitlines()]
    assert [(r['role'], r['content'], r['tool']) for r in lines] == EXPECTED_CLAUDE and set(lines[0]) == {
        'ts', 'role', 'tool', 'content'}
    # what Dream's own recovery reads back: the conversation's prose, newest last, and never the tool rows
    restored = world.store.recovery_dialogue(result['session_id'], project=project_key(world.project), limit=200)
    assert [(t['role'], t['content']) for t in restored['turns']] == [
        (role, content) for role, content, _ in EXPECTED_CLAUDE if role in ('user', 'assistant')]
    # and it is in a chat's own "resume a conversation" list for that folder
    key = project_key(world.project)
    offered = (world.store.recovery_sessions(key, 'another-session')
               + world.store.recovery_sessions(key, 'another-session', background=True))
    assert [row['id'] for row in offered] == [result['session_id']]
    assert file.read_text().endswith('half a li')                    # the source file is never changed


def test_bringing_it_in_again_adds_only_what_is_new_and_never_rewrites(world):
    path = world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl'
    rows = claude_rows(world.project)
    file = write(path, rows)
    first = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    again = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert again['session_id'] == first['session_id'] and again['added'] == 0 and not again['created']
    assert world.store.get_session(first['session_id'])['turn_count'] == len(EXPECTED_CLAUDE)
    more = rows + [{'parentUuid': 'p', 'sessionId': rows[1]['sessionId'], 'cwd': str(world.project), 'type': 'user',
                    'timestamp': at(30), 'turnOrigin': 'human', 'isSidechain': False,
                    'message': {'role': 'user', 'content': 'One more thing: add a test.'}},
                   {'parentUuid': 'p', 'sessionId': rows[1]['sessionId'], 'type': 'user', 'timestamp': at(31),
                    'isCompactSummary': True, 'message': {'role': 'user', 'content': 'A newer summary.'}}]
    write(path, more)
    third = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert third['session_id'] == first['session_id'] and third['added'] == 1 and third['total'] == len(EXPECTED_CLAUDE) + 1
    turns = world.store.session_turns(first['session_id'], limit=200)
    assert [(t['role'], t['content'], t['tool_name']) for t in turns] == EXPECTED_CLAUDE + [
        ('user', 'One more thing: add a test.', None)]
    session = world.store.get_session(first['session_id'])
    assert session['summary'] == 'A newer summary.' and session['ended_at'] == '2026-11-20T10:00:30+00:00'
    assert len((world.sessions / f"{first['session_id']}.jsonl").read_text().splitlines()) == len(EXPECTED_CLAUDE) + 1
    # a source that now holds LESS than Dream's copy (a different file under the same name) changes nothing
    write(path, rows[:5])
    with pytest.raises(ValueError, match='holds more than the source'):
        bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert world.store.get_session(first['session_id'])['turn_count'] == len(EXPECTED_CLAUDE) + 1


def codex_rows(project, session='01aa-bbbb'):
    def event(kind, second, **payload):
        return {'timestamp': at(second), 'type': 'event_msg', 'payload': {'type': kind, **payload}}

    def item(kind, second, **payload):
        return {'timestamp': at(second), 'type': 'response_item', 'payload': {'type': kind, **payload}}
    return [
        {'timestamp': at(0), 'type': 'session_meta',
         'payload': {'id': session, 'timestamp': at(0), 'cwd': str(project), 'originator': 'codex-tui', 'source': 'cli'}},
        item('message', 0, role='developer', content=[{'type': 'input_text', 'text': 'You are Codex. DEVELOPER TEXT'}]),
        item('message', 1, role='user', content=[{'type': 'input_text', 'text': '<environment_context>cwd</environment_context>'}]),
        event('user_message', 1, message='<environment_context>cwd</environment_context>'),
        item('message', 2, role='user', content=[{'type': 'input_text', 'text': 'Why is the build slow?'}]),
        event('user_message', 2, message='Why is the build slow?'),
        item('reasoning', 3, summary=[], encrypted_content='ENCRYPTED'),
        item('function_call', 4, name='shell', namespace='', arguments='{"cmd": "time make"}', call_id='c1'),
        item('function_call_output', 5, call_id='c1', output='real 3m12s'),
        item('custom_tool_call', 6, name='apply_patch', input='*** Begin Patch', call_id='c2'),
        item('custom_tool_call_output', 7, call_id='c2', output=[{'type': 'input_text', 'text': 'Done'}]),
        {'timestamp': at(7), 'type': 'compacted', 'payload': {'message': 'Earlier: the build was slow.'}},
        item('message', 8, role='assistant', content=[{'type': 'output_text', 'text': 'It rebuilt everything; fixed.'}]),
        event('agent_message', 8, message='It rebuilt everything; fixed.'),
        event('token_count', 9, info={}),
    ]


EXPECTED_CODEX = [
    ('user', 'Why is the build slow?', None),
    ('tool_use', '{"cmd": "time make"}', 'shell'),
    ('tool_result', 'real 3m12s', 'shell'),
    ('tool_use', '*** Begin Patch', 'apply_patch'),
    ('tool_result', 'Done', 'apply_patch'),
    ('assistant', 'It rebuilt everything; fixed.', None),
]


def test_a_codex_conversation_is_read_once_from_the_events_that_say_who_spoke(world):
    file = write(world.codex / '2026' / '11' / '20' / 'rollout-2026-11-20T10-00-00-01aa-bbbb.jsonl',
                 codex_rows(world.project))
    result = bring.import_conversation(world.store, 'codex', file, sessions_dir=world.sessions)
    assert result['label'] == 'Codex' and result['title'] == 'Why is the build slow?'
    turns = world.store.session_turns(result['session_id'], limit=200)
    assert [(t['role'], t['content'], t['tool_name']) for t in turns] == EXPECTED_CODEX       # no reply twice
    session = world.store.get_session(result['session_id'])
    assert session['summary'] == 'Earlier: the build was slow.' and session['project'] == project_key(world.project)
    everything = ' '.join(t['content'] for t in turns)
    assert 'DEVELOPER TEXT' not in everything and 'environment_context' not in everything and 'ENCRYPTED' not in everything
    # an older file has no such events: the messages as sent to the model are read, with the same test of whose words
    old = [row for row in codex_rows(world.project, session='02cc') if row['type'] != 'event_msg']
    older = write(world.codex / '2026' / '11' / '19' / 'rollout-old-02cc.jsonl', old)
    second = bring.import_conversation(world.store, 'codex', older, sessions_dir=world.sessions)
    assert second['session_id'] != result['session_id']
    turns = world.store.session_turns(second['session_id'], limit=200)
    assert [(t['role'], t['content'], t['tool_name']) for t in turns] == EXPECTED_CODEX


def test_found_lists_what_both_tools_hold_newest_first_and_says_what_is_already_in_dream(world):
    one = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                claude_rows(world.project))
    two = write(world.codex / '2026' / '11' / '20' / 'rollout-a-01aa-bbbb.jsonl', codex_rows(world.project))
    gone = write(world.codex / '2026' / '11' / '20' / 'rollout-b-03dd.jsonl',
                 codex_rows(world.tmp / 'deleted-folder', session='03dd'))
    helper = codex_rows(world.project, session='04ee')
    helper[0]['payload']['source'] = {'subagent': {'other': 'guardian'}}
    # gate 9: a helper's file also carries its PARENT's description further down; the first one is its own
    helper.insert(3, {'timestamp': at(1), 'type': 'session_meta',
                      'payload': {'id': 'parent', 'timestamp': at(0), 'cwd': str(world.project),
                                  'originator': 'codex-tui', 'source': 'cli'}})
    helper_file = write(world.codex / '2026' / '11' / '20' / 'rollout-c-04ee.jsonl', helper)
    # gate 9: sessions a program started are not the owner's conversations either
    by_agent = codex_rows(world.project, session='05ff')
    by_agent[0]['payload'].update(originator='Claude Code', source='vscode')
    agent_file = write(world.codex / '2026' / '11' / '20' / 'rollout-d-05ff.jsonl', by_agent)
    executed = codex_rows(world.project, session='06aa')
    executed[0]['payload'].update(originator='codex_exec', source='exec')
    exec_file = write(world.codex / '2026' / '11' / '20' / 'rollout-e-06aa.jsonl', executed)
    for not_held in (helper_file, agent_file, exec_file):
        with pytest.raises(ValueError, match='not a conversation you held'):
            bring.import_conversation(world.store, 'codex', not_held, sessions_dir=world.sessions)
    program = [dict(row, entrypoint='sdk-py') if 'entrypoint' in row else row
               for row in claude_rows(world.project, session='99999999-0000-0000-0000-000000000000')]
    program_file = write(world.claude / '-repos-My-Project' / '99999999-0000-0000-0000-000000000000.jsonl', program)
    with pytest.raises(ValueError, match='a session a program started, not a conversation you held'):
        bring.import_conversation(world.store, 'claude', program_file, sessions_dir=world.sessions)
    write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555' / 'subagents' / 'agent-1.jsonl',
          claude_rows(world.project))                                   # a sub-agent's own file: not a conversation
    write(world.claude / '-repos-My-Project' / 'empty.jsonl', [{'type': 'mode', 'mode': 'x'}])
    for number, file in enumerate((gone, two, one)):
        os.utime(file, (1_800_000_000 + number, 1_800_000_000 + number))
    listed = bring.found(world.store)
    assert [(row['source'], Path(row['path']).name) for row in listed] == [
        ('claude', one.name), ('codex', two.name), ('codex', gone.name)]
    first = listed[0]
    assert first['title'] == 'Parser fix' and first['label'] == 'Claude Code' and first['folder'] == 'My-Project'
    assert first['workspace'] == str(world.project) and first['folder_exists'] and not first['imported']
    assert listed[1]['title'] == 'Why is the build slow?' and listed[1]['folder_exists']
    assert not listed[2]['folder_exists'] and listed[2]['folder'] == 'deleted-folder'
    brought = bring.import_conversation(world.store, 'claude', one, sessions_dir=world.sessions)
    again = bring.found(world.store)
    assert again[0]['imported'] and again[0]['session_id'] == brought['session_id'] and not again[1]['imported']
    assert bring.found(world.store, limit=1) == again[:1]


def test_what_is_not_a_conversation_file_of_that_tool_is_refused_and_nothing_is_saved(world, tmp_path):
    good = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                 claude_rows(world.project))
    outside = write(tmp_path / 'elsewhere' / 'x.jsonl', claude_rows(world.project))
    link = world.claude / '-repos-My-Project' / 'link.jsonl'
    link.symlink_to(outside)
    not_jsonl = write(world.claude / '-repos-My-Project' / 'notes.txt', claude_rows(world.project))
    for source, path in (('claude', outside), ('claude', link), ('claude', not_jsonl), ('codex', good),
                         ('claude', world.claude / 'missing.jsonl'), ('other', good), ('claude', world.claude)):
        with pytest.raises(ValueError):
            bring.import_conversation(world.store, source, path, sessions_dir=world.sessions)
    gone = write(world.claude / '-x' / 'aaaaaaaa-0000-0000-0000-000000000000.jsonl',
                 claude_rows(tmp_path / 'no-such-folder', session='aaaaaaaa-0000-0000-0000-000000000000'))
    with pytest.raises(ValueError, match='no longer there'):
        bring.import_conversation(world.store, 'claude', gone, sessions_dir=world.sessions)
    empty = write(world.claude / '-x' / 'bbbbbbbb-0000-0000-0000-000000000000.jsonl',
                  [{'type': 'mode', 'mode': 'x'}, 'not an object', {'type': 'user'}])
    with pytest.raises(ValueError, match='nothing in it'):
        bring.import_conversation(world.store, 'claude', empty, sessions_dir=world.sessions)
    assert world.store.recent_sessions(limit=10, scope=None) == [] and not world.sessions.exists()
    # the same conversation cannot be given to two projects
    first = bring.import_conversation(world.store, 'claude', good, sessions_dir=world.sessions)
    with pytest.raises(ValueError, match='another project'):
        world.store.import_session(first['session_id'], title='x', project='other-project', started_at='a',
                                   ended_at='b', summary=None, turns=[('user', 'hello', None, 'a')])
    assert world.store.get_session(first['session_id'])['project'] == project_key(world.project)


def test_broken_and_oversized_rows_are_skipped_and_long_tool_output_is_clipped_like_dreams_own(world, monkeypatch):
    rows = claude_rows(world.project)
    rows[5]['message']['content'][0]['content'] = [{'type': 'text', 'text': 'A' * 30_000 + 'THE END'}]
    path = world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl'
    path.parent.mkdir(parents=True)
    with path.open('w') as handle:
        handle.write('{broken json\n')
        handle.write('[1, 2, 3]\n')
        handle.write('"just a string"\n')
        handle.write(json.dumps({'parentUuid': None, 'type': 'user', 'timestamp': 'not a time', 'cwd': 7,
                                 'message': {'role': 'user', 'content': {'odd': 'shape'}}}) + '\n')
        handle.write(json.dumps({'parentUuid': None, 'type': 'assistant', 'message': 'not an object'}) + '\n')
        for row in rows:
            handle.write(json.dumps(row) + '\n')
    result = bring.import_conversation(world.store, 'claude', path, sessions_dir=world.sessions)
    turns = world.store.session_turns(result['session_id'], limit=200)
    assert [(t['role'], t['tool_name']) for t in turns] == [(role, tool) for role, _, tool in EXPECTED_CLAUDE]
    clipped = turns[3]['content']
    assert len(clipped) <= 4000 and clipped.startswith('[tool error] AAAA') and clipped.endswith('THE END')
    assert 'Dream transcript truncated' in clipped
    monkeypatch.setattr(bring, 'LINE_MAX', 200)                       # every row but the short ones is "too large"
    small = bring.parse_claude(path)
    assert all(len(content) < 200 for _, content, _, _ in small.turns)


def test_the_command_the_window_runs_answers_in_json(world, monkeypatch, capsys):
    from dream import config
    monkeypatch.setattr(config, 'DB_PATH', world.tmp / 'cli.db')
    monkeypatch.setattr(config, 'SESSIONS_DIR', world.tmp / 'cli-sessions')
    file = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                 claude_rows(world.project))
    assert bring.main(['list']) == 0
    listed = json.loads(capsys.readouterr().out)['conversations']
    assert len(listed) == 1 and listed[0]['title'] == 'Parser fix' and not listed[0]['imported']
    assert bring.main(['import', 'claude', str(file)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['added'] == len(EXPECTED_CLAUDE) and result['workspace'] == str(world.project.resolve())
    assert (world.tmp / 'cli-sessions' / f"{result['session_id']}.jsonl").is_file()
    assert bring.main(['list']) == 0
    assert json.loads(capsys.readouterr().out)['conversations'][0]['imported']
    assert bring.main(['import', 'claude', str(world.tmp / 'nope.jsonl')]) == 1
    assert 'error' in json.loads(capsys.readouterr().out)


def test_a_continuation_summary_is_the_saved_summary_in_either_tool_and_never_the_owners_words(world):
    """Gate 9: Codex writes it as an ordinary user message with no flag; 70 real ones came over as the owner's."""
    summary = 'This session is being continued from a previous conversation that ran out of context. ' + 'Detail. ' * 50
    rows = codex_rows(world.project)
    rows.insert(8, {'timestamp': at(6), 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': summary}})
    rows.insert(8, {'timestamp': at(6), 'type': 'response_item',
                    'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': summary}]}})
    rows = [row for row in rows if row['type'] != 'compacted']
    rows.insert(3, {'timestamp': at(1), 'type': 'event_msg',
                    'payload': {'type': 'user_message', 'message': '[12] assistant: Agent message from /root/tools'}})
    rows.insert(3, {'timestamp': at(1), 'type': 'event_msg',
                    'payload': {'type': 'user_message', 'message': 'The following is the Codex agent history added'}})
    rows.insert(3, {'timestamp': at(1), 'type': 'event_msg',
                    'payload': {'type': 'user_message', 'message': '[Dream runtime context: x]\nhello'}})
    file = write(world.codex / '2026' / '11' / '20' / 'rollout-s-01aa-bbbb.jsonl', rows)
    result = bring.import_conversation(world.store, 'codex', file, sessions_dir=world.sessions)
    turns = world.store.session_turns(result['session_id'], limit=200)
    assert [(t['role'], t['content'], t['tool_name']) for t in turns] == EXPECTED_CODEX
    assert world.store.get_session(result['session_id'])['summary'] == summary.strip()
    # the older shape (no who-spoke events) and Claude Code without its flag: the same
    old = write(world.codex / '2026' / '11' / '19' / 'rollout-old-07bb.jsonl',
                [dict(row, payload=dict(row['payload'], id='07bb')) if row['type'] == 'session_meta' else row
                 for row in rows if row['type'] != 'event_msg'])
    second = bring.import_conversation(world.store, 'codex', old, sessions_dir=world.sessions)
    assert world.store.get_session(second['session_id'])['summary'] == summary.strip()
    assert all(not t['content'].startswith('This session') for t in world.store.session_turns(second['session_id'], limit=200))
    claude = claude_rows(world.project)
    claude[14].pop('isCompactSummary')
    claude[14].pop('isVisibleInTranscriptOnly')
    claude[14]['turnOrigin'] = 'human'
    claude[14]['message']['content'] = summary
    third = bring.import_conversation(
        world.store, 'claude', write(world.claude / '-p' / '11111111-2222-3333-4444-555555555555.jsonl', claude),
        sessions_dir=world.sessions)
    assert world.store.get_session(third['session_id'])['summary'] == summary.strip()
    assert [(t['role'], t['content']) for t in world.store.session_turns(third['session_id'], limit=200)] == [
        (role, content) for role, content, _ in EXPECTED_CLAUDE]


def test_one_message_saved_twice_is_taken_once_but_the_same_words_typed_later_are_both_kept(world):
    """Gate 9: the rule had no time test and dropped a real message typed hours after an identical one."""
    session = '22222222-2222-3333-4444-555555555555'
    base = dict(sessionId=session, cwd=str(world.project), entrypoint='cli', isSidechain=False)

    def typed(text, stamp):
        return {**base, 'parentUuid': None, 'type': 'user', 'timestamp': stamp, 'turnOrigin': 'human',
                'message': {'role': 'user', 'content': text}}

    def queued(text, stamp):
        return {**base, 'parentUuid': 'p', 'type': 'attachment', 'timestamp': stamp,
                'attachment': {'type': 'queued_command', 'prompt': text, 'origin': {'kind': 'human'}, 'timestamp': stamp}}
    rows = [typed('start', '2026-11-20T10:00:00.000Z'),
            queued('go on', '2026-11-20T10:05:00.000Z'), typed('go on', '2026-11-20T10:05:03.000Z'),     # one message
            typed('go on', '2026-11-20T18:20:00.000Z'),                                                # typed again
            typed('again', '2026-11-20T18:30:00.000Z'), queued('again', '2026-11-20T18:30:02.000Z'),    # one message
            queued('go on', '2026-11-20T19:00:00.000Z'), queued('go on', '2026-11-20T19:00:01.000Z')]   # sent twice
    file = write(world.claude / '-p' / f'{session}.jsonl', rows)
    result = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    turns = world.store.session_turns(result['session_id'], limit=200)
    assert [(t['content'], t['ts'][11:19]) for t in turns] == [
        ('start', '10:00:00'), ('go on', '10:05:00'), ('go on', '18:20:00'), ('again', '18:30:00'),
        ('go on', '19:00:00'), ('go on', '19:00:01')]


def test_no_single_odd_file_ends_the_listing_and_text_that_cannot_be_saved_as_it_is_is_repaired(world):
    """Gate 9: an overflowing time, a 5,000-character folder, a deeply nested row, half of a character pair."""
    good = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                 claude_rows(world.project))
    base = dict(cwd=str(world.project), entrypoint='cli', isSidechain=False, type='user', turnOrigin='human',
                message={'role': 'user', 'content': 'hello'})
    nested = '[' * 20000 + ']' * 20000
    odd = {
        'aaaaaaa1': [{**base, 'sessionId': 'a1', 'timestamp': 1e30}],
        'aaaaaaa2': [{**base, 'sessionId': 'a2', 'timestamp': 10 ** 400}],
        'aaaaaaa3': [{**base, 'sessionId': 'a3', 'timestamp': '0001-01-01T00:00:00+05:00'}],
        'aaaaaaa4': [{**base, 'sessionId': 'a4', 'timestamp': '9999-12-31T23:59:59-11:00'}],
        'aaaaaaa5': [{**base, 'sessionId': 'a5', 'timestamp': at(1), 'cwd': '/' + 'x' * 5000}],
        'aaaaaaa6': [{**base, 'sessionId': 'a6', 'timestamp': at(1), 'cwd': 'relative/path'}],
        'aaaaaaa7': [{**base, 'sessionId': 'a7', 'timestamp': True}],
    }
    for name, rows in odd.items():
        write(world.claude / '-odd' / f'{name}.jsonl', rows)
    with (world.claude / '-odd' / 'aaaaaaa8.jsonl').open('w') as handle:
        handle.write(json.dumps({**base, 'sessionId': 'a8', 'timestamp': at(2)}) + '\n')
        handle.write('{"type":"custom-title","customTitle":' + nested + '}\n')
        handle.write('{"parentUuid":null,"type":"user","timestamp":NaN,"message":{"content":"x"}}\n')
        handle.write('{"parentUuid":null,"type":"user","timestamp":Infinity,"message":{"content":' + nested + '}}\n')
    listed = bring.found(world.store)
    assert any(row['path'] == str(good) and row['title'] == 'Parser fix' for row in listed)
    assert all(isinstance(row['folder_exists'], bool) and row['session_id'] for row in listed)
    by_name = {Path(row['path']).stem: row for row in listed}
    assert not by_name['aaaaaaa5']['folder_exists'] and not by_name['aaaaaaa6']['folder_exists']
    for name in odd:                                      # each is brought in, or refused in a plain sentence
        try:
            bring.import_conversation(world.store, 'claude', world.claude / '-odd' / f'{name}.jsonl',
                                      sessions_dir=world.sessions)
        except ValueError as refused:
            assert 'no longer there' in str(refused), (name, refused)
    # half of a character pair (it cannot be saved as it is) is replaced, in a message, a tool row and the title
    session = '33333333-2222-3333-4444-555555555555'
    lone = '\ud83d'
    rows = [{**base, 'sessionId': session, 'timestamp': at(1), 'message': {'role': 'user', 'content': 'smile ' + lone}},
            {**base, 'sessionId': session, 'type': 'assistant', 'timestamp': at(2), 'turnOrigin': None,
             'message': {'role': 'assistant', 'content': [
                 {'type': 'text', 'text': 'ok ' + lone},
                 {'type': 'tool_use', 'id': 't', 'name': 'Bash' + lone, 'input': {'command': 'echo ' + lone}}]}},
            {'type': 'custom-title', 'customTitle': 'Name ' + lone, 'sessionId': session}]
    file = world.claude / '-p' / f'{session}.jsonl'
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(''.join(json.dumps(row) + '\n' for row in rows))        # json keeps the lone half as an escape
    result = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    turns = world.store.session_turns(result['session_id'], limit=200)
    assert [t['role'] for t in turns] == ['user', 'assistant', 'tool_use'] and turns[0]['content'] == 'smile ?'
    assert turns[1]['content'] == 'ok ?' and turns[2]['tool_name'] == 'Bash?' and result['title'] == 'Name ?'
    assert (world.sessions / f"{result['session_id']}.jsonl").read_text().count('\n') == 3
    assert [row['title'] for row in bring.found(world.store) if Path(row['path']) == file] == ['Name ?']


def test_the_sessions_file_is_brought_up_to_date_on_every_import_and_its_failure_does_not_lose_the_conversation(world):
    """Gate 9: the database was saved first, and a file that could not be written then never was."""
    file = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                 claude_rows(world.project))
    blocked = world.tmp / 'not-a-folder'
    blocked.write_text('a file where the folder should be')
    first = bring.import_conversation(world.store, 'claude', file, sessions_dir=blocked)
    assert first['added'] == len(EXPECTED_CLAUDE) and first['file_written'] is False       # saved, and said
    assert world.store.get_session(first['session_id'])['turn_count'] == len(EXPECTED_CLAUDE)
    again = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert again['added'] == 0 and again['file_written'] is True
    lines = [json.loads(line) for line in (world.sessions / f"{first['session_id']}.jsonl").read_text().splitlines()]
    assert [(r['role'], r['content'], r['tool']) for r in lines] == EXPECTED_CLAUDE
    third = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert third['added'] == 0 and len((world.sessions / f"{first['session_id']}.jsonl").read_text().splitlines()) == len(EXPECTED_CLAUDE)
    assert bring.import_conversation(world.store, 'claude', file)['file_written'] is None      # no folder was asked for


def test_the_listing_and_the_import_give_one_conversation_one_identity_even_when_times_come_late(world):
    """Gate 9: a file whose first forty rows carry no time was listed under one id and brought in under another."""
    session = '44444444-2222-3333-4444-555555555555'
    base = dict(sessionId=session, cwd=str(world.project), entrypoint='cli', isSidechain=False)
    rows = [{**base, 'parentUuid': None, 'type': 'user', 'turnOrigin': 'human',
             'message': {'role': 'user', 'content': f'message {number}'}} for number in range(60)]
    rows.append({**base, 'parentUuid': None, 'type': 'user', 'turnOrigin': 'human', 'timestamp': at(5),
                 'message': {'role': 'user', 'content': 'the first one with a time'}})
    file = write(world.claude / '-p' / f'{session}.jsonl', rows)
    listed = [row for row in bring.found(world.store) if Path(row['path']) == file]
    result = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert len(listed) == 1 and listed[0]['session_id'] == result['session_id']
    assert [row['imported'] for row in bring.found(world.store) if Path(row['path']) == file] == [True]


def test_two_imports_of_one_conversation_at_the_same_moment_write_each_row_once_in_the_file_too(world, tmp_path):
    """Gate 9, round 2: the file was brought up to date by a count taken with no lock, and each process appended."""
    import subprocess
    import sys
    session = '55555555-2222-3333-4444-555555555555'
    base = dict(sessionId=session, cwd=str(world.project), entrypoint='cli', isSidechain=False)
    rows = [{**base, 'parentUuid': None, 'type': 'user', 'turnOrigin': 'human',
             'timestamp': f'2026-11-20T10:{number // 60 % 60:02d}:{number % 60:02d}.000Z',
             'message': {'role': 'user', 'content': f'message {number} ' + 'x' * 400}} for number in range(3000)]
    file = write(world.claude / '-p' / f'{session}.jsonl', rows)
    script = ('import sys\nfrom pathlib import Path\nfrom dream.core import conversation_import as bring\n'
              'from dream.memory.store import MemoryStore\n'
              'store = MemoryStore(sys.argv[1], timeout=60)\n'
              'print(bring.import_conversation(store, "claude", sys.argv[2], sessions_dir=Path(sys.argv[3]))["added"])\n')
    env = dict(os.environ, PYTHONPATH=str(Path(bring.__file__).resolve().parents[2]))
    world.store.close()
    running = [subprocess.Popen([sys.executable, '-c', script, str(world.tmp / 'dream.db'), str(file), str(world.sessions)],
                                env=env, stdout=subprocess.PIPE, text=True) for _ in range(4)]
    added = [int(process.communicate(timeout=120)[0].strip().splitlines()[-1]) for process in running]
    assert sorted(added) == [0, 0, 0, 3000] and all(process.returncode == 0 for process in running)
    saved = list(world.sessions.glob('*.jsonl'))
    assert len(saved) == 1
    lines = saved[0].read_text().splitlines()
    assert len(lines) == 3000 and [json.loads(line)['content'][:13].strip() for line in lines[:3]] == [
        'message 0 xxx', 'message 1 xxx', 'message 2 xxx']
    assert json.loads(lines[-1])['content'].startswith('message 2999 ')
    world.store = MemoryStore(world.tmp / 'dream.db')                  # the fixture closes this one


def test_a_last_line_cut_short_in_the_file_is_removed_and_the_rows_follow_whole(world):
    file = write(world.claude / '-repos-My-Project' / '11111111-2222-3333-4444-555555555555.jsonl',
                 claude_rows(world.project))
    first = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    target = world.sessions / f"{first['session_id']}.jsonl"
    whole = target.read_text().splitlines(keepends=True)
    target.write_text(''.join(whole[:4]) + whole[4][:17])              # the fifth row was cut short
    again = bring.import_conversation(world.store, 'claude', file, sessions_dir=world.sessions)
    assert again['added'] == 0 and again['file_written'] is True
    lines = [json.loads(line) for line in target.read_text().splitlines()]
    assert [(r['role'], r['content'], r['tool']) for r in lines] == EXPECTED_CLAUDE
    assert target.read_text() == ''.join(whole)


def test_the_listing_never_settles_an_identity_before_a_time_is_known_in_a_codex_file_either(world):
    """Gate 9, round 2: a hundred rows without a time, then timed ones, were listed under another identity."""
    rows = codex_rows(world.project, session='08cc')
    rows[0].pop('timestamp')
    rows[0]['payload'].pop('timestamp')
    untimed = [{'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': f'untimed reply {number}'}}
               for number in range(100)]
    file = write(world.codex / '2026' / '11' / '20' / 'rollout-u-08cc.jsonl', rows[:1] + untimed + rows[1:])
    listed = [row for row in bring.found(world.store) if Path(row['path']) == file]
    result = bring.import_conversation(world.store, 'codex', file, sessions_dir=world.sessions)
    assert len(listed) == 1 and listed[0]['session_id'] == result['session_id']
    assert [row['imported'] for row in bring.found(world.store) if Path(row['path']) == file] == [True]
