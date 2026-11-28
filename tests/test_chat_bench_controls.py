"""App integration: no real engine/provider/model operations."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.skills.activation import SkillSelection
from dream.skills.loader import FileSkill
from dream.tui.app import App
from dream.tools.context import ctx


def instance(monkeypatch, tmp_path):
    from dream.tools import installed_skill_tools
    skills = [FileSkill(name, name, tmp_path / name / 'SKILL.md', tmp_path / name, 'fixture') for name in ('one', 'two')]
    monkeypatch.setattr(installed_skill_tools, 'inventory', lambda: skills)
    monkeypatch.setattr('dream.skills.loader.enabled', lambda _: True)
    selection = SkillSelection(['one'])
    context = SimpleNamespace(skill_selection=selection, bot=None)
    observed = []
    backend = SimpleNamespace(set_system_prompt=observed.append)
    engine = SimpleNamespace(session_id='current', bot=None, skill_selection=selection,
                             _tool_context=context, backend=backend,
                             _system_prompt=lambda: ','.join(sorted(ctx().skill_selection.names)))
    app = object.__new__(App)
    app.engine = engine
    app._council_busy = lambda: False
    app._project_active_work = lambda: False
    return app, observed


async def test_current_session_skill_apply_updates_same_context_and_system_prompt(monkeypatch, tmp_path):
    app, observed = instance(monkeypatch, tmp_path)
    status = await app._runtime_control({'action': 'skill_selection_status'})
    result = await app._runtime_control({'action': 'skill_selection_apply', 'session_id': 'current',
                                         'revision': status['revision'], 'names': ['two']})
    assert result['names'] == ['two'] and observed == ['two']
    assert app.engine._tool_context.skill_selection is app.engine.skill_selection


async def test_busy_stale_revision_and_other_session_do_not_change_skills(monkeypatch, tmp_path):
    app, observed = instance(monkeypatch, tmp_path)
    selection = app.engine.skill_selection
    payload = {'action': 'skill_selection_apply', 'session_id': 'other', 'revision': selection.revision, 'names': ['two']}
    with pytest.raises(ValueError, match='session changed'):
        await app._runtime_control(payload)
    payload['session_id'] = 'current'
    app._council_busy = lambda: True
    with pytest.raises(ValueError, match='current turn'):
        await app._runtime_control(payload)
    app._council_busy = lambda: False
    payload['revision'] = 'stale'
    with pytest.raises(ValueError, match='changed'):
        await app._runtime_control(payload)
    assert selection.names == {'one'} and observed == []


async def test_skill_selection_rolls_back_when_prompt_refresh_fails(monkeypatch, tmp_path):
    app, observed = instance(monkeypatch, tmp_path)
    selection = app.engine.skill_selection
    revision = selection.revision
    def broken():
        raise RuntimeError('prompt unavailable')
    app.engine._system_prompt = broken
    with pytest.raises(RuntimeError, match='prompt unavailable'):
        await app._runtime_control({'action': 'skill_selection_apply', 'session_id': 'current',
                                   'revision': revision, 'names': ['two']})
    assert selection.names == {'one'} and selection.revision == revision and not observed


async def test_inventory_await_cannot_apply_to_replaced_engine(monkeypatch, tmp_path):
    app, observed = instance(monkeypatch, tmp_path)
    from dream.tools import installed_skill_tools
    original = app.engine
    def replace():
        app.engine = SimpleNamespace(session_id='replacement')
        return []
    monkeypatch.setattr(installed_skill_tools, 'inventory', replace)
    with pytest.raises(ValueError, match='session changed'):
        await app._runtime_control({'action': 'skill_selection_status'})
    assert original.skill_selection.names == {'one'} and not observed


async def test_stale_bench_finding_does_not_steer_or_interrupt(monkeypatch, tmp_path):
    app, _ = instance(monkeypatch, tmp_path)
    app.engine._turn_index = 3
    target = asyncio.create_task(asyncio.sleep(30))
    app._turn_interrupt_target = target
    try:
        result = await app._bench_finding({'session_id': 'current', 'turn': 2}, 'finding', 'a'*32, True)
        assert result['status'] == 'stale' and not target.cancelled() and not target.cancelling()
    finally:
        target.cancel()
        await asyncio.gather(target, return_exceptions=True)


async def test_bench_finding_has_machine_origin_and_explicit_interrupt(monkeypatch, tmp_path):
    app, _ = instance(monkeypatch, tmp_path)
    app.engine._turn_index = 3
    receipts = []
    async def submit(text, identifier, *, origin):
        receipts.append((text, identifier, origin))
        return {'status': 'pending'}
    app.engine._steering_inbox = SimpleNamespace(open=True, session='current', turn=3, submit=submit)
    app._ordinary_chat_active = True
    target = asyncio.create_task(asyncio.sleep(30))
    app._turn_interrupt_target = target
    try:
        result = await app._bench_finding({'session_id': 'current', 'turn': 3}, 'finding', 'b'*32, False)
        assert result['status'] == 'pending' and receipts == [('finding', 'b'*32, 'dream:bench')]
        assert not target.cancelling()
        result = await app._bench_finding({'session_id': 'current', 'turn': 3}, 'finding', 'c'*32, True)
        assert result['status'] == 'interrupted' and target.cancelling()
    finally:
        target.cancel()
        await asyncio.gather(target, return_exceptions=True)


async def test_bench_advice_is_attributed_and_cannot_attach_to_other_session(monkeypatch, tmp_path):
    app, _ = instance(monkeypatch, tmp_path)
    records = []
    async def record(question, answers):
        records.append((question, answers))
    app.engine.record_council_results = record
    row = {'session_id': 'other', 'prompt': 'Review', 'provider': 'codex',
           'model': 'fixture', 'effort': 'high', 'result': 'Check this.'}
    await app._bench_result(row)
    assert records == []
    row['session_id'] = 'current'
    await app._bench_result(row)
    answer = records[0][1][0]
    assert answer['advisor'] == 'codex' and answer['verification'] == 'unverified'
    assert answer['consensus_is_proof'] is False
