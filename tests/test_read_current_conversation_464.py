"""DREAM-464: read_session with NO id reads the CURRENT conversation like a document.

Owner, 2026-11-15: [feedback] A model brought into a conversation can now open it on demand with read_session() (no id), instead
of being prompt-injected. Real ids stay opaque and unchanged.
"""
from dream.tools.memory_tools import read_session
from test_session_turn_pages import session  # noqa: F401  (fixture binds current session_id='reader')


async def test_no_id_reads_the_current_conversation(session):
    session.add_turn('reader', 'user', 'First request')
    session.add_turn('reader', 'assistant', 'EARLIER_WORK_MARKER finished the draft')
    session.add_turn('reader', 'user', 'Second request')   # the recovery ceiling (latest user turn)
    out = await read_session.handler({'window': 20})       # no id -> the conversation the model is in
    assert not out.get('is_error'), out
    assert 'EARLIER_WORK_MARKER' in out['content'][0]['text']


async def test_current_sentinel_also_reads_the_current_conversation(session):
    session.add_turn('reader', 'user', 'Ask one')
    session.add_turn('reader', 'assistant', 'SENTINEL_MARKER here')
    session.add_turn('reader', 'user', 'Ask two')
    for ident in ('current', 'this'):
        out = await read_session.handler({'id': ident, 'window': 20})
        assert not out.get('is_error') and 'SENTINEL_MARKER' in out['content'][0]['text']


async def test_a_real_but_unknown_id_is_still_opaque_and_errors(session):
    out = await read_session.handler({'id': 'no-such-session-id'})
    assert out.get('is_error') and 'no session' in str(out).lower()
