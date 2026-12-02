"""Real transport decoders over intercepted HTTP; no provider accounts/network."""
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends import direct
from dream.core.backends.transports import base
from dream.core.providers import PROVIDERS
from dream.telemetry.turn import TurnTiming
from test_direct_backends import anthropic_events, gemini_events, sse


class Credentials:
    async def current(self):
        return SimpleNamespace(access='synthetic-token', refresh='synthetic-refresh', account='fixture', project=None)
    async def bearer(self):
        return 'synthetic-token'


async def observed(kind, usage, monkeypatch):
    if kind == 'anthropic':
        events = anthropic_events()
        events[0]['message']['usage'] = usage
        events[-2].pop('usage')
    elif kind == 'gemini':
        events = gemini_events()
        events[0]['usageMetadata'] = usage
        events = [{'response': e} for e in events]
    else:
        events = [{'type': 'response.completed', 'response': {'id': 'fixture', 'status': 'completed',
                   'output': [], 'usage': usage}}]
    def handle(request):
        if kind == 'machx':
            return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}], 'usage': usage})
        return httpx.Response(200, text=sse(events), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handle))
    monkeypatch.setattr(direct, 'credentials_for', lambda provider: Credentials())
    provider = replace(PROVIDERS[kind], base_url='https://fixture.invalid/v1')
    model = {'anthropic': 'claude-opus-5-5', 'gemini': 'gemini-3.1-pro-preview', 'codex': 'gpt-6-sol',
             'grok': 'grok-4.7', 'machx': 'fixture'}[kind]
    transport = direct.make_transport(provider, model, session_id='fixture')
    try:
        response = await transport.post({'model': model, 'max_tokens': 512, 'messages': [{'role': 'user', 'content': 'fixture'}]})
        assert response.status_code == 200
        result = response.json()
        assert 'error' not in result
        t = TurnTiming()
        t.configure({'provider': kind})
        t.request(1, usage=result.get('usage'))
        return t.summary()['tokens']
    finally:
        await transport.aclose()


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize('kind', ['anthropic', 'codex', 'grok', 'machx'])
@pytest.mark.parametrize('zero', [False, True])
async def test_wire_missing_fields_remain_unknown_and_explicit_zero_preserved(kind, zero, monkeypatch):
    usage = ({'input_tokens': 0, 'output_tokens': 0, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}
             if kind == 'anthropic' else
             {'promptTokenCount': 0, 'candidatesTokenCount': 0, 'thoughtsTokenCount': 0, 'cachedContentTokenCount': 0}
             if kind == 'gemini' else {'prompt_tokens': 0, 'completion_tokens': 0, 'prompt_tokens_details': {'cached_tokens': 0}}
             if kind == 'machx' else {'input_tokens': 0, 'output_tokens': 0, 'input_tokens_details': {'cached_tokens': 0}}) if zero else {}
    counts = await observed(kind, usage, monkeypatch)
    for key in ('input_tokens', 'output_tokens', 'cache_read_tokens'):
        assert counts[key] == (0 if zero else None)
    assert counts['input_missing_requests'] == (0 if zero else 1)


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize('kind', ['anthropic', 'codex', 'grok', 'machx'])
async def test_wire_bad_counts_cannot_become_token_evidence(kind, monkeypatch):
    usage = ({'input_tokens': True, 'output_tokens': -1, 'cache_read_input_tokens': '2'} if kind == 'anthropic' else
             {'promptTokenCount': True, 'candidatesTokenCount': -1, 'thoughtsTokenCount': '2'} if kind == 'gemini' else
             {'prompt_tokens': True, 'completion_tokens': -1} if kind == 'machx' else
             {'input_tokens': True, 'output_tokens': -1, 'input_tokens_details': {'cached_tokens': '2'}})
    counts = await observed(kind, usage, monkeypatch)
    assert counts['input_tokens'] is None and counts['output_tokens'] is None


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
# This test was test_anthropic_partial_cache_and_gemini_partial_thinking_visible; its Gemini half checked that a reply
# on Dream's own wire to Google with no thoughtsTokenCount counted as partial output (output_tokens 5, one partial request).
async def test_anthropic_partial_cache_visible(monkeypatch):
    counts = await observed('anthropic', {'input_tokens': 5, 'cache_read_input_tokens': 7}, monkeypatch)
    assert counts['input_tokens'] == 12 and counts['input_partial_requests'] == 1


@pytest.mark.parametrize('kind', ['anthropic', 'gemini'])
async def test_shared_engine_tool_round_records_each_request_once(kind, monkeypatch, tmp_path):
    import uuid
    from dream.bots.usage import UsageLedger
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from test_direct_backends import transport, Tool
    requests = []
    def handle(request):
        requests.append(request)
        factory = anthropic_events if kind == 'anthropic' else gemini_events
        return httpx.Response(200, text=sse(factory(tool=len(requests) == 1)), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handle))
    adapter, tool = transport(kind), Tool()
    backend = OpenAICompatBackend(provider=replace(PROVIDERS[kind], kind='openai'), model='test-model',
        system_prompt='Fixture rules', tools=[tool], permission_cb=None, transport=adapter)
    ledger = UsageLedger(tmp_path)
    rid = str(uuid.uuid4())
    ledger.start(rid, 'chief', kind, 'test-model')
    await backend.connect()
    backend.turn_timing = TurnTiming()
    backend.turn_timing.configure({'provider': kind})
    try:
        events = [event async for event in backend.ask('Fixture tool round')]
        assert events[-1].kind == 'result'
        assert len(requests) == 2 and len(tool.calls) == 1
        report = backend.turn_timing.finish('completed')
        ledger.update(rid, report)
        ledger.finish(rid, 'completed', timing_summary=report)
        counts = ledger.snapshot()['totals']['tokens']
        assert counts['requests'] == 2 and counts['input_tokens'] == 10
        assert counts['output_tokens'] == (6 if kind == 'anthropic' else 10)
    finally:
        await backend.disconnect()


async def test_cancelled_engine_request_preserves_prior_report_and_unknown_cancelled_request(monkeypatch, tmp_path):
    import asyncio
    import uuid
    from dream.bots.usage import UsageLedger
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from test_direct_backends import transport, Tool
    entered = asyncio.Event()
    calls = []
    async def handle(request):
        calls.append(request)
        if len(calls) == 2:
            entered.set()
            await asyncio.Event().wait()
        return httpx.Response(200, text=sse(anthropic_events(tool=True)), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handle))
    adapter = transport('anthropic')
    backend = OpenAICompatBackend(provider=replace(PROVIDERS['anthropic'], kind='openai'), model='test-model',
        system_prompt='Fixture rules', tools=[Tool()], permission_cb=None, transport=adapter)
    await backend.connect()
    backend.turn_timing = TurnTiming()
    backend.turn_timing.configure({'provider': 'anthropic'})
    ledger = UsageLedger(tmp_path)
    rid = str(uuid.uuid4())
    ledger.start(rid, 'chief', 'anthropic', 'test-model')
    async def consume():
        return [event async for event in backend.ask('Fixture cancellation')]
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        report = backend.turn_timing.finish('cancelled')
        ledger.finish(rid, 'stopped', timing_summary=report)
        row = ledger.snapshot()['recent'][0]
        assert row['status'] == 'stopped'
        assert row['tokens']['input_tokens'] == 5
        assert row['tokens']['output_tokens'] == 3
        assert row['tokens']['requests'] == 2
        assert row['tokens']['input_missing_requests'] == 1
    finally:
        task.cancel()
        await backend.disconnect()
