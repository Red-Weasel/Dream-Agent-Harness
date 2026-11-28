"""The owner hint survives the actual handoff compaction path."""
import pytest
from dream.tools.context import bind_context
from test_fresh_start import session,build_session,owner_turn  # noqa: F401


async def test_steering_is_in_single_generated_handoff_with_original_requirements(session):
    _,backend=build_session(session)
    await owner_turn(session,backend,'Build the existing small page')
    with bind_context(session.context):
        events=backend.fresh_start(steering='Keep the failing check visible; do not expand scope.')
    assert len(backend.messages)==2
    note=backend.messages[1]['content']
    assert 'Build the existing small page' in note
    assert note.endswith('Owner steering for continuation:\nKeep the failing check visible; do not expand scope.')
    assert events and backend.messages[1]['name']=='dream_fresh_start'


@pytest.mark.parametrize('hint',[1,None,'x'*4001,'bad\0hint'])
def test_invalid_hint_keeps_history_unchanged(session,hint):
    _,backend=build_session(session)
    before=list(backend.messages)
    with bind_context(session.context),pytest.raises(ValueError,match='steering'):
        backend.fresh_start(steering=hint)
    assert backend.messages==before
