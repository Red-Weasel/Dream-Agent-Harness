"""DREAM-421: checkbox -> real request loop -> rewrite/overflow recovery.

The only replacements are model I/O and a read-only tool. Scheduling, context
ownership, transcript rewriting, compaction and ask() are the production paths.
"""
import json

import pytest

from dream.core.backends import openai_compat
from dream.desktop.startup import context_management_choice
from dream.tools.context import ToolContext, bind_context
from test_cache_friendly_head import FakeEngine, Meter, backend, tool, turn


WINDOW = 20_000
READS = 40


def session(tmp_path, monkeypatch, *, enabled):
    monkeypatch.setattr(openai_compat, '_MAX_TOOL_ROUNDS', 1000)
    monkeypatch.setattr(openai_compat, '_COMPACT_AT', None)
    requests = [{'calls': [('read_file', {'path': f'f{i}.txt'})]} for i in range(READS)]
    engine = FakeEngine(lead=requests + [{'text': 'All forty files checked.'}])
    executed = []
    b = backend(engine, tools=[tool('read_file', lambda a: a['path'] + ' ' + 'e' * 2000,
                                    calls=executed)], n_ctx=WINDOW)
    b.runtime_meter = Meter()
    b.context_file_owner = 'pressure-owner'
    # This is the saved launch setting which formerly overrode recovery.
    b._local_options['context_overflow'] = 'stop'
    choice = context_management_choice({'context_self_edit': enabled},
                                       {'provider': 'machx', 'kind': 'local'})
    b.configure_context_management(choice)
    binding = ToolContext(store=None, working=None, browser=None, workspace=tmp_path,
                          session_id=b.context_file_owner)
    return engine, b, binding, executed


def assert_finished_without_replaying_tools(engine, b, events, executed):
    result = next(event.data for event in events if event.kind == 'result')
    assert not result['is_error']
    assert executed == [('read_file', {'path': f'f{i}.txt'}) for i in range(READS)]
    lead = [request for request in engine.requests if request['kind'] == 'lead']
    assert len(lead) == READS + 1
    assert max(request['prompt_tokens'] for request in lead) <= b._trigger_at(WINDOW) * WINDOW
    assert not [fields for event, fields in b.runtime_meter.records if event == 'context_stop']
    assert b.messages[-1]['content'] == 'All forty files checked.'


@pytest.mark.asyncio
async def test_checkbox_only_auto_rewrites_during_long_tool_turn(tmp_path, monkeypatch):
    engine, b, binding, executed = session(tmp_path, monkeypatch, enabled=True)
    reviews = []
    async def review(payload):
        reviews.append({'payload': payload, 'fill': b._fill_bound()})
        blocks = json.loads(payload['messages'][-1]['content'])['blocks']
        edits = [{'id': block['id'], 'text': block['text'][:120]} for block in blocks]
        return {'choices': [{'message': {'content': json.dumps({'edits': edits})}}]}
    b._context_maintenance_post = review
    assert b._context_policy['context_schedule'] == 'auto'
    with bind_context(binding):
        try:
            events = await turn(b, 'Read all forty files once and keep the evidence.')
            assert_finished_without_replaying_tools(engine, b, events, executed)
            rewritten = [fields for event, fields in b.runtime_meter.records
                         if event == 'context_maintenance' and fields['result'] == 'rewritten']
            assert reviews and rewritten
            assert any(review['fill'] >= WINDOW * 0.5 for review in reviews)
            assert b._context_file.revision > 0
        finally:
            await b.close_background()


@pytest.mark.asyncio
async def test_rewrite_off_still_compacts_saved_stop_launch_and_finishes(tmp_path, monkeypatch):
    engine, b, binding, executed = session(tmp_path, monkeypatch, enabled=False)
    async def review(_):
        pytest.fail('Disabled rewriting must not call a model for maintenance')
    b._context_maintenance_post = review
    with bind_context(binding):
        try:
            events = await turn(b, 'Read all forty files once and keep the evidence.')
            assert_finished_without_replaying_tools(engine, b, events, executed)
            assert any(event == 'compaction' for event, _ in b.runtime_meter.records)
        finally:
            await b.close_background()


@pytest.mark.asyncio
async def test_failed_auto_review_falls_back_to_compaction_and_keeps_tool_progress(tmp_path, monkeypatch):
    engine, b, binding, executed = session(tmp_path, monkeypatch, enabled=True)
    reviews = []
    async def review(payload):
        reviews.append(payload)
        return {'choices': [{'message': {'content': 'malformed review response'}}]}
    b._context_maintenance_post = review
    with bind_context(binding):
        try:
            events = await turn(b, 'Read all forty files once and keep the evidence.')
            assert_finished_without_replaying_tools(engine, b, events, executed)
            assert reviews
            records = b.runtime_meter.records
            assert any(event == 'context_maintenance' and fields['result'] == 'failed'
                       for event, fields in records)
            assert any(event == 'compaction' for event, _ in records)
            assert b._context_file.revision == 0, 'Failed proposals must never publish a rewrite'
        finally:
            await b.close_background()
