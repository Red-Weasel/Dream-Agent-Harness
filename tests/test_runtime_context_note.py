"""Runtime context facts reach the model from the same source as Settings."""
from types import SimpleNamespace


from dream.core import profiles
from test_model_context_defaults import http_engine, isolated  # noqa: F401
from test_task_guidance_integration import engine as _guidance_engine

engine = _guidance_engine


def test_context_note_tracks_apply_and_reported_lower_bound(tmp_path):
    instance = http_engine(tmp_path)
    instance.set_context_limit(None)
    assert '500,000 tokens' in instance._runtime_context_note()
    assert 'Installed Codex model catalog' in instance._runtime_context_note()
    instance.set_context_limit(48000)
    assert '48,000 tokens' in instance._runtime_context_note()
    instance.backend.n_ctx = 32000
    assert '32,000 tokens' in instance._runtime_context_note()
    assert 'Backend context metadata' in instance._runtime_context_note()


def test_native_context_is_not_inferred_from_frontier_profile(tmp_path):
    instance = http_engine(tmp_path)
    instance.profile = profiles.PROFILES['frontier']
    instance.backend = SimpleNamespace()
    note = instance._runtime_context_note()
    assert 'not reported' in note and 'Do not claim a numeric limit' in note
    assert '131,072' not in note and '500,000' not in note


async def test_provider_prompt_has_current_fact_but_owner_log_does_not(engine):
    request = 'What is the current context limit?'
    events = [event async for event in engine.ask(request)]
    assert events and engine.backend.prompts == [request + '\n\n' + engine._runtime_context_note()]
    users = [turn for turn in engine.store.session_turns(engine.session_id) if turn['role'] == 'user']
    assert users[0]['content'] == request
    assert '[Dream runtime context' not in users[0]['content']
