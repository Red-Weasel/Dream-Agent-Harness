"""Model-free defaults and recovery for cloud context admission."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dream.core import profiles
from dream.core.providers import PROVIDERS
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.context_budget import admit, ContextOverflow
from dream.core.engine import Engine
from dream.tui.app import App


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path/'runtime-settings.json')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path/'codex'))
    for name in ('DREAM_PROFILE', 'DREAM_CONTEXT_WINDOW'):
        monkeypatch.delenv(name, raising=False)
    profiles.save_settings('balanced')
    home=tmp_path/'codex'
    home.mkdir()
    (home/'models_cache.json').write_text(json.dumps({'models':[
        {'slug':'gpt-6.1-sol','visibility':'list','context_window':500000},
        {'slug':'gpt-6-sol','visibility':'list','context_window':272000}]}))


def test_balanced_profile_does_not_reduce_known_cloud_models_to_32k():
    p=profiles.resolve_profile(PROVIDERS['codex'],model='gpt-6.1-sol')
    assert p.name=='balanced' and p.output_tokens==8192
    assert p.window()==500000
    assert profiles.resolve_profile(PROVIDERS['codex'],model='gpt-6-sol').window()==272000
    assert profiles.resolve_profile(PROVIDERS['anthropic'],model='claude-opus-5-5').window()==1000000
    assert profiles.resolve_profile(PROVIDERS['grok'],model='grok-4.7').window()==500000


@pytest.mark.parametrize('provider', ['antigravity', 'gemini'])
@pytest.mark.parametrize('model', ['gemini-4-neon-low', 'gemini-4-neon-medium', 'gemini-4-neon-high',
                                   'gemini-4-neon-xhigh', 'gemini-4-hydrogen', 'gemini-4-hydrogen-medium',
                                   'gemini-4-hydrogen-tiered-high', 'gemini-4-hydrogen-tiered-xhigh',
                                   'gemini-4-argon-low', 'gemini-3.8-flash-high'])
def test_gemini_4_models_start_at_the_size_the_provider_lists_not_a_small_fallback(provider, model):
    # DREAM-662: an unlisted Gemini 4 model fell back to the profile's 32,768 and the conversation stopped early
    assert profiles.resolve_profile(PROVIDERS[provider], model=model).window() == 1048576
    from dream.core.model_context import model_context
    assert model_context(PROVIDERS[provider], model)['value'] == 1048576
    assert model_context(PROVIDERS[provider], 'gemini-4-neon-ultra') is None       # never inferred from a name
    assert model_context(PROVIDERS[provider], 'gemini-5-neon') is None


def test_local_unknown_and_explicit_caps_keep_their_boundaries():
    assert profiles.resolve_profile(PROVIDERS['machx'],model='gpt-6.1-sol').window()==32768
    assert profiles.resolve_profile(PROVIDERS['codex'],model='unknown').window()==32768
    local=replace(PROVIDERS['openai'],base_url='http://127.0.0.1:1234/v1')
    assert profiles.resolve_profile(local,model='gpt-6.1-sol').window()==32768
    profiles.save_settings('balanced',{'context_limit':16384})
    p=profiles.resolve_profile(PROVIDERS['codex'],model='gpt-6.1-sol')
    assert p.window()==16384 and p.window(8192)==8192


def test_provider_scoped_metadata_never_applies_openai_api_window_to_codex():
    from dream.core.model_context import model_context
    assert model_context(PROVIDERS['codex'],'gpt-6.1-sol')['value']==500000
    assert model_context(PROVIDERS['openai'],'gpt-6.1-sol')['value']==1050000
    assert 'catalog' in model_context(PROVIDERS['codex'],'gpt-6.1-sol')['source'].lower()


@pytest.mark.parametrize('bad', [True,-1,0,2047,10**30,'1000000'])
def test_malformed_catalog_window_cannot_enlarge_context(tmp_path,bad):
    home=tmp_path/'codex'
    (home/'models_cache.json').write_text(json.dumps({'models':[{'slug':'gpt-6.1-sol','visibility':'list','context_window':bad}]}))
    assert profiles.resolve_profile(PROVIDERS['codex'],model='gpt-6.1-sol').window()==32768


def http_engine(tmp_path):
    e=Engine(provider='codex',model='gpt-6.1-sol',workspace=tmp_path)
    # Simulate the previously opened 32K session without any startup/provider calls.
    e.profile=profiles.PROFILES['balanced']
    e.backend=OpenAICompatBackend(provider=e.provider,model=e.model,system_prompt='Owner instructions',
        tools=[],permission_cb=None,profile=e.profile)
    e.backend.messages.append({'role':'user','content':'Finished work and current request. '*3600})
    return e


def test_apply_automatic_recovers_existing_32k_admission_without_dropping_history(tmp_path):
    e=http_engine(tmp_path)
    messages=e.backend.messages
    original=json.dumps(messages)
    with pytest.raises(ContextOverflow):
        admit(messages,[],32768,8192)
    status=e.set_context_limit(None)
    assert status['window']==500000 and status['configured_limit'] is None
    assert e.backend.messages is messages and json.dumps(messages)==original
    assert admit(messages,[],e.backend._window(),8192).remaining>0
    assert e.context_settings_status()['capacity']==500000


def test_reported_smaller_window_wins_and_explicit_cap_is_live(tmp_path):
    e=http_engine(tmp_path)
    e.backend.n_ctx=64000
    assert e.set_context_limit(None)['window']==64000
    assert e.set_context_limit(48000)['window']==48000
    assert e.profile is e.backend.profile


async def test_context_control_rejects_busy_and_stale_sessions_without_mutation(tmp_path,monkeypatch):
    app=App(provider='codex',model='gpt-6.1-sol',workspace=tmp_path)
    app.engine=http_engine(tmp_path)
    old=app.engine.profile
    monkeypatch.setattr(app,'_council_busy',lambda:True)
    with pytest.raises(ValueError,match='finish|idle'):
        await app._runtime_control({'action':'context_window','session_id':app.engine.session_id,'context_limit':None})
    assert app.engine.profile is old
    monkeypatch.setattr(app,'_council_busy',lambda:False)
    monkeypatch.setattr(app,'_project_active_work',lambda:False)
    with pytest.raises(ValueError,match='session'):
        await app._runtime_control({'action':'context_window','session_id':'other','context_limit':None})
    assert app.engine.profile is old
    result=await app._runtime_control({'action':'context_window','session_id':app.engine.session_id,'context_limit':None})
    assert result['window']==500000


def test_saved_and_live_custom_context_cannot_exceed_known_model_default(tmp_path):
    profiles.save_settings('balanced',{'context_limit':2000000})
    p=profiles.resolve_profile(PROVIDERS['codex'],model='gpt-6.1-sol')
    assert p.window()==500000
    e=http_engine(tmp_path)
    assert e.set_context_limit(2000000)['window']==500000
    # An explicit server report is stronger than a cached client default.
    e.backend.n_ctx=1000000
    assert e.set_context_limit(2000000)['window']==1000000
    assert e.set_context_limit(48000)['window']==48000


def test_workers_and_native_backends_cannot_receive_live_context_mutation(tmp_path):
    e=http_engine(tmp_path)
    old=e.profile
    e.backend._workers={'active':SimpleNamespace(state='running')}
    assert not e.context_settings_status()['can_apply']
    with pytest.raises(ValueError,match='workers'):
        e.set_context_limit(None)
    assert e.profile is old
    e.backend=SimpleNamespace()
    with pytest.raises(ValueError,match='CLI/SDK'):
        e.set_context_limit(None)
    assert e.profile is old


async def test_recovered_history_reaches_mock_provider_on_next_turn(tmp_path):
    import httpx
    e=http_engine(tmp_path)
    e.set_context_limit(None)
    requests=[]
    def handle(request):
        requests.append(json.loads(request.content))
        chunk={'choices':[{'index':0,'delta':{'content':'Continued successfully.'},'finish_reason':'stop'}]}
        return httpx.Response(200,text='data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n')
    async with httpx.AsyncClient(base_url='https://fixture.invalid/v1',transport=httpx.MockTransport(handle)) as client:
        e.backend._client=client
        events=[event async for event in e.backend.ask('Continue the current work.')]
    assert len(requests)==1
    assert any('Finished work and current request.' in str(message.get('content')) for message in requests[0]['messages'])
    assert not any(event.kind=='error' for event in events)
    assert next(event.data for event in events if event.kind=='result')['is_error'] is False


def test_context_default_explains_model_and_environment_overrides(monkeypatch):
    from dream.gui import settings_panel
    profiles.update_settings(lambda saved:{**saved,'models':{'codex:gpt-6.1-sol':{'context_limit':64000}}})
    view=settings_panel.view(provider='codex',model='gpt-6.1-sol')
    assert '64,000 tokens' in view['context_default']['notice'] and 'models[' in view['context_default']['notice']
    monkeypatch.setenv('DREAM_CONTEXT_WINDOW','48000')
    view=settings_panel.view(provider='codex',model='gpt-6.1-sol')
    assert '48,000 tokens' in view['context_default']['notice'] and 'DREAM_CONTEXT_WINDOW' in view['context_default']['notice']
