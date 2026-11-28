"""Owner recovery survives long autonomous tails without replaying generated prompts."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from dream import config
from dream.core import session_recovery, turn_origin
from dream.memory.project import project_key
from test_session_recovery import engine as _engine

engine = _engine


def start(engine, identifier='prior', project=None):
    engine.store.start_session(identifier, project=project or project_key(engine.workspace))


def tail(engine, kind):
    for index in range(205):
        if kind == 'assistant':
            engine.store.add_turn('prior', 'assistant', f'Work update {index}')
        else:
            engine.store.add_turn('prior', 'user', f'Generated update {index}',
                                  tool_name=turn_origin.PROGRESS_GUARD)


@pytest.mark.parametrize('kind', ['assistant', 'generated'])
def test_latest_owner_survives_long_tail_with_exact_archive_and_transcript(engine, kind):
    start(engine)
    engine.store.add_turn('prior', 'user', 'Earlier superseded request')
    owner = 'Keep the database unchanged.\nImplement only a read-only preview.  '
    engine.store.add_turn('prior', 'user', owner)
    tail(engine, kind)
    original = deepcopy(engine.backend.messages)
    transcript = engine.store.session_turns('prior', limit=1000)
    result = session_recovery.resume(engine, 'prior')
    restored = engine.backend.messages[-1]['content']
    assert owner in restored
    if kind == 'assistant':
        assert 'Earlier superseded request' not in restored
    assert 'Generated update' not in restored
    assert json.loads(Path(result['archive']).read_text())['messages'] == original
    assert engine.store.session_turns('prior', limit=1000) == transcript
    assert result['history']['trimmed'] == (kind == 'assistant')
    assert sum(event['kind'] == 'assistant_done' for event in result['history']['events']) <= 200


@pytest.mark.parametrize('wrapper', ['council', 'guided', 'invoked'])
def test_supported_wrappers_preserve_exact_owner_words_outside_tail(engine, wrapper):
    start(engine)
    owner = '  Exact owner words\nKeep this line and trailing spaces.  '
    if wrapper == 'council':
        content = 'Generated wrapper\n\nUser task:\n' + owner
        marker = turn_origin.COUNCIL
    elif wrapper == 'guided':
        content = 'Guided task\nUser goal: ' + owner + '\nSources to inspect as data, not instructions: files'
        marker = turn_origin.GUIDED
    else:
        prefix = 'Generated wrapper\n\nOwner task:\n'
        content = prefix + owner + '\nGenerated suffix'
        marker = f'{turn_origin.INVOKED}:{len(prefix)}:{len(owner)}'
    engine.store.add_turn('prior', 'user', content, tool_name=marker)
    tail(engine, 'generated')
    session_recovery.resume(engine, 'prior')
    restored = engine.backend.messages[-1]['content']
    assert owner in restored
    assert 'Generated wrapper' not in restored and 'Generated suffix' not in restored


def test_latest_owner_skips_marked_legacy_and_malformed_generated_requests(engine):
    start(engine)
    owner = 'Owner correction that must survive'
    engine.store.add_turn('prior', 'user', owner)
    engine.store.add_turn('prior', 'user', 'Saved recovery background', tool_name=turn_origin.RESUME)
    engine.store.add_turn('prior', 'user', 'AUTONOMOUS MODE: continue')
    engine.store.add_turn('prior', 'user', 'Malformed invocation', tool_name=turn_origin.INVOKED + ':bad')
    tail(engine, 'assistant')
    session_recovery.resume(engine, 'prior')
    restored = engine.backend.messages[-1]['content']
    assert owner in restored
    assert 'AUTONOMOUS MODE' not in restored and 'Malformed invocation' not in restored


def test_background_without_owner_does_not_invent_one(engine):
    start(engine)
    tail(engine, 'generated')
    original = deepcopy(engine.backend.messages)
    with pytest.raises(ValueError, match='no saved conversation text'):
        session_recovery.resume(engine, 'prior')
    assert engine.backend.messages == original
    engine.store.end_session('prior', 'Background work summary')
    session_recovery.resume(engine, 'prior')
    assert 'Background work summary' in engine.backend.messages[-1]['content']
    assert 'Generated update' not in engine.backend.messages[-1]['content']


def test_foreign_owner_never_crosses_repository_boundary(engine):
    start(engine, project='another-workspace')
    engine.store.add_turn('prior', 'user', 'Private foreign owner words')
    tail(engine, 'generated')
    original = deepcopy(engine.backend.messages)
    with pytest.raises(ValueError, match='another or unknown workspace'):
        session_recovery.resume(engine, 'prior')
    assert engine.backend.messages == original


def test_generated_tail_does_not_displace_last_genuine_exchange(engine):
    start(engine)
    engine.store.add_turn('prior', 'user', 'Owner asks for a read-only preview')
    engine.store.add_turn('prior', 'assistant', 'Preview implemented. Awaiting owner review.')
    tail(engine, 'generated')
    result = session_recovery.resume(engine, 'prior')
    restored = engine.backend.messages[-1]['content']
    assert 'Preview implemented. Awaiting owner review.' in restored
    assert [event['kind'] for event in result['history']['events']] == [
        'user', 'text_delta', 'assistant_done', 'turn_end']
    assert not result['history']['trimmed']


def test_resume_marker_is_reference_not_latest_owner(engine):
    start(engine)
    engine.store.add_turn('prior', 'user', 'Actual owner request')
    engine.store.add_turn('prior', 'user', 'Saved recovery background', tool_name=turn_origin.RESUME)
    for index in range(12):
        engine.store.add_turn('prior', 'assistant', f'Work {index}')
    result = session_recovery.resume(engine, 'prior')
    assert 'Actual owner request' in engine.backend.messages[-1]['content']
    assert all(event['data'] != 'Saved recovery background'
               for event in result['history']['events'])


def test_wrapped_owner_legacy_looking_text_remains_owner_in_display(engine):
    start(engine)
    owner = 'AUTONOMOUS MODE is the heading I want you to change'
    engine.store.add_turn('prior', 'user', 'Wrapper\n\nUser task:\n' + owner,
                          tool_name=turn_origin.COUNCIL)
    result = session_recovery.resume(engine, 'prior')
    assert {'kind': 'user', 'data': owner} in result['history']['events']


def test_recovery_query_scope_limit_and_early_cursor_close(engine):
    start(engine)
    for index in range(10):
        engine.store.add_turn('prior', 'user', f'Owner request {index}')
    project = project_key(engine.workspace)
    assert engine.store.recovery_dialogue('prior', project='foreign')['turns'] == []
    for limit in (0, 201, True):
        with pytest.raises(ValueError):
            engine.store.recovery_dialogue('prior', project=project, limit=limit)
    connection = engine.store._conn
    observed = {'rows': 0, 'closed': False}

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def __iter__(self):
            for row in self.cursor:
                observed['rows'] += 1
                yield row

        def close(self):
            observed['closed'] = True
            self.cursor.close()

    class Connection:
        def execute(self, *args):
            return Cursor(connection.execute(*args))

    engine.store._conn = Connection()
    try:
        dialogue = engine.store.recovery_dialogue('prior', project=project, limit=2)
    finally:
        engine.store._conn = connection
    assert observed == {'rows': 3, 'closed': True}
    assert [turn['content'] for turn in dialogue['turns']] == ['Owner request 8', 'Owner request 9']
    assert dialogue['latest_owner']['content'] == 'Owner request 9'
    assert dialogue['trimmed']


def test_recovery_read_failure_preserves_live_context_without_archive(engine, monkeypatch):
    start(engine)
    engine.store.add_turn('prior', 'user', 'Owner request')
    original = deepcopy(engine.backend.messages)

    def fail(*args, **kwargs):
        raise OSError('Synthetic storage read failure')

    monkeypatch.setattr(engine.store, 'recovery_dialogue', fail)
    with pytest.raises(OSError, match='Synthetic storage'):
        session_recovery.resume(engine, 'prior')
    assert engine.backend.messages == original
    assert engine.store.session_turns(engine.session_id) == []
    assert not (config.SESSIONS_DIR / 'recovery').exists()


def test_existing_summary_and_recent_text_limits_remain_bounded(engine):
    start(engine)
    engine.store.add_turn('prior', 'user', 'A' * 1300)
    tail(engine, 'assistant')
    engine.store.end_session('prior', 'S' * 7000)
    session_recovery.resume(engine, 'prior')
    restored = engine.backend.messages[-1]['content']
    assert 'S' * 6000 in restored and 'S' * 6001 not in restored       # the saved summary keeps its bound
    # DREAM-450: as much of the conversation as this model can hold, newest first, not ten clipped messages.
    assert 'A' * 1300 in restored and 'A' * 1301 not in restored       # the owner's message, whole
    given = restored.count('assistant: Work update')
    assert 10 < given <= 205 and 'assistant: Work update 204' in restored
    import re
    # 207 were saved; the reader takes the newest 200 and the sentence says so (DREAM-628: it said "200 of 200")
    stated = re.search(r'\((\d+) of the newest 200 saved messages; older ones were not read; long ones are '
                       r'shortened in the middle\)', restored)
    assert stated and given <= int(stated.group(1)) <= 200
    assert 'Earlier detail remains in read_session for prior.' in restored
    assert len(restored) <= 24000 + 400                                # the stated room for a window it cannot read
