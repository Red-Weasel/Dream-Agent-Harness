"""Only new matching ordinary frontier engines load approved guidance."""
from dataclasses import asdict

from dream.core.engine import Engine
from dream.improvement_store import AdoptionStore, default_root
from test_improvement_store import BUNDLE


def selection(engine):
    return {'provider': engine.provider.key, 'model': engine.model,
            'profile': engine.profile.name, 'reasoning_effort': engine.effort}


def approve(store, engine, revision=0, request='approved'):
    return store.adopt(engine.workspace, selection(engine), bundle=BUNDLE,
        runtime_profile=asdict(engine.profile), expected_revision=revision,
        request_id=request, run_id='experiment', candidate_id='candidate1', evidence_sha256='a' * 64)


def test_real_engine_snapshot_does_not_hot_apply_adoption_or_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    store = AdoptionStore()
    existing = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    assert existing._improvement_guidance() == ''
    approve(store, existing)
    assert existing._improvement_guidance() == ''
    fresh = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    guidance = fresh._improvement_guidance()
    assert BUNDLE['prompt'] in guidance and 'permissions' in guidance
    store.rollback(tmp_path, selection(fresh), expected_revision=1, request_id='rollback')
    assert fresh._improvement_guidance() == guidance
    another = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    assert another._improvement_guidance() == ''


def test_ordinary_prompt_contains_guidance_without_changing_tools_or_mode(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    engine = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    approve(AdoptionStore(), engine)
    engine._open_memory()
    engine._session_style = 'normal'
    from types import SimpleNamespace
    engine._mcp = SimpleNamespace(servers=[])
    engine._local_subs = []
    monkeypatch.setattr(engine, '_subagent_lanes', lambda: 1)
    from dream.core import system_prompt
    monkeypatch.setattr(system_prompt, 'build_system_prompt', lambda *a, **kw: '\n'.join(kw['stable_sections']))
    try:
        before = (engine._mode_getter, engine._can_use_tool, engine.profile)
        assert BUNDLE['prompt'] in engine._system_prompt()
        assert before == (engine._mode_getter, engine._can_use_tool, engine.profile)
    finally:
        engine.store.close()


def test_nonordinary_bot_and_local_engines_never_read_approved_guidance(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    from dream import improvement_store
    def forbidden(*args, **kwargs):
        raise AssertionError('Unrelated engine read guidance')
    monkeypatch.setattr(improvement_store, 'load_guidance', forbidden)
    engine = Engine(provider='codex', model='fixture', workspace=tmp_path)
    engine.bot = object()
    assert engine._improvement_guidance() == ''
    class OtherEngine(Engine):
        pass
    other = OtherEngine(provider='codex', model='fixture', workspace=tmp_path)
    assert other._improvement_guidance() == ''
    engine.bot = None
    from dataclasses import replace
    engine.provider = replace(engine.provider, key='local')
    assert engine._improvement_guidance() == ''
    assert not default_root().exists()


def test_corrupt_guidance_fails_closed_with_bounded_warning(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    engine = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    approve(AdoptionStore(), engine)
    (default_root() / 'adoptions.sqlite3').write_bytes(b'not sqlite')
    warnings = []
    monkeypatch.setattr(engine, '_log_stderr', warnings.append)
    assert engine._improvement_guidance() == ''
    assert len(warnings) == 1 and 'not sqlite' not in warnings[0]
    assert engine._improvement_guidance() == '' and len(warnings) == 1


def test_existing_engine_setting_switch_does_not_pick_up_later_adoption(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    engine = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    assert engine._improvement_guidance() == ''
    engine.effort = 'high'
    approve(AdoptionStore(), engine)
    assert engine._improvement_guidance() == ''
    fresh = Engine(provider='codex', model='fixture', profile='frontier', workspace=tmp_path)
    fresh.effort = 'high'
    assert BUNDLE['prompt'] in fresh._improvement_guidance()
